from __future__ import annotations

import csv
import io
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from trading_max.analytics import cfd
from trading_max.application.cfd_stages import CfdAccountStage
from trading_max.application.errors import StageExecutionError
from trading_max.application.stages import StageContext
from trading_max.infrastructure import ContentAddressedArtifactStore, SnapshotStore
from trading_max.ingestion import cfd_imports
from trading_max.ingestion.cfd_imports import CfdImportError, CfdImportStore

TRANSACTION_HEADERS = [
    "Record Type",
    "Date (UTC)",
    "Account currency",
    "Transaction ID",
    "Transaction type",
    "Amount (account currency)",
    "Info",
]


def _transaction_csv(rows: list[tuple[str, str, str, str]]) -> bytes:
    stream = io.StringIO(newline="")
    writer = csv.DictWriter(stream, fieldnames=TRANSACTION_HEADERS, lineterminator="\n")
    writer.writeheader()
    for transaction_id, transaction_type, amount, occurred_at in rows:
        writer.writerow(
            {
                "Record Type": "Transaction",
                "Date (UTC)": occurred_at,
                "Account currency": "GBP",
                "Transaction ID": transaction_id,
                "Transaction type": transaction_type,
                "Amount (account currency)": amount,
                "Info": ("Transfer from Invest account" if transaction_type == "Transfer" else ""),
            }
        )
    return stream.getvalue().encode()


def test_import_store_keeps_originals_and_rebuildable_caches_under_state_root(
    tmp_path: Path,
) -> None:
    state_root = tmp_path / "external-state"
    current = [datetime(2026, 8, 1, 12, tzinfo=UTC)]
    store = CfdImportStore(state_root, clock=lambda: current[0])
    first = _transaction_csv([("transaction-1", "Deposit", "100", "2025-01-01T00:00:00Z")])
    overlap = _transaction_csv(
        [
            ("transaction-1", "Deposit", "100", "2025-01-01T00:00:00Z"),
            ("transaction-2", "Transfer", "25", "2025-01-02T00:00:00Z"),
        ]
    )

    first_result = store.import_bytes("../first.csv", first)
    second_result = store.import_bytes("overlap.csv", overlap)

    assert store.root == state_root.resolve() / "imports" / "trading212" / "cfd"
    assert first_result["file"]["filename"] == "first.csv"
    assert second_result["status"] == "imported"
    assert second_result["ledger"]["total_raw_rows"] == 3
    assert second_result["ledger"]["unique_events"] == 2
    assert second_result["ledger"]["duplicate_events"] == 1
    assert second_result["ledger"]["coverage_end_date"] == "2025-01-02T00:00:00Z"
    assert len(list(store.originals_root.glob("*.csv"))) == 2
    assert store.manifest_path.is_file()
    assert store.ledger_path.is_file()
    assert store.analysis_path.is_file()

    manifest = json.loads(store.manifest_path.read_text(encoding="utf-8"))
    ledger_cache = json.loads(store.ledger_path.read_text(encoding="utf-8"))
    analysis_cache = json.loads(store.analysis_path.read_text(encoding="utf-8"))
    assert len(manifest["files"]) == 2
    assert manifest["summary"]["duplicate_events"] == 1
    assert len(ledger_cache["events"]) == 2
    assert analysis_cache["cash_flows"]["account_cash_flow"] == "125"
    assert analysis_cache["cash_flows"]["household_external_flow"] == "100"

    assert store.status()["is_stale"] is False
    current[0] += timedelta(days=15)
    assert store.status()["is_stale"] is True

    retired = store.set_account_status("retired")
    assert retired["account_status"] == "retired"
    assert retired["stale_reminders_enabled"] is False
    assert retired["is_stale"] is False
    assert CfdImportStore(state_root, clock=lambda: current[0]).status()["account_status"] == (
        "retired"
    )

    active = store.set_account_status("active")
    assert active["stale_reminders_enabled"] is True
    assert active["is_stale"] is True

    overlap_original = store.originals_root / f"{second_result['file']['sha256']}.csv"
    overlap_original.unlink()
    store.ledger_path.unlink()
    store.analysis_path.unlink()

    duplicate = store.import_bytes("same-overlap.csv", overlap)

    assert duplicate["status"] == "duplicate"
    assert duplicate["ledger"]["imported_files"] == 2
    assert duplicate["ledger"]["unique_events"] == 2
    assert duplicate["ledger"]["is_stale"] is False
    assert duplicate["ledger"]["account_status"] == "active"
    assert duplicate["ledger"]["last_imported_at"] == current[0].isoformat()
    assert len(list(store.originals_root.glob("*.csv"))) == 2
    assert overlap_original.read_bytes() == overlap
    assert len(json.loads(store.ledger_path.read_text(encoding="utf-8"))["events"]) == 2
    assert store.analysis_path.is_file()


