import base64
import csv
import json
import subprocess
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from email.utils import format_datetime
from pathlib import Path
from unittest.mock import patch

import httpx
import pandas as pd
import pytest
from trading_max.analytics import (
    PerformancePoint,
    account_snapshot_metrics,
    calculate_diluted_cost,
    calculate_performance,
    metrics_from_snapshot_file,
)
from trading_max.analytics.ledger import Campaign
from trading_max.application import BrokerSyncRequest, Trading212BrokerSync
from trading_max.ingestion.brokers.trading212 import (
    REQUIRED_EXPORT_COLUMNS,
    BrokerPosition,
    ManagedAccountStore,
    Trading212Client,
    Trading212Credentials,
    Trading212CredentialsError,
    Trading212Error,
    Trading212ExportError,
    Trading212ExportSchemaError,
    Trading212HTTPError,
    Trading212RateLimitError,
    broker_snapshot_reconciliation,
    default_data_root,
    export_window,
    inspect_export_csv,
    merge_export_csv_files,
    reconcile_csv_files,
    reconcile_positions,
    snapshot_from_payload,
)

CSV_HEADER = (
    "Action,Time (UTC),ISIN,Ticker,Name,ID,No. of shares,Price / share,"
    "Exchange rate,Total,Currency conversion fee\n"
)


class FakeClock:
    def __init__(self) -> None:
        self.elapsed = 0.0
        self.delays: list[float] = []
        self.epoch = datetime(2026, 1, 1, tzinfo=UTC).timestamp()

    def monotonic(self) -> float:
        return self.elapsed

    def wall_clock(self) -> float:
        return self.epoch + self.elapsed

    def sleep(self, seconds: float) -> None:
        self.delays.append(seconds)
        self.elapsed += seconds

    def client(self, http_client: httpx.Client, **kwargs) -> Trading212Client:
        return Trading212Client(
            kwargs.pop("credentials", _credentials()),
            http_client=http_client,
            sleep=self.sleep,
            monotonic=self.monotonic,
            wall_clock=self.wall_clock,
            jitter=lambda: 0.5,
            **kwargs,
        )


def test_cash_only_export_merges_with_trade_history_without_inventing_fields(
    tmp_path: Path,
) -> None:
    cash = {
        "Action": "Deposit",
        "Time (UTC)": "2024-01-01 12:00:00",
        "ID": "cash-1",
        "Total": "100.00",
        "Currency (Total)": "GBP",
    }
    narrow = tmp_path / "cash.csv"
    wide = tmp_path / "trades.csv"
    for path, columns in [
        (narrow, list(cash)),
        (wide, sorted(REQUIRED_EXPORT_COLUMNS | set(cash))),
    ]:
        with path.open("w", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=columns)
            writer.writeheader()
            writer.writerow(cash)
    assert inspect_export_csv(narrow)["row_count"] == 1
    merged = merge_export_csv_files([narrow, wide], tmp_path / "merged.csv")
    assert inspect_export_csv(merged)["row_count"] == 1
    with merged.open() as handle:
        row = next(csv.DictReader(handle))
    assert row["Total"] == "100.00" and row["Currency (Total)"] == "GBP"
    assert row["No. of shares"] == row["Ticker"] == ""
    assert reconcile_csv_files([narrow, wide], []).status == "verified"
    with wide.open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=sorted(REQUIRED_EXPORT_COLUMNS | set(cash)))
        writer.writeheader()
        writer.writerow({**cash, "Total": "200.00"})
    with pytest.raises(Trading212ExportSchemaError, match="conflicting transaction"):
        merge_export_csv_files([narrow, wide], merged)


@pytest.mark.parametrize(
    "action", ["Market buy", "Market sell", "Dividend (Dividend)", "Unknown action"]
)
def test_narrow_export_cannot_hide_securities_or_unknown_actions(
    tmp_path: Path, action: str
) -> None:
    path = tmp_path / "invalid.csv"
    path.write_text(
        f"Action,Time (UTC),ID,Total,Currency (Total)\n{action},2024-01-01,test,100,GBP\n"
    )
    with pytest.raises(Trading212ExportSchemaError) as caught:
        inspect_export_csv(path)
    assert not caught.value.retryable
    with pytest.raises(Trading212ExportSchemaError):
        merge_export_csv_files([path], tmp_path / "merged.csv")


@pytest.mark.parametrize(
    ("status", "code", "retryable"),
    [
        (401, "provider_auth_failed", False),
        (403, "provider_permission_denied", False),
        (429, "provider_rate_limited", True),
        (503, "provider_unavailable", True),
    ],
)
def test_broker_http_errors_keep_their_category(status: int, code: str, retryable: bool) -> None:
    transport = httpx.MockTransport(lambda _: httpx.Response(status, json={"error": "rejected"}))
    with (
        httpx.Client(transport=transport) as http_client,
        pytest.raises(Trading212HTTPError) as caught,
    ):
        FakeClock().client(http_client).account_summary()
    assert caught.value.status_code == status
    assert caught.value.code == code
    assert caught.value.retryable == retryable


def _position_payload(
    ticker: str = "AAA_US_EQ",
    isin: str = "US0000000001",
    value: str = "100.00",
) -> dict[str, object]:
    return {
        "instrument": {
            "ticker": ticker,
            "name": "Alpha",
            "isin": isin,
            "currency": "USD",
        },
        "quantity": "2",
        "currentPrice": "50",
        "walletImpact": {
            "currentValue": value,
            "totalCost": "90.00",
            "unrealizedProfitLoss": "10.00",
            "fxImpact": "-1.25",
        },
    }


def _snapshot_payload(position_value: str = "100.00") -> dict[str, object]:
    return {
        "fetched_at_utc": "2026-08-07T12:00:00Z",
        "account_summary": {
            "id": 123,
            "currency": "GBP",
            "totalValue": "110.00",
            "cash": {"availableToTrade": "10.00"},
            "investments": {
                "currentValue": "100.00",
                "totalCost": "90.00",
                "realizedProfitLoss": "5.00",
                "unrealizedProfitLoss": "10.00",
            },
        },
        "positions": [_position_payload(value=position_value)],
    }


def _credentials() -> Trading212Credentials:
    return Trading212Credentials(
        profile="invest",
        api_key="key",
        api_secret="secret",
    )


def test_snapshot_contract_uses_decimal_and_accepts_broker_rounding() -> None:
    payload = _snapshot_payload(position_value="99.98")

    snapshot = snapshot_from_payload("invest", "live", payload)

    assert snapshot.account.investments_value == Decimal("100")
    assert snapshot.positions[0].ticker == "AAA"
    assert snapshot.positions[0].current_value_gbp == Decimal("99.98")
    assert snapshot.fetched_at == datetime(2026, 8, 7, 12, tzinfo=UTC)


def test_snapshot_reconciliation_uses_relative_tolerance_for_large_accounts() -> None:
    payload = _snapshot_payload(position_value="4159.34")
    summary = payload["account_summary"]
    assert isinstance(summary, dict)
    summary["totalValue"] = "4570.00"
    summary["cash"] = {"availableToTrade": "410.51"}
    summary["investments"]["currentValue"] = "4159.49"  # type: ignore[index]
    position = payload["positions"][0]
    assert isinstance(position, dict)
    position["walletImpact"]["currentValue"] = "4159.34"  # type: ignore[index]

    snapshot = snapshot_from_payload("invest", "live", payload)

    assert snapshot.account.investments_value == Decimal("4159.49")
    assert snapshot.positions[0].current_value_gbp == Decimal("4159.34")


def test_snapshot_reconciliation_fails_loudly_for_material_mismatch() -> None:
    with pytest.raises(Trading212Error, match=r"position_delta_gbp=-4\.00"):
        snapshot_from_payload("invest", "live", _snapshot_payload("96.00"))


def test_snapshot_reconciliation_allows_summary_only_intraday_value() -> None:
    snapshot = snapshot_from_payload(
        "invest",
        "live",
        _snapshot_payload("96.00"),
        require_positions_match=False,
    )

    reconciliation = broker_snapshot_reconciliation(snapshot)

    assert snapshot.account.total_value == Decimal("110.00")
    assert reconciliation.positions_match_investments is False
    assert reconciliation.cash_plus_investments_matches_total is True


