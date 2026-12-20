from __future__ import annotations

from pathlib import Path

import pytest
from trading_max.infrastructure.artifacts import ArtifactIntegrityError
from trading_max_api.artifacts import ArtifactStore

from hub.backend.tests.legacy_packs import add_pack


def test_typed_snapshot_is_immutable_and_content_addressed(
    tmp_path: Path,
) -> None:
    store = ArtifactStore(tmp_path / "runtime")
    json_artifact = store.immutable_artifacts.put_json(
        key="research/technical.json",
        payload={"as_of": "2026-08-07", "rows": [{"ticker": "BE"}]},
        kind="technical",
        producer_version="technical-v2",
    )
    csv_artifact = store.immutable_artifacts.put_bytes(
        key="account/nav/daily_nav_a.csv",
        content=b"Date,SyntheticNAVGBP\n2026-08-07,100\n",
        kind="nav_series",
        media_type="text/csv",
        producer_version="nav-v1",
    )
    manifest = store.publish_typed(
        scope="all",
        source="test",
        artifacts=[json_artifact, csv_artifact],
    )

    latest = store.latest_manifest()
    assert latest is not None
    assert latest.run_id == manifest.run_id
    assert (store.immutable_snapshots.snapshots_root / manifest.run_id / "manifest.json").is_file()
    assert {item.key for item in manifest.artifacts} == {
        "research/technical.json",
        "account/nav/daily_nav_a.csv",
    }
    assert all(len(item.sha256) == 64 for item in manifest.artifacts)
    assert store.read_json(manifest.run_id, "research/technical.json")["rows"][0]["ticker"] == "BE"
    assert "SyntheticNAVGBP" in store.read_text(
        manifest.run_id,
        "account/nav/daily_nav_a.csv",
    )


def test_artifact_keys_cannot_escape_snapshot(tmp_path: Path) -> None:
    store = ArtifactStore(tmp_path / "runtime")
    artifact = store.immutable_artifacts.put_json(
        key="research/technical.json",
        payload={"rows": []},
        kind="technical",
        producer_version="fixture-v1",
    )
    manifest = store.publish_typed(
        scope="research",
        source="fixture",
        artifacts=[artifact],
    )

    with pytest.raises(ValueError, match="unsafe artifact key"):
        store.artifact_path(manifest.run_id, "../latest.json")


def test_latest_manifest_is_empty_before_first_snapshot(tmp_path: Path) -> None:
    assert ArtifactStore(tmp_path / "runtime").latest_manifest() is None


def test_list_manifests_includes_typed_snapshot_history(tmp_path: Path) -> None:
    store = ArtifactStore(tmp_path / "runtime")
    artifact = store.immutable_artifacts.put_json(
        key="research/technical.json",
        payload={"rows": []},
        kind="technical",
        producer_version="fixture-v1",
    )
    published = store.publish_typed(
        scope="research",
        source="fixture",
        artifacts=[artifact],
    )

    listed = store.list_manifests()

    assert [item.run_id for item in listed] == [published.run_id]


def test_latest_manifest_cache_tracks_cross_process_publication(tmp_path: Path) -> None:
    data_root = tmp_path / "runtime"
    reader = ArtifactStore(data_root)
    writer = ArtifactStore(data_root)
    assert reader.latest_manifest() is None

    artifact = writer.immutable_artifacts.put_json(
        key="research/technical.json",
        payload={"rows": [{"ticker": "GOOGL"}]},
        kind="technical",
        producer_version="fixture-v1",
    )
    first = writer.publish_typed(
        scope="research",
        source="fixture",
        artifacts=[artifact],
    )
    assert reader.latest_manifest().run_id == first.run_id

    second = writer.publish_typed(
        scope="research",
        source="fixture",
        artifacts=[artifact],
    )
    assert reader.latest_manifest().run_id == second.run_id
    assert [item.run_id for item in reader.list_manifests(limit=2)] == [
        second.run_id,
        first.run_id,
    ]


