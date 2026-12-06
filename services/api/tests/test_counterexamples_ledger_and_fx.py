"""Counterexamples and positive controls for AUD-4.3, AUD-4.4, and AUD-4.5."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

import pytest

from services.api.tests.counterexample_harness import (
    FULL_INVEST_COLUMNS,
    FakeSyncClient,
    KnownDefectFailure,
    api_client,
    assert_job_succeeded_or_known_defect,
    assert_stage_succeeded,
    bdate_series,
    close_decimal,
    expect_defect,
    format_csv,
    history_loader_from_maps,
    invest_row,
    read_published_nav_rows,
    run_job_via_sqlite,
    snapshot_payload,
    wire_offline_runtime,
)
from services.api.tests.independent_money_ledger import replay_invest_or_isa_csv

_MISSING_FX_STATUS_TOKENS = (
    "missing",
    "unavailable",
    r"no[_ ]?prior",
    "missing_fx",
    "fx_unavailable",
    "absent",
    "unverified",
)
_STALE_FX_STATUS_TOKENS = (
    "stale",
    "expired",
    "outdated",
    "aged",
    "older",
    r"too[_ ]?old",
    "stale_fx",
    "fx_stale",
    r"(?:exceeds?|exceeded|beyond|over)\s+(?:\d+[- ]?day\s+)?(?:age[_ ]?limit|max[_ ]?age)",
    r"(?:age[_ ]?limit|max[_ ]?age)[_ ]?exceeded",
)
_HEALTHY_FX_STATUSES = frozenset({"verified", "available", "ok", "valid", "eligible", "current"})


def _parse_iso_day(value: object) -> date | None:
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    try:
        return date.fromisoformat(raw[:10])
    except ValueError:
        return None


def _iter_json_records(node: Any) -> list[dict[str, Any] | str]:
    """Extract individual event dicts (without merging parent/child containers) and strings."""
    records: list[dict[str, Any] | str] = []
    if isinstance(node, Mapping):
        scalar_record: dict[str, Any] = {
            str(k): v for k, v in node.items() if not isinstance(v, (Mapping, list))
        }
        quote_child = node.get("quote") or node.get("fx_quote")
        if isinstance(quote_child, Mapping) and all(
            not isinstance(v, (Mapping, list)) for v in quote_child.values()
        ):
            child_ccy = str(quote_child.get("currency") or "").strip().upper()
            parent_ccy = str(scalar_record.get("currency") or "").strip().upper()
            if not child_ccy or not parent_ccy or child_ccy == parent_ccy:
                for qk in ("observed_at", "quote_date", "rate_date", "status", "reason"):
                    if qk in quote_child and qk not in scalar_record:
                        scalar_record[f"quote_{qk}"] = quote_child[qk]
        if any(
            k in scalar_record
            for k in (
                "currency",
                "quote_currency",
                "pair",
                "occurred_at",
                "date",
                "event_date",
                "status",
                "reason",
                "unavailable_reason",
                "fx_status",
            )
        ):
            records.append(scalar_record)
        for val in node.values():
            if isinstance(val, (Mapping, list)):
                records.extend(_iter_json_records(val))
    elif isinstance(node, list):
        for item in node:
            if isinstance(item, str):
                records.append(item)
            elif isinstance(item, (Mapping, list)):
                records.extend(_iter_json_records(item))
    return records


def _dict_binds_fx_anomaly(
    record: Mapping[str, Any],
    *,
    event_date: str,
    currency: str,
    status_tokens: Sequence[str],
    require_age_over_7: bool,
) -> bool:
    ccy_upper = currency.upper()
    ccy_fields = [
        str(record[k]).strip().upper()
        for k in ("currency", "quote_currency", "native_currency", "ccy", "pair", "symbol")
        if record.get(k) not in (None, "")
    ]
    if ccy_fields:
        if not any(val == ccy_upper or val.startswith(f"GBP{ccy_upper}") for val in ccy_fields):
            return False
    else:
        text_fallback = " ".join(
            str(record.get(k) or "") for k in ("reason", "unavailable_reason", "warning", "message")
        ).lower()
        if (
            re.search(
                rf"\b(?:{re.escape(currency.lower())}|gbp{re.escape(currency.lower())})\b",
                text_fallback,
            )
            is None
        ):
            return False

    date_fields = [
        str(record[k]).strip()
        for k in ("occurred_at", "event_date", "date", "trade_date", "valuation_date")
        if record.get(k) not in (None, "")
    ]
    if date_fields:
        if not any(val.startswith(event_date) for val in date_fields):
            return False
    else:
        text_fallback = " ".join(
            str(record.get(k) or "") for k in ("reason", "unavailable_reason", "warning", "message")
        )
        if event_date not in text_fallback:
            return False

    fx_context = any(
        k in record
        for k in (
            "fx_status",
            "native_per_gbp",
            "observed_at",
            "quote_observed_at",
            "quote_date",
            "fx_observed_at",
        )
    ) or (
        re.search(
            r"\b(?:fx|exchange[_ ]?rate|gbpusd|missing_fx|stale_fx|fx_unavailable|fx_stale)\b",
            json.dumps(dict(record), sort_keys=True).lower(),
        )
        is not None
    )
    if not fx_context:
        return False

    status_vals = [
        str(record[k]).strip().lower()
        for k in ("status", "fx_status", "state")
        if record.get(k) not in (None, "")
    ]
    reason_vals = [
        str(record[k]).strip().lower()
        for k in (
            "reason",
            "unavailable_reason",
            "error",
            "warning",
            "message",
            "issue",
            "quote_status",
            "quote_reason",
        )
        if record.get(k) not in (None, "")
    ]
    if any(val in _HEALTHY_FX_STATUSES for val in status_vals) and not reason_vals:
        return False
    if "amount_gbp" in record and not status_vals and not reason_vals:
        return False

    anomaly_text = " ".join([*status_vals, *reason_vals])
    if not anomaly_text or (
        any(val in _HEALTHY_FX_STATUSES for val in status_vals)
        and not any(re.search(r"\b(?:" + "|".join(status_tokens) + r")\b", r) for r in reason_vals)
    ):
        return False

    if re.search(r"\b(?:" + "|".join(status_tokens) + r")\b", anomaly_text) is None:
        return False

    if require_age_over_7:
        ev_day = _parse_iso_day(event_date)
        for qk in ("observed_at", "quote_observed_at", "quote_date", "fx_observed_at", "rate_date"):
            q_day = _parse_iso_day(record.get(qk))
            if ev_day is not None and q_day is not None and (ev_day - q_day).days <= 7:
                return False
        for ak in ("age_days", "quote_age_days", "fx_age_days", "age"):
            if record.get(ak) not in (None, ""):
                try:
                    if Decimal(str(record[ak])) <= Decimal("7"):
                        return False
                except (ArithmeticError, InvalidOperation, TypeError, ValueError):
                    continue
    return True


def _record_binds_fx_anomaly(
    record: str | Mapping[str, Any],
    *,
    event_date: str,
    currency: str,
    status_tokens: Sequence[str],
    require_age_over_7: bool = False,
) -> bool:
    if isinstance(record, Mapping):
        return _dict_binds_fx_anomaly(
            record,
            event_date=event_date,
            currency=currency,
            status_tokens=status_tokens,
            require_age_over_7=require_age_over_7,
        )

    low = record.lower()
    ccy = currency.lower()
    has_ccy = re.search(rf"\b(?:{re.escape(ccy)}|gbp{re.escape(ccy)})\b", low) is not None
    has_date = event_date in low
    has_fx = (
        re.search(
            r"\b(?:fx|exchange[_ ]?rate|gbpusd|missing_fx|stale_fx|fx_unavailable|fx_stale)\b",
            low,
        )
        is not None
    )
    if not (has_ccy and has_date and has_fx):
        return False
    if re.search(
        r"\b(?:status|fx_status|state)\s*[=:]\s*(?:verified|available|ok|valid|eligible)\b",
        low,
    ):
        return False
    if re.search(r"\bcoverage\s+verified\b", low):
        return False
    if require_age_over_7:
        age_match = re.search(r"\bage(?:_days)?\s*[=:]\s*(\d+)\b", low)
        if age_match is not None and int(age_match.group(1)) <= 7:
            return False
    return re.search(r"\b(?:" + "|".join(status_tokens) + r")\b", low) is not None


def _assert_fx_anomaly_evidence(
    store: Any,
    manifest: Any,
    nav_rows: Sequence[dict[str, str]],
    job_log: str,
    *,
    event_date: str,
    currency: str,
    status_tokens: Sequence[str],
    require_age_over_7: bool = False,
) -> None:
    day_csv = next(row for row in nav_rows if row["Date"] == event_date)
    assert day_csv["PerformanceStatus"] != "eligible", day_csv
    assert day_csv["DailyReturn"] == "", day_csv

    candidates: list[dict[str, Any] | str] = []
    for ref in manifest.artifacts:
        candidates.extend(str(w) for w in ref.warnings)
        if ref.key.startswith("account/") and ref.key.endswith(".json"):
            payload = json.loads(store.read_text(manifest.run_id, ref.key))
            candidates.extend(_iter_json_records(payload))
    candidates.extend(job_log.splitlines())

    assert any(
        _record_binds_fx_anomaly(
            record,
            event_date=event_date,
            currency=currency,
            status_tokens=status_tokens,
            require_age_over_7=require_age_over_7,
        )
        for record in candidates
    ), (
        f"no FX anomaly record bound currency={currency!r}, event_date={event_date!r}, "
        f"and status={status_tokens!r}"
    )


# ---------------------------------------------------------------------------
# AUD-4.3: Negative position without a source buy + documented opening control
# ---------------------------------------------------------------------------


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefectFailure,
    reason=(
        "AUD-4.3: intermediate negative share balance without source buy clamps lots in "
        "capital_recovery and fails instead of suspending performance"
    ),
)
def test_intermediate_negative_position_suspends_performance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = [
        invest_row("Deposit", "2026-01-02 09:00:00", "200.00", rid="D1"),
        invest_row(
            "Market buy",
            "2026-01-02 10:00:00",
            "100.00",
            rid="B0",
            isin="US0000000002",
            ticker="BBB",
            shares="1",
            price="100.00",
            price_currency="GBP",
            exchange_rate="1",
        ),
        invest_row(
            "Market sell",
            "2026-01-05 10:00:00",
            "100.00",
            rid="S1",
            isin="US0000000001",
            ticker="AAA",
            shares="1",
            price="100.00",
            price_currency="GBP",
            exchange_rate="1",
        ),
        invest_row(
            "Market buy",
            "2026-01-06 10:00:00",
            "100.00",
            rid="B1",
            isin="US0000000001",
            ticker="AAA",
            shares="1",
            price="100.00",
            price_currency="GBP",
            exchange_rate="1",
        ),
    ]
    csv_text = format_csv(FULL_INVEST_COLUMNS, rows)
    as_of = datetime(2026, 1, 7, 20, 0, tzinfo=UTC)
    prices = {
        "isin:US0000000001": bdate_series("2025-12-20", "2026-01-08", "100.00"),
        "isin:US0000000002": bdate_series("2025-12-20", "2026-01-08", "100.00"),
    }
    expected = replay_invest_or_isa_csv(
        [csv_text],
        as_of=as_of,
        prices_native=prices,
        price_currencies={"isin:US0000000001": "GBP", "isin:US0000000002": "GBP"},
    )
    assert expected.has_unsourced_negative_position is True
    assert expected.twr is None

    client = FakeSyncClient(
        columns=FULL_INVEST_COLUMNS,
        rows=rows,
        snapshot_payload=snapshot_payload(
            fetched_at_utc=as_of.isoformat().replace("+00:00", "Z"),
            cash_gbp="100.00",
            investments_gbp="100.00",
            positions=[
                {
                    "ticker": "BBB",
                    "name": "Beta Corp",
                    "isin": "US0000000002",
                    "quantity": "1",
                    "current_price": "100.00",
                    "average_price": "100.00",
                    "current_value_gbp": "100.00",
                    "total_cost_gbp": "100.00",
                    "price_currency": "GBP",
                }
            ],
        ),
    )
    history_loader = history_loader_from_maps(
        {
            "GBPUSD=X": bdate_series("2025-12-15", "2026-01-08", "1.25"),
            "AAA.L": prices["isin:US0000000001"],
            "BBB.L": prices["isin:US0000000002"],
        }
    )
    _store, manager = wire_offline_runtime(
        tmp_path,
        monkeypatch,
        history_loader=history_loader,
        clients={"invest": client},
        sync_window=(date(2026, 1, 1), date(2026, 1, 7)),
        history_floor="2026-01-01",
    )
    try:
        completed = run_job_via_sqlite(manager)
    finally:
        manager.close()

    assert_stage_succeeded(completed, "broker.sync")
    assert_stage_succeeded(completed, "portfolio.lookthrough")
    assert_job_succeeded_or_known_defect(
        completed,
        defect_id="AUD-4.3",
        expected_stage_errors={
            "accounts.capital_recovery": ("ledger and broker holdings do not reconcile",),
        },
    )
    with api_client(tmp_path) as api:
        dash_resp = api.get("/v1/dashboard")
        assert dash_resp.status_code == 200, dash_resp.text
        dash = dash_resp.json()
        hist_resp = api.get("/v1/dashboard/history?range=ALL&scope=invest")
        assert hist_resp.status_code == 200, hist_resp.text
        hist = hist_resp.json()

    with expect_defect("AUD-4.3"):
        acct = dash["accounts"][0]
        assert expected.cash_gbp is not None
        assert expected.nav_gbp is not None
        assert acct["twr"] is expected.twr
        assert close_decimal(acct["cashGbp"], expected.cash_gbp)
        assert close_decimal(acct["totalValueGbp"], expected.nav_gbp)
        assert hist["nav"][-1]["flowStatus"] != "daily_official"
        assert hist["nav"][-1].get("investTwr") is None


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefectFailure,
    reason="AUD-4.3: selling more shares than bought fabricates realized net profit and eligible TWR",
)
def test_oversell_more_shares_than_bought_suspends_realized_profit_and_twr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = [
        invest_row("Deposit", "2026-01-02 09:00:00", "1100.00", rid="D1"),
        invest_row(
            "Market buy",
            "2026-01-02 10:00:00",
            "100.00",
            rid="B0",
            isin="US0000000002",
            ticker="BBB",
            shares="1",
            price="100.00",
            price_currency="GBP",
            exchange_rate="1",
        ),
        invest_row(
            "Market buy",
            "2026-01-03 10:00:00",
            "1000.00",
            rid="B1",
            isin="US0000000001",
            ticker="AAA",
            shares="10",
            price="100.00",
            price_currency="GBP",
            exchange_rate="1",
        ),
        invest_row(
            "Market sell",
            "2026-01-05 10:00:00",
            "1500.00",
            rid="S1",
            isin="US0000000001",
            ticker="AAA",
            shares="15",
            price="100.00",
            price_currency="GBP",
            exchange_rate="1",
        ),
    ]
    csv_text = format_csv(FULL_INVEST_COLUMNS, rows)
    as_of = datetime(2026, 1, 6, 20, 0, tzinfo=UTC)
    prices = {
        "isin:US0000000001": bdate_series("2025-12-20", "2026-01-07", "100.00"),
        "isin:US0000000002": bdate_series("2025-12-20", "2026-01-07", "100.00"),
    }
    expected = replay_invest_or_isa_csv(
        [csv_text],
        as_of=as_of,
        prices_native=prices,
        price_currencies={"isin:US0000000001": "GBP", "isin:US0000000002": "GBP"},
    )
    assert expected.realized_net_gbp is None
    assert expected.twr is None

    client = FakeSyncClient(
        columns=FULL_INVEST_COLUMNS,
        rows=rows,
        snapshot_payload=snapshot_payload(
            fetched_at_utc=as_of.isoformat().replace("+00:00", "Z"),
            cash_gbp="1500.00",
            investments_gbp="100.00",
            positions=[
                {
                    "ticker": "BBB",
                    "name": "Beta Corp",
                    "isin": "US0000000002",
                    "quantity": "1",
                    "current_price": "100.00",
                    "average_price": "100.00",
                    "current_value_gbp": "100.00",
                    "total_cost_gbp": "100.00",
                    "price_currency": "GBP",
                }
            ],
        ),
    )
    history_loader = history_loader_from_maps(
        {
            "GBPUSD=X": bdate_series("2025-12-15", "2026-01-07", "1.25"),
            "AAA.L": prices["isin:US0000000001"],
            "BBB.L": prices["isin:US0000000002"],
        }
    )
    _store, manager = wire_offline_runtime(
        tmp_path,
        monkeypatch,
        history_loader=history_loader,
        clients={"invest": client},
        sync_window=(date(2026, 1, 1), date(2026, 1, 6)),
        history_floor="2026-01-01",
    )
    try:
        completed = run_job_via_sqlite(manager)
    finally:
        manager.close()

    assert_stage_succeeded(completed, "broker.sync")
    assert_stage_succeeded(completed, "portfolio.lookthrough")
    assert completed.status.value == "succeeded", completed.error
    with api_client(tmp_path) as api:
        dash_resp = api.get("/v1/dashboard")
        assert dash_resp.status_code == 200, dash_resp.text
        dash = dash_resp.json()

    with expect_defect("AUD-4.3"):
        assert dash["accounts"][0]["twr"] is expected.twr
        assert dash["accountReport"]["policy"]["a_campaign"]["status"] != "available"


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefectFailure,
    reason=(
        "AUD-4.3: selling an unowned security with zero buys still passes reconciliation and "
        "publishes eligible TWR"
    ),
)
def test_unsourced_sell_without_any_buy_suspends_performance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = [
        invest_row("Deposit", "2026-01-02 09:00:00", "100.00", rid="D1"),
        invest_row(
            "Market sell",
            "2026-01-05 10:00:00",
            "100.00",
            rid="S1",
            isin="US0000000003",
            ticker="CCC",
            shares="10",
            price="10.00",
            price_currency="GBP",
            exchange_rate="1",
        ),
        invest_row(
            "Market buy",
            "2026-01-06 10:00:00",
            "200.00",
            rid="B1",
            isin="US0000000002",
            ticker="BBB",
            shares="2",
            price="100.00",
            price_currency="GBP",
            exchange_rate="1",
        ),
    ]
    csv_text = format_csv(FULL_INVEST_COLUMNS, rows)
    as_of = datetime(2026, 1, 7, 20, 0, tzinfo=UTC)
    prices = {
        "isin:US0000000002": bdate_series("2025-12-20", "2026-01-08", "100.00"),
        "isin:US0000000003": bdate_series("2025-12-20", "2026-01-08", "10.00"),
    }
    expected = replay_invest_or_isa_csv(
        [csv_text],
        as_of=as_of,
        prices_native=prices,
        price_currencies={"isin:US0000000002": "GBP", "isin:US0000000003": "GBP"},
    )
    assert expected.has_unsourced_negative_position is True
    assert expected.twr is None

    client = FakeSyncClient(
        columns=FULL_INVEST_COLUMNS,
        rows=rows,
        snapshot_payload=snapshot_payload(
            fetched_at_utc=as_of.isoformat().replace("+00:00", "Z"),
            cash_gbp="0.00",
            investments_gbp="200.00",
            positions=[
                {
                    "ticker": "BBB",
                    "name": "Beta Corp",
                    "isin": "US0000000002",
                    "quantity": "2",
                    "current_price": "100.00",
                    "average_price": "100.00",
                    "current_value_gbp": "200.00",
                    "total_cost_gbp": "200.00",
                    "price_currency": "GBP",
                }
            ],
        ),
    )
    history_loader = history_loader_from_maps(
        {
            "GBPUSD=X": bdate_series("2025-12-15", "2026-01-08", "1.25"),
            "BBB.L": prices["isin:US0000000002"],
            "CCC.L": prices["isin:US0000000003"],
        }
    )
    _store, manager = wire_offline_runtime(
        tmp_path,
        monkeypatch,
        history_loader=history_loader,
        clients={"invest": client},
        sync_window=(date(2026, 1, 1), date(2026, 1, 7)),
        history_floor="2026-01-01",
    )
    try:
        completed = run_job_via_sqlite(manager)
    finally:
        manager.close()

    assert completed.status.value == "succeeded", completed.error
    with api_client(tmp_path) as api:
        dash_resp = api.get("/v1/dashboard")
        assert dash_resp.status_code == 200, dash_resp.text
        dash = dash_resp.json()
        hist_resp = api.get("/v1/dashboard/history?range=ALL&scope=invest")
        assert hist_resp.status_code == 200, hist_resp.text
        hist = hist_resp.json()

    with expect_defect("AUD-4.3"):
        assert dash["accounts"][0]["twr"] is expected.twr
        assert hist["nav"][-1]["flowStatus"] != "daily_official"


def test_invest_sell_with_documented_opening_buy_publishes_realized_and_twr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Passing Invest control: prior-year opening buy sold in current window remains valid."""
    rows = [
        invest_row("Deposit", "2025-12-15 09:00:00", "1100.00", rid="D25"),
        invest_row(
            "Market buy",
            "2025-12-15 10:00:00",
            "1000.00",
            rid="B25-AAA",
            isin="US0000000001",
            ticker="AAA",
            shares="10",
            price="100.00",
            price_currency="GBP",
            exchange_rate="1",
        ),
        invest_row(
            "Market buy",
            "2025-12-15 10:30:00",
            "100.00",
            rid="B25-BBB",
            isin="US0000000002",
            ticker="BBB",
            shares="1",
            price="100.00",
            price_currency="GBP",
            exchange_rate="1",
        ),
        invest_row(
            "Market sell",
            "2026-01-05 10:00:00",
            "1100.00",
            rid="S26-AAA",
            isin="US0000000001",
            ticker="AAA",
            shares="10",
            price="110.00",
            price_currency="GBP",
            exchange_rate="1",
        ),
    ]
    csv_text = format_csv(FULL_INVEST_COLUMNS, rows)
    as_of = datetime(2026, 1, 6, 20, 0, tzinfo=UTC)
    prices = {
        "isin:US0000000001": {
            **bdate_series("2025-12-01", "2026-01-02", "100.00"),
            **bdate_series("2026-01-05", "2026-01-06", "110.00"),
        },
        "isin:US0000000002": {
            **bdate_series("2025-12-01", "2026-01-05", "100.00"),
            date(2026, 1, 6): Decimal("120.00"),
        },
    }
    expected = replay_invest_or_isa_csv(
        [csv_text],
        as_of=as_of,
        prices_native=prices,
        price_currencies={"isin:US0000000001": "GBP", "isin:US0000000002": "GBP"},
    )
    assert expected.has_unsourced_negative_position is False
    assert expected.realized_net_gbp == Decimal("100.00")
    assert expected.twr is not None

    client = FakeSyncClient(
        columns=FULL_INVEST_COLUMNS,
        rows=rows,
        snapshot_payload=snapshot_payload(
            fetched_at_utc=as_of.isoformat().replace("+00:00", "Z"),
            cash_gbp="1100.00",
            investments_gbp="120.00",
            realized_pnl="100.00",
            positions=[
                {
                    "ticker": "BBB",
                    "name": "Beta Corp",
                    "isin": "US0000000002",
                    "quantity": "1",
                    "current_price": "120.00",
                    "average_price": "100.00",
                    "current_value_gbp": "120.00",
                    "total_cost_gbp": "100.00",
                    "price_currency": "GBP",
                }
            ],
        ),
    )
    history_loader = history_loader_from_maps(
        {
            "GBPUSD=X": bdate_series("2025-12-01", "2026-01-06", "1.25"),
            "AAA.L": prices["isin:US0000000001"],
            "BBB.L": prices["isin:US0000000002"],
        }
    )
    _store, manager = wire_offline_runtime(
        tmp_path,
        monkeypatch,
        history_loader=history_loader,
        clients={"invest": client},
        sync_window=(date(2026, 1, 1), date(2026, 1, 6)),
        history_floor="2025-01-01",
    )
    try:
        completed = run_job_via_sqlite(manager)
    finally:
        manager.close()

    assert completed.status.value == "succeeded", completed.error
    with api_client(tmp_path) as api:
        dash = api.get("/v1/dashboard").json()
        acct = dash["accounts"][0]
        assert expected.cash_gbp is not None
        assert expected.nav_gbp is not None
        assert expected.realized_net_gbp is not None
        assert expected.twr is not None
        assert close_decimal(acct["cashGbp"], expected.cash_gbp)
        assert close_decimal(acct["totalValueGbp"], expected.nav_gbp)
        assert close_decimal(acct["twr"], expected.twr, tol=Decimal("1e-9"))
        assert dash["accountReport"]["policy"]["a_campaign"]["status"] == "available"
        assert close_decimal(
            dash["accountReport"]["policy"]["a_campaign"]["expectancy"],
            expected.realized_net_gbp,
        )
        assert close_decimal(
            dash["accountReviews"]["A"]["realisedTradeQuality"]["net_result_gbp"],
            expected.realized_net_gbp,
        )