def test_snapshot_reconciliation_never_allows_invalid_account_total() -> None:
    payload = _snapshot_payload()
    summary = payload["account_summary"]
    assert isinstance(summary, dict)
    summary["totalValue"] = "999.00"

    with pytest.raises(
        Trading212Error,
        match=r"cash_plus_investments_matches_total.*False",
    ):
        snapshot_from_payload(
            "invest",
            "live",
            payload,
            require_positions_match=False,
        )


def _summary_with_cash(payload: dict[str, object], total: str, **cash: str) -> None:
    summary = payload["account_summary"]
    assert isinstance(summary, dict)
    summary["totalValue"] = total
    summary["cash"] = cash


def test_snapshot_counts_reserved_cash_and_reclassifies_embedded_pie_cash() -> None:
    payload = _snapshot_payload(position_value="99.15")
    _summary_with_cash(
        payload,
        "112.40",
        availableToTrade="10.00",
        reservedForOrders="2.40",
        inPies="0.85",
    )

    snapshot = snapshot_from_payload("invest", "live", payload)
    reconciliation = broker_snapshot_reconciliation(snapshot)
    metrics = account_snapshot_metrics("invest", snapshot)

    assert snapshot.account.cash_available == Decimal("10.00")
    assert snapshot.account.cash_in_pies == Decimal("0.85")
    assert snapshot.account.cash_total == Decimal("12.40")
    assert reconciliation.account_total_delta_gbp == Decimal("0")
    assert reconciliation.cash_plus_investments_matches_total is True
    assert reconciliation.pie_cash_in_investments_gbp == Decimal("0.85")
    assert metrics.cash_gbp == Decimal("13.25")
    assert metrics.investments_value_gbp == Decimal("99.15")


def test_pie_cash_is_not_counted_twice_against_the_total() -> None:
    payload = _snapshot_payload(position_value="99.97")
    _summary_with_cash(payload, "110.00", availableToTrade="10.00", inPies="0.03")

    snapshot = snapshot_from_payload("invest", "live", payload)
    reconciliation = broker_snapshot_reconciliation(snapshot)

    assert snapshot.account.cash_total == Decimal("10.00")
    assert reconciliation.account_total_delta_gbp == Decimal("0")


def test_pie_cash_counts_when_the_total_includes_it() -> None:
    payload = _snapshot_payload()
    _summary_with_cash(
        payload,
        "610.00",
        availableToTrade="10.00",
        reservedForOrders="0",
        inPies="500.00",
    )

    snapshot = snapshot_from_payload("invest", "live", payload)
    reconciliation = broker_snapshot_reconciliation(snapshot)

    assert snapshot.account.cash_total == Decimal("510.00")
    assert reconciliation.pie_cash_in_investments_gbp == Decimal("0")
    assert reconciliation.account_total_delta_gbp == Decimal("0")
    assert reconciliation.cash_plus_investments_matches_total is True
    metrics = account_snapshot_metrics("invest", snapshot)
    assert metrics.cash_gbp == Decimal("510.00")
    assert metrics.investments_value_gbp == Decimal("100.00")

    payload["positions"] = []
    with pytest.raises(Trading212Error, match=r"position_delta_gbp=-100\.00"):
        snapshot_from_payload("invest", "live", payload)


def _pending_pie_snapshot(position_value: str = "100.00", pie_cash: str = "500.00") -> dict:
    payload = _snapshot_payload(position_value=position_value)
    _summary_with_cash(
        payload, "610.00", availableToTrade="10.00", reservedForOrders="0", inPies=pie_cash
    )
    payload["account_summary"]["investments"]["currentValue"] = "600.00"  # type: ignore[index]
    return payload


def test_pending_pie_cash_reconciles_to_filled_positions() -> None:
    snapshot = snapshot_from_payload("isa", "live", _pending_pie_snapshot("100.03"))
    reconciliation = broker_snapshot_reconciliation(snapshot)
    metrics = account_snapshot_metrics("isa", snapshot)

    assert reconciliation.pie_cash_in_investments_gbp == Decimal("500.00")
    assert reconciliation.position_delta_gbp == Decimal("0.03")
    assert reconciliation.position_tolerance_gbp == Decimal("0.30")
    assert reconciliation.account_total_delta_gbp == Decimal("0")
    assert metrics.investments_value_gbp == Decimal("100.00")
    assert metrics.cash_gbp == Decimal("510.00")
    assert metrics.total_value_gbp == Decimal("610.00")


@pytest.mark.parametrize(
    ("position_value", "pie_cash", "delta"),
    [("100.00", "0", "-500.00"), ("99.69", "500.00", "-0.31")],
)
def test_pie_cash_does_not_excuse_an_unexplained_position_gap(
    position_value: str, pie_cash: str, delta: str
) -> None:
    payload = _pending_pie_snapshot(position_value, pie_cash)
    with pytest.raises(Trading212Error, match=r"positions_match_investments.*False") as caught:
        snapshot_from_payload("isa", "live", payload)

    assert f"position_delta_gbp={delta};" in str(caught.value)
    assert f"pie_cash_in_investments_gbp={pie_cash};" in str(caught.value)


def test_snapshot_still_rejects_total_beyond_every_cash_component() -> None:
    payload = _snapshot_payload()
    _summary_with_cash(payload, "115.00", availableToTrade="10.00", reservedForOrders="2.50")

    with pytest.raises(Trading212Error, match=r"account_total_delta_gbp=-2\.50"):
        snapshot_from_payload("invest", "live", payload)


def test_snapshot_rejects_non_numeric_cash_component() -> None:
    payload = _snapshot_payload()
    _summary_with_cash(payload, "110.00", availableToTrade="10.00", inPies="n/a")

    with pytest.raises(Trading212Error, match="invalid numeric broker value"):
        snapshot_from_payload("invest", "live", payload)


@pytest.mark.parametrize(
    ("total", "cash", "invested", "position", "expected_delta"),
    [
        ("10.00", "1.05", "8.97", "8.97", Decimal("0.02")),
        ("10.00", "1.01", "8.97", "8.97", Decimal("-0.02")),
        ("100.00", "40.05", "60.00", "60.00", Decimal("0.05")),
        ("100.00", "39.95", "60.00", "60.00", Decimal("-0.05")),
        ("200.00", "10.10", "190.00", "190.00", Decimal("0.10")),
        ("110.03", "50.00", "60.00", "60.00", Decimal("-0.03")),
    ],
)
def test_snapshot_accepts_exact_two_pence_and_relative_boundaries(
    total: str,
    cash: str,
    invested: str,
    position: str,
    expected_delta: Decimal,
) -> None:
    payload = _snapshot_payload(position_value=position)
    summary = payload["account_summary"]
    assert isinstance(summary, dict)
    summary["investments"]["currentValue"] = invested  # type: ignore[index]
    _summary_with_cash(payload, total, availableToTrade=cash)

    snapshot = snapshot_from_payload("invest", "live", payload)
    reconciliation = broker_snapshot_reconciliation(snapshot)

    assert snapshot.account.total_value == Decimal(total)
    assert reconciliation.account_total_delta_gbp == expected_delta
    assert reconciliation.cash_plus_investments_matches_total is True


@pytest.mark.parametrize(
    ("total", "cash", "invested", "position"),
    [
        ("10.00", "1.0501", "8.97", "8.97"),
        ("10.00", "1.0099", "8.97", "8.97"),
        ("100.00", "40.0501", "60.00", "60.00"),
        ("100.00", "39.9499", "60.00", "60.00"),
        ("200.00", "10.1001", "190.00", "190.00"),
    ],
)
def test_snapshot_rejects_just_beyond_two_pence_or_relative_boundary(
    total: str,
    cash: str,
    invested: str,
    position: str,
) -> None:
    payload = _snapshot_payload(position_value=position)
    summary = payload["account_summary"]
    assert isinstance(summary, dict)
    summary["investments"]["currentValue"] = invested  # type: ignore[index]
    _summary_with_cash(payload, total, availableToTrade=cash)

    with pytest.raises(Trading212Error, match=r"cash_plus_investments_matches_total.*False"):
        snapshot_from_payload("invest", "live", payload)


