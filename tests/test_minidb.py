"""Run with:  python -m unittest discover -s tests"""
import os
import random
import signal
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from minidb import Database, DBError              # noqa: E402
from minidb.btree import BTree                    # noqa: E402
from minidb.pager import Pager                    # noqa: E402


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "t.db")
        self.db = None

    def tearDown(self):
        if self.db:
            self.db.close()
        self.tmp.cleanup()

    def open(self, **kw):
        if self.db:
            self.db.close()
        self.db = Database(self.path, **kw)
        return self.db

    def q(self, sql, *params):
        return self.db.execute(sql, params).rows


class SQLTests(Base):
    def setUp(self):
        super().setUp()
        self.open()
        self.q("CREATE TABLE u(id INTEGER PRIMARY KEY, name TEXT NOT NULL, email TEXT UNIQUE, score REAL)")
        self.q("INSERT INTO u VALUES (1,'ann','a@x',1.5),(2,'bob','b@x',NULL),(3,'cat',NULL,3)")

    def test_where_and_nulls(self):
        self.assertEqual(self.q("SELECT id FROM u WHERE score > 1"), [(1,), (3,)])
        self.assertEqual(self.q("SELECT id FROM u WHERE NOT score > 1"), [])
        self.assertEqual(self.q("SELECT id FROM u WHERE score IS NULL OR email IS NULL"), [(2,), (3,)])
        self.assertEqual(self.q("SELECT id FROM u WHERE name LIKE 'A%'"), [(1,)])
        self.assertEqual(self.q("SELECT id FROM u WHERE id IN (3, 1, 9)"), [(1,), (3,)])

    def test_update_delete_restart(self):
        self.assertEqual(self.db.execute("UPDATE u SET score = id * 2 WHERE id >= 2").rowcount, 2)
        self.assertEqual(self.db.execute("DELETE FROM u WHERE id = 1").rowcount, 1)
        self.open()
        self.assertEqual(self.q("SELECT * FROM u"), [(2, "bob", "b@x", 4.0), (3, "cat", None, 6.0)])
        self.assertEqual(self.db.check(), "ok")

    def test_failed_statement_leaves_nothing_behind(self):
        with self.assertRaisesRegex(DBError, "UNIQUE"):
            self.q("INSERT INTO u VALUES (10,'x','x@x',1),(11,'y','a@x',1)")
        self.q("BEGIN")
        self.q("INSERT INTO u VALUES (20,'kept','k@x',1)")
        with self.assertRaisesRegex(DBError, "NOT NULL"):
            self.q("INSERT INTO u VALUES (21,'z','z@x',1),(22,NULL,'n@x',1)")
        with self.assertRaisesRegex(DBError, "UNIQUE"):
            self.q("UPDATE u SET email = 'same'")
        self.q("COMMIT")
        self.assertEqual(self.q("SELECT id FROM u"), [(1,), (2,), (3,), (20,)])
        self.assertEqual(self.q("SELECT id FROM u WHERE email = 'a@x'"), [(1,)])
        self.assertEqual(self.db.check(), "ok")

    def test_transactions_and_ddl_rollback(self):
        self.q("BEGIN")
        self.q("CREATE TABLE v(a TEXT)")
        self.q("INSERT INTO v VALUES ('q')")
        self.q("DROP TABLE u")
        self.q("ROLLBACK")
        self.assertEqual(self.db.table_names(), ["u"])
        self.assertEqual(len(self.q("SELECT * FROM u")), 3)
        self.assertEqual(self.db.check(), "ok")

    def test_uncommitted_transaction_lost_on_close(self):
        self.q("BEGIN")
        self.q("DELETE FROM u")
        self.open()
        self.assertEqual(len(self.q("SELECT * FROM u")), 3)

    def test_joins(self):
        self.q("CREATE TABLE o(uid INTEGER, amt INTEGER)")
        self.q("INSERT INTO o VALUES (1,5),(1,7),(3,9),(NULL,1)")
        expect = [("ann", 5), ("ann", 7), ("bob", None), ("cat", 9)]
        left = "SELECT name, amt FROM u LEFT JOIN o ON o.uid = u.id ORDER BY name, amt"
        self.assertIn("HASH JOIN", self.q("EXPLAIN " + left)[1][0])
        self.assertEqual(self.q(left), expect)
        self.q("CREATE INDEX o_uid ON o(uid)")
        self.assertIn("INDEX o_uid", self.q("EXPLAIN " + left)[1][0])
        self.assertEqual(self.q(left), expect)
        self.assertEqual(self.q("SELECT u.name, o.amt FROM u, o WHERE u.id = o.uid AND o.amt > 6"),
                         [("ann", 7), ("cat", 9)])

    def test_planner_edges(self):
        for sql, want in [("id = 2.0", [2]), ("id = 2.5", []), ("id > 1.5", [2, 3]),
                          ("id < 99999999999999999999", [1, 2, 3]), ("id = NULL", []),
                          ("id >= 2 AND id <= 2", [2]), ("2 < id", [3])]:
            self.assertEqual([r[0] for r in self.q("SELECT id FROM u WHERE " + sql)], want, sql)

    def test_errors(self):
        for bad in ["SELEC 1", "SELECT nope FROM u", "SELECT * FROM nope", "SELECT id FROM u WHERE name > 1",
                    "INSERT INTO u VALUES ('a','b','c',1)", "INSERT INTO u VALUES (1,'b','c',1)",
                    "COMMIT", "SELECT id, COUNT(*) FROM u"]:
            with self.assertRaises(DBError, msg=bad):
                self.q(bad)
        self.assertEqual(self.db.check(), "ok")

    def test_long_values_and_free_list(self):
        big = "é" * 20000
        self.q("CREATE TABLE b(id INTEGER PRIMARY KEY, body TEXT)")
        for i in range(50):
            self.q("INSERT INTO b VALUES (?, ?)", i, big + str(i))
        self.open()
        self.assertEqual(self.q("SELECT body FROM b WHERE id = 7"), [(big + "7",)])
        pages = self.db.pager.header.page_count
        self.q("DELETE FROM b")
        for i in range(50):
            self.q("INSERT INTO b VALUES (?, ?)", i, big + str(i))
        self.assertLessEqual(self.db.pager.header.page_count, pages)
        self.assertEqual(self.db.check(), "ok")

    def test_second_connection_is_locked_out(self):
        with self.assertRaisesRegex(DBError, "locked"):
            Database(self.path)


