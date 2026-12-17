"""Reserve each provider dispatch against the Hub spending limits."""

from __future__ import annotations

import json
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import NamedTuple

from pydantic_ai.models.wrapper import WrapperModel
from pydantic_ai.usage import RequestUsage

from trading_max.infrastructure.sqlite import SqliteDatabase


class Price(NamedTuple):
    prompt: int
    output: int
    cached: int

    def cost(self, inputs: int, outputs: int, cached: int = 0) -> int:
        return (inputs - cached) * self.prompt + cached * self.cached + outputs * self.output


PRICES = {
    ("openai", "gpt-6-luna"): Price(100, 500, 10),
    ("openai", "gpt-6.2-sol"): Price(2000, 10000, 100),
    ("openai", "gpt-6.2-astra"): Price(8000, 40000, 400),
    ("openai", "gpt-5.4-mini"): Price(750, 4500, 75),
    ("openai", "gpt-5.4"): Price(2500, 15000, 250),
    ("openai", "gpt-4.1-mini"): Price(400, 1600, 100),
    ("anthropic", "claude-haiku-4-5-20251001"): Price(1000, 5000, 100),
    ("anthropic", "claude-haiku-4-5"): Price(1000, 5000, 100),
    ("anthropic", "claude-sonnet-5"): Price(2000, 10000, 200),
    ("anthropic", "claude-fable-5-1"): Price(10000, 50000, 250),
    ("anthropic", "claude-sonnet-4-6"): Price(3000, 15000, 300),
    ("anthropic", "claude-opus-4-6"): Price(5000, 25000, 500),
    ("google", "gemini-3.8-flash"): Price(750, 3750, 75),
    ("google", "gemini-3.5-flash-lite"): Price(300, 2500, 30),
    ("google", "gemini-3.1-pro-preview"): Price(2000, 12000, 200),
    ("google", "gemini-2.5-flash"): Price(300, 2500, 30),
    ("google", "gemini-2.5-flash-lite"): Price(100, 400, 10),
    ("google", "gemini-2.5-pro"): Price(1250, 10000, 125),
    ("deepseek", "deepseek-v4-flash"): Price(300, 1200, 6),
    ("deepseek", "deepseek-v4-pro"): Price(1320, 3960, 44),
}
FREE = Price(0, 0, 0)
DAILY_CENTS = 300
MONTHLY_CENTS = 3000
CENT = 10_000_000
MAX_CONCURRENT_TURNS = 2
MAX_TURNS_PER_MINUTE = 6
RATE_WINDOW_SECONDS = 60.0
TURN_TTL_SECONDS = 210.0
CIRCUIT_FAILURE_LIMIT = 3
CIRCUIT_WINDOW_SECONDS = 300.0
CIRCUIT_OPEN_SECONDS = 60.0
_turn_budget: ContextVar[list[bool] | None] = ContextVar("model_turn_budget", default=None)


@contextmanager
def shared_turn_budget():
    token = None if _turn_budget.get() is not None else _turn_budget.set([False])
    try:
        yield
    finally:
        if token is not None:
            _turn_budget.reset(token)


def _check(db, provider: str, now: float, *, turns=True, count_rate=True) -> bool:
    row = db.execute(
        "SELECT open_until, probe_until FROM model_circuits WHERE provider=?", (provider,)
    ).fetchone()
    if row and row[0] is not None and (now < row[0] or (row[1] is not None and now < row[1])):
        raise SpendError("provider_circuit_open")
    if turns:
        active, recent = db.execute(
            "SELECT count(*) FILTER (WHERE finished_at IS NULL AND expires_at > ?), "
            "count(*) FILTER (WHERE started_at > ?) FROM model_turns",
            (now, now - RATE_WINDOW_SECONDS),
        ).fetchone()
        if active >= MAX_CONCURRENT_TURNS:
            raise SpendError("model_concurrency_limit")
        if count_rate and recent >= MAX_TURNS_PER_MINUTE:
            raise SpendError("model_rate_limit")
    return bool(row and row[0] is not None)


def _insert_turn(db, now: float, ttl_s: float, count_rate: bool = True) -> int:
    q = "DELETE FROM model_turns WHERE started_at<=? AND (finished_at IS NOT NULL OR expires_at<=?)"
    db.execute(q, (now - RATE_WINDOW_SECONDS, now))
    vals = (now if count_rate else 0.0, now + ttl_s)
    return db.execute(
        "INSERT INTO model_turns(started_at, expires_at) VALUES (?,?)", vals
    ).lastrowid


