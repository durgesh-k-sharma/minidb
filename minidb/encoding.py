"""Key encoding (byte order == value order) and compact row encoding."""
import struct

_Q = struct.Struct(">Q")
_q = struct.Struct(">q")
_d = struct.Struct(">d")
_I = struct.Struct(">I")
INT_MIN, INT_MAX = -(1 << 63), (1 << 63) - 1
AFTER = b"\xff" * 9          # sorts after any 8-byte rowid suffix
NOT_NULL = b"\x01"           # lower bound that skips NULL index entries


def rowid_key(rowid):
    return _Q.pack(rowid + (1 << 63))


def key_rowid(key):
    return _Q.unpack(key)[0] - (1 << 63)


def index_key(value, kind):
    if value is None:
        return b"\x00"
    if kind == "int":
        return b"\x01" + rowid_key(value)
    if kind == "real":
        bits = _Q.unpack(_d.pack(value + 0.0))[0]          # + 0.0 folds -0.0 into 0.0
        bits ^= 0xFFFFFFFFFFFFFFFF if bits >> 63 else 1 << 63
        return b"\x01" + _Q.pack(bits)
    return b"\x02" + value.encode().replace(b"\x00", b"\x00\xff") + b"\x00\x00"


def make_codec(kinds):
    """Return (encode, decode) for rows whose column types are `kinds`."""
    n = len(kinds)
    nbytes = (n + 7) // 8

    def encode(row):
        nulls = 0
        out = []
        for i, (v, kind) in enumerate(zip(row, kinds)):
            if v is None:
                nulls |= 1 << i
            elif kind == "int":
                out.append(_q.pack(v))
            elif kind == "real":
                out.append(_d.pack(v))
            else:
                b = v.encode()
                out.append(_I.pack(len(b)))
                out.append(b)
        return nulls.to_bytes(nbytes, "little") + b"".join(out)

    def decode(buf):
        nulls = int.from_bytes(buf[:nbytes], "little")
        pos = nbytes
        row = [None] * n
        for i, kind in enumerate(kinds):
            if nulls >> i & 1:
                continue
            if kind == "int":
                row[i] = _q.unpack_from(buf, pos)[0]
                pos += 8
            elif kind == "real":
                row[i] = _d.unpack_from(buf, pos)[0]
                pos += 8
            else:
                end = pos + 4 + _I.unpack_from(buf, pos)[0]
                row[i] = buf[pos + 4:end].decode()
                pos = end
        return row

    return encode, decode
