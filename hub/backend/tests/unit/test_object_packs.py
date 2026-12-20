from __future__ import annotations

import gzip
import hashlib
import json
import shutil
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import pytest
from trading_max.infrastructure import ContentAddressedArtifactStore
from trading_max.infrastructure.object_packs import ObjectPacks, decode, encode

from hub.backend.tests.legacy_packs import add_pack


def test_independent_index_rebuild_and_byte_exact_records(tmp_path):
    store = ObjectPacks(tmp_path / "pool")
    records = {"json/a": b'{"x":null}', "json/b": "中文".encode(), "json/empty": b""}
    result = add_pack(store, records)
    assert result["records"] == 3
    assert add_pack(store, records)["records"] == 0
    copy = tmp_path / "copy"
    shutil.copytree(store.root, copy)
    store.close()
    shutil.rmtree(store.root)
    (copy / "index.sqlite3").unlink()
    recovery = ObjectPacks(copy)
    with pytest.raises(ValueError, match="rebuild"):
        recovery.read("json/a")
    assert recovery.rebuild()["records"] == 3
    keys = recovery.keys()
    assert {k: recovery.read(k) for k in keys} == records


def test_record_conflict_never_changes_published_bytes(tmp_path):
    store = ObjectPacks(tmp_path)
    add_pack(store, {"a": b"original"})
    with pytest.raises(ValueError, match="conflict"):
        add_pack(store, {"a": b"modified", "b": b"unpublished"})
    assert store.read("a") == b"original"
    assert not store.contains("b")


@pytest.mark.parametrize("damage", ["pack", "index", "delete"])
def test_corruption_invalidates_warm_cache(tmp_path, damage):
    store = ObjectPacks(tmp_path)
    add_pack(store, {"a": b"alpha", "b": b"beta"})
    assert store.read("a") == b"alpha"
    if damage == "pack":
        path = store.source("a")
        path.write_bytes(path.read_bytes()[:-1] + b"X")
    elif damage == "index":
        with sqlite3.connect(store.index) as db:
            db.execute("UPDATE records SET offset=1 WHERE key='a'")
    else:
        store.source("a").unlink()
    with pytest.raises((ValueError, FileNotFoundError)):
        store.read("a")


def test_corrupt_rebuild_preserves_old_index(tmp_path):
    store = ObjectPacks(tmp_path)
    add_pack(store, {"a": b"original"})
    before = store.index.read_bytes()
    (store.directory / ("a" * 64 + ".pack")).write_bytes(b"corrupt")
    with pytest.raises(ValueError, match="checksum"):
        store.rebuild()
    assert store.index.read_bytes() == before
    assert store.read("a") == b"original"


def test_pack_write_failure_keeps_index_and_old_records(tmp_path, monkeypatch):
    from hub.backend.tests import legacy_packs

    store = ObjectPacks(tmp_path)
    add_pack(store, {"old": b"old"})

    def fail(*_):
        raise OSError("synthetic disk full")

    monkeypatch.setattr(legacy_packs, "atomic_bytes", fail)
    with pytest.raises(OSError):
        add_pack(store, {"new": b"new"})
    assert store.keys() == ["old"]


def test_uncommitted_index_rows_are_not_visible_and_rollback(tmp_path):
    store = ObjectPacks(tmp_path)
    add_pack(store, {"old": b"old"})
    other = ObjectPacks(tmp_path)
    assert other.read("old") == b"old"
    with closing(sqlite3.connect(store.index)) as connection:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute("DELETE FROM records WHERE key='old'")
        assert other.read("old") == b"old"
        connection.rollback()
    assert other.read("old") == b"old"


def test_parallel_readers_and_writers_publish_distinct_immutable_batches(tmp_path):
    store = ObjectPacks(tmp_path)
    add_pack(store, {"seed": b"seed"})

    def publish(n):
        writer = ObjectPacks(tmp_path)
        try:
            add_pack(writer, {f"item/{n}": str(n).encode()})
            return writer.read("seed")
        finally:
            writer.close()

    with ThreadPoolExecutor(max_workers=4) as executor:
        assert list(executor.map(publish, range(16))) == [b"seed"] * 16
    assert len(store.keys()) == 17
    store.rebuild()
    assert len(store.keys()) == 17


