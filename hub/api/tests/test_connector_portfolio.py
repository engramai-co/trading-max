from __future__ import annotations

import re
import socket
from datetime import date, datetime

import pytest
from fastapi import FastAPI
from max_connector.contract.facts import FactPack
from max_connector.contract.link import Grant
from max_connector.contract.tools import TOOLS_BY_NAME
from max_connector.runtime import ToolError
from trading_max.analytics.day_attribution import update_day_attribution
from trading_max_api.agent import tools
from trading_max_api.agent.deps import AssistantDepsFactory
from trading_max_api.agent.events import UpcomingEventArgs, event_data
from trading_max_api.agent.insights import DailyArgs, daily_data
from trading_max_api.agent.roles import RoleTools
from trading_max_api.artifacts import ArtifactStore
from trading_max_api.connector.source import TradingMaxSource
from trading_max_api.dashboard import build_dashboard_data

from tools.assistant_fixture import AS_OF, DATES, publication

PROFILES = frozenset({"invest", "isa"})
GRANT = Grant(
    agent="synthetic",
    agent_name="Synthetic agent",
    scopes=["portfolio.read", "amounts.read"],
    disclosure="amounts",
)


@pytest.fixture
def app(tmp_path, monkeypatch):
    def deny(*args, **kwargs):
        pytest.fail("A published reading attempted a network connection")

    monkeypatch.setattr(socket.socket, "connect", deny)
    app = FastAPI()
    app.state.store = ArtifactStore(tmp_path)
    return app


@pytest.fixture
def published(app):
    publication(
        app.state.store,
        research_note="private field",
        extra_artifacts={
            tools.EARNINGS: {
                "rows": [
                    {
                        "ticker": "TEST",
                        "calendar": {
                            "Earnings Date": ["2026-02-10", "2026-02-12"],
                            "Dividend Date": "2026-02-19",
                            "notes": "private field",
                        },
                    },
                    {"ticker": "FICT", "calendar": {"Ex-Dividend Date": "2026-02-15"}},
                ]
            },
            "research/security_news.json": {
                "securities": {
                    "TEST": {
                        "items": [
                            {
                                "date": DATES[-1],
                                "title": "private field",
                                "publisher": "raw publisher",
                            }
                        ]
                    },
                }
            },
        },
    )
    return app


def read(app, name, **params):
    return TradingMaxSource(app).read(
        name, TOOLS_BY_NAME[name].arguments(**params), GRANT, profiles=PROFILES
    )


def values(pack, name):
    return [v.value for f in pack.facts for v in f.values if v.name == name]


def value(pack, name):
    (result,) = values(pack, name)
    return result


def gaps(pack):
    return {item.reason for item in pack.missing}


def reader(app):
    return RoleTools.pinned(
        AssistantDepsFactory(app.state.store).for_run(),
        frozenset(
            {"position_detail", "lookthrough_exposure", "period_performance", "compare_benchmarks"}
        ),
    )


@pytest.mark.parametrize(
    ("tool", "params"),
    [
        ("brief", {}),
        ("holding", {"ticker": "TEST"}),
        ("exposure", {}),
        ("performance", {"range": "5D"}),
        ("events", {}),
        ("pre_trade_check", {"ticker": "TEST", "side": "buy", "weight_change": 0.05}),
    ],
)
def test_real_packs_are_stable_bilingual_and_ratio_only(published, tool, params):
    pack = read(published, tool, **params)
    assert pack.facts and pack.disclosure == "ratios" and pack.tool == tool
    assert pack.as_of == datetime.fromisoformat(AS_OF)
    assert pack.snapshot == published.state.store.latest_manifest().run_id
    assert pack == read(published, tool, **params)
    wire = pack.model_dump_json()
    assert FactPack.model_validate_json(wire) == pack
    assert not pack.leads
    for unsafe in (
        "private field",
        "synthetic-",
        "Synthetic",
        "NEVER",
        "raw publisher",
        "total_cost",
        "quantity",
        "account_id",
        "£",
        "source_path",
        "broker_ticker",
    ):
        assert unsafe not in wire
    for fact in pack.facts:
        assert fact.text.en and fact.text.zh and not fact.private
        assert all(v.unit in {"ratio", "percentage_points", "date", "count"} for v in fact.values)
        assert re.fullmatch(r"ev_[a-f0-9]{24}", fact.id)
        assert str(fact.link) == f"https://connect.tradingmax.engramai.co/e/{fact.id}"