def test_conflicting_overlap_is_rejected_before_a_new_original_or_manifest_entry(
    tmp_path: Path,
) -> None:
    store = CfdImportStore(tmp_path / "state")
    original = _transaction_csv([("transaction-1", "Deposit", "100", "2026-01-01T00:00:00Z")])
    conflict = _transaction_csv([("transaction-1", "Deposit", "101", "2026-01-01T00:00:00Z")])
    store.import_bytes("original.csv", original)
    before_manifest = store.manifest_path.read_bytes()

    with pytest.raises(CfdImportError, match="conflicting CFD rows"):
        store.import_bytes("conflict.csv", conflict)

    assert store.manifest_path.read_bytes() == before_manifest
    assert len(list(store.originals_root.glob("*.csv"))) == 1
    assert store.status()["imported_files"] == 1


def test_store_rejects_tampered_manifest_digest_without_path_resolution(
    tmp_path: Path,
) -> None:
    store = CfdImportStore(tmp_path / "state")
    store.root.mkdir(parents=True)
    store.manifest_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "parser_version": "test",
                "files": [{"sha256": "../outside", "filename": "bad.csv"}],
                "summary": {},
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(RuntimeError, match="invalid file digest"):
        store.build_ledger()


@pytest.mark.parametrize(
    ("grouped", "expected"),
    [("1,250.00", "1250"), ("+1,250", "1250"), ("(£1,234,567.89)", "-1234567.89")],
)
def test_decimal_comma_rejects_whole_upload_and_allows_corrected_retry(
    tmp_path: Path, grouped: str, expected: str
) -> None:
    store = CfdImportStore(tmp_path)
    first = ("transaction-1", "Adjustment", grouped, "2026-01-01T00:00:00Z")
    second = ("transaction-2", "Deposit", "12,50", "2026-01-02T00:00:00Z")
    store.import_bytes("first.csv", _transaction_csv([first]))
    before = {p: p.read_bytes() for p in store.root.rglob("*") if p.is_file()}

    with pytest.raises(CfdImportError, match=r"next\.csv row 3 .*Amount"):
        store.import_bytes("next.csv", _transaction_csv([first, second]))

    assert {p: p.read_bytes() for p in store.root.rglob("*") if p.is_file()} == before
    corrected = ("transaction-2", "Deposit", "12.50", "2026-01-02T00:00:00Z")
    result = store.import_bytes("next.csv", _transaction_csv([first, corrected]))
    assert result["status"] == "imported"
    ledger = store.build_ledger()
    assert ledger is not None
    assert [event.amount for event in ledger.events] == [Decimal(expected), Decimal("12.50")]


@pytest.mark.parametrize(
    "amount",
    [
        "NaN",
        "sNaN",
        "Infinity",
        "-Infinity",
        "1.250,00",
        "1,25,000",
        "1234,500",
        "12.5,000",
        "1,,234",
        "0,125",
    ],
)
def test_store_rejects_invalid_amounts_before_persistence(tmp_path: Path, amount: str) -> None:
    store = CfdImportStore(tmp_path / "state")
    content = _transaction_csv([("transaction-1", "Deposit", amount, "2026-01-01T00:00:00Z")])

    with pytest.raises(CfdImportError, match="invalid decimal"):
        store.import_bytes("invalid.csv", content)

    assert not store.root.exists()