@pytest.mark.parametrize("key", ["../x", "/x", "a/../b", "a//b", "a\\b", ".", ""])
def test_unsafe_keys_fail_closed(key):
    with pytest.raises(ValueError):
        encode({key: b"bytes"})


def test_malformed_and_oversize_frames_fail_closed(monkeypatch):
    from trading_max.infrastructure import object_packs

    raw = encode({"a": b"hello"})
    for invalid in [b"", raw[:12], raw[:-1], raw + b"extra"]:
        with pytest.raises(ValueError):
            decode(invalid)
    monkeypatch.setattr(object_packs, "MAX_BYTES", 4)
    with pytest.raises(ValueError):
        decode(raw)


def test_symlinked_pool_is_rejected(tmp_path):
    external = tmp_path / "external"
    external.mkdir()
    link = tmp_path / "link"
    link.symlink_to(external)
    with pytest.raises(ValueError, match="symlink"):
        add_pack(ObjectPacks(link), {"key": b"value"})


def pack_artifacts(store):
    records = {}
    loose = []
    for directory, prefix in [("json-chunks", "json"), ("history-chunks", "history")]:
        for path in (store.root / directory).rglob("*.gz"):
            records[prefix + "/" + path.stem] = gzip.decompress(path.read_bytes())
            loose.append(path)
    for path in store.content_root.glob("*"):
        records["artifact/" + path.name] = path.read_bytes()
        loose.append(path)
    add_pack(store.packs, records)
    for path in loose:
        path.unlink()


def test_packed_artifacts_keep_identity_downloads_and_idempotent_writes(tmp_path):
    store = ContentAddressedArtifactStore(tmp_path, storage_mode="chunked", history_mode="chunked")
    payloads = [
        ("small.json", {"null": None, "value": "10.000000003", "unknown": "中文"}),
        ("large.json", {"rows": [{"n": i, "s": "合成" * 100} for i in range(1000)]}),
        (
            "account/nav/valuation_history.json",
            {
                "points": [
                    {"bucket_at": "2026-01-01T00:00:00Z", "value": 10.123456789},
                    {
                        "bucket_at": "2026-01-01T00:10:00Z",
                        "value": None,
                        "source_artifact_ids": None,
                    },
                ]
            },
        ),
    ]
    originals = [store.put_json(key=k, payload=p) for k, p in payloads]
    raw = [store.content_bytes(o.ref.artifact_id) for o in originals]
    pack_artifacts(store)
    for original, expected in zip(originals, raw, strict=True):
        assert store.get_json(original.ref.artifact_id).payload == original.payload
        assert store.get_ref(original.ref.artifact_id) == original.ref
        assert store.content_bytes(original.ref.artifact_id) == expected
        assert store.logical_size(original.ref.artifact_id) == len(expected)
        assert store.requires_decoding(original.ref.artifact_id)
        assert store.put_json(key=original.ref.key, payload=original.payload).ref == original.ref
    assert len(store.artifact_ids()) == 3
    assert list(store.content_root.glob("*")) == []


def test_interrupted_commit_stays_hidden_until_rebuild_and_never_blocks_new_records(
    tmp_path, monkeypatch
):
    from hub.backend.tests import legacy_packs

    store = ObjectPacks(tmp_path)
    add_pack(store, {"entry/0000000000000001": b"old"})
    write = legacy_packs.atomic_bytes

    def interrupt(path, content):
        write(path, content)
        raise OSError("synthetic interruption after pack fsync")

    with monkeypatch.context() as patch:
        patch.setattr(legacy_packs, "atomic_bytes", interrupt)
        with pytest.raises(OSError):
            add_pack(store, {"entry/0000000000000002": b"interrupted"})
    assert not store.contains("entry/0000000000000002")
    add_pack(store, {"entry/0000000000000003": b"third"})
    assert store.read("entry/0000000000000003") == b"third"
    store.rebuild()
    assert store.read("entry/0000000000000002") == b"interrupted"
    assert store.read("entry/0000000000000003") == b"third"


