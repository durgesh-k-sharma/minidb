"""The public Database class: catalog, statements and transactions."""
import json
from collections import OrderedDict
from contextlib import contextmanager
from itertools import islice

from . import sql
from .btree import BTree
from .encoding import (AFTER, INT_MAX, INT_MIN, index_key, key_rowid, make_codec,
                       rowid_key)
from .errors import DBError
from .expr import Compiler, Scope, type_of
from .pager import Header, Pager
from .plan import Join

CATALOG_ROOT = 1


class Result:
    def __init__(self, columns=(), rows=(), rowcount=0):
        self.columns, self.rows, self.rowcount = list(columns), list(rows), rowcount

    def __iter__(self):
        return iter(self.rows)

    def __len__(self):
        return len(self.rows)

    def __repr__(self):
        return "Result(columns=%r, rows=%r, rowcount=%d)" % (self.columns, self.rows[:10], self.rowcount)


class Table:
    def __init__(self, pager, meta):
        self.meta = meta
        self.name = meta["name"]
        self.columns = meta["columns"]
        self.indexes = meta["indexes"]
        self.pk = meta["rowid_col"]           # INTEGER PRIMARY KEY column, or None
        self.tree = BTree(pager, meta["root"])
        self.pager = pager
        self.encode, self.decode = make_codec([c["type"] for c in self.columns])
        self._numbers = {c["name"].lower(): i for i, c in enumerate(self.columns)}
        # A table without an INTEGER PRIMARY KEY carries its hidden row id in an
        # extra, unnameable slot at the end of each row.
        self.rowid_slot = len(self.columns) if self.pk is None else self.pk
        self.width = len(self.columns) + (self.pk is None)

    def column_number(self, name):
        return self._numbers.get(name.lower())

    def access(self, column):
        """(can this column be searched?, index to use or None for the primary key)"""
        if column == self.pk:
            return True, None
        found = [i for i in self.indexes if i["column"] == column]
        found.sort(key=lambda i: not i["unique"])
        return (True, found[0]) if found else (False, None)

    def index_tree(self, index):
        return BTree(self.pager, index["root"])

    def unpack(self, key, value):
        row = self.decode(value)
        if self.pk is None:
            row.append(key_rowid(key))
        else:
            row[self.pk] = key_rowid(key)
        return row

    def scan(self, lo=b"", hi=None):
        for key, value in self.tree.scan(lo, hi):
            yield self.unpack(key, value)

    def fetch(self, key):
        value = self.tree.get(key)
        return None if value is None else self.unpack(key, value)

    def index_rows(self, index, lo, hi):
        for key, _ in self.index_tree(index).scan(lo, hi):
            row = self.fetch(key[-8:])
            if row is None:
                raise DBError("corrupt index " + index["name"])
            yield row

    # -- writing rows
    def coerce(self, column, value):
        col = self.columns[column]
        kind = col["type"]
        if value is None:
            if col["notnull"] and column != self.pk:
                raise DBError("NOT NULL constraint failed: %s.%s" % (self.name, col["name"]))
            return None
        if kind == "int" and isinstance(value, (int, float)):
            if isinstance(value, int) or value.is_integer():
                if INT_MIN <= value <= INT_MAX:
                    return int(value)
                raise DBError("integer out of range for %s.%s" % (self.name, col["name"]))
        elif kind == "real" and isinstance(value, (int, float)):
            try:
                value = float(value)
            except OverflowError:
                raise DBError("number out of range for %s.%s" % (self.name, col["name"]))
            if value == value:
                return value
        elif kind == "text" and isinstance(value, str):
            try:
                value.encode()
            except UnicodeEncodeError:
                raise DBError("text is not valid Unicode")
            return value
        raise DBError("type mismatch: %s.%s is %s, got %r" % (self.name, col["name"], kind, value))

    def _key(self, index, row, rowid):
        col = index["column"]
        return index_key(row[col], self.columns[col]["type"]) + rowid_key(rowid)

    def _check_unique(self, index, row):
        col = index["column"]
        if index["unique"] and row[col] is not None:
            prefix = index_key(row[col], self.columns[col]["type"])
            for _ in self.index_tree(index).scan(prefix, prefix + AFTER):
                raise DBError("UNIQUE constraint failed: %s.%s" % (self.name, self.columns[col]["name"]))

    def _payload(self, row):
        if self.pk is None:
            return self.encode(row)
        stored = row[:]
        stored[self.pk] = None          # already in the key
        return self.encode(stored)

    def _claim(self, rowid):
        if self.tree.get(rowid_key(rowid)) is not None:
            raise DBError("UNIQUE constraint failed: %s.%s" % (self.name, self.columns[self.pk]["name"]))

    def insert(self, row):
        rowid = None if self.pk is None else row[self.pk]
        if rowid is None:
            last = self.tree.last_key()
            rowid = 1 if last is None else key_rowid(last) + 1
            if rowid > INT_MAX:
                raise DBError("no more row ids")
            if self.pk is not None:
                row[self.pk] = rowid
        else:
            self._claim(rowid)
        for index in self.indexes:
            self._check_unique(index, row)
        self.tree.put(rowid_key(rowid), self._payload(row))
        for index in self.indexes:
            self.index_tree(index).put(self._key(index, row, rowid), b"")

    def delete(self, rowid, row):
        self.tree.delete(rowid_key(rowid))
        for index in self.indexes:
            self.index_tree(index).delete(self._key(index, row, rowid))

    def update(self, rowid, old, new):
        new_rowid = rowid
        if self.pk is not None:
            new_rowid = new[self.pk]
            if new_rowid is None:
                raise DBError("primary key cannot be NULL")
            if new_rowid != rowid:
                self._claim(new_rowid)
        for index in self.indexes:
            col = index["column"]
            if old[col] == new[col] and rowid == new_rowid:
                continue
            tree = self.index_tree(index)
            tree.delete(self._key(index, old, rowid))
            if old[col] != new[col]:
                self._check_unique(index, new)
            tree.put(self._key(index, new, new_rowid), b"")
        if new_rowid != rowid:
            self.tree.delete(rowid_key(rowid))
        self.tree.put(rowid_key(new_rowid), self._payload(new))


