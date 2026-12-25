# minidb

A small relational database in pure Python: 4 KB pages, B+tree tables and
indexes, a SQL subset, joins and transactions. No third-party packages.
Tested with Python 3.13 on Linux.

```bash
python -m minidb shop.db                     # interactive shell (.help)
python -m unittest discover -s tests         # about 30 s
python bench.py                              # 1,000,000 rows, about 1 minute
```

```python
from minidb import Database

with Database("shop.db") as db:
    db.execute("CREATE TABLE IF NOT EXISTS items(id INTEGER PRIMARY KEY, name TEXT, price REAL)")
    with db.transaction():
        db.execute("INSERT INTO items(name, price) VALUES (?, ?)", ("pen", 12.5))
    print(db.execute("SELECT * FROM items WHERE id = ?", (1,)).rows)
```

## SQL supported

| Area | Syntax |
|---|---|
| Tables | `CREATE TABLE [IF NOT EXISTS]`, `DROP TABLE`; types `INTEGER`, `REAL`, `TEXT`; `PRIMARY KEY`, `NOT NULL`, `UNIQUE` |
| Indexes | `CREATE [UNIQUE] INDEX name ON table(column)`, `DROP INDEX` |
| Rows | `INSERT ... VALUES (...), (...)`, `UPDATE ... SET ... WHERE`, `DELETE FROM ... WHERE` |
| Queries | `SELECT` with `WHERE`, `ORDER BY`, `LIMIT`/`OFFSET`, `COUNT SUM MIN MAX AVG` |
| Conditions | `= != < <= > >=`, `AND OR NOT`, `IN (list)`, `BETWEEN`, `LIKE`, `IS [NOT] NULL`, `+ - * / %` |
| Joins | inner, `LEFT JOIN`, `CROSS JOIN`, comma joins |
| Transactions | `BEGIN`, `COMMIT`, `ROLLBACK` |
| Inspection | `EXPLAIN SELECT ...`; `FROM t NOT INDEXED` forces a full scan |

Column types are strict: comparing text with a number is an error.

## How it works

| File | Job |
|---|---|
| `pager.py` | fixed-size pages, page cache, free list, rollback journal |
| `btree.py` | B+tree with split, merge and redistribution; long values use overflow pages |
| `encoding.py` | keys whose byte order equals value order; row format |
| `sql.py`, `expr.py` | parser; typed expressions with SQL `NULL` logic |
| `plan.py` | picks an index, hash join or scan per table |
| `database.py` | catalog, constraints, statements, transactions |

A table is a B+tree keyed by row id (an `INTEGER PRIMARY KEY` is the row id).
A secondary index is another B+tree keyed by (value, row id).

**Durability.** Original page images go to `<db>-journal` and are fsynced
before the database file is touched. Commit fsyncs the database and then
deletes the journal. A journal found at open time is played back. Keep the
journal next to its database if you copy files after a crash.

**Atomicity.** Each statement is all-or-nothing, also inside a transaction: a
failed statement is undone and the transaction stays open.

**Isolation.** One connection per file, enforced with a file lock (POSIX only),
so transactions never run concurrently. A `Database` object is not thread-safe.

## Limits

- No `GROUP BY`, subqueries, `ALTER TABLE`, composite keys or multi-column indexes.
- Tables are joined in the order written. Put the most selective one first.
- No statistics: an index is used even when a scan would be faster (the
  benchmark measures this case).
- `ORDER BY` always sorts in memory, and `UPDATE`/`DELETE` hold the matching rows in memory.
- Indexed text is limited to about 500 bytes.
- Crash safety was tested with simulated power cuts and `kill -9`, not by
  cutting power to real hardware.