def test_replay_retains_multiplicity_and_separates_cash_kinds(tmp_path):
    store = CfdImportStore(tmp_path)
    stamp = "2025-01-01T00:00:00Z"
    a = _transaction_csv([("", "Deposit", "10", stamp), ("", "Deposit", "10.00", stamp)])
    b = _transaction_csv([("", "Deposit", "10.0", stamp), ("", "Transfer", "10", stamp)])
    store.import_bytes("a.csv", a)
    store.import_bytes("b.csv", b)
    ledger = store.build_ledger()
    assert len(ledger.events) == 3
    assert ledger.duplicate_event_count == 1
    assert ledger.warnings
    assert len({e.event_id for e in ledger.events}) == 3
    assert sorted(e.transaction_type for e in ledger.events) == ["Deposit", "Deposit", "Transfer"]
    assert sorted(len(e.provenance) for e in ledger.events) == [1, 1, 2]


def test_legacy_status_replays_verified_originals_without_writes(tmp_path):
    store = CfdImportStore(tmp_path)
    for amount in ("10", "10.00"):
        raw = _transaction_csv([("", "Deposit", amount, "2025-01-01T00:00:00Z")])
        store.import_bytes(f"{amount}.csv", raw)
    old = json.loads(store.manifest_path.read_bytes())
    old["parser_version"] = "trading212-cfd-csv-v3"
    old["summary"].update(unique_events=2, duplicate_events=0)
    original = json.dumps(old).encode()
    store.manifest_path.write_bytes(original)
    assert store.status()["unique_events"] == len(store.build_ledger().events) == 1
    assert store.status()["duplicate_events"] == 1
    assert store.manifest_path.read_bytes() == original
    old["summary"]["unique_events"] = 3
    store.manifest_path.write_text(json.dumps(old))
    with pytest.raises(RuntimeError, match="previous ledger count"):
        store.build_ledger()


def _legacy_import(store, monkeypatch, filename, rows, *, bom=b""):
    decimal = cfd._decimal
    with monkeypatch.context() as legacy:
        for module in (cfd, cfd_imports):
            legacy.setattr(module, "PARSER_VERSION", "trading212-cfd-csv-v4")
        legacy.setattr(cfd, "_decimal", lambda value, **kw: decimal(value.replace(",", ""), **kw))
        store.import_bytes(filename, bom + _transaction_csv(rows))


