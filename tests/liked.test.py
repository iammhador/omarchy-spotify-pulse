#!/usr/bin/env python3
"""Tests for liked.py. Run: python3 tests/liked.test.py"""
import importlib.util
import os
import struct
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("liked", os.path.join(HERE, "..", "liked.py"))
liked = importlib.util.module_from_spec(spec)
spec.loader.exec_module(liked)


def varint(n):
    out = bytearray()
    while True:
        b = n & 0x7f
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def batch(seq, ops):
    """LevelDB WriteBatch: ops are (key, value_or_None)."""
    payload = struct.pack("<QI", seq, len(ops))
    for key, val in ops:
        if val is None:
            payload += b"\x00" + varint(len(key)) + key
        else:
            payload += b"\x01" + varint(len(key)) + key + varint(len(val)) + val
    # Physical log record: crc (unused), length, FULL type.
    return struct.pack("<IHB", 0, len(payload), 1) + payload


def write_log(db_dir, name, batches):
    os.makedirs(db_dir, exist_ok=True)
    with open(os.path.join(db_dir, name), "wb") as f:
        for b in batches:
            f.write(b)


def track_key(tid):
    return b"!col#col#$spotify:track:" + tid.encode() + b"#"


def with_home(home):
    old_home = os.environ.get("HOME")
    old_cache = os.environ.get("XDG_CACHE_HOME")
    old_config = os.environ.get("XDG_CONFIG_HOME")
    os.environ["HOME"] = home
    os.environ.pop("XDG_CACHE_HOME", None)
    os.environ.pop("XDG_CONFIG_HOME", None)
    return old_home, old_cache, old_config


def restore_home(old):
    old_home, old_cache, old_config = old
    if old_home is None:
        os.environ.pop("HOME", None)
    else:
        os.environ["HOME"] = old_home
    if old_cache is None:
        os.environ.pop("XDG_CACHE_HOME", None)
    else:
        os.environ["XDG_CACHE_HOME"] = old_cache
    if old_config is None:
        os.environ.pop("XDG_CONFIG_HOME", None)
    else:
        os.environ["XDG_CONFIG_HOME"] = old_config


TRACK_A = "0oxYB9GoOIDrdzniNdKC44"
TRACK_B = "5lwQGZYF4BXOzFtXc5zk8q"

# Official desktop cache: put, then delete, picks the newest sequence.
with tempfile.TemporaryDirectory() as home:
    old = with_home(home)
    try:
        prefs = os.path.join(home, ".config", "spotify")
        os.makedirs(prefs)
        with open(os.path.join(prefs, "prefs"), "w") as f:
            f.write('autologin.username="alice"\n')
        db = os.path.join(home, ".cache", "spotify", "Users", "alice-user", "primary.ldb")
        write_log(db, "000001.log", [batch(1, [(track_key(TRACK_A), b"1")])])
        assert liked.is_liked("spotify:track:" + TRACK_A) is True
        assert liked.is_liked(TRACK_A) is True
        assert liked.is_liked("spotify:track:" + TRACK_B) is False
        assert liked.is_liked("not-a-track") is None

        with open(os.path.join(db, "000001.log"), "ab") as f:
            f.write(batch(2, [(track_key(TRACK_A), None)]))
        assert liked.is_liked("spotify:track:" + TRACK_A) is False
    finally:
        restore_home(old)

# Flatpak cache and prefs locations.
with tempfile.TemporaryDirectory() as home:
    old = with_home(home)
    try:
        prefs = os.path.join(home, ".var", "app", "com.spotify.Client", "config", "spotify")
        os.makedirs(prefs)
        with open(os.path.join(prefs, "prefs"), "w") as f:
            f.write('autologin.username="bob"\n')
        db = os.path.join(home, ".var", "app", "com.spotify.Client", "cache", "spotify",
                          "Users", "bob-user", "primary.ldb")
        write_log(db, "000001.log", [batch(1, [(track_key(TRACK_A), b"1")])])
        assert liked.is_liked("spotify:track:" + TRACK_A) is True
    finally:
        restore_home(old)

# A cache file that can't be read, or no files at all: unknown, never "not liked".
with tempfile.TemporaryDirectory() as home:
    old = with_home(home)
    try:
        db = os.path.join(home, ".cache", "spotify", "Users", "alice-user", "primary.ldb")
        os.makedirs(db)
        assert liked.is_liked(TRACK_A) is None
        write_log(db, "000001.log", [batch(1, [(track_key(TRACK_A), b"1")])])
        assert liked.is_liked(TRACK_B) is False
        for junk in (b"", b"\xff" * 4096):
            with open(os.path.join(db, "000002.ldb"), "wb") as f:
                f.write(junk)
            assert liked.is_liked(TRACK_A) is None
            assert liked.is_liked(TRACK_B) is None
    finally:
        restore_home(old)

# A file compacted away mid-scan: list again instead of giving up.
with tempfile.TemporaryDirectory() as home:
    old = with_home(home)
    real_read = liked.read_log_key
    try:
        db = os.path.join(home, ".cache", "spotify", "Users", "alice-user", "primary.ldb")
        write_log(db, "000001.log", [batch(1, [(track_key(TRACK_A), b"1")])])
        calls = []

        def vanish_once(path, key):
            calls.append(path)
            if len(calls) == 1:
                raise FileNotFoundError(path)
            return real_read(path, key)

        liked.read_log_key = vanish_once
        assert liked.is_liked(TRACK_A) is True
    finally:
        liked.read_log_key = real_read
        restore_home(old)

# No cache at all: unknown, not a crash.
with tempfile.TemporaryDirectory() as home:
    old = with_home(home)
    try:
        assert liked.is_liked("spotify:track:" + TRACK_A) is None
    finally:
        restore_home(old)

print("all liked.py tests passed")