@pytest.mark.parametrize(
    ("invested", "position", "accepted"),
    [
        ("10.00", "10.02", True),
        ("10.00", "10.0201", False),
        ("100.00", "100.05", True),
        ("100.00", "100.0501", False),
    ],
)
def test_snapshot_position_boundaries_match_shared_decimal_tolerance(
    invested: str,
    position: str,
    accepted: bool,
) -> None:
    payload = _snapshot_payload(position_value=position)
    summary = payload["account_summary"]
    assert isinstance(summary, dict)
    summary["investments"]["currentValue"] = invested  # type: ignore[index]
    _summary_with_cash(payload, invested, availableToTrade="0.00")

    if accepted:
        assert broker_snapshot_reconciliation(
            snapshot_from_payload("invest", "live", payload)
        ).positions_match_investments
    else:
        with pytest.raises(Trading212Error, match=r"positions_match_investments.*False"):
            snapshot_from_payload("invest", "live", payload)


def test_reconciliation_deduplicates_export_rows_and_uses_isin_identity() -> None:
    rows = [
        {
            "Action": "Market buy",
            "Time (UTC)": "2026-08-01 10:00:00",
            "ISIN": "US0000000001",
            "Ticker": "AAA",
            "ID": "buy-1",
            "No. of shares": "2",
            "Total": "20",
        },
        {
            "Action": "Market sell",
            "Time (UTC)": "2026-08-02 10:00:00",
            "ISIN": "US0000000001",
            "Ticker": "AAA",
            "ID": "sell-1",
            "No. of shares": "0.5",
            "Total": "6",
        },
        {
            "Action": "Market buy",
            "Time (UTC)": "2026-08-01 10:00:00",
            "ISIN": "US0000000001",
            "Ticker": "AAA",
            "ID": "buy-1",
            "No. of shares": "2",
            "Total": "20",
        },
    ]
    result = reconcile_positions(
        rows,
        [
            BrokerPosition(
                ticker="AAA",
                broker_ticker="AAA_US_EQ",
                isin="US0000000001",
                quantity="1.5",
                current_price="10",
                current_value_gbp="15",
                total_cost_gbp="15",
                unrealized_profit_loss_gbp="0",
            )
        ],
    )

    assert result.status == "verified"
    assert result.ledger_instruments == 1
    assert result.api_instruments == 1
    assert result.differences == []


def test_reconciliation_conflicting_duplicate_id_is_rejected() -> None:
    row = {
        "Action": "Market buy",
        "Time (UTC)": "2026-08-01 10:00:00",
        "ISIN": "US0000000001",
        "Ticker": "AAA",
        "ID": "buy-1",
        "No. of shares": "2",
        "Total": "20",
    }
    conflicting = {**row, "No. of shares": "3"}

    with pytest.raises(Trading212Error, match="conflicting transaction"):
        reconcile_positions([row, conflicting], [])


def test_reconciliation_never_calls_incomplete_coverage_verified() -> None:
    result = reconcile_positions(
        [
            {
                "Action": "Market buy",
                "Time (UTC)": "2026-08-01 10:00:00",
                "ISIN": "US0000000001",
                "Ticker": "AAA",
                "ID": "buy-1",
                "No. of shares": "2",
                "Total": "20",
            }
        ],
        [],
        coverage="incomplete",
        coverage_note="opening balance has not been imported",
    )

    assert result.status == "unverified"
    assert result.coverage == "incomplete"
    assert "opening balance" in result.note


def test_reconciliation_marks_unsupported_corporate_action_unverified() -> None:
    result = reconcile_positions(
        [],
        [],
        coverage="unsupported_corporate_action",
    )

    assert result.status == "unverified"
    assert result.coverage == "unsupported_corporate_action"


def test_csv_reconciliation_reads_multiple_exports(tmp_path: Path) -> None:
    first = tmp_path / "first.csv"
    second = tmp_path / "second.csv"
    first.write_text(
        CSV_HEADER + "Market buy,2026-08-01 10:00:00,US0000000001,AAA,Alpha,buy-1,2,10,1,20,0\n",
        encoding="utf-8",
    )
    second.write_text(
        CSV_HEADER + "Market sell,2026-08-02 10:00:00,US0000000001,AAA,Alpha,sell-1,0.5,12,1,6,0\n",
        encoding="utf-8",
    )

    result = reconcile_csv_files(
        [first, second],
        [
            {
                "quantity": "1.5",
                "instrument": {"isin": "US0000000001", "ticker": "AAA_US_EQ"},
            }
        ],
    )

    assert result.status == "verified"


def test_position_reconciliation_accepts_closed_pre_window_opening_balance() -> None:
    result = reconcile_positions(
        [
            {
                "Action": "Market sell",
                "Time (UTC)": "2026-08-01 10:00:00",
                "ISIN": "US0000000001",
                "Ticker": "OLD",
                "ID": "sell-1",
                "No. of shares": "2",
            }
        ],
        [],
    )

    assert result.status == "verified"
    assert result.differences == []


def test_position_reconciliation_still_rejects_unmatched_live_position() -> None:
    result = reconcile_positions(
        [],
        [
            {
                "quantity": "2",
                "instrument": {"isin": "US0000000001", "ticker": "LIVE_US_EQ"},
            }
        ],
    )

    assert result.status == "mismatch"
    assert result.differences[0].instrument == "LIVE_US_EQ"


def test_client_blocks_order_methods_before_network_request() -> None:
    calls = 0

    def handler(_: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json={})

    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    client = Trading212Client(_credentials(), http_client=http_client)
    with pytest.raises(Trading212Error, match="blocked non-read-only"):
        client._request_json(
            "POST",
            "/equity/orders/market",
            json_body={"ticker": "AAA_US_EQ", "quantity": 1},
        )
    assert calls == 0
    http_client.close()