def test_legacy_decimal_correction_keeps_the_original_and_rebuilds_all_scopes(
    tmp_path, monkeypatch
):
    store = CfdImportStore(tmp_path)
    stamp = "2026-01-01T00:00:00Z"
    valid = ("keep", "Deposit", "25", stamp)
    ambiguous = ("deposit", "Deposit", "12,50", stamp)
    corrected = ("deposit", "Deposit", "12.50", stamp)
    _legacy_import(store, monkeypatch, "old.csv", [valid, ambiguous])
    original = next(store.originals_root.glob("*.csv"))
    assert json.loads(store.analysis_path.read_bytes())["cash_flows"]["account_cash_flow"] == "1275"
    artifacts = ContentAddressedArtifactStore(tmp_path / "artifacts")
    refs = [
        artifacts.put_bytes(
            key=f"account/nav/daily_nav_{code}.csv",
            content=b"Date,ExternalFlowGBP\n2026-01-01,0\n",
            kind="nav_series",
            media_type="text/csv",
        ).ref
        for code in "ab"
    ]
    SnapshotStore(tmp_path).publish(scope="accounts", source="fixture", artifacts=refs)
    contexts = [
        StageContext(
            job_id=scope, scope=scope, upstream_artifact_ids=tuple(r.artifact_id for r in refs)
        )
        for scope in ("accounts", "all", "cfd")
    ]
    stage = CfdAccountStage(tmp_path, artifacts)
    for context in contexts:
        with pytest.raises(StageExecutionError, match=r"old\.csv row 3"):
            stage.run(context)
    assert "old.csv row 3" in " ".join(store.status()["warnings"])
    assert store.set_account_status("retired")["account_status"] == "retired"
    before = store.manifest_path.read_bytes()
    for rows in (
        [corrected],
        [("keep", "Deposit", "26", stamp), corrected],
        [valid, ("deposit", "Deposit", "1250", stamp)],
    ):
        with pytest.raises(CfdImportError, match=r"old\.csv row 3"):
            store.import_bytes("unrelated.csv", _transaction_csv(rows))
        assert store.manifest_path.read_bytes() == before
        assert list(store.originals_root.glob("*.csv")) == [original]
    fixed = _transaction_csv([valid, corrected])
    result = store.import_bytes("corrected.csv", fixed)
    assert result["ledger"]["account_status"] == "retired"
    assert result["ledger"]["unique_events"] == 2
    assert original.read_bytes() == _transaction_csv([valid, ambiguous])
    assert store.import_bytes("again.csv", fixed)["status"] == "duplicate"
    store.analysis_path.unlink()
    store.ledger_path.unlink()
    for context in contexts:
        result = CfdAccountStage(tmp_path, artifacts).run(context)
        metrics = next(r for r in result.artifacts if r.key == "account/cfd_metrics.json")
        payload = artifacts.get_json(metrics.artifact_id).payload
        assert Decimal(payload["ending_nav_gbp"]) == Decimal("37.50")


def test_legacy_decimal_corrections_can_be_uploaded_one_original_at_a_time(tmp_path, monkeypatch):
    store = CfdImportStore(tmp_path)
    stamp = "2026-01-01T00:00:00Z"
    for name in ("first", "second"):
        _legacy_import(store, monkeypatch, f"{name}.csv", [(name, "Deposit", "12,50", stamp)])
    _legacy_import(
        store,
        monkeypatch,
        "overlap.csv",
        [("first", "Deposit", "12,50", stamp)],
        bom=b"\xef\xbb\xbf",
    )
    store.import_bytes("first.csv", _transaction_csv([("first", "Deposit", "12.50", stamp)]))
    with pytest.raises(RuntimeError, match=r"second\.csv row 2"):
        store.build_ledger()
    store.import_bytes("second.csv", _transaction_csv([("second", "Deposit", "12.50", stamp)]))
    assert CfdImportStore(tmp_path).build_analysis().cash_flows.account_cash_flow == 25


@pytest.mark.parametrize("damage", ["duplicate", "tampered", "count", "absent_original"])
def test_manifest_validation_precedes_replay_and_writes(tmp_path, damage):
    store = CfdImportStore(tmp_path)
    raw = _transaction_csv([("001", "Deposit", "10", "2026-01-01T00:00:00Z")])
    store.import_bytes("a.csv", raw)
    manifest = json.loads(store.manifest_path.read_bytes())
    original = next(store.originals_root.glob("*.csv"))
    if damage == "tampered":
        original.write_bytes(b"tampered")
    elif damage == "absent_original":
        original.unlink()
    else:
        if damage == "duplicate":
            manifest["files"] *= 2
        else:
            manifest["files"][0]["raw_rows"] += 1
        store.manifest_path.write_text(json.dumps(manifest))
    assert store.status()["unique_events"] == 1

    def retained():
        return {file: file.read_bytes() for file in store.root.rglob("*") if file.is_file()}

    before = retained()
    new = _transaction_csv([("new", "Deposit", "1", "2026-01-02T00:00:00Z")])
    for operation in (
        store.build_ledger,
        lambda: store.set_account_status("retired"),
        lambda: store.import_bytes("next.csv", new),
    ):
        with pytest.raises(RuntimeError, match="CFD"):
            operation()
        assert retained() == before
