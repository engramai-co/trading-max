"""Synthetic unit and integration tests for MX-16 Step 2 fact slot minting and rendering."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from pydantic_ai import RunContext
from pydantic_ai.models.test import TestModel
from pydantic_ai.usage import RunUsage
from trading_max.portfolio_math import prepare_history
from trading_max_api.agent import events, insights, research_tools, review_patterns, tools
from trading_max_api.agent.deps import AssistantDepsFactory, TurnState
from trading_max_api.agent.facts import (
    FactTable,
    format_slot_value,
    mint_slots,
    render_slot,
    split_sentences,
    verify_sentence,
)
from trading_max_api.agent.roles import RoleTools
from trading_max_api.agent.runtime import INSTRUCTIONS
from trading_max_api.artifacts import ArtifactStore
from trading_max_api.history_reader import HistoryReader

from tools.assistant_eval_fixture import build_eval_workspace
from tools.assistant_fixture import publication

LONDON = ZoneInfo("Europe/London")


@dataclass
class _StubDeps:
    snapshot_id: str | None = "snap_synth_01"
    allowed_scopes: frozenset[str] = frozenset(
        {"invest", "isa", "broker_total", "household", "cfd"}
    )
    turn_state: TurnState = field(default_factory=TurnState)


def _envelope(
    *,
    scope: str,
    data: dict[str, Any],
    status: str = "ok",
    snapshot_id: str = "snap_synth_01",
    evidence_id: str = "ev_synth_01",
    quality: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "status": status,
        "data": data,
        "snapshot_id": snapshot_id,
        "scope": scope,
        "sources": [],
        "quality": quality if quality is not None else {"issues": []},
        "evidence_id": evidence_id,
    }


def test_overview_precision_zero_null_and_scope_qualifiers() -> None:
    deps = _StubDeps()
    overview = _envelope(
        scope="broker_total",
        data={
            "currency": "GBP",
            "total_value_gbp": 1005.657,
            "cash_gbp": 0.0,
            "invested_gbp": None,
            "realized_pnl_gbp": -12.345,
            "unrealized_pnl_gbp": -0.001,
            "components": [
                {"scope": None, "invested_gbp": 999},
                {
                    "scope": "invest",
                    "values_as_of": "2026-02-03T12:00:00+00:00",
                    "pnl_as_of": "2026-02-03T08:00:00+00:00",
                    "total_value_gbp": 605.657,
                    "cash_gbp": 0.0,
                    "invested_gbp": 605.657,
                    "realized_pnl_gbp": -10.0,
                    "unrealized_pnl_gbp": -0.001,
                },
                {
                    "scope": "isa",
                    "values_as_of": "2026-02-03T11:30:00+00:00",
                    "pnl_as_of": "2026-02-03T08:00:00+00:00",
                    "total_value_gbp": 400.0,
                    "cash_gbp": 8.76,
                    "invested_gbp": 391.24,
                    "realized_pnl_gbp": -2.345,
                    "unrealized_pnl_gbp": 0.0,
                },
            ],
        },
    )

    minted = mint_slots(deps, "portfolio_overview", overview)
    slots_by_key = {(slot.scope, slot.field): slot for slot in deps.turn_state.facts.slots.values()}

    assert ("broker_total", "invested_gbp") not in slots_by_key
    total_slot = slots_by_key[("broker_total", "total_value_gbp")]
    cash_slot = slots_by_key[("broker_total", "cash_gbp")]
    realized_slot = slots_by_key[("broker_total", "realized_pnl_gbp")]
    unrealized_slot = slots_by_key[("broker_total", "unrealized_pnl_gbp")]
    invest_slot = slots_by_key[("invest", "total_value_gbp")]
    isa_cash = slots_by_key[("isa", "cash_gbp")]

    assert format_slot_value(total_slot, timezone=LONDON) == "£1,005.66"
    assert format_slot_value(cash_slot, timezone=LONDON) == "£0.00"
    assert format_slot_value(realized_slot, timezone=LONDON) == "\u2212£12.35"
    assert format_slot_value(unrealized_slot, timezone=LONDON) == "£0.00"

    assert total_slot.as_of is None
    assert invest_slot.as_of == "2026-02-03T12:00:00+00:00"
    assert slots_by_key[("invest", "realized_pnl_gbp")].as_of == "2026-02-03T08:00:00+00:00"
    assert invest_slot.evidence.source == "account"
    assert invest_slot.evidence.arguments == {
        "snapshotId": "snap_synth_01",
        "scope": "invest",
        "field": "/data/components/1/total_value_gbp",
    }

    assert (
        render_slot(total_slot, turn_scope="broker_total", locale="en", timezone=LONDON)
        == "£1,005.66"
    )
    assert (
        render_slot(isa_cash, turn_scope="invest", locale="zh", timezone=LONDON) == "£8.76（ISA）"
    )
    assert render_slot(isa_cash, turn_scope=None, locale="en", timezone=LONDON) == "£8.76 (ISA)"
    assert (
        render_slot(total_slot, turn_scope="invest", locale="zh", timezone=LONDON)
        == "£1,005.66（全部投资账户）"
    )
    assert "basis" not in minted["fact_slots"][0]
    assert "as_of" not in minted["fact_slots"][0]


@pytest.mark.parametrize("kind", ["list_holdings", "position_detail"])
def test_holdings_gbp_vs_gbx_and_missing_metadata(kind: str) -> None:
    deps = _StubDeps()
    holdings = _envelope(
        scope="broker_total",
        data={
            "value_currency": "GBP",
            "items": [
                {"ticker": "NO_SCOPE", "scope": None, "quantity": 6},
                {
                    "ticker": "LSE1.L",
                    "scope": "invest",
                    "observed_at": "2026-02-03T10:15:00+00:00",
                    "quantity": 10.0,
                    "current_price": 18.25,
                    "price_currency": "GBp",
                    "current_value_gbp": 1.825,
                    "total_cost_gbp": 1.5,
                    "unrealized_profit_loss_gbp": 0.325,
                    "fx_impact_gbp": 0.0,
                },
                {
                    "ticker": "GUESS.L",
                    "scope": "isa",
                    "observed_at": None,
                    "quantity": 1.25,
                    "current_price": 90.0,
                    "price_currency": "GBP",
                    "current_value_gbp": 112.5,
                    "total_cost_gbp": 100.0,
                    "unrealized_profit_loss_gbp": 12.5,
                    "fx_impact_gbp": None,
                },
                {
                    "ticker": "ZERO.L",
                    "scope": "invest",
                    "observed_at": "2026-02-03T10:15:00+00:00",
                    "quantity": 0.0,
                    "current_price": 18.0,
                    "price_currency": "GBX",
                    "current_value_gbp": 0.0,
                    "total_cost_gbp": 0.0,
                    "unrealized_profit_loss_gbp": 0.0,
                    "fx_impact_gbp": 0.0,
                },
                {
                    "ticker": "NOUNIT",
                    "scope": "invest",
                    "observed_at": "2026-02-03T10:15:00+00:00",
                    "quantity": 5,
                    "current_price": 21.5,
                    "price_currency": None,
                    "current_value_gbp": 107.5,
                },
                {
                    "ticker": "",
                    "scope": "invest",
                    "quantity": 1,
                    "current_value_gbp": 10.0,
                },
            ],
        },
    )

    minted = mint_slots(deps, kind, holdings)
    slots = {
        (slot.ticker, slot.scope, slot.field): slot for slot in deps.turn_state.facts.slots.values()
    }

    gbp_minor = slots[("LSE1.L", "invest", "current_price")]
    gbp_major = slots[("GUESS.L", "isa", "current_price")]
    gbx_minor = slots[("ZERO.L", "invest", "current_price")]

    assert gbp_minor.unit == "GBp"
    assert gbp_major.unit == "GBP"
    assert gbx_minor.unit == "GBp"
    assert format_slot_value(gbp_minor, timezone=LONDON) == "18.25 GBp"
    assert format_slot_value(gbp_major, timezone=LONDON) == "£90.0000"
    assert format_slot_value(gbx_minor, timezone=LONDON) == "18 GBp"
    assert all("listing" not in item for item in minted["fact_slots"])

    assert format_slot_value(slots[("LSE1.L", "invest", "quantity")], timezone=LONDON) == "10"
    assert format_slot_value(slots[("GUESS.L", "isa", "quantity")], timezone=LONDON) == "1.25"
    assert format_slot_value(slots[("ZERO.L", "invest", "quantity")], timezone=LONDON) == "0"
    assert ("NOUNIT", "invest", "current_price") not in slots
    assert ("NOUNIT", "invest", "current_value_gbp") in slots
    assert all(key[0] not in ("", "NO_SCOPE") for key in slots)

    assert render_slot(gbp_major, turn_scope="isa", locale="en", timezone=LONDON) == "£90.0000"
    assert (
        render_slot(gbp_major, turn_scope="invest", locale="zh", timezone=LONDON)
        == "£90.0000（ISA）"
    )
    assert (
        render_slot(
            slots[("GUESS.L", "isa", "ticker")], turn_scope="invest", locale="en", timezone=LONDON
        )
        == "GUESS.L"
    )
    assert gbp_minor.evidence.source == "holdings"
    assert gbp_minor.evidence.arguments == {
        "snapshotId": "snap_synth_01",
        "scope": "invest",
        "ticker": "LSE1.L",
        "field": "/data/items/1/current_price",
    }


def test_period_performance_money_dates_and_twr_status_gating() -> None:
    deps = _StubDeps()
    ok_perf = _envelope(
        scope="invest",
        data={
            "currency": "GBP",
            "range": "1M",
            "coverage": "complete",
            "window_start": "2026-01-03",
            "window_end": "2026-02-03",
            "last_observation": "2026-02-03T16:30:00+00:00",
            "opening_value_gbp": 900.0,
            "ending_value_gbp": 1005.657,
            "net_contributions_gbp": 0.0,
            "period_pnl_gbp": 105.657,
            "max_money_drawdown_gbp": -25.125,
            "twr": {
                "status": "ok",
                "fraction": 0.1005,
                "start": "2026-01-05",
                "end": "2026-02-03",
            },
        },
    )
    mint_slots(deps, "period_performance", ok_perf)
    slots_by_field = {slot.field: slot for slot in deps.turn_state.facts.slots.values()}

    assert format_slot_value(slots_by_field["ending_value_gbp"], timezone=LONDON) == "£1,005.66"
    assert format_slot_value(slots_by_field["net_contributions_gbp"], timezone=LONDON) == "£0.00"
    assert (
        format_slot_value(slots_by_field["max_money_drawdown_gbp"], timezone=LONDON)
        == "\u2212£25.13"
    )
    assert format_slot_value(slots_by_field["window_start"], timezone=LONDON) == "2026-01-03"
    assert (
        format_slot_value(slots_by_field["last_observation"], timezone=LONDON) == "2026-02-03 16:30"
    )
    assert format_slot_value(slots_by_field["twr.fraction"], timezone=LONDON) == "10.05%"
    assert format_slot_value(slots_by_field["twr.start"], timezone=LONDON) == "2026-01-05"
    assert slots_by_field["period_pnl_gbp"].evidence.arguments == {
        "snapshotId": "snap_synth_01",
        "scope": "invest",
        "field": "/data/period_pnl_gbp",
        "range": "1M",
        "start": "2026-01-03",
        "end": "2026-02-03",
        "metric": "period_pnl_gbp",
    }
    assert "metric" not in slots_by_field["twr.fraction"].evidence.arguments
    assert (
        render_slot(
            slots_by_field["twr.fraction"], turn_scope="invest", locale="en", timezone=LONDON
        )
        == "10.05%"
    )
    assert (
        render_slot(slots_by_field["twr.fraction"], turn_scope="isa", locale="en", timezone=LONDON)
        == "10.05% (Invest)"
    )

    no_twr_deps = _StubDeps()
    cfd_perf = _envelope(
        scope="cfd",
        status="partial",
        quality={"issues": ["cfd_realized_cash_equity_proxy_only"]},
        data={
            "currency": "GBP",
            "range": "1M",
            "coverage": "partial",
            "window_start": "2026-01-03",
            "window_end": "2026-02-03",
            "last_observation": "2026-02-02",
            "opening_value_gbp": 40.0,
            "ending_value_gbp": 50.0,
            "net_contributions_gbp": 0.0,
            "period_pnl_gbp": 10.0,
            "max_money_drawdown_gbp": None,
            "twr": {
                "status": "not_applicable",
                "reason_code": "cfd_proxy_has_no_twr",
                "fraction": 0.25,
                "start": "2026-01-03",
                "end": "2026-02-03",
            },
        },
    )
    mint_slots(no_twr_deps, "period_performance", cfd_perf)
    cfd_fields = {slot.field for slot in no_twr_deps.turn_state.facts.slots.values()}
    assert "twr.fraction" not in cfd_fields
    assert "twr.start" not in cfd_fields
    assert "max_money_drawdown_gbp" not in cfd_fields
    assert "period_pnl_gbp" in cfd_fields


def test_cross_account_isolation_monotonic_ids_and_turn_reset() -> None:
    restricted = _StubDeps(allowed_scopes=frozenset({"invest"}))
    blocked_isa = _envelope(
        scope="isa",
        data={"currency": "GBP", "total_value_gbp": 420.0, "components": []},
    )
    assert "fact_slots" not in mint_slots(restricted, "portfolio_overview", blocked_isa)
    assert restricted.turn_state.facts.slots == {}

    first = mint_slots(
        restricted,
        "portfolio_overview",
        _envelope(
            scope="invest",
            data={"currency": "GBP", "total_value_gbp": 1005.657, "cash_gbp": 100.0},
        ),
    )
    second = mint_slots(
        restricted,
        "position_detail",
        _envelope(
            scope="invest",
            data={
                "value_currency": "GBP",
                "items": [
                    {
                        "ticker": "TEST",
                        "scope": "invest",
                        "quantity": 10.0,
                        "current_price": 90.0,
                        "price_currency": "GBP",
                        "current_value_gbp": 900.0,
                    }
                ],
            },
        ),
    )
    first_ids = [item["id"] for item in first["fact_slots"]]
    second_ids = [item["id"] for item in second["fact_slots"]]
    assert first_ids == ["f1", "f2"]
    assert second_ids == ["f3", "f4", "f5", "f6"]

    next_turn = _StubDeps(allowed_scopes=frozenset({"invest"}))
    assert next_turn.turn_state.facts.get("f1") is None
    restarted = mint_slots(
        next_turn,
        "portfolio_overview",
        _envelope(scope="invest", data={"currency": "GBP", "total_value_gbp": 50.0}),
    )
    assert [item["id"] for item in restarted["fact_slots"]] == ["f1"]


def test_byte_limit_truncates_fact_slots_without_leaking_ids_or_mutating_data() -> None:
    deps = _StubDeps()
    items = [
        {
            "ticker": f"TICK{index:02d}",
            "scope": "invest",
            "observed_at": "2026-02-03T12:00:00+00:00",
            "quantity": float(index + 1),
            "current_price": 10.0 + index,
            "price_currency": "GBP",
            "current_value_gbp": 100.0 + index,
            "total_cost_gbp": 90.0 + index,
            "unrealized_profit_loss_gbp": 10.0,
            "fx_impact_gbp": 0.0,
        }
        for index in range(12)
    ]
    envelope = _envelope(scope="invest", data={"value_currency": "GBP", "items": items})
    base_bytes = len(json.dumps(envelope, allow_nan=False).encode("utf-8"))
    tight_budget = base_bytes + 450

    capped = mint_slots(deps, "list_holdings", envelope, max_bytes=tight_budget)
    assert len(json.dumps(capped, allow_nan=False).encode("utf-8")) <= tight_budget
    assert capped["data"] == envelope["data"]
    returned_ids = [item["id"] for item in capped["fact_slots"]]
    assert 0 < len(returned_ids) < len(items) * 7
    assert list(deps.turn_state.facts.slots) == returned_ids

    follow_up = mint_slots(
        deps,
        "portfolio_overview",
        _envelope(scope="invest", data={"currency": "GBP", "total_value_gbp": 1005.657}),
    )
    assert follow_up["fact_slots"][0]["id"] == f"f{len(returned_ids) + 1}"

    zero_room_deps = _StubDeps()
    untouched = mint_slots(zero_room_deps, "list_holdings", envelope, max_bytes=base_bytes)
    assert "fact_slots" not in untouched
    assert zero_room_deps.turn_state.facts.slots == {}
    assert zero_room_deps.turn_state.facts.next_id == 1
    assert zero_room_deps.turn_state.facts.commit([]) is None


def test_failed_sources_integrity_unavailable_and_mismatched_snapshot_do_not_mint() -> None:
    cases = [
        (
            "portfolio_overview",
            _envelope(
                scope="invest",
                status="partial",
                quality={
                    "issues": ["artifact_integrity_error"],
                    "failed_sources": ["intraday_broker"],
                },
                data={"currency": "GBP", "total_value_gbp": 1005.657},
            ),
        ),
        (
            "portfolio_overview",
            _envelope(
                scope="invest",
                status="partial",
                quality={"issues": ["artifact_integrity_error"], "error_category": "integrity"},
                data={"currency": "GBP", "total_value_gbp": 1005.657},
            ),
        ),
        (
            "portfolio_overview",
            _envelope(
                scope="invest",
                status="unavailable",
                data={"currency": "GBP", "total_value_gbp": 1005.657},
            ),
        ),
        (
            "period_performance",
            _envelope(
                scope="invest",
                status="not_applicable",
                data={"currency": "GBP", "period_pnl_gbp": 10.0},
            ),
        ),
        (
            "portfolio_overview",
            _envelope(
                scope="invest",
                snapshot_id="other_snapshot",
                data={"currency": "GBP", "total_value_gbp": 1005.657},
            ),
        ),
        (
            "read_research_lens",
            _envelope(
                scope="invest",
                data={"currency": "GBP", "total_value_gbp": 1005.657},
            ),
        ),
    ]
    for tool_name, payload in cases:
        deps = _StubDeps()
        result = mint_slots(deps, tool_name, payload)
        assert "fact_slots" not in result
        assert deps.turn_state.facts.slots == {}


def test_registered_facts_render_and_cite_the_exact_result_field(tmp_path: Path) -> None:
    workspace = build_eval_workspace(tmp_path)
    base = workspace.deps_for_run()
    calendar = events.UpcomingEventArgs(
        scope="invest", market="US", start="2026-02-04", end="2026-02-06", kinds=["macro"]
    )
    cases = [
        (
            tools.read_research_lens,
            tools.ResearchArgs(ticker="TEST", lens="technical"),
            {"price", "technical_score"},
        ),
        (
            tools.read_research_lens,
            tools.ResearchArgs(ticker="TEST", lens="fundamentals"),
            {"regularMarketPrice"},
        ),
        (
            research_tools.research_earnings,
            research_tools.SecurityArgs(ticker="TEST"),
            {"actual", "estimate", "date", "surprise", "mean"},
        ),
        (events.upcoming_events, calendar, {"local_date", "local_time", "end_date"}),
        (
            tools.data_freshness,
            tools.FreshnessArgs(scope="invest", domain="portfolio"),
            {"assessed_at", "as_of"},
        ),
        (
            review_patterns.review_patterns,
            review_patterns.HabitArgs(scope="invest", compare_horizons=True),
            {"count", "evaluated", "effect_gbp", "mean_return"},
        ),
        (
            tools.lookthrough_exposure,
            tools.ExposureArgs(scope="broker_total", dimension="country"),
            {"lookthrough_coverage_fraction", "weight_fraction", "value_gbp"},
        ),
        (
            tools.compare_benchmarks,
            tools.BenchmarkArgs(scope="isa", range="1M", benchmark="VOO"),
            {"portfolio_twr_fraction", "start", "end", "return_fraction"},
        ),
        (
            insights.holding_fx_split,
            insights.FXArgs(scope="isa", period="1D"),
            {"fx_effect_gbp", "local_price_effect_gbp", "contribution_gbp"},
        ),
    ]

    for read, args, fields in cases:
        kind = read.__name__
        public = kind in {"read_research_lens", "research_earnings"}
        deps = replace(
            base,
            turn_state=TurnState(),
            allowed_scopes=frozenset() if public else base.allowed_scopes,
        )
        ctx = RunContext(deps=deps, model=TestModel(), usage=RunUsage())
        result = read(ctx, args)
        data = result["data"]
        if kind == "upcoming_events":
            data["items"][0]["end_date"] = "2026-02-06"
        if kind == "read_research_lens" and args.lens == "fundamentals":
            data["items"].append(
                {"dataset": "fundamentals", "path": "/metrics/regularMarketPrice", "value": 31}
            )

        minted = mint_slots(deps, kind, result, tool_args=args.model_dump(mode="json"))
        table = deps.turn_state.facts
        assert {item["field"] for item in minted["fact_slots"]} == fields
        for slot in table.slots.values():
            evidence = slot.evidence
            scope = None if public else result["scope"]
            value = result
            for segment in evidence.arguments["field"][1:].split("/"):
                value = value[int(segment)] if isinstance(value, list) else value[segment]
            assert slot.value == (value if slot.unit == "date" else float(value))
            verified = verify_sentence(
                f"Recorded [[{slot.id}]].", table, turn_scope=scope, locale="en", timezone=LONDON
            )
            assert (
                verified.ok
                and verified.text == f"Recorded {format_slot_value(slot, timezone=LONDON)}."
            )
            assert verified.citations == (evidence,)
            assert evidence.tool == kind and evidence.evidence_id == result["evidence_id"]
            assert evidence.arguments["snapshotId"] == result["snapshot_id"]
            assert evidence.arguments.get("scope") == scope

        if kind == "research_earnings":
            by_field = {slot.field: slot for slot in table.slots.values()}
            assert by_field["actual"].basis == "reported"
            assert by_field["estimate"].basis == "expected"
            assert by_field["mean"].period_end == data["estimates"][0]["end"]
            token = f"[[{by_field['actual'].id}]]"
            for attack in (f"My ISA cash balance is {token}.", f"{token} is my ISA cash balance."):
                rejected = verify_sentence(
                    attack, table, turn_scope="isa", locale="en", timezone=LONDON
                )
                assert rejected.reason == "scope_mismatch"
        if kind == "data_freshness":
            restricted = replace(deps, allowed_scopes=frozenset())
            assert mint_slots(restricted, kind, result) is result
        if kind == "holding_fx_split":
            assert deps.manifest is not None
            history = HistoryReader(workspace.store).read(deps.manifest, "1D", "isa")
            chart = prepare_history(
                history.model_dump(mode="json", exclude_defaults=True, exclude_none=True),
                {"range": "1D", "scope": "isa"},
            )["history"]
            assert chart["source"] == "intraday"
            dates = {point["date"] for point in chart["points"]}
            for slot in table.slots.values():
                link = slot.evidence.arguments
                assert link["view"] == "money" and link["range"] == "1D"
                assert (link["start"], link["end"]) == slot.period
                assert {link["start"], link["end"]} <= dates
            open_position = read(ctx, args.model_copy(update={"period": "open_position"}))
            assert mint_slots(deps, kind, open_position) is open_position
        if kind == "review_patterns":
            partial = read(ctx, args.model_copy(update={"scope": "broker_total"}))
            assert "isa_decisions_unavailable" in partial["quality"]["issues"]
            partial["data"]["groups"]["before_earnings"].update(count=0, evaluated=0)
            assert mint_slots(deps, kind, partial) is partial
            data["groups"]["before_earnings"].update(count=0, evaluated=0)
            complete = mint_slots(deps, kind, result)
            counts = [
                item["value"]
                for item in complete["fact_slots"]
                if item.get("subject") == "before_earnings" and item["field"] == "count"
            ]
            assert 0 in counts


def test_tool_page_budgets_page_binding_before_selecting_rows(tmp_path: Path) -> None:
    deps = AssistantDepsFactory(ArtifactStore(tmp_path)).for_run()
    args = tools.ResearchArgs(ticker="TEST", field="earningsEvents", limit=2)
    name = "read_research_lens"
    read = tools._Read(deps, name, args, "public_research")
    rows = [{"value": ""}, {"value": "x" * 100}]
    size = tools._bytes(read.page(rows, args, {}, keys=()))
    budget = tools.MAX_RESULT_BYTES - tools.INTENT_RECEIPT_BYTES
    rows[0]["value"] = "x" * (budget - size)
    assert tools._bytes(read.page(rows, args, {}, keys=())) == budget

    bound = replace(deps, page_bindings={name: {"ticker": "TEST"}})
    result = tools._Read(bound, name, args, "public_research").page(rows, args, {}, keys=())
    assert result["bound_arguments"] == {"ticker": "TEST", "lens": "analyst", "discover": "false"}
    assert result["data"]["items"] == rows[:1]
    assert result["data"]["next_cursor"] == 1
    assert tools._bytes(result) <= tools.MAX_RESULT_BYTES


def test_parallel_tool_reads_mint_in_submission_order(monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario() -> None:
        submitted = asyncio.Event()
        fast_read_done = asyncio.Event()
        deps = _StubDeps()
        ctx = RunContext(deps=deps, model=TestModel(), usage=RunUsage())
        toolset = tools.RoleToolset(tools.build_assistant_toolset(), mint_facts=True)

        async def read(name, args, ctx, tool):
            if args == "slow":
                submitted.set()
                await fast_read_done.wait()
            else:
                fast_read_done.set()
            return _envelope(scope="invest", data={"assessed_at": "2026-02-04"})

        monkeypatch.setattr(toolset, "_call_read", read)
        slow = asyncio.create_task(toolset.call_tool("data_freshness", "slow", ctx, None))
        await submitted.wait()
        fast = asyncio.create_task(toolset.call_tool("data_freshness", "fast", ctx, None))
        first, second = await asyncio.wait_for(asyncio.gather(slow, fast), timeout=1)
        assert [item["fact_slots"][0]["id"] for item in (first, second)] == ["f1", "f2"]

    asyncio.run(scenario())


def test_chat_only_minting_via_role_toolset_and_real_fixture_tools(tmp_path: Path) -> None:
    store = ArtifactStore(tmp_path)
    publication(store, invest_total=1000.657)
    factory = AssistantDepsFactory(store)

    async def invoke(
        toolset: tools.RoleToolset,
        ctx: RunContext[Any],
        name: str,
        raw_args: dict[str, Any],
    ) -> dict[str, Any]:
        tool_map = await toolset.get_tools(ctx)
        tool = tool_map[name]
        validated = tool.args_validator.validate_python(raw_args)
        return await toolset.call_tool(name, validated, ctx, tool)

    async def scenario() -> None:
        base_toolset = tools.build_assistant_toolset()
        chat_deps = factory.for_run("overview", "Europe/London")
        chat_ctx = RunContext(deps=chat_deps, model=TestModel(), usage=RunUsage())

        default_toolset = tools.RoleToolset(base_toolset)
        no_slots = await invoke(
            default_toolset, chat_ctx, "read_portfolio", {"view": "overview", "scope": "invest"}
        )
        assert "fact_slots" not in no_slots
        assert chat_deps.turn_state.facts.slots == {}

        reading_deps = factory.for_run("overview", "Europe/London")
        reading_result = RoleTools.pinned(reading_deps, frozenset({"portfolio_overview"})).read(
            tools.portfolio_overview, {"scope": "invest"}
        )
        assert "fact_slots" not in reading_result
        assert reading_deps.turn_state.facts.slots == {}

        chat_toolset = tools.RoleToolset(base_toolset, mint_facts=True)
        overview = await invoke(
            chat_toolset, chat_ctx, "read_portfolio", {"view": "overview", "scope": "invest"}
        )
        holdings = await invoke(
            chat_toolset,
            chat_ctx,
            "read_portfolio",
            {"view": "holdings", "scope": "invest", "limit": 10},
        )
        detail = await invoke(
            chat_toolset,
            chat_ctx,
            "read_portfolio",
            {"view": "position", "scope": "invest", "ticker": "TEST"},
        )
        performance = await invoke(
            chat_toolset,
            chat_ctx,
            "read_performance",
            {"view": "period", "scope": "invest", "range": "ALL"},
        )

        for envelope in (overview, holdings, detail, performance):
            assert (
                len(json.dumps(envelope, allow_nan=False).encode("utf-8")) <= tools.MAX_RESULT_BYTES
            )

        all_ids = [
            item["id"]
            for envelope in (overview, holdings, detail, performance)
            for item in envelope["fact_slots"]
        ]
        assert all_ids == [f"f{index}" for index in range(1, len(all_ids) + 1)]

        total_entry = next(
            item for item in overview["fact_slots"] if item["field"] == "total_value_gbp"
        )
        total_slot = chat_deps.turn_state.facts.get(total_entry["id"])
        assert total_slot is not None
        assert round(float(total_slot.value), 3) == 1005.657
        assert format_slot_value(total_slot, timezone=LONDON) == "£1,005.66"

    asyncio.run(scenario())


def test_instructions_and_zh_review_doc_include_bilingual_slot_examples() -> None:
    zh_doc = (
        Path(__file__).resolve().parents[3] / "docs" / "architecture" / "maxai-prompt-zh.md"
    ).read_text(encoding="utf-8")

    for text in (INSTRUCTIONS, zh_doc):
        assert "[[f1]]" in text
        assert "[[f2]]" in text
        assert "period_pnl_gbp" in text
        assert "last_observation" in text
        assert "ticker" in text
        assert "current_value_gbp" in text
        assert "FY2026/Q1/H1" in text
    assert "express counts with a slot or words" in INSTRUCTIONS
    assert "计数也用槽位或文字表达" in zh_doc


def _minted_multi_scope_table() -> tuple[FactTable, dict[tuple[str, str], str]]:
    deps = _StubDeps()
    mint_slots(
        deps,
        "portfolio_overview",
        _envelope(
            scope="broker_total",
            data={
                "currency": "GBP",
                "total_value_gbp": 1405.657,
                "components": [
                    {"scope": "invest", "total_value_gbp": 1005.657, "cash_gbp": 100.0},
                    {"scope": "isa", "total_value_gbp": 400.0, "cash_gbp": 8.76},
                ],
            },
        ),
    )
    mint_slots(
        deps,
        "list_holdings",
        _envelope(
            scope="invest",
            data={
                "value_currency": "GBP",
                "items": [{"ticker": "TEST", "scope": "invest", "quantity": 10.0}],
            },
        ),
    )
    by_key = {(slot.scope, slot.field): slot.id for slot in deps.turn_state.facts.slots.values()}
    return deps.turn_state.facts, by_key


def test_split_sentences_en_zh_decimals_and_streaming_boundaries() -> None:
    assert split_sentences("第一句。第二句！第三句？") == (["第一句。", "第二句！", "第三句？"], "")
    assert split_sentences("ISA 为 [[f1]]，高于 Invest 的 [[f2]]。") == (
        ["ISA 为 [[f1]]，高于 Invest 的 [[f2]]。"],
        "",
    )
    assert split_sentences("他说“好了。”下一句。") == (["他说“好了。”", "下一句。"], "")

    s1, rem1 = split_sentences("Your Invest total is [[f1]].\nYour cash is [[f2]].", final=False)
    assert s1 == ["Your Invest total is [[f1]]."]
    assert rem1 == "\nYour cash is [[f2]]."
    s2, rem2 = split_sentences(rem1, final=True)
    assert s2 == ["\nYour cash is [[f2]]."]
    assert rem2 == ""
    assert "".join(s1 + s2) == "Your Invest total is [[f1]].\nYour cash is [[f2]]."

    assert split_sentences("Value is 10.", final=False) == ([], "Value is 10.")
    assert split_sentences("Value is 10.50. Next is 20.75.", final=True) == (
        ["Value is 10.50.", " Next is 20.75."],
        "",
    )
    assert split_sentences("LSE1.L is worth [[f1]]. Next", final=False) == (
        ["LSE1.L is worth [[f1]]."],
        " Next",
    )
    assert split_sentences('He said "Done." Next!', final=False) == (
        ['He said "Done."', " Next!"],
        "",
    )
    assert split_sentences("Trailing without period", final=False) == (
        [],
        "Trailing without period",
    )
    assert split_sentences("Trailing without period", final=True) == (
        ["Trailing without period"],
        "",
    )
    assert split_sentences("First.\n\n", final=True) == (["First."], "")
    assert split_sentences("1. 第一条。\n2. 第二条。", final=True) == (
        ["1. 第一条。", "\n2. 第二条。"],
        "",
    )


@pytest.mark.parametrize(
    ("sentence", "valid"),
    [
        ("{invest} is your ISA total.", False),
        ("{isa}是投资账户的总额。", False),
        ("{total} is your ISA total.", False),
        ("Invest holds {invest} vs ISA, where cash is {isa_cash}.", True),
        ("Invest holds {invest} vs ISA, where cash is {invest_cash}.", False),
        ("ISA holds {isa} compared with Invest, with cash of {invest_cash}.", True),
        ("ISA holds {isa} compared with Invest, with cash of {isa_cash}.", False),
        ("投资账户有 {invest} 高于 ISA，其中现金为 {isa_cash}。", True),
        ("投资账户有 {invest} 高于 ISA，其中现金为 {invest_cash}。", False),
        ("Invest holds {invest} vs ISA, which holds {isa}.", True),
        ("Invest holds {invest} vs ISA, which holds {invest}.", False),
        ("{invest} in Invest vs {isa} in ISA.", True),
        ("{invest} in ISA vs {isa} in Invest.", False),
        ("{invest} in Invest is higher than {isa} in ISA.", True),
        ("Invest holds {invest}, more than ISA.", True),
        ("{invest}是投资账户总额，高于 ISA。", True),
        ("投资账户有 {invest}，而 ISA 暂无持仓。", True),
        ("投资账户有 {invest} 高于 ISA，而 ISA 有 {isa}。", True),
        ("Invest has {invest}, while ISA has no holdings.", True),
        ("{invest} in Invest is more than ISA, which has {isa}.", True),
        ("{invest} 是 ISA 总额，而投资账户暂无持仓。", False),
        ("{invest} in ISA is more than Invest, which has {isa}.", False),
        ("{invest}\nis my ISA total.", False),
        ("{invest} is not the Invest total but the ISA total.", False),
        ("{invest}并非投资账户总额，而是 ISA 总额。", False),
        ("{invest} is the ISA total, less than Invest.", False),
        ("{invest}, more than expected, is my ISA total.", False),
        ("{invest}高于预期，是 ISA 总额。", False),
        ("{invest}是投资账户总额，{isa}是 ISA 总额。", True),
        ("{invest}是 ISA 总额，{isa}也是 ISA 总额。", False),
        ("Invest holds {invest} and ISA holds {isa}.", True),
        ("Invest holds {invest} and ISA, after fees, holds {isa}.", True),
        ("Invest holds {invest} and ISA, after fees, holds {invest}.", False),
        ("Invest holds {invest} and {isa} is in Invest.", False),
        ("{total} across Invest and ISA.", True),
        ("{total} in all investment accounts and {isa} in ISA.", True),
        ("{total} across Invest and ISA, of which {isa} is in ISA.", True),
        ("{total}为投资账户与 ISA 的合计。", True),
        ("The balances are {invest} and {isa}.", True),
    ],
)
def test_explicit_accounts_match_the_amount_in_each_clause(sentence: str, valid: bool) -> None:
    table, by_key = _minted_multi_scope_table()
    text = sentence.format(
        invest=f"[[{by_key['invest', 'total_value_gbp']}]]",
        invest_cash=f"[[{by_key['invest', 'cash_gbp']}]]",
        isa_cash=f"[[{by_key['isa', 'cash_gbp']}]]",
        isa=f"[[{by_key['isa', 'total_value_gbp']}]]",
        total=f"[[{by_key['broker_total', 'total_value_gbp']}]]",
    )
    result = verify_sentence(text, table, turn_scope="invest", locale="en", timezone=LONDON)
    assert result.ok is valid
    if not valid:
        assert result.reason == "scope_mismatch"


def test_verify_sentence_renders_deduplicates_citations_and_allows_safe_prose() -> None:
    table, by_key = _minted_multi_scope_table()
    bt_total = by_key[("broker_total", "total_value_gbp")]
    invest_total = by_key[("invest", "total_value_gbp")]
    isa_cash = by_key[("isa", "cash_gbp")]
    invest_qty = by_key[("invest", "quantity")]

    single = verify_sentence(
        f"Your Invest account total is [[{invest_total}]].",
        table,
        turn_scope="invest",
        locale="en",
        timezone=LONDON,
    )
    assert single.ok is True
    assert single.text == "Your Invest account total is £1,005.66."
    assert single.slot_ids == (invest_total,)
    assert len(single.citations) == 1
    assert single.citations[0].arguments["field"] == "/data/components/0/total_value_gbp"

    repeated = verify_sentence(
        f"Confirmed [[{invest_total}]] (again [[{invest_total}]]).",
        table,
        turn_scope="invest",
        locale="en",
        timezone=LONDON,
    )
    assert repeated.ok is True
    assert repeated.text == "Confirmed £1,005.66 (again £1,005.66)."
    assert repeated.slot_ids == (invest_total,)
    assert len(repeated.citations) == 1

    comparison = verify_sentence(
        f"ISA 为 [[{isa_cash}]]，低于 Invest 的 [[{invest_total}]]。",
        table,
        turn_scope="invest",
        locale="zh",
        timezone=LONDON,
    )
    assert comparison.ok is True
    assert comparison.text == "ISA 为 £8.76（ISA），低于 Invest 的 £1,005.66。"
    assert comparison.slot_ids == (isa_cash, invest_total)
    assert len(comparison.citations) == 2

    matched_two_clause = verify_sentence(
        f"Invest 总值为 [[{invest_total}]]，ISA 现金为 [[{isa_cash}]]。",
        table,
        turn_scope="isa",
        locale="zh",
        timezone=LONDON,
    )
    assert matched_two_clause.ok is True
    assert matched_two_clause.text == "Invest 总值为 £1,005.66（投资账户），ISA 现金为 £8.76。"

    for sentence, locale, expected_text in (
        (f"持有 [[{invest_qty}]] 股", "zh", "持有 10 股"),
        (f"持有[[{invest_qty}]]股", "zh", "持有10股"),
        (f"1. 持有 [[{invest_qty}]] 股。", "zh", "1. 持有 10 股。"),
        (f"全部投资账户总值为 [[{bt_total}]]。", "zh", "全部投资账户总值为 £1,405.66。"),
        (
            f"Invest and ISA together are worth [[{bt_total}]].",
            "en",
            "Invest and ISA together are worth £1,405.66.",
        ),
        (
            f"Invest 与 ISA 合计为 [[{bt_total}]]。",
            "zh",
            "Invest 与 ISA 合计为 £1,405.66。",
        ),
        (f"Invest 和 ISA 共 [[{bt_total}]]。", "zh", "Invest 和 ISA 共 £1,405.66。"),
        (
            f"Invest and ISA combined are [[{bt_total}]].",
            "en",
            "Invest and ISA combined are £1,405.66.",
        ),
        (
            f"Across ISA and Invest, total is [[{bt_total}]].",
            "en",
            "Across ISA and Invest, total is £1,405.66.",
        ),
    ):
        scope = "broker_total" if bt_total in sentence else "invest"
        checked = verify_sentence(sentence, table, turn_scope=scope, locale=locale, timezone=LONDON)
        assert checked.ok is True, (sentence, checked)
        assert checked.text == expected_text

    verb_invest = verify_sentence(
        f"In your ISA, you did not invest more cash: [[{isa_cash}]].",
        table,
        turn_scope="isa",
        locale="en",
        timezone=LONDON,
    )
    assert verb_invest.ok is True
    assert verb_invest.text == "In your ISA, you did not invest more cash: £8.76."

    for safe_prose in (
        "Hi! What would you like to look at?",
        "FY2026",
        "Q1",
        "H1",
        "2026 财年收入保持稳健。",
        "2026财年与 FY2025 Q1 对比。",
        "1. 第一条",
        "2) 第二条",
        "\n1. 第一条说明。",
        "You hold two GBP-denominated funds across FY2026 Q1 and H1.",
        "Profit was one million pounds.",
        "收益率按百分比计算，最近三个月共两笔记录。",
    ):
        checked = verify_sentence(
            safe_prose, table, turn_scope="invest", locale="en", timezone=LONDON
        )
        assert checked.ok is True, (safe_prose, checked)
        assert checked.text == safe_prose
        assert checked.citations == ()
        assert checked.slot_ids == ()


def test_verify_sentence_rejects_slots_literals_and_scope_contradictions() -> None:
    table, by_key = _minted_multi_scope_table()
    bt_total = by_key[("broker_total", "total_value_gbp")]
    invest_total = by_key[("invest", "total_value_gbp")]
    isa_cash = by_key[("isa", "cash_gbp")]
    invest_qty = by_key[("invest", "quantity")]

    cases = [
        ("Your total is [[f999]].", "unknown_slot"),
        ("Your total is [[f0]].", "unknown_slot"),
        (f"Your total is [[{invest_total}.", "malformed_slot"),
        (f"Your total is {invest_total}]].", "malformed_slot"),
        (f"Your total is [[{invest_total}].", "malformed_slot"),
        (f"Your total is [{invest_total}]].", "malformed_slot"),
        (f"Your total is [{invest_total}].", "malformed_slot"),
        ("Your total is [[]].", "malformed_slot"),
        (f"Your total is [[[{invest_total}]].", "malformed_slot"),
        (f"Your total is [[{invest_total}]]].", "malformed_slot"),
        (f"Your total is [[{invest_total}]] and [[f2.", "malformed_slot"),
        (f"Your ISA balance was \u2212[[{isa_cash}]].", "slot_boundary"),
        (f"Your ISA balance was -[[{isa_cash}]].", "slot_boundary"),
        (f"Your ISA balance was +[[{isa_cash}]].", "slot_boundary"),
        (f"[[{isa_cash}]]9", "slot_boundary"),
        (f"9[[{isa_cash}]]", "slot_boundary"),
        (f"Your return is [[{invest_qty}]]%.", "slot_boundary"),
        (f"Your return is [[{invest_qty}]]％.", "slot_boundary"),
        (f"Your cash is £[[{invest_qty}]].", "slot_boundary"),
        (f"Your cash is $[[{invest_qty}]].", "slot_boundary"),
        (f"Value is .[[{invest_qty}]].", "slot_boundary"),
        (f"Value is [[{invest_qty}]].5.", "slot_boundary"),
        (f"Combined [[{invest_total}]][[{isa_cash}]].", "slot_boundary"),
        ("Your total is £1,005.66.", "unverified_number"),
        ("Your loss is \u2212£12.35.", "unverified_number"),
        ("Your balance is $500.", "unverified_number"),
        ("The unit price was 95p.", "unverified_number"),
        ("CZK 500.", "unverified_number"),
        ("Profit was 1 million pounds.", "unverified_number"),
        ("Portfolio return was 4 per cent.", "unverified_number"),
        ("You hold 2 GBP-denominated funds.", "unverified_number"),
        ("Option 1 may differ from the 2nd estimate.", "unverified_number"),
        ("不是行首 1. 第一条。", "unverified_number"),
        ("1.5", "unverified_number"),
        ("95.", "unverified_number"),
        ("12.", "unverified_number"),
        ("余额为三百英镑。", "unverified_number"),
        ("约五十镑。", "unverified_number"),
        ("约一百美元。", "unverified_number"),
        ("约二十欧元。", "unverified_number"),
        ("单价九十五便士。", "unverified_number"),
        ("余额三百元。", "unverified_number"),
        ("涨幅十%。", "unverified_number"),
        ("上升两个百分点。", "unverified_number"),
        ("收益率为百分之十。", "unverified_number"),
        ("收益率为百分之10.5。", "unverified_number"),
        ("The next report is due on 08-Dec-2026.", "unverified_number"),
        ("The next report is due on the 8th of December.", "unverified_number"),
        ("The next report is due on 8/12.", "unverified_number"),
        ("下次财报定于十二月八日。", "unverified_number"),
        ("定于二十号。", "unverified_number"),
        ("As of 2026-02-03.", "unverified_number"),
        ("As of Feb 3, 2026.", "unverified_number"),
        ("As of May 2026.", "unverified_number"),
        ("截至2026年2月3日。", "unverified_number"),
        (f"Your ISA total is [[{invest_total}]].", "scope_mismatch"),
        (f"投资账户现金为 [[{isa_cash}]]。", "scope_mismatch"),
        (f"全部投资账户总值为 [[{invest_total}]]。", "scope_mismatch"),
        (f"Your household total is [[{invest_total}]].", "scope_mismatch"),
        (f"Your CFD balance is [[{invest_total}]].", "scope_mismatch"),
        (f"Invest 总值为 [[{invest_total}]]，Invest 现金为 [[{isa_cash}]]。", "scope_mismatch"),
        (f"ISA 为 [[{invest_total}]]，高于 Invest 的 [[{isa_cash}]]。", "scope_mismatch"),
        (f"ISA is [[{invest_total}]] vs Invest is [[{isa_cash}]].", "scope_mismatch"),
        (f"Your ISA balance is [[{bt_total}]].", "scope_mismatch"),
        (f"Your ISA total is [[{bt_total}]].", "scope_mismatch"),
        (f"ISA 合计为 [[{bt_total}]]。", "scope_mismatch"),
        (f"Invest 共 [[{bt_total}]]。", "scope_mismatch"),
    ]
    for sentence, expected_reason in cases:
        result = verify_sentence(sentence, table, turn_scope="isa", locale="en", timezone=LONDON)
        assert result.ok is False, sentence
        assert result.reason == expected_reason, (sentence, result)
        assert result.text is None
        assert result.citations == ()
        assert result.slot_ids == ()


def test_verify_sentence_bad_sentence_canary_omits_raw_text() -> None:
    table, by_key = _minted_multi_scope_table()
    invest_total = by_key[("invest", "total_value_gbp")]
    canary = "CANARY_SECRET_BAD_SENTENCE_XYZ"
    bad_sentences = [
        (f"{canary} [[f999]].", "unknown_slot"),
        (f"{canary} [[{invest_total}.", "malformed_slot"),
        (f"{canary} \u2212[[{invest_total}]].", "slot_boundary"),
        (f"{canary} £999,999.00.", "unverified_number"),
        (f"{canary} 三百英镑。", "unverified_number"),
        (f"{canary} ISA total [[{invest_total}]].", "scope_mismatch"),
    ]
    for sentence, expected_reason in bad_sentences:
        result = verify_sentence(sentence, table, turn_scope="invest", locale="en", timezone=LONDON)
        assert result.ok is False
        assert result.reason == expected_reason
        assert result.text is None
        assert result.citations == ()
        assert result.slot_ids == ()
        serialized = f"{result!r} {result}"
        assert canary not in serialized
        assert "999,999" not in serialized
        assert "f999" not in serialized
