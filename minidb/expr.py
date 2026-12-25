"""Compile parsed expressions into closures, with static type checking.

Types are 'int', 'real', 'text', 'bool' and 'null'. NULL follows SQL's
three-valued logic (None means unknown).
"""
import math
import operator
import re

from .errors import DBError

NUMERIC = ("int", "real")
COMPARE = {"=": operator.eq, "!=": operator.ne, "<": operator.lt,
           "<=": operator.le, ">": operator.gt, ">=": operator.ge}


def type_of(v):
    if v is None:
        return "null"
    if isinstance(v, int):
        return "int"
    if isinstance(v, float):
        return "real"
    if isinstance(v, str):
        return "text"
    raise DBError("unsupported value type: " + type(v).__name__)


class Scope:
    """Tables visible to an expression; each occupies a slice of the row list."""

    def __init__(self, bindings):
        self.bindings = []          # (alias, table, offset)
        offset = 0
        seen = set()
        for alias, table in bindings:
            if alias.lower() in seen:
                raise DBError("table name %s is used twice; give one an alias" % alias)
            seen.add(alias.lower())
            self.bindings.append((alias.lower(), table, offset))
            offset += table.width
        self.width = offset

    def resolve(self, qualifier, name):
        """Return (table_number, column_number, slot, type)."""
        hits = []
        for t, (alias, table, offset) in enumerate(self.bindings):
            if qualifier is None or qualifier.lower() == alias:
                c = table.column_number(name)
                if c is not None:
                    hits.append((t, c, offset + c, table.columns[c]["type"]))
        label = name if qualifier is None else qualifier + "." + name
        if not hits:
            raise DBError("no such column: " + label)
        if len(hits) > 1:
            raise DBError("ambiguous column: " + label)
        return hits[0]


def tables_used(e, scope):
    """Set of table numbers referenced by expression e."""
    used = set()

    def walk(x):
        if isinstance(x, tuple):
            if x and x[0] == "col":
                used.add(scope.resolve(x[1], x[2])[0])
            elif x and x[0] != "lit":
                for y in x[1:]:
                    walk(y)
        elif isinstance(x, list):
            for y in x:
                walk(y)

    walk(e)
    return used


def _need(kind, allowed, what):
    if kind != "null" and kind not in allowed:
        raise DBError("type mismatch: %s cannot be applied to %s" % (what, kind))


def _comparable(a, b):
    if "null" in (a, b) or a == b or (a in NUMERIC and b in NUMERIC):
        return
    raise DBError("type mismatch: cannot compare %s with %s" % (a, b))


def _divide(a, b):
    if b == 0:
        return None
    if isinstance(a, int) and isinstance(b, int):
        q = abs(a) // abs(b)                    # SQL truncates toward zero
        return q if (a < 0) == (b < 0) else -q
    return a / b


def _modulo(a, b):
    if b == 0:
        return None
    if isinstance(a, int) and isinstance(b, int):
        r = abs(a) % abs(b)
        return r if a >= 0 else -r
    return math.fmod(a, b)


MATH = {"+": operator.add, "-": operator.sub, "*": operator.mul, "/": _divide, "%": _modulo}


def like_regex(pattern):
    body = "".join(".*" if c == "%" else "." if c == "_" else re.escape(c) for c in pattern)
    return re.compile(body, re.IGNORECASE | re.ASCII | re.DOTALL)


class Compiler:
    def __init__(self, scope, params, aggregates=None):
        self.scope = scope
        self.params = params
        self.aggregates = aggregates    # list to collect into, or None if not allowed

    def condition(self, e):
        fn, kind = self.compile(e)
        _need(kind, ("bool",), "a WHERE/ON/AND/OR/NOT condition")
        return fn

    def compile(self, e):
        """Return (function(row) -> value, type)."""
        op = e[0]
        if op in ("lit", "param"):
            v = e[1] if op == "lit" else self.params[e[1]]
            return (lambda row: v), type_of(v)
        if op == "col":
            _, _, slot, kind = self.scope.resolve(e[1], e[2])
            if self.aggregates is not None:
                raise DBError("column %s must be inside an aggregate (no GROUP BY support)" % e[2])
            return operator.itemgetter(slot), kind
        if op == "cmp":
            (a, ta), (b, tb) = self.compile(e[2]), self.compile(e[3])
            _comparable(ta, tb)
            test = COMPARE[e[1]]

            def compare(row):
                x, y = a(row), b(row)
                return None if x is None or y is None else test(x, y)

            return compare, "bool"
        if op in ("and", "or"):
            a, b = self.condition(e[1]), self.condition(e[2])
            decisive = op == "or"

            def logic(row):
                x = a(row)
                if x is decisive:
                    return decisive
                y = b(row)
                if y is decisive:
                    return decisive
                return None if x is None or y is None else not decisive

            return logic, "bool"
        if op == "not":
            a = self.condition(e[1])

            def negate(row):
                x = a(row)
                return None if x is None else not x

            return negate, "bool"
        if op == "isnull":
            a, _ = self.compile(e[1])
            want = not e[2]
            return (lambda row: (a(row) is None) is want), "bool"
        if op == "in":
            a, ta = self.compile(e[1])
            items = []
            for item in e[2]:
                fn, kind = self.compile(item)
                _comparable(ta, kind)
                items.append(fn)

            def contains(row):
                x = a(row)
                if x is None:
                    return None
                unknown = False
                for fn in items:
                    y = fn(row)
                    if y is None:
                        unknown = True
                    elif x == y:
                        return True
                return None if unknown else False

            return contains, "bool"
        if op == "like":
            (a, ta), (b, tb) = self.compile(e[1]), self.compile(e[2])
            _need(ta, ("text",), "LIKE")
            _need(tb, ("text",), "LIKE")
            cache = {}

            def like(row):
                x, p = a(row), b(row)
                if x is None or p is None:
                    return None
                rx = cache.get(p)
                if rx is None:
                    rx = cache[p] = like_regex(p)
                return rx.fullmatch(x) is not None

            return like, "bool"
        if op in ("math", "neg"):
            if op == "neg":
                return self.compile(("math", "-", ("lit", 0), e[1]))
            (a, ta), (b, tb) = self.compile(e[2]), self.compile(e[3])
            _need(ta, NUMERIC, e[1])
            _need(tb, NUMERIC, e[1])
            fn = MATH[e[1]]

            def arith(row):
                x, y = a(row), b(row)
                if x is None or y is None:
                    return None
                try:
                    r = fn(x, y)
                except (OverflowError, ValueError):
                    return None
                return None if r != r else r        # NaN becomes NULL

            return arith, "real" if "real" in (ta, tb) else "int"
        if op == "agg":
            if self.aggregates is None:
                raise DBError("aggregate %s() is not allowed here" % e[1])
            name, arg = e[1], e[2]
            fn, kind = (None, "int") if arg is None else Compiler(self.scope, self.params).compile(arg)
            if name in ("sum", "avg"):
                _need(kind, NUMERIC, name)
            slot = len(self.aggregates)
            self.aggregates.append((name, fn))
            result = "int" if name == "count" else "real" if name == "avg" else kind
            return operator.itemgetter(slot), result
        raise DBError("unsupported expression")