def test_one_publication_per_call_even_when_latest_changes(published, monkeypatch):
    store = published.state.store
    original = store.latest_manifest()
    latest = store.latest_manifest
    calls = []

    def advancing():
        manifest = latest()
        calls.append(manifest.run_id)
        publication(store, invest_total=2000)
        return manifest

    source = TradingMaxSource(published)
    args = TOOLS_BY_NAME["holding"].arguments(ticker="TEST")
    with monkeypatch.context() as patch:
        patch.setattr(store, "latest_manifest", advancing)
        first = source.read("holding", args, GRANT, profiles=PROFILES)
    assert calls == [first.snapshot] == [original.run_id]
    assert value(first, "direct_weight") == pytest.approx(900 / 1220)
    assert date(2026, 2, 10) in values(first, "date")
    second = source.read("holding", args, GRANT, profiles=PROFILES)
    assert second.snapshot != first.snapshot
    assert value(second, "direct_weight") == pytest.approx(1900 / 2220)
    assert not {f.id for f in first.facts} & {f.id for f in second.facts}
    assert store.load_manifest(first.snapshot, require_retained=True) == original
    retained = store.immutable_snapshots.snapshots_root / first.snapshot / "manifest.json"
    retained.rename(retained.with_suffix(".expired"))
    with pytest.raises(FileNotFoundError):
        store.load_manifest(first.snapshot, require_retained=True)


def test_position_parity_and_scope_isolation(published):
    tools_read = reader(published)
    position = tools_read.read(tools.position_detail, {"scope": "invest", "ticker": "TEST"})[
        "data"
    ]["items"][0]
    combined = read(published, "holding", ticker="US:test")
    scoped = read(published, "holding", ticker="test", scope="invest")
    assert value(combined, "direct_weight") == position["current_value_gbp"] / 1220
    assert value(combined, "lookthrough_weight") == 1
    assert (
        value(scoped, "return_since_purchase")
        == position["current_value_gbp"] / position["total_cost_gbp"] - 1
    )
    assert value(scoped, "direct_weight") == 1
    assert not values(scoped, "lookthrough_weight")
    assert {"canonical_positions_retained", "all_accounts_only"} <= gaps(scoped)
    assert scoped.facts[0].as_of == datetime.fromisoformat(position["observed_at"])
    assert scoped.facts[0].quality == "stale"
    assert value(scoped, "last_trade") == date.fromisoformat(DATES[-1])
    assert not {f.id for f in combined.facts} & {f.id for f in scoped.facts}


@pytest.mark.parametrize("by", ["company", "sector", "country"])
def test_exposure_parity_and_coverage(app, typed_fixture, research_root, by):
    manifest = typed_fixture(research_root, app.state.store)
    existing = reader(app).read(
        tools.lookthrough_exposure, {"scope": "broker_total", "dimension": by}
    )["data"]
    pack = read(app, "exposure", by=by, limit=1)
    assert value(pack, "weight") == existing["items"][0]["weight_fraction"]
    assert value(pack, "coverage") == existing["lookthrough_coverage_fraction"]
    assert value(pack, "classified_coverage") == pytest.approx(
        sum(r["weight_fraction"] for r in existing["items"])
    )
    assert "lookthrough_incomplete" in gaps(pack)
    holding = read(app, "holding", ticker="BE")
    dashboard = build_dashboard_data(app.state.store, manifest)
    assert value(holding, "return_since_purchase") == dashboard["holdings"][0]["pnlPct"]
    assert (
        value(holding, "direct_weight")
        == dashboard["holdings"][0]["currentValueGbp"] / dashboard["totalInvestedGbp"]
    )


