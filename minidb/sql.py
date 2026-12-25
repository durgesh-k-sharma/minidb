"""Tokenizer and recursive-descent parser. Statements become plain tuples/dicts."""
import re

from .errors import DBError

TOKEN = re.compile(r"""
    (?P<ws>\s+|--[^\n]*)
  | (?P<real>(?:\d+\.\d*|\.\d+)(?:[eE][+-]?\d+)?|\d+[eE][+-]?\d+)
  | (?P<int>\d+)
  | (?P<str>'(?:[^']|'')*')
  | (?P<qid>"(?:[^"]|"")+")
  | (?P<id>[^\W\d]\w*)
  | (?P<op><>|!=|<=|>=|==|[-+*/%=<>(),.;?])
""", re.VERBOSE)

RESERVED = set("""select from where insert into values update set delete create table index
    unique drop and or not null is in between like join inner left outer cross on as order by
    limit offset asc desc primary key begin commit rollback explain indexed""".split())

TYPES = {"int": "int", "integer": "int", "bigint": "int", "real": "real", "float": "real",
         "double": "real", "text": "text", "varchar": "text", "string": "text"}

AGGREGATES = {"count", "sum", "min", "max", "avg"}


def tokenize(text):
    pos, out = 0, []
    while pos < len(text):
        m = TOKEN.match(text, pos)
        if not m:
            raise DBError("cannot read SQL near: " + text[pos:pos + 20])
        pos = m.end()
        kind, s = m.lastgroup, m.group()
        if kind == "ws":
            continue
        if kind == "int":
            out.append(("lit", int(s), s))
        elif kind == "real":
            out.append(("lit", float(s), s))
        elif kind == "str":
            out.append(("lit", s[1:-1].replace("''", "'"), s))
        elif kind == "qid":
            out.append(("name", s[1:-1].replace('""', '"'), s))
        elif kind == "id":
            low = s.lower()
            out.append(("kw", low, s) if low in RESERVED else ("name", s, s))
        else:
            out.append(("op", {"<>": "!=", "==": "="}.get(s, s), s))
    out.append(("end", None, "end of input"))
    return out


