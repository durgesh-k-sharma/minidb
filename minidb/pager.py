"""Fixed-size page storage with a page cache, a rollback journal and savepoints.

Durability protocol (the same idea as SQLite's rollback-journal mode):
  1. Before a page that existed at BEGIN is first changed, its original bytes
     are appended to <db>-journal.
  2. The journal (and its directory entry) is fsynced before the database file
     is written.
  3. COMMIT writes the dirty pages, fsyncs the database, then deletes the
     journal. Deleting the journal is the commit point.
  4. If a journal exists when the database is opened, it is played back.
"""
import os
import struct
import zlib
from collections import OrderedDict

from .errors import DBError

PAGE_SIZE = 4096
MAGIC = b"MINIDB01"
JOURNAL_MAGIC = b"MDBJRNL1"
JHEAD = struct.Struct(">8sIIII")  # magic, page size, original page count, nonce, crc


# ---------------------------------------------------------------- file access
class RealFile:
    def __init__(self, path, create):
        flags = os.O_RDWR | getattr(os, "O_BINARY", 0) | (os.O_CREAT if create else 0)
        self.f = os.fdopen(os.open(path, flags, 0o644), "r+b", buffering=0)

    def read(self, offset, n):
        self.f.seek(offset)
        out = b""
        while len(out) < n:
            chunk = self.f.read(n - len(out))
            if not chunk:
                break
            out += chunk
        return out

    def write(self, offset, data):
        self.f.seek(offset)
        view = memoryview(data)
        while view:
            view = view[self.f.write(view):]

    def truncate(self, size):
        self.f.truncate(size)

    def size(self):
        return os.fstat(self.f.fileno()).st_size

    def sync(self):
        os.fsync(self.f.fileno())

    def lock(self):
        try:
            import fcntl
        except ImportError:  # non-POSIX: no inter-process protection
            return
        try:
            fcntl.flock(self.f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise DBError("database is locked by another connection")

    def close(self):
        self.f.close()


class RealFS:
    def open(self, path, create=True):
        return RealFile(path, create)

    def exists(self, path):
        return os.path.exists(path)

    def remove(self, path):
        os.remove(path)

    def sync_dir(self, path):
        try:
            fd = os.open(os.path.dirname(os.path.abspath(path)), os.O_RDONLY)
        except OSError:  # platforms that cannot open directories
            return
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


# ----------------------------------------------------------------- page types
# B+tree nodes keep their decoded form in the cache; `size` is the exact number
# of bytes the node needs on disk, maintained incrementally.
LEAF, INTERNAL, OVERFLOW, FREE, HEADER = 1, 2, 3, 4, 5
NODE_HEAD = 7  # type(1) + cell count(2) + next leaf / first child(4)
_H = struct.Struct(">H")
_I = struct.Struct(">I")
_NH = struct.Struct(">BHI")


class Overflow(tuple):
    """Leaf value stored out of line: (total_length, first_overflow_page)."""


def val_size(v):
    return 8 if type(v) is Overflow else len(v)


class Leaf:
    __slots__ = ("keys", "vals", "next", "size")
    leaf = True

    def __init__(self, keys=None, vals=None, next=0):
        self.keys = keys if keys is not None else []
        self.vals = vals if vals is not None else []
        self.next = next
        self.recalc()

    def recalc(self):
        self.size = NODE_HEAD + sum(4 + len(k) + val_size(v) for k, v in zip(self.keys, self.vals))

    def copy(self):
        n = Leaf.__new__(Leaf)
        n.keys, n.vals, n.next, n.size = self.keys[:], self.vals[:], self.next, self.size
        return n

    def encode(self):
        out = [_NH.pack(LEAF, len(self.keys), self.next)]
        for k, v in zip(self.keys, self.vals):
            out.append(_H.pack(len(k)))
            out.append(k)
            if type(v) is Overflow:
                out.append(b"\x80\x00" + _I.pack(v[0]) + _I.pack(v[1]))
            else:
                out.append(_H.pack(len(v)))
                out.append(v)
        return b"".join(out)


class Internal:
    __slots__ = ("keys", "children", "size")
    leaf = False

    def __init__(self, keys, children):
        self.keys, self.children = keys, children
        self.recalc()

    def recalc(self):
        self.size = NODE_HEAD + sum(6 + len(k) for k in self.keys)

    def copy(self):
        n = Internal.__new__(Internal)
        n.keys, n.children, n.size = self.keys[:], self.children[:], self.size
        return n

    def encode(self):
        out = [_NH.pack(INTERNAL, len(self.keys), self.children[0])]
        for k, c in zip(self.keys, self.children[1:]):
            out.append(_H.pack(len(k)))
            out.append(k)
            out.append(_I.pack(c))
        return b"".join(out)


class OverflowPage:
    __slots__ = ("data", "next")
    CAPACITY = PAGE_SIZE - NODE_HEAD

    def __init__(self, data, next):
        self.data, self.next = data, next

    def copy(self):
        return OverflowPage(self.data, self.next)

    def encode(self):
        return _NH.pack(OVERFLOW, len(self.data), self.next) + self.data


class FreePage:
    __slots__ = ("next",)

    def __init__(self, next):
        self.next = next

    def copy(self):
        return FreePage(self.next)

    def encode(self):
        return _NH.pack(FREE, 0, self.next)


class Header:
    __slots__ = ("page_count", "free_head")
    S = struct.Struct(">8sIII")

    def __init__(self, page_count, free_head):
        self.page_count, self.free_head = page_count, free_head

    def copy(self):
        return Header(self.page_count, self.free_head)

    def encode(self):
        return self.S.pack(MAGIC, PAGE_SIZE, self.page_count, self.free_head)


def decode(buf):
    kind, n, link = _NH.unpack_from(buf)
    pos = NODE_HEAD
    if kind == LEAF:
        keys, vals = [], []
        for _ in range(n):
            klen = buf[pos] << 8 | buf[pos + 1]
            pos += 2
            keys.append(buf[pos:pos + klen])
            pos += klen
            vlen = buf[pos] << 8 | buf[pos + 1]
            pos += 2
            if vlen == 0x8000:
                vals.append(Overflow((_I.unpack_from(buf, pos)[0], _I.unpack_from(buf, pos + 4)[0])))
                pos += 8
            else:
                vals.append(buf[pos:pos + vlen])
                pos += vlen
        node = Leaf.__new__(Leaf)
        node.keys, node.vals, node.next, node.size = keys, vals, link, pos
        return node
    if kind == INTERNAL:
        keys, children = [], [link]
        for _ in range(n):
            klen = buf[pos] << 8 | buf[pos + 1]
            pos += 2
            keys.append(buf[pos:pos + klen])
            pos += klen
            children.append(_I.unpack_from(buf, pos)[0])
            pos += 4
        node = Internal.__new__(Internal)
        node.keys, node.children, node.size = keys, children, pos
        return node
    if kind == OVERFLOW:
        return OverflowPage(buf[pos:pos + n], link)
    if kind == FREE:
        return FreePage(link)
    raise DBError("corrupt page (unknown page type %d)" % kind)


# ---------------------------------------------------------------------- pager
class Pager:
    def __init__(self, path, cache_pages=4096, fs=None):
        self.path = path
        self.jpath = path + "-journal"
        self.fs = fs or RealFS()
        self.cache_pages = max(cache_pages, 16)
        self.cache = OrderedDict()
        self.dirty = set()
        self.in_txn = False
        self.journal = None
        self.sp = None          # statement savepoint: {page: copy}
        self.broken = False
        self.pages_read = 0     # pages fetched from the file (for benchmarks)
        existed = self.fs.exists(path)
        self.file = self.fs.open(path)
        try:
            self.file.lock()
            if not existed:
                self.fs.sync_dir(path)
            if self.fs.exists(self.jpath):
                self._playback()
            if self.file.size():
                raw = self.file.read(0, Header.S.size)
                if len(raw) < Header.S.size or raw[:8] != MAGIC:
                    raise DBError("not a minidb database: " + path)
                if Header.S.unpack(raw)[1] != PAGE_SIZE:
                    raise DBError("unsupported page size")
        except BaseException:
            self.file.close()
            raise

    @property
    def is_new(self):
        return self.file.size() == 0 and 0 not in self.cache

    # -- reading
    def get(self, pno):
        cache = self.cache
        node = cache.get(pno)
        if node is not None:
            cache.move_to_end(pno)
            return node
        buf = self.file.read(pno * PAGE_SIZE, PAGE_SIZE)
        if len(buf) != PAGE_SIZE:
            raise DBError("corrupt database: page %d is missing" % pno)
        self.pages_read += 1
        if pno == 0:
            _, _, count, free = Header.S.unpack_from(buf)
            node = Header(count, free)
        else:
            node = decode(buf)
        cache[pno] = node
        return node

    @property
    def header(self):
        return self.get(0)

    def trim(self):
        """Evict down to the cache limit. Only call when nobody holds a node
        they still intend to modify."""
        excess = len(self.cache) - self.cache_pages
        if excess <= 0:
            return
        for pno in list(self.cache)[:excess + self.cache_pages // 8]:
            if pno in self.dirty:
                self._flush(pno)
            del self.cache[pno]

    def drop_cache(self):
        assert not self.in_txn
        self.cache.clear()

    # -- writing
    def write(self, pno):
        """Return the node for pno, ready to be modified in place."""
        assert self.in_txn
        node = self.get(pno)
        if pno < self.orig_count and pno not in self.journaled:
            self._journal_page(pno)
        if self.sp is not None and pno not in self.sp:
            self.sp[pno] = node.copy()
        self.dirty.add(pno)
        return node

    def put(self, pno, node):
        """Replace the whole content of a page."""
        self.write(pno)
        self.cache[pno] = node

    def alloc(self, node):
        head = self.write(0)
        if head.free_head:
            pno = head.free_head
            head.free_head = self.get(pno).next
            self.put(pno, node)
        else:
            pno = head.page_count
            head.page_count += 1
            if pno < self.orig_count and pno not in self.journaled:
                self._journal_page(pno)
            self.cache[pno] = node
            self.dirty.add(pno)
        return pno

    def free(self, pno):
        head = self.write(0)
        self.put(pno, FreePage(head.free_head))
        head.free_head = pno

    def _flush(self, pno):
        self._sync_journal()
        data = self.cache[pno].encode()
        if len(data) > PAGE_SIZE:
            raise DBError("internal error: page %d overflows" % pno)
        self.file.write(pno * PAGE_SIZE, data.ljust(PAGE_SIZE, b"\0"))
        self.unsynced = True
        self.dirty.discard(pno)

    # -- journal
    def _journal_page(self, pno):
        data = self.file.read(pno * PAGE_SIZE, PAGE_SIZE)
        crc = zlib.crc32(data, zlib.crc32(struct.pack(">II", self.nonce, pno)))
        rec = struct.pack(">I", pno) + data + struct.pack(">I", crc)
        self.journal.write(self.jpos, rec)
        self.jpos += len(rec)
        self.journaled.add(pno)
        self.journal_synced = False

    def _sync_journal(self):
        if not self.journal_synced:
            self.journal.sync()
            if not self.journal_dir_synced:
                self.fs.sync_dir(self.jpath)
                self.journal_dir_synced = True
            self.journal_synced = True

    def _playback(self):
        j = self.fs.open(self.jpath, create=False)
        try:
            head = j.read(0, JHEAD.size)
            if len(head) == JHEAD.size:
                magic, psize, orig, nonce, crc = JHEAD.unpack(head)
                if magic == JOURNAL_MAGIC and psize == PAGE_SIZE and crc == zlib.crc32(head[:-4]):
                    pos = JHEAD.size
                    rec_len = PAGE_SIZE + 8
                    while True:
                        rec = j.read(pos, rec_len)
                        if len(rec) < rec_len:
                            break
                        pno = struct.unpack_from(">I", rec)[0]
                        data = rec[4:-4]
                        want = zlib.crc32(data, zlib.crc32(struct.pack(">II", nonce, pno)))
                        if struct.unpack(">I", rec[-4:])[0] != want:
                            break  # torn tail: that page was never overwritten
                        self.file.write(pno * PAGE_SIZE, data)
                        pos += rec_len
                    self.file.truncate(orig * PAGE_SIZE)
                    self.file.sync()
        finally:
            j.close()
        self.fs.remove(self.jpath)
        self.fs.sync_dir(self.jpath)

    # -- transactions
    def begin(self):
        if self.broken:
            raise DBError("a previous commit or rollback failed; reopen the database")
        assert not self.in_txn
        self.orig_count = self.header.page_count if self.file.size() else 0
        self.nonce = int.from_bytes(os.urandom(4), "big")
        self.journal = self.fs.open(self.jpath)
        self.journal.truncate(0)
        head = struct.pack(">8sIII", JOURNAL_MAGIC, PAGE_SIZE, self.orig_count, self.nonce)
        self.journal.write(0, head + struct.pack(">I", zlib.crc32(head)))
        self.jpos = JHEAD.size
        self.journaled = set()
        self.journal_synced = self.journal_dir_synced = False
        self.unsynced = False       # has the database file been written?
        self.in_txn = True

    def commit(self):
        try:
            # Cache eviction may already have written every dirty page, and
            # those writes still have to be made durable.
            if self.dirty or self.unsynced:
                self._sync_journal()
                for pno in sorted(self.dirty):
                    self._flush(pno)
                self.file.truncate(self.header.page_count * PAGE_SIZE)
                self.file.sync()
            self.journal.close()
            self.fs.remove(self.jpath)
            self.fs.sync_dir(self.jpath)
        except BaseException:
            # Outcome unknown until the journal is examined on the next open.
            self.broken = True
            raise
        self.journal = None
        self.in_txn = False
        self.sp = None
        self.trim()

    def rollback(self):
        try:
            self.journal.close()
            self._playback()
        except BaseException:
            self.broken = True
            raise
        self.journal = None
        self.cache.clear()
        self.dirty.clear()
        self.in_txn = False
        self.sp = None

    # -- statement savepoint (makes each statement atomic inside a transaction)
    def savepoint(self):
        self.sp = {}

    def release(self):
        self.sp = None

    def rollback_statement(self):
        saved, self.sp = self.sp or {}, None
        for pno, node in saved.items():
            if pno < self.orig_count and pno not in self.journaled:
                self._journal_page(pno)
            self.cache[pno] = node
            self.dirty.add(pno)
        if 0 in saved:
            count = saved[0].page_count
            for pno in [p for p in self.cache if p >= count]:
                del self.cache[pno]
                self.dirty.discard(pno)

    def close(self):
        if self.in_txn and not self.broken:
            self.rollback()
        if self.journal is not None:
            self.journal.close()
        self.file.close()
