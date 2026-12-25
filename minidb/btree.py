"""B+tree mapping byte-string keys to byte-string values.

All values live in the leaves, leaves are linked left to right for range scans,
and the root keeps the same page number for the life of the tree.
"""
from bisect import bisect_left, bisect_right

from .errors import DBError
from .pager import NODE_HEAD, PAGE_SIZE, Internal, Leaf, Overflow, OverflowPage, val_size

MAX_KEY = 512        # keeps every cell under 1/3 of a page, so splits always fit
MAX_INLINE = 512     # larger values go to overflow pages
MIN_FILL = PAGE_SIZE // 4


class BTree:
    def __init__(self, pager, root):
        self.pager = pager
        self.root = root

    @classmethod
    def create(cls, pager):
        return cls(pager, pager.alloc(Leaf()))

    # -- values
    def _store(self, value):
        if len(value) <= MAX_INLINE:
            return value
        cap = OverflowPage.CAPACITY
        nxt = 0
        for start in range((len(value) - 1) // cap * cap, -1, -cap):
            nxt = self.pager.alloc(OverflowPage(value[start:start + cap], nxt))
        return Overflow((len(value), nxt))

    def _load(self, v):
        if type(v) is not Overflow:
            return v
        parts, pno = [], v[1]
        while pno:
            page = self.pager.get(pno)
            parts.append(page.data)
            pno = page.next
        return b"".join(parts)

    def _discard(self, v):
        if type(v) is Overflow:
            pno = v[1]
            while pno:
                nxt = self.pager.get(pno).next
                self.pager.free(pno)
                pno = nxt

    # -- reading
    def _leaf_for(self, key):
        get = self.pager.get
        node = get(self.root)
        while not node.leaf:
            node = get(node.children[bisect_right(node.keys, key)])
        return node

    def get(self, key):
        self.pager.trim()
        node = self._leaf_for(key)
        i = bisect_left(node.keys, key)
        if i < len(node.keys) and node.keys[i] == key:
            return self._load(node.vals[i])
        return None

    def scan(self, lo=b"", hi=None):
        """Yield (key, value) for lo <= key < hi in key order."""
        self.pager.trim()
        node = self._leaf_for(lo)
        i = bisect_left(node.keys, lo)
        while True:
            keys = node.keys
            end = len(keys) if hi is None else bisect_left(keys, hi)
            vals = node.vals
            while i < end:
                v = vals[i]
                yield keys[i], (self._load(v) if type(v) is Overflow else v)
                i += 1
            if end < len(keys) or not node.next:
                return
            self.pager.trim()
            node = self.pager.get(node.next)
            i = 0

    def last_key(self):
        node = self.pager.get(self.root)
        while not node.leaf:
            node = self.pager.get(node.children[-1])
        # Deletes rebalance, so only an empty tree has an empty rightmost leaf.
        return node.keys[-1] if node.keys else None

    # -- writing
    def put(self, key, value):
        if len(key) > MAX_KEY:
            raise DBError("indexed value is too long (limit is about %d bytes)" % (MAX_KEY - 12))
        self.pager.trim()
        self._put(self.root, key, value)
        self._fix_root()

    def _put(self, pno, key, value):
        node = self.pager.get(pno)
        if node.leaf:
            node = self.pager.write(pno)
            i = bisect_left(node.keys, key)
            if i < len(node.keys) and node.keys[i] == key:
                old = node.vals[i]
                self._discard(old)
                v = node.vals[i] = self._store(value)
                node.size += val_size(v) - val_size(old)
            else:
                v = self._store(value)
                node.keys.insert(i, key)
                node.vals.insert(i, v)
                node.size += 4 + len(key) + val_size(v)
            return i == len(node.keys) - 1 and not node.next  # appended at far right
        i = bisect_right(node.keys, key)
        appended = self._put(node.children[i], key, value)
        self._fix(pno, i, appended)
        return appended

    def delete(self, key):
        self.pager.trim()
        found = self._delete(self.root, key)
        if found:
            self._fix_root()
        return found

    def _delete(self, pno, key):
        node = self.pager.get(pno)
        if node.leaf:
            i = bisect_left(node.keys, key)
            if i == len(node.keys) or node.keys[i] != key:
                return False
            node = self.pager.write(pno)
            v = node.vals.pop(i)
            node.keys.pop(i)
            node.size -= 4 + len(key) + val_size(v)
            self._discard(v)
            return True
        i = bisect_right(node.keys, key)
        found = self._delete(node.children[i], key)
        if found:
            self._fix(pno, i, False)
        return found

    # -- balancing
    def _fix(self, pno, i, appended):
        """Repair child i of page pno if it became too big or too small."""
        pager = self.pager
        parent = pager.get(pno)
        child = pager.get(parent.children[i])
        if child.size > PAGE_SIZE:
            cpno = parent.children[i]
            child = pager.write(cpno)
            sep, right = self._split(child, appended)
            rpno = pager.alloc(right)
            if child.leaf:
                child.next = rpno
            parent = pager.write(pno)
            parent.keys.insert(i, sep)
            parent.children.insert(i + 1, rpno)
            parent.recalc()
        elif child.size < MIN_FILL and not appended and len(parent.children) > 1:
            j = i - 1 if i > 0 else 0              # merge pair (j, j + 1)
            lpno, rpno = parent.children[j], parent.children[j + 1]
            left, right = pager.write(lpno), pager.write(rpno)
            parent = pager.write(pno)
            if left.leaf:
                left.keys += right.keys
                left.vals += right.vals
                left.next = right.next
            else:
                left.keys += [parent.keys[j]] + right.keys
                left.children += right.children
            left.recalc()
            if left.size <= PAGE_SIZE:             # merge
                del parent.keys[j]
                del parent.children[j + 1]
                pager.free(rpno)
            else:                                  # redistribute
                sep, new_right = self._split(left, False)
                if left.leaf:
                    left.next = rpno
                pager.put(rpno, new_right)
                parent.keys[j] = sep
            parent.recalc()

    @staticmethod
    def _split(node, appended):
        """Cut the upper part off `node`; return (separator, new right node)."""
        keys = node.keys
        if appended and node.leaf:
            m = len(keys) - 1          # sequential inserts leave full pages behind
        else:
            half, acc, m = (node.size - NODE_HEAD) // 2, 0, 0
            for m, k in enumerate(keys):
                acc += (4 + len(k) + val_size(node.vals[m])) if node.leaf else 6 + len(k)
                if acc >= half:
                    break
            m = max(1, min(m + (1 if node.leaf else 0), len(keys) - (1 if node.leaf else 2)))
        if node.leaf:
            right = Leaf(keys[m:], node.vals[m:], node.next)
            del keys[m:], node.vals[m:]
            sep = right.keys[0]
        else:
            sep = keys[m]
            right = Internal(keys[m + 1:], node.children[m + 1:])
            del keys[m:], node.children[m + 1:]
        node.recalc()
        return sep, right

    def _fix_root(self):
        pager = self.pager
        root = pager.get(self.root)
        if root.size > PAGE_SIZE:
            # Move the root's content down one level, then split that child.
            left = pager.write(self.root).copy()
            lpno = pager.alloc(left)
            pager.put(self.root, Internal([], [lpno]))
            self._fix(self.root, 0, False)
            return
        while not root.leaf and not root.keys:
            child_pno = root.children[0]
            child = pager.write(child_pno)
            pager.put(self.root, child)
            pager.free(child_pno)
            root = child

    def destroy(self):
        self._destroy(self.root)

    def _destroy(self, pno):
        node = self.pager.get(pno)
        if node.leaf:
            for v in node.vals:
                self._discard(v)
        else:
            for c in list(node.children):
                self._destroy(c)
        self.pager.free(pno)

    # -- verification
    def check(self, used):
        """Validate structure; add every page owned by this tree to `used`."""
        leaves, depths = [], set()

        def claim(pno):
            if pno in used:
                raise DBError("page %d is referenced twice" % pno)
            used.add(pno)

        def walk(pno, lo, hi, depth):
            claim(pno)
            node = self.pager.get(pno)
            keys = node.keys
            if node.size != len(node.encode()) or node.size > PAGE_SIZE:
                raise DBError("page %d has a bad size" % pno)
            if any(a >= b for a, b in zip(keys, keys[1:])):
                raise DBError("page %d keys are out of order" % pno)
            if keys and ((lo is not None and keys[0] < lo) or (hi is not None and keys[-1] >= hi)):
                raise DBError("page %d keys violate parent bounds" % pno)
            if node.leaf:
                depths.add(depth)
                leaves.append((pno, node.next))
                for v in node.vals:
                    p = v[1] if type(v) is Overflow else 0
                    while p:
                        claim(p)
                        p = self.pager.get(p).next
            else:
                bounds = [lo] + keys + [hi]
                for i, c in enumerate(list(node.children)):
                    walk(c, bounds[i], bounds[i + 1], depth + 1)

        walk(self.root, None, None, 1)
        if len(depths) != 1:
            raise DBError("tree is unbalanced")
        for (_, nxt), (pno, _) in zip(leaves, leaves[1:]):
            if nxt != pno:
                raise DBError("broken leaf chain at page %d" % pno)
        if leaves[-1][1]:
            raise DBError("last leaf has a successor")
        return depths.pop()