def test_concurrent_publisher_cannot_assign_its_manifest_to_a_newer_pointer(tmp_path, monkeypatch):
    first, second = ArtifactStore(tmp_path), ArtifactStore(tmp_path)
    item = first.immutable_artifacts.put_json(key="fixture.json", payload={"n": 7})
    convert = first._api_manifest
    newest = None

    def interleave(manifest):
        nonlocal newest
        if newest is None:
            newest = second.publish_typed(scope="research", source="second", artifacts=[item])
        return convert(manifest)

    monkeypatch.setattr(first, "_api_manifest", interleave)
    previous = first.publish_typed(scope="research", source="first", artifacts=[item])
    assert first.load_manifest(previous.run_id).source == "first"
    assert first.latest_manifest().run_id == newest.run_id


def test_manifest_reads_do_not_expand_unrelated_payloads(tmp_path, monkeypatch):
    writer = ArtifactStore(tmp_path / "state")
    item = writer.immutable_artifacts.put_json(key="fixture.json", payload={"n": 7})
    published = writer.publish_typed(scope="accounts", source="synthetic", artifacts=[item])
    reader = ArtifactStore(writer.data_root)

    def unexpected(*_args, **_kwargs):
        pytest.fail("manifest-only read expanded an artifact")

    monkeypatch.setattr(reader.immutable_artifacts, "get_ref", unexpected)
    assert reader.latest_manifest().run_id == published.run_id
    unprimed = ArtifactStore(writer.data_root)
    monkeypatch.setattr(unprimed.immutable_artifacts, "get_ref", unexpected)
    assert unprimed.load_manifest(published.run_id).run_id == published.run_id


def test_lazy_manifest_reads_still_reject_corrupt_payloads_and_indexes(tmp_path):
    writer = ArtifactStore(tmp_path / "state")
    item = writer.immutable_artifacts.put_json(key="fixture.json", payload={"n": 7})
    published = writer.publish_typed(scope="accounts", source="synthetic", artifacts=[item])
    item.path.write_bytes(b"corrupted")
    reader = ArtifactStore(writer.data_root)
    assert reader.latest_manifest().run_id == published.run_id
    with pytest.raises(ArtifactIntegrityError):
        reader.read_json(published.run_id, "fixture.json")
    path = writer.immutable_snapshots.snapshots_root / published.run_id / "manifest.json"
    path.write_text("{}")
    assert ArtifactStore(writer.data_root).latest_manifest() is None


@pytest.mark.parametrize(
    "storage_mode",
    ["history", "compressed", "chunked", "packed-history", "packed-compressed", "packed-chunked"],
)
def test_history_download_returns_original_envelope_not_storage_descriptor(
    tmp_path: Path, storage_mode
):
    import gzip

    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from trading_max.infrastructure import ContentAddressedArtifactStore
    from trading_max_api.routes.system import router

    packed = storage_mode.startswith("packed-")
    storage_mode = storage_mode.removeprefix("packed-")
    store = ArtifactStore(tmp_path / "state")
    writer = ContentAddressedArtifactStore(
        store.data_root / "artifacts",
        history_mode="chunked" if storage_mode == "history" else "legacy",
        storage_mode="legacy" if storage_mode == "history" else storage_mode,
    )
    key = "account/nav/valuation_history.json"
    payload = {
        "points": [
            {"bucket_at": "2026-01-01T12:00:00Z", "value": 123.45, "text": "synthetic" * 100}
        ]
        * 128
    }
    item = writer.put_json(key=key, payload=payload)
    if packed:
        records = {"artifact/" + item.ref.artifact_id: item.path.read_bytes()}
        paths = [item.path]
        for directory, prefix in [("json-chunks", "json"), ("history-chunks", "history")]:
            for path in (writer.root / directory).rglob("*.gz"):
                records[prefix + "/" + path.stem] = gzip.decompress(path.read_bytes())
                paths.append(path)
        add_pack(writer.packs, records)
        for path in paths:
            path.unlink()
    manifest = store.publish_typed(scope="accounts", source="fixture", artifacts=[item])
    original = writer.content_bytes(item.ref.artifact_id)
    assert manifest.artifacts[0].size_bytes == len(original)
    assert store.read_json(manifest.run_id, key) == payload
    app = FastAPI()
    app.state.store = store
    app.include_router(router)
    with TestClient(app) as client:
        for url in (f"/v1/artifacts/{key}", f"/v1/snapshots/{manifest.run_id}/artifacts/{key}"):
            response = client.get(url)
            assert response.status_code == 200
            assert response.content == original
            assert response.json()["payload"] == payload
            assert "$format" not in response.json()
