from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from trading_max.application import StageContext
from trading_max.application.research_stages import TypedPublishSnapshotStage
from trading_max.infrastructure import (
    ArtifactIntegrityError,
    ContentAddressedArtifactStore,
    SnapshotStore,
)
from trading_max.research.assistant_projection import (
    EVENTS_SLICE_KEY,
    SLICE_INDEX_KEY,
    load_slice,
    sync_assistant_slices,
    ticker_slice_key,
)
from trading_max.research.held_funds import BROKER_SNAPSHOT_KEY, FUND_PRICES_KEY
from trading_max.research.news import NEWS_KEY, NEWS_STATUS_KEY

AS_OF = "2026-02-12T18:00:00Z"


class _SnapshotReader:
    def __init__(self, snapshots: SnapshotStore, artifacts: ContentAddressedArtifactStore) -> None:
        self._snapshots = snapshots
        self._artifacts = artifacts

    def read_json(self, run_id: str, key: str) -> dict:
        manifest = self._snapshots.load(run_id).manifest
        ref = next(item for item in manifest.artifacts if item.key == key)
        return self._artifacts.get_json(ref.artifact_id).payload


def _put(artifacts: ContentAddressedArtifactStore, key: str, payload: dict, kind: str = "research"):
    return artifacts.put_json(key=key, payload=payload, kind=kind, producer_version="test-v1").ref


def _write_watchlist(state_root: Path, tickers: list[str]) -> None:
    payload = {"items": [{"ticker": ticker} for ticker in tickers]}
    (state_root / "watchlist.json").write_text(json.dumps(payload), encoding="utf-8")


def _base_research_refs(
    artifacts: ContentAddressedArtifactStore,
    *,
    tickers: tuple[str, ...] = ("HELD", "UKCO.L", "WATCH", "OTHER"),
    held_summary: str = "Held synthetic summary",
) -> list[str]:
    fund_rows = [
        {
            "ticker": ticker,
            "currency": "GBP" if ticker.endswith(".L") else "USD",
            "name": f"Synthetic {ticker}",
            "business_summary": held_summary if ticker == "HELD" else f"Summary {ticker}",
            "metrics": {
                "fullExchangeName": "LSE" if ticker.endswith(".L") else "NYSE",
                "quoteType": "EQUITY",
                "regularMarketPrice": 100.0,
            },
        }
        for ticker in tickers
    ]
    tech_rows = [
        {
            "ticker": ticker,
            "price": 100.0,
            "currency": "GBP" if ticker.endswith(".L") else "USD",
            "technical_score": 65,
            "price_series": [
                {"date": "2026-02-10", "close": 99.0},
                {"date": "2026-02-11", "close": 100.0},
            ],
        }
        for ticker in tickers
    ]
    fin_rows = [
        {
            "ticker": ticker,
            "financials": {
                "incomeStatement": [{"index": "Total Revenue", "2025-12-31": 1000.0}],
                "evidence": {
                    "news": [
                        {
                            "id": f"fin-{ticker}",
                            "url": "https://news.invalid/shared-story",
                            "title": f"Shared headline {ticker}",
                            "publishedAt": "2026-02-11T12:00:00Z",
                        }
                    ]
                },
            },
        }
        for ticker in tickers
    ]
    val_rows = [
        {
            "ticker": ticker,
            "currency": "USD",
            "method": "dcf",
            "assumptions": {
                "listing": f"LSE:{ticker[:-2]}" if ticker.endswith(".L") else f"US:{ticker}",
                "sharesOutstanding": 100,
                "shareUnit": "ordinary",
                "discountRateInputs": {"costEquity": 0.09, "privateExtra": 0.99},
                "privateScenarioSecret": "synthetic-never-slice",
            },
        }
        for ticker in tickers
    ]
    analyst_rows = [
        {
            "ticker": ticker,
            "analyst": {
                "asOf": AS_OF,
                "earningsEvents": [
                    {"id": f"e-{ticker}", "date": "2026-02-20", "status": "scheduled"}
                ],
            },
        }
        for ticker in tickers
    ]
    refs = [
        _put(
            artifacts,
            "research/fundamentals.json",
            {
                "generated_at": AS_OF,
                "rowClocks": {ticker: {"state": "available", "asOf": AS_OF} for ticker in tickers},
                "rows": fund_rows,
            },
        ),
        _put(artifacts, "research/technical.json", {"generated_at": AS_OF, "rows": tech_rows}),
        _put(
            artifacts,
            "research/market_snapshot.json",
            {"generated_at": AS_OF, "technical": {"generated_at": AS_OF, "rows": tech_rows}},
        ),
        _put(artifacts, "research/financials.json", {"generated_at": AS_OF, "rows": fin_rows}),
        _put(artifacts, "research/valuation.json", {"generated_at": AS_OF, "rows": val_rows}),
        _put(
            artifacts,
            "research/analyst.json",
            {
                "generated_at": AS_OF,
                "rowClocks": {ticker: {"state": "available"} for ticker in tickers},
                "rows": analyst_rows,
            },
        ),
        _put(
            artifacts,
            "research/options.json",
            {
                "generated_at": AS_OF,
                "rows": [{"ticker": ticker, "expiry_count": 1} for ticker in tickers],
            },
        ),
        _put(
            artifacts,
            "research/earnings.json",
            {
                "generated_at": AS_OF,
                "rows": [{"ticker": ticker, "calendar": []} for ticker in tickers],
            },
        ),
        _put(
            artifacts,
            NEWS_KEY,
            {
                "research_symbols": ["HELD", "WATCH"],
                "securities": {
                    "HELD": {
                        "items": [
                            {
                                "id": "z-held-alias",
                                "url": "https://news.invalid/shared-story",
                                "title": "Shared headline HELD",
                                "publishedAt": "2026-02-11T13:00:00Z",
                            }
                        ]
                    },
                    "OTHER": {
                        "items": [
                            {
                                "id": "a-other-canonical",
                                "url": "https://news.invalid/shared-story",
                                "title": "Shared headline OTHER",
                                "publishedAt": "2026-02-11T14:00:00Z",
                            }
                        ]
                    },
                },
            },
        ),
        _put(
            artifacts,
            NEWS_STATUS_KEY,
            {"securities": {"HELD": {"status": "ok"}, "OTHER": {"status": "ok"}}},
        ),
        _put(
            artifacts,
            FUND_PRICES_KEY,
            {"rows": [{"ticker": "HELD", "points": [{"date": "2026-02-11", "close": 10.0}]}]},
        ),
    ]
    return [ref.artifact_id for ref in refs]


