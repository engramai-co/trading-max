import hashlib
import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from trading_max.domain import ArtifactQuality
from trading_max.infrastructure import (
    ArtifactIntegrityError,
    ContentAddressedArtifactStore,
)
from trading_max.infrastructure import artifacts as artifacts_module


def test_verified_reference_cache_revalidates_changed_file(tmp_path, monkeypatch):
    store = ContentAddressedArtifactStore(tmp_path)
    artifact = store.put_json(key="research/test.json", payload={"value": 1})
    store = ContentAddressedArtifactStore(tmp_path)
    original = store.get_json
    calls = []

    def read(identity):
        calls.append(identity)
        return original(identity)

    monkeypatch.setattr(store, "get_json", read)
    first = store.get_ref(artifact.ref.artifact_id)
    first.dependency_artifact_ids.append("must-not-leak")
    assert store.get_ref(artifact.ref.artifact_id).dependency_artifact_ids == []
    assert len(calls) == 1
    artifact.path.write_text(artifact.path.read_text().replace('"value":1', '"value":2'))
    with pytest.raises(ArtifactIntegrityError):
        store.get_ref(artifact.ref.artifact_id)
    assert len(calls) == 2


def test_content_addressed_store_is_deterministic_and_readable(tmp_path: Path) -> None:
    store = ContentAddressedArtifactStore(tmp_path / "artifacts")
    first = store.put_json(
        key="research/technical.json",
        payload={"ticker": "BE", "rsi": 51.2},
        kind="technical",
        producer_version="technical-v1",
        quality=ArtifactQuality(status="verified", coverage="full"),
    )
    second = store.put_json(
        key="research/technical.json",
        payload={"ticker": "BE", "rsi": 51.2},
        kind="technical",
        producer_version="technical-v1",
        quality=ArtifactQuality(status="verified", coverage="full"),
    )

    assert first.ref.artifact_id == second.ref.artifact_id
    assert first.path == tmp_path / "artifacts" / "sha256" / first.ref.artifact_id
    loaded = store.get_json(first.ref.artifact_id)
    assert loaded.payload == {"ticker": "BE", "rsi": 51.2}
    assert loaded.ref.producer_version == "technical-v1"


def test_content_addressed_store_rejects_tampering_and_unsafe_keys(
    tmp_path: Path,
) -> None:
    store = ContentAddressedArtifactStore(tmp_path / "artifacts")
    artifact = store.put_json(key="account/snapshot.json", payload={"value": 1})
    artifact.path.write_text('{"ref": {}, "payload": {}}', encoding="utf-8")

    with pytest.raises(ArtifactIntegrityError):
        store.get_json(artifact.ref.artifact_id)
    with pytest.raises(ValueError, match="unsafe artifact key"):
        store.put_json(key="../outside.json", payload={})


def test_content_addressed_store_supports_immutable_binary_artifacts(
    tmp_path: Path,
) -> None:
    store = ContentAddressedArtifactStore(tmp_path / "artifacts")
    artifact = store.put_bytes(
        key="account/nav/daily_nav_a.csv",
        content=b"Date,SyntheticNAVGBP\n2026-08-07,123.45\n",
        media_type="text/csv",
        producer_version="nav-v1",
    )

    loaded = store.get_bytes(artifact.ref.artifact_id)
    assert loaded.path.read_bytes().startswith(b"Date,")
    assert loaded.ref.media_type == "text/csv"
    assert store.get_ref(artifact.ref.artifact_id) == artifact.ref


def test_byte_artifact_validates_provenance_as_well_as_content(tmp_path: Path) -> None:
    store = ContentAddressedArtifactStore(tmp_path)
    artifact = store.put_bytes(key="account/nav.csv", content=b"synthetic NAV")
    sidecar = artifact.path.with_name(f"{artifact.ref.artifact_id}.meta.json")
    metadata = json.loads(sidecar.read_text())
    metadata["ref"]["producer_version"] = "tampered-producer"
    sidecar.write_text(json.dumps(metadata))
    with pytest.raises(ArtifactIntegrityError, match="digest mismatch"):
        store.get_bytes(artifact.ref.artifact_id)