# ---------------------------------------------------------------------------
# AUD-4.4: Point-in-time FX (no future backfill, age limit, settlement priority)
# ---------------------------------------------------------------------------


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefectFailure,
    reason="AUD-4.4: leading FX gap discards pre-start quote and backfills from future FX quotes",
)
def test_holiday_opening_uses_prior_fx_and_ignores_future_fx_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = [
        invest_row(
            "Deposit",
            "2025-12-25 10:00:00",
            "100.00",
            rid="DEP-USD",
            total_currency="USD",
        ),
        invest_row(
            "Market buy",
            "2025-12-29 15:00:00",
            "100.00",
            rid="BUY-USD",
            isin="US0000000001",
            ticker="AAA",
            shares="1",
            price="100.00",
            price_currency="USD",
            exchange_rate="1",
            total_currency="USD",
        ),
    ]
    csv_text = format_csv(FULL_INVEST_COLUMNS, rows)
    as_of = datetime(2025, 12, 30, 20, 0, tzinfo=UTC)
    prices = {
        "isin:US0000000001": {
            date(2025, 12, 24): Decimal("100.00"),
            date(2025, 12, 29): Decimal("100.00"),
            date(2025, 12, 30): Decimal("100.00"),
        }
    }

    dec25_flows: list[float] = []
    for future_rate_str in ("1.50", "2.00"):
        future_rate = Decimal(future_rate_str)
        fx_series = {
            date(2025, 12, 24): Decimal("1.25"),
            date(2025, 12, 29): future_rate,
            date(2025, 12, 30): future_rate,
        }
        expected = replay_invest_or_isa_csv(
            [csv_text],
            as_of=as_of,
            prices_native=prices,
            price_currencies={"isin:US0000000001": "USD"},
            fx_rates_per_gbp={"USD": fx_series},
        )
        run_root = tmp_path / f"fx-{future_rate_str}"
        run_root.mkdir()
        val_gbp = f"{(Decimal('100.00') / future_rate):.8f}"
        client = FakeSyncClient(
            columns=FULL_INVEST_COLUMNS,
            rows=rows,
            snapshot_payload=snapshot_payload(
                fetched_at_utc=as_of.isoformat().replace("+00:00", "Z"),
                cash_gbp="0.00",
                investments_gbp=val_gbp,
                positions=[
                    {
                        "ticker": "AAA",
                        "name": "Alpha Corp",
                        "isin": "US0000000001",
                        "quantity": "1",
                        "current_price": "100.00",
                        "average_price": "100.00",
                        "current_value_gbp": val_gbp,
                        "total_cost_gbp": val_gbp,
                        "price_currency": "USD",
                    }
                ],
            ),
        )
        history_loader = history_loader_from_maps(
            {
                "GBPUSD=X": fx_series,
                "AAA": prices["isin:US0000000001"],
            }
        )
        _store, manager = wire_offline_runtime(
            run_root,
            monkeypatch,
            history_loader=history_loader,
            clients={"invest": client},
            sync_window=(date(2025, 12, 1), date(2025, 12, 30)),
            history_floor="2025-12-01",
        )
        try:
            completed = run_job_via_sqlite(manager)
            assert completed.status.value == "succeeded", completed.error
        finally:
            manager.close()

        with api_client(run_root) as api:
            hist_resp = api.get("/v1/dashboard/history?range=ALL&scope=invest")
            assert hist_resp.status_code == 200, hist_resp.text
            hist = hist_resp.json()
            dec25_point = next(p for p in hist["nav"] if p["date"] == "2025-12-25")

        with expect_defect("AUD-4.4"):
            assert expected.daily[0].external_flow_gbp is not None
            assert expected.daily[0].nav_gbp is not None
            assert close_decimal(
                dec25_point.get("investNetContributionsGbp"), expected.daily[0].external_flow_gbp
            )
            assert close_decimal(dec25_point.get("invest"), expected.daily[0].nav_gbp)
            dec25_flows.append(float(dec25_point["investNetContributionsGbp"]))

    with expect_defect("AUD-4.4"):
        assert dec25_flows[0] == pytest.approx(dec25_flows[1], abs=1e-6)


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefectFailure,
    reason=(
        "AUD-4.4: missing historical FX before first quote backfills from future FX instead of "
        "suspending performance with explicit missing-FX evidence"
    ),
)
def test_missing_prior_fx_never_backfills_from_future_quote(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = [
        invest_row(
            "Deposit",
            "2026-01-02 10:00:00",
            "100.00",
            rid="DEP-USD",
            total_currency="USD",
        ),
        invest_row(
            "Market buy",
            "2026-01-06 15:00:00",
            "100.00",
            rid="BUY-USD",
            isin="US0000000001",
            ticker="AAA",
            shares="1",
            price="100.00",
            price_currency="USD",
            exchange_rate="1",
            total_currency="USD",
        ),
    ]
    csv_text = format_csv(FULL_INVEST_COLUMNS, rows)
    as_of = datetime(2026, 1, 7, 20, 0, tzinfo=UTC)
    prices = {
        "isin:US0000000001": {
            date(2026, 1, 6): Decimal("100.00"),
            date(2026, 1, 7): Decimal("100.00"),
        }
    }
    fx_series = {
        date(2026, 1, 6): Decimal("1.25"),
        date(2026, 1, 7): Decimal("1.25"),
    }
    expected = replay_invest_or_isa_csv(
        [csv_text],
        as_of=as_of,
        prices_native=prices,
        price_currencies={"isin:US0000000001": "USD"},
        fx_rates_per_gbp={"USD": fx_series},
    )
    assert expected.performance_eligible is False
    assert expected.twr is None
    assert expected.missing_fx_events

    client = FakeSyncClient(
        columns=FULL_INVEST_COLUMNS,
        rows=rows,
        snapshot_payload=snapshot_payload(
            fetched_at_utc=as_of.isoformat().replace("+00:00", "Z"),
            cash_gbp="0.00",
            investments_gbp="80.00",
            positions=[
                {
                    "ticker": "AAA",
                    "name": "Alpha Corp",
                    "isin": "US0000000001",
                    "quantity": "1",
                    "current_price": "100.00",
                    "average_price": "100.00",
                    "current_value_gbp": "80.00",
                    "total_cost_gbp": "80.00",
                    "price_currency": "USD",
                }
            ],
        ),
    )
    history_loader = history_loader_from_maps(
        {
            "GBPUSD=X": fx_series,
            "AAA": prices["isin:US0000000001"],
        }
    )
    store, manager = wire_offline_runtime(
        tmp_path,
        monkeypatch,
        history_loader=history_loader,
        clients={"invest": client},
        sync_window=(date(2026, 1, 1), date(2026, 1, 7)),
        history_floor="2026-01-01",
    )
    try:
        completed = run_job_via_sqlite(manager)
    finally:
        manager.close()

    assert_stage_succeeded(completed, "broker.sync")
    assert completed.status.value == "succeeded", completed.error
    nav_rows = read_published_nav_rows(store, "A")
    manifest = store.latest_manifest()
    assert manifest is not None
    with api_client(tmp_path) as api:
        dash_resp = api.get("/v1/dashboard")
        assert dash_resp.status_code == 200, dash_resp.text
        dash = dash_resp.json()
        hist_resp = api.get("/v1/dashboard/history?range=ALL&scope=invest")
        assert hist_resp.status_code == 200, hist_resp.text
        hist = hist_resp.json()
        job_log = api.get(f"/v1/jobs/{completed.job_id}/log").text

    jan2_point = next(p for p in hist["nav"] if p["date"] == "2026-01-02")
    with expect_defect("AUD-4.4"):
        assert dash["accounts"][0]["twr"] is expected.twr
        assert dash["accounts"][0]["netExternalFlowsGbp"] is expected.external_flow_gbp
        assert jan2_point["flowStatus"] != "daily_official"
        assert jan2_point.get("investNetContributionsGbp") is None
        assert hist["nav"][-1]["flowStatus"] != "daily_official"
        assert hist["nav"][-1].get("investNetContributionsGbp") is None
        assert hist["nav"][-1].get("investTwr") is None

        _assert_fx_anomaly_evidence(
            store,
            manifest,
            nav_rows,
            job_log,
            event_date="2026-01-02",
            currency="USD",
            status_tokens=_MISSING_FX_STATUS_TOKENS,
        )


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefectFailure,
    reason="AUD-4.4: FX quote older than 7 days is forward-filled instead of suspending performance",
)
def test_stale_prior_fx_beyond_age_limit_suspends_performance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = [
        invest_row(
            "Deposit",
            "2026-01-15 10:00:00",
            "100.00",
            rid="DEP-USD",
            total_currency="USD",
        ),
        invest_row(
            "Market buy",
            "2026-01-20 15:00:00",
            "100.00",
            rid="BUY-USD",
            isin="US0000000001",
            ticker="AAA",
            shares="1",
            price="100.00",
            price_currency="USD",
            exchange_rate="1",
            total_currency="USD",
        ),
    ]
    csv_text = format_csv(FULL_INVEST_COLUMNS, rows)
    as_of = datetime(2026, 1, 21, 20, 0, tzinfo=UTC)
    prices = {
        "isin:US0000000001": {
            date(2026, 1, 20): Decimal("100.00"),
            date(2026, 1, 21): Decimal("100.00"),
        }
    }
    # 2026-01-02 is 13 days before 2026-01-15 (inside 14-day fetch window, > 7-day age limit)
    fx_series = {
        date(2026, 1, 2): Decimal("1.25"),
        date(2026, 1, 19): Decimal("1.50"),
        date(2026, 1, 20): Decimal("1.50"),
        date(2026, 1, 21): Decimal("1.50"),
    }
    expected = replay_invest_or_isa_csv(
        [csv_text],
        as_of=as_of,
        prices_native=prices,
        price_currencies={"isin:US0000000001": "USD"},
        fx_rates_per_gbp={"USD": fx_series},
    )
    assert expected.performance_eligible is False
    assert expected.twr is None
    assert expected.missing_fx_events

    client = FakeSyncClient(
        columns=FULL_INVEST_COLUMNS,
        rows=rows,
        snapshot_payload=snapshot_payload(
            fetched_at_utc=as_of.isoformat().replace("+00:00", "Z"),
            cash_gbp="0.00",
            investments_gbp="66.66666667",
            positions=[
                {
                    "ticker": "AAA",
                    "name": "Alpha Corp",
                    "isin": "US0000000001",
                    "quantity": "1",
                    "current_price": "100.00",
                    "average_price": "100.00",
                    "current_value_gbp": "66.66666667",
                    "total_cost_gbp": "66.66666667",
                    "price_currency": "USD",
                }
            ],
        ),
    )
    history_loader = history_loader_from_maps(
        {
            "GBPUSD=X": fx_series,
            "AAA": prices["isin:US0000000001"],
        }
    )
    store, manager = wire_offline_runtime(
        tmp_path,
        monkeypatch,
        history_loader=history_loader,
        clients={"invest": client},
        sync_window=(date(2026, 1, 1), date(2026, 1, 21)),
        history_floor="2026-01-01",
    )
    try:
        completed = run_job_via_sqlite(manager)
    finally:
        manager.close()

    assert_stage_succeeded(completed, "broker.sync")
    assert completed.status.value == "succeeded", completed.error
    nav_rows = read_published_nav_rows(store, "A")
    manifest = store.latest_manifest()
    assert manifest is not None
    with api_client(tmp_path) as api:
        dash = api.get("/v1/dashboard").json()
        hist = api.get("/v1/dashboard/history?range=ALL&scope=invest").json()
        job_log = api.get(f"/v1/jobs/{completed.job_id}/log").text

    jan15 = next(p for p in hist["nav"] if p["date"] == "2026-01-15")
    with expect_defect("AUD-4.4"):
        assert dash["accounts"][0]["twr"] is expected.twr
        assert dash["accounts"][0]["netExternalFlowsGbp"] is expected.external_flow_gbp
        assert jan15["flowStatus"] != "daily_official"
        assert jan15.get("investNetContributionsGbp") is None
        assert hist["nav"][-1]["flowStatus"] != "daily_official"
        assert hist["nav"][-1].get("investNetContributionsGbp") is None
        _assert_fx_anomaly_evidence(
            store,
            manifest,
            nav_rows,
            job_log,
            event_date="2026-01-15",
            currency="USD",
            status_tokens=_STALE_FX_STATUS_TOKENS,
            require_age_over_7=True,
        )