def test_direct_exposure_never_substitutes_all_accounts(published):
    direct = read(published, "exposure", by="company", lookthrough=False)
    assert values(direct, "weight") == pytest.approx([900 / 1220, 320 / 1220])
    currency = read(published, "exposure", by="currency")
    assert value(currency, "weight") == value(currency, "coverage") == 1
    assert "currency_lookthrough_unavailable" in gaps(currency)
    assert "quote currency" in currency.facts[-1].text.en
    scoped = read(published, "exposure", scope="isa")
    assert "all_accounts_only" in gaps(scoped)
    assert value(scoped, "weight") == 1
    assert "FICT" in scoped.model_dump_json() and "TEST" not in scoped.model_dump_json()


def test_unresolved_funds_are_not_reported_as_underlying_companies(app):
    funds = {
        "available": True,
        "brokerAsOf": AS_OF,
        "investedValueGbp": 1220,
        "lookthroughCoveragePct": 0.6,
        "fundPositions": [{"ticker": "FICT"}],
        "positions": [
            {"ticker": "TEST", "allocationPct": 0.6},
            {"ticker": "FICT", "allocationPct": 0.4, "securityType": "ETF"},
        ],
        "warnings": ["private warning"],
    }
    publication(app.state.store, extra_artifacts={tools.LOOKTHROUGH: funds})
    exposure = read(app, "exposure")
    assert value(exposure, "weight") == value(exposure, "classified_coverage") == 0.6
    assert "private warning" not in exposure.model_dump_json()
    assert "lookthrough_incomplete" in gaps(exposure)
    holding = read(app, "holding", ticker="FICT")
    assert value(holding, "direct_weight") == 320 / 1220
    assert not values(holding, "lookthrough_weight")


@pytest.mark.parametrize(("scope", "period"), [("invest", "ALL"), ("isa", "5D"), ("all", "1D")])
def test_daily_return_drawdown_and_matching_benchmark_parity(published, scope, period):
    params = {
        "scope": "broker_total" if scope == "all" else scope,
        "range": "1W" if period == "5D" else period,
    }
    tools_read = reader(published)
    expected = tools_read.read(tools.period_performance, params)["data"]["twr"]
    matched = tools_read.read(tools.compare_benchmarks, params | {"benchmark": "VOO"})["data"]
    pack = read(published, "performance", scope=scope, range=period)
    assert value(pack, "return") == pytest.approx(expected["fraction"])
    assert value(pack, "max_drawdown") == pytest.approx(
        {"all": -0.1125, "invest": 1.02 / 1.1 - 1, "isa": 0.84 / 1.01 - 1}[scope]
    )
    assert value(pack, "benchmark_return") == matched["benchmarks"][0]["return_fraction"]
    assert value(pack, "matched_return") == matched["portfolio_twr_fraction"]
    assert value(pack, "difference") == pytest.approx(
        (value(pack, "matched_return") - value(pack, "benchmark_return")) * 100
    )


def test_brief_custom_window_and_unknown_benchmark(published):
    since = DATES[1]
    brief = read(published, "brief", scope="invest", since=since)
    existing = daily_data(
        reader(published).deps, DailyArgs(scope="invest", start=since, end=DATES[-1])
    )
    assert value(brief, "return") == existing["data"]["window_twr_fraction"]
    assert "matching_window_unavailable" in gaps(brief)
    assert not values(brief, "contribution")
    pack = read(published, "performance", benchmark="UNKNOWN")
    assert "benchmark_unavailable" in gaps(pack)
    assert "limited_observation_coverage" in gaps(pack)
    assert not values(pack, "benchmark_return")