def test_batch_reads_preserve_request_order_and_detect_bad_locators(tmp_path):
    store = ObjectPacks(tmp_path)
    add_pack(store, {"first": b"alpha", "second": b"beta"})
    add_pack(store, {"third": b"gamma"})
    assert store.read_many(["third", "first", "third"]) == [b"gamma", b"alpha", b"gamma"]
    with pytest.raises(FileNotFoundError):
        store.read_many(["first", "missing"])
    with sqlite3.connect(store.index) as db:
        db.execute("UPDATE records SET size=3 WHERE key='second'")
    with pytest.raises(ValueError, match="locator"):
        store.read_many(["third", "second"])


def test_scan_decodes_each_cold_pack_once_and_discards_cache_between_runs(tmp_path, monkeypatch):
    from trading_max.infrastructure import object_packs

    store = ObjectPacks(tmp_path, cache_bytes=1)
    expected = {}
    for block in range(4):
        records = {f"{block}/{i}": (f"synthetic-{i}" * 200).encode() for i in range(8)}
        add_pack(store, records)
        expected.update(records)
    decode_calls = 0
    original = object_packs.decode

    def counted(raw):
        nonlocal decode_calls
        decode_calls += 1
        return original(raw)

    monkeypatch.setattr(object_packs, "decode", counted)
    keys = [f"{block}/{i}" for i in range(8) for block in range(4)]
    for attempt in range(2):
        with store.scan_reads():
            for key in keys:
                assert store.read(key) == expected[key]
            assert store.read_many(keys + keys[:2]) == [expected[k] for k in keys + keys[:2]]
            assert decode_calls == 4 * (attempt + 1)
        assert store._scan_cache is None
        assert not store._cache


@pytest.mark.parametrize("damage", ["pack", "index", "delete"])
def test_scan_cache_still_rejects_changed_sources_and_locators(tmp_path, damage):
    store = ObjectPacks(tmp_path, cache_bytes=1)
    add_pack(store, {"a": b"alpha", "b": b"beta"})
    with store.scan_reads():
        assert store.read("a") == b"alpha"
        if damage == "pack":
            store.source("a").write_bytes(b"damaged")
        elif damage == "index":
            with sqlite3.connect(store.index) as db:
                db.execute("UPDATE records SET offset=1 WHERE key='a'")
        else:
            store.source("a").unlink()
        with pytest.raises((ValueError, FileNotFoundError)):
            store.read_many(["a"])


def test_scan_cache_is_bounded_and_cleared_after_failure(tmp_path):
    store = ObjectPacks(tmp_path, cache_bytes=1)
    for n in range(8):
        add_pack(store, {str(n): bytes([n]) * 1000})
    with pytest.raises(RuntimeError, match="interrupted"), store.scan_reads(max_bytes=1800):
        for n in range(8):
            assert store.read(str(n)) == bytes([n]) * 1000
            assert store._scan_cache.bytes <= 1800
        assert len(store._scan_cache.blocks) < 8
        raise RuntimeError("interrupted")
    assert store._scan_cache is None
    assert not store._cache
    with store.scan_reads(max_bytes=1):
        assert store.read("0") == bytes(1000)
        assert store._scan_cache.bytes == 0


