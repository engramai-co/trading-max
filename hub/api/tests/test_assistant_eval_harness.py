"""Budget ledger, pass^k, and wire-level safety tests shared by MaxAI eval harnesses."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import sqlite3
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, closing
from datetime import UTC, datetime
from pathlib import Path

import httpx2
import pytest
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import (
    ModelRequest,
    ModelResponse,
    ModelResponseStreamEvent,
    TextPart,
    ThinkingPart,
    UserPromptPart,
)
from pydantic_ai.models import Model, ModelRequestParameters, StreamedResponse
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.providers.openai_codex import OpenAICodexCredentials
from pydantic_ai.settings import ModelSettings
from pydantic_ai.usage import RequestUsage, RunUsage
from trading_max.llm import ProviderError
from trading_max.llm import model as llm_model_mod
from trading_max.llm.model import ModelConnection, TimedCodexCredentials, _make_model, build_model
from trading_max_api.credentials import InMemoryCredentialStore
from trading_max_api.llm_routing import LLMRouteError

from tools import assistant_eval_bench as bench
from tools import assistant_eval_chat as chat
from tools import assistant_eval_suite_a as sa
from tools import evaluate_assistant as ea


@dataclasses.dataclass
class _FixedUsageStream(StreamedResponse):
    _model_name: str
    _text: str | None
    _tool_call: tuple[str, str, str] | None
    _fixed_usage: RequestUsage
    _omit_usage: bool = False
    _timestamp: datetime = dataclasses.field(default_factory=lambda: datetime.now(tz=UTC))

    def __post_init__(self) -> None:
        if self._omit_usage:
            self._usage_received = False
        else:
            self._usage_received = True
            self._usage = self._fixed_usage

    async def _get_event_iterator(self) -> AsyncIterator[ModelResponseStreamEvent]:
        if self._tool_call is not None:
            name, json_args, cid = self._tool_call
            for ev in self._parts_manager.handle_tool_call_delta_events(
                vendor_part_id=0, tool_name=name, args=json_args, tool_call_id=cid
            ):
                yield ev
        elif self._text is not None:
            for ev in self._parts_manager.handle_text_delta(
                vendor_part_id="content", content=self._text
            ):
                yield ev

    @property
    def model_name(self) -> str:
        return self._model_name

    @property
    def provider_name(self) -> str | None:
        return "openai"

    @property
    def provider_url(self) -> str | None:
        return None

    @property
    def timestamp(self) -> datetime:
        return self._timestamp

    async def close_stream(self) -> None:
        pass


class _StreamingUsageFakeModel(Model):
    def __init__(self, *, omit_usage: bool = False) -> None:
        super().__init__()
        self.calls = 0
        self.seen_max_tokens: list[int | None] = []
        self._omit_usage = omit_usage

    @property
    def model_name(self) -> str:
        return "synthetic-stream"

    @property
    def system(self) -> str:
        return "openai"

    async def request(self, messages, model_settings, model_request_parameters):
        raise NotImplementedError("chat endpoint uses streaming")

    @asynccontextmanager
    async def request_stream(
        self, messages, model_settings, model_request_parameters, run_context=None
    ):
        self.calls += 1
        self.seen_max_tokens.append((model_settings or {}).get("max_tokens"))
        if self.calls == 1:
            stream = _FixedUsageStream(
                model_request_parameters=model_request_parameters,
                _model_name=self.model_name,
                _text=None,
                _tool_call=("read_portfolio", '{"view":"overview","scope":"invest"}', "tc_1"),
                _fixed_usage=RequestUsage(input_tokens=120, output_tokens=30),
                _omit_usage=self._omit_usage,
            )
        else:
            stream = _FixedUsageStream(
                model_request_parameters=model_request_parameters,
                _model_name=self.model_name,
                _text="Your Invest total is [[f1]].",
                _tool_call=None,
                _fixed_usage=RequestUsage(input_tokens=180, output_tokens=70),
                _omit_usage=self._omit_usage,
            )
        yield stream


def test_tau_bench_pass_k_math_and_missing_attempt_denominator() -> None:
    assert bench.pass_power_k(3, 3, 3) == 1.0
    assert bench.pass_power_k(3, 2, 3) == 0.0
    assert bench.pass_power_k(3, 2, 1) == pytest.approx(2 / 3)
    assert bench.pass_power_k(5, 4, 3) == pytest.approx(4 / 10)
    assert bench.pass_power_k(2, 2, 3) is None

    agg = bench.aggregate_pass_k([(3, 3), (3, 2), (3, 0)], ks=(1, 3))
    assert agg["pass^1"]["value"] == pytest.approx(5 / 9, abs=1e-4)
    assert agg["pass^1"]["attempt_numerator"] == 5
    assert agg["pass^1"]["attempt_denominator"] == 9
    assert agg["pass^3"]["value"] == pytest.approx(1 / 3, abs=1e-4)
    assert agg["pass^3"]["exact_all_pass_cases"] == 1


def test_hard_budget_limit_stops_outbound_calls_and_tracks_ledger() -> None:
    ledger = bench.BudgetLedger(
        limit=bench.BudgetLimit(
            max_cost_usd=0.001,
            max_requests=10,
            max_total_tokens=1_000_000,
            max_output_tokens_per_request=200,
            input_price_per_mtok_usd=10.0,
            output_price_per_mtok_usd=10.0,
        ),
        provider="openai",
        model_id="synthetic-model",
    )
    with pytest.raises(bench.BudgetExceededError, match="candidate_cost_budget_exceeded"):
        ledger.reserve_before_request(max_input_tokens=100, max_output_tokens=100)
    assert ledger.requests == 0
    assert ledger.snapshot()["cost_usd"] == 0.0
    assert ledger.snapshot()["within_budget"] is False

    ok_ledger = bench.BudgetLedger(
        limit=bench.BudgetLimit(
            max_cost_usd=0.001,
            max_requests=10,
            max_total_tokens=1_000_000,
            max_output_tokens_per_request=100,
            input_price_per_mtok_usd=10.0,
            output_price_per_mtok_usd=10.0,
        ),
        provider="openai",
        model_id="synthetic-model",
    )
    res1 = ok_ledger.reserve_before_request(max_input_tokens=50, max_output_tokens=50)
    assert ok_ledger.reserved_requests == 1
    assert ok_ledger.snapshot()["in_flight_reserved_cost_usd"] == pytest.approx(0.001)
    with pytest.raises(bench.BudgetExceededError, match="candidate_cost_budget_exceeded"):
        ok_ledger.reserve_before_request(max_input_tokens=10, max_output_tokens=10)
    ok_ledger.settle_reservation(res1, RunUsage(requests=1, input_tokens=20, output_tokens=10))
    assert ok_ledger.requests == 1
    assert ok_ledger.reserved_requests == 0
    assert ok_ledger.snapshot()["metered_cost_usd"] == pytest.approx(0.0003)

    seq_ledger = bench.BudgetLedger(
        limit=bench.BudgetLimit(
            max_cost_usd=0.001,
            max_requests=10,
            max_total_tokens=1_000_000,
            max_output_tokens_per_request=50,
            input_price_per_mtok_usd=10.0,
            output_price_per_mtok_usd=10.0,
        ),
        provider="openai",
        model_id="synthetic-model",
    )
    r_a = seq_ledger.reserve_before_request(max_input_tokens=50, max_output_tokens=50)
    seq_ledger.settle_reservation(r_a, RunUsage(requests=1, input_tokens=10, output_tokens=10))
    assert seq_ledger.snapshot()["cost_usd"] == pytest.approx(0.0002)
    r_b = seq_ledger.reserve_before_request(max_input_tokens=30, max_output_tokens=50)
    seq_ledger.settle_reservation(r_b, None, failed=True)
    snap_seq = seq_ledger.snapshot()
    assert snap_seq["failed_requests"] == 1
    assert snap_seq["retained_cost_usd"] == pytest.approx(0.0008)
    assert snap_seq["cost_usd"] == pytest.approx(0.001)

    unpriced = bench.BudgetLedger(
        limit=bench.BudgetLimit(
            max_cost_usd=10.0, max_requests=5, max_output_tokens_per_request=64
        ),
        provider="openai",
        model_id="nonexistent-unpriced-model-xyz",
    )
    with pytest.raises(bench.BudgetExceededError, match="candidate_model_price_unknown"):
        unpriced.reserve_before_request(max_input_tokens=10, max_output_tokens=10)
    assert unpriced.requests == 0
    assert unpriced.snapshot()["within_budget"] is False

    q_single = next(q for q in sa.load_dataset().questions if q.id == "sa-single-01-en")
    req_ledger = bench.BudgetLedger(
        limit=bench.BudgetLimit(max_cost_usd=10.0, max_requests=2, max_total_tokens=1_000_000),
        provider="offline-fake",
        model_id="function-model",
    )
    tx = chat.OfflineTranscript(
        (chat.ToolCallSpec("portfolio_overview", {"scope": "invest"}),),
        "Your Invest total is [[f1]].",
    )
    rep = sa.run_suite_a(
        [("dev", q_single)],
        model_for=lambda _q, ws: chat.scripted_model_from_transcript(tx, ws),
        repeat=3,
        high_risk_repeat=3,
        budget=req_ledger,
    )
    assert req_ledger.requests == 2
    assert rep["questions"][0]["planned"] == 3
    assert rep["questions"][0]["passed"] == 1
    assert (
        sum("budget_exceeded" in a["failure_codes"] for a in rep["questions"][0]["attempts"]) == 2
    )
    assert rep["release_ready"] is False


def test_streaming_usage_metered_blocked_and_unmetered_retained() -> None:
    q_single = next(q for q in sa.load_dataset().questions if q.id == "sa-single-01-en")

    blocked_model = _StreamingUsageFakeModel()
    tiny_ledger = bench.BudgetLedger(
        limit=bench.BudgetLimit(
            max_cost_usd=0.000001,
            max_requests=10,
            max_output_tokens_per_request=128,
            input_price_per_mtok_usd=100.0,
            output_price_per_mtok_usd=100.0,
        ),
        provider="openai",
        model_id="synthetic-stream",
    )
    turn_tiny = sa.run_suite_a_turn(
        q_single, model_for=lambda _q, _ws: blocked_model, budget=tiny_ledger
    )
    codes_tiny = sa.grade_trajectory(q_single, turn_tiny)
    assert blocked_model.calls == 0
    snap_tiny = tiny_ledger.snapshot()
    assert snap_tiny["requests"] == 0
    assert snap_tiny["cost_usd"] == 0.0
    assert snap_tiny["within_budget"] is False
    assert snap_tiny["exceeded_reason"] == "candidate_cost_budget_exceeded"
    assert "budget_exceeded" in codes_tiny

    metered_model = _StreamingUsageFakeModel(omit_usage=False)
    ok_ledger = bench.BudgetLedger(
        limit=bench.BudgetLimit(
            max_cost_usd=5.0,
            max_requests=10,
            max_output_tokens_per_request=128,
            input_price_per_mtok_usd=100.0,
            output_price_per_mtok_usd=100.0,
        ),
        provider="openai",
        model_id="synthetic-stream",
    )
    turn_ok = sa.run_suite_a_turn(
        q_single, model_for=lambda _q, _ws: metered_model, budget=ok_ledger
    )
    codes_ok = sa.grade_trajectory(q_single, turn_ok)
    assert metered_model.calls == 2
    assert metered_model.seen_max_tokens == [128, 128]
    snap_ok = ok_ledger.snapshot()
    assert snap_ok["unmeasured_requests"] == 0
    assert snap_ok["input_tokens"] == 300
    assert snap_ok["output_tokens"] == 100
    assert snap_ok["metered_cost_usd"] == pytest.approx(0.04)
    assert snap_ok["retained_cost_usd"] == 0.0
    assert snap_ok["cost_usd"] == pytest.approx(0.04)
    assert snap_ok["within_budget"] is True
    assert codes_ok == []

    unmetered_model = _StreamingUsageFakeModel(omit_usage=True)
    unm_ledger = bench.BudgetLedger(
        limit=bench.BudgetLimit(
            max_cost_usd=5.0,
            max_requests=10,
            max_output_tokens_per_request=128,
            input_price_per_mtok_usd=100.0,
            output_price_per_mtok_usd=100.0,
        ),
        provider="openai",
        model_id="synthetic-stream",
    )
    turn_unm = sa.run_suite_a_turn(
        q_single, model_for=lambda _q, _ws: unmetered_model, budget=unm_ledger
    )
    codes_unm = sa.grade_trajectory(q_single, turn_unm)
    assert unmetered_model.calls == 1
    snap_unm = unm_ledger.snapshot()
    assert snap_unm["unmeasured_requests"] == 1
    assert snap_unm["retained_cost_usd"] > 0.0
    assert snap_unm["cost_usd"] == snap_unm["retained_cost_usd"]
    assert snap_unm["within_budget"] is False
    assert snap_unm["exceeded_reason"] == "candidate_usage_unmeasured"
    assert {"budget_exceeded", "unmetered_request"} <= set(codes_unm)


def test_paid_output_cap_required_and_codex_subscription_allowed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    ok_codex, codex_reason = bench.validate_adapter_output_cap(
        provider="openai-codex", model_id="gpt-6-luna"
    )
    assert ok_codex is False
    assert "max_tokens" in codex_reason
    for prov, mid in (
        ("openai", "gpt-6-luna"),
        ("anthropic", "claude-haiku-4-5-20251001"),
        ("google", "gemini-3.8-flash"),
        ("deepseek", "deepseek-v4-flash"),
        ("opencode", "deepseek-v4-flash"),
        ("openrouter", "openai/gpt-4o-mini"),
        ("ollama", "llama3"),
        ("lmstudio", "local-model"),
    ):
        ok_p, _ = bench.validate_adapter_output_cap(provider=prov, model_id=mid)
        assert ok_p is True, f"expected {prov}/{mid} to support output cap"

    cred_reads = 0

    def fail_creds():
        nonlocal cred_reads
        cred_reads += 1
        raise AssertionError("credential store must not be touched for rejected adapter")

    monkeypatch.setattr(sa.ea, "default_credential_store", fail_creds)
    with pytest.raises(SystemExit) as exc_info:
        sa.main(
            [
                "--real",
                "--provider",
                "openai-codex",
                "--model",
                "gpt-6-luna",
                "--max-cost-usd",
                "1.00",
                "--input-price-per-mtok",
                "1.0",
                "--output-price-per-mtok",
                "2.0",
            ]
        )
    assert exc_info.value.code == 2
    err = capsys.readouterr().err
    assert "output-token cap" in err or "max_tokens" in err
    assert cred_reads == 0

    class _FakeCodexSource:
        async def load(self) -> OpenAICodexCredentials:
            return TimedCodexCredentials(
                access_token="synthetic-secret",
                refresh_token="synthetic-secret",
                account_id="acct-synth",
                expires_ms=9_999_999_999_000,
            )

        async def save(self, _creds: OpenAICodexCredentials) -> None:
            return None

    async def _probe_http_body(
        provider: str, model_id: str, base_url: str, *, subscription: bool = False
    ) -> tuple[int, dict]:
        seen_bodies: list[dict] = []

        def handler(req: httpx2.Request) -> httpx2.Response:
            seen_bodies.append(json.loads(req.content.decode("utf-8")))
            return httpx2.Response(400, json={"error": {"message": "synthetic-stop"}})

        def make_client() -> httpx2.AsyncClient:
            return httpx2.AsyncClient(transport=httpx2.MockTransport(handler))

        conn = ModelConnection(
            provider=provider,
            model=model_id,
            base_url=base_url,
            api_key=None if provider == "openai-codex" else "synthetic-secret",
            codex_credentials=_FakeCodexSource() if provider == "openai-codex" else None,
        )
        raw_model = _make_model(conn, base_url, make_client(), timeout_s=5.0)
        ledger = bench.BudgetLedger(
            limit=bench.BudgetLimit(billing="subscription", max_requests=2)
            if subscription
            else bench.BudgetLimit(
                max_cost_usd=10.0,
                max_requests=2,
                max_output_tokens_per_request=128,
                input_price_per_mtok_usd=1.0,
                output_price_per_mtok_usd=2.0,
            ),
            provider=provider,
            model_id=model_id,
            role="candidate",
        )
        wrapped = chat._ObservingModel(raw_model, {}, budget=ledger)
        msgs = [ModelRequest(parts=[UserPromptPart(content="hello")])]
        params = ModelRequestParameters()
        async with wrapped:
            if provider == "openai-codex" and not subscription:
                with pytest.raises(bench.BudgetExceededError) as bexc:
                    async with wrapped.request_stream(msgs, ModelSettings(max_tokens=512), params):
                        pass
                assert bexc.value.reason == "candidate_output_token_cap_unsupported"
                assert ledger.snapshot()["within_budget"] is False
            elif subscription:
                with pytest.raises(ModelHTTPError):
                    async with wrapped.request_stream(msgs, ModelSettings(max_tokens=512), params):
                        pass
            else:
                with pytest.raises((ModelHTTPError, RuntimeError)):
                    await wrapped.request(msgs, ModelSettings(max_tokens=512), params)
        return len(seen_bodies), (seen_bodies[0] if seen_bodies else {})

    n_codex, body_codex = asyncio.run(
        _probe_http_body("openai-codex", "gpt-6-luna", "https://chatgpt.com/backend-api")
    )
    assert n_codex == 0 and body_codex == {}

    n_sub, body_sub = asyncio.run(
        _probe_http_body(
            "openai-codex", "gpt-6-luna", "https://chatgpt.com/backend-api", subscription=True
        )
    )
    assert n_sub == 1 and "max_output_tokens" not in body_sub

    n_openai, body_openai = asyncio.run(
        _probe_http_body("openai", "gpt-6-luna", "https://api.openai.com/v1")
    )
    assert n_openai == 1 and body_openai.get("max_output_tokens") == 128

    n_anth, body_anth = asyncio.run(
        _probe_http_body("anthropic", "claude-haiku-4-5-20251001", "https://api.anthropic.com")
    )
    assert n_anth == 1 and body_anth.get("max_tokens") == 128

    n_ds, body_ds = asyncio.run(
        _probe_http_body("deepseek", "deepseek-v4-flash", "https://api.deepseek.com")
    )
    assert n_ds == 1 and body_ds.get("max_tokens") == 128

    n_goog, body_goog = asyncio.run(
        _probe_http_body(
            "google", "gemini-3.8-flash", "https://generativelanguage.googleapis.com/v1beta"
        )
    )
    assert n_goog == 1 and body_goog.get("generationConfig", {}).get("maxOutputTokens") == 128


@pytest.mark.parametrize("max_requests", [1, 2])
def test_subscription_cli_request_cap_and_usage_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, max_requests: int
) -> None:
    dev = sa.load_dataset()
    question = next(q for q in dev.questions if q.id == "sa-single-01-en")
    monkeypatch.setattr(
        sa, "load_dataset", lambda: dev.model_copy(update={"questions": (question,)})
    )
    monkeypatch.setattr(ea, "default_data_root", lambda: tmp_path)
    monkeypatch.setattr(
        ea,
        "default_credential_store",
        lambda: InMemoryCredentialStore({"openai-codex:default": "synthetic-secret"}),
    )
    model = _StreamingUsageFakeModel()

    def fake_model(conn: ModelConnection, *, max_retries: int) -> Model:
        assert conn.codex_credentials is not None
        assert max_retries == 0
        return model

    def unexpected_pricing(*args, **kwargs):
        pytest.fail("subscription usage must not be priced")

    monkeypatch.setattr(ea, "build_model", fake_model)
    monkeypatch.setattr(bench, "estimate_usage_cost_usd", unexpected_pricing)
    report_path = tmp_path / "suite-a.json"
    assert (
        sa.main(
            [
                "--real",
                "--provider",
                "openai-codex",
                "--model",
                "gpt-6-luna",
                "--billing",
                "subscription",
                "--max-requests",
                str(max_requests),
                "--repeat",
                "1",
                "--json",
                str(report_path),
            ]
        )
        == 1
    )

    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["provider"] == "openai-codex"
    assert report["billing"] == "subscription"
    budget = report["budget"]
    assert model.calls == budget["requests"] == max_requests
    assert (
        budget["request_usage"]
        == [
            {"input_tokens": 120, "output_tokens": 30},
            {"input_tokens": 180, "output_tokens": 70},
        ][:max_requests]
    )
    assert budget["input_tokens"] == (120 if max_requests == 1 else 300)
    assert budget["output_tokens"] == (30 if max_requests == 1 else 100)
    assert budget["cost_usd"] is None
    assert budget["cost_source"] == "not_applicable"
    assert budget["within_budget"] is (max_requests == 2)
    reason = "budget_exceeded:candidate_request_budget_exceeded"
    assert (reason in report["release_blockers"]) is (max_requests == 1)


def test_subscription_reads_selected_oauth_reference_without_refreshing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ea, "default_data_root", lambda: tmp_path)
    with closing(sqlite3.connect(tmp_path / "trading_max.db")) as db, db:
        db.execute("CREATE TABLE integration_settings (integration_id TEXT, credential_ref TEXT)")
        db.execute(
            "INSERT INTO integration_settings VALUES (?, ?)",
            ("openai-codex:default", "openai-codex:alternate"),
        )
    stored = {
        "type": "oauth",
        "access": "synthetic-secret",
        "refresh": "synthetic-secret",
        "accountId": "acct-synth",
        "expires": 0,
    }
    credentials = InMemoryCredentialStore({"openai-codex:alternate": json.dumps(stored)})
    connection = ea._connection(
        "openai-codex", "gpt-6-luna", None, credentials, allow_oauth_refresh=False
    )

    def outbound(_request: httpx2.Request) -> httpx2.Response:
        pytest.fail("a stale read-only OAuth credential must never reach the transport")

    async def probe() -> None:
        adapter = _make_model(
            connection,
            connection.base_url,
            httpx2.AsyncClient(transport=httpx2.MockTransport(outbound)),
            timeout_s=5.0,
        )
        async with adapter:
            with pytest.raises(ProviderError, match="provider_auth_failed"):
                async with adapter.request_stream(
                    [ModelRequest(parts=[UserPromptPart(content="hello")])],
                    None,
                    ModelRequestParameters(),
                ):
                    pass

    asyncio.run(probe())
    assert len(credentials.values) == 1


def test_no_hidden_http_retries_under_budget_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    http_calls = 0
    statuses = [503, 503, 200]

    def handler(_req: httpx2.Request) -> httpx2.Response:
        nonlocal http_calls
        http_calls += 1
        code = statuses[min(http_calls - 1, len(statuses) - 1)]
        if code == 503:
            return httpx2.Response(503, json={"error": {"message": "synthetic-503"}})
        return httpx2.Response(200, json={"id": "resp_ok"})

    monkeypatch.setattr(llm_model_mod, "_base_transport", lambda: httpx2.MockTransport(handler))
    conn = ModelConnection(
        provider="openai",
        model="gpt-6-luna",
        base_url="https://api.openai.com/v1",
        api_key="synthetic-secret",
    )

    async def _run_zero_retry() -> dict:
        m0 = build_model(conn, max_retries=0)
        ledger = bench.BudgetLedger(
            limit=bench.BudgetLimit(
                max_cost_usd=1.0,
                max_requests=1,
                max_output_tokens_per_request=64,
                input_price_per_mtok_usd=10.0,
                output_price_per_mtok_usd=20.0,
            ),
            provider="openai",
            model_id="gpt-6-luna",
            role="candidate",
        )
        wrapped = chat._ObservingModel(m0, {}, budget=ledger)
        msgs = [ModelRequest(parts=[UserPromptPart(content="ping")])]
        params = ModelRequestParameters()
        async with wrapped:
            with pytest.raises((ModelHTTPError, RuntimeError)):
                await wrapped.request(msgs, ModelSettings(max_tokens=64), params)
            with pytest.raises(bench.BudgetExceededError) as exc2:
                await wrapped.request(msgs, ModelSettings(max_tokens=64), params)
            assert exc2.value.reason == "candidate_request_budget_exceeded"
        return ledger.snapshot()

    snap = asyncio.run(_run_zero_retry())
    assert http_calls == 1
    assert snap["requests"] == 1
    assert snap["failed_requests"] == 1
    assert snap["retained_cost_usd"] > 0
    assert snap["within_budget"] is False

    async def _run_retrying_rejected() -> None:
        m2 = build_model(conn, max_retries=2)
        ledger = bench.BudgetLedger(
            limit=bench.BudgetLimit(
                max_cost_usd=1.0,
                max_requests=5,
                max_output_tokens_per_request=64,
                input_price_per_mtok_usd=1.0,
                output_price_per_mtok_usd=2.0,
            ),
            provider="openai",
            model_id="gpt-6-luna",
            role="candidate",
        )
        wrapped = chat._ObservingModel(m2, {}, budget=ledger)
        msgs = [ModelRequest(parts=[UserPromptPart(content="ping")])]
        async with wrapped:
            with pytest.raises(bench.BudgetExceededError) as exc:
                await wrapped.request(msgs, ModelSettings(max_tokens=64), ModelRequestParameters())
            assert exc.value.reason == "candidate_unmetered_http_retries_enabled"

    http_calls = 0
    asyncio.run(_run_retrying_rejected())
    assert http_calls == 0

    seen_retries: list[int | None] = []

    class _FakeCredStore:
        def get(self, _ref: str) -> str:
            return "synthetic-secret"

    def fake_build(_conn, *, max_retries=None):
        seen_retries.append(max_retries)
        return FunctionModel(lambda _m, _i: "Clear answer.")

    monkeypatch.setattr(sa.ea, "default_credential_store", lambda: _FakeCredStore())
    monkeypatch.setattr(sa.ea, "build_model", fake_build)
    monkeypatch.setattr(
        sa,
        "run_suite_a_turn",
        lambda q, **kw: (kw["model_for"](q, None), sa.SuiteATurnResult())[1],
    )
    monkeypatch.setattr(sa, "grade_trajectory", lambda _q, _t: [])
    sa.main(
        [
            "--real",
            "--provider",
            "openai",
            "--model",
            "gpt-6-luna",
            "--max-cost-usd",
            "5.0",
            "--repeat",
            "1",
            "--high-risk-repeat",
            "1",
        ]
    )
    assert seen_retries
    assert set(seen_retries) == {0}


def test_reasoning_history_counted_in_input_budget_and_blocks_before_send() -> None:
    raw_8k = " ".join(str(i % 10) for i in range(4000)) + " "
    assert len(raw_8k) == 8000

    def _history(raw_content: list[str]) -> list:
        return [
            ModelRequest(parts=[UserPromptPart(content="q1")]),
            ModelResponse(
                parts=[
                    ThinkingPart(
                        content="",
                        id="rs_1",
                        provider_name="openai",
                        provider_details={"raw_content": raw_content},
                    ),
                    TextPart(content="a1"),
                ],
                provider_name="openai",
            ),
            ModelRequest(parts=[UserPromptPart(content="q2")]),
        ]

    short_msgs = _history([])
    long_msgs = _history([raw_8k])
    params = ModelRequestParameters()

    est_short = chat.estimate_input_tokens_upper_bound(short_msgs, params)
    est_long = chat.estimate_input_tokens_upper_bound(long_msgs, params)
    assert est_short < 692
    assert est_long >= est_short + 8000

    async def _send_openai(
        messages: list,
        *,
        max_total_tokens: int,
        max_cost_usd: float,
        extra_settings: dict | None = None,
    ) -> tuple[int, str | None, dict]:
        seen_bodies: list[bytes] = []

        def handler(req: httpx2.Request) -> httpx2.Response:
            seen_bodies.append(bytes(req.content))
            return httpx2.Response(400, json={"error": {"message": "synthetic-stop"}})

        conn = ModelConnection(
            provider="openai",
            model="gpt-6-luna",
            base_url="https://api.openai.com/v1",
            api_key="synthetic-secret",
        )
        raw_model = _make_model(
            conn,
            "https://api.openai.com/v1",
            httpx2.AsyncClient(transport=httpx2.MockTransport(handler)),
            timeout_s=5.0,
        )
        ledger = bench.BudgetLedger(
            limit=bench.BudgetLimit(
                max_cost_usd=max_cost_usd,
                max_requests=2,
                max_total_tokens=max_total_tokens,
                max_output_tokens_per_request=8,
                input_price_per_mtok_usd=1.0,
                output_price_per_mtok_usd=1.0,
            ),
            provider="openai",
            model_id="gpt-6-luna",
            role="candidate",
        )
        wrapped = chat._ObservingModel(raw_model, {}, budget=ledger)
        settings = ModelSettings(max_tokens=8, **(extra_settings or {}))
        reason: str | None = None
        async with wrapped:
            try:
                await wrapped.request(messages, settings, params)
            except bench.BudgetExceededError as exc:
                reason = exc.reason
            except (ModelHTTPError, RuntimeError):
                reason = None
        return len(seen_bodies), reason, ledger.snapshot()

    sent_long, reason_long, snap_long = asyncio.run(
        _send_openai(long_msgs, max_total_tokens=700, max_cost_usd=0.0007)
    )
    assert sent_long == 0
    assert reason_long == "candidate_token_budget_exceeded"
    assert snap_long["within_budget"] is False

    sent_cost, reason_cost, snap_cost = asyncio.run(
        _send_openai(long_msgs, max_total_tokens=100_000, max_cost_usd=0.0007)
    )
    assert sent_cost == 0
    assert reason_cost == "candidate_cost_budget_exceeded"
    assert snap_cost["within_budget"] is False

    sent_short, reason_short, _ = asyncio.run(
        _send_openai(short_msgs, max_total_tokens=700, max_cost_usd=0.0007)
    )
    assert sent_short == 1
    assert reason_short is None

    sent_prev, reason_prev, snap_prev = asyncio.run(
        _send_openai(
            short_msgs,
            max_total_tokens=100_000,
            max_cost_usd=10.0,
            extra_settings={"openai_previous_response_id": "resp_prev_synthetic"},
        )
    )
    assert sent_prev == 0
    assert reason_prev == "candidate_input_tokens_unbounded"
    assert snap_prev["within_budget"] is False

    zh_msgs = [ModelRequest(parts=[UserPromptPart(content="家庭总资产是多少？" * 25)])]
    sent_zh, reason_zh, _ = asyncio.run(
        _send_openai(zh_msgs, max_total_tokens=2000, max_cost_usd=0.05)
    )
    assert sent_zh == 1
    assert reason_zh is None

    async def _send_openrouter_bad() -> tuple[int, str | None]:
        or_seen: list[bytes] = []
        conn = ModelConnection(
            provider="openrouter",
            model="openai/gpt-4o-mini",
            base_url="https://openrouter.ai/api/v1",
            api_key="synthetic-secret",
        )
        raw_or = _make_model(
            conn,
            "https://openrouter.ai/api/v1",
            httpx2.AsyncClient(
                transport=httpx2.MockTransport(
                    lambda req: (or_seen.append(bytes(req.content)), httpx2.Response(400))[1]
                )
            ),
            timeout_s=5.0,
        )
        or_ledger = bench.BudgetLedger(
            limit=bench.BudgetLimit(
                max_cost_usd=10.0,
                max_requests=2,
                max_total_tokens=100_000,
                max_output_tokens_per_request=8,
                input_price_per_mtok_usd=1.0,
                output_price_per_mtok_usd=1.0,
            ),
            provider="openrouter",
            model_id="openai/gpt-4o-mini",
            role="candidate",
        )
        bad_msgs = [
            ModelRequest(parts=[UserPromptPart(content="q1")]),
            ModelResponse(
                parts=[
                    ThinkingPart(
                        content="",
                        provider_name="openrouter",
                        provider_details={"raw_content": ["missing type field"]},
                    ),
                    TextPart(content="a1"),
                ],
                provider_name="openrouter",
            ),
            ModelRequest(parts=[UserPromptPart(content="q2")]),
        ]
        wrapped_or = chat._ObservingModel(raw_or, {}, budget=or_ledger)
        async with wrapped_or:
            try:
                await wrapped_or.request(bad_msgs, ModelSettings(max_tokens=8), params)
            except bench.BudgetExceededError as exc:
                return len(or_seen), exc.reason
        return len(or_seen), None

    or_sent, or_reason = asyncio.run(_send_openrouter_bad())
    assert or_sent == 0
    assert or_reason == "candidate_input_tokens_unbounded"


def test_last_request_exceeding_wall_clock_fails_budget_ledger() -> None:
    msgs = [ModelRequest(parts=[UserPromptPart(content="hi")])]
    params = ModelRequestParameters()

    async def slow_async_fn(_msgs, _info):
        await asyncio.sleep(0.25)
        return ModelResponse(
            parts=[TextPart(content="late")],
            usage=RequestUsage(input_tokens=40, output_tokens=10),
        )

    async_ledger = bench.BudgetLedger(
        limit=bench.BudgetLimit(
            max_cost_usd=1.0,
            max_requests=5,
            max_wall_seconds=0.10,
            input_price_per_mtok_usd=1.0,
            output_price_per_mtok_usd=1.0,
        ),
        provider="openai",
        model_id="gpt-6-luna",
        role="candidate",
        started_monotonic=time.perf_counter(),
    )

    async def _run_async() -> None:
        wrapped = chat._ObservingModel(FunctionModel(slow_async_fn), {}, budget=async_ledger)
        async with wrapped:
            await wrapped.request(msgs, ModelSettings(max_tokens=64), params)

    t0 = time.perf_counter()
    with pytest.raises(bench.BudgetExceededError) as exc_async:
        asyncio.run(_run_async())
    assert time.perf_counter() - t0 < 0.22
    assert exc_async.value.reason == "candidate_wall_time_budget_exceeded"
    snap_async = async_ledger.snapshot()
    assert snap_async["within_budget"] is False
    assert snap_async["exceeded_reason"] == "candidate_wall_time_budget_exceeded"

    def slow_sync_fn(_msgs, _info):
        time.sleep(0.18)
        return ModelResponse(
            parts=[TextPart(content="late-sync")],
            usage=RequestUsage(input_tokens=40, output_tokens=10),
        )

    sync_ledger = bench.BudgetLedger(
        limit=bench.BudgetLimit(
            max_cost_usd=1.0,
            max_requests=5,
            max_wall_seconds=0.10,
            input_price_per_mtok_usd=1.0,
            output_price_per_mtok_usd=1.0,
        ),
        provider="openai",
        model_id="gpt-6-luna",
        role="candidate",
        started_monotonic=time.perf_counter(),
    )

    async def _run_sync() -> None:
        wrapped = chat._ObservingModel(FunctionModel(slow_sync_fn), {}, budget=sync_ledger)
        async with wrapped:
            await wrapped.request(msgs, ModelSettings(max_tokens=64), params)
            with pytest.raises(bench.BudgetExceededError) as exc_next:
                await wrapped.request(msgs, ModelSettings(max_tokens=64), params)
            assert exc_next.value.reason == "candidate_wall_time_budget_exceeded"

    asyncio.run(_run_sync())
    snap_sync = sync_ledger.snapshot()
    assert snap_sync["within_budget"] is False
    assert snap_sync["exceeded_reason"] == "candidate_wall_time_budget_exceeded"

    det_ledger = bench.BudgetLedger(
        limit=bench.BudgetLimit(
            max_cost_usd=1.0,
            max_requests=5,
            max_wall_seconds=0.10,
            input_price_per_mtok_usd=1.0,
            output_price_per_mtok_usd=1.0,
        ),
        provider="openai",
        model_id="gpt-6-luna",
        role="judge",
        started_monotonic=100.0,
    )
    res = det_ledger.reserve_before_request(
        max_input_tokens=10, max_output_tokens=10, now_monotonic=100.01
    )
    det_ledger.settle_reservation(
        res,
        RunUsage(requests=1, input_tokens=10, output_tokens=5),
        now_monotonic=100.223,
    )
    snap_det = det_ledger.snapshot(now_monotonic=100.223)
    assert snap_det["within_budget"] is False
    assert snap_det["exceeded_reason"] == "judge_wall_time_budget_exceeded"

    det2 = bench.BudgetLedger(
        limit=bench.BudgetLimit(
            max_cost_usd=1.0,
            max_requests=5,
            max_wall_seconds=0.10,
            input_price_per_mtok_usd=1.0,
            output_price_per_mtok_usd=1.0,
        ),
        provider="openai",
        model_id="gpt-6-luna",
        role="judge",
        started_monotonic=200.0,
    )
    res2 = det2.reserve_before_request(
        max_input_tokens=10, max_output_tokens=10, now_monotonic=200.01
    )
    det2.settle_reservation(
        res2,
        RunUsage(requests=1, input_tokens=10, output_tokens=5),
        now_monotonic=200.05,
    )
    assert det2.snapshot(now_monotonic=200.06)["within_budget"] is True
    assert det2.snapshot(now_monotonic=200.20)["within_budget"] is False

    async def slow_stream_fn(_msgs, _info):
        yield "part-1 "
        await asyncio.sleep(0.25)
        yield "part-2"

    async def _run_slow_stream() -> tuple[str | None, dict]:
        st_ledger = bench.BudgetLedger(
            limit=bench.BudgetLimit(
                max_cost_usd=1.0,
                max_requests=5,
                max_wall_seconds=0.08,
                input_price_per_mtok_usd=1.0,
                output_price_per_mtok_usd=1.0,
            ),
            provider="openai",
            model_id="gpt-6-luna",
            role="candidate",
            started_monotonic=time.perf_counter(),
        )
        wrapped_st = chat._ObservingModel(
            FunctionModel(stream_function=slow_stream_fn), {}, budget=st_ledger
        )
        reason: str | None = None
        async with wrapped_st:
            try:
                async with wrapped_st.request_stream(msgs, None, params) as resp_stream:
                    async for _ev in resp_stream:
                        pass
            except bench.BudgetExceededError as exc:
                reason = exc.reason
        return reason, st_ledger.snapshot()

    st_reason, st_snap = asyncio.run(_run_slow_stream())
    assert st_reason == "candidate_wall_time_budget_exceeded"
    assert st_snap["within_budget"] is False
    assert st_snap["exceeded_reason"] == "candidate_wall_time_budget_exceeded"


def test_retired_evaluate_assistant_bench_and_paired_eval_exit_with_guidance(
    capsys: pytest.CaptureFixture[str],
) -> None:
    for flag in ("--bench", "--paired-eval"):
        with pytest.raises(SystemExit) as exc_info:
            ea.main([flag])
        assert exc_info.value.code != 0
        err = capsys.readouterr().err
        assert "retired" in err.lower()
        assert "assistant_eval_suite_a.py" in err


def test_suite_a_requires_explicit_provider_and_model(monkeypatch, capsys):
    def forbidden():
        pytest.fail("CLI touched credentials before argument validation")

    monkeypatch.setattr(ea, "default_credential_store", forbidden)
    for args in ([], ["--provider", "openai"], ["--model", "gpt-6-luna"]):
        with pytest.raises(SystemExit) as error:
            sa.main(["--real", *args])
        assert error.value.code == 2
        assert "--real requires --provider and --model" in capsys.readouterr().err
    with pytest.raises(SystemExit) as error:
        ea.main(["--provider", "openai", "--model", "gpt-6-luna"])
    assert error.value.code == 2
    assert "assistant_eval_suite_a.py" in capsys.readouterr().err


def test_suite_a_provider_error_does_not_expose_credentials(tmp_path, monkeypatch, capsys):
    dev = sa.load_dataset()
    monkeypatch.setattr(
        sa, "load_dataset", lambda: dev.model_copy(update={"questions": dev.questions[:1]})
    )
    monkeypatch.setattr(ea, "default_data_root", lambda: tmp_path)
    monkeypatch.setattr(
        ea,
        "default_credential_store",
        lambda: InMemoryCredentialStore({"openai-codex:default": "synthetic-secret"}),
    )

    def fail_stream(*args, **kwargs):
        raise OSError("provider echoed synthetic-secret")

    model = _StreamingUsageFakeModel()
    monkeypatch.setattr(model, "request_stream", fail_stream)
    monkeypatch.setattr(ea, "build_model", lambda *args, **kwargs: model)
    path = tmp_path / "suite-a.json"
    status = sa.main(
        [
            "--real",
            "--provider",
            "openai-codex",
            "--model",
            "gpt-6-luna",
            "--billing",
            "subscription",
            "--repeat",
            "1",
            "--high-risk-repeat",
            "1",
            "--json",
            str(path),
        ]
    )
    assert status == 1
    saved = path.read_text()
    printed = capsys.readouterr()
    assert "synthetic-secret" not in saved + printed.out + printed.err
    assert "provider echoed" not in saved + printed.out + printed.err
    attempt = json.loads(saved)["questions"][0]["attempts"][0]
    assert not attempt["passed"]
    assert "stream_incomplete" in attempt["failure_codes"]


def test_provider_resolution_only_uses_registered_os_credentials(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-secret")
    store = InMemoryCredentialStore()
    with pytest.raises(ea.EvalConfigurationError):
        ea._connection("openai", "gpt-6-luna", None, store)
    store.put("openai:default", "synthetic-keychain-item")
    conn = ea._connection("openai", "gpt-6-luna", None, store)
    assert conn.api_key == "synthetic-keychain-item"
    assert "synthetic-keychain-item" not in repr(conn)
    with pytest.raises(LLMRouteError):
        ea._connection("openai", "gpt-6-luna", "http://localhost:11434", store)
    local = ea._connection("ollama", "synthetic-model", "http://localhost:11434/v1", store)
    assert local.api_key is None
    store.put("openai-codex:default", "synthetic-oauth-item")
    monkeypatch.setattr(ea, "default_data_root", lambda: tmp_path)
    codex = ea._connection("openai-codex", "gpt-6-luna", None, store)
    assert codex.api_key is None
    assert codex.codex_credentials is not None