class BTreeFuzz(Base):
    def test_against_dict(self):
        for seed in range(6):
            rng = random.Random(seed)
            pager = Pager(os.path.join(self.tmp.name, "b%d" % seed), cache_pages=16)
            pager.begin()
            from minidb.pager import Header
            pager.cache[0] = Header(1, 0)
            pager.dirty.add(0)
            tree = BTree.create(pager)
            model = {}

            def key():
                n = rng.choice([4, 8, 8, 40, 300, 512])
                return rng.randrange(3000).to_bytes(4, "big").rjust(n, b"k")

            for step in range(6000):
                if rng.random() < (0.65 if step % 2000 < 1000 else 0.25):
                    k = key()
                    v = bytes([step % 251]) * rng.choice([0, 3, 20, 400, 512, 513, 9000])
                    tree.put(k, v)
                    model[k] = v
                else:
                    k = rng.choice(list(model)) if model and rng.random() < 0.9 else key()
                    self.assertEqual(tree.delete(k), model.pop(k, None) is not None)
                if step % 500 == 499:
                    pager.commit()
                    pager.drop_cache()
                    tree.check({0})
                    self.assertEqual(list(tree.scan()), sorted(model.items()))
                    lo, hi = sorted([key(), key()])
                    self.assertEqual([k for k, _ in tree.scan(lo, hi)],
                                     sorted(k for k in model if lo <= k < hi))
                    pager.begin()
            for k in list(model):
                tree.delete(k)
            self.assertEqual(list(tree.scan()), [])
            self.assertEqual(tree.check({0}), 1)
            pager.commit()
            pager.close()