def test_fx_anomaly_evidence_rejects_unbound_tokens() -> None:
    """Negative control: unbound, healthy, <=7d, or cross-event tokens cannot pass FX binding."""
    assert not _record_binds_fx_anomaly(
        "A: TotalGBP: dated GBP conversion unavailable for USD",
        event_date="2026-01-02",
        currency="USD",
        status_tokens=_MISSING_FX_STATUS_TOKENS,
    )
    assert not _record_binds_fx_anomaly(
        "coverage verified for USD fx_evidence on 2026-01-15",
        event_date="2026-01-15",
        currency="USD",
        status_tokens=_STALE_FX_STATUS_TOKENS,
        require_age_over_7=True,
    )
    assert not _record_binds_fx_anomaly(
        "USD FX 2026-01-15 status=verified age=0 days",
        event_date="2026-01-15",
        currency="USD",
        status_tokens=_STALE_FX_STATUS_TOKENS,
        require_age_over_7=True,
    )
    assert not _record_binds_fx_anomaly(
        "USD FX 2026-01-15 max_age=7",
        event_date="2026-01-15",
        currency="USD",
        status_tokens=_STALE_FX_STATUS_TOKENS,
        require_age_over_7=True,
    )
    parent_container = {
        "status": "missing_fx",
        "events": [
            {"currency": "USD", "occurred_at": "2026-01-02", "status": "verified"},
            {
                "currency": "EUR",
                "occurred_at": "2026-01-09",
                "status": "missing_fx",
                "reason": "missing_fx",
            },
        ],
    }
    extracted = _iter_json_records(parent_container)
    assert not any(
        _record_binds_fx_anomaly(
            rec,
            event_date="2026-01-02",
            currency="USD",
            status_tokens=_MISSING_FX_STATUS_TOKENS,
        )
        for rec in extracted
    )
    assert not _record_binds_fx_anomaly(
        {
            "currency": "USD",
            "occurred_at": "2026-01-15T10:00:00Z",
            "observed_at": "2026-01-14T00:00:00Z",
            "fx_status": "stale_fx",
        },
        event_date="2026-01-15",
        currency="USD",
        status_tokens=_STALE_FX_STATUS_TOKENS,
        require_age_over_7=True,
    )
    assert not _record_binds_fx_anomaly(
        {
            "currency": "USD",
            "occurred_at": "2026-01-15T10:00:00Z",
            "observed_at": "2026-01-02T00:00:00Z",
            "amount_gbp": "80.00",
        },
        event_date="2026-01-15",
        currency="USD",
        status_tokens=_STALE_FX_STATUS_TOKENS,
        require_age_over_7=True,
    )
    assert _record_binds_fx_anomaly(
        {
            "currency": "USD",
            "occurred_at": "2026-01-15T10:00:00Z",
            "observed_at": "2026-01-02T00:00:00Z",
            "fx_status": "stale_fx",
        },
        event_date="2026-01-15",
        currency="USD",
        status_tokens=_STALE_FX_STATUS_TOKENS,
        require_age_over_7=True,
    )
    assert _record_binds_fx_anomaly(
        "2026-01-02 USD fx_unavailable: no prior quote",
        event_date="2026-01-02",
        currency="USD",
        status_tokens=_MISSING_FX_STATUS_TOKENS,
    )
    assert _record_binds_fx_anomaly(
        "2026-01-15 USD FX quote from 2026-01-02 exceeds 7-day max_age (stale)",
        event_date="2026-01-15",
        currency="USD",
        status_tokens=_STALE_FX_STATUS_TOKENS,
        require_age_over_7=True,
    )