def acquire_turn(database: SqliteDatabase, provider: str, *, ttl_s: float = TURN_TTL_SECONDS):
    with database.transaction(immediate=True) as db:
        now = datetime.now(UTC).timestamp()
        _check(db, provider, now)
        return _insert_turn(db, now, ttl_s)


def release_turn(database: SqliteDatabase, turn_id: int) -> None:
    q = "UPDATE model_turns SET finished_at=? WHERE turn_id=? AND finished_at IS NULL"
    with database.transaction(immediate=True) as db:
        db.execute(q, (datetime.now(UTC).timestamp(), turn_id))


def price_for(provider: str, model: str, inputs: int, day: str) -> Price:
    if provider in {"openai-codex", "ollama", "lmstudio"}:
        return FREE
    price = PRICES.get((provider, model))
    if price is None:
        raise SpendError("model_price_unknown")
    if provider == "openai" and inputs > 272_000 and model.startswith(("gpt-6", "gpt-5.4")):
        return Price(2 * price.prompt, price.output * 3 // 2, 2 * price.cached)
    if provider == "google":
        if model == "gemini-3.8-flash" and day >= "2027-01-01":
            return Price(1500, 7500, 150)
        if inputs > 200_000:
            if model == "gemini-3.1-pro-preview":
                return Price(4000, 18000, 400)
            if model == "gemini-2.5-pro":
                return Price(2500, 15000, 250)
    return price


class SpendError(RuntimeError):
    pass


@dataclass
class Attempt:
    database: SqliteDatabase
    provider: str
    model: str
    ttl_s: float = TURN_TTL_SECONDS
    turn: list[int | None] | None = None
    request_id: int | None = None
    day: str = ""
    refusal: SpendError | None = None
    probe: bool = False
    no_retry: bool = False

    def reserve(self, body: bytes) -> None:
        self.request_id = self.refusal = None
        self.probe = self.no_retry = False
        with self.database.transaction(immediate=True) as db:
            now = datetime.now(UTC)
            ts, budget = now.timestamp(), _turn_budget.get()
            admit = self.turn is not None and self.turn[0] is None
            count_rate = not (budget and budget[0])
            try:
                half_open = _check(db, self.provider, ts, turns=admit, count_rate=count_rate)
            except SpendError as exc:
                self.refusal = exc
                return
            self.day = now.date().isoformat()
            month = self.day[:7]
            inputs = len(body) + 1024
            price = price_for(self.provider, self.model, inputs, self.day)
            payload = json.loads(body)
            outputs = (
                payload.get("max_output_tokens")
                or payload.get("max_completion_tokens")
                or payload.get("max_tokens")
                or payload.get("generationConfig", {}).get("maxOutputTokens")
            )
            if price != FREE and (not isinstance(outputs, int) or outputs <= 0):
                raise SpendError("provider_model_rejected")
            cost = price.cost(inputs, outputs or 0)
            if cost:
                daily, monthly = db.execute(
                    "SELECT coalesce(daily_limit_cents,?), coalesce(monthly_limit_cents,?) FROM llm_route_policy WHERE policy_id='active'",
                    (DAILY_CENTS, MONTHLY_CENTS),
                ).fetchone()
                today, total = db.execute(
                    """SELECT coalesce(sum(cost_nano_usd) FILTER (WHERE day=?), 0),
                       coalesce(sum(cost_nano_usd), 0) FROM model_requests
                       WHERE day >= ? AND day < ?""",
                    (self.day, month, month + "~"),
                ).fetchone()
                for used, limit, period, code in (
                    (total, monthly, month, "model_monthly_limit"),
                    (today, daily, self.day, "model_daily_limit"),
                ):
                    if used + cost > limit * CENT:
                        db.execute(
                            "INSERT OR IGNORE INTO model_limit_events VALUES (?, ?)",
                            (period, now.isoformat()),
                        )
                        self.refusal = SpendError(code)
                        return
            if half_open:
                args = (ts + self.ttl_s, self.provider)
                db.execute("UPDATE model_circuits SET probe_until=? WHERE provider=?", args)
                self.probe = self.no_retry = True
            if admit and self.turn is not None:
                self.turn[0] = _insert_turn(db, ts, self.ttl_s, count_rate)
                if count_rate and budget is not None:
                    budget[0] = True
            self.request_id = db.execute(
                "INSERT INTO model_requests(day,provider,model,cost_nano_usd) VALUES (?,?,?,?)",
                (self.day, self.provider, self.model, cost),
            ).lastrowid

    def finish(self, *, status=None, ok=False, unsent=False, rejected=False, transient=False):
        if status is not None:
            ok, rejected, transient = status < 400, status >= 400, status == 429 or status >= 500
        probe, self.probe = self.probe, False
        if not (unsent or rejected or transient or probe):
            return
        with self.database.transaction(immediate=True) as db:
            if self.request_id is not None and (unsent or rejected):
                op = (
                    "DELETE FROM model_requests"
                    if unsent
                    else "UPDATE model_requests SET cost_nano_usd=0, input_tokens=0, output_tokens=0"
                )
                db.execute(f"{op} WHERE request_id=? AND input_tokens IS NULL", (self.request_id,))
            if ok and probe:
                db.execute("DELETE FROM model_circuits WHERE provider=?", (self.provider,))
            elif transient:
                now = datetime.now(UTC).timestamp()
                q = "SELECT failures_json, open_until, probe_until FROM model_circuits WHERE provider=?"
                row = db.execute(q, (self.provider,)).fetchone() or ("[]", None, None)
                fails = [t for t in json.loads(row[0]) if t > now - CIRCUIT_WINDOW_SECONDS] + [now]
                opened = probe or len(fails) >= CIRCUIT_FAILURE_LIMIT
                self.no_retry |= opened
                open_until = now + CIRCUIT_OPEN_SECONDS if opened else row[1]
                probe_until = None if opened or probe else row[2]
                vals = (self.provider, json.dumps(fails), open_until, probe_until)
                db.execute("INSERT OR REPLACE INTO model_circuits VALUES (?,?,?,?)", vals)
            elif probe:
                q = "UPDATE model_circuits SET probe_until=NULL WHERE provider=?"
                db.execute(q, (self.provider,))
        if unsent:
            self.request_id = None

    def settle(self, usage: RequestUsage) -> None:
        if self.request_id is None or usage.unmeasured_requests or not usage.total_tokens:
            return
        price = price_for(self.provider, self.model, usage.input_tokens, self.day)
        cost = price.cost(usage.input_tokens, usage.output_tokens, usage.cache_read_tokens)
        with self.database.transaction(immediate=True) as db:
            db.execute(
                "UPDATE model_requests SET cost_nano_usd=?, input_tokens=?, output_tokens=? WHERE request_id=? AND input_tokens IS NULL",
                (cost, usage.input_tokens, usage.output_tokens, self.request_id),
            )


current_attempt: ContextVar[Attempt] = ContextVar("model_attempt")


class MeteredModel(WrapperModel):
    def __init__(self, wrapped, database, provider, model, timeout_s: float = 0.0):
        super().__init__(wrapped)
        self.database = database
        self.route = provider, model
        self._ttl_s = max(TURN_TTL_SECONDS, timeout_s + 30.0)
        self._turn: list[int | None] | None = None

    @property
    def admitted(self) -> bool:
        return bool(self._turn and self._turn[0] is not None)

    async def __aenter__(self):
        if self._turn is None:
            with self.database.read() as db:
                now = datetime.now(UTC).timestamp()
                _check(db, self.route[0], now, count_rate=not any(_turn_budget.get() or ()))
        await super().__aenter__()
        self._turn = self._turn or [None]
        return self

    async def __aexit__(self, *exc):
        turn, self._turn = self._turn, None
        try:
            return await super().__aexit__(*exc)
        finally:
            if turn and turn[0] is not None:
                release_turn(self.database, turn[0])

    @contextmanager
    def attempt(self):
        turn = self._turn if self._turn is not None else [None]
        attempt = Attempt(self.database, *self.route, ttl_s=self._ttl_s, turn=turn)
        current_attempt.set(attempt)
        try:
            yield attempt
        except Exception:
            if attempt.refusal:
                raise attempt.refusal from None
            raise
        finally:
            attempt.finish()
            if self._turn is None and turn[0] is not None:
                release_turn(self.database, turn[0])

    async def request(self, messages, model_settings, model_request_parameters):
        with self.attempt() as attempt:
            response = await super().request(messages, model_settings, model_request_parameters)
            attempt.settle(response.usage)
            return response

    @asynccontextmanager
    async def request_stream(
        self, messages, model_settings, model_request_parameters, run_context=None
    ):
        with self.attempt() as attempt:
            async with super().request_stream(
                messages, model_settings, model_request_parameters, run_context
            ) as stream:
                try:
                    yield stream
                finally:
                    response = stream.get()
                    if response.state == "complete":
                        attempt.finish(ok=True)
                        attempt.settle(response.usage)