class AgainstSQLite(Base):
    """Random statements must give the same answers and errors as SQLite."""

    def test_differential(self):
        for seed in range(12):
            self.run_seed(seed)

    def run_seed(self, seed):
        rng = random.Random(seed)
        path = os.path.join(self.tmp.name, "d%d.db" % seed)
        db = Database(path, cache_pages=16)
        ref = sqlite3.connect(":memory:", isolation_level=None)
        setup = ["CREATE TABLE a(id INTEGER PRIMARY KEY, x INTEGER, s TEXT, r REAL)",
                 "CREATE TABLE b(k INTEGER, v TEXT UNIQUE, w INTEGER NOT NULL)",
                 "CREATE INDEX a_x ON a(x)", "CREATE INDEX a_s ON a(s)", "CREATE INDEX b_k ON b(k)"]
        for s in setup:
            db.execute(s)
            ref.execute(s)

        def num():
            return rng.choice(["NULL"] + [str(rng.randrange(40))] * 8)

        def text():
            return rng.choice(["NULL", "'%s'" % (rng.choice("abcde") * rng.choice([1, 2, 3, 200]))])

        def cond(t):
            cols = ["id", "x", "r"] if t == "a" else ["k", "w"]
            scol = "s" if t == "a" else "v"
            c = rng.choice(cols)
            simple = rng.choice([
                "%s %s %s" % (c, rng.choice(["=", "!=", "<", "<=", ">", ">="]), num()),
                "%s = %d" % (c, rng.randrange(40)),
                "%s BETWEEN %s AND %s" % (c, num(), num()),
                "%s IN (%s, %s, %s)" % (c, num(), num(), num()),
                "%s NOT IN (%s, %s)" % (c, num(), num()),
                "%s > %s.5" % (c, rng.randrange(40)),
                "%s %s %s" % (scol, rng.choice(["=", "<", ">="]), text()),
                "%s IS %sNULL" % (c, rng.choice(["", "NOT "]))])
            if rng.random() < 0.3:
                return "(%s %s %s)" % (simple, rng.choice(["AND", "OR"]), cond(t))
            return simple

        def statement():
            roll = rng.random()
            if roll < 0.22:
                return "INSERT INTO a(x, s, r) VALUES " + ", ".join(
                    "(%s, %s, %s)" % (num(), text(), num()) for _ in range(rng.randint(1, 30)))
            if roll < 0.27:
                return "INSERT INTO a(id, x) VALUES (%d, %s), (%d, %s)" % (
                    rng.randrange(600), num(), rng.randrange(600), num())
            if roll < 0.40:
                return "INSERT INTO b VALUES (%s, %s, %s), (%s, %s, %s)" % (
                    num(), text(), num(), num(), text(), num())
            if roll < 0.48:
                t = rng.choice("ab")
                col = rng.choice({"a": ["x", "r", "s"], "b": ["k", "w", "v"]}[t])
                value = text() if col in "sv" else num()
                return "UPDATE %s SET %s = %s WHERE %s" % (t, col, value, cond(t))
            if roll < 0.50:
                return "UPDATE a SET id = id + 1000, x = x + 1 WHERE %s" % cond("a")
            if roll < 0.57:
                t = rng.choice("ab")
                return "DELETE FROM %s WHERE %s" % (t, cond(t))
            if roll < 0.60:
                return rng.choice(["BEGIN", "COMMIT", "ROLLBACK"])
            if roll < 0.75:
                return "SELECT * FROM a WHERE %s" % cond("a")
            if roll < 0.82:
                return "SELECT * FROM b WHERE %s" % cond("b")
            if roll < 0.86:
                return "SELECT COUNT(*), COUNT(x), SUM(x), MIN(s), MAX(r), AVG(x) FROM a WHERE %s" % cond("a")
            join = rng.choice(["JOIN", "LEFT JOIN"])
            on = rng.choice(["b.k = a.x", "a.id = b.k", "b.k = a.x AND b.w > 10", "b.w < a.x",
                             "b.v = a.s", "a.x = b.w"])
            left, right = rng.choice([("a", "b"), ("b", "a")])
            return "SELECT a.id, a.x, b.k, b.v, b.w FROM %s %s %s ON %s WHERE %s" % (
                left, join, right, on, cond(rng.choice("ab")))

        def outcome(run, s):
            try:
                cur = run(s)
            except (DBError, sqlite3.Error):
                return "error"
            if s.startswith("SELECT"):
                return sorted((tuple(r) for r in cur), key=repr)
            return "ok"

        for step in range(700):
            s = statement()
            got, want = outcome(db.execute, s), outcome(ref.execute, s)
            self.assertEqual(got, want, "seed %d step %d: %s" % (seed, step, s))
            if step % 100 == 99:
                self.assertEqual(db.check(), "ok")
                if not db.explicit:
                    db.close()
                    db = Database(path, cache_pages=16)
        db.close()
        ref.close()