def test_byte_artifact_retry_preserves_immutable_ref_and_recovers_missing_sidecar(
    tmp_path: Path,
) -> None:
    store = ContentAddressedArtifactStore(tmp_path)
    arguments = {"key": "account/nav.csv", "content": b"synthetic NAV"}
    artifact = store.put_bytes(**arguments)
    assert store.put_bytes(**arguments).ref == artifact.ref

    sidecar = artifact.path.with_name(f"{artifact.ref.artifact_id}.meta.json")
    sidecar.unlink()
    recovered = store.put_bytes(**arguments)
    assert store.get_bytes(artifact.ref.artifact_id).ref == recovered.ref
    assert recovered.path.read_bytes() == arguments["content"]

    sidecar.unlink()
    artifact.path.write_bytes(b"corrupted NAV")
    with pytest.raises(ArtifactIntegrityError, match="digest mismatch"):
        store.put_bytes(**arguments)


def test_get_json_verifies_first_read_and_detects_tampering(tmp_path: Path, monkeypatch) -> None:
    store = ContentAddressedArtifactStore(tmp_path)
    artifact = store.put_json(key="research/test.json", payload={"value": 1})
    tampered = artifact.path.read_text(encoding="utf-8").replace('"value":1', '"value":9')
    artifact.path.write_text(tampered, encoding="utf-8")

    reader = ContentAddressedArtifactStore(tmp_path)
    canonical_calls = 0
    original_canonical = artifacts_module._canonical_json

    def count_canonical(payload):
        nonlocal canonical_calls
        canonical_calls += 1
        return original_canonical(payload)

    monkeypatch.setattr(artifacts_module, "_canonical_json", count_canonical)
    with pytest.raises(ArtifactIntegrityError, match="digest mismatch"):
        reader.get_json(artifact.ref.artifact_id)
    assert canonical_calls == 1


def test_get_json_skips_repeat_digest_and_revalidates_after_replacement(
    tmp_path: Path, monkeypatch
) -> None:
    store = ContentAddressedArtifactStore(tmp_path)
    artifact = store.put_json(key="research/market_snapshot.json", payload={"value": 1})
    other = store.put_json(key="research/market_snapshot.json", payload={"value": 2})

    reader = ContentAddressedArtifactStore(tmp_path)
    canonical_calls = 0
    sha256_calls = 0
    original_canonical = artifacts_module._canonical_json
    original_sha256 = hashlib.sha256

    def count_canonical(payload):
        nonlocal canonical_calls
        canonical_calls += 1
        return original_canonical(payload)

    def count_sha256(data=b"", *args, **kwargs):
        nonlocal sha256_calls
        sha256_calls += 1
        return original_sha256(data, *args, **kwargs)

    monkeypatch.setattr(artifacts_module, "_canonical_json", count_canonical)
    monkeypatch.setattr(artifacts_module.hashlib, "sha256", count_sha256)

    first = reader.get_json(artifact.ref.artifact_id)
    assert first.payload == {"value": 1}
    assert canonical_calls == 1
    assert sha256_calls == 1

    first.payload["value"] = 999
    second = reader.get_json(artifact.ref.artifact_id)
    assert second.payload == {"value": 1}
    assert second.payload is not first.payload
    assert canonical_calls == 1
    assert sha256_calls == 1

    in_place_tampered = artifact.path.read_text(encoding="utf-8").replace(
        '"value":1', '"value":12345'
    )
    artifact.path.write_text(in_place_tampered, encoding="utf-8")
    with pytest.raises(ArtifactIntegrityError, match="digest mismatch"):
        reader.get_json(artifact.ref.artifact_id)
    assert canonical_calls == 2
    assert sha256_calls == 2

    tampered_text = in_place_tampered.replace('"value":12345', '"value":3')
    replacement = artifact.path.with_name("replacement.tmp")
    replacement.write_text(tampered_text, encoding="utf-8")
    os.replace(replacement, artifact.path)

    with pytest.raises(ArtifactIntegrityError, match="digest mismatch"):
        reader.get_json(artifact.ref.artifact_id)
    assert canonical_calls == 3
    assert sha256_calls == 3

    with pytest.raises(ArtifactIntegrityError, match="digest mismatch"):
        reader.get_json(artifact.ref.artifact_id)
    assert canonical_calls == 4
    assert sha256_calls == 4

    wrong_identity = artifact.path.with_name("wrong-id.tmp")
    wrong_identity.write_bytes(other.path.read_bytes())
    os.replace(wrong_identity, artifact.path)
    with pytest.raises(ArtifactIntegrityError, match="identity mismatch"):
        reader.get_json(artifact.ref.artifact_id)

    broken = artifact.path.with_name("broken.tmp")
    broken.write_bytes(b"{not-json")
    os.replace(broken, artifact.path)
    with pytest.raises(ArtifactIntegrityError, match="invalid artifact envelope"):
        reader.get_json(artifact.ref.artifact_id)


