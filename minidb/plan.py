"""Choose an access path per table and run nested-loop / hash joins."""
import math

from .encoding import AFTER, INT_MAX, INT_MIN, NOT_NULL, index_key, key_rowid, rowid_key
from .errors import DBError
from .expr import Compiler, tables_used

FLIP = {"=": "=", "<": ">", ">": "<", "<=": ">=", ">=": "<="}


def conjuncts(e):
    if e is None:
        return []
    if e[0] == "and":
        return conjuncts(e[1]) + conjuncts(e[2])
    return [e]


def fit(value, kind, direction):
    """Convert a comparison bound to the column's type.

    direction is -1 for a lower bound, 1 for an upper bound and 0 for equality.
    The result only has to select a superset: every condition is re-checked.
    Returns None when nothing can match.
    """
    if value is None:
        return None
    if kind == "real":
        try:
            return float(value)
        except OverflowError:
            return math.inf if value > 0 else -math.inf
    if kind != "int":
        return value
    if isinstance(value, float):
        if direction == 0 and not value.is_integer():
            return None
        if math.isinf(value):
            value = INT_MAX + 1 if value > 0 else INT_MIN - 1
        else:
            value = math.ceil(value) if direction > 0 else math.floor(value)
    if value > INT_MAX:
        return INT_MAX if direction > 0 else None
    if value < INT_MIN:
        return INT_MIN if direction < 0 else None
    return int(value)


class Source:
    """How to produce the candidate rows of one table, given the outer rows."""

    def __init__(self, table, label):
        self.table = table
        self.label = label
        self.how = "scan"
        self.column = None
        self.index = None          # None with how == 'point'/'range' means primary key
        self.keys = []             # point lookups: value functions
        self.low, self.high = [], []
        self.probe = None          # hash join: value function on the outer row
        self.hash = None

    def describe(self):
        t = self.table
        if self.how == "scan":
            return "SCAN " + self.label
        col = t.columns[self.column]["name"]
        if self.how == "hash":
            return "HASH JOIN %s ON %s (one full scan to build)" % (self.label, col)
        via = "PRIMARY KEY" if self.index is None else "INDEX " + self.index["name"]
        ops = "=" if self.how == "point" else " and ".join(
            o for o, used in ((">=", self.low), ("<=", self.high)) if used)
        return "SEARCH %s USING %s (%s %s)" % (self.label, via, col, ops)

    # -- row producers
    def rows(self, outer):
        how = self.how
        if how == "scan":
            return self.table.scan()
        if how == "point":
            return self._points(outer)
        if how == "range":
            return self._range(outer)
        if self.hash is None:
            self.hash = {}
            for row in self.table.scan():
                if row[self.column] is not None:
                    self.hash.setdefault(row[self.column], []).append(row)
        return self.hash.get(self.probe(outer), ())

    def _points(self, outer):
        t, kind = self.table, self.table.columns[self.column]["type"]
        values = []
        for fn in self.keys:
            v = fit(fn(outer), kind, 0)
            if v is not None:
                values.append(v)
        for v in sorted(set(values)):
            if self.index is None:
                row = t.fetch(rowid_key(v))
                if row is not None:
                    yield row
            else:
                prefix = index_key(v, kind)
                yield from t.index_rows(self.index, prefix, prefix + AFTER)

    def _range(self, outer):
        t, kind = self.table, self.table.columns[self.column]["type"]
        lows = [fit(fn(outer), kind, -1) for fn in self.low]
        highs = [fit(fn(outer), kind, 1) for fn in self.high]
        if None in lows or None in highs:
            return
        lo = max(lows) if lows else None
        hi = min(highs) if highs else None
        if self.index is None:
            yield from t.scan(b"" if lo is None else rowid_key(lo),
                              None if hi is None else rowid_key(hi) + b"\0")
        else:
            yield from t.index_rows(self.index,
                                    NOT_NULL if lo is None else index_key(lo, kind),
                                    None if hi is None else index_key(hi, kind) + AFTER)