# ----------------------------------------------------------- crash simulation
class PowerCut(BaseException):
    pass


class SimDisk:
    """A file system that only keeps what was fsynced; at a power cut each
    unsynced write independently survives, is lost, or is torn in half."""

    def __init__(self, seed=0):
        self.rng = random.Random(seed)
        self.files = {}          # name -> current bytes
        self.durable = {}        # name -> bytes as of last fsync
        self.pending = {}        # name -> unsynced operations
        self.names = set()       # directory entries that are durable
        self.countdown = None

    def tick(self):
        if self.countdown is not None:
            if self.countdown == 0:
                raise PowerCut()
            self.countdown -= 1

    def open(self, path, create=True):
        if path not in self.files:
            if not create:
                raise FileNotFoundError(path)
            self.files[path], self.durable[path], self.pending[path] = bytearray(), bytearray(), []
        return SimFile(self, path)

    def exists(self, path):
        return path in self.files

    def remove(self, path):
        self.tick()
        del self.files[path]

    def sync_dir(self, path):
        self.tick()
        self.names = set(self.files)

    @staticmethod
    def apply(buf, op):
        if op[0] == "w":
            _, off, data = op
            if len(buf) < off:
                buf.extend(bytes(off - len(buf)))
            buf[off:off + len(data)] = data
        else:
            del buf[op[1]:]
            buf.extend(bytes(op[1] - len(buf)))

    def power_cut(self):
        survivors = {}
        for name in set(self.durable):
            # an unsynced create or unlink may or may not have reached the disk
            present = name in self.files
            if present != (name in self.names) and self.rng.random() < 0.5:
                present = name in self.names
            if not present:
                continue
            buf = bytearray(self.durable[name])
            for op in self.pending[name]:
                roll = self.rng.random()
                if roll < 0.4:
                    self.apply(buf, op)
                elif roll < 0.55 and op[0] == "w":
                    self.apply(buf, ("w", op[1], op[2][:len(op[2]) // 2]))
            survivors[name] = buf
        self.files = survivors
        self.durable = {n: bytearray(b) for n, b in survivors.items()}
        self.pending = {n: [] for n in survivors}
        self.names = set(survivors)
        self.countdown = None


class SimFile:
    def __init__(self, disk, name):
        self.disk, self.name = disk, name

    def read(self, off, n):
        return bytes(self.disk.files[self.name][off:off + n])

    def size(self):
        return len(self.disk.files[self.name])

    def _op(self, op):
        self.disk.tick()
        SimDisk.apply(self.disk.files[self.name], op)
        self.disk.pending[self.name].append(op)

    def write(self, off, data):
        self._op(("w", off, bytes(data)))

    def truncate(self, size):
        self._op(("t", size))

    def sync(self):
        self.disk.tick()
        self.disk.durable[self.name] = bytearray(self.disk.files[self.name])
        self.disk.pending[self.name] = []

    def lock(self):
        pass

    def close(self):
        pass


class CrashTests(unittest.TestCase):
    """Cut the power at every kind of point; the database must come back as
    either the state before the transaction or the state after it."""

    def test_power_cuts(self):
        recovered_old = recovered_new = 0
        for trial in range(700):
            disk = SimDisk(trial)
            rng = random.Random(trial + 10000)
            db = Database("db", cache_pages=16, fs=disk)    # tiny cache forces spills
            db.execute("CREATE TABLE t(id INTEGER PRIMARY KEY, k INTEGER, pad TEXT)")
            db.execute("CREATE INDEX t_k ON t(k)")
            db.executemany("INSERT INTO t VALUES (?, ?, ?)",
                           [(i, i % 7, "p" * 300) for i in range(300)])
            snapshot = lambda d: d.execute("SELECT * FROM t").rows
            before = snapshot(db)

            def work():
                rng = random.Random(trial + 20000)      # same work on every call
                db.execute("BEGIN")
                db.execute("UPDATE t SET k = k + 100 WHERE id < ?", (rng.randrange(300),))
                db.execute("DELETE FROM t WHERE k = ?", (rng.randrange(7),))
                for i in range(1000, 1000 + rng.randrange(200)):
                    db.execute("INSERT INTO t VALUES (?, ?, ?)", (i, i, "q" * rng.randrange(900)))
                if rng.random() < 0.5:                  # evicts every dirty page
                    db.execute("SELECT COUNT(*) FROM t NOT INDEXED")
                db.execute("COMMIT")

            disk.countdown = rng.randrange(rng.choice([30, 300, 900]))
            acknowledged = False
            try:
                work()
                acknowledged = True
            except PowerCut:
                pass
            disk.power_cut()

            if rng.random() < 0.3:          # cut the power again during recovery
                disk.countdown = rng.randrange(40)
                try:
                    Database("db", cache_pages=16, fs=disk)
                except PowerCut:
                    pass
                disk.power_cut()

            db = Database("db", cache_pages=16, fs=disk)
            self.assertEqual(db.check(), "ok", trial)
            after = snapshot(db)
            if acknowledged:
                self.assertNotEqual(after, before, "committed data lost, trial %d" % trial)
            if after == before:
                recovered_old += 1
            else:
                recovered_new += 1
                # all or nothing: redo the same work on a copy without a crash
                clean = SimDisk()
                ref = Database("db", fs=clean)
                ref.execute("CREATE TABLE t(id INTEGER PRIMARY KEY, k INTEGER, pad TEXT)")
                ref.executemany("INSERT INTO t VALUES (?, ?, ?)", before)
                db = ref
                work()
                self.assertEqual(after, snapshot(ref), "partial commit, trial %d" % trial)
        self.assertGreater(recovered_old, 50)
        self.assertGreater(recovered_new, 50)

    def test_kill_9(self):
        """A real process killed mid-transaction, on the real file system."""
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "k.db")
            child = textwrap.dedent("""
                import sys; sys.path.insert(0, %r)
                from minidb import Database
                db = Database(%r, cache_pages=16)
                db.execute("CREATE TABLE t(n INTEGER, batch INTEGER)")
                batch = 0
                while True:
                    db.executemany("INSERT INTO t VALUES (?, ?)", [(i, batch) for i in range(500)])
                    print(batch, flush=True)
                    batch += 1
            """) % (ROOT, path)
            proc = subprocess.Popen([sys.executable, "-c", child], stdout=subprocess.PIPE, text=True)
            try:
                for _ in range(5):
                    last = int(proc.stdout.readline())
            finally:
                proc.send_signal(getattr(signal, "SIGKILL", signal.SIGTERM))
                proc.wait()
                proc.stdout.close()
            db = Database(path)
            count, top = db.execute("SELECT COUNT(*), MAX(batch) FROM t").rows[0]
            self.assertEqual(db.check(), "ok")
            self.assertEqual(count, (top + 1) * 500)     # only whole batches
            self.assertGreaterEqual(top, last)           # nothing acknowledged is lost
            db.close()


if __name__ == "__main__":
    unittest.main()