@pytest.mark.parametrize(
    ("quote_ccy", "price", "rate"),
    [
        ("GBP", "80.00", "0.8"),
        ("GBp", "8000", "80"),
    ],
)
def test_broker_settlement_fx_precedes_market_fx_in_pipeline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    quote_ccy: str,
    price: str,
    rate: str,
) -> None:
    """Passing control: actual broker settlement FX takes precedence over market FX."""
    rows = [
        invest_row("Deposit", "2026-01-02 09:00:00", "200.00", rid="D-USD", total_currency="USD"),
        invest_row("Deposit", "2026-01-02 09:05:00", "100.00", rid="D-GBP", total_currency="GBP"),
        invest_row(
            "Market buy",
            "2026-01-05 10:00:00",
            "100.00",
            rid="B-AAA",
            isin="US0000000001",
            ticker="AAA",
            shares="1",
            price=price,
            price_currency=quote_ccy,
            exchange_rate=rate,
            total_currency="USD",
        ),
        invest_row(
            "Market buy",
            "2026-01-05 10:30:00",
            "100.00",
            rid="B-CCC",
            isin="US0000000003",
            ticker="CCC",
            shares="1",
            price=price,
            price_currency=quote_ccy,
            exchange_rate=rate,
            total_currency="USD",
        ),
        invest_row(
            "Market buy",
            "2026-01-05 11:00:00",
            "100.00",
            rid="B-BBB",
            isin="US0000000002",
            ticker="BBB",
            shares="1",
            price="100.00",
            price_currency="GBP",
            exchange_rate="1",
            total_currency="GBP",
        ),
        invest_row(
            "Market sell",
            "2026-01-06 10:00:00",
            "90.00",
            rid="S-AAA",
            isin="US0000000001",
            ticker="AAA",
            shares="1",
            price="90.00",
            price_currency="GBP",
            exchange_rate="1",
            total_currency="GBP",
        ),
    ]
    csv_text = format_csv(FULL_INVEST_COLUMNS, rows)
    as_of = datetime(2026, 1, 6, 20, 0, tzinfo=UTC)
    fx_series = {
        date(2026, 1, 2): Decimal("1.25"),
        date(2026, 1, 5): Decimal("1.35"),
        date(2026, 1, 6): Decimal("1.35"),
    }
    prices = {
        "isin:US0000000001": bdate_series("2025-12-20", "2026-01-06", "80.00"),
        "isin:US0000000002": bdate_series("2025-12-20", "2026-01-06", "100.00"),
        "isin:US0000000003": bdate_series("2025-12-20", "2026-01-06", "80.00"),
    }
    expected = replay_invest_or_isa_csv(
        [csv_text],
        as_of=as_of,
        prices_native=prices,
        price_currencies={
            "isin:US0000000001": "GBP",
            "isin:US0000000002": "GBP",
            "isin:US0000000003": "GBP",
        },
        fx_rates_per_gbp={"USD": fx_series},
    )
    assert expected.realized_net_gbp == Decimal("10.00")
    assert expected.open_cost_basis_gbp["isin:US0000000003"] == Decimal("80.00")

    client = FakeSyncClient(
        columns=FULL_INVEST_COLUMNS,
        rows=rows,
        snapshot_payload=snapshot_payload(
            fetched_at_utc=as_of.isoformat().replace("+00:00", "Z"),
            cash_gbp="90.00",
            investments_gbp="180.00",
            realized_pnl="10.00",
            positions=[
                {
                    "ticker": "BBB",
                    "name": "Beta Corp",
                    "isin": "US0000000002",
                    "quantity": "1",
                    "current_price": "100.00",
                    "average_price": "100.00",
                    "current_value_gbp": "100.00",
                    "total_cost_gbp": "100.00",
                    "price_currency": "GBP",
                },
                {
                    "ticker": "CCC",
                    "name": "Gamma Corp",
                    "isin": "US0000000003",
                    "quantity": "1",
                    "current_price": "80.00",
                    "average_price": "80.00",
                    "current_value_gbp": "80.00",
                    "total_cost_gbp": "80.00",
                    "price_currency": "GBP",
                },
            ],
        ),
    )
    history_loader = history_loader_from_maps(
        {
            "GBPUSD=X": fx_series,
            "AAA.L": prices["isin:US0000000001"],
            "BBB.L": prices["isin:US0000000002"],
            "CCC.L": prices["isin:US0000000003"],
        }
    )
    _store, manager = wire_offline_runtime(
        tmp_path,
        monkeypatch,
        history_loader=history_loader,
        clients={"invest": client},
        sync_window=(date(2026, 1, 1), date(2026, 1, 6)),
        history_floor="2026-01-01",
    )
    try:
        completed = run_job_via_sqlite(manager)
    finally:
        manager.close()

    assert completed.status.value == "succeeded", completed.error
    with api_client(tmp_path) as api:
        dash = api.get("/v1/dashboard").json()
        ccc_holding = next(h for h in dash["holdings"] if h["ticker"] == "CCC")
        assert close_decimal(
            ccc_holding["dilutedCostGbp"], expected.open_cost_basis_gbp["isin:US0000000003"]
        )
        assert expected.realized_net_gbp is not None
        assert close_decimal(
            dash["accountReport"]["policy"]["a_campaign"]["expectancy"],
            expected.realized_net_gbp,
        )
        assert close_decimal(
            dash["accountReviews"]["A"]["realisedTradeQuality"]["net_result_gbp"],
            expected.realized_net_gbp,
        )


