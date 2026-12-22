#!/usr/bin/env python3
"""Is a Spotify track in the user's Liked Songs?

Spotify's Linux desktop app mirrors the user's collection into its local
cache (a LevelDB database under ~/.cache/spotify/Users/<user>-user/primary.ldb).
This reads that database read-only to answer for one track:

    liked.py spotify:track:<id>   -> prints "1", "0", or "unknown"

Only the collection keys are decompressed, so it takes ~100 ms even with a
large cache. No network access, no Spotify credentials.
"""

import ctypes
import glob
import os
import re
import struct
import sys

# libsnappy is usually present on Arch/Omarchy (libsnappy.so.1). Fall back to
# a small pure-Python decompressor when it is not.
try:
    _snappy = ctypes.CDLL("libsnappy.so.1")
    _snappy.snappy_uncompress.argtypes = [
        ctypes.c_char_p, ctypes.c_size_t, ctypes.c_char_p, ctypes.POINTER(ctypes.c_size_t),
    ]
    _snappy.snappy_uncompress.restype = ctypes.c_int
    _snappy.snappy_uncompressed_length.argtypes = [
        ctypes.c_char_p, ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t),
    ]
    _snappy.snappy_uncompressed_length.restype = ctypes.c_int
except Exception:
    _snappy = None


def varint(buf, pos):
    result = 0
    shift = 0
    while True:
        b = buf[pos]
        pos += 1
        result |= (b & 0x7f) << shift
        if not (b & 0x80):
            break
        shift += 7
    return result, pos


def snappy_py(buf):
    pos = 0
    ulen, pos = varint(buf, pos)
    out = bytearray()
    while pos < len(buf):
        tag = buf[pos]
        pos += 1
        typ = tag & 3
        if typ == 0:
            length = tag >> 2
            if length < 60:
                length += 1
            else:
                n = length - 59
                length = int.from_bytes(buf[pos:pos + n], "little") + 1
                pos += n
            out += buf[pos:pos + length]
            pos += length
        else:
            if typ == 1:
                length = 4 + ((tag >> 2) & 7)
                offset = ((tag & 0xe0) << 3) | buf[pos]
                pos += 1
            elif typ == 2:
                length = 1 + (tag >> 2)
                offset = int.from_bytes(buf[pos:pos + 2], "little")
                pos += 2
            else:
                length = 1 + (tag >> 2)
                offset = int.from_bytes(buf[pos:pos + 4], "little")
                pos += 4
            if offset == 0 or offset > len(out):
                raise ValueError("bad snappy offset")
            for _ in range(length):
                out.append(out[-offset])
    if len(out) != ulen:
        raise ValueError("bad snappy length")
    return bytes(out)


def uncompress_block(raw):
    if _snappy is not None:
        n = ctypes.c_size_t(0)
        if _snappy.snappy_uncompressed_length(raw, len(raw), ctypes.byref(n)) == 0:
            out = ctypes.create_string_buffer(n.value)
            if _snappy.snappy_uncompress(raw, len(raw), out, ctypes.byref(n)) == 0:
                return out.raw[:n.value]
    return snappy_py(raw)


def read_block(data, off, size):
    raw = data[off:off + size]
    typ = data[off + size]
    if typ == 0:
        return raw
    if typ == 1:
        return uncompress_block(raw)
    raise ValueError("unsupported block compression")


def parse_block(block):
    n = len(block)
    nrestarts = struct.unpack_from("<I", block, n - 4)[0]
    limit = n - 4 - 4 * nrestarts
    pos = 0
    last = b""
    out = []
    while pos < limit:
        shared, pos = varint(block, pos)
        non, pos = varint(block, pos)
        vlen, pos = varint(block, pos)
        key = last[:shared] + block[pos:pos + non]
        pos += non
        val = block[pos:pos + vlen]
        pos += vlen
        last = key
        out.append((key, val))
    return out


def read_table_key(path, user_key):
    """Return [(seq, value_or_None)] for user_key from one .ldb table."""
    data = open(path, "rb").read()
    if len(data) < 48:
        raise ValueError("truncated table")
    footer = data[-48:]
    pos = 0
    _moff, pos = varint(footer, pos)
    _msize, pos = varint(footer, pos)
    ioff, pos = varint(footer, pos)
    isize, pos = varint(footer, pos)
    index = parse_block(read_block(data, ioff, isize))
    out = []
    prev = b""
    for ik, handle in index:
        # Index keys are internal keys (user key + 8-byte trailer); strip the
        # trailer to find the one data block whose key range can hold user_key.
        sep_user = ik[:-8] if len(ik) >= 8 else ik
        if prev <= user_key <= sep_user:
            p = 0
            boff, p = varint(handle, p)
            bsize, p = varint(handle, p)
            for entry_key, val in parse_block(read_block(data, boff, bsize)):
                if len(entry_key) < 8:
                    continue
                if entry_key[:-8] == user_key:
                    meta = struct.unpack_from("<Q", entry_key, len(entry_key) - 8)[0]
                    seq = meta >> 8
                    typ = meta & 0xff
                    out.append((seq, val if typ == 1 else None))
        prev = sep_user
    return out


