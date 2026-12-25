"""Indexed lookups against full scans.   python bench.py [rows]   (default 1,000,000)

The data is loaded by one process and queried by a second one, so everything
measured afterwards has come back from disk after a restart.
"""
import os
import random
import statistics
import subprocess
import sys
import tempfile
import time

from minidb import Database


def email(i):
    return "user%07d@example.com" % i


def load(path, n):
    start = time.perf_counter()
    with Database(path) as db:
        db.execute("CREATE TABLE users(id INTEGER PRIMARY KEY, email TEXT, age INTEGER, score REAL)")
        rng = random.Random(1)
        ids = list(range(1, n + 1))
        db.executemany("INSERT INTO users VALUES (?, ?, ?, ?)",
                       ((i, email(i), rng.randrange(18, 80), rng.random() * 100) for i in ids))
        print("insert %d rows, one transaction:  %6.1f s" % (n, time.perf_counter() - start))
        start = time.perf_counter()
        db.execute("CREATE INDEX users_email ON users(email)")
        print("create index on email:            %6.1f s" % (time.perf_counter() - start))
    print("file size:                        %6.1f MB" % (os.path.getsize(path) / 1e6))


def evict(path):
    """Ask the OS to forget the file, so reads really go to the disk."""
    if not hasattr(os, "posix_fadvise"):
        return False
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
        os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
    finally:
        os.close(fd)
    return True


def timed(db, sql, params):
    before = db.pager.pages_read
    start = time.perf_counter()
    result = db.execute(sql, params)
    ms = (time.perf_counter() - start) * 1000
    return ms, result.rows, db.pager.pages_read - before


def cold(path, sql, params):
    evict(path)
    with Database(path) as db:
        ms, rows, pages = timed(db, sql, params)
    return ms, rows, pages


def fmt(ms):
    return "%9.3f ms" % ms


def query(path, n):
    rng = random.Random(2)
    print("\nAfter restart")
    print("%-34s %12s %12s %9s" % ("cold: empty caches, 1 query", "indexed", "full scan", "speed-up"))
    cases = [
        ("WHERE id = ?  (primary key)", "id = ?", lambda i: (i,)),
        ("WHERE email = ?  (secondary index)", "email = ?", lambda i: (email(i),)),
        ("100-row range on id", "id BETWEEN ? AND ?", lambda i: (i, i + 99)),
    ]
    target = n * 3 // 4
    for label, where, params in cases:
        a_ms, a_rows, a_pages = cold(path, "SELECT * FROM users WHERE " + where, params(target))
        b_ms, b_rows, b_pages = cold(path, "SELECT * FROM users NOT INDEXED WHERE " + where, params(target))
        assert a_rows == b_rows and a_rows, label
        print("%-34s %12s %12s %8.0fx    pages read: %d vs %d"
              % (label, fmt(a_ms), fmt(b_ms), b_ms / a_ms, a_pages, b_pages))

    with Database(path) as db:
        print("\n%-34s %12s %12s %9s" % ("warm: median of many queries", "indexed", "full scan", "speed-up"))
        for label, where, params in cases:
            fast, slow = [], []
            for _ in range(1000):
                i = rng.randrange(1, n - 100)
                fast.append(timed(db, "SELECT * FROM users WHERE " + where, params(i))[0])
            for _ in range(3):
                i = rng.randrange(1, n - 100)
                ms, rows, _ = timed(db, "SELECT * FROM users NOT INDEXED WHERE " + where, params(i))
                assert rows == db.execute("SELECT * FROM users WHERE " + where, params(i)).rows
                slow.append(ms)
            a, b = statistics.median(fast), statistics.median(slow)
            p99 = sorted(fast)[989]
            print("%-34s %12s %12s %8.0fx    indexed p99 %.3f ms" % (label, fmt(a), fmt(b), b / a, p99))

        print("\nWrites (each is its own durable transaction, including fsync)")
        for label, sql in [("UPDATE one row", "UPDATE users %sSET age = age + 1 WHERE email = ?"),
                           ("DELETE one row", "DELETE FROM users %sWHERE email = ?")]:
            times = [timed(db, sql % "", (email(rng.randrange(1, n)),))[0] for _ in range(100)]
            print("%-34s %12s median" % (label + " found by index", fmt(statistics.median(times))))

        print("\nWhere the index does NOT help (no statistics, so the planner still uses it)")
        low = (email(0),)
        a = timed(db, "SELECT COUNT(*) FROM users WHERE email > ?", low)
        b = timed(db, "SELECT COUNT(*) FROM users NOT INDEXED WHERE email > ?", low)
        assert a[1] == b[1]
        print("%-34s %12s %12s    index is %.1fx slower" % ("range matching every row", fmt(a[0]), fmt(b[0]), a[0] / b[0]))
        start = time.perf_counter()
        db.check()
        print("\nfull integrity check:             %6.1f s  ok" % (time.perf_counter() - start))


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "--query":
        query(sys.argv[2], int(sys.argv[3]))
    else:
        rows = int(sys.argv[1]) if len(sys.argv) > 1 else 1_000_000
        with tempfile.TemporaryDirectory(dir=".") as tmp:
            db_path = os.path.join(tmp, "bench.db")
            load(db_path, rows)
            sys.stdout.flush()
            subprocess.run([sys.executable, os.path.abspath(__file__), "--query", db_path, str(rows)],
                           check=True)