class Database:
    def __init__(self, path, cache_pages=4096, fs=None):
        self.pager = Pager(path, cache_pages, fs)
        self.catalog = BTree(self.pager, CATALOG_ROOT)
        self.tables = {}
        self.explicit = False
        self.closed = False
        self._parsed = OrderedDict()
        if self.pager.is_new:
            self.pager.begin()
            self.pager.cache[0] = Header(1, 0)
            self.pager.dirty.add(0)
            BTree.create(self.pager)
            self.pager.commit()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self):
        """Close the file. An open transaction is rolled back."""
        if not self.closed:
            self.closed = True
            self.pager.close()

    # ------------------------------------------------------------- execution
    def execute(self, text, params=()):
        if self.closed:
            raise DBError("database is closed")
        if self.pager.broken:
            raise DBError("a previous commit or rollback failed; reopen the database")
        stmt, nparams = self._parse(text)
        params = tuple(params)
        if len(params) != nparams:
            raise DBError("statement needs %d parameter(s), got %d" % (nparams, len(params)))
        for p in params:
            type_of(p)
        kind = stmt[0]
        if kind == "begin":
            if self.explicit:
                raise DBError("a transaction is already open")
            self.pager.begin()
            self.explicit = True
            return Result()
        if kind in ("commit", "rollback"):
            if not self.explicit:
                raise DBError("no transaction is open")
            self.explicit = False
            if kind == "commit":
                self.pager.commit()
            else:
                self.pager.rollback()
                self.tables.clear()
            return Result()
        if kind in ("select", "explain"):
            self.pager.trim()
            return getattr(self, "_" + kind)(stmt[1], params)
        with self._atomic():
            return getattr(self, "_" + kind)(params, *stmt[1:])

    def executemany(self, text, rows):
        """Run one statement for each parameter tuple, all or nothing."""
        total = 0
        with self.transaction():
            for params in rows:
                total += self.execute(text, params).rowcount
        return Result(rowcount=total)

    @contextmanager
    def transaction(self):
        if self.explicit:           # join the transaction that is already open
            yield self
            return
        self.execute("BEGIN")
        try:
            yield self
        except BaseException:
            if self.explicit and not self.pager.broken:
                self.execute("ROLLBACK")
            raise
        else:
            if self.explicit:
                self.execute("COMMIT")

    @contextmanager
    def _atomic(self):
        """Make one writing statement all-or-nothing."""
        pager = self.pager
        if not self.explicit:
            pager.begin()
        else:
            pager.savepoint()
        try:
            yield
        except BaseException:
            self.tables.clear()
            if self.explicit:
                pager.rollback_statement()
            else:
                pager.rollback()
            raise
        if self.explicit:
            pager.release()
            pager.trim()
        else:
            pager.commit()

    def _parse(self, text):
        found = self._parsed.get(text)
        if found is None:
            found = self._parsed[text] = sql.parse(text)
            if len(self._parsed) > 256:
                self._parsed.popitem(last=False)
        return found

    # --------------------------------------------------------------- catalog
    def table(self, name):
        low = name.lower()
        found = self.tables.get(low)
        if found is None:
            raw = self.catalog.get(low.encode())
            if raw is None:
                raise DBError("no such table: " + name)
            found = self.tables[low] = Table(self.pager, json.loads(raw))
        return found

    def table_names(self):
        return [json.loads(v)["name"] for _, v in self.catalog.scan()]

    def _save(self, meta):
        self.catalog.put(meta["name"].lower().encode(), json.dumps(meta).encode())
        self.tables.pop(meta["name"].lower(), None)

    def _find_index(self, name):
        for table_name in self.table_names():
            table = self.table(table_name)
            for index in table.indexes:
                if index["name"].lower() == name.lower():
                    return table, index
        return None, None

    def _create_table(self, params, name, columns, if_not_exists):
        if self.catalog.get(name.lower().encode()) is not None:
            if if_not_exists:
                return Result()
            raise DBError("table %s already exists" % name)
        if len({c["name"].lower() for c in columns}) != len(columns):
            raise DBError("duplicate column name")
        keys = [i for i, c in enumerate(columns) if c["pk"]]
        if len(keys) > 1:
            raise DBError("only single-column primary keys are supported")
        rowid_col = keys[0] if keys and columns[keys[0]]["type"] == "int" else None
        for c in columns:
            c["notnull"] = c["notnull"] or c["pk"]
        meta = {"name": name, "columns": columns, "rowid_col": rowid_col,
                "root": BTree.create(self.pager).root, "indexes": []}
        for i, c in enumerate(columns):
            if (c["unique"] or c["pk"]) and i != rowid_col:
                meta["indexes"].append({"name": "_auto_%s_%s" % (name, c["name"]), "column": i,
                                        "unique": True, "root": BTree.create(self.pager).root})
        self._save(meta)
        return Result()

    def _create_index(self, params, name, table_name, column, unique, if_not_exists):
        if self._find_index(name)[1] is not None:
            if if_not_exists:
                return Result()
            raise DBError("index %s already exists" % name)
        table = self.table(table_name)
        col = table.column_number(column)
        if col is None:
            raise DBError("no such column: " + column)
        kind = table.columns[col]["type"]
        keys = sorted(index_key(table.unpack(k, v)[col], kind) + k for k, v in table.tree.scan())
        if unique:
            for a, b in zip(keys, keys[1:]):
                if a[:-8] == b[:-8] and a[:-8] != b"\x00":
                    raise DBError("UNIQUE constraint failed: %s.%s has duplicates" % (table.name, column))
        tree = BTree.create(self.pager)
        for key in keys:                # sorted input fills the pages completely
            tree.put(key, b"")
        table.meta["indexes"].append({"name": name, "column": col, "unique": unique, "root": tree.root})
        self._save(table.meta)
        return Result()

    def _drop_table(self, params, name, if_exists):
        if self.catalog.get(name.lower().encode()) is None:
            if if_exists:
                return Result()
            raise DBError("no such table: " + name)
        table = self.table(name)
        for index in table.indexes:
            table.index_tree(index).destroy()
        table.tree.destroy()
        self.catalog.delete(name.lower().encode())
        del self.tables[name.lower()]
        return Result()

    def _drop_index(self, params, name, if_exists):
        table, index = self._find_index(name)
        if index is None:
            if if_exists:
                return Result()
            raise DBError("no such index: " + name)
        if index["name"].startswith("_auto_"):
            raise DBError("this index enforces a constraint and cannot be dropped")
        table.index_tree(index).destroy()
        table.meta["indexes"].remove(index)
        self._save(table.meta)
        return Result()

    # ---------------------------------------------------------------- writes
    def _insert(self, params, table_name, columns, rows):
        table = self.table(table_name)
        if columns is None:
            numbers = list(range(len(table.columns)))
        else:
            numbers = [table.column_number(c) for c in columns]
            if None in numbers:
                raise DBError("no such column: " + columns[numbers.index(None)])
            if len(set(numbers)) != len(numbers):
                raise DBError("column listed twice")
        compiler = Compiler(Scope([]), params)
        for values in rows:
            if len(values) != len(numbers):
                raise DBError("expected %d values, got %d" % (len(numbers), len(values)))
            row = [None] * len(table.columns)
            for n, e in zip(numbers, values):
                row[n] = compiler.compile(e)[0](())
            table.insert([table.coerce(i, v) for i, v in enumerate(row)])
        return Result(rowcount=len(rows))

    def _matching(self, table, where, params):
        """(rowid, row) pairs to modify, collected first so that changing them
        cannot affect the search."""
        scope = Scope([(table.name, table)])
        ref = {"table": table.name, "alias": table.name, "kind": "inner", "on": None, "noindex": False}
        slot = table.rowid_slot
        return [(row[slot], row[:]) for row in Join(scope, [ref], where, params).rows()]

    def _delete(self, params, table_name, where):
        table = self.table(table_name)
        found = self._matching(table, where, params)
        for rowid, row in found:
            table.delete(rowid, row)
        return Result(rowcount=len(found))

    def _update(self, params, table_name, sets, where):
        table = self.table(table_name)
        compiler = Compiler(Scope([(table.name, table)]), params)
        changes = []
        for name, e in sets:
            col = table.column_number(name)
            if col is None:
                raise DBError("no such column: " + name)
            changes.append((col, compiler.compile(e)[0]))
        found = self._matching(table, where, params)
        for rowid, old in found:
            new = old[:]
            for col, fn in changes:
                new[col] = table.coerce(col, fn(old))
            table.update(rowid, old, new)
        return Result(rowcount=len(found))

    # --------------------------------------------------------------- queries
    def _plan(self, q, params):
        scope = Scope([(ref["alias"], self.table(ref["table"])) for ref in q["from"]])
        return scope, Join(scope, q["from"], q["where"], params)

    def _explain(self, q, params):
        _, join = self._plan(q, params)
        lines = join.describe()
        if q["order"]:
            lines.append("SORT")
        return Result(["plan"], [(line,) for line in lines])

    def _select(self, q, params):
        scope, join = self._plan(q, params)
        items = []
        for item in q["items"]:
            if item[0] == "expr":
                items.append((item[1], item[2]))
                continue
            matched = False
            for alias, table, _ in scope.bindings:
                if item[1] is None or item[1].lower() == alias:
                    matched = True
                    items += [(("col", alias, c["name"]), c["name"]) for c in table.columns]
            if not matched:
                raise DBError("nothing to expand for *")
        labels = [label for _, label in items]

        aggregated = any(_has_aggregate(e) for e, _ in items)
        aggregates = [] if aggregated else None
        compiler = Compiler(scope, params, aggregates)
        outputs = [compiler.compile(e)[0] for e, _ in items]
        limit = _count(q["limit"], params, "LIMIT")
        offset = _count(q["offset"], params, "OFFSET") or 0

        if aggregated:
            values = _aggregate(aggregates, join.rows())
            rows = [tuple(fn(values) for fn in outputs)]
        else:
            order = []                  # (function(source_row, output_row), descending)
            for e, descending in q["order"]:
                position = None
                if e[0] == "lit" and type(e[1]) is int:
                    if not 1 <= e[1] <= len(items):
                        raise DBError("ORDER BY position is out of range")
                    position = e[1] - 1
                elif e[0] == "col" and e[1] is None:
                    names = [label.lower() for label in labels]
                    if names.count(e[2].lower()) == 1:
                        position = names.index(e[2].lower())
                if position is None:
                    fn = Compiler(scope, params).compile(e)[0]
                    order.append((lambda src, out, fn=fn: fn(src), descending))
                else:
                    order.append((lambda src, out, p=position: out[p], descending))
            if not order:
                produced = (tuple(fn(r) for fn in outputs) for r in join.rows())
                stop = None if limit is None else offset + limit
                return Result(labels, islice(produced, offset, stop))
            keyed = []
            for r in join.rows():
                out = tuple(fn(r) for fn in outputs)
                keyed.append(([fn(r, out) for fn, _ in order], out))
            for i in range(len(order) - 1, -1, -1):     # stable multi-key sort
                keyed.sort(key=lambda kv: (0, 0) if kv[0][i] is None else (1, kv[0][i]),
                           reverse=order[i][1])
            rows = [out for _, out in keyed]
        return Result(labels, rows[offset:None if limit is None else offset + limit])

    # ----------------------------------------------------------- diagnostics
    def check(self):
        """Verify every tree, every index entry and that no page is leaked."""
        self.pager.trim()
        used = {0}
        self.catalog.check(used)
        for name in self.table_names():
            table = self.table(name)
            table.tree.check(used)
            for index in table.indexes:
                tree = table.index_tree(index)
                tree.check(used)
                col = index["column"]
                kind = table.columns[col]["type"]
                expected = sorted(index_key(table.unpack(k, v)[col], kind) + k
                                  for k, v in table.tree.scan())
                if [k for k, _ in tree.scan()] != expected:
                    raise DBError("index %s does not match its table" % index["name"])
        pno = self.pager.header.free_head
        while pno:
            if pno in used:
                raise DBError("free page %d is also in use" % pno)
            used.add(pno)
            pno = self.pager.get(pno).next
        count = self.pager.header.page_count
        if used != set(range(count)):
            raise DBError("%d page(s) leaked or out of range" % len(used ^ set(range(count))))
        return "ok"


def _count(e, params, what):
    if e is None:
        return None
    v = Compiler(Scope([]), params).compile(e)[0](())
    if type(v) is not int:
        raise DBError(what + " must be an integer")
    return None if v < 0 else v


def _has_aggregate(e):
    if isinstance(e, tuple):
        if e and e[0] == "agg":
            return True
        return bool(e) and e[0] != "lit" and any(_has_aggregate(x) for x in e[1:])
    return isinstance(e, list) and any(_has_aggregate(x) for x in e)


def _aggregate(aggregates, rows):
    count = [0] * len(aggregates)
    total = [None] * len(aggregates)
    for row in rows:
        for i, (name, fn) in enumerate(aggregates):
            v = 1 if fn is None else fn(row)
            if v is None:
                continue
            count[i] += 1
            t = total[i]
            if t is None:
                total[i] = v
            elif name in ("sum", "avg"):
                total[i] = t + v
            elif name == "min" and v < t or name == "max" and v > t:
                total[i] = v
    out = []
    for i, (name, _) in enumerate(aggregates):
        if name == "count":
            out.append(count[i])
        elif name == "avg":
            out.append(None if not count[i] else total[i] / count[i])
        else:
            out.append(total[i])
    return out
