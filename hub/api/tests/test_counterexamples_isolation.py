"""Counterexamples for AUD-4.1 (per-account NAV isolation and cross-account alignment)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from trading_max.application.broker_stages import BrokerSyncStage
from trading_max.domain import ArtifactQuality
from trading_max_api.artifacts import ArtifactStore

from .counterexample_harness import (
    FULL_INVEST_COLUMNS,
    FakeSyncClient,
    KnownDefectFailure,
    api_client,
    assert_isolation_published_or_known_defect,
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
from .independent_money_ledger import (
    DailyValuation,
    aggregate_household_daily,
    replay_invest_or_isa_csv,
    verify_broker_snapshot_baseline,
)

_FAILURE_STATUS_TOKENS = (
    "fail",
    "error",
    "unavailable",
    "unverified",
    "retained",
    "stale",
    "nav_reconstruction_failed",
    "cannot",
    "unable",
    "no usable",
)


def _record_has_failure_and_cause(text: str, cause_tokens: Sequence[str]) -> bool:
    low = text.lower()
    return any(tok in low for tok in _FAILURE_STATUS_TOKENS) and any(
        tok in low for tok in cause_tokens
    )


def _assert_account_failure_attributed(
    dash: Mapping[str, Any],
    manifest: Any,
    job_log: str,
    *,
    account_code: str,
    profile: str,
    cause_tokens: Sequence[str],
) -> None:
    """Require failure evidence attributed to the failed account without scanning holdings."""
    acct_markers = (f"account {account_code.lower()}", profile.lower())

    isa_acct = next(
        (a for a in dash.get("accounts", []) if a.get("code") == account_code),
        None,
    )
    if isa_acct is not None:
        meta_parts = [
            str(isa_acct.get(k) or "")
            for k in (
                "status",
                "navStatus",
                "valuationStatus",
                "navQuality",
                "error",
                "errorCode",
                "failureReason",
                "warning",
                "warnings",
            )
            if isa_acct.get(k)
        ]
        if any(_record_has_failure_and_cause(part, cause_tokens) for part in meta_parts):
            return

    for container_key in ("accountStatuses", "accountErrors", "warnings", "errors"):
        entries = dash.get(container_key)
        items = (
            list(entries.values())
            if isinstance(entries, Mapping)
            else list(entries)
            if isinstance(entries, Sequence) and not isinstance(entries, str)
            else []
        )
        for item in items:
            text = str(item)
            low = text.lower()
            if any(m in low for m in acct_markers) and _record_has_failure_and_cause(
                text, cause_tokens
            ):
                return

    for ref in manifest.artifacts:
        ref_key = str(ref.key).lower()
        ref_is_account = profile.lower() in ref_key or f"_{account_code.lower()}" in ref_key
        for warning in ref.warnings:
            low = str(warning).lower()
            if (
                ref_is_account or any(m in low for m in acct_markers)
            ) and _record_has_failure_and_cause(warning, cause_tokens):
                return

    for line in job_log.splitlines():
        low = line.lower()
        if any(m in low for m in acct_markers) and _record_has_failure_and_cause(
            line, cause_tokens
        ):
            return

    raise AssertionError(
        f"no attributed failure reason for {profile} (account {account_code}) found in "
        f"account metadata, manifest warnings, or job log"
    )


def test_one_account_nav_failure_still_publishes_healthy_account(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    invest_day1_rows = [
        invest_row("Deposit", "2026-01-02 09:00:00", "100.00", rid="A-D1"),
        invest_row(
            "Market buy",
            "2026-01-03 10:00:00",
            "50.00",
            rid="A-B1",
            isin="US0000000001",
            ticker="AAA",
            shares="1",
            price="50.00",
            price_currency="GBP",
            exchange_rate="1",
        ),
    ]
    isa_good_rows = [
        invest_row("Deposit", "2026-01-02 09:00:00", "500.00", rid="B-D1"),
        invest_row(
            "Market buy",
            "2026-01-03 10:00:00",
            "100.00",
            rid="B-B1",
            isin="US0000000002",
            ticker="BBB",
            shares="1",
            price="100.00",
            price_currency="GBP",
            exchange_rate="1",
        ),
    ]

    day1_prices = {
        "isin:US0000000001": {
            date(2026, 1, 2): Decimal("50.00"),
            date(2026, 1, 5): Decimal("50.00"),
        },
        "isin:US0000000002": {
            date(2026, 1, 2): Decimal("100.00"),
            date(2026, 1, 5): Decimal("100.00"),
        },
    }
    as_of_day1 = datetime(2026, 1, 5, 20, 0, tzinfo=UTC)
    expected_isa_day1 = replay_invest_or_isa_csv(
        [format_csv(FULL_INVEST_COLUMNS, isa_good_rows)],
        as_of=as_of_day1,
        prices_native=day1_prices,
        price_currencies={"isin:US0000000002": "GBP"},
    )

    clients = {
        "invest": FakeSyncClient(
            columns=FULL_INVEST_COLUMNS,
            rows=invest_day1_rows,
            snapshot_payload=snapshot_payload(
                fetched_at_utc="2026-01-05T20:00:00Z",
                cash_gbp="50.00",
                investments_gbp="50.00",
                positions=[
                    {
                        "ticker": "AAA",
                        "name": "Alpha Corp",
                        "isin": "US0000000001",
                        "quantity": "1",
                        "current_price": "50.00",
                        "average_price": "50.00",
                        "current_value_gbp": "50.00",
                        "total_cost_gbp": "50.00",
                        "price_currency": "GBP",
                    }
                ],
            ),
        ),
        "isa": FakeSyncClient(
            columns=FULL_INVEST_COLUMNS,
            rows=isa_good_rows,
            snapshot_payload=snapshot_payload(
                account_id=102,
                fetched_at_utc="2026-01-05T20:00:00Z",
                cash_gbp="400.00",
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
        ),
    }
    price_series_map: dict[str, dict[date, Decimal]] = {
        "GBPUSD=X": bdate_series("2025-12-15", "2026-01-08", "1.25"),
        "AAA.L": {
            date(2026, 1, 2): Decimal("50.00"),
            date(2026, 1, 5): Decimal("50.00"),
            date(2026, 1, 6): Decimal("70.00"),
            date(2026, 1, 7): Decimal("70.00"),
        },
        "BBB.L": {
            date(2026, 1, 2): Decimal("100.00"),
            date(2026, 1, 5): Decimal("100.00"),
            date(2026, 1, 6): Decimal("100.00"),
            date(2026, 1, 7): Decimal("100.00"),
        },
    }
    history_loader = history_loader_from_maps(price_series_map)
    store, manager = wire_offline_runtime(
        tmp_path,
        monkeypatch,
        history_loader=history_loader,
        clients=clients,
        sync_window=(date(2026, 1, 1), date(2026, 1, 5)),
        history_floor="2026-01-01",
    )
    try:
        first = run_job_via_sqlite(manager)
        assert first.status.value == "succeeded", first.error
        manifest_day1 = store.latest_manifest()
        assert manifest_day1 is not None

        monkeypatch.setattr(
            BrokerSyncStage,
            "_window",
            staticmethod(lambda **_kw: (date(2026, 1, 1), date(2026, 1, 6))),
        )
        as_of_day2 = datetime(2026, 1, 6, 20, 0, tzinfo=UTC)
        invest_day2_rows = [
            *invest_day1_rows,
            invest_row("Deposit", "2026-01-06 09:00:00", "30.00", rid="A-D2"),
        ]
        day2_prices = {
            "isin:US0000000001": price_series_map["AAA.L"],
            "isin:US0000000002": price_series_map["BBB.L"],
        }
        expected_invest_day2 = replay_invest_or_isa_csv(
            [format_csv(FULL_INVEST_COLUMNS, invest_day2_rows)],
            as_of=as_of_day2,
            prices_native=day2_prices,
            price_currencies={"isin:US0000000001": "GBP"},
        )
        expected_day2_combined = aggregate_household_daily(
            invest_rows=expected_invest_day2.daily,
            isa_rows=expected_isa_day1.daily,
            expected_accounts=("invest", "isa"),
        )
        isa_bad_rows = [
            *isa_good_rows,
            invest_row("Deposit", "2026-01-06 09:00:00", "40.00", rid="B-D2"),
            invest_row(
                "Market buy",
                "2026-01-06 10:00:00",
                "100.00",
                rid="B-Z1",
                isin="US0000000099",
                ticker="ZZZ",
                shares="1",
                price="100.00",
                price_currency="GBP",
                exchange_rate="1",
            ),
        ]
        clients["invest"] = FakeSyncClient(
            columns=FULL_INVEST_COLUMNS,
            rows=invest_day2_rows,
            snapshot_payload=snapshot_payload(
                fetched_at_utc="2026-01-06T20:00:00Z",
                cash_gbp="80.00",
                investments_gbp="70.00",
                positions=[
                    {
                        "ticker": "AAA",
                        "name": "Alpha Corp",
                        "isin": "US0000000001",
                        "quantity": "1",
                        "current_price": "70.00",
                        "average_price": "50.00",
                        "current_value_gbp": "70.00",
                        "total_cost_gbp": "50.00",
                        "price_currency": "GBP",
                    }
                ],
            ),
        )
        clients["isa"] = FakeSyncClient(
            columns=FULL_INVEST_COLUMNS,
            rows=isa_bad_rows,
            snapshot_payload=snapshot_payload(
                account_id=102,
                fetched_at_utc="2026-01-06T20:00:00Z",
                cash_gbp="340.00",
                investments_gbp="200.00",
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
                        "ticker": "ZZZ",
                        "name": "Unpriced Corp",
                        "isin": "US0000000099",
                        "quantity": "1",
                        "current_price": "100.00",
                        "average_price": "100.00",
                        "current_value_gbp": "100.00",
                        "total_cost_gbp": "100.00",
                        "price_currency": "GBP",
                    },
                ],
            ),
        )
        second = run_job_via_sqlite(manager)
        assert_stage_succeeded(second, "broker.sync")
        assert_stage_succeeded(second, "portfolio.lookthrough")
        manifest_day2 = assert_isolation_published_or_known_defect(
            second,
            store,
            defect_id="AUD-4.1",
            previous_run_id=manifest_day1.run_id,
            expected_stage_errors={
                "accounts.nav": ("account b:", "zzz:", "no usable market history")
            },
        )

        isa_nav_rows = read_published_nav_rows(store, "B")
        with api_client(tmp_path) as api:
            legacy = api.get("/v1/dashboard").json()
            assert {
                account["asOf"][:10] for account in legacy["accounts"] if account["isInvestable"]
            } == {"2026-01-05"}
            assert all(row["allocationPct"] is not None for row in legacy["holdings"])
            dash2 = api.get("/v2/dashboard/lens/overview?detail=summary").json()
            assert dash2["runId"] == manifest_day2.run_id
            assert all("allocationPct" not in row for row in dash2["holdings"])
            hist_a = api.get("/v1/dashboard/history?range=ALL&scope=invest").json()
            hist_b = api.get("/v1/dashboard/history?range=ALL&scope=isa").json()
            hist_total = api.get("/v1/dashboard/history?range=ALL&scope=total").json()
            job_log_day2 = api.get(f"/v1/jobs/{second.job_id}/log").text

        with expect_defect("AUD-4.1"):
            invest_acct = next(a for a in dash2["accounts"] if a["code"] == "A")
            isa_acct = next(a for a in dash2["accounts"] if a["code"] == "B")
            assert expected_invest_day2.nav_gbp is not None
            assert expected_invest_day2.external_flow_gbp is not None
            assert expected_isa_day1.nav_gbp is not None
            assert expected_isa_day1.external_flow_gbp is not None

            assert invest_acct["asOf"].startswith("2026-01-06")
            assert close_decimal(invest_acct["totalValueGbp"], expected_invest_day2.nav_gbp)
            assert close_decimal(
                invest_acct["netExternalFlowsGbp"], expected_invest_day2.external_flow_gbp
            )
            assert hist_a["nav"][-1]["date"] == "2026-01-06"
            assert close_decimal(hist_a["nav"][-1]["invest"], expected_invest_day2.nav_gbp)
            assert close_decimal(
                hist_a["nav"][-1]["investNetContributionsGbp"],
                expected_invest_day2.external_flow_gbp,
            )

            assert isa_nav_rows[-1]["Date"] == "2026-01-05"
            assert isa_acct["asOf"].startswith("2026-01-05")
            assert hist_b["nav"][-1]["date"] == "2026-01-05"
            assert close_decimal(isa_nav_rows[-1]["SyntheticNAVGBP"], expected_isa_day1.nav_gbp)
            assert close_decimal(isa_acct["totalValueGbp"], expected_isa_day1.nav_gbp)
            assert close_decimal(
                isa_acct["netExternalFlowsGbp"], expected_isa_day1.external_flow_gbp
            )
            isa_jan5 = next(p for p in hist_b["nav"] if p["date"] == "2026-01-05")
            assert close_decimal(isa_jan5["isa"], expected_isa_day1.nav_gbp)

            jan5_tot = next(p for p in hist_total["nav"] if p["date"] == "2026-01-05")
            jan6_tot = hist_total["nav"][-1]
            exp_jan5 = next(r for r in expected_day2_combined if r.date == date(2026, 1, 5))
            exp_jan6 = expected_day2_combined[-1]
            assert exp_jan5.total is not None and exp_jan5.total_net_contributions is not None
            assert jan5_tot["flowStatus"] == "daily_official"
            assert close_decimal(jan5_tot["total"], exp_jan5.total)
            assert close_decimal(
                jan5_tot["totalNetContributionsGbp"], exp_jan5.total_net_contributions
            )

            assert jan6_tot["date"] == "2026-01-06"
            assert jan6_tot["flowStatus"] != "daily_official"
            assert jan6_tot.get("totalTwr") is None
            assert jan6_tot.get("total") is None or close_decimal(
                jan6_tot.get("total"), exp_jan6.total
            )
            assert jan6_tot.get("totalNetContributionsGbp") is None or close_decimal(
                jan6_tot.get("totalNetContributionsGbp"), exp_jan6.total_net_contributions
            )

            _assert_account_failure_attributed(
                dash2,
                manifest_day2,
                job_log_day2,
                account_code="B",
                profile="isa",
                cause_tokens=(
                    "zzz",
                    "no usable market history",
                    "market history",
                    "missing",
                    "unpriced",
                ),
            )

        monkeypatch.setattr(
            BrokerSyncStage,
            "_window",
            staticmethod(lambda **_kw: (date(2026, 1, 1), date(2026, 1, 7))),
        )
        price_series_map["ZZZ.L"] = {
            date(2026, 1, 6): Decimal("110.00"),
            date(2026, 1, 7): Decimal("110.00"),
        }
        as_of_day3 = datetime(2026, 1, 7, 20, 0, tzinfo=UTC)
        day3_prices = {
            "isin:US0000000001": price_series_map["AAA.L"],
            "isin:US0000000002": price_series_map["BBB.L"],
            "isin:US0000000099": price_series_map["ZZZ.L"],
        }
        expected_invest_day3 = replay_invest_or_isa_csv(
            [format_csv(FULL_INVEST_COLUMNS, invest_day2_rows)],
            as_of=as_of_day3,
            prices_native=day3_prices,
            price_currencies={"isin:US0000000001": "GBP"},
        )
        expected_isa_day3 = replay_invest_or_isa_csv(
            [format_csv(FULL_INVEST_COLUMNS, isa_bad_rows)],
            as_of=as_of_day3,
            prices_native=day3_prices,
            price_currencies={"isin:US0000000002": "GBP", "isin:US0000000099": "GBP"},
        )
        expected_day3_combined = aggregate_household_daily(
            invest_rows=expected_invest_day3.daily,
            isa_rows=expected_isa_day3.daily,
            expected_accounts=("invest", "isa"),
        )
        clients["invest"]._snapshot = snapshot_payload(
            fetched_at_utc="2026-01-07T20:00:00Z",
            cash_gbp="80.00",
            investments_gbp="70.00",
            positions=[
                {
                    "ticker": "AAA",
                    "name": "Alpha Corp",
                    "isin": "US0000000001",
                    "quantity": "1",
                    "current_price": "70.00",
                    "average_price": "50.00",
                    "current_value_gbp": "70.00",
                    "total_cost_gbp": "50.00",
                    "price_currency": "GBP",
                }
            ],
        )
        clients["isa"]._snapshot = snapshot_payload(
            account_id=102,
            fetched_at_utc="2026-01-07T20:00:00Z",
            cash_gbp="340.00",
            investments_gbp="210.00",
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
                    "ticker": "ZZZ",
                    "name": "Unpriced Corp",
                    "isin": "US0000000099",
                    "quantity": "1",
                    "current_price": "110.00",
                    "average_price": "100.00",
                    "current_value_gbp": "110.00",
                    "total_cost_gbp": "100.00",
                    "price_currency": "GBP",
                },
            ],
        )
        third = run_job_via_sqlite(manager)
    finally:
        manager.close()

    assert third.status.value == "succeeded", third.error
    with api_client(tmp_path) as api:
        dash3 = api.get("/v2/dashboard/lens/overview?detail=summary").json()
        assert dash3["runId"] == third.snapshot_run_id
        assert (
            dash3["holdings"] == api.get("/v1/dashboard/lens/holdings-positions").json()["holdings"]
        )
        assert all(row["allocationPct"] is not None for row in dash3["holdings"])
        hist3_total = api.get("/v1/dashboard/history?range=ALL&scope=total").json()

    with expect_defect("AUD-4.1"):
        isa_acct3 = next(a for a in dash3["accounts"] if a["code"] == "B")
        assert expected_isa_day3.nav_gbp is not None
        assert expected_isa_day3.external_flow_gbp is not None
        assert isa_acct3["asOf"].startswith("2026-01-07")
        assert close_decimal(isa_acct3["totalValueGbp"], expected_isa_day3.nav_gbp)
        assert close_decimal(isa_acct3["netExternalFlowsGbp"], expected_isa_day3.external_flow_gbp)
        jan7_tot = hist3_total["nav"][-1]
        exp_jan7 = expected_day3_combined[-1]
        assert exp_jan7.aligned is True
        assert exp_jan7.total is not None and exp_jan7.total_net_contributions is not None
        assert jan7_tot["date"] == "2026-01-07"
        assert jan7_tot["flowStatus"] == "daily_official"
        assert close_decimal(jan7_tot["total"], exp_jan7.total)
        assert close_decimal(jan7_tot["totalNetContributionsGbp"], exp_jan7.total_net_contributions)


def test_one_account_first_sync_failure_still_publishes_healthy_account(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """First-sync failure where ISA snapshot observation (Jan 5) is unaligned with Invest (Jan 7)."""
    invest_rows = [
        invest_row("Deposit", "2026-01-06 09:00:00", "100.00", rid="A-D1"),
        invest_row(
            "Market buy",
            "2026-01-06 10:00:00",
            "50.00",
            rid="A-B1",
            isin="US0000000001",
            ticker="AAA",
            shares="1",
            price="50.00",
            price_currency="GBP",
            exchange_rate="1",
        ),
    ]
    isa_bad_rows = [
        invest_row("Deposit", "2026-01-02 09:00:00", "500.00", rid="B-D1"),
        invest_row(
            "Market buy",
            "2026-01-05 10:00:00",
            "100.00",
            rid="B-Z1",
            isin="US0000000099",
            ticker="ZZZ",
            shares="1",
            price="100.00",
            price_currency="GBP",
            exchange_rate="1",
        ),
    ]
    as_of = datetime(2026, 1, 7, 20, 0, tzinfo=UTC)
    isa_observed_at = datetime(2026, 1, 5, 20, 0, tzinfo=UTC)
    prices = {
        "isin:US0000000001": {
            date(2026, 1, 6): Decimal("50.00"),
            date(2026, 1, 7): Decimal("70.00"),
        }
    }
    expected_invest = replay_invest_or_isa_csv(
        [format_csv(FULL_INVEST_COLUMNS, invest_rows)],
        as_of=as_of,
        prices_native=prices,
        price_currencies={"isin:US0000000001": "GBP"},
    )
    expected_combined = aggregate_household_daily(
        invest_rows=expected_invest.daily,
        isa_rows=[],
        expected_accounts=("invest", "isa"),
    )
    expected_combined_with_unaligned_baseline = aggregate_household_daily(
        invest_rows=expected_invest.daily,
        isa_rows=[
            DailyValuation(
                date=date(2026, 1, 5),
                cash_gbp=Decimal("400.00"),
                market_value_gbp=Decimal("100.00"),
                nav_gbp=Decimal("500.00"),
                external_flow_gbp=None,
                weighted_external_flow_gbp=None,
                daily_return=None,
                twr_wealth=None,
                performance_eligible=False,
            )
        ],
        expected_accounts=("invest", "isa"),
    )
    assert expected_combined[-1].aligned is False
    assert expected_combined[-1].total is None
    assert expected_combined[-1].total_net_contributions is None
    assert expected_combined_with_unaligned_baseline[-1].aligned is False
    assert expected_combined_with_unaligned_baseline[-1].total is None
    assert expected_combined_with_unaligned_baseline[-1].total_net_contributions is None

    clients = {
        "invest": FakeSyncClient(
            columns=FULL_INVEST_COLUMNS,
            rows=invest_rows,
            snapshot_payload=snapshot_payload(
                fetched_at_utc="2026-01-07T20:00:00Z",
                cash_gbp="50.00",
                investments_gbp="70.00",
                positions=[
                    {
                        "ticker": "AAA",
                        "name": "Alpha Corp",
                        "isin": "US0000000001",
                        "quantity": "1",
                        "current_price": "70.00",
                        "average_price": "50.00",
                        "current_value_gbp": "70.00",
                        "total_cost_gbp": "50.00",
                        "price_currency": "GBP",
                    }
                ],
            ),
        ),
        "isa": FakeSyncClient(
            columns=FULL_INVEST_COLUMNS,
            rows=isa_bad_rows,
            snapshot_payload=snapshot_payload(
                account_id=102,
                fetched_at_utc="2026-01-05T20:00:00Z",
                cash_gbp="400.00",
                investments_gbp="100.00",
                positions=[
                    {
                        "ticker": "ZZZ",
                        "name": "Unpriced Corp",
                        "isin": "US0000000099",
                        "quantity": "1",
                        "current_price": "100.00",
                        "average_price": "100.00",
                        "current_value_gbp": "100.00",
                        "total_cost_gbp": "100.00",
                        "price_currency": "GBP",
                    }
                ],
            ),
        ),
    }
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
        clients=clients,
        sync_window=(date(2026, 1, 1), date(2026, 1, 7)),
        history_floor="2026-01-01",
    )
    try:
        completed = run_job_via_sqlite(manager)
        domain_job = manager.queue.get(completed.job_id)
    finally:
        manager.close()

    assert_stage_succeeded(completed, "broker.sync")
    assert_stage_succeeded(completed, "accounts.snapshot")
    assert_stage_succeeded(completed, "portfolio.lookthrough")

    snap_stage = next(s for s in domain_job.stages if s.name == "accounts.snapshot")
    snap_by_key = {
        store.immutable_artifacts.get_ref(aid).key: store.immutable_artifacts.get_json(aid).payload
        for aid in snap_stage.artifact_ids
    }
    assert (
        datetime.fromisoformat(
            snap_by_key["account/invest.json"]["fetched_at"].replace("Z", "+00:00")
        )
        == as_of
    )
    assert (
        datetime.fromisoformat(snap_by_key["account/isa.json"]["fetched_at"].replace("Z", "+00:00"))
        == isa_observed_at
    )

    manifest = assert_isolation_published_or_known_defect(
        completed,
        store,
        defect_id="AUD-4.1",
        previous_run_id=None,
        expected_stage_errors={"accounts.nav": ("account b:", "zzz:", "no usable market history")},
    )

    with api_client(tmp_path) as api:
        dash_resp = api.get("/v1/dashboard")
        assert dash_resp.status_code == 200, dash_resp.text
        dash = dash_resp.json()
        hist_total_resp = api.get("/v1/dashboard/history?range=ALL&scope=total")
        assert hist_total_resp.status_code == 200, hist_total_resp.text
        hist_total = hist_total_resp.json()
        job_log = api.get(f"/v1/jobs/{completed.job_id}/log").text

    with expect_defect("AUD-4.1"):
        invest_acct = next(a for a in dash["accounts"] if a["code"] == "A")
        assert expected_invest.cash_gbp is not None
        assert expected_invest.nav_gbp is not None
        assert expected_invest.external_flow_gbp is not None
        assert expected_invest.twr is not None
        assert invest_acct["asOf"].startswith("2026-01-07")
        assert close_decimal(invest_acct["cashGbp"], expected_invest.cash_gbp)
        assert close_decimal(invest_acct["totalValueGbp"], expected_invest.nav_gbp)
        assert close_decimal(invest_acct["netExternalFlowsGbp"], expected_invest.external_flow_gbp)
        assert close_decimal(invest_acct["twr"], expected_invest.twr, tol=Decimal("1e-9"))

        isa_acct = next((a for a in dash["accounts"] if a["code"] == "B"), None)
        if isa_acct is not None and isa_acct.get("totalValueGbp") is not None:
            assert (
                datetime.fromisoformat(isa_acct["asOf"].replace("Z", "+00:00")) == isa_observed_at
            )

        latest_tot = hist_total["nav"][-1]
        assert latest_tot["date"] == "2026-01-07"
        assert latest_tot["flowStatus"] != "daily_official"
        assert latest_tot.get("totalTwr") is None
        assert (
            latest_tot.get("totalNetContributionsGbp")
            is expected_combined[-1].total_net_contributions
        )
        assert latest_tot.get("total") is expected_combined[-1].total

        _assert_account_failure_attributed(
            dash,
            manifest,
            job_log,
            account_code="B",
            profile="isa",
            cause_tokens=(
                "zzz",
                "no usable market history",
                "market history",
                "missing",
                "unpriced",
            ),
        )


def test_one_account_first_sync_nav_failure_verified_broker_baseline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """First-sync NAV failure where ISA has an independently verified same-timestamp snapshot."""
    invest_rows = [
        invest_row("Deposit", "2026-01-02 09:00:00", "100.00", rid="A-D1"),
        invest_row(
            "Market buy",
            "2026-01-05 10:00:00",
            "50.00",
            rid="A-B1",
            isin="US0000000001",
            ticker="AAA",
            shares="1",
            price="50.00",
            price_currency="GBP",
            exchange_rate="1",
        ),
    ]
    isa_bad_rows = [
        invest_row("Deposit", "2026-01-02 09:00:00", "500.00", rid="B-D1"),
        invest_row(
            "Market buy",
            "2026-01-05 10:00:00",
            "100.00",
            rid="B-Z1",
            isin="US0000000099",
            ticker="ZZZ",
            shares="1",
            price="100.00",
            price_currency="GBP",
            exchange_rate="1",
        ),
    ]
    as_of = datetime(2026, 1, 6, 20, 0, tzinfo=UTC)
    prices = {
        "isin:US0000000001": {
            date(2026, 1, 2): Decimal("50.00"),
            date(2026, 1, 5): Decimal("50.00"),
            date(2026, 1, 6): Decimal("70.00"),
        }
    }
    expected_invest = replay_invest_or_isa_csv(
        [format_csv(FULL_INVEST_COLUMNS, invest_rows)],
        as_of=as_of,
        prices_native=prices,
        price_currencies={"isin:US0000000001": "GBP"},
    )
    isa_snap_payload = snapshot_payload(
        account_id=102,
        fetched_at_utc="2026-01-06T20:00:00Z",
        cash_gbp="400.00",
        investments_gbp="100.00",
        positions=[
            {
                "ticker": "ZZZ",
                "name": "Unpriced Corp",
                "isin": "US0000000099",
                "quantity": "1",
                "current_price": "100.00",
                "average_price": "100.00",
                "current_value_gbp": "100.00",
                "total_cost_gbp": "100.00",
                "price_currency": "GBP",
            }
        ],
    )
    isa_baseline = verify_broker_snapshot_baseline(isa_snap_payload)
    expected_combined = aggregate_household_daily(
        invest_rows=expected_invest.daily,
        isa_rows=[
            DailyValuation(
                date=isa_baseline.fetched_at.date(),
                cash_gbp=isa_baseline.cash_gbp,
                market_value_gbp=isa_baseline.investments_gbp,
                nav_gbp=isa_baseline.total_gbp,
                external_flow_gbp=None,
                weighted_external_flow_gbp=None,
                daily_return=None,
                twr_wealth=None,
                performance_eligible=False,
            )
        ],
        expected_accounts=("invest", "isa"),
    )
    assert expected_combined[-1].aligned is True
    assert expected_combined[-1].total == Decimal("620.00")
    assert expected_combined[-1].total_net_contributions is None
    assert expected_combined[-1].flow_status == "unverified"

    clients = {
        "invest": FakeSyncClient(
            columns=FULL_INVEST_COLUMNS,
            rows=invest_rows,
            snapshot_payload=snapshot_payload(
                fetched_at_utc="2026-01-06T20:00:00Z",
                cash_gbp="50.00",
                investments_gbp="70.00",
                positions=[
                    {
                        "ticker": "AAA",
                        "name": "Alpha Corp",
                        "isin": "US0000000001",
                        "quantity": "1",
                        "current_price": "70.00",
                        "average_price": "50.00",
                        "current_value_gbp": "70.00",
                        "total_cost_gbp": "50.00",
                        "price_currency": "GBP",
                    }
                ],
            ),
        ),
        "isa": FakeSyncClient(
            columns=FULL_INVEST_COLUMNS,
            rows=isa_bad_rows,
            snapshot_payload=isa_snap_payload,
        ),
    }
    history_loader = history_loader_from_maps(
        {
            "GBPUSD=X": bdate_series("2025-12-15", "2026-01-07", "1.25"),
            "AAA.L": prices["isin:US0000000001"],
        }
    )
    store, manager = wire_offline_runtime(
        tmp_path,
        monkeypatch,
        history_loader=history_loader,
        clients=clients,
        sync_window=(date(2026, 1, 1), date(2026, 1, 6)),
        history_floor="2026-01-01",
    )
    try:
        completed = run_job_via_sqlite(manager)
    finally:
        manager.close()

    assert_stage_succeeded(completed, "broker.sync")
    assert_stage_succeeded(completed, "accounts.snapshot")
    assert_stage_succeeded(completed, "portfolio.lookthrough")
    manifest = assert_isolation_published_or_known_defect(
        completed,
        store,
        defect_id="AUD-4.1",
        previous_run_id=None,
        expected_stage_errors={"accounts.nav": ("account b:", "zzz:", "no usable market history")},
    )

    with api_client(tmp_path) as api:
        dash_resp = api.get("/v1/dashboard")
        assert dash_resp.status_code == 200, dash_resp.text
        dash = dash_resp.json()
        hist_total_resp = api.get("/v1/dashboard/history?range=ALL&scope=total")
        assert hist_total_resp.status_code == 200, hist_total_resp.text
        hist_total = hist_total_resp.json()
        job_log = api.get(f"/v1/jobs/{completed.job_id}/log").text

    with expect_defect("AUD-4.1"):
        invest_acct = next(a for a in dash["accounts"] if a["code"] == "A")
        assert expected_invest.cash_gbp is not None
        assert expected_invest.nav_gbp is not None
        assert expected_invest.external_flow_gbp is not None
        assert expected_invest.twr is not None
        assert datetime.fromisoformat(invest_acct["asOf"].replace("Z", "+00:00")) == (
            isa_baseline.fetched_at
        )
        assert close_decimal(invest_acct["cashGbp"], expected_invest.cash_gbp)
        assert close_decimal(invest_acct["totalValueGbp"], expected_invest.nav_gbp)
        assert close_decimal(invest_acct["netExternalFlowsGbp"], expected_invest.external_flow_gbp)
        assert close_decimal(invest_acct["twr"], expected_invest.twr, tol=Decimal("1e-9"))

        isa_acct = next((a for a in dash["accounts"] if a["code"] == "B"), None)
        assert isa_acct is not None and isa_acct.get("totalValueGbp") is not None
        assert datetime.fromisoformat(isa_acct["asOf"].replace("Z", "+00:00")) == (
            isa_baseline.fetched_at
        )
        assert close_decimal(isa_acct["totalValueGbp"], isa_baseline.total_gbp)
        assert isa_acct["twr"] is None
        assert isa_acct.get("netExternalFlowsGbp") is None

        isa_nav_rows = read_published_nav_rows(store, "B")
        assert isa_nav_rows[-1]["Date"] == "2026-01-06"
        assert close_decimal(isa_nav_rows[-1]["SyntheticNAVGBP"], isa_baseline.total_gbp)
        assert isa_nav_rows[-1]["ValuationSource"] == "broker_native"
        assert (
            datetime.fromisoformat(isa_nav_rows[-1]["ObservedAt"].replace("Z", "+00:00"))
            == isa_baseline.fetched_at
        )
        assert isa_nav_rows[-1]["PerformanceStatus"] != "eligible"
        assert isa_nav_rows[-1]["DailyReturn"] == ""

        latest_tot = hist_total["nav"][-1]
        assert latest_tot["date"] == "2026-01-06"
        assert latest_tot["flowStatus"] != "daily_official"
        assert (
            latest_tot.get("totalNetContributionsGbp")
            is expected_combined[-1].total_net_contributions
        )
        assert latest_tot.get("totalTwr") is None
        assert expected_combined[-1].total is not None
        assert close_decimal(latest_tot.get("total"), expected_combined[-1].total)

        _assert_account_failure_attributed(
            dash,
            manifest,
            job_log,
            account_code="B",
            profile="isa",
            cause_tokens=(
                "zzz",
                "no usable market history",
                "market history",
                "missing",
                "unpriced",
            ),
        )


def test_stale_isa_does_not_corrupt_combined_nav_or_net_contributions(
    tmp_path: Path,
) -> None:
    """API projection test verifying scope=total flags stale ISA mismatch & unverified flows."""
    invest_csv_text = format_csv(
        FULL_INVEST_COLUMNS,
        [
            invest_row("Deposit", "2026-11-02 09:00:00", "1000.00", rid="A-D1"),
            invest_row("Withdrawal", "2026-11-03 09:00:00", "-200.00", rid="A-W1"),
        ],
    )
    isa_csv_text = format_csv(
        FULL_INVEST_COLUMNS,
        [invest_row("Deposit", "2026-11-02 09:00:00", "500.00", rid="B-D1")],
    )
    invest_exp = replay_invest_or_isa_csv(
        [invest_csv_text], as_of=datetime(2026, 11, 3, 20, 0, tzinfo=UTC)
    )
    isa_exp = replay_invest_or_isa_csv(
        [isa_csv_text], as_of=datetime(2026, 11, 2, 20, 0, tzinfo=UTC)
    )
    expected_combined = aggregate_household_daily(
        invest_rows=invest_exp.daily,
        isa_rows=isa_exp.daily,
        expected_accounts=("invest", "isa"),
    )

    store = ArtifactStore(tmp_path)
    nav_header = (
        "Date,SyntheticNAVGBP,CashGBP,MarketValueGBP,ExternalFlowGBP,"
        "WeightedExternalFlowGBP,DailyReturn,TWRWealth,Drawdown,ValuationSource,PerformanceStatus\n"
    )
    nav_a = (
        nav_header
        + "2026-11-02,1000.00,1000.00,0.00,1000.00,1000.00,,1.0,0.0,reconstructed,eligible\n"
        + "2026-11-03,800.00,800.00,0.00,-200.00,-200.00,0.0,1.0,0.0,broker_native,eligible\n"
    ).encode("utf-8")
    nav_b = (
        nav_header + "2026-11-02,500.00,500.00,0.00,500.00,500.00,,1.0,0.0,reconstructed,eligible\n"
    ).encode("utf-8")
    refs = [
        store.immutable_artifacts.put_bytes(
            key="account/nav/daily_nav_a.csv",
            content=nav_a,
            kind="nav_series",
            media_type="text/csv",
            producer_version="nav-v7",
        ).ref,
        store.immutable_artifacts.put_bytes(
            key="account/nav/daily_nav_b.csv",
            content=nav_b,
            kind="nav_series",
            media_type="text/csv",
            producer_version="nav-v7",
        ).ref,
        store.immutable_artifacts.put_json(
            key="account/broker_snapshot_metrics.json",
            payload={
                "schema_version": 1,
                "generated_at_utc": "2026-11-03T20:00:00Z",
                "accounts": {
                    "A": {
                        "profile": "invest",
                        "fetched_at": "2026-11-03T20:00:00Z",
                        "total_value_gbp": "800.00",
                        "cash_gbp": "800.00",
                        "investments_value_gbp": "0.00",
                        "positions": [],
                    },
                    "B": {
                        "profile": "isa",
                        "fetched_at": "2026-11-02T20:00:00Z",
                        "total_value_gbp": "500.00",
                        "cash_gbp": "500.00",
                        "investments_value_gbp": "0.00",
                        "positions": [],
                    },
                },
            },
            kind="account",
            producer_version="accounts-v4",
            quality=ArtifactQuality(status="verified"),
        ).ref,
        store.immutable_artifacts.put_json(
            key="account/synthetic_nav_metrics.json",
            payload={
                "A": {"net_external_flows_gbp": 800.0, "twr_total_return": 0.0},
                "B": {"net_external_flows_gbp": 500.0, "twr_total_return": 0.0},
            },
            kind="performance",
            producer_version="performance-v4",
        ).ref,
        store.immutable_artifacts.put_json(
            key="account/policy_metrics.json",
            payload={"schema_version": 2, "accounts": {}, "a_campaign": {}, "b_policy": []},
            kind="account_policy",
            producer_version="policy-v3",
        ).ref,
    ]
    store.immutable_snapshots.publish(scope="accounts", source="fixture", artifacts=refs)

    with api_client(tmp_path) as api:
        hist = api.get("/v1/dashboard/history?range=ALL&scope=total")
        assert hist.status_code == 200, hist.text
        nav = hist.json()["nav"]
        nov3_row = nav[-1]
        expected_nov3 = expected_combined[-1]
        assert nov3_row["date"] == expected_nov3.date.isoformat()

    with expect_defect("AUD-4.1"):
        assert expected_nov3.aligned is False
        assert expected_nov3.total is not None
        assert expected_nov3.total_net_contributions is not None
        assert nov3_row["flowStatus"] != "daily_official"
        assert nov3_row.get("totalTwr") is None
        assert nov3_row.get("total") is None or close_decimal(
            nov3_row.get("total"), expected_nov3.total
        )
        assert nov3_row.get("totalNetContributionsGbp") is None or close_decimal(
            nov3_row.get("totalNetContributionsGbp"), expected_nov3.total_net_contributions
        )


def test_isolation_guard_allows_published_new_error_and_rejects_unrelated_failures(
    tmp_path: Path,
) -> None:
    """Published isolated jobs need not repeat legacy error text; unrelated failures fail loudly."""

    @dataclass(frozen=True)
    class _Stage:
        name: str
        status: str
        error: str | None = None

    @dataclass(frozen=True)
    class _Job:
        status: Any
        stages: Sequence[_Stage]
        error: str | None = None

    @dataclass(frozen=True)
    class _Status:
        value: str

    store = ArtifactStore(tmp_path)
    nav_ref = store.immutable_artifacts.put_bytes(
        key="account/nav/daily_nav_a.csv",
        content=b"Date,SyntheticNAVGBP\n2026-01-06,120.00\n",
        kind="nav_series",
        media_type="text/csv",
        producer_version="nav-v7",
    ).ref
    published = store.immutable_snapshots.publish(
        scope="accounts", source="fixture", artifacts=[nav_ref]
    )

    isolated_job = _Job(
        status=_Status("succeeded"),
        stages=[
            _Stage("accounts.nav", "failed", "ISA: market history unavailable for ZZZ"),
            _Stage("snapshot.publish", "succeeded"),
        ],
    )
    manifest = assert_isolation_published_or_known_defect(
        isolated_job,
        store,
        defect_id="AUD-4.1",
        previous_run_id=None,
        expected_stage_errors={"accounts.nav": ("account b:", "zzz:", "no usable market history")},
    )
    assert manifest.run_id == published.manifest.run_id

    unrelated_published = _Job(
        status=_Status("failed"),
        stages=[
            _Stage("accounts.policy", "failed", "I/O timeout"),
            _Stage("snapshot.publish", "succeeded"),
        ],
        error="accounts.policy failed",
    )
    with pytest.raises(AssertionError) as exc_info:
        assert_isolation_published_or_known_defect(
            unrelated_published,
            store,
            defect_id="AUD-4.1",
            previous_run_id=None,
            expected_stage_errors={
                "accounts.nav": ("account b:", "zzz:", "no usable market history")
            },
        )
    assert not isinstance(exc_info.value, KnownDefectFailure)

    unrelated_unpublished = _Job(
        status=_Status("failed"),
        stages=[_Stage("accounts.nav", "failed", "disk I/O error")],
        error="disk I/O error",
    )
    with pytest.raises(AssertionError) as exc_info2:
        assert_isolation_published_or_known_defect(
            unrelated_unpublished,
            store,
            defect_id="AUD-4.1",
            previous_run_id=published.manifest.run_id,
            expected_stage_errors={
                "accounts.nav": ("account b:", "zzz:", "no usable market history")
            },
        )
    assert not isinstance(exc_info2.value, KnownDefectFailure)

    known_unpublished = _Job(
        status=_Status("failed"),
        stages=[_Stage("accounts.nav", "failed", "account B: ZZZ: no usable market history")],
        error="account B: ZZZ: no usable market history",
    )
    with pytest.raises(KnownDefectFailure):
        assert_isolation_published_or_known_defect(
            known_unpublished,
            store,
            defect_id="AUD-4.1",
            previous_run_id=published.manifest.run_id,
            expected_stage_errors={
                "accounts.nav": ("account b:", "zzz:", "no usable market history")
            },
        )


def test_repeated_partial_publication_keeps_last_aligned_total_and_filters_live(
    tmp_path: Path,
) -> None:
    from trading_max.application.research_stages import TypedPublishSnapshotStage

    store = ArtifactStore(tmp_path)
    stage = TypedPublishSnapshotStage(store.immutable_artifacts, store.immutable_snapshots)
    key = "account/broker_snapshot_metrics.json"
    live = "account/intraday/broker_values.json"

    def put(name, payload):
        return stage.artifacts.put_json(
            key=name,
            kind="account",
            payload=payload,
            producer_version="test",
            quality=ArtifactQuality(status="verified"),
        ).ref

    def broker(n):
        return {
            "accounts": {
                code: {
                    "total_value_gbp": n,
                    "cash_gbp": 0,
                    "investments_value_gbp": n,
                    "fetched_at": f"2026-01-0{n}T12:00:00Z",
                }
                for code in "AB"
            }
        }

    prior = {key: put(key, broker(1)), live: put(live, broker(1))}
    status = put(
        "account/nav/status.json", {"A": {"status": "current"}, "B": {"status": "retained"}}
    )
    for n in (2, 3):
        incoming = [put(key, broker(n)), put(live, broker(n))]
        if n == 2:
            incoming.append(status)
        prior.update({ref.key: ref for ref in stage._isolate_nav(incoming, prior)})
        published = stage.artifacts.get_json(prior[key].artifact_id).payload
        assert published["accounts"]["A"]["total_value_gbp"] == n
        assert published["accounts"]["B"]["total_value_gbp"] == 1
        assert published["aligned_totals"]["total_value_gbp"] == 2
        assert set(stage.artifacts.get_json(prior[live].artifact_id).payload["accounts"]) == {"A"}


def test_both_broker_failures_leave_publication_alone(tmp_path: Path) -> None:
    from trading_max.application.errors import StageExecutionError
    from trading_max.application.stages import StageContext

    attempted = []

    class Unavailable:
        def sync(self, request):
            attempted.append(request.profile)
            raise TimeoutError

    store = ArtifactStore(tmp_path)
    stage = BrokerSyncStage(tmp_path, store.immutable_artifacts, sync=Unavailable())
    with pytest.raises(StageExecutionError):
        stage.run(StageContext(job_id="test", scope="accounts"))
    assert attempted == ["invest", "isa"]
    assert store.immutable_snapshots.latest() is None


def test_retained_same_day_does_not_count_as_current() -> None:
    from trading_max_api.projections.nav import nav_series

    rows = "Date,SyntheticNAVGBP,ObservedAt\n2026-01-01,10,2026-01-01T12:00:00Z\n"
    point = nav_series(rows, rows, statuses={"B": {"status": "retained"}})[0]
    assert point["total"] is None
    assert point["totalNetContributionsGbp"] is None
    assert point["invest"] == 10
    assert nav_series(rows, "", statuses={"B": {"status": "unavailable"}})[0]["total"] is None
