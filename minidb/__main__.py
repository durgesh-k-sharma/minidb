"""Interactive shell:  python -m minidb path/to/file.db"""
import sys
import time

from . import Database, DBError

HELP = """End statements with ';'.
.tables  list tables      .schema  show tables and indexes
.check   verify the file  .timer   toggle timing
.quit    leave (an uncommitted transaction is rolled back)"""


def split_statements(text):
    """Split off complete statements; return (statements, unfinished_rest)."""
    out, start, i, n = [], 0, 0, len(text)
    while i < n:
        c = text[i]
        if c in "'\"":
            end = text.find(c, i + 1)
            if end < 0:
                break
            i = end
        elif text.startswith("--", i):
            end = text.find("\n", i)
            i = n if end < 0 else end
        elif c == ";":
            out.append(text[start:i])
            start = i + 1
        i += 1
    return out, text[start:]


def show(result):
    if not result.columns:
        if result.rowcount:
            print("%d row(s) changed" % result.rowcount)
        return
    cells = [["NULL" if v is None else str(v) for v in row] for row in result.rows]
    widths = [max([len(h)] + [len(r[i]) for r in cells]) for i, h in enumerate(result.columns)]
    print(" | ".join(h.ljust(w) for h, w in zip(result.columns, widths)))
    print("-+-".join("-" * w for w in widths))
    for row in cells:
        print(" | ".join(v.ljust(w) for v, w in zip(row, widths)))
    print("(%d row(s))" % len(cells))


def command(db, line, state):
    if line == ".tables":
        print("\n".join(db.table_names()))
    elif line == ".schema":
        for name in db.table_names():
            table = db.table(name)
            cols = ", ".join("%s %s%s" % (c["name"], c["type"].upper(),
                             " PRIMARY KEY" if c["pk"] else "") for c in table.columns)
            print("%s(%s)" % (table.name, cols))
            for ix in table.indexes:
                print("  %sindex %s on %s" % ("unique " if ix["unique"] else "", ix["name"],
                                            table.columns[ix["column"]]["name"]))
    elif line == ".check":
        print(db.check())
    elif line == ".timer":
        state["timer"] = not state["timer"]
    else:
        print(HELP)


def main(argv):
    if len(argv) != 1:
        print("usage: python -m minidb FILE")
        return 2
    interactive = sys.stdin.isatty()
    state = {"timer": False}
    failed = False
    try:
        db = Database(argv[0])
    except (DBError, OSError) as e:
        print("error:", e, file=sys.stderr)
        return 1
    with db:
        buffer = ""
        while True:
            try:
                line = input(("...> " if buffer.strip() else "db> ") if interactive else "")
            except EOFError:
                break
            except KeyboardInterrupt:
                print()
                buffer = ""
                continue
            if not buffer.strip() and line.strip().startswith("."):
                if line.strip() in (".quit", ".exit"):
                    break
                try:
                    command(db, line.strip(), state)
                except DBError as e:
                    print("error:", e)
                    failed = True
                continue
            statements, buffer = split_statements(buffer + line + "\n")
            for text in statements:
                if not text.strip():
                    continue
                try:
                    begin = time.perf_counter()
                    show(db.execute(text))
                    if state["timer"]:
                        print("time: %.3f ms" % ((time.perf_counter() - begin) * 1000))
                except (DBError, OSError, RecursionError) as e:
                    print("error:", e)
                    failed = True
    return 1 if failed and not interactive else 0


sys.exit(main(sys.argv[1:]))