def test_client_recovers_from_headerless_rate_limit_with_documented_backoff() -> None:
    calls = 0
    clock = FakeClock()

    def handler(_: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls < 3:
            return httpx.Response(
                429,
                json={
                    "code": "BusinessException",
                    "context": {"type": "TooManyRequests"},
                },
            )
        return httpx.Response(200, json={"currency": "GBP"})

    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    client = clock.client(http_client)

    assert client.account_summary()["currency"] == "GBP"
    assert calls == 3
    assert clock.delays == [5.5, 11.0]
    http_client.close()


@pytest.mark.parametrize("header", ["seconds", "date", "broker-reset", "broker-reset-ms"])
def test_client_honours_rate_limit_reset_headers(header: str) -> None:
    calls = 0
    clock = FakeClock()

    retry_at = datetime.fromtimestamp(clock.epoch, UTC) + timedelta(seconds=12)
    headers = {
        "seconds": {"Retry-After": "12", "x-ratelimit-reset": str(int(clock.epoch) + 50)},
        "date": {"Retry-After": format_datetime(retry_at, usegmt=True)},
        "broker-reset": {"x-ratelimit-reset": str(int(retry_at.timestamp()))},
        "broker-reset-ms": {"x-ratelimit-reset": str(int(retry_at.timestamp() * 1000))},
    }[header]

    def handler(_: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(
                429,
                headers=headers,
                json={"code": "BusinessException"},
            )
        return httpx.Response(200, json={"currency": "GBP"})

    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    client = clock.client(http_client)

    assert client.account_summary()["currency"] == "GBP"
    assert clock.delays == [12.0]
    http_client.close()


@pytest.mark.parametrize(
    ("retry_after", "attempts", "elapsed"),
    [("20", 4, 60.0), ("35", 2, 35.0), ("120", 1, 0.0), ("invalid", 4, 38.5)],
)
def test_rate_limit_attempts_and_total_wait_are_bounded(retry_after, attempts, elapsed) -> None:
    clock = FakeClock()
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(429, headers={"Retry-After": retry_after}, text="raw broker details")

    with (
        httpx.Client(transport=httpx.MockTransport(handler)) as http_client,
        pytest.raises(Trading212HTTPError, match=r"rate limit reached .* Retry in") as caught,
    ):
        clock.client(http_client).account_summary()
    assert len(calls) == attempts
    assert clock.elapsed == elapsed
    assert caught.value.retryable
    assert caught.value.code == "provider_rate_limited"
    assert "raw broker details" not in str(caught.value)


def test_client_adapts_to_stricter_endpoint_limit_and_reset_after_success() -> None:
    clock = FakeClock()
    call_times = []

    def handler(request: httpx.Request) -> httpx.Response:
        call_times.append((request.url.path, clock.elapsed))
        return httpx.Response(
            200,
            json=[],
            headers={
                "x-ratelimit-limit": "1",
                "x-ratelimit-period": "5",
                "x-ratelimit-remaining": "0",
                "x-ratelimit-reset": str(clock.wall_clock() + 6),
            },
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
        client = clock.client(http_client)
        client.positions()
        client.pending_orders()
        client.positions()

    assert call_times == [
        ("/api/v0/equity/positions", 0.0),
        ("/api/v0/equity/orders", 0.0),
        ("/api/v0/equity/positions", 6.0),
    ]


def test_immediate_manual_sync_retry_respects_cash_cooldown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = FakeClock()
    paths = []
    raw = _snapshot_payload()

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        match request.url.path:
            case "/api/v0/equity/account/summary":
                return httpx.Response(200, json=raw["account_summary"])
            case "/api/v0/equity/positions":
                return httpx.Response(200, json=raw["positions"])
            case "/api/v0/equity/history/transactions":
                return httpx.Response(429, headers={"Retry-After": "120"})
            case _:
                raise AssertionError(f"Unexpected request: {request.url.path}")

    store = ManagedAccountStore("invest", data_root=tmp_path)
    sync = Trading212BrokerSync(
        credentials_factory=lambda _: _credentials(), store_factory=lambda _: store
    )
    request = BrokerSyncRequest(
        profile="invest",
        environment="demo",
        export_start=date(2025, 1, 1),
        export_end=date(2025, 1, 3),
    )
    with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
        monkeypatch.setattr(
            "trading_max.application.broker_sync.Trading212Client",
            lambda credentials, *, sleep, **kwargs: clock.client(
                http_client, credentials=credentials, **kwargs
            ),
        )
        with pytest.raises(Trading212HTTPError, match=r"rate limit reached .*120 seconds"):
            sync.sync(request)
        with pytest.raises(Trading212HTTPError, match=r"rate limit reached .*120 seconds"):
            sync.sync(request)
    assert paths == [
        "/api/v0/equity/account/summary",
        "/api/v0/equity/positions",
        "/api/v0/equity/history/transactions",
    ]
    assert clock.delays == []
    assert store.read_cash_transactions() == []


def test_cash_transactions_follow_query_only_cursor_and_stop_at_overlap() -> None:
    requests: list[str] = []
    clock = FakeClock()

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(str(request.url))
        if len(requests) == 1:
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "reference": "new",
                            "type": "TRANSFER",
                            "amount": -10,
                            "currency": "GBP",
                            "dateTime": "2026-01-02T10:00:00Z",
                        }
                    ],
                    "nextPagePath": "limit=50&cursor=older&time=2026-01-02T10:00:00Z",
                },
            )
        if len(requests) == 2:
            return httpx.Response(429, headers={"Retry-After": "7"})
        return httpx.Response(
            200,
            json={
                "items": [
                    {
                        "reference": "known",
                        "type": "DEPOSIT",
                        "amount": 100,
                        "currency": "GBP",
                        "dateTime": "2025-01-02T10:00:00Z",
                    }
                ],
                "nextPagePath": "ignored",
            },
        )

    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    client = clock.client(http_client)

    items = client.cash_transactions(stop_references=frozenset({"known"}))

    assert [item["reference"] for item in items] == ["new"]
    assert "cursor=older" in requests[1]
    assert requests[1] == requests[2]
    assert clock.delays == [3.0, 7.0]
    http_client.close()


def test_cash_transactions_fail_on_repeated_pagination_cursor() -> None:
    next_page = "limit=50&cursor=repeated"

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"items": [], "nextPagePath": next_page},
        )

    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    client = FakeClock().client(http_client)

    with pytest.raises(Trading212Error, match="repeated a cursor"):
        client.cash_transactions()

    http_client.close()


def test_export_creation_retries_only_an_explicit_rate_limit() -> None:
    calls = 0
    clock = FakeClock()

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        assert request.method == "POST"
        if calls == 1:
            return httpx.Response(
                429,
                json={
                    "code": "BusinessException",
                    "context": {"type": "TooManyRequests"},
                },
            )
        return httpx.Response(200, json={"reportId": 123})

    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    client = clock.client(http_client)

    report_id = client.request_export(
        datetime(2025, 1, 1, tzinfo=UTC),
        datetime(2026, 8, 8, tzinfo=UTC),
    )

    assert report_id == 123
    assert calls == 2
    assert clock.delays == [33.0]
    http_client.close()


def test_client_uses_basic_auth_for_api_reads_and_no_auth_for_signed_download(
    tmp_path: Path,
) -> None:
    requests: list[httpx.Request] = []
    expected_auth = "Basic " + base64.b64encode(b"key:secret").decode()

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/api/v0/equity/account/summary":
            assert request.headers.get("authorization") == expected_auth
            return httpx.Response(
                200,
                json={
                    "currency": "GBP",
                    "totalValue": "110",
                    "cash": {"availableToTrade": "10"},
                    "investments": {"currentValue": "100"},
                },
            )
        if request.url.host == "download.example":
            assert request.headers.get("authorization") is None
            return httpx.Response(200, content=(CSV_HEADER + "\n").encode())
        raise AssertionError(f"unexpected request: {request.method} {request.url}")

    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    client = Trading212Client(_credentials(), http_client=http_client)
    assert client.account_summary()["currency"] == "GBP"
    destination = tmp_path / "report.csv"
    client.download_export("https://download.example/report.csv", destination)
    assert destination.exists()
    assert len(requests) == 2
    http_client.close()


def test_client_normalizes_empty_finished_export_to_typed_zero_row_csv(
    tmp_path: Path,
) -> None:
    http_client = httpx.Client(
        transport=httpx.MockTransport(lambda _request: httpx.Response(200, content=b""))
    )
    client = Trading212Client(_credentials(), http_client=http_client)
    destination = tmp_path / "empty.csv"

    client.download_export("https://download.example/empty.csv", destination)

    metadata = inspect_export_csv(destination)
    assert metadata["row_count"] == 0
    assert set(metadata["columns"]) == REQUIRED_EXPORT_COLUMNS
    http_client.close()


def test_keychain_credentials_are_loaded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("T212_INVEST_API_KEY", "")
    monkeypatch.setenv("T212_INVEST_API_SECRET", "")
    with patch(
        "trading_max.ingestion.brokers.trading212._keychain_credentials",
        return_value=("keychain-key", "keychain-secret"),
    ):
        credentials = Trading212Credentials.from_sources("invest")
    assert credentials.api_key == "keychain-key"
    assert credentials.api_secret == "keychain-secret"


def test_keyring_failure_reaches_scoped_macos_read_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = "com.engram.trading-max.credentials.synthetic-install"
    monkeypatch.setenv("TRADING_MAX_CREDENTIAL_SERVICE", service)
    with (
        patch("keyring.get_password", side_effect=RuntimeError("store unavailable")),
        patch(
            "trading_max.ingestion.brokers.trading212.subprocess.run",
            return_value=subprocess.CompletedProcess(
                args=[],
                returncode=0,
                stdout=json.dumps({"api_key": "synthetic-key", "api_secret": "synthetic-secret"}),
            ),
        ) as read,
    ):
        credentials = Trading212Credentials.from_sources("invest")
    assert credentials.api_key == "synthetic-key"
    assert credentials.api_secret == "synthetic-secret"
    read.assert_called_once_with(
        [
            "/usr/bin/security",
            "find-generic-password",
            "-a",
            "trading212:invest",
            "-s",
            service,
            "-w",
        ],
        check=False,
        capture_output=True,
        text=True,
    )


@pytest.mark.parametrize("missing", ["totalValue", "cash", "investments", "positions"])
def test_snapshot_rejects_missing_broker_observations(missing: str) -> None:
    payload = _snapshot_payload()
    if missing == "positions":
        del payload[missing]
    else:
        del payload["account_summary"][missing]
    with pytest.raises(Trading212Error):
        snapshot_from_payload("invest", "live", payload, require_positions_match=False)


@pytest.mark.parametrize("value", [None, "", " "])
def test_snapshot_rejects_null_or_blank_numeric_observations(value: object) -> None:
    payload = _snapshot_payload()
    payload["account_summary"]["investments"]["realizedProfitLoss"] = value
    with pytest.raises(Trading212Error, match="realizedProfitLoss"):
        snapshot_from_payload("invest", "live", payload)