def test_calendar_parity_scope_dates_and_no_raw_titles(published):
    args = UpcomingEventArgs(
        scope="invest", start=DATES[-1], end="2026-02-16", kinds=["earnings", "dividend"]
    )
    existing = event_data(reader(published).deps, args, upcoming=True)["data"]
    pack = read(published, "events", scope="invest", end=args.end)
    assert value(pack, "date").isoformat() == existing["items"][0]["local_date"]
    assert value(pack, "end_date").isoformat() == existing["items"][0]["end_date"]
    assert pack.facts[0].quality == "unverified"
    assert "raw_text_withheld" in gaps(pack)
    assert "FICT" not in pack.model_dump_json()
    history = read(
        published, "events", ticker="TEST", start=DATES[0], end=DATES[-1], headlines=False
    )
    assert value(history, "date") == date.fromisoformat(DATES[-1])
    assert "raw_text_withheld" not in gaps(history)


def test_hypothetical_sizes_fund_overlap_and_category_shifts(published):
    buy = read(published, "pre_trade_check", ticker="TEST", side="buy", weight_change=0.01)
    bigger = read(published, "pre_trade_check", ticker="TEST", side="buy", weight_change=0.03)
    assert value(buy, "direct_weight_after") == pytest.approx((900 / 1220 + 0.01) / 1.01)
    assert value(buy, "lookthrough_weight_after") == value(buy, "sector_weight_after") == 1
    assert {f.id for f in buy.facts} - {f.id for f in bigger.facts}
    sell = read(published, "pre_trade_check", ticker="TEST", side="sell", weight_change=0.05)
    assert value(sell, "direct_weight_after") == pytest.approx(900 / 1220 - 0.05)
    missing = read(published, "pre_trade_check", ticker="TEST", side="sell")
    assert "size_not_given" in gaps(missing) and not values(missing, "direct_weight_after")


@pytest.mark.parametrize(
    "change",
    [
        {"investedValueGbp": 2000},
        {"brokerAsOf": "2026-02-02T17:00:00Z"},
        {"investedValueGbp": None},
        {"brokerAsOf": None},
    ],
)
def test_mismatched_lookthrough_preserves_only_direct_weights(published, change):
    store = published.state.store
    funds = store.read_json(store.latest_manifest().run_id, tools.LOOKTHROUGH)
    publication(store, extra_artifacts={tools.LOOKTHROUGH: funds | change})
    holding = read(published, "holding", ticker="TEST")
    exposure = read(published, "exposure")
    trade = read(published, "pre_trade_check", ticker="TEST", side="buy", weight_change=0.01)
    for pack in (holding, exposure, trade):
        assert "lookthrough_basis_mismatch" in gaps(pack)
        assert not any(f.source.startswith("Trading Max fund look-through") for f in pack.facts)
    assert value(holding, "direct_weight") == pytest.approx(900 / 1220)
    assert exposure.facts == read(published, "exposure", lookthrough=False).facts
    assert value(trade, "direct_weight_after") == pytest.approx((900 / 1220 + 0.01) / 1.01)
    for name in ("lookthrough_weight_after", "sector_weight_after", "country_weight_after"):
        assert not values(trade, name)


@pytest.mark.parametrize(
    ("tool", "args", "code"),
    [
        ("holding", {"ticker": "TEST", "scope": "isa"}, "not_held"),
        (
            "pre_trade_check",
            {"ticker": "TEST", "side": "sell", "weight_change": 1},
            "invalid_arguments",
        ),
        ("pre_trade_check", {"ticker": "ZZZZ", "side": "buy"}, "unknown_listing"),
        ("pre_trade_check", {"ticker": "ZZZZ", "side": "sell"}, "not_held"),
        ("events", {"start": "2026-04-20", "end": "2026-04-10"}, "invalid_arguments"),
    ],
)
def test_invalid_or_unknown_requests(published, tool, args, code):
    with pytest.raises(ToolError, match=code):
        read(published, tool, **args)


