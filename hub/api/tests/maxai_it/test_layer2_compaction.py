"""Layer 2 32-turn token-triggered compaction and branch-edit integration tests."""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from trading_max_api.agent import runtime as agent_runtime
from trading_max_api.agent import tools as agent_tools

from tools.assistant_eval_fixture import PUBLISHED_AT
from tools.assistant_fixture import publication

from .harness import MaxAIHarness
from .openai_stub import (
    CapturedStubRequest,
    LocalOpenAIStub,
    StubDynamicResponse,
    StubHttpError,
    StubTextStream,
    StubToolCall,
    StubToolCallsStream,
)

WIRE_WINDOW = 22_000


def _wire_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


def _wire_tokens(text: str) -> int:
    if not text:
        return 0
    raw = text.encode("utf-8")
    ascii_bytes = sum(1 for byte in raw if byte < 128)
    return (2 * ascii_bytes + 3 * (len(raw) - ascii_bytes) + 5) // 6


def _user_segments(messages: list[dict[str, Any]]) -> list[str]:
    segments: list[str] = []
    for msg in messages:
        if msg.get("role") != "user":
            continue
        content = msg.get("content")
        if isinstance(content, str):
            segments.append(content)
        elif isinstance(content, list):
            for item in content:
                if isinstance(item, dict) and isinstance(item.get("text"), str):
                    segments.append(item["text"])
                else:
                    segments.append(_wire_json(item))
    return segments


def _message_wire_text(msg: dict[str, Any]) -> str:
    parts: list[str] = []
    content = msg.get("content")
    if isinstance(content, str):
        parts.append(content)
    elif isinstance(content, list):
        for item in content:
            if isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
            else:
                parts.append(_wire_json(item))
    for call in msg.get("tool_calls") or ():
        fn = call.get("function") if isinstance(call, dict) else None
        if isinstance(fn, dict):
            parts.append(f"{fn.get('name', '')}{fn.get('arguments', '')}")
    return "".join(parts)


def _estimate_wire_input_tokens(json_body: dict[str, Any]) -> int:
    messages = json_body.get("messages") or []
    tools = json_body.get("tools") or []
    schema_tokens = _wire_tokens(_wire_json(tools))
    msg_tokens = sum(8 + _wire_tokens(_message_wire_text(msg)) for msg in messages)
    return 512 + schema_tokens + msg_tokens