def read_log_key(path, user_key):
    """Return [(seq, value_or_None)] for user_key from one .log file."""
    data = open(path, "rb").read()
    blk = 32768
    off = 0
    records = []
    while off + 7 <= len(data):
        if off % blk + 7 > blk:
            off = ((off // blk) + 1) * blk
            continue
        _crc, length, typ = struct.unpack_from("<IHB", data, off)
        if typ == 0 and length == 0:
            off = ((off // blk) + 1) * blk
            continue
        payload = data[off + 7:off + 7 + length]
        if len(payload) < length:
            break
        off += 7 + length
        records.append((typ, payload))
    batches = []
    buf = bytearray()
    for typ, payload in records:
        if typ == 1:
            batches.append(bytes(payload))
            buf = bytearray()
        elif typ == 2:
            buf = bytearray(payload)
        elif typ == 3:
            buf += payload
        elif typ == 4:
            buf += payload
            batches.append(bytes(buf))
            buf = bytearray()
    out = []
    for b in batches:
        if len(b) < 12:
            continue
        seq = struct.unpack_from("<Q", b, 0)[0]
        count = struct.unpack_from("<I", b, 8)[0]
        pos = 12
        for i in range(count):
            if pos >= len(b):
                break
            tag = b[pos]
            pos += 1
            klen, pos = varint(b, pos)
            key = b[pos:pos + klen]
            pos += klen
            if tag == 1:
                vlen, pos = varint(b, pos)
                val = b[pos:pos + vlen]
                pos += vlen
                if key == user_key:
                    out.append((seq + i, val))
            elif key == user_key:
                out.append((seq + i, None))
    return out


def cache_roots():
    home = os.path.expanduser("~")
    roots = []
    xdg_cache = os.environ.get("XDG_CACHE_HOME")
    if xdg_cache:
        roots.append(os.path.join(xdg_cache, "spotify"))
    roots.append(os.path.join(home, ".cache", "spotify"))
    # Flatpak and Snap builds keep their cache elsewhere.
    roots.append(os.path.join(home, ".var", "app", "com.spotify.Client",
                              "cache", "spotify"))
    roots.extend(sorted(glob.glob(os.path.join(
        home, "snap", "spotify", "*", ".cache", "spotify"))))
    roots.extend(sorted(glob.glob(os.path.join(
        home, "snap", "spotify", "common", ".cache", "spotify"))))
    seen = set()
    out = []
    for r in roots:
        if r not in seen and os.path.isdir(r):
            seen.add(r)
            out.append(r)
    return out


def prefs_paths():
    home = os.path.expanduser("~")
    paths = []
    xdg_config = os.environ.get("XDG_CONFIG_HOME")
    if xdg_config:
        paths.append(os.path.join(xdg_config, "spotify", "prefs"))
    paths.append(os.path.join(home, ".config", "spotify", "prefs"))
    paths.append(os.path.join(home, ".var", "app", "com.spotify.Client",
                              "config", "spotify", "prefs"))
    paths.extend(sorted(glob.glob(os.path.join(
        home, "snap", "spotify", "*", ".config", "spotify", "prefs"))))
    return paths


def find_db_dir():
    roots = cache_roots()
    for prefs in prefs_paths():
        try:
            m = re.search(r'autologin\.username="([A-Za-z0-9]+)"',
                          open(prefs, "r", errors="ignore").read())
        except OSError:
            continue
        if not m:
            continue
        for root in roots:
            p = os.path.join(root, "Users", m.group(1) + "-user", "primary.ldb")
            if os.path.isdir(p):
                return p
    dirs = []
    for root in roots:
        dirs.extend(d for d in glob.glob(os.path.join(
            root, "Users", "*-user", "primary.ldb")) if os.path.isdir(d))
    if not dirs:
        return None
    return max(dirs, key=lambda d: max(
        [os.path.getmtime(os.path.join(d, f)) for f in os.listdir(d)] or [0]))


def scan_db(db, keys):
    """Newest state of any of keys: True, False, or None if it can't be told.

    A file that can't be read may hold the newest entry, so any failure makes
    the answer unknown rather than "not liked".
    """
    paths = sorted(glob.glob(os.path.join(db, "*.ldb"))
                   + glob.glob(os.path.join(db, "*.log")))
    if not paths:
        return None
    best_seq = -1
    best_val = None
    for path in paths:
        read_key = read_table_key if path.endswith(".ldb") else read_log_key
        for key in keys:
            try:
                rows = read_key(path, key)
            except FileNotFoundError:
                raise
            except Exception:
                return None
            for seq, val in rows:
                if seq > best_seq:
                    best_seq = seq
                    best_val = val
    return best_val is not None


def is_liked(track_arg):
    m = re.match(r"^(?:spotify:(?:track|episode):)?([A-Za-z0-9]{22})$",
                 str(track_arg or "").strip())
    if not m:
        return None
    db = find_db_dir()
    if not db:
        return None
    keys = [
        b"!col#col#$spotify:track:" + m.group(1).encode() + b"#",
        b"!col#col#$spotify:episode:" + m.group(1).encode() + b"#",
    ]
    # Spotify may compact the database mid-scan, deleting files we just listed.
    # Their entries live on in new files, so list again.
    for _ in range(3):
        try:
            return scan_db(db, keys)
        except FileNotFoundError:
            continue
    return None


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(2)
    result = is_liked(sys.argv[1])
    if result is None:
        print("unknown")
        sys.exit(2)
    print("1" if result else "0")