def _broker_ref(
    artifacts: ContentAddressedArtifactStore,
    positions: list[dict],
    *,
    fetched_at: str = "2026-02-12T16:00:00Z",
):
    return _put(
        artifacts,
        BROKER_SNAPSHOT_KEY,
        {"accounts": {"A": {"fetched_at": fetched_at, "positions": positions}}},
        kind="account",
    )


def _live_broker_ref(
    artifacts: ContentAddressedArtifactStore,
    positions: list[dict],
    *,
    fetched_at: str = "2026-02-12T17:00:00Z",
    verified: bool = True,
):
    return _put(
        artifacts,
        "account/intraday/broker_values.json",
        {
            "accounts": {
                "A": {
                    "fetched_at": fetched_at,
                    "positions_status": "verified" if verified else "unverified",
                    "checks": {"positions_match_investments": verified},
                    "positions": positions,
                }
            }
        },
        kind="account",
    )


def test_publish_generates_slices_only_for_held_and_watchlist_tickers(tmp_path: Path) -> None:
    artifacts = ContentAddressedArtifactStore(tmp_path / "artifacts")
    snapshots = SnapshotStore(tmp_path, artifacts=artifacts)
    _write_watchlist(tmp_path, ["WATCH"])
    broker = _broker_ref(
        artifacts,
        [
            {"ticker": "HELD", "broker_ticker": "HELD_US_EQ"},
            {"ticker": "UKCO", "broker_ticker": "UKCOl_EQ"},
        ],
    )
    upstream = [*_base_research_refs(artifacts), broker.artifact_id]

    TypedPublishSnapshotStage(artifacts, snapshots).run(
        StageContext(job_id="pub-1", scope="all", upstream_artifact_ids=tuple(upstream))
    )

    manifest = snapshots.latest().manifest
    keys = {ref.key for ref in manifest.artifacts}
    assert SLICE_INDEX_KEY in keys
    assert EVENTS_SLICE_KEY in keys
    assert ticker_slice_key("HELD") in keys
    assert ticker_slice_key("UKCO.L") in keys
    assert ticker_slice_key("WATCH") in keys
    assert ticker_slice_key("OTHER") not in keys

    reader = _SnapshotReader(snapshots, artifacts)
    held_datasets = load_slice(reader, manifest, "HELD")
    assert held_datasets is not None
    assert "price_series" not in held_datasets["research/technical.json"]["rows"][0]
    assert (
        "price_series" not in held_datasets["research/market_snapshot.json"]["technical"]["rows"][0]
    )
    valuation_assumptions = held_datasets["research/valuation.json"]["rows"][0]["assumptions"]
    assert "privateScenarioSecret" not in valuation_assumptions
    assert valuation_assumptions["discountRateInputs"] == {"costEquity": 0.09}
    assert valuation_assumptions["shareUnit"] == "ordinary"

    assert load_slice(reader, manifest, "OTHER") is None

    events_slice = load_slice(reader, manifest)
    assert events_slice is not None
    assert "HELD" in events_slice["covered"]
    assert "WATCH" in events_slice["covered"]
    assert "OTHER" not in events_slice["covered"]
    fin_row = events_slice["datasets"]["research/financials.json"]["rows"][0]
    assert "incomeStatement" not in fin_row["financials"]
    assert "evidence" in fin_row["financials"]
    assert "points" not in events_slice["datasets"][FUND_PRICES_KEY]["rows"][0]
    assert (
        events_slice["article_references"]["https://news.invalid/shared-story"]
        == "a-other-canonical"
    )


