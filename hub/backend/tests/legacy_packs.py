import hashlib
import sqlite3
from collections.abc import Mapping
from contextlib import closing

from trading_max.infrastructure.durable_files import commit_bytes as atomic_bytes
from trading_max.infrastructure.durable_files import durable_directory, sync_directory
from trading_max.infrastructure.object_packs import (
    _SCHEMA,
    ObjectPacks,
    PackIndexMissingError,
    decode,
    encode,
    safe_key,
)


def add_pack(packs: ObjectPacks, records: Mapping[str, bytes]) -> dict:
    packs._validate_root()
    if not packs.index.exists() and packs._has_sealed_packs():
        raise PackIndexMissingError("object pack index missing; rebuild it before writing")
    durable_directory(packs.directory)
    with packs._lock, closing(sqlite3.connect(packs.index, timeout=30)) as connection:
        packs.index.chmod(0o600)
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA synchronous=FULL")
        connection.execute("PRAGMA fullfsync=ON")
        if connection.execute("PRAGMA user_version").fetchone() == (0,):
            connection.executescript(_SCHEMA)
        if connection.execute("PRAGMA user_version").fetchone() != (1,):
            raise ValueError("unsupported object pack index")
        connection.execute("BEGIN IMMEDIATE")
        new = {}
        for key, raw in records.items():
            safe_key(key)
            old = connection.execute(
                "SELECT size, digest FROM records WHERE key=?", (key,)
            ).fetchone()
            if old is not None:
                if old != (len(raw), hashlib.sha256(raw).hexdigest()) or packs.read(key) != raw:
                    raise ValueError("immutable packed record conflict")
            else:
                new[key] = raw
        if not new:
            connection.rollback()
            return {"records": 0, "bytes": 0}
        content = encode(new)
        entries, decoded = decode(content)
        for key, (offset, size, _) in entries.items():
            if decoded[offset : offset + size] != new[key]:
                raise ValueError("object pack roundtrip failed")
        digest = hashlib.sha256(content).hexdigest()
        path = packs.path(digest)
        if path.exists():
            if path.read_bytes() != content:
                raise ValueError("existing object pack checksum mismatch")
        else:
            atomic_bytes(path, content)
        connection.execute("INSERT OR IGNORE INTO packs VALUES (?)", (digest,))
        connection.executemany(
            "INSERT INTO records VALUES (?, ?, ?, ?, ?)",
            ((key, digest, *entry) for key, entry in entries.items()),
        )
        connection.commit()
        sync_directory(packs.root, barrier=True)
        return {"records": len(new), "bytes": len(content), "pack": digest}