class Parser:
    def __init__(self, text):
        self.toks = tokenize(text)
        self.i = 0
        self.nparams = 0

    # -- helpers
    def peek(self, k=0):
        return self.toks[min(self.i + k, len(self.toks) - 1)]

    def accept(self, *words):
        kind, val, _ = self.peek()
        if kind in ("kw", "op") and val in words:
            self.i += 1
            return val
        return None

    def expect(self, word):
        if not self.accept(word):
            self.fail("expected " + word.upper())

    def fail(self, msg):
        raise DBError("syntax error: %s, found %r" % (msg, self.peek()[2]))

    def name(self):
        kind, val, _ = self.peek()
        if kind != "name":
            self.fail("expected a name")
        self.i += 1
        return val

    def word(self, w):
        """Accept a non-reserved word such as TRANSACTION or IF."""
        kind, val, _ = self.peek()
        if kind == "name" and val.lower() == w:
            self.i += 1
            return True
        return False

    def comma_list(self, item):
        out = [item()]
        while self.accept(","):
            out.append(item())
        return out

    def parens(self, item):
        self.expect("(")
        out = self.comma_list(item)
        self.expect(")")
        return out

    # -- statements
    def parse(self):
        kw = self.accept("select", "insert", "update", "delete", "create", "drop",
                         "begin", "commit", "rollback", "explain")
        if not kw:
            self.fail("expected a statement")
        if kw == "explain":
            self.expect("select")
            stmt = ("explain", self.select())
        elif kw == "select":
            stmt = ("select", self.select())
        elif kw in ("begin", "commit", "rollback"):
            self.word("transaction")
            stmt = (kw,)
        else:
            stmt = getattr(self, kw)()
        self.accept(";")
        if self.peek()[0] != "end":
            self.fail("unexpected extra input")
        return stmt

    def if_clause(self, negated):
        if not self.word("if"):
            return False
        if negated:
            self.expect("not")
        if not self.word("exists"):
            self.fail("expected EXISTS")
        return True

    def create(self):
        if self.accept("table"):
            ine = self.if_clause(True)
            table = self.name()
            return ("create_table", table, self.parens(self.column_def), ine)
        unique = bool(self.accept("unique"))
        self.expect("index")
        ine = self.if_clause(True)
        index = self.name()
        self.expect("on")
        table = self.name()
        self.expect("(")
        column = self.name()
        self.expect(")")
        return ("create_index", index, table, column, unique, ine)

    def column_def(self):
        col = {"name": self.name(), "notnull": False, "unique": False, "pk": False}
        tname = self.name().lower()
        if tname not in TYPES:
            raise DBError("unknown column type " + tname)
        col["type"] = TYPES[tname]
        if self.accept("("):           # VARCHAR(100): length is accepted, not enforced
            self.i += 1
            self.expect(")")
        while True:
            if self.accept("primary"):
                self.expect("key")
                col["pk"] = True
            elif self.accept("not"):
                self.expect("null")
                col["notnull"] = True
            elif self.accept("unique"):
                col["unique"] = True
            else:
                return col

    def drop(self):
        kind = self.accept("table", "index")
        if not kind:
            self.fail("expected TABLE or INDEX")
        ife = self.if_clause(False)
        return ("drop_" + kind, self.name(), ife)

    def insert(self):
        self.expect("into")
        table = self.name()
        cols = self.parens(self.name) if self.peek()[1] == "(" else None
        self.expect("values")
        return ("insert", table, cols, self.comma_list(lambda: self.parens(self.expr)))

    def update(self):
        table = self.name()
        self.expect("set")

        def assignment():
            col = self.name()
            self.expect("=")
            return col, self.expr()

        sets = self.comma_list(assignment)
        return ("update", table, sets, self.expr() if self.accept("where") else None)

    def delete(self):
        self.expect("from")
        table = self.name()
        return ("delete", table, self.expr() if self.accept("where") else None)

    def table_ref(self, kind, comma=False):
        ref = {"table": self.name(), "kind": kind, "on": None, "noindex": False}
        ref["alias"] = ref["table"]
        if self.accept("as") or self.peek()[0] == "name":
            ref["alias"] = self.name()
        if self.accept("not"):
            self.expect("indexed")
            ref["noindex"] = True
        return ref

    def select(self):
        def item():
            if self.accept("*"):
                return ("star", None)
            if self.peek()[0] == "name" and self.peek(1)[1] == "." and self.peek(2)[1] == "*":
                t = self.name()
                self.i += 2
                return ("star", t)
            start = self.i
            e = self.expr()
            label = "".join(t[2] for t in self.toks[start:self.i])
            if e[0] == "col":
                label = e[2]
            if self.accept("as") or self.peek()[0] == "name":
                label = self.name()
            return ("expr", e, label)

        q = {"items": self.comma_list(item), "from": [], "where": None, "order": [],
             "limit": None, "offset": None}
        if self.accept("from"):
            q["from"].append(self.table_ref("inner"))
            while True:
                if self.accept(","):
                    q["from"].append(self.table_ref("inner"))
                    continue
                if self.accept("cross"):
                    self.expect("join")
                    q["from"].append(self.table_ref("inner"))
                    continue
                kind = "inner"
                if self.accept("left"):
                    self.accept("outer")
                    kind = "left"
                    self.expect("join")
                elif self.accept("inner"):
                    self.expect("join")
                elif not self.accept("join"):
                    break
                ref = self.table_ref(kind)
                self.expect("on")
                ref["on"] = self.expr()
                q["from"].append(ref)
        if self.accept("where"):
            q["where"] = self.expr()
        if self.accept("order"):
            self.expect("by")

            def order_item():
                e = self.expr()
                return e, self.accept("asc", "desc") == "desc"

            q["order"] = self.comma_list(order_item)
        if self.accept("limit"):
            q["limit"] = self.expr()
            if self.accept("offset"):
                q["offset"] = self.expr()
        return q

    # -- expressions, lowest precedence first
    def expr(self):
        e = self.and_expr()
        while self.accept("or"):
            e = ("or", e, self.and_expr())
        return e

    def and_expr(self):
        e = self.not_expr()
        while self.accept("and"):
            e = ("and", e, self.not_expr())
        return e

    def not_expr(self):
        if self.accept("not"):
            return ("not", self.not_expr())
        return self.predicate()

    def predicate(self):
        e = self.additive()
        while True:
            op = self.accept("=", "!=", "<", "<=", ">", ">=")
            if op:
                e = ("cmp", op, e, self.additive())
                continue
            if self.accept("is"):
                negate = bool(self.accept("not"))
                self.expect("null")
                e = ("isnull", e, negate)
                continue
            negate = bool(self.accept("not"))
            if self.accept("in"):
                e = ("in", e, self.parens(self.expr))
            elif self.accept("between"):
                lo = self.additive()
                self.expect("and")
                hi = self.additive()
                e = ("and", ("cmp", ">=", e, lo), ("cmp", "<=", e, hi))
            elif self.accept("like"):
                e = ("like", e, self.additive())
            elif negate:
                self.fail("expected IN, BETWEEN or LIKE after NOT")
            else:
                return e
            if negate:
                e = ("not", e)

    def additive(self):
        e = self.term()
        while True:
            op = self.accept("+", "-")
            if not op:
                return e
            e = ("math", op, e, self.term())

    def term(self):
        e = self.unary()
        while True:
            op = self.accept("*", "/", "%")
            if not op:
                return e
            e = ("math", op, e, self.unary())

    def unary(self):
        if self.accept("-"):
            e = self.unary()
            if e[0] == "lit" and type(e[1]) in (int, float):
                return ("lit", -e[1])
            return ("neg", e)
        return self.primary()

    def primary(self):
        kind, val, _ = self.peek()
        if kind == "lit":
            self.i += 1
            return ("lit", val)
        if self.accept("null"):
            return ("lit", None)
        if self.accept("?"):
            self.nparams += 1
            return ("param", self.nparams - 1)
        if self.accept("("):
            e = self.expr()
            self.expect(")")
            return e
        name = self.name()
        if name.lower() in AGGREGATES and self.accept("("):
            fn = name.lower()
            if fn == "count" and self.accept("*"):
                arg = None
            else:
                arg = self.expr()
            self.expect(")")
            return ("agg", fn, arg)
        if self.accept("."):
            return ("col", name, self.name())
        return ("col", None, name)


def parse(text):
    """Return (statement, number_of_parameters)."""
    p = Parser(text)
    return p.parse(), p.nparams