def test_artifact_read_survives_alias_retired_after_lookup(tmp_path, monkeypatch):
    from trading_max.infrastructure import artifacts

    store = artifacts.ContentAddressedArtifactStore(tmp_path)
    item = store.put_json(key="fixture.json", payload={"value": 42})
    aid = item.ref.artifact_id
    original = store.content_bytes(aid)
    real_stamp = artifacts.pack_stamp
    triggered = False

    def retire_on_stamp(path):
        nonlocal triggered
        if path == store.path_for(aid) and not triggered:
            triggered = True
            add_pack(store.packs, {"artifact/" + aid: path.read_bytes()})
            path.unlink()
        return real_stamp(path)

    monkeypatch.setattr(artifacts, "pack_stamp", retire_on_stamp)
    assert store.get_ref(aid).artifact_id == aid
    assert store.content_bytes(aid) == original
    assert store.logical_size(aid) == len(original)


def test_descriptor_open_survives_concurrent_retirement(tmp_path, monkeypatch):
    from trading_max.infrastructure import artifacts

    store = artifacts.ContentAddressedArtifactStore(tmp_path)
    item = store.put_json(key="fixture.json", payload={"value": 42})
    aid = item.ref.artifact_id
    original = store.content_bytes(aid)
    store = artifacts.ContentAddressedArtifactStore(tmp_path)
    real_read = artifacts.read_descriptor

    def retire_on_open(path):
        if path.exists():
            add_pack(store.packs, {"artifact/" + aid: path.read_bytes()})
            path.unlink()
        return real_read(path)

    monkeypatch.setattr(artifacts, "read_descriptor", retire_on_open)
    assert store.content_bytes(aid) == original


@pytest.mark.parametrize("family", ["json", "history"])
@pytest.mark.parametrize("batch", [False, True])
def test_chunk_concurrent_retirement_but_not_corruption_uses_sealed_bytes(
    tmp_path, monkeypatch, family, batch
):
    import gzip

    from trading_max.infrastructure import verified_chunks
    from trading_max.infrastructure.history_chunks import HistoryChunks
    from trading_max.infrastructure.json_chunks import JsonChunks

    chunks = JsonChunks(tmp_path) if family == "json" else HistoryChunks(tmp_path)
    raw = b"[1,2,3]"
    digest = hashlib.sha256(raw).hexdigest()
    path = chunks.path(digest)
    path.parent.mkdir(parents=True)
    path.write_bytes(gzip.compress(raw))
    add_pack(chunks.packs, {family + "/" + digest: raw})
    original = verified_chunks.read_verified

    def retire_then_read(path, size, sha):
        path.unlink(missing_ok=True)
        return original(path, size, sha)

    monkeypatch.setattr(verified_chunks, "read_verified", retire_then_read)
    node = (
        ["block", digest, len(raw)] if family == "json" else {"sha256": digest, "bytes": len(raw)}
    )

    def read():
        if batch:
            result = verified_chunks.read_packable_chunks(
                [(path, len(raw), digest, family + "/" + digest)], chunks.packs, max_bytes=100
            )
            return json.loads(result[family + "/" + digest])
        return chunks._read(node)

    assert read() == [1, 2, 3]
    monkeypatch.setattr(verified_chunks, "read_verified", original)
    path.write_bytes(b"corrupt loose bytes")
    with pytest.raises(ValueError, match="decompressed"):
        read()


def test_offline_rebuild_refuses_active_service_and_preserves_index_on_corruption(tmp_path):
    from trading_max.cli import main
    from trading_max.infrastructure.durable_files import storage_lock

    store = ObjectPacks(tmp_path / "artifacts/object-packs")
    add_pack(store, {"key": b"original"})
    store.close()
    args = ["rebuild-pack-index", "--state-root", str(tmp_path)]
    store.index.unlink()
    root_entries = set(tmp_path.iterdir())
    with storage_lock(tmp_path), storage_lock(tmp_path):
        assert main(args) == 1
        assert not store.index.exists()
        assert set(tmp_path.iterdir()) == root_entries
    assert main(args) == 0
    assert set(tmp_path.iterdir()) == root_entries
    before = store.index.read_bytes()
    (store.directory / ("a" * 64 + ".pack")).write_bytes(b"corrupt")
    assert main(args) == 1
    assert store.index.read_bytes() == before
    assert store.read("key") == b"original"