@pytest.mark.parametrize("settled", [("s1",), ("s2",)])
def test_get_json_does_not_cache_when_stamp_changes_mid_read(
    tmp_path: Path, monkeypatch, settled: tuple
) -> None:
    store = ContentAddressedArtifactStore(tmp_path)
    artifact = store.put_json(key="research/test.json", payload={"value": 1})
    reader = ContentAddressedArtifactStore(tmp_path)
    stamp_seq = iter([("s1",), ("s2",), settled, settled])
    monkeypatch.setattr(reader, "stamp_for", lambda _aid: next(stamp_seq))

    canonical_calls = 0
    original_canonical = artifacts_module._canonical_json

    def count_canonical(payload):
        nonlocal canonical_calls
        canonical_calls += 1
        return original_canonical(payload)

    monkeypatch.setattr(artifacts_module, "_canonical_json", count_canonical)
    assert reader.get_json(artifact.ref.artifact_id).payload == {"value": 1}
    assert canonical_calls == 1
    assert reader.get_json(artifact.ref.artifact_id).payload == {"value": 1}
    assert canonical_calls == 2


def test_chunked_json_keeps_full_verification_without_stamping(tmp_path: Path, monkeypatch) -> None:
    store = ContentAddressedArtifactStore(tmp_path, storage_mode="chunked")
    payload = {"rows": [{"n": i, "text": "synthetic" * 32} for i in range(2500)]}
    artifact = store.put_json(key="synthetic.json", payload=payload)
    reader = ContentAddressedArtifactStore(tmp_path, storage_mode="chunked")
    assert reader.descriptor(artifact.ref.artifact_id) is not None

    def no_stamp(_artifact_id):
        raise AssertionError("chunked reads must not stamp every chunk")

    canonical_calls = 0
    original_canonical = artifacts_module._canonical_json

    def count_canonical(value):
        nonlocal canonical_calls
        canonical_calls += 1
        return original_canonical(value)

    monkeypatch.setattr(reader, "stamp_for", no_stamp)
    monkeypatch.setattr(artifacts_module, "_canonical_json", count_canonical)
    for expected_calls in (1, 2):
        assert reader.get_json(artifact.ref.artifact_id).payload == payload
        assert canonical_calls == expected_calls


def test_get_json_concurrent_reads_are_thread_safe(tmp_path: Path, monkeypatch) -> None:
    store = ContentAddressedArtifactStore(tmp_path)
    artifact = store.put_json(key="research/technical.json", payload={"rows": [{"ticker": "SYN"}]})
    reader = ContentAddressedArtifactStore(tmp_path)

    lock = threading.Lock()
    canonical_calls = 0
    original_canonical = artifacts_module._canonical_json

    def slow_canonical(payload):
        nonlocal canonical_calls
        time.sleep(0.02)
        with lock:
            canonical_calls += 1
        return original_canonical(payload)

    monkeypatch.setattr(artifacts_module, "_canonical_json", slow_canonical)
    barrier = threading.Barrier(8)

    def load_once(_index: int):
        barrier.wait()
        return reader.get_json(artifact.ref.artifact_id)

    with ThreadPoolExecutor(max_workers=8) as pool:
        first_wave = list(pool.map(load_once, range(8)))
        second_wave = list(pool.map(load_once, range(8)))

    assert all(item.payload == {"rows": [{"ticker": "SYN"}]} for item in first_wave + second_wave)
    assert len({id(item.payload) for item in first_wave}) == 8
    assert canonical_calls == 1

    tampered = artifact.path.read_text(encoding="utf-8").replace("SYN", "BAD")
    replacement = artifact.path.with_name("tampered.tmp")
    replacement.write_text(tampered, encoding="utf-8")
    os.replace(replacement, artifact.path)

    def load_expect_error(_index: int):
        barrier.wait()
        with pytest.raises(ArtifactIntegrityError, match="digest mismatch"):
            reader.get_json(artifact.ref.artifact_id)
        return True

    with ThreadPoolExecutor(max_workers=8) as pool:
        assert all(pool.map(load_expect_error, range(8)))