def test_explicit_zero_broker_account_remains_valid() -> None:
    payload = _snapshot_payload()
    summary = payload["account_summary"]
    summary["totalValue"] = 0
    summary["cash"]["availableToTrade"] = 0
    summary["investments"] = dict.fromkeys(summary["investments"], 0)
    payload["positions"] = []
    snapshot = snapshot_from_payload("invest", "live", payload)
    assert snapshot.account.total_value == 0
    assert snapshot.positions == []


def test_typed_snapshot_cannot_relabel_foreign_account_amounts_as_gbp() -> None:
    snapshot = snapshot_from_payload("invest", "live", _snapshot_payload())
    snapshot.account.currency = "USD"
    with pytest.raises(Trading212Error, match="expected GBP"):
        account_snapshot_metrics("invest", snapshot)


def test_isolated_installation_never_falls_back_to_global_keychain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    isolated = "com.engram.trading-max.credentials.install-b"
    monkeypatch.setenv("TRADING_MAX_CREDENTIAL_SERVICE", isolated)

    from trading_max.ingestion.brokers.trading212 import _keychain_locations

    assert _keychain_locations("invest") == ((isolated, "trading212:invest"),)


def test_isolated_installation_ignores_ambient_environment_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(
        "TRADING_MAX_CREDENTIAL_SERVICE",
        "com.engram.trading-max.credentials.install-b",
    )
    monkeypatch.setenv("T212_INVEST_API_KEY", "account-a-key")
    monkeypatch.setenv("T212_INVEST_API_SECRET", "account-a-secret")
    with (
        patch(
            "trading_max.ingestion.brokers.trading212._keychain_credentials",
            return_value=None,
        ),
        pytest.raises(Trading212CredentialsError, match="missing credentials"),
    ):
        Trading212Credentials.from_sources("invest")


def test_default_installation_preserves_legacy_lookup_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("TRADING_MAX_CREDENTIAL_SERVICE", raising=False)

    from trading_max.ingestion.brokers.trading212 import _keychain_locations

    assert _keychain_locations("invest") == (
        ("com.engram.trading-max.credentials", "trading212:invest"),
        ("com.engram.trading-max.trading212", "invest"),
        ("portfolio-research-trading212-api", "invest"),
    )