# ---------------------------------------------------------------------------
# AUD-4.5: Dividend labels, return of capital, and unknown cash actions
# ---------------------------------------------------------------------------


def test_standard_dividend_label_publishes_exact_nav(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Passing control: standard Dividend (Dividend) matches independent Decimal ledger."""
    rows = [
        invest_row("Deposit", "2026-01-02 09:00:00", "400.00", rid="D1"),
        invest_row(
            "Market buy",
            "2026-01-03 10:00:00",
            "400.00",
            rid="B1",
            isin="US0000000001",
            ticker="AAA",
            shares="4",
            price="100.00",
            price_currency="GBP",
            exchange_rate="1",
        ),
        invest_row(
            "Dividend (Dividend)",
            "2026-01-05 10:00:00",
            "2.00",
            rid="V1",
            isin="US0000000001",
            ticker="AAA",
            shares="4",
            price="0.50",
            price_currency="GBP",
        ),
    ]
    csv_text = format_csv(FULL_INVEST_COLUMNS, rows)
    as_of = datetime(2026, 1, 6, 20, 0, tzinfo=UTC)
    prices = {"isin:US0000000001": bdate_series("2025-12-20", "2026-01-07", "100.00")}
    expected = replay_invest_or_isa_csv(
        [csv_text],
        as_of=as_of,
        prices_native=prices,
        price_currencies={"isin:US0000000001": "GBP"},
    )

    client = FakeSyncClient(
        columns=FULL_INVEST_COLUMNS,
        rows=rows,
        snapshot_payload=snapshot_payload(
            fetched_at_utc=as_of.isoformat().replace("+00:00", "Z"),
            cash_gbp="2.00",
            investments_gbp="400.00",
            positions=[
                {
                    "ticker": "AAA",
                    "name": "Alpha Corp",
                    "isin": "US0000000001",
                    "quantity": "4",
                    "current_price": "100.00",
                    "average_price": "100.00",
                    "current_value_gbp": "400.00",
                    "total_cost_gbp": "400.00",
                    "price_currency": "GBP",
                }
            ],
        ),
    )
    history_loader = history_loader_from_maps(
        {
            "GBPUSD=X": bdate_series("2025-12-15", "2026-01-07", "1.25"),
            "AAA.L": prices["isin:US0000000001"],
        }
    )
    _store, manager = wire_offline_runtime(
        tmp_path,
        monkeypatch,
        history_loader=history_loader,
        clients={"invest": client},
        sync_window=(date(2026, 1, 1), date(2026, 1, 6)),
        history_floor="2026-01-01",
    )
    try:
        completed = run_job_via_sqlite(manager)
        assert completed.status.value == "succeeded", completed.error
    finally:
        manager.close()

    with api_client(tmp_path) as api:
        dash = api.get("/v1/dashboard").json()
        acct = dash["accounts"][0]
        assert expected.cash_gbp is not None
        assert expected.nav_gbp is not None
        assert expected.twr is not None
        assert close_decimal(acct["cashGbp"], expected.cash_gbp)
        assert close_decimal(acct["totalValueGbp"], expected.nav_gbp)
        assert close_decimal(acct["twr"], expected.twr, tol=Decimal("1e-9"))
        hist = api.get("/v1/dashboard/history?range=ALL&scope=invest").json()
        assert close_decimal(hist["nav"][-1].get("investTwr"), expected.twr, tol=Decimal("1e-9"))


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefectFailure,
    reason=(
        "AUD-4.5: broker dividend label with share count populated causes whole-account NAV "
        "reconstruction failure"
    ),
)
def test_known_us_dividend_label_with_shares_publishes_accurately(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = [
        invest_row("Deposit", "2026-01-02 09:00:00", "400.00", rid="D1"),
        invest_row(
            "Market buy",
            "2026-01-03 10:00:00",
            "400.00",
            rid="B1",
            isin="US0000000001",
            ticker="AAA",
            shares="4",
            price="100.00",
            price_currency="GBP",
            exchange_rate="1",
        ),
        invest_row(
            "Dividend (Dividends paid by us corporations)",
            "2026-01-05 10:00:00",
            "2.00",
            rid="V1",
            isin="US0000000001",
            ticker="AAA",
            shares="4",
            price="0.50",
            price_currency="GBP",
        ),
    ]
    csv_text = format_csv(FULL_INVEST_COLUMNS, rows)
    as_of = datetime(2026, 1, 6, 20, 0, tzinfo=UTC)
    prices = {"isin:US0000000001": bdate_series("2025-12-20", "2026-01-07", "100.00")}
    expected = replay_invest_or_isa_csv(
        [csv_text],
        as_of=as_of,
        prices_native=prices,
        price_currencies={"isin:US0000000001": "GBP"},
    )

    client = FakeSyncClient(
        columns=FULL_INVEST_COLUMNS,
        rows=rows,
        snapshot_payload=snapshot_payload(
            fetched_at_utc=as_of.isoformat().replace("+00:00", "Z"),
            cash_gbp="2.00",
            investments_gbp="400.00",
            positions=[
                {
                    "ticker": "AAA",
                    "name": "Alpha Corp",
                    "isin": "US0000000001",
                    "quantity": "4",
                    "current_price": "100.00",
                    "average_price": "100.00",
                    "current_value_gbp": "400.00",
                    "total_cost_gbp": "400.00",
                    "price_currency": "GBP",
                }
            ],
        ),
    )
    history_loader = history_loader_from_maps(
        {
            "GBPUSD=X": bdate_series("2025-12-15", "2026-01-07", "1.25"),
            "AAA.L": prices["isin:US0000000001"],
        }
    )
    _store, manager = wire_offline_runtime(
        tmp_path,
        monkeypatch,
        history_loader=history_loader,
        clients={"invest": client},
        sync_window=(date(2026, 1, 1), date(2026, 1, 6)),
        history_floor="2026-01-01",
    )
    try:
        completed = run_job_via_sqlite(manager)
    finally:
        manager.close()

    assert_stage_succeeded(completed, "broker.sync")
    assert_stage_succeeded(completed, "portfolio.lookthrough")
    assert_job_succeeded_or_known_defect(
        completed,
        defect_id="AUD-4.5",
        expected_stage_errors={
            "accounts.nav": (
                "account a:",
                "unsupported security action",
                "dividend (dividends paid by us corporations)",
            ),
        },
    )
    with api_client(tmp_path) as api:
        dash_resp = api.get("/v1/dashboard")
        assert dash_resp.status_code == 200, dash_resp.text
        acct = dash_resp.json()["accounts"][0]

    with expect_defect("AUD-4.5"):
        assert expected.cash_gbp is not None
        assert expected.nav_gbp is not None
        assert expected.twr is not None
        assert close_decimal(acct["cashGbp"], expected.cash_gbp)
        assert close_decimal(acct["totalValueGbp"], expected.nav_gbp)
        assert close_decimal(acct["twr"], expected.twr, tol=Decimal("1e-9"))


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefectFailure,
    reason=(
        "AUD-4.5: unknown dividend label fails the whole account instead of isolating only the "
        "affected interval while preserving prior clean returns"
    ),
)
def test_unknown_dividend_label_isolates_interval_without_failing_account(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = [
        invest_row("Deposit", "2026-01-02 09:00:00", "400.00", rid="D1"),
        invest_row(
            "Market buy",
            "2026-01-02 10:00:00",
            "400.00",
            rid="B1",
            isin="US0000000001",
            ticker="AAA",
            shares="4",
            price="100.00",
            price_currency="GBP",
            exchange_rate="1",
        ),
        invest_row(
            "Dividend (Synthetic unknown)",
            "2026-01-06 10:00:00",
            "2.00",
            rid="V1",
            isin="US0000000001",
            ticker="AAA",
            shares="4",
            price="0.50",
            price_currency="GBP",
        ),
    ]
    csv_text = format_csv(FULL_INVEST_COLUMNS, rows)
    as_of = datetime(2026, 1, 7, 20, 0, tzinfo=UTC)
    prices = {
        "isin:US0000000001": {
            date(2026, 1, 2): Decimal("100.00"),
            date(2026, 1, 5): Decimal("110.00"),
            date(2026, 1, 6): Decimal("110.00"),
            date(2026, 1, 7): Decimal("121.00"),
        }
    }
    expected = replay_invest_or_isa_csv(
        [csv_text],
        as_of=as_of,
        prices_native=prices,
        price_currencies={"isin:US0000000001": "GBP"},
    )
    assert expected.unmapped_actions == ["Dividend (Synthetic unknown)"]
    assert expected.daily[1].performance_eligible is True
    assert expected.daily[1].daily_return == Decimal("0.10")
    assert expected.daily[1].twr_wealth == Decimal("1.10")
    assert expected.daily[2].performance_eligible is False
    assert expected.twr is None

    client = FakeSyncClient(
        columns=FULL_INVEST_COLUMNS,
        rows=rows,
        snapshot_payload=snapshot_payload(
            fetched_at_utc=as_of.isoformat().replace("+00:00", "Z"),
            cash_gbp="2.00",
            investments_gbp="484.00",
            positions=[
                {
                    "ticker": "AAA",
                    "name": "Alpha Corp",
                    "isin": "US0000000001",
                    "quantity": "4",
                    "current_price": "121.00",
                    "average_price": "100.00",
                    "current_value_gbp": "484.00",
                    "total_cost_gbp": "400.00",
                    "price_currency": "GBP",
                }
            ],
        ),
    )
    history_loader = history_loader_from_maps(
        {
            "GBPUSD=X": bdate_series("2025-12-15", "2026-01-08", "1.25"),
            "AAA.L": prices["isin:US0000000001"],
        }
    )
    store, manager = wire_offline_runtime(
        tmp_path,
        monkeypatch,
        history_loader=history_loader,
        clients={"invest": client},
        sync_window=(date(2026, 1, 1), date(2026, 1, 7)),
        history_floor="2026-01-01",
    )
    try:
        completed = run_job_via_sqlite(manager)
    finally:
        manager.close()

    assert_stage_succeeded(completed, "broker.sync")
    assert_stage_succeeded(completed, "portfolio.lookthrough")
    assert_job_succeeded_or_known_defect(
        completed,
        defect_id="AUD-4.5",
        expected_stage_errors={
            "accounts.nav": (
                "account a:",
                "unsupported security action",
                "dividend (synthetic unknown)",
            ),
        },
    )
    nav_rows = read_published_nav_rows(store, "A")
    with api_client(tmp_path) as api:
        dash_resp = api.get("/v1/dashboard")
        assert dash_resp.status_code == 200, dash_resp.text
        body = dash_resp.json()
        hist_resp = api.get("/v1/dashboard/history?range=ALL&scope=invest")
        assert hist_resp.status_code == 200, hist_resp.text
        hist = hist_resp.json()

    jan5 = next(p for p in hist["nav"] if p["date"] == "2026-01-05")
    jan6 = next(p for p in hist["nav"] if p["date"] == "2026-01-06")
    jan5_csv = next(r for r in nav_rows if r["Date"] == "2026-01-05")
    jan6_csv = next(r for r in nav_rows if r["Date"] == "2026-01-06")

    with expect_defect("AUD-4.5"):
        acct = body["accounts"][0]
        assert expected.cash_gbp is not None
        assert expected.market_value_gbp is not None
        assert expected.nav_gbp is not None
        assert close_decimal(acct["cashGbp"], expected.cash_gbp)
        assert close_decimal(acct["investedGbp"], expected.market_value_gbp)
        assert close_decimal(acct["totalValueGbp"], expected.nav_gbp)
        assert (
            Decimal(str(body["holdings"][0]["quantity"])) == expected.positions["isin:US0000000001"]
        )
        assert acct["twr"] is expected.twr
        assert hist["nav"][-1].get("investTwr") is None

        # Prior clean segment must remain intact and hand-verifiable (+10%)
        assert expected.daily[1].nav_gbp is not None
        assert expected.daily[1].daily_return is not None
        assert expected.daily[1].twr_wealth is not None
        assert jan5["flowStatus"] == "daily_official"
        assert close_decimal(jan5["invest"], expected.daily[1].nav_gbp)
        assert close_decimal(
            jan5.get("investTwr"), expected.daily[1].twr_wealth - Decimal("1"), tol=Decimal("1e-9")
        )
        assert jan5_csv["PerformanceStatus"] == "eligible"
        assert close_decimal(
            jan5_csv["DailyReturn"], expected.daily[1].daily_return, tol=Decimal("1e-9")
        )

        # Affected interval is isolated as pending verification with blank DailyReturn
        assert expected.daily[2].performance_eligible is False
        assert expected.daily[2].daily_return is None
        assert jan6["flowStatus"] != "daily_official"
        assert jan6.get("investTwr") is None
        assert jan6_csv["PerformanceStatus"] != "eligible"
        assert jan6_csv["DailyReturn"] == ""


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefectFailure,
    reason=(
        "AUD-4.5: unknown cash action without share count is silently treated as investment "
        "return instead of isolating only its interval"
    ),
)
def test_unknown_cash_action_not_counted_as_investment_return(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = [
        invest_row("Deposit", "2026-01-02 09:00:00", "400.00", rid="D1"),
        invest_row(
            "Market buy",
            "2026-01-02 10:00:00",
            "400.00",
            rid="B1",
            isin="US0000000001",
            ticker="AAA",
            shares="4",
            price="100.00",
            price_currency="GBP",
            exchange_rate="1",
        ),
        invest_row("Synthetic unmapped cash credit", "2026-01-06 10:00:00", "50.00", rid="U1"),
    ]
    csv_text = format_csv(FULL_INVEST_COLUMNS, rows)
    as_of = datetime(2026, 1, 7, 20, 0, tzinfo=UTC)
    prices = {
        "isin:US0000000001": {
            date(2026, 1, 2): Decimal("100.00"),
            date(2026, 1, 5): Decimal("110.00"),
            date(2026, 1, 6): Decimal("110.00"),
            date(2026, 1, 7): Decimal("121.00"),
        }
    }
    expected = replay_invest_or_isa_csv(
        [csv_text],
        as_of=as_of,
        prices_native=prices,
        price_currencies={"isin:US0000000001": "GBP"},
    )
    assert expected.daily[1].performance_eligible is True
    assert expected.daily[1].daily_return == Decimal("0.10")
    assert expected.daily[1].twr_wealth == Decimal("1.10")
    assert expected.daily[2].performance_eligible is False
    assert expected.twr is None

    client = FakeSyncClient(
        columns=FULL_INVEST_COLUMNS,
        rows=rows,
        snapshot_payload=snapshot_payload(
            fetched_at_utc=as_of.isoformat().replace("+00:00", "Z"),
            cash_gbp="50.00",
            investments_gbp="484.00",
            positions=[
                {
                    "ticker": "AAA",
                    "name": "Alpha Corp",
                    "isin": "US0000000001",
                    "quantity": "4",
                    "current_price": "121.00",
                    "average_price": "100.00",
                    "current_value_gbp": "484.00",
                    "total_cost_gbp": "400.00",
                    "price_currency": "GBP",
                }
            ],
        ),
    )
    history_loader = history_loader_from_maps(
        {
            "GBPUSD=X": bdate_series("2025-12-15", "2026-01-08", "1.25"),
            "AAA.L": prices["isin:US0000000001"],
        }
    )
    store, manager = wire_offline_runtime(
        tmp_path,
        monkeypatch,
        history_loader=history_loader,
        clients={"invest": client},
        sync_window=(date(2026, 1, 1), date(2026, 1, 7)),
        history_floor="2026-01-01",
    )
    try:
        completed = run_job_via_sqlite(manager)
    finally:
        manager.close()

    assert completed.status.value == "succeeded", completed.error
    nav_rows = read_published_nav_rows(store, "A")
    with api_client(tmp_path) as api:
        dash_resp = api.get("/v1/dashboard")
        assert dash_resp.status_code == 200, dash_resp.text
        body = dash_resp.json()
        hist_resp = api.get("/v1/dashboard/history?range=ALL&scope=invest")
        assert hist_resp.status_code == 200, hist_resp.text
        hist = hist_resp.json()

    jan5 = next(p for p in hist["nav"] if p["date"] == "2026-01-05")
    jan6 = next(p for p in hist["nav"] if p["date"] == "2026-01-06")
    jan5_csv = next(r for r in nav_rows if r["Date"] == "2026-01-05")
    jan6_csv = next(r for r in nav_rows if r["Date"] == "2026-01-06")

    with expect_defect("AUD-4.5"):
        acct = body["accounts"][0]
        assert expected.cash_gbp is not None
        assert expected.market_value_gbp is not None
        assert expected.nav_gbp is not None
        assert close_decimal(acct["cashGbp"], expected.cash_gbp)
        assert close_decimal(acct["investedGbp"], expected.market_value_gbp)
        assert close_decimal(acct["totalValueGbp"], expected.nav_gbp)
        assert (
            Decimal(str(body["holdings"][0]["quantity"])) == expected.positions["isin:US0000000001"]
        )
        assert acct["twr"] is expected.twr
        assert hist["nav"][-1].get("investTwr") is None

        # Prior clean segment must remain intact (+10%)
        assert expected.daily[1].nav_gbp is not None
        assert expected.daily[1].daily_return is not None
        assert expected.daily[1].twr_wealth is not None
        assert jan5["flowStatus"] == "daily_official"
        assert close_decimal(jan5["invest"], expected.daily[1].nav_gbp)
        assert close_decimal(
            jan5.get("investTwr"), expected.daily[1].twr_wealth - Decimal("1"), tol=Decimal("1e-9")
        )
        assert jan5_csv["PerformanceStatus"] == "eligible"
        assert close_decimal(
            jan5_csv["DailyReturn"], expected.daily[1].daily_return, tol=Decimal("1e-9")
        )

        # Affected interval is isolated as pending verification with blank DailyReturn
        assert expected.daily[2].performance_eligible is False
        assert expected.daily[2].daily_return is None
        assert jan6["flowStatus"] != "daily_official"
        assert jan6.get("investTwr") is None
        assert jan6_csv["PerformanceStatus"] != "eligible"
        assert jan6_csv["DailyReturn"] == ""


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefectFailure,
    reason=(
        "AUD-4.5: Dividend (Return of capital) fails NAV reconstruction instead of reducing "
        "cost basis and separating capital returns from ordinary dividends"
    ),
)
def test_return_of_capital_publishes_nav_and_conserves_cash_and_cost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = [
        invest_row("Deposit", "2026-01-02 09:00:00", "200.00", rid="D1"),
        # Open campaign AAA: buy 10 for 100 -> RoC 10 (cost 90) -> sell 5 for 45 (cost 45, P&L 0)
        invest_row(
            "Market buy",
            "2026-01-03 10:00:00",
            "100.00",
            rid="B1",
            isin="US0000000001",
            ticker="AAA",
            shares="10",
            price="10.00",
            price_currency="GBP",
            exchange_rate="1",
        ),
        invest_row(
            "Dividend (Return of capital)",
            "2026-01-05 10:00:00",
            "10.00",
            rid="ROC-1",
            isin="US0000000001",
            ticker="AAA",
            shares="10",
            price="1.00",
            price_currency="GBP",
        ),
        invest_row(
            "Market sell",
            "2026-01-06 10:00:00",
            "45.00",
            rid="S1",
            isin="US0000000001",
            ticker="AAA",
            shares="5",
            price="9.00",
            price_currency="GBP",
            exchange_rate="1",
        ),
        # Closed campaign BBB: buy 10 for 100 -> RoC 10 (cost 90) -> sell all 10 for 90 (P&L 0)
        invest_row(
            "Market buy",
            "2026-01-03 11:00:00",
            "100.00",
            rid="B2",
            isin="US0000000002",
            ticker="BBB",
            shares="10",
            price="10.00",
            price_currency="GBP",
            exchange_rate="1",
        ),
        invest_row(
            "Dividend (Return of capital)",
            "2026-01-05 11:00:00",
            "10.00",
            rid="ROC-2",
            isin="US0000000002",
            ticker="BBB",
            shares="10",
            price="1.00",
            price_currency="GBP",
        ),
        invest_row(
            "Market sell",
            "2026-01-06 11:00:00",
            "90.00",
            rid="S2",
            isin="US0000000002",
            ticker="BBB",
            shares="10",
            price="9.00",
            price_currency="GBP",
            exchange_rate="1",
        ),
    ]
    csv_text = format_csv(FULL_INVEST_COLUMNS, rows)
    as_of = datetime(2026, 1, 7, 20, 0, tzinfo=UTC)
    prices = {
        "isin:US0000000001": {
            date(2026, 1, 2): Decimal("10.00"),
            date(2026, 1, 3): Decimal("10.00"),
            date(2026, 1, 5): Decimal("9.00"),
            date(2026, 1, 6): Decimal("9.00"),
            date(2026, 1, 7): Decimal("9.00"),
        },
        "isin:US0000000002": {
            date(2026, 1, 2): Decimal("10.00"),
            date(2026, 1, 3): Decimal("10.00"),
            date(2026, 1, 5): Decimal("9.00"),
            date(2026, 1, 6): Decimal("9.00"),
            date(2026, 1, 7): Decimal("9.00"),
        },
    }
    expected = replay_invest_or_isa_csv(
        [csv_text],
        as_of=as_of,
        prices_native=prices,
        price_currencies={"isin:US0000000001": "GBP", "isin:US0000000002": "GBP"},
    )
    assert expected.capital_return_gbp == Decimal("20.00")
    assert expected.open_cost_basis_gbp["isin:US0000000001"] == Decimal("45.00")
    assert expected.open_realized_price_pnl_gbp == Decimal("0.00")
    assert expected.realized_net_gbp == Decimal("0.00")

    client = FakeSyncClient(
        columns=FULL_INVEST_COLUMNS,
        rows=rows,
        snapshot_payload=snapshot_payload(
            fetched_at_utc=as_of.isoformat().replace("+00:00", "Z"),
            cash_gbp="155.00",
            investments_gbp="45.00",
            positions=[
                {
                    "ticker": "AAA",
                    "name": "Alpha Corp",
                    "isin": "US0000000001",
                    "quantity": "5",
                    "current_price": "9.00",
                    "average_price": "9.00",
                    "current_value_gbp": "45.00",
                    "total_cost_gbp": "45.00",
                    "price_currency": "GBP",
                }
            ],
        ),
    )
    history_loader = history_loader_from_maps(
        {
            "GBPUSD=X": bdate_series("2025-12-15", "2026-01-08", "1.25"),
            "AAA.L": prices["isin:US0000000001"],
            "BBB.L": prices["isin:US0000000002"],
        }
    )
    _store, manager = wire_offline_runtime(
        tmp_path,
        monkeypatch,
        history_loader=history_loader,
        clients={"invest": client},
        sync_window=(date(2026, 1, 1), date(2026, 1, 7)),
        history_floor="2026-01-01",
    )
    try:
        completed = run_job_via_sqlite(manager)
    finally:
        manager.close()

    assert_stage_succeeded(completed, "broker.sync")
    assert_stage_succeeded(completed, "portfolio.lookthrough")
    assert_job_succeeded_or_known_defect(
        completed,
        defect_id="AUD-4.5",
        expected_stage_errors={
            "accounts.nav": (
                "account a:",
                "unsupported security action",
                "dividend (return of capital)",
            ),
        },
    )
    with api_client(tmp_path) as api:
        dash_resp = api.get("/v1/dashboard")
        assert dash_resp.status_code == 200, dash_resp.text
        dash = dash_resp.json()

    with expect_defect("AUD-4.5"):
        acct = dash["accounts"][0]
        assert expected.cash_gbp is not None
        assert expected.market_value_gbp is not None
        assert expected.nav_gbp is not None
        assert expected.realized_net_gbp is not None
        assert close_decimal(acct["cashGbp"], expected.cash_gbp)
        assert close_decimal(acct["investedGbp"], expected.market_value_gbp)
        assert close_decimal(acct["totalValueGbp"], expected.nav_gbp)

        # Verify reconstructed cost, distributions separation, and realized P&L artifacts
        # (never relying on fake broker snapshot total_cost_gbp / realized_pnl)
        aaa_holding = next(h for h in dash["holdings"] if h["ticker"] == "AAA")
        assert close_decimal(
            aaa_holding["dilutedCostGbp"], expected.open_cost_basis_gbp["isin:US0000000001"]
        )
        cap_aaa = next(
            row
            for row in dash["accountReport"]["capitalRecovery"]["holdings"]
            if row["Ticker"] == "AAA"
        )
        assert close_decimal(cap_aaa["DistributionsGBP"], Decimal("0.00"))
        assert close_decimal(cap_aaa["NetSellCashInGBP"], Decimal("45.00"))

        policy = dash["accountReport"]["policy"]["a_campaign"]
        assert policy["closed_campaigns"] == len(expected.closed_campaigns) == 1
        assert close_decimal(policy["expectancy"], expected.realized_net_gbp)
        review = dash["accountReviews"]["A"]
        assert close_decimal(
            review["realisedTradeQuality"]["net_result_gbp"], expected.realized_net_gbp
        )
        assert close_decimal(
            review["attribution"]["realised_net_result_gbp"], expected.realized_net_gbp
        )