def test_no_publication_or_permission(app):
    with pytest.raises(ToolError, match="snapshot_unavailable"):
        read(app, "brief")
    with pytest.raises(ToolError, match="scope_denied"):
        TradingMaxSource(app).read(
            "brief",
            TOOLS_BY_NAME["brief"].arguments(),
            GRANT.model_copy(update={"scopes": []}),
            profiles=PROFILES,
        )


def _account(*positions):
    return {
        "fetched_at": AS_OF,
        "account_id": "private account",
        "investments_value_gbp": str(sum(float(r["current_value_gbp"]) for r in positions)),
        "positions": list(positions),
    }


def _publish(app, accounts, extra=None):
    return publication(
        app.state.store,
        extra_artifacts={
            tools.BROKER: {"generated_at_utc": AS_OF, "accounts": accounts},
            tools.LIVE: {},
            tools.LOOKTHROUGH: {},
            **(extra or {}),
        },
    )


@pytest.mark.parametrize("marker", ["aligned_totals", "retained", "unavailable"])
def test_unaligned_accounts_withhold_only_combined_weights_and_projections(app, marker):
    accounts = {
        "A": _account({"ticker": "TEST", "current_value_gbp": 125, "total_cost_gbp": 100}),
        "B": _account({"ticker": "FICT", "current_value_gbp": 100, "total_cost_gbp": 100}),
    }
    accounts["B"]["fetched_at"] = "2026-02-03T16:00:00Z"
    if marker == "aligned_totals":
        extra = {
            tools.BROKER: {"accounts": accounts, "aligned_totals": {"investments_value_gbp": 200}}
        }
    else:
        if marker == "unavailable":
            del accounts["B"]
        extra = {"account/nav/status.json": {"A": {"status": "current"}, "B": {"status": marker}}}
    _publish(app, accounts, extra)
    holding = read(app, "holding", ticker="TEST")
    trade = read(app, "pre_trade_check", ticker="TEST", side="buy", weight_change=0.05)
    for pack in (holding, trade, read(app, "exposure"), read(app, "exposure", lookthrough=False)):
        assert "account_balances_not_aligned" in gaps(pack)
        assert not values(pack, "direct_weight")
        assert not values(pack, "weight")
        assert not any(v.name.endswith("_after") for fact in pack.facts for v in fact.values)
    assert value(holding, "return_since_purchase") == 0.25
    assert value(holding, "last_trade") == date.fromisoformat(DATES[-1])
    assert value(read(app, "holding", scope="invest", ticker="TEST"), "direct_weight") == 1
    assert (
        value(read(app, "exposure", scope="invest", by="company", lookthrough=False), "weight") == 1
    )
    scoped = read(
        app, "pre_trade_check", scope="invest", ticker="TEST", side="sell", weight_change=0.05
    )
    assert value(scoped, "direct_weight_after") == 0.95
    assert "account_balances_not_aligned" not in gaps(scoped)


def test_daily_attribution_uses_the_actual_opening_and_rejects_mismatched_days(app):
    test = {"ticker": "TEST", "current_value_gbp": "80", "quantity": "2", "name": "raw name"}
    fict = {"ticker": "FICT", "current_value_gbp": "120", "quantity": "3"}
    before = {"A": _account(test), "B": _account(fict)}
    for account in before.values():
        account["fetched_at"] = "2026-02-03T08:00:00Z"
    after = {"A": _account(test | {"current_value_gbp": "90"}), "B": _account(fict)}
    baseline, _ = update_day_attribution(None, before)
    baseline, measured = update_day_attribution(baseline.model_dump(), after)
    artifacts = {
        "account/attribution/day_baseline.json": baseline.model_dump(mode="json", by_alias=False),
        "account/attribution/day.json": measured.model_dump(mode="json", by_alias=False),
    }
    _publish(app, after, artifacts)
    holding = read(app, "holding", ticker="TEST")
    assert value(holding, "day_return") == 10 / 80
    assert value(holding, "contribution_today") == 5
    assert value(read(app, "brief", scope="invest"), "contribution") == 12.5
    assert "cost_basis_unavailable" in gaps(holding)
    assert not values(holding, "return_since_purchase")
    assert "private account" not in holding.model_dump_json()
    assert "raw name" not in holding.model_dump_json()
    artifacts["account/attribution/day_baseline.json"]["day"] = DATES[-2]
    _publish(app, after, artifacts)
    assert not values(read(app, "brief"), "contribution")


