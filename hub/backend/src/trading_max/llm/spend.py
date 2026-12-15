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
    request_id: int | None = None
    day: str = ""
    refusal: SpendError | None = None

    def reserve(self, body: bytes) -> None:
        with self.database.transaction(immediate=True, durable=True) as db:
            now = datetime.now(UTC)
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
            self.request_id = db.execute(
                "INSERT INTO model_requests(day,provider,model,cost_nano_usd) VALUES (?,?,?,?)",
                (self.day, self.provider, self.model, cost),
            ).lastrowid

    def unsent(self) -> None:
        with self.database.transaction(immediate=True) as db:
            db.execute(
                "DELETE FROM model_requests WHERE request_id=? AND input_tokens IS NULL",
                (self.request_id,),
            )
        self.request_id = None

    def rejected(self) -> None:
        self._record(0, 0, 0)

    def settle(self, usage: RequestUsage) -> None:
        if self.request_id is None or usage.unmeasured_requests or not usage.total_tokens:
            return
        price = price_for(self.provider, self.model, usage.input_tokens, self.day)
        cost = price.cost(usage.input_tokens, usage.output_tokens, usage.cache_read_tokens)
        self._record(cost, usage.input_tokens, usage.output_tokens)

    def _record(self, cost: int, inputs: int, outputs: int) -> None:
        with self.database.transaction(immediate=True) as db:
            db.execute(
                """UPDATE model_requests SET cost_nano_usd=?, input_tokens=?, output_tokens=?
                WHERE request_id=? AND input_tokens IS NULL""",
                (cost, inputs, outputs, self.request_id),
            )


current_attempt: ContextVar[Attempt] = ContextVar("model_attempt")


class MeteredModel(WrapperModel):
    def __init__(self, wrapped, database, provider, model):
        super().__init__(wrapped)
        self.database = database
        self.route = provider, model

    @contextmanager
    def attempt(self):
        attempt = Attempt(self.database, *self.route)
        token = current_attempt.set(attempt)
        try:
            yield attempt
        except Exception:
            if attempt.refusal:
                raise attempt.refusal from None
            raise
        finally:
            current_attempt.reset(token)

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
                        attempt.settle(response.usage)