def test_partial_refresh_skips_when_unchanged_and_updates_only_changed_ticker_slice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    artifacts = ContentAddressedArtifactStore(tmp_path / "artifacts")
    snapshots = SnapshotStore(tmp_path, artifacts=artifacts)
    _write_watchlist(tmp_path, ["WATCH"])
    broker = _broker_ref(artifacts, [{"ticker": "HELD"}])
    upstream = [*_base_research_refs(artifacts), broker.artifact_id]
    stage = TypedPublishSnapshotStage(artifacts, snapshots)

    stage.run(StageContext(job_id="pub-1", scope="all", upstream_artifact_ids=tuple(upstream)))
    first_refs = {ref.key: ref.artifact_id for ref in snapshots.latest().manifest.artifacts}

    written_keys: list[str] = []
    original_put_json = artifacts.put_json

    def tracking_put_json(*args, **kwargs):
        written_keys.append(kwargs.get("key") or args[0])
        return original_put_json(*args, **kwargs)

    monkeypatch.setattr(artifacts, "put_json", tracking_put_json)
    stage.run(
        StageContext(
            job_id="pub-unchanged", scope="intraday", upstream_artifact_ids=(broker.artifact_id,)
        )
    )
    assert written_keys == []
    second_refs = {ref.key: ref.artifact_id for ref in snapshots.latest().manifest.artifacts}
    assert second_refs[SLICE_INDEX_KEY] == first_refs[SLICE_INDEX_KEY]
    assert second_refs[EVENTS_SLICE_KEY] == first_refs[EVENTS_SLICE_KEY]
    assert second_refs[ticker_slice_key("HELD")] == first_refs[ticker_slice_key("HELD")]
    assert second_refs[ticker_slice_key("WATCH")] == first_refs[ticker_slice_key("WATCH")]

    monkeypatch.setattr(artifacts, "put_json", original_put_json)
    updated_fund = _put(
        artifacts,
        "research/fundamentals.json",
        {
            "generated_at": AS_OF,
            "rows": [
                {
                    "ticker": "HELD",
                    "currency": "USD",
                    "name": "Synthetic HELD Updated",
                    "business_summary": "Updated summary",
                    "metrics": {
                        "fullExchangeName": "NYSE",
                        "quoteType": "EQUITY",
                        "regularMarketPrice": 115.0,
                    },
                }
            ],
        },
    )
    stage.run(
        StageContext(
            job_id="pub-partial",
            scope="research",
            tickers=("HELD",),
            upstream_artifact_ids=(updated_fund.artifact_id,),
        )
    )
    third_manifest = snapshots.latest().manifest
    third_refs = {ref.key: ref.artifact_id for ref in third_manifest.artifacts}
    assert third_refs[SLICE_INDEX_KEY] != first_refs[SLICE_INDEX_KEY]
    assert third_refs[ticker_slice_key("HELD")] != first_refs[ticker_slice_key("HELD")]
    assert third_refs[ticker_slice_key("WATCH")] == first_refs[ticker_slice_key("WATCH")]
    held_datasets = load_slice(_SnapshotReader(snapshots, artifacts), third_manifest, "HELD")
    assert (
        held_datasets["research/fundamentals.json"]["rows"][0]["name"] == "Synthetic HELD Updated"
    )