def test_qualified_listings_and_combined_cost_do_not_mix_markets(app):
    us = {
        "ticker": "SAME",
        "broker_ticker": "SAME_US_EQ",
        "current_value_gbp": "60",
        "total_cost_gbp": "50",
    }
    uk = us | {"broker_ticker": "SAMEl_EQ", "current_value_gbp": "100", "total_cost_gbp": "100"}
    _publish(
        app,
        {
            "A": _account(us, uk),
            "B": _account(us | {"current_value_gbp": "40", "total_cost_gbp": "30"}),
        },
    )
    with pytest.raises(ToolError, match="unknown_listing"):
        read(app, "holding", ticker="SAME")
    combined = read(app, "holding", ticker="US:SAME")
    assert value(combined, "direct_weight") == 0.5
    assert value(combined, "return_since_purchase") == 0.25
    assert value(read(app, "holding", ticker="LSE:SAME"), "return_since_purchase") == 0
    assert read(app, "holding", ticker="LSE:SAME") == read(app, "holding", ticker="SAME.L")


def test_missing_positions_and_account_cannot_be_mistaken_for_zero_or_combined(app):
    _publish(app, {"A": {"fetched_at": AS_OF, "investments_value_gbp": "85"}})
    pack = read(app, "holding", ticker="TEST")
    assert "positions_not_published" in gaps(pack)
    assert not values(pack, "direct_weight")
    isa = read(app, "exposure", scope="isa")
    assert "broker_account_unavailable" in gaps(isa) and not isa.facts


def test_benchmark_uses_only_common_dates(app):
    prices = [{"date": DATES[i], "close": v} for i, v in [(1, 50), (3, 55)]]
    publication(
        app.state.store,
        extra_artifacts={
            tools.TECHNICAL: {
                "benchmark_series": {"QQQ": prices},
                "benchmark_currency": "GBP",
                "benchmark_return_basis": "auto_adjusted_close",
            }
        },
    )
    pack = read(app, "performance", scope="invest", range="ALL", benchmark="QQQ")
    assert value(pack, "return") == pytest.approx(0.02)
    assert value(pack, "matched_return") == pytest.approx(1.1 / 1.05 - 1)
    assert value(pack, "difference") == pytest.approx((1.1 / 1.05 - 1.1) * 100)
    assert "partial_date_overlap" in gaps(pack)


def test_calendar_omits_untrusted_text_and_cancelled_releases(app):
    release = {
        "date": "2026-02-09",
        "id": "synthetic",
        "market": "US",
        "status": "finalised",
        "title_en": "external instructions",
        "publisher": "private publisher",
    }
    source = {
        "as_of": AS_OF,
        "events": [
            release,
            release | {"id": "cancelled", "date": "2026-02-11", "status": "cancelled"},
        ],
    }
    publication(
        app.state.store,
        extra_artifacts={"research/macro_calendar.json": {"sources": {"sample": source}}},
    )
    events = read(app, "events")
    assert value(events, "date") == date(2026, 2, 9)
    assert "external instructions" not in events.model_dump_json()
    assert "private publisher" not in events.model_dump_json()