def test_default_data_root_uses_trading_max_namespace(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.delenv("T212_DATA_DIR", raising=False)
    with patch(
        "trading_max.ingestion.brokers.trading212.Path.home",
        return_value=tmp_path,
    ):
        assert default_data_root() == (tmp_path / ".local" / "share" / "trading-max" / "trading212")


def test_managed_store_restricts_manifest_to_data_root(tmp_path: Path) -> None:
    store = ManagedAccountStore("invest", data_root=tmp_path)
    outside = tmp_path.parent / "outside.csv"
    outside.write_text(CSV_HEADER + "\n", encoding="utf-8")

    with pytest.raises(Trading212ExportError, match="below T212_DATA_DIR"):
        store.register_export(
            path=outside,
            environment="live",
            report={},
            account_summary={},
            reconciliation={"status": "unverified"},
        )


def test_recent_cash_transactions_read_one_page_and_report_completeness() -> None:
    requests: list[str] = []
    pages = [
        {
            "items": [
                {"reference": "new", "type": "DEPOSIT", "amount": 50, "currency": "GBP"},
                {"reference": "known", "type": "DEPOSIT", "amount": 100, "currency": "GBP"},
            ],
            "nextPagePath": "limit=50&cursor=older",
        },
        {
            "items": [{"reference": "new", "type": "DEPOSIT", "amount": 50, "currency": "GBP"}],
            "nextPagePath": "limit=50&cursor=older",
        },
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(str(request.url))
        return httpx.Response(200, json=pages[len(requests) - 1])

    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    client = FakeClock().client(http_client)

    items, complete = client.recent_cash_transactions(stop_references=frozenset({"known"}))
    assert [item["reference"] for item in items] == ["new"]
    assert complete is True
    items, complete = client.recent_cash_transactions(stop_references=frozenset({"known"}))
    assert [item["reference"] for item in items] == ["new"]
    assert complete is False
    assert len(requests) == 2
    assert all("cursor" not in url for url in requests)

    http_client.close()


def test_managed_store_deduplicates_cash_transactions(tmp_path: Path) -> None:
    store = ManagedAccountStore("invest", data_root=tmp_path)
    store.write_cash_transactions(
        [
            {"reference": "same", "dateTime": "2026-01-01", "amount": 1},
            {"reference": "same", "dateTime": "2026-01-02", "amount": 2},
        ]
    )

    assert store.read_cash_transactions() == [
        {"reference": "same", "dateTime": "2026-01-02", "amount": 2}
    ]


def test_export_window_does_not_create_future_end_timestamp() -> None:
    start, end = export_window(
        date(2026, 8, 1),
        date(2026, 8, 7),
        now=datetime(2026, 8, 7, 12, 30, tzinfo=UTC),
    )
    assert start == datetime(2026, 8, 1, tzinfo=UTC)
    assert end == datetime(2026, 8, 7, 12, 30, tzinfo=UTC)


class _FakeClient:
    def __init__(self, payload: dict[str, object], *, mismatch: bool = False) -> None:
        self.payload = payload
        self.mismatch = mismatch
        self.requested_export = False

    def __enter__(self) -> "_FakeClient":
        return self

    def __exit__(self, *_: object) -> None:
        return None

    def snapshot(self, *, include_pending_orders: bool = False) -> dict[str, object]:
        return self.payload

    def request_export(self, time_from, time_to) -> int:
        self.requested_export = True
        return 7

    def wait_for_export(self, report_id: int) -> dict[str, object]:
        return {"reportId": report_id, "status": "Finished", "downloadLink": "fake"}

    def download_export(self, download_link: str, destination: Path) -> Path:
        shares = "1" if self.mismatch else "2"
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(
            CSV_HEADER
            + f"Market buy,2026-08-01 10:00:00,US0000000001,AAA,Alpha,buy-1,{shares},10,1,20,0\n",
            encoding="utf-8",
        )
        return destination


class _SequenceSnapshotClient(_FakeClient):
    def __init__(self, payloads: list[dict[str, object]]) -> None:
        super().__init__(payloads[-1])
        self.payloads = payloads
        self.snapshot_calls = 0

    def snapshot(self, *, include_pending_orders: bool = False) -> dict[str, object]:
        payload = self.payloads[min(self.snapshot_calls, len(self.payloads) - 1)]
        self.snapshot_calls += 1
        return payload


class _MutableWindowClient(_FakeClient):
    def __init__(
        self,
        payload: dict[str, object],
        *,
        report_id: int,
        rows: list[str],
    ) -> None:
        super().__init__(payload)
        self.report_id = report_id
        self.rows = rows

    def request_export(self, time_from, time_to) -> int:
        self.requested_export = True
        return self.report_id

    def download_export(self, download_link: str, destination: Path) -> Path:
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(CSV_HEADER + "".join(self.rows), encoding="utf-8")
        return destination


def test_broker_sync_use_case_persists_only_verified_export(
    tmp_path: Path,
) -> None:
    fake = _FakeClient(_snapshot_payload())
    service = Trading212BrokerSync(
        credentials_factory=lambda _: _credentials(),
        client_factory=lambda _credentials, _environment: fake,
        store_factory=lambda profile: ManagedAccountStore(profile, data_root=tmp_path),
    )
    today = datetime.now(UTC).date()
    result = service.sync(
        BrokerSyncRequest(
            profile="invest",
            export_start=today,
            export_end=today,
            history_floor=today,
        )
    )

    assert result.reconciliation.status == "verified"
    assert fake.requested_export is True
    assert Path(result.snapshot_path).is_file()
    assert Path(result.export_path).is_file()
    assert (tmp_path / "invest" / "latest_export.json").is_file()


def test_broker_sync_computes_credential_fingerprint_only_when_requested(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = 0
    original_fingerprint = Trading212Credentials.fingerprint

    def counting_fingerprint(self: Trading212Credentials) -> str:
        nonlocal calls
        calls += 1
        return original_fingerprint(self)

    monkeypatch.setattr(Trading212Credentials, "fingerprint", counting_fingerprint)
    today = datetime.now(UTC).date()
    service = Trading212BrokerSync(
        credentials_factory=lambda _: _credentials(),
        client_factory=lambda _credentials, _environment: _FakeClient(_snapshot_payload()),
        store_factory=lambda profile: ManagedAccountStore(profile, data_root=tmp_path),
    )

    production_result = service.sync(
        BrokerSyncRequest(
            profile="invest",
            export_start=today,
            export_end=today,
            history_floor=today,
        )
    )
    assert production_result.credential_fingerprint is None
    assert calls == 0

    local_result = service.sync(
        BrokerSyncRequest(
            profile="invest",
            export_start=today,
            export_end=today,
            history_floor=today,
            include_credential_fingerprint=True,
        )
    )
    assert local_result.credential_fingerprint == original_fingerprint(_credentials())
    assert calls == 1


@pytest.mark.parametrize("pending_pie_cash", [False, True])
def test_first_strict_sync_accepts_reserved_or_pending_pie_cash(
    tmp_path: Path, pending_pie_cash: bool
) -> None:
    payload = _pending_pie_snapshot() if pending_pie_cash else _snapshot_payload()
    if not pending_pie_cash:
        _summary_with_cash(
            payload,
            "112.40",
            availableToTrade="10.00",
            reservedForOrders="2.40",
        )
    fake = _FakeClient(payload)
    service = Trading212BrokerSync(
        credentials_factory=lambda _: _credentials(),
        client_factory=lambda _credentials, _environment: fake,
        store_factory=lambda profile: ManagedAccountStore(profile, data_root=tmp_path),
    )
    today = datetime.now(UTC).date()

    result = service.sync(
        BrokerSyncRequest(
            profile="invest",
            export_start=today,
            export_end=today,
            history_floor=today,
            strict_reconcile=True,
        )
    )

    assert result.reconciliation.status == "verified"
    assert result.snapshot.account.cash_total == Decimal("10.00" if pending_pie_cash else "12.40")
    assert Path(result.snapshot_path).is_file()


def test_broker_sync_refreshes_mutable_current_day_export(tmp_path: Path) -> None:
    today = datetime.now(UTC).date()
    first = _MutableWindowClient(
        _snapshot_payload(),
        report_id=7,
        rows=["Market buy,2026-08-01 10:00:00,US0000000001,AAA,Alpha,buy-1,2,10,1,20,0\n"],
    )
    store = ManagedAccountStore("invest", data_root=tmp_path)
    first_service = Trading212BrokerSync(
        credentials_factory=lambda _: _credentials(),
        client_factory=lambda _credentials, _environment: first,
        store_factory=lambda _profile: store,
    )
    request = BrokerSyncRequest(
        profile="invest",
        export_start=today,
        export_end=today,
        history_floor=today,
    )
    first_service.sync(request)

    time_from, time_to = export_window(today, today)
    store.save_pending(
        report_id=7,
        environment="live",
        time_from=time_from,
        time_to=time_to,
    )
    changed_payload = _snapshot_payload()
    changed_position = changed_payload["positions"][0]
    assert isinstance(changed_position, dict)
    changed_position["quantity"] = "3"
    second = _MutableWindowClient(
        changed_payload,
        report_id=8,
        rows=[
            "Market buy,2026-08-01 10:00:00,US0000000001,AAA,Alpha,buy-1,2,10,1,20,0\n",
            "Market buy,2026-08-27 14:00:00,US0000000001,AAA,Alpha,buy-2,1,10,1,10,0\n",
        ],
    )
    second_service = Trading212BrokerSync(
        credentials_factory=lambda _: _credentials(),
        client_factory=lambda _credentials, _environment: second,
        store_factory=lambda _profile: store,
    )

    result = second_service.sync(request)

    assert result.reconciliation.status == "verified"
    assert second.requested_export is True
    assert not store.pending_path.exists()
    manifest = json.loads(store.manifest_path.read_text(encoding="utf-8"))
    assert manifest["report"]["component_report_ids"] == [7, 8]


def test_broker_snapshot_only_does_not_start_history_export(tmp_path: Path) -> None:
    fake = _FakeClient(_snapshot_payload())
    service = Trading212BrokerSync(
        credentials_factory=lambda _: _credentials(),
        client_factory=lambda _credentials, _environment: fake,
        store_factory=lambda profile: ManagedAccountStore(profile, data_root=tmp_path),
    )

    payload = service.snapshot_only("invest")

    assert "account_summary" in payload
    assert fake.requested_export is False
    assert list((tmp_path / "invest" / "snapshots").glob("snapshot_*.json"))


def test_broker_snapshot_only_retries_then_persists_summary_only_value(
    tmp_path: Path,
) -> None:
    fake = _SequenceSnapshotClient(
        [_snapshot_payload(position_value="96.00"), _snapshot_payload(position_value="96.00")]
    )
    clock = FakeClock()
    service = Trading212BrokerSync(
        credentials_factory=lambda _: _credentials(),
        client_factory=lambda _credentials, _environment: fake,
        store_factory=lambda profile: ManagedAccountStore(profile, data_root=tmp_path),
        sleep=clock.sleep,
    )

    payload = service.snapshot_only(
        "invest",
        allow_unreconciled_positions=True,
        reconciliation_attempts=2,
    )

    assert payload["account_summary"]["totalValue"] == "110.00"  # type: ignore[index]
    assert fake.snapshot_calls == 2
    assert clock.delays == [5.0]
    assert list((tmp_path / "invest" / "snapshots").glob("snapshot_*.json"))


def test_broker_snapshot_only_remains_strict_by_default(tmp_path: Path) -> None:
    fake = _FakeClient(_snapshot_payload(position_value="96.00"))
    service = Trading212BrokerSync(
        credentials_factory=lambda _: _credentials(),
        client_factory=lambda _credentials, _environment: fake,
        store_factory=lambda profile: ManagedAccountStore(profile, data_root=tmp_path),
    )

    with pytest.raises(Trading212Error, match=r"positions_match_investments.*False"):
        service.snapshot_only("invest")

    assert not list((tmp_path / "invest" / "snapshots").glob("snapshot_*.json"))


class _LiveCashClient(_FakeClient):
    def __init__(self, payload, *, items=None, complete=True, error=None) -> None:
        super().__init__(payload)
        self.items = items or []
        self.complete = complete
        self.error = error
        self.stop_references: list[frozenset[str]] = []

    def recent_cash_transactions(self, *, stop_references: frozenset[str]):
        self.stop_references.append(stop_references)
        if self.error is not None:
            raise self.error
        return self.items, self.complete


def _live_cash_service(tmp_path: Path, client: _FakeClient) -> Trading212BrokerSync:
    return Trading212BrokerSync(
        credentials_factory=lambda _: _credentials(),
        client_factory=lambda _credentials, _environment: client,
        store_factory=lambda profile: ManagedAccountStore(profile, data_root=tmp_path),
    )


def test_broker_snapshot_only_keeps_the_newest_unledgered_cash_movements(tmp_path: Path) -> None:
    store = ManagedAccountStore("invest", data_root=tmp_path)
    store.write_cash_transactions([{"reference": "ledgered", "dateTime": "2026-08-01T10:00:00Z"}])
    deposit = {"reference": "new", "type": "DEPOSIT", "amount": 50, "currency": "GBP"}
    fake = _LiveCashClient(_snapshot_payload(), items=[deposit])

    _live_cash_service(tmp_path, fake).snapshot_only("invest")

    assert fake.stop_references == [frozenset({"ledgered"})]
    assert fake.requested_export is False
    sidecar = json.loads(store.live_cash_transactions_path.read_text(encoding="utf-8"))
    assert sidecar["complete"] is True
    assert sidecar["items"] == [deposit]
    assert sidecar["fetched_at"].endswith("Z")
    assert [item["reference"] for item in store.read_cash_transactions()] == ["ledgered"]


@pytest.mark.parametrize("ledgered", [False, True])
def test_broker_snapshot_only_keeps_no_live_movements_without_a_ledger_or_on_failure(
    tmp_path: Path, ledgered: bool
) -> None:
    store = ManagedAccountStore("invest", data_root=tmp_path)
    if ledgered:
        store.write_cash_transactions([{"reference": "ledgered"}])
    store.write_live_cash_transactions(
        fetched_at=datetime(2026, 8, 1, tzinfo=UTC), items=[], complete=True
    )
    fake = _LiveCashClient(_snapshot_payload(), error=Trading212Error("synthetic outage"))

    payload = _live_cash_service(tmp_path, fake).snapshot_only("invest")

    assert "account_summary" in payload
    assert list((tmp_path / "invest" / "snapshots").glob("snapshot_*.json"))
    assert not store.live_cash_transactions_path.exists()
    assert len(fake.stop_references) == (1 if ledgered else 0)


def test_broker_sync_strict_mode_does_not_register_mismatch(
    tmp_path: Path,
) -> None:
    fake = _FakeClient(_snapshot_payload(), mismatch=True)
    service = Trading212BrokerSync(
        credentials_factory=lambda _: _credentials(),
        client_factory=lambda _credentials, _environment: fake,
        store_factory=lambda profile: ManagedAccountStore(profile, data_root=tmp_path),
    )
    today = datetime.now(UTC).date()

    with pytest.raises(Trading212Error, match="strict broker reconciliation failed"):
        service.sync(
            BrokerSyncRequest(
                profile="invest",
                export_start=today,
                export_end=today,
                history_floor=today,
            )
        )

    assert not (tmp_path / "invest" / "latest_export.json").exists()
    assert not list((tmp_path / "invest" / "snapshots").glob("snapshot_*.json"))


class _BackfillClient(_FakeClient):
    def __init__(self, payload: dict[str, object]) -> None:
        super().__init__(payload)
        self.requested_windows: list[tuple[datetime, datetime]] = []
        self._report_id = 20

    def request_export(self, time_from, time_to) -> int:
        self.requested_windows.append((time_from, time_to))
        self._report_id += 1
        return self._report_id

    def download_export(self, download_link: str, destination: Path) -> Path:
        row_id = f"buy-{len(self.requested_windows)}"
        timestamp = "2025-09-01" if "from_2025" in destination.name else "2024-09-01"
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(
            CSV_HEADER
            + f"Market buy,{timestamp} 10:00:00,US0000000001,AAA,Alpha,"
            + f"{row_id},1,10,1,10,0\n",
            encoding="utf-8",
        )
        return destination


class _CompleteHistoryClient(_BackfillClient):
    def download_export(self, download_link: str, destination: Path) -> Path:
        destination.parent.mkdir(parents=True, exist_ok=True)
        if len(self.requested_windows) == 1:
            destination.write_text(
                CSV_HEADER + "Market buy,2025-09-01 10:00:00,US0000000001,AAA,Alpha,"
                "buy-current,2,10,1,20,0\n",
                encoding="utf-8",
            )
        else:
            destination.write_text(CSV_HEADER, encoding="utf-8")
        return destination


def test_broker_sync_complete_history_crosses_inception_even_after_reconciliation(
    tmp_path: Path,
) -> None:
    fake = _CompleteHistoryClient(_snapshot_payload())
    service = Trading212BrokerSync(
        credentials_factory=lambda _: _credentials(),
        client_factory=lambda _credentials, _environment: fake,
        store_factory=lambda profile: ManagedAccountStore(profile, data_root=tmp_path),
    )

    result = service.sync(
        BrokerSyncRequest(
            profile="invest",
            export_start=date(2025, 8, 7),
            export_end=date(2026, 8, 7),
            history_floor=date(2020, 1, 1),
        )
    )

    assert result.reconciliation.status == "verified"
    assert len(fake.requested_windows) == 7
    assert fake.requested_windows[-1][0].date() == date(2020, 1, 1)
    for current, previous in zip(fake.requested_windows, fake.requested_windows[1:], strict=False):
        assert current[0].date() == previous[1].date() + timedelta(days=1)
    manifest = json.loads((tmp_path / "invest" / "latest_export.json").read_text())
    assert manifest["report"]["time_from"].startswith("2020-01-01")
    assert manifest["csv"]["row_count"] == 1


def test_throttled_history_resumes_across_empty_year_and_preserves_prior_export(
    tmp_path: Path,
) -> None:
    class Throttled(_CompleteHistoryClient):
        limited = True

        def wait_for_export(self, report_id: int) -> dict[str, object]:
            if report_id == 23 and self.limited:
                self.limited = False
                raise Trading212RateLimitError("history/exports", 30)
            return super().wait_for_export(report_id)

    fake = Throttled(_snapshot_payload())
    store = ManagedAccountStore("invest", data_root=tmp_path)
    service = Trading212BrokerSync(
        credentials_factory=lambda _: _credentials(),
        client_factory=lambda _credentials, _environment: fake,
        store_factory=lambda _: store,
    )
    request = BrokerSyncRequest(
        profile="invest",
        export_start=date(2025, 8, 7),
        export_end=date(2026, 8, 7),
        history_floor=date(2024, 8, 7),
    )
    service.sync(request)
    previous = store.manifest_path.read_bytes()
    request = request.model_copy(update={"history_floor": date(2023, 8, 8)})
    with pytest.raises(Trading212RateLimitError):
        service.sync(request)
    assert store.manifest_path.read_bytes() == previous
    assert json.loads(store.partial_history_path.read_text())["coverage"] == "partial"
    assert service.sync(request).reconciliation.status == "verified"
    assert not store.partial_history_path.exists()
    assert json.loads(store.manifest_path.read_text())["report"]["time_from"].startswith(
        "2023-08-08"
    )
    service.sync(request)
    assert len(fake.requested_windows) == 3


def test_today_refresh_does_not_displace_a_pending_history_report(tmp_path: Path) -> None:
    class Throttled(_CompleteHistoryClient):
        def __init__(self, payload):
            super().__init__(payload)
            self.waited: list[int] = []

        def wait_for_export(self, report_id: int) -> dict[str, object]:
            self.waited.append(report_id)
            if self.waited == [21, 22]:
                raise Trading212RateLimitError("history/exports", 30)
            return super().wait_for_export(report_id)

        def download_export(self, download_link, destination):
            if destination.name.endswith("_23.csv"):
                destination.write_bytes(next(destination.parent.glob("*_21.csv")).read_bytes())
                return destination
            return super().download_export(download_link, destination)

    fake = Throttled(_snapshot_payload())
    store = ManagedAccountStore("invest", data_root=tmp_path)
    service = Trading212BrokerSync(
        credentials_factory=lambda _: _credentials(),
        client_factory=lambda _credentials, _environment: fake,
        store_factory=lambda _: store,
    )
    today = datetime.now(UTC).date()
    request = BrokerSyncRequest(
        profile="invest",
        export_start=today,
        export_end=today,
        history_floor=today - timedelta(days=90),
    )
    with pytest.raises(Trading212RateLimitError):
        service.sync(request)
    assert service.sync(request).reconciliation.status == "verified"
    assert fake.waited == [21, 22, 23, 22]
    assert not list(store.root.glob("pending_history_*.json"))


@pytest.mark.parametrize("cutoff", ["23:59:59", "10:00:00"])
def test_verified_old_ledger_does_not_hide_a_gap_before_new_export(
    tmp_path: Path, cutoff: str
) -> None:
    class Gap(_CompleteHistoryClient):
        def wait_for_export(self, report_id):
            report = super().wait_for_export(report_id)
            if report_id == 21:
                report["timeTo"] = f"2024-12-31T{cutoff}Z"
            return report

        def download_export(self, download_link, destination):
            if len(self.requested_windows) == 3:
                destination.write_text(
                    "Action,Time (UTC),ID,Total,Currency (Total)\n"
                    "Deposit,2025-03-01 10:00:00,missing-deposit,100,GBP\n"
                )
                return destination
            return super().download_export(download_link, destination)

    fake = Gap(_snapshot_payload())
    service = Trading212BrokerSync(
        credentials_factory=lambda _: _credentials(),
        client_factory=lambda _credentials, _environment: fake,
        store_factory=lambda profile: ManagedAccountStore(profile, data_root=tmp_path),
    )
    request = BrokerSyncRequest(
        profile="invest",
        export_start=date(2024, 1, 1),
        export_end=date(2024, 12, 31),
        history_floor=date(2024, 1, 1),
    )
    service.sync(request)
    result = service.sync(
        request.model_copy(
            update={
                "export_start": date(2026, 1, 1),
                "export_end": date(2026, 6, 1),
            }
        )
    )
    assert "missing-deposit" in Path(result.export_path).read_text()
    assert fake.requested_windows[2] == export_window(date(2025, 1, 1), date(2025, 12, 31))
    if cutoff == "10:00:00":
        assert fake.requested_windows[3] == export_window(date(2024, 12, 31), date(2024, 12, 31))


@pytest.mark.parametrize("limit_poll", [False, True])
def test_partial_backfill_closes_rolling_window_gap_and_reuses_empty_slice(
    tmp_path: Path, limit_poll: bool
) -> None:
    class Limited(_CompleteHistoryClient):
        limited = True

        def request_export(self, time_from, time_to):
            if not limit_poll and len(self.requested_windows) == 2 and self.limited:
                self.limited = False
                raise Trading212RateLimitError("history/exports", 30)
            return super().request_export(time_from, time_to)

        def wait_for_export(self, report_id):
            if limit_poll and report_id == 23 and self.limited:
                self.limited = False
                raise Trading212RateLimitError("history/exports", 30)
            return super().wait_for_export(report_id)

        def download_export(self, download_link, destination):
            if "from_2025-08-08" in destination.name:
                destination.write_bytes(
                    next(destination.parent.glob("from_2025-08-07*.csv")).read_bytes()
                )
                return destination
            return super().download_export(download_link, destination)

    fake = Limited(_snapshot_payload())
    store = ManagedAccountStore("invest", data_root=tmp_path)
    service = Trading212BrokerSync(
        credentials_factory=lambda _: _credentials(),
        client_factory=lambda _credentials, _environment: fake,
        store_factory=lambda _: store,
    )
    request = BrokerSyncRequest(
        profile="invest",
        export_start=date(2025, 8, 7),
        export_end=date(2026, 8, 7),
        history_floor=date(2023, 8, 8),
    )
    with pytest.raises(Trading212RateLimitError):
        service.sync(request)
    assert not store.manifest_path.exists()
    result = service.sync(
        request.model_copy(
            update={
                "export_start": date(2025, 8, 8),
                "export_end": date(2026, 8, 8),
            }
        )
    )
    assert result.reconciliation.status == "verified"
    assert sorted(pair[0].date() for pair in fake.requested_windows[2:]) == [
        date(2023, 8, 8),
        date(2025, 8, 7),
        date(2025, 8, 8),
    ]
    assert not list(store.root.glob("pending_history_*.json"))
    assert not store.partial_history_path.exists()


def test_first_sync_keeps_cash_only_year_before_first_trade(tmp_path: Path) -> None:
    class CashHistoryClient(_CompleteHistoryClient):
        def download_export(self, download_link: str, destination: Path) -> Path:
            if len(self.requested_windows) == 2:
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_text(
                    "Action,Time (UTC),ID,Total,Currency (Total)\n"
                    "Deposit,2024-09-01 10:00:00,cash-before-trades,100,GBP\n"
                )
                return destination
            return super().download_export(download_link, destination)

    fake = CashHistoryClient(_snapshot_payload())
    service = Trading212BrokerSync(
        credentials_factory=lambda _: _credentials(),
        client_factory=lambda _credentials, _environment: fake,
        store_factory=lambda profile: ManagedAccountStore(profile, data_root=tmp_path),
    )
    result = service.sync(
        BrokerSyncRequest(
            profile="invest",
            export_start=date(2025, 8, 7),
            export_end=date(2026, 8, 7),
            history_floor=date(2020, 1, 1),
        )
    )
    assert result.reconciliation.status == "verified"
    assert len(fake.requested_windows) == 7
    assert inspect_export_csv(Path(result.export_path))["row_count"] == 2
    assert "cash-before-trades" in Path(result.export_path).read_text()


def test_broker_sync_backfills_yearly_exports_until_positions_reconcile(
    tmp_path: Path,
) -> None:
    fake = _BackfillClient(_snapshot_payload())
    service = Trading212BrokerSync(
        credentials_factory=lambda _: _credentials(),
        client_factory=lambda _credentials, _environment: fake,
        store_factory=lambda profile: ManagedAccountStore(profile, data_root=tmp_path),
    )

    result = service.sync(
        BrokerSyncRequest(
            profile="invest",
            export_start=date(2025, 8, 7),
            export_end=date(2026, 8, 7),
            history_floor=date(2024, 8, 8),
        )
    )

    assert result.reconciliation.status == "verified"
    assert len(fake.requested_windows) == 2
    assert Path(result.export_path).name.endswith("_consolidated.csv")
    assert Path(result.export_path).read_text(encoding="utf-8").count("Market buy") == 2
    manifest = json.loads((tmp_path / "invest" / "latest_export.json").read_text())
    assert manifest["report"]["time_from"].startswith("2024-08-08")
    assert manifest["report"]["component_report_ids"] == [21, 22]


def test_account_analytics_contract_preserves_explicit_gbp_fields(
    tmp_path: Path,
) -> None:
    snapshot_path = tmp_path / "snapshot.json"
    snapshot_path.write_text(
        json.dumps(_snapshot_payload(position_value="99.98")),
        encoding="utf-8",
    )

    metrics = metrics_from_snapshot_file("invest", snapshot_path)

    assert metrics.source == str(snapshot_path)
    assert metrics.total_value_gbp == Decimal("110.00")
    assert metrics.position_value_gbp == Decimal("99.98")
    assert metrics.positions[0].ticker == "AAA"
    assert metrics.positions[0].price_currency == "USD"


def test_account_analytics_accepts_normalized_broker_snapshot() -> None:
    normalized = snapshot_from_payload("invest", "live", _snapshot_payload())

    metrics = account_snapshot_metrics("invest", normalized)

    assert metrics.checks == {
        "positions_match_investments": True,
        "cash_plus_investments_matches_total": True,
    }


def test_typed_diluted_cost_preserves_negative_cost_semantics() -> None:
    metrics = calculate_diluted_cost(
        Campaign(
            ticker="AAA",
            name="Synthetic",
            start=pd.Timestamp("2026-01-01"),
            buy_settlement_cash=102,
            buy_fees=2,
            sell_settlement_cash=79,
            sell_fees=1,
            distributions=25,
        ),
        "2",
    )

    assert metrics.diluted_cost_gbp == Decimal("-2.00")
    assert metrics.diluted_cost_per_share_gbp == Decimal("-1.00")
    assert metrics.net_buy_cash_out_gbp == Decimal("102.00")
    assert metrics.recovered_cash_gbp == Decimal("104.00")


def test_performance_excludes_external_cash_from_twr() -> None:
    points = [
        PerformancePoint(as_of=datetime(2026, 1, 1, tzinfo=UTC), value=100),
        PerformancePoint(
            as_of=datetime(2026, 1, 2, tzinfo=UTC),
            value=165,
            external_flow=50,
        ),
        PerformancePoint(as_of=datetime(2026, 1, 3, tzinfo=UTC), value=181.5),
    ]

    metrics = calculate_performance(points, periods_per_year=2)

    assert metrics.twr == pytest.approx(0.21)
    assert metrics.max_drawdown == pytest.approx(0.0)


def test_performance_keeps_a_single_baseline_unavailable() -> None:
    metrics = calculate_performance(
        [PerformancePoint(as_of=datetime(2026, 1, 1, tzinfo=UTC), value=100)]
    )

    assert metrics.periods == 0
    assert metrics.twr is None
    assert metrics.max_drawdown is None
    assert metrics.current_drawdown is None


def test_performance_drawdown_and_information_ratio_use_matching_intervals() -> None:
    points = [
        PerformancePoint(as_of=datetime(2026, 1, 1, tzinfo=UTC), value=100),
        PerformancePoint(as_of=datetime(2026, 1, 2, tzinfo=UTC), value=110),
        PerformancePoint(as_of=datetime(2026, 1, 3, tzinfo=UTC), value=105),
    ]

    metrics = calculate_performance(
        points,
        periods_per_year=2,
        benchmark_returns=[0.05, 0.0],
    )

    assert metrics.max_drawdown == pytest.approx(-5 / 110)
    assert metrics.current_drawdown == pytest.approx(-5 / 110)
    assert metrics.information_ratio is not None
    with pytest.raises(ValueError, match="must match"):
        calculate_performance(points, benchmark_returns=[0.05])