def choose(scope, k, filters, params, noindex, label):
    """Pick the best access path for table number k from the usable conditions."""
    table = scope.bindings[k][1]
    source = Source(table, label)
    compiler = Compiler(scope, params)
    points, ranges, joins = [], {}, []

    def column_of_k(e):
        if e[0] == "col":
            t, c, _, _ = scope.resolve(e[1], e[2])
            if t == k:
                return c
        return None

    def outer_only(e):
        return all(t < k for t in tables_used(e, scope))

    for f in filters:
        if f[0] == "cmp" and f[1] in FLIP:
            for op, a, b in ((f[1], f[2], f[3]), (FLIP[f[1]], f[3], f[2])):
                c = column_of_k(a)
                if c is None or not outer_only(b):
                    continue
                fn = compiler.compile(b)[0]
                if op == "=":
                    points.append((c, [fn]))
                    if tables_used(b, scope):
                        joins.append((c, fn))
                else:
                    bounds = ranges.setdefault(c, ([], []))
                    bounds[0 if op[0] == ">" else 1].append(fn)
        elif f[0] == "in":
            c = column_of_k(f[1])
            if c is not None and all(outer_only(x) for x in f[2]):
                points.append((c, [compiler.compile(x)[0] for x in f[2]]))

    best = None
    if not noindex:
        for c, fns in points:
            usable, index = table.access(c)
            if usable:
                unique = index is None or index["unique"]
                rank = (0 if len(fns) == 1 else 2, 0 if index is None else 1 if unique else 2)
                if best is None or rank < best[0]:
                    best = (rank, "point", c, index, fns)
        for c, (low, high) in ranges.items():
            usable, index = table.access(c)
            if usable:
                rank = (3 if low and high else 4, 0 if index is None else 1)
                if best is None or rank < best[0]:
                    best = (rank, "range", c, index, (low, high))
    if best:
        _, source.how, source.column, source.index, detail = best
        if source.how == "point":
            source.keys = detail
        else:
            source.low, source.high = detail
    elif k and joins:
        source.how, source.column, source.probe = "hash", joins[0][0], joins[0][1]
    return source


class Join:
    """The FROM/WHERE part of a statement."""

    def __init__(self, scope, refs, where, params):
        self.scope = scope
        n = len(refs)
        on = [[] for _ in range(n)]       # LEFT JOIN match conditions
        keep = [[] for _ in range(n)]     # filters applied to the joined row
        pending = conjuncts(where)
        for k, ref in enumerate(refs):
            for f in conjuncts(ref["on"]):
                if any(t > k for t in tables_used(f, scope)):
                    raise DBError("ON condition refers to a table that is joined later")
                (on[k] if ref["kind"] == "left" else pending).append(f)
        for f in pending if refs else ():
            keep[max(tables_used(f, scope), default=0)].append(f)
        compiler = Compiler(scope, params)
        # WHERE without FROM, e.g. SELECT 1 WHERE 0 = 1
        self.constant = [] if refs else [compiler.condition(f) for f in pending]
        self.levels = []
        for k, ref in enumerate(refs):
            left = ref["kind"] == "left"
            alias, table, offset = scope.bindings[k]
            label = table.name if ref["alias"] == table.name else "%s AS %s" % (table.name, ref["alias"])
            source = choose(scope, k, on[k] if left else keep[k], params, ref["noindex"], label)
            self.levels.append((source, offset, offset + table.width, left,
                                [compiler.condition(f) for f in on[k]],
                                [compiler.condition(f) for f in keep[k]]))

    def describe(self):
        return [("LEFT " if level[3] else "") + level[0].describe() for level in self.levels]

    def rows(self):
        """Yield the combined row. The list is reused: copy what you keep."""
        row = [None] * self.scope.width
        levels = self.levels
        last = len(levels)

        def passes(tests):
            for test in tests:
                if test(row) is not True:
                    return False
            return True

        def walk(k):
            if k == last:
                yield row
                return
            source, start, end, left, on, keep = levels[k]
            matched = False
            for part in source.rows(row):
                row[start:end] = part
                if on and not passes(on):
                    continue
                matched = True
                if passes(keep):
                    yield from walk(k + 1)
            if left and not matched:
                row[start:end] = [None] * (end - start)
                if passes(keep):
                    yield from walk(k + 1)

        if not levels:
            return iter([row] if passes(self.constant) else [])
        return walk(0)