def test_holdings_and_watchlist_changes_update_slice_set_and_remove_stale_refs(
    tmp_path: Path,
) -> None:
    artifacts = ContentAddressedArtifactStore(tmp_path / "artifacts")
    snapshots = SnapshotStore(tmp_path, artifacts=artifacts)
    _write_watchlist(tmp_path, ["WATCH"])
    broker = _broker_ref(artifacts, [{"ticker": "HELD"}])
    upstream = [
        *_base_research_refs(artifacts, tickers=("HELD", "WATCH", "LIVE", "NEWW", "OTHER")),
        broker.artifact_id,
    ]
    stage = TypedPublishSnapshotStage(artifacts, snapshots)
    stage.run(StageContext(job_id="pub-1", scope="all", upstream_artifact_ids=tuple(upstream)))

    unverified_live = _live_broker_ref(artifacts, [{"ticker": "LIVE"}], verified=False)
    stage.run(
        StageContext(
            job_id="pub-unverified-live",
            scope="intraday",
            upstream_artifact_ids=(unverified_live.artifact_id,),
        )
    )
    unverified_keys = {ref.key for ref in snapshots.latest().manifest.artifacts}
    assert ticker_slice_key("HELD") in unverified_keys
    assert ticker_slice_key("LIVE") not in unverified_keys

    _write_watchlist(tmp_path, ["NEWW"])
    verified_live = _live_broker_ref(artifacts, [{"ticker": "LIVE"}], verified=True)
    stage.run(
        StageContext(
            job_id="pub-changed",
            scope="intraday",
            upstream_artifact_ids=(verified_live.artifact_id,),
        )
    )
    updated_manifest = snapshots.latest().manifest
    updated_keys = {ref.key for ref in updated_manifest.artifacts}
    assert ticker_slice_key("LIVE") in updated_keys
    assert ticker_slice_key("NEWW") in updated_keys
    assert ticker_slice_key("HELD") not in updated_keys
    assert ticker_slice_key("WATCH") not in updated_keys

    events_slice = load_slice(_SnapshotReader(snapshots, artifacts), updated_manifest)
    assert "LIVE" in events_slice["covered"]
    assert "NEWW" in events_slice["covered"]

    refs_by_key = {
        ref.key: ref
        for ref in updated_manifest.artifacts
        if ref.key.startswith("assistant/research/") or ref.key == BROKER_SNAPSHOT_KEY
    }
    sync_assistant_slices(artifacts, tmp_path, refs_by_key)
    assert not any(key.startswith("assistant/research/") for key in refs_by_key)


def test_load_slice_rejects_corrupt_or_mismatched_and_handles_legacy(tmp_path: Path) -> None:
    artifacts = ContentAddressedArtifactStore(tmp_path / "artifacts")
    snapshots = SnapshotStore(tmp_path, artifacts=artifacts)
    fund = _put(artifacts, "research/fundamentals.json", {"rows": [{"ticker": "HELD"}]})
    legacy = snapshots.publish(
        scope="research",
        source="legacy-test",
        artifacts=[fund],
        created_at=datetime(2026, 2, 12, 18, tzinfo=UTC),
    )
    reader = _SnapshotReader(snapshots, artifacts)
    assert load_slice(reader, legacy.manifest, "HELD") is None
    assert load_slice(reader, legacy.manifest) is None

    _write_watchlist(tmp_path, ["EMPTY"])
    refs_by_key = {fund.key: fund}
    sync_assistant_slices(artifacts, tmp_path, refs_by_key)
    published = snapshots.publish(
        scope="research",
        source="slice-test",
        artifacts=list(refs_by_key.values()),
        created_at=datetime(2026, 2, 12, 18, 1, tzinfo=UTC),
    )
    assert load_slice(reader, published.manifest, "EMPTY") == {}
    assert load_slice(reader, published.manifest, "UNLISTED") is None

    other_fund = _put(
        artifacts, "research/fundamentals.json", {"rows": [{"ticker": "HELD", "x": 1}]}
    )
    mismatched_refs = {**refs_by_key, other_fund.key: other_fund}
    mismatched = snapshots.publish(
        scope="research",
        source="mismatch-test",
        artifacts=list(mismatched_refs.values()),
        created_at=datetime(2026, 2, 12, 18, 2, tzinfo=UTC),
    )
    with pytest.raises(ArtifactIntegrityError, match="source mismatch"):
        load_slice(reader, mismatched.manifest, "EMPTY")
    with pytest.raises(ArtifactIntegrityError, match="source mismatch"):
        load_slice(reader, mismatched.manifest)

    events_ref = refs_by_key[EVENTS_SLICE_KEY]
    events_path = artifacts.path_for(events_ref.artifact_id)
    events_path.write_text("{corrupt", encoding="utf-8")
    with pytest.raises(ArtifactIntegrityError):
        load_slice(reader, published.manifest)