def _assert_wire_tool_pairing(messages: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    called_ids: list[str] = []
    tool_msgs: dict[str, dict[str, Any]] = {}
    for msg in messages:
        if msg.get("role") == "assistant" and msg.get("tool_calls"):
            for call in msg["tool_calls"]:
                called_ids.append(call["id"])
        elif msg.get("role") == "tool":
            tool_msgs[msg["tool_call_id"]] = msg
    assert len(called_ids) == len(set(called_ids))
    assert set(called_ids) == set(tool_msgs)
    return tool_msgs


def _publish_bilingual_snapshots(harness: MaxAIHarness, count: int) -> list[str]:
    snapshots: list[str] = []
    for idx in range(count):
        canary = f"SYNTH32_SNAP_{idx:02d}"
        manifest = publication(
            harness.workspace.store,
            invest_total=1200.0 + idx * 300.0,
            created_at=PUBLISHED_AT + timedelta(minutes=idx),
            extra_artifacts={
                agent_tools.FUNDAMENTALS: {
                    "rows": [
                        {
                            "ticker": "TEST",
                            "currency": "USD",
                            "name": f"Synthetic Bilingual {idx:02d}",
                            "sector": "Technology",
                            "metrics": {
                                "canary": canary,
                                "longSyntheticStatements": [
                                    {
                                        "date": f"2026-03-{i + 1:02d}",
                                        "description": f"{canary}_ITEM_{i}_"
                                        + ("财报现金流分析" * 45),
                                    }
                                    for i in range(3)
                                ],
                            },
                        }
                    ]
                }
            },
        )
        snapshots.append(manifest.run_id)
    return snapshots


def _turn_specs() -> list[tuple[str, str, dict[str, Any]]]:
    specs: list[tuple[str, str, dict[str, Any]]] = []
    for turn in range(1, 33):
        scope = "invest" if turn % 2 == 1 else "isa"
        if turn == 31:
            ctx = {"page": "holdings", "scope": scope, "timezone": "Europe/London"}
            prompt = (
                "MARKER_T31 第31轮跨快照对比：这次和上次相比有什么差异？ Turn 31 comparison check."
            )
        elif turn == 32:
            ctx = {"page": "holdings", "scope": scope, "timezone": "Europe/London"}
            prompt = (
                "MARKER_T32 第32轮跨账户核对：请结合当前页面对比总市值与现金。 Turn 32 page check."
            )
        elif turn % 3 == 0:
            ctx = {
                "page": "research",
                "ticker": "TEST",
                "lens": "fundamentals",
                "scope": scope,
                "timezone": "Europe/London",
            }
            prompt = (
                f"MARKER_T{turn:02d} 第{turn:02d}轮双语基本面排查 ({scope})："
                "请核对最新财报摘要与现金流质量评估。"
                f" Turn {turn:02d} research check on TEST."
            )
        else:
            ctx = {"page": "holdings", "scope": scope, "timezone": "Europe/London"}
            prompt = (
                f"MARKER_T{turn:02d} 第{turn:02d}轮账户持仓核对 ({scope})："
                "请比较总市值、可用现金及主要持仓比例变化。"
                f" Turn {turn:02d} portfolio check for {scope}."
            )
        specs.append((f"u{turn:02d}", prompt, ctx))
    return specs


def _make_budgeted_handler(
    *,
    wire_window: int,
    overflow_hits: list[tuple[int, int]],
    request_tokens: list[int],
    counter: list[int],
):
    verbose_cn = "详细复盘说明涵盖估值分位数、成本基准、现金占比、分散度与季度环比变化分析；" * 6

    def handler(
        request: CapturedStubRequest,
    ) -> StubHttpError | StubToolCallsStream | StubTextStream:
        tokens = _estimate_wire_input_tokens(request.json_body)
        request_tokens.append(tokens)
        if tokens + agent_runtime.MAX_OUTPUT_TOKENS > wire_window:
            overflow_hits.append((request.index, tokens))
            return StubHttpError(
                status_code=400,
                body={
                    "error": {
                        "message": (
                            f"This model's maximum context length is {wire_window} tokens. "
                            f"Your messages produced {tokens} tokens."
                        ),
                        "type": "invalid_request_error",
                        "code": "context_length_exceeded",
                    }
                },
            )

        messages = request.json_body.get("messages") or []
        last = messages[-1]
        if last.get("role") == "tool":
            recent_tools: list[dict[str, Any]] = []
            for msg in reversed(messages):
                if msg.get("role") != "tool":
                    break
                raw = msg.get("content")
                recent_tools.append(json.loads(raw) if isinstance(raw, str) else raw)
            ev_ids = ",".join(
                str(item.get("evidence_id", ""))
                for item in reversed(recent_tools)
                if isinstance(item, dict)
            )
            counter[0] += 1
            text = f"核对结论 #{counter[0]} [{ev_ids}]: {verbose_cn} Verified turn output."
            out_tokens = _wire_tokens(text)
            return StubTextStream(
                chunks=(text,),
                usage={
                    "prompt_tokens": tokens,
                    "completion_tokens": out_tokens,
                    "total_tokens": tokens + out_tokens,
                },
            )

        last_user = next(
            _message_wire_text(m) for m in reversed(messages) if m.get("role") == "user"
        )
        if "MARKER_T31" in last_user:
            counter[0] += 1
            text = "第31轮对比说明：按当前页面口径完成对比。"
            out_tokens = _wire_tokens(text)
            return StubTextStream(
                chunks=(text,),
                usage={
                    "prompt_tokens": tokens,
                    "completion_tokens": out_tokens,
                    "total_tokens": tokens + out_tokens,
                },
            )

        counter[0] += 1
        call_seq = counter[0]
        if (
            "read_research_lens"
            in {
                item["function"]["name"]
                for item in (request.json_body.get("tools") or [])
                if item.get("type") == "function"
            }
            and "基本面" in last_user
        ):
            return StubToolCallsStream(
                calls=(
                    StubToolCall(
                        "read_research_lens",
                        {"ticker": "TEST", "lens": "fundamentals"},
                        tool_call_id=f"call_32_{call_seq}",
                    ),
                )
            )
        if "(isa)" in last_user:
            scope = "isa"
        elif "(invest)" in last_user:
            scope = "invest"
        else:
            system_text = "\n".join(
                _message_wire_text(m) for m in messages if m.get("role") in {"system", "developer"}
            )
            scope = "isa" if "the isa account scope" in system_text else "invest"
        return StubToolCallsStream(
            calls=(
                StubToolCall(
                    "portfolio_overview",
                    {"scope": scope},
                    tool_call_id=f"call_32_{call_seq}_a",
                ),
                StubToolCall(
                    "list_holdings",
                    {"scope": scope},
                    tool_call_id=f"call_32_{call_seq}_b",
                ),
            )
        )

    return handler


def test_layer2_32_turns_mx27a_only_hits_400_while_compaction_completes_all_and_handles_branch_edit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        turns = _turn_specs()

        control_overflow: list[tuple[int, int]] = []
        control_tokens: list[int] = []
        control_seq = [0]
        control_handler = _make_budgeted_handler(
            wire_window=WIRE_WINDOW,
            overflow_hits=control_overflow,
            request_tokens=control_tokens,
            counter=control_seq,
        )
        control_stub = LocalOpenAIStub([StubDynamicResponse(control_handler) for _ in range(120)])
        original_prepare = agent_runtime.CompactContext.prepare_model_request

        async def bypass_compaction(self, ctx, request_context):
            return request_context

        monkeypatch.setattr(
            agent_runtime.CompactContext, "prepare_model_request", bypass_compaction
        )
        control_rejected_at: int | None = None
        async with (
            control_stub,
            MaxAIHarness(
                tmp_path / "control_mx27a_only",
                local_stub=control_stub,
                model_context_window=WIRE_WINDOW,
            ) as harness_ctrl,
        ):
            snaps_ctrl = _publish_bilingual_snapshots(harness_ctrl, 4)
            for idx, (mid, prompt, ctx) in enumerate(turns, start=1):
                turn = await harness_ctrl.chat(
                    "l2-32-control",
                    prompt,
                    message_id=mid,
                    context={**ctx, "snapshotId": snaps_ctrl[(idx - 1) % len(snaps_ctrl)]},
                )
                if turn.errors():
                    control_rejected_at = idx
                    assert [e.get("errorText") for e in turn.errors()] == [
                        "assistant_context_too_long"
                    ]
                    assert control_overflow
                    break
        assert control_rejected_at is not None
        assert 5 <= control_rejected_at <= 32

        monkeypatch.setattr(agent_runtime.CompactContext, "prepare_model_request", original_prepare)

        comp_overflow: list[tuple[int, int]] = []
        comp_tokens: list[int] = []
        comp_seq = [0]
        comp_handler = _make_budgeted_handler(
            wire_window=WIRE_WINDOW,
            overflow_hits=comp_overflow,
            request_tokens=comp_tokens,
            counter=comp_seq,
        )
        comp_stub = LocalOpenAIStub([StubDynamicResponse(comp_handler) for _ in range(160)])
        async with (
            comp_stub,
            MaxAIHarness(
                tmp_path / "treatment_mx27b",
                local_stub=comp_stub,
                model_context_window=WIRE_WINDOW,
            ) as harness,
        ):
            snapshots = _publish_bilingual_snapshots(harness, 4)
            for idx, (mid, prompt, ctx) in enumerate(turns, start=1):
                turn_res = await harness.chat(
                    "l2-32-compact",
                    prompt,
                    message_id=mid,
                    context={**ctx, "snapshotId": snapshots[(idx - 1) % len(snapshots)]},
                )
                assert turn_res.status_code == 200
                assert turn_res.errors() == []
                assert turn_res.done_at_end is True

            assert comp_overflow == []
            assert max(comp_tokens) + agent_runtime.MAX_OUTPUT_TOKENS <= WIRE_WINDOW

            final_req = comp_stub.requests[-1]
            final_msgs = final_req.json_body["messages"]
            wire_tools = _assert_wire_tool_pairing(final_msgs)
            assert len(wire_tools) == 2
            assert all(
                agent_runtime._TRIMMED_TOOL_PREFIX not in str(msg.get("content", ""))
                for msg in wire_tools.values()
            )
            final_user_segments = _user_segments(final_msgs)
            summary_msgs = [
                text for text in final_user_segments if agent_runtime._SUMMARY_PREFIX in text
            ]
            assert len(summary_msgs) == 1
            summary = summary_msgs[0]
            assert "Evidence citations" in summary
            assert "scope=invest" in summary
            assert "scope=isa" in summary
            assert "tool=read_research_lens" in summary
            assert "tool=portfolio_overview" in summary
            assert "核对结论 #" not in summary
            cited_snapshots = {snap for snap in snapshots if f"snapshot={snap}" in summary}
            assert len(cited_snapshots) >= 2
            assert "evidence_id=" in summary and "params=(" in summary

            summary_lines = summary.splitlines()
            t31_line = next(line for line in summary_lines if "MARKER_T31" in line)
            t32_line = next(line for line in summary_lines if "MARKER_T32" in line)
            assert f"snapshotId={snapshots[30 % len(snapshots)]}" in t31_line
            assert "scope=invest" in t31_line
            assert f"snapshotId={snapshots[31 % len(snapshots)]}" in t32_line
            assert "scope=isa" in t32_line

            non_summary_users = "\n".join(
                text for text in final_user_segments if agent_runtime._SUMMARY_PREFIX not in text
            )
            assert "MARKER_T31" in non_summary_users
            assert "MARKER_T32" in non_summary_users
            assert "invest" not in non_summary_users.lower()
            assert "isa" not in non_summary_users.lower()
            assert "MARKER_T30" not in non_summary_users
            assert "SYNTH32_SNAP_00_ITEM_" not in final_req.raw_body.decode("utf-8")

            saved = (await harness.get_conversation("l2-32-compact")).json()
            saved_user_texts = [
                part.get("text", "")
                for msg in saved["messages"]
                if msg.get("role") == "user"
                for part in msg.get("parts", [])
                if part.get("type") == "text"
            ]
            for idx in range(1, 33):
                assert any(f"MARKER_T{idx:02d}" in text for text in saved_user_texts)

            req_count_before_edit = len(comp_stub.requests)
            edit_prompt = (
                "BRANCH_EDITED_T26 第26轮分支改写 (invest)："
                "请重算当前投资组合集中度。 Branch edit on u26."
            )
            edited_t26 = await harness.chat(
                "l2-32-compact",
                edit_prompt,
                message_id="u26",
                context={
                    "page": "holdings",
                    "scope": "invest",
                    "snapshotId": snapshots[0],
                    "timezone": "Europe/London",
                },
            )
            assert edited_t26.status_code == 200
            assert edited_t26.errors() == []
            assert edited_t26.done_at_end is True

            edited_wire = json.dumps(
                comp_stub.requests[req_count_before_edit].json_body["messages"]
            )
            assert "MARKER_T27" not in edited_wire
            assert "MARKER_T32" not in edited_wire

            for follow_no, mid in ((27, "u27b"), (28, "u28b"), (29, "u29b")):
                scope = "isa" if follow_no % 2 == 1 else "invest"
                follow = await harness.chat(
                    "l2-32-compact",
                    f"BRANCH_FOLLOW_{mid} 第{follow_no}轮后续 ({scope})。 Follow-up.",
                    message_id=mid,
                    context={
                        "page": "holdings",
                        "scope": scope,
                        "snapshotId": snapshots[follow_no % len(snapshots)],
                        "timezone": "Europe/London",
                    },
                )
                assert follow.status_code == 200
                assert follow.errors() == []
                assert follow.done_at_end is True

            post_branch_segments = _user_segments(comp_stub.requests[-1].json_body["messages"])
            post_branch_summaries = [
                text for text in post_branch_segments if agent_runtime._SUMMARY_PREFIX in text
            ]
            assert len(post_branch_summaries) == 1
            assert "BRANCH_EDITED_T26" in post_branch_summaries[0]
            post_branch_wire = "\n".join(post_branch_segments)
            assert "MARKER_T26" not in post_branch_wire
            assert "MARKER_T32" not in post_branch_wire

            saved_branch = (await harness.get_conversation("l2-32-compact")).json()
            saved_branch_ids = [
                msg.get("id") for msg in saved_branch["messages"] if msg.get("role") == "user"
            ]
            assert "u26" in saved_branch_ids
            assert "u29b" in saved_branch_ids
            assert "u32" not in saved_branch_ids

    asyncio.run(scenario())


def test_layer2_unknown_window_completes_dual_symbol_32nd_turn_and_maps_provider_400(
    tmp_path: Path,
) -> None:
    def _dual_fundamentals_row(ticker: str) -> dict[str, Any]:
        return {
            "ticker": ticker,
            "currency": "USD",
            "name": f"Synthetic {ticker}",
            "sector": "Technology",
            "metrics": {
                "longSyntheticStatements": [
                    {
                        "date": f"2026-04-{i + 1:02d}",
                        "description": f"DUAL_{ticker}_{i}_" + ("财报现金流分析" * 175),
                    }
                    for i in range(8)
                ]
            },
        }

    async def scenario() -> None:
        responses: list[Any] = [
            StubTextStream(
                chunks=(
                    f"Short reply {idx}."
                    if idx < 31
                    else f"Turn {idx} detailed note: " + ("持仓估值与现金流对照分析；" * 120),
                )
            )
            for idx in range(1, 32)
        ]
        responses.append(
            StubToolCallsStream(
                calls=(
                    StubToolCall(
                        "read_research_lens",
                        {"ticker": "TEST", "lens": "fundamentals"},
                        tool_call_id="call_dual_test",
                    ),
                    StubToolCall(
                        "read_research_lens",
                        {"ticker": "FICT", "lens": "fundamentals"},
                        tool_call_id="call_dual_fict",
                    ),
                )
            )
        )

        def verify_dual_continuation(request: CapturedStubRequest) -> StubTextStream:
            msgs = request.json_body.get("messages") or []
            wire_tools = _assert_wire_tool_pairing(msgs)
            assert set(wire_tools) == {"call_dual_test", "call_dual_fict"}
            assert any(agent_runtime._SUMMARY_PREFIX in seg for seg in _user_segments(msgs))
            assert (
                _estimate_wire_input_tokens(request.json_body)
                > agent_runtime.DEFAULT_CONTEXT_WINDOW
            )
            return StubTextStream(chunks=("Verified TEST and FICT fundamentals.",))

        responses.append(StubDynamicResponse(verify_dual_continuation))
        responses.append(
            StubHttpError(
                status_code=400,
                body={
                    "error": {
                        "message": "maximum context length exceeded",
                        "type": "invalid_request_error",
                        "code": "context_length_exceeded",
                    }
                },
            )
        )

        stub = LocalOpenAIStub(responses)
        async with stub, MaxAIHarness(tmp_path / "l2-unknown-win", local_stub=stub) as harness:
            snap = publication(
                harness.workspace.store,
                created_at=PUBLISHED_AT,
                extra_artifacts={
                    agent_tools.FUNDAMENTALS: {
                        "rows": [
                            _dual_fundamentals_row("TEST"),
                            _dual_fundamentals_row("FICT"),
                        ]
                    }
                },
            )
            for idx in range(1, 32):
                t = await harness.chat(
                    "l2-unknown-dual",
                    f"Turn {idx} check.",
                    message_id=f"u{idx:02d}",
                    context={
                        "page": "research",
                        "ticker": "TEST",
                        "lens": "fundamentals",
                        "snapshotId": snap.run_id,
                        "timezone": "Europe/London",
                    },
                )
                assert t.status_code == 200
                assert t.errors() == []
                assert t.done_at_end is True

            turn32 = await harness.chat(
                "l2-unknown-dual",
                "Compare TEST and FICT fundamentals.",
                message_id="u32",
                context={
                    "page": "research",
                    "ticker": "TEST",
                    "lens": "fundamentals",
                    "snapshotId": snap.run_id,
                    "timezone": "Europe/London",
                },
            )
            assert turn32.status_code == 200
            assert turn32.errors() == []
            assert turn32.done_at_end is True
            assert "Verified TEST and FICT fundamentals." in turn32.text()
            assert len(stub.requests) == 33

            before_400 = len(stub.requests)
            mapped_400 = await harness.chat(
                "l2-provider-400",
                "Single turn rejected by provider.",
                message_id="p1",
                context={"page": "holdings", "scope": "invest", "timezone": "Europe/London"},
            )
            assert mapped_400.status_code == 200
            assert [e.get("errorText") for e in mapped_400.errors()] == [
                "assistant_context_too_long"
            ]
            assert len(stub.requests) - before_400 == 1

    asyncio.run(scenario())
