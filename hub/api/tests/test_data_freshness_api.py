"""Integration and synthetic tests for MON-4 alert monitor and /health freshness."""

from __future__ import annotations

import json
import os
import selectors
import subprocess
import sys
import time
from collections.abc import Callable
from contextlib import ExitStack, suppress
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient
from trading_max.application import StageContext, TypedWorkerRuntime, event_stages
from trading_max.domain import (
    DATA_FRESHNESS_SCHEMA_VERSION,
    ArtifactQuality,
    ExchangeSessionWindow,
    StaticSessionCalendarProvider,
)
from trading_max.research.calendars.catalog import sources as calendar_sources
from trading_max.research.calendars.refresh import MACRO_STATUS_KEY, refresh_calendar
from trading_max.research.news import NEWS_STATUS_KEY
from trading_max_api.alert_monitor import AlertMonitor, LiveAlertStore
from trading_max_api.app import create_app
from trading_max_api.artifacts import ArtifactStore
from trading_max_api.config import Settings
from trading_max_api.credentials import InMemoryCredentialStore
from trading_max_api.freshness import evaluate_runtime_freshness
from trading_max_api.models import ResearchAlert, SnapshotManifest
from trading_max_api.research import ResearchLedger
from trading_max_api.watchlist import WatchlistStore

FIXTURES = (
    Path(__file__).resolve().parents[3] / "hub" / "backend" / "tests" / "fixtures" / "calendars"
)


_BARRIER_READY_PREFIX = "__BARRIER_READY__:"
_BARRIER_WATCHDOG_SECONDS = 120.0


class _BarrierTimeoutError(TimeoutError):
    pass


class _BarrierProcess:
    def __init__(
        self,
        args: list[str],
        cwd: Path,
        *,
        label: str = "worker",
        deadline: float | None = None,
        monotonic: Callable[[], float] = time.monotonic,
        on_output_line: Callable[[str, str], None] | None = None,
    ) -> None:
        self.label = label
        self._monotonic = monotonic
        self._on_output_line = on_output_line
        self._deadline = monotonic() + _BARRIER_WATCHDOG_SECONDS if deadline is None else deadline
        self.proc = subprocess.Popen(
            args,
            cwd=str(cwd),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            bufsize=0,
        )
        self._buffer = bytearray()
        self._captured: list[str] = []

    def captured_output(self) -> str:
        tail = self._buffer.decode("utf-8", errors="replace") if self._buffer else ""
        return "".join(self._captured) + tail

    def _drain_available(self) -> None:
        if self.proc.stdout is None or self.proc.stdout.closed:
            return
        fd = self.proc.stdout.fileno()
        with selectors.DefaultSelector() as sel:
            sel.register(fd, selectors.EVENT_READ)
            for _ in range(64):
                if not sel.select(timeout=0):
                    break
                chunk = os.read(fd, 4096)
                if not chunk:
                    break
                self._buffer.extend(chunk)
        if self._buffer:
            self._captured.append(self._buffer.decode("utf-8", errors="replace"))
            self._buffer.clear()

    def _consume_lines(self, *, stop_on_ready: bool) -> tuple[bool, dict]:
        while True:
            newline = self._buffer.find(b"\n")
            if newline == -1:
                return False, {}
            raw_line = bytes(self._buffer[: newline + 1])
            del self._buffer[: newline + 1]
            line = raw_line.decode("utf-8", errors="replace")
            if stop_on_ready and line.startswith(_BARRIER_READY_PREFIX):
                payload = line[len(_BARRIER_READY_PREFIX) :].strip()
                return True, json.loads(payload) if payload else {}
            self._captured.append(line)
            if self._on_output_line is not None:
                self._on_output_line(self.label, line)

    def _read_until(self, *, phase: str, stop_on_ready: bool) -> dict | None:
        assert self.proc.stdout is not None
        fd = self.proc.stdout.fileno()
        with selectors.DefaultSelector() as sel:
            sel.register(fd, selectors.EVENT_READ)
            while True:
                found, payload = self._consume_lines(stop_on_ready=stop_on_ready)
                if found:
                    return payload
                remaining = self._deadline - self._monotonic()
                if remaining <= 0:
                    raise _BarrierTimeoutError(f"{self.label} timed out while {phase}")
                events = sel.select(timeout=min(remaining, 0.5))
                if not events:
                    continue
                chunk = os.read(fd, 4096)
                if not chunk:
                    if self._buffer:
                        tail = self._buffer.decode("utf-8", errors="replace")
                        self._buffer.clear()
                        if stop_on_ready and tail.startswith(_BARRIER_READY_PREFIX):
                            payload_text = tail[len(_BARRIER_READY_PREFIX) :].strip()
                            return json.loads(payload_text) if payload_text else {}
                        self._captured.append(tail)
                        if self._on_output_line is not None:
                            self._on_output_line(self.label, tail)
                    return None
                self._buffer.extend(chunk)

    def _wait_for_exit(self, *, phase: str) -> None:
        remaining = max(0.0, self._deadline - self._monotonic())
        try:
            self.proc.wait(timeout=remaining)
        except subprocess.TimeoutExpired:
            raise _BarrierTimeoutError(f"{self.label} timed out while {phase}") from None

    def wait_until_ready(self) -> dict:
        payload = self._read_until(phase="waiting for barrier", stop_on_ready=True)
        if payload is not None:
            return payload
        self._wait_for_exit(phase="exiting before barrier")
        raise AssertionError(
            f"{self.label} exited ({self.proc.returncode}) before reaching barrier:\n"
            f"{self.captured_output()}"
        )

    def release_and_wait(self) -> None:
        assert self.proc.stdin is not None
        if not self.proc.stdin.closed:
            try:
                with suppress(BrokenPipeError):
                    self.proc.stdin.write(b"go\n")
                    self.proc.stdin.flush()
            finally:
                with suppress(BrokenPipeError):
                    self.proc.stdin.close()
        self._read_until(phase="finishing after release", stop_on_ready=False)
        self._wait_for_exit(phase="exiting after release")
        if self.proc.returncode != 0:
            raise AssertionError(
                f"{self.label} failed ({self.proc.returncode}):\n{self.captured_output()}"
            )

    def close(self, *, drain: bool = False) -> None:
        if self.proc.stdin is not None and not self.proc.stdin.closed:
            with suppress(BrokenPipeError):
                self.proc.stdin.close()
        if drain:
            self._drain_available()
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        if drain:
            self._drain_available()
        if self.proc.stdout is not None and not self.proc.stdout.closed:
            self.proc.stdout.close()


def _run_barrier_pair(
    first_args: list[str],
    second_args: list[str],
    *,
    cwd: Path,
    reverse: bool = False,
    watchdog_seconds: float = _BARRIER_WATCHDOG_SECONDS,
    monotonic: Callable[[], float] = time.monotonic,
    on_output_line: Callable[[str, str], None] | None = None,
) -> tuple[dict, dict]:
    deadline = monotonic() + watchdog_seconds
    with ExitStack() as stack:
        p1 = _BarrierProcess(
            first_args,
            cwd=cwd,
            label="worker-1",
            deadline=deadline,
            monotonic=monotonic,
            on_output_line=on_output_line,
        )
        stack.callback(p1.close)
        p2 = _BarrierProcess(
            second_args,
            cwd=cwd,
            label="worker-2",
            deadline=deadline,
            monotonic=monotonic,
            on_output_line=on_output_line,
        )
        stack.callback(p2.close)
        try:
            ready_1 = p1.wait_until_ready()
            ready_2 = p2.wait_until_ready()
            order = (p2, p1) if reverse else (p1, p2)
            for proc in order:
                proc.release_and_wait()
            return ready_1, ready_2
        except _BarrierTimeoutError as exc:
            p1.close(drain=True)
            p2.close(drain=True)
            raise AssertionError(
                f"{exc} (watchdog={watchdog_seconds:.1f}s)\n"
                f"--- worker-1 (rc={p1.proc.returncode}) ---\n{p1.captured_output()}\n"
                f"--- worker-2 (rc={p2.proc.returncode}) ---\n{p2.captured_output()}"
            ) from None


class MutableClock:
    def __init__(self, current: datetime) -> None:
        self.current = current

    def __call__(self) -> datetime:
        return self.current


def _record_live_alerts(triggered):
    def alerts(ticker, manifest, *, live_quote_row, require_live_price, **kwargs):
        assert require_live_price
        if live_quote_row is not None:
            triggered.append(ticker)
        return []

    return alerts


class SequencedQuotes:
    def __init__(self, responses: list[dict[str, dict] | Exception]) -> None:
        self.responses = list(responses)
        self.requests: list[list[str]] = []

    def fetch(self, tickers: list[str]) -> dict[str, dict]:
        batch = list(tickers)
        self.requests.append(batch)
        current = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        if isinstance(current, Exception):
            raise current
        return {ticker: current[ticker] for ticker in batch if ticker in current}


def _http_404(url: str) -> httpx.HTTPStatusError:
    req = httpx.Request("GET", url)
    return httpx.HTTPStatusError("404", request=req, response=httpx.Response(404, request=req))


def test_alert_monitor_empty_quote_never_sets_success_retries_bounded_and_suppresses_alerts(
    research_root: Path,
    tmp_path: Path,
    typed_fixture,
    seed_watchlist,
) -> None:
    store = ArtifactStore(tmp_path / "runtime")
    typed_fixture(research_root, store)
    live = LiveAlertStore(tmp_path / "runtime")
    watchlist = WatchlistStore(tmp_path / "runtime")
    seed_watchlist(watchlist, "BE")
    ledger = ResearchLedger(store, watchlist, live)
    clock = MutableClock(datetime(2026, 8, 3, 15, 0, tzinfo=UTC))
    quotes = SequencedQuotes([{}])
    monitor = AlertMonitor(
        store,
        ledger,
        live,
        enabled=True,
        held_interval_seconds=300,
        max_retries=2,
        quote_provider=quotes,
        now=clock,
    )

    state = monitor.run_once()
    assert state["phase"] == "error"
    assert state.get("lastSuccessAt") is None
    assert state.get("heldUpdatedAt") is None
    assert state["lastError"] == "empty_quote_response"
    assert state["quoteCount"] == 0
    assert state["failedQuoteCount"] == 1
    assert "BE:position:support-breach" not in state["alerts"]
    assert all(
        item["alertType"] not in {"position", "options"} for item in state["alerts"].values()
    )
    assert "BE:portfolio:concentration" in state["alerts"]
    concentration_first_seen = state["alerts"]["BE:portfolio:concentration"]["firstSeenAt"]
    assert state["tickerStates"]["BE"]["status"] == "never_succeeded"
    assert state["tickerStates"]["BE"]["retriesExhausted"] is True
    assert state["tickerStates"]["BE"]["attemptsInCycle"] == 3
    assert quotes.requests == [["BE"], ["BE"], ["BE"]]

    clock.current += timedelta(seconds=30)
    quotes.requests.clear()
    second = monitor.run_once()
    assert quotes.requests == []
    assert second["phase"] == "error"
    assert second.get("lastSuccessAt") is None
    assert "BE:position:support-breach" not in second["alerts"]
    assert second["alerts"]["BE:portfolio:concentration"]["firstSeenAt"] == concentration_first_seen


def test_alert_monitor_recovers_within_bounded_retries_and_preserves_last_valid_price(
    research_root: Path,
    tmp_path: Path,
    typed_fixture,
    seed_watchlist,
) -> None:
    store = ArtifactStore(tmp_path / "runtime")
    manifest = typed_fixture(research_root, store, technical_day="2026-08-03")
    live = LiveAlertStore(tmp_path / "runtime")
    watchlist = WatchlistStore(tmp_path / "runtime")
    seed_watchlist(watchlist, "BE")
    ledger = ResearchLedger(store, watchlist, live)
    pinned = ledger.pin_listing("BE", manifest)
    clock = MutableClock(datetime(2026, 8, 3, 15, 0, tzinfo=UTC))

    quotes = SequencedQuotes(
        [
            {},
            {},
            {
                "BE": {
                    "price": 175.0,
                    "currency": "USD",
                    "ticker": "BE",
                    "asOf": "2026-08-03T15:00:00+00:00",
                }
            },
        ]
    )
    monitor = AlertMonitor(
        store,
        ledger,
        live,
        enabled=True,
        held_interval_seconds=300,
        quote_max_age_seconds=600,
        max_retries=2,
        quote_provider=quotes,
        now=clock,
    )
    first = monitor.run_once()
    assert first["phase"] == "idle"
    assert first["lastSuccessAt"] == "2026-08-03T15:00:00+00:00"
    assert first["tickerStates"]["BE"]["retryCount"] == 2
    assert "BE:position:support-breach" in first["alerts"]
    concentration_first_seen = first["alerts"]["BE:portfolio:concentration"]["firstSeenAt"]
    assert live.quote(
        "BE", snapshot_run_id=manifest.run_id, pinned=pinned, unit="USD", now=clock()
    ) == (
        175.0,
        "2026-08-03T15:00:00+00:00",
    )
    assert live.quote("BE", snapshot_run_id=manifest.run_id, pinned=pinned, unit="USD") is None

    clock.current = datetime(2026, 8, 3, 15, 6, tzinfo=UTC)
    quotes.responses = [
        {
            "BE": {
                "price": 160.0,
                "currency": "USD",
                "ticker": "BE",
                "asOf": "2026-07-31T19:55:00+00:00",
            }
        }
    ]
    quotes.requests.clear()
    wrong_session = monitor.run_once()
    assert len(quotes.requests) == 3
    assert wrong_session["phase"] == "error"
    assert wrong_session["lastError"] == "stale_quote_response"
    assert wrong_session["lastSuccessAt"] == "2026-08-03T15:00:00+00:00"
    assert wrong_session["tickerStates"]["BE"]["reason"] == "wrong_session_quote"
    assert wrong_session["quotes"]["BE"]["price"] == 175.0
    assert wrong_session["quotes"]["BE"]["asOf"] == "2026-08-03T15:00:00+00:00"
    assert wrong_session["retainedQuoteCount"] == 1
    assert wrong_session["validQuoteCount"] == 0
    assert live.last_valid_quote("BE", pinned=pinned, unit="USD") == (
        175.0,
        "2026-08-03T15:00:00+00:00",
    )
    assert (
        live.quote("BE", snapshot_run_id=manifest.run_id, pinned=pinned, unit="USD", now=clock())
        is None
    )
    assert "BE:position:support-breach" not in wrong_session["alerts"]
    assert (
        wrong_session["alerts"]["BE:portfolio:concentration"]["firstSeenAt"]
        == concentration_first_seen
    )

    clock.current = datetime(2026, 8, 3, 15, 12, tzinfo=UTC)
    quotes.responses = [
        {
            "BE": {
                "price": 170.0,
                "currency": "USD",
                "ticker": "BE",
                "asOf": "2026-08-03T15:00:00+00:00",
            }
        }
    ]
    stale_run = monitor.run_once()
    assert stale_run["phase"] == "error"
    assert stale_run["tickerStates"]["BE"]["reason"] == "stale_quote"
    assert stale_run["lastSuccessAt"] == "2026-08-03T15:00:00+00:00"
    assert stale_run["quotes"]["BE"]["price"] == 175.0
    assert "BE:position:support-breach" not in stale_run["alerts"]
    assert (
        stale_run["alerts"]["BE:portfolio:concentration"]["firstSeenAt"] == concentration_first_seen
    )


def test_alert_monitor_partial_success_and_mixed_exchange_calendars(tmp_path: Path) -> None:
    manifest = SnapshotManifest(
        run_id="run-1",
        created_at=datetime(2026, 11, 27, 9, 0, tzinfo=UTC),
        scope="all",
        source="synthetic",
        artifacts=[],
    )
    store = SimpleNamespace(latest_manifest=lambda: manifest)
    triggered: list[str] = []

    class FakeResearch:
        def instruments(self, _m):
            return [
                SimpleNamespace(ticker="LON1.L", exchange="LSE", bloomberg_ticker="", held=True),
                SimpleNamespace(ticker="LON2.L", exchange="LSE", bloomberg_ticker="", held=True),
                SimpleNamespace(
                    ticker="US1", exchange="NYSE", bloomberg_ticker="US1 US Equity", held=True
                ),
            ]

        def alerts(self, ticker: str, _m, *, live_quote_row, require_live_price, **kwargs):
            assert require_live_price
            if live_quote_row is None:
                return []
            triggered.append(ticker)
            return [
                ResearchAlert(
                    alert_id=f"{ticker}:position:support-breach",
                    ticker=ticker,
                    alert_type="position",
                    severity="critical",
                    title="Support breach",
                    message="Synthetic",
                    as_of="2026-11-27T09:00:00+00:00",
                )
            ]

    live = LiveAlertStore(tmp_path)
    clock = MutableClock(datetime(2026, 11, 27, 9, 0, tzinfo=UTC))
    quotes = SequencedQuotes(
        [
            {
                "LON1.L": {
                    "price": 1200.0,
                    "currency": "GBp",
                    "asOf": "2026-11-27T08:59:00+00:00",
                }
            }
        ]
    )
    monitor = AlertMonitor(
        store,  # type: ignore[arg-type]
        FakeResearch(),  # type: ignore[arg-type]
        live,
        enabled=True,
        max_retries=1,
        quote_provider=quotes,
        now=clock,
    )
    state = monitor.run_once()

    assert quotes.requests == [["LON1.L", "LON2.L"], ["LON2.L"]]
    assert state["phase"] == "partial"
    assert state.get("lastSuccessAt") is None
    assert state.get("heldUpdatedAt") is None
    assert state["lastPartialSuccessAt"] == "2026-11-27T09:00:00+00:00"
    assert state["closedQuoteCount"] == 1
    assert state["failedQuoteCount"] == 1
    assert state["validQuoteCount"] == 1
    assert "LON1.L" not in str(state["lastError"])
    assert "LON2.L" not in str(state["lastError"])
    assert triggered == ["LON1.L"]
    assert state["tickerStates"]["US1"]["status"] == "closed"

    report = evaluate_runtime_freshness(
        store=store,
        latest=manifest,
        settings=Settings(data_root=tmp_path, alert_monitor_enabled=True),
        alert_monitor=monitor,
        now=clock(),
    )
    held_source = next(s for s in report.sources if s.source_id == "alert_quotes_held")
    assert held_source.status == "partial"
    assert held_source.partially_succeeded is True
    assert held_source.never_succeeded is True
    assert held_source.closed is True
    assert held_source.failed is True
    assert held_source.last_success_at is None
    assert held_source.coverage_ratio == 0.5
    assert held_source.counts.closed == 1
    assert held_source.counts.fresh == 1
    assert held_source.counts.never_succeeded == 1
    assert held_source.counts.empty == 1

    clock.current = datetime(2026, 11, 27, 18, 30, tzinfo=UTC)
    quotes.requests.clear()
    triggered.clear()
    forced_closed = monitor.run_once(force=True)
    assert quotes.requests == []
    assert forced_closed["phase"] == "paused"
    assert forced_closed["lastError"] is None
    assert forced_closed["alerts"] == {}
    assert triggered == []
    assert forced_closed["tickerStates"]["US1"]["reason"] == "early_close"


def _put_json(
    store: ArtifactStore, *, key: str, payload: dict, generated_at: datetime, quality=None
):
    stored = store.immutable_artifacts.put_json(
        key=key,
        payload=payload,
        **({"quality": quality} if quality is not None else {}),
    )
    return stored.ref.model_copy(update={"generated_at": generated_at})


def test_cross_channel_publish_does_not_mask_stale_empty_partial_or_404_sources(
    tmp_path: Path,
) -> None:
    now = datetime(2026, 12, 3, 15, 0, tzinfo=UTC)
    store = ArtifactStore(tmp_path)

    live_ref = _put_json(
        store,
        key="account/intraday/broker_values.json",
        payload={
            "generated_at_utc": (now - timedelta(minutes=2)).isoformat(),
            "accounts": {
                "A": {"fetched_at": (now - timedelta(minutes=2)).isoformat()},
                "B": {"fetched_at": (now - timedelta(hours=2)).isoformat()},
            },
        },
        generated_at=now - timedelta(minutes=2),
    )
    canonical_ref = _put_json(
        store,
        key="account/broker_snapshot_metrics.json",
        payload={
            "generated_at_utc": (now - timedelta(days=2)).isoformat(),
            "accounts": {
                "A": {"fetched_at": (now - timedelta(days=2)).isoformat()},
                "B": {"fetched_at": (now - timedelta(days=2)).isoformat()},
            },
        },
        generated_at=now - timedelta(days=2),
    )
    full_refs = [
        _put_json(
            store,
            key=f"raw/trading212/{profile}.json",
            payload={"fetched_at": (now - timedelta(days=2)).isoformat()},
            generated_at=now - timedelta(days=2),
        )
        for profile in ("invest", "isa")
    ]
    perf_ref = _put_json(
        store,
        key="account/synthetic_nav_metrics.json",
        payload={"A": {"twr": 0.1}, "B": {"twr": 0.1}},
        generated_at=now - timedelta(hours=3),
    )
    macro_status_ref = _put_json(
        store,
        key=MACRO_STATUS_KEY,
        payload={
            "sources": {
                "bea": {
                    "publisher": "BEA",
                    "checked_at": (now - timedelta(hours=1)).isoformat(),
                    "as_of": (now - timedelta(hours=1)).isoformat(),
                    "availability": "available",
                    "ever_succeeded": True,
                    "error": None,
                },
                "fedmonth-2027-january": {
                    "publisher": "Federal Reserve Board",
                    "checked_at": (now - timedelta(hours=1)).isoformat(),
                    "availability": "not_yet_published",
                    "ever_succeeded": False,
                    "http_status": 404,
                    "publish_period_start": "2027-01-01",
                    "error": None,
                },
                "fomc": {
                    "publisher": "Federal Reserve Board",
                    "checked_at": (now - timedelta(hours=1)).isoformat(),
                    "as_of": (now - timedelta(days=1)).isoformat(),
                    "availability": "missing_after_available",
                    "ever_succeeded": True,
                    "http_status": 404,
                    "error": "HTTPStatusError",
                },
                "ons-cancelled": {
                    "publisher": "ONS",
                    "checked_at": (now - timedelta(hours=1)).isoformat(),
                    "availability": "error",
                    "ever_succeeded": False,
                    "error": "ValueError",
                },
            }
        },
        generated_at=now - timedelta(hours=1),
        quality=ArtifactQuality(status="warning", warnings=["fomc", "ons-cancelled"]),
    )
    news_status_ref = _put_json(
        store,
        key=NEWS_STATUS_KEY,
        payload={"securities": {}},
        generated_at=now - timedelta(hours=1),
    )
    market_ref = _put_json(
        store,
        key="research/market_snapshot.json",
        payload={
            "generated_at": (now - timedelta(hours=1)).isoformat(),
            "tickers": ["PRIVOK", "PRIVMS"],
            "technical": {
                "generated_at": (now - timedelta(hours=1)).isoformat(),
                "tickers": ["PRIVOK", "PRIVMS"],
                "rows": [{"ticker": "PRIVOK", "asOf": (now - timedelta(hours=1)).isoformat()}],
                "missing": {"PRIVMS": "empty"},
            },
        },
        generated_at=now - timedelta(hours=1),
    )

    store.immutable_snapshots.publish(
        scope="live",
        source="live:job-fresh",
        artifacts=[
            live_ref,
            canonical_ref,
            *full_refs,
            perf_ref,
            macro_status_ref,
            news_status_ref,
            market_ref,
        ],
        created_at=now - timedelta(seconds=1),
    )
    manifest = store.latest_manifest()
    assert manifest is not None

    watchlist = WatchlistStore(tmp_path)
    from trading_max_api.models import SecuritySearchResult

    watchlist.add(
        SecuritySearchResult(
            ticker="PRIVOK",
            name="Private One",
            exchange="NYSE",
            bloomberg_ticker="PRIVOK US Equity",
            figi="BBG000000001",
        )
    )
    watchlist.add(
        SecuritySearchResult(
            ticker="PRIVMS",
            name="Private Two",
            exchange="NYSE",
            bloomberg_ticker="PRIVMS US Equity",
            figi="BBG000000002",
        )
    )

    settings = Settings(
        data_root=tmp_path,
        intraday_enabled=True,
        intraday_interval_seconds=600,
        performance_enabled=True,
        performance_interval_seconds=1800,
        research_enabled=True,
        nightly_enabled=True,
    )
    synthetic_macro_catalog = [
        item
        for item in calendar_sources(now.date())
        if item.key in {"bea", "fedmonth-2027-january", "fomc", "ons-cancelled"}
    ]
    full_report = evaluate_runtime_freshness(
        store=store,
        latest=manifest,
        settings=settings,
        watchlist=watchlist,
        macro_catalog=synthetic_macro_catalog,
        now=now,
        redact_private=False,
    )
    by_id = {source.source_id: source for source in full_report.sources}

    assert full_report.schema_version == DATA_FRESHNESS_SCHEMA_VERSION
    assert full_report.status == "degraded"
    assert by_id["broker_live"].status == "partial"
    assert by_id["broker_live"].partially_succeeded is True
    assert by_id["broker_live"].coverage_ratio == 0.5
    assert by_id["broker_reconciliation"].status == "stale"
    assert by_id["broker_reconciliation"].failed is True
    assert by_id["performance"].status == "stale"
    assert by_id["research_market"].status == "partial"
    assert by_id["research_market"].counts.empty == 1
    assert by_id["research_news"].status == "never_succeeded"
    assert by_id["research_news"].counts.empty == 2

    macro = by_id["macro_calendar"]
    assert macro.status == "partial"
    assert macro.partially_succeeded is True
    assert macro.stale is True
    assert macro.never_succeeded is True
    assert macro.not_yet_published is True
    assert macro.counts.not_yet_published == 1
    assert macro.counts.missing_after_available == 1
    assert macro.counts.never_succeeded == 1
    assert macro.counts.fresh == 1
    assert macro.last_success_at is None
    macro_lines = {line.key: line for line in macro.lines}
    assert macro_lines["fedmonth-2027-january"].status == "not_yet_published"
    assert macro_lines["fedmonth-2027-january"].failed is False
    assert macro_lines["fomc"].availability == "missing_after_available"
    assert macro_lines["fomc"].failed is True
    assert "http_404_previously_available" in macro_lines["fomc"].reason_codes
    assert macro_lines["ons-cancelled"].status == "never_succeeded"
    assert macro_lines["ons-cancelled"].failed is True

    app = create_app(
        replace(settings, deployment_mode="personal_tailnet"),
        credential_store=InMemoryCredentialStore(),
    )
    app.state.settings_repository.save_integration(
        provider="trading212",
        profile="invest",
        enabled=True,
        model=None,
        base_url=None,
        credential_fingerprint="synthetic-fingerprint",
        test_status="succeeded",
    )
    with TestClient(app) as client:
        plain_payload = client.get("/health").json()
        assert "dataFreshness" not in plain_payload
        payload = client.get("/health?include_freshness=true").json()
    health_freshness = payload["dataFreshness"]
    assert health_freshness["schemaVersion"] == 1
    serialized = str(health_freshness)
    assert "PRIVOK" not in serialized
    assert "PRIVMS" not in serialized
    assert "fedmonth-2027-january" in serialized
    assert "fomc" in serialized
    health_sources = {item["sourceId"]: item for item in health_freshness["sources"]}
    assert health_sources["broker_live"]["linesRedacted"] is True
    assert health_sources["broker_live"]["lines"] == []
    assert health_sources["research_market"]["linesRedacted"] is True
    assert health_sources["macro_calendar"]["linesRedacted"] is False


def test_macro_stage_persists_not_yet_published_and_404_regression_to_health(
    tmp_path: Path,
    monkeypatch,
) -> None:
    from contextlib import contextmanager

    clock = MutableClock(datetime(2026, 12, 3, 10, 0, tzinfo=UTC))
    dec_catalog = {item.key: item for item in calendar_sources(date(2026, 12, 3))}
    selected = [dec_catalog["fedmonth-2026-december"], dec_catalog["fedmonth-2027-january"]]
    fedmonth_body = (FIXTURES / "fedmonth.html").read_bytes()
    jan_mode = {"state": "404"}

    @contextmanager
    def fake_reader():
        def fetch(url: str) -> bytes:
            if "2027-january" in url and jan_mode["state"] == "404":
                raise _http_404(url)
            return fedmonth_body

        yield fetch

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock()

    monkeypatch.setattr(event_stages, "official_reader", fake_reader)
    monkeypatch.setattr(
        event_stages,
        "refresh_calendar",
        lambda prev, now, read: refresh_calendar(prev, now, read, catalog=lambda _: selected),
    )
    monkeypatch.setattr(event_stages, "datetime", FixedDatetime)

    runtime = TypedWorkerRuntime(tmp_path)
    stage = runtime.registry().get("research.macro_calendar")
    ctx = StageContext(job_id="m1", scope="research", trigger="research")

    res1 = stage.run(ctx)
    assert res1.warnings == ()
    runtime.snapshots.publish(
        scope="research", source="synthetic", artifacts=res1.artifacts, created_at=clock()
    )
    store = ArtifactStore(tmp_path)
    settings = Settings(data_root=tmp_path, research_enabled=True, nightly_enabled=True)
    report1 = evaluate_runtime_freshness(
        store=store,
        latest=store.latest_manifest(),
        settings=settings,
        macro_catalog=selected,
        now=clock() + timedelta(minutes=5),
    )
    macro1 = next(s for s in report1.sources if s.source_id == "macro_calendar")
    assert macro1.status == "fresh"
    assert macro1.failed is False
    assert macro1.not_yet_published is True
    assert macro1.counts.not_yet_published == 1

    clock.current = datetime(2026, 12, 20, 10, 0, tzinfo=UTC)
    jan_mode["state"] = "ok"
    res2 = stage.run(ctx)
    assert res2.warnings == ()
    runtime.snapshots.publish(
        scope="research", source="synthetic", artifacts=res2.artifacts, created_at=clock()
    )

    clock.current = datetime(2026, 12, 22, 10, 0, tzinfo=UTC)
    jan_mode["state"] = "404"
    res3 = stage.run(ctx)
    assert res3.warnings == ("fedmonth-2027-january",)
    runtime.snapshots.publish(
        scope="research", source="synthetic", artifacts=res3.artifacts, created_at=clock()
    )
    report3 = evaluate_runtime_freshness(
        store=store,
        latest=store.latest_manifest(),
        settings=settings,
        macro_catalog=selected,
        now=clock() + timedelta(minutes=5),
    )
    macro3 = next(s for s in report3.sources if s.source_id == "macro_calendar")
    assert macro3.status == "partial"
    assert macro3.failed is True
    assert macro3.counts.missing_after_available == 1
    assert "http_404_previously_available" in macro3.reason_codes


def test_sector_boards_freshness_respects_closed_open_and_settlement_windows(
    tmp_path: Path,
) -> None:
    now = datetime(2026, 12, 3, 15, 0, tzinfo=UTC)
    provider = StaticSessionCalendarProvider(
        {
            "XNYS": [
                ExchangeSessionWindow(
                    calendar="XNYS",
                    session_date="2026-12-03",
                    open_at=datetime(2026, 12, 3, 14, 0, tzinfo=UTC),
                    close_at=datetime(2026, 12, 3, 21, 0, tzinfo=UTC),
                )
            ],
            "XLON": [
                ExchangeSessionWindow(
                    calendar="XLON",
                    session_date="2026-12-03",
                    open_at=datetime(2026, 12, 3, 8, 0, tzinfo=UTC),
                    close_at=datetime(2026, 12, 3, 16, 30, tzinfo=UTC),
                )
            ],
        }
    )
    boards = {
        "us": SimpleNamespace(
            session_date="2026-12-03",
            complete=False,
            fetched_at=now - timedelta(minutes=5),
            as_of=now - timedelta(minutes=5),
        ),
        "uk": SimpleNamespace(
            session_date="2026-12-03",
            complete=False,
            fetched_at=now - timedelta(minutes=30),
            as_of=now - timedelta(minutes=30),
        ),
    }
    fake_monitor = SimpleNamespace(
        available=True,
        enabled=True,
        interval_seconds=600,
        boards=SimpleNamespace(load=lambda market: boards.get(market)),
        market_entries=lambda: {},
    )
    report = evaluate_runtime_freshness(
        store=ArtifactStore(tmp_path),
        latest=None,
        settings=Settings(data_root=tmp_path),
        sector_monitor=fake_monitor,
        calendar_provider=provider,
        now=now,
    )
    sectors = next(s for s in report.sources if s.source_id == "sector_boards")
    assert sectors.status == "partial"
    assert sectors.partially_succeeded is True
    assert sectors.stale is True
    assert sectors.closed is True
    assert sectors.failed is True
    assert sectors.counts.fresh == 1
    assert sectors.counts.stale == 1
    assert sectors.counts.closed == 8
    assert sectors.coverage_ratio == 0.5

    settle_due = datetime(2026, 12, 3, 17, 5, tzinfo=UTC)
    report_due = evaluate_runtime_freshness(
        store=ArtifactStore(tmp_path),
        latest=None,
        settings=Settings(data_root=tmp_path),
        sector_monitor=fake_monitor,
        calendar_provider=provider,
        now=settle_due,
    )
    uk_due = next(
        line
        for s in report_due.sources
        if s.source_id == "sector_boards"
        for line in s.lines
        if line.key == "uk"
    )
    assert uk_due.status == "due" and uk_due.failed is False

    settle_missed = datetime(2026, 12, 3, 17, 20, tzinfo=UTC)
    report_missed = evaluate_runtime_freshness(
        store=ArtifactStore(tmp_path),
        latest=None,
        settings=Settings(data_root=tmp_path),
        sector_monitor=fake_monitor,
        calendar_provider=provider,
        now=settle_missed,
    )
    uk_missed = next(
        line
        for s in report_missed.sources
        if s.source_id == "sector_boards"
        for line in s.lines
        if line.key == "uk"
    )
    assert uk_missed.status == "stale" and uk_missed.failed is True
    assert "settlement_incomplete" in uk_missed.reason_codes

    boards["uk"] = SimpleNamespace(
        session_date="2026-12-03",
        complete=True,
        fetched_at=datetime(2026, 12, 3, 17, 1, tzinfo=UTC),
        as_of=datetime(2026, 12, 3, 16, 30, tzinfo=UTC),
    )
    report_settled = evaluate_runtime_freshness(
        store=ArtifactStore(tmp_path),
        latest=None,
        settings=Settings(data_root=tmp_path),
        sector_monitor=fake_monitor,
        calendar_provider=provider,
        now=settle_missed,
    )
    uk_settled = next(
        line
        for s in report_settled.sources
        if s.source_id == "sector_boards"
        for line in s.lines
        if line.key == "uk"
    )
    assert uk_settled.status == "closed" and uk_settled.failed is False


def test_alert_monitor_holiday_dst_and_audit_unresolved_empty_quote(tmp_path: Path) -> None:
    manifest = SnapshotManifest(
        run_id="run-dst",
        created_at=datetime(2026, 3, 6, 12, 0, tzinfo=UTC),
        scope="all",
        source="synthetic",
        artifacts=[],
    )
    store = SimpleNamespace(latest_manifest=lambda: manifest)
    us_research = SimpleNamespace(
        instruments=lambda _m: [
            SimpleNamespace(
                ticker="US1", exchange="NYSE", bloomberg_ticker="US1 US Equity", held=True
            )
        ],
        alerts=lambda _t, _m, **kwargs: [],
    )
    clock = MutableClock(datetime(2026, 3, 6, 14, 0, tzinfo=UTC))
    quotes = SequencedQuotes(
        [{"US1": {"price": 50.0, "currency": "USD", "asOf": "2026-03-09T13:55:00+00:00"}}]
    )
    monitor = AlertMonitor(
        store,  # type: ignore[arg-type]
        us_research,  # type: ignore[arg-type]
        LiveAlertStore(tmp_path / "dst"),
        enabled=True,
        quote_provider=quotes,
        now=clock,
    )
    assert monitor.run_once()["phase"] == "paused"
    assert quotes.requests == []

    clock.current = datetime(2026, 3, 9, 14, 0, tzinfo=UTC)
    open_state = monitor.run_once()
    assert open_state["phase"] == "idle"
    assert open_state["lastSuccessAt"] == "2026-03-09T14:00:00+00:00"
    assert quotes.requests == [["US1"]]

    clock.current = datetime(2026, 3, 9, 20, 30, tzinfo=UTC)
    quotes.requests.clear()
    assert monitor.run_once()["phase"] == "paused"
    assert quotes.requests == []

    clock.current = datetime(2026, 11, 26, 16, 0, tzinfo=UTC)
    holiday_state = monitor.run_once()
    assert holiday_state["phase"] == "paused"
    assert holiday_state["tickerStates"]["US1"]["reason"] == "holiday"
    assert quotes.requests == []

    audit_monitor = AlertMonitor(
        store,  # type: ignore[arg-type]
        SimpleNamespace(
            instruments=lambda _m: [SimpleNamespace(ticker="SYNT", held=True)],
            alerts=lambda _t, _m, **kwargs: [],
        ),  # type: ignore[arg-type]
        LiveAlertStore(tmp_path / "audit"),
        enabled=True,
        quote_provider=SimpleNamespace(fetch=lambda _tickers: {}),  # type: ignore[arg-type]
        now=lambda: datetime(2026, 12, 3, 15, 0, tzinfo=UTC),
    )
    audit_state = audit_monitor.run_once()
    assert audit_state["phase"] == "error"
    assert audit_state["quoteCount"] == 0
    assert audit_state.get("lastSuccessAt") is None
    assert audit_state["lastError"] == "empty_quote_response"


def test_research_channel_publish_does_not_mask_stale_broker_live(tmp_path: Path) -> None:
    now = datetime(2026, 12, 3, 12, 5, tzinfo=UTC)
    store = ArtifactStore(tmp_path)
    stale_broker = _put_json(
        store,
        key="account/intraday/broker_values.json",
        payload={
            "generated_at_utc": (now - timedelta(hours=3)).isoformat(),
            "accounts": {
                "A": {"fetched_at": (now - timedelta(hours=3)).isoformat()},
                "B": {"fetched_at": (now - timedelta(hours=3)).isoformat()},
            },
        },
        generated_at=now - timedelta(hours=3),
    )
    fresh_market = _put_json(
        store,
        key="research/market_snapshot.json",
        payload={
            "generated_at": (now - timedelta(minutes=1)).isoformat(),
            "tickers": ["SYNT"],
            "technical": {
                "generated_at": (now - timedelta(minutes=1)).isoformat(),
                "tickers": ["SYNT"],
                "rows": [{"ticker": "SYNT", "asOf": (now - timedelta(minutes=1)).isoformat()}],
            },
        },
        generated_at=now - timedelta(minutes=1),
    )
    store.immutable_snapshots.publish(
        scope="research",
        source="research:job-fresh",
        artifacts=[stale_broker, fresh_market],
        created_at=now - timedelta(seconds=5),
    )
    manifest = store.latest_manifest()
    assert manifest is not None
    report = evaluate_runtime_freshness(
        store=store,
        latest=manifest,
        settings=Settings(
            data_root=tmp_path,
            intraday_enabled=True,
            intraday_interval_seconds=600,
            research_enabled=True,
            nightly_enabled=True,
        ),
        now=now,
    )
    by_id = {source.source_id: source for source in report.sources}
    assert by_id["research_market"].status == "fresh"
    assert by_id["broker_live"].status == "stale"
    assert by_id["broker_live"].failed is True
    assert by_id["broker_live"].reason_codes == ["interval_missed"]
    assert report.status == "degraded"
    assert report.summary.core_failed >= 1


def test_plain_health_probe_skips_freshness_collector_and_reads_instruments_once(
    tmp_path: Path,
    monkeypatch,
) -> None:
    from trading_max_api.routes import system as system_routes

    settings = Settings(
        data_root=tmp_path,
        intraday_enabled=True,
        research_enabled=True,
        nightly_enabled=True,
    )
    calls: list[dict] = []
    original = system_routes.evaluate_runtime_freshness

    def spy(**kwargs):
        calls.append(kwargs)
        return original(**kwargs)

    monkeypatch.setattr(system_routes, "evaluate_runtime_freshness", spy)
    app = create_app(settings, credential_store=InMemoryCredentialStore())
    with TestClient(app) as client:
        plain = client.get("/health")
        assert plain.status_code == 200
        plain_body = plain.json()
        assert "dataFreshness" not in plain_body
        assert plain_body["service"] == "trading_max-api"
        assert calls == []

        detailed = client.get("/health?include_freshness=true")
        assert detailed.status_code == 200
        detailed_body = detailed.json()
        assert len(calls) == 1
        assert detailed_body["dataFreshness"]["schemaVersion"] == 1
        assert detailed_body["dataFreshness"]["sources"]
        first_source = detailed_body["dataFreshness"]["sources"][0]
        assert "failed" in first_source
        assert "counts" in first_source
        assert "expected" in first_source["counts"]

    instrument_calls = 0

    class CountingResearch:
        def instruments(self, _m):
            nonlocal instrument_calls
            instrument_calls += 1
            return [
                SimpleNamespace(
                    ticker="US1", exchange="NYSE", bloomberg_ticker="US1 US Equity", held=True
                ),
                SimpleNamespace(
                    ticker="US2", exchange="NYSE", bloomberg_ticker="US2 US Equity", held=False
                ),
            ]

    manifest = SnapshotManifest(
        run_id="run-count",
        created_at=datetime(2026, 8, 3, 15, 0, tzinfo=UTC),
        scope="all",
        source="synthetic",
        artifacts=[],
    )
    monitor = AlertMonitor(
        SimpleNamespace(latest_manifest=lambda: manifest),  # type: ignore[arg-type]
        CountingResearch(),  # type: ignore[arg-type]
        LiveAlertStore(tmp_path / "count"),
        enabled=True,
        now=lambda: datetime(2026, 8, 3, 15, 0, tzinfo=UTC),
    )
    evaluate_runtime_freshness(
        store=ArtifactStore(tmp_path / "count"),
        latest=manifest,
        settings=Settings(data_root=tmp_path / "count", alert_monitor_enabled=True),
        alert_monitor=monitor,
        now=datetime(2026, 8, 3, 15, 0, tzinfo=UTC),
    )
    assert instrument_calls == 1


@pytest.mark.parametrize(
    "instant, expected",
    [
        ("2027-01-01T05:15Z", ["SYN.BO", "SYN.NS"]),
        ("2027-01-04T04:00Z", ["SYN.BO", "SYN.NS"]),
        ("2027-01-04T05:15Z", ["SYN.BO", "SYN.NS", "SYN.SS"]),
        ("2027-01-04T10:00Z", []),
        ("2027-01-26T05:15Z", ["SYN.SS"]),
        ("2027-10-29T05:15Z", ["SYN.SS"]),
        ("2028-01-03T05:15Z", []),
    ],
)
def test_2027_live_alerts_only_during_verified_sessions(tmp_path, instant, expected):
    now = datetime.fromisoformat(instant)
    manifest = SnapshotManifest(
        run_id="run-asia", created_at=now, scope="all", source="synthetic", artifacts=[]
    )
    triggered = []
    currencies = {"SYN.NS": "INR", "SYN.BO": "INR", "SYN.SS": "CNY"}
    research = SimpleNamespace(
        instruments=lambda _: [
            SimpleNamespace(
                ticker=ticker, exchange="", bloomberg_ticker="", held=ticker != "SYN.BO"
            )
            for ticker in currencies
        ],
        alerts=_record_live_alerts(triggered),
    )
    quotes = {
        ticker: {"price": 100, "currency": currency, "asOf": now.isoformat()}
        for ticker, currency in currencies.items()
    }
    monitor = AlertMonitor(
        SimpleNamespace(latest_manifest=lambda: manifest),
        research,
        LiveAlertStore(tmp_path, now=lambda: now),
        enabled=True,
        quote_provider=SequencedQuotes([quotes]),
        now=lambda: now,
    )
    monitor.run_once()
    assert sorted(triggered) == expected


def test_asian_mic_calendars_and_unknown_exchange_handling(tmp_path: Path) -> None:
    manifest = SnapshotManifest(
        run_id="run-asia",
        created_at=datetime(2026, 8, 3, 4, 0, tzinfo=UTC),
        scope="all",
        source="synthetic",
        artifacts=[],
    )
    store = SimpleNamespace(latest_manifest=lambda: manifest)
    triggered: list[str] = []

    class AsiaResearch:
        def instruments(self, _m):
            return [
                SimpleNamespace(ticker="SYN.NS", exchange="", bloomberg_ticker="", held=True),
                SimpleNamespace(ticker="SYN.TWO", exchange="", bloomberg_ticker="", held=True),
                SimpleNamespace(ticker="SYN.SS", exchange="", bloomberg_ticker="", held=True),
                SimpleNamespace(ticker="SYN.SI", exchange="", bloomberg_ticker="", held=True),
            ]

        alerts = staticmethod(_record_live_alerts(triggered))

    clock = MutableClock(datetime(2026, 8, 3, 5, 15, tzinfo=UTC))
    quotes = SequencedQuotes(
        [
            {
                "SYN.NS": {"price": 100.0, "currency": "INR", "asOf": "2026-08-03T05:10:00+00:00"},
                "SYN.TWO": {"price": 55.0, "currency": "TWD", "asOf": "2026-08-03T05:10:00+00:00"},
                "SYN.SS": {"price": 22.0, "currency": "CNY", "asOf": "2026-08-03T05:10:00+00:00"},
                "SYN.SI": {"price": 8.5, "currency": "SGD", "asOf": "2026-08-03T05:10:00+00:00"},
            }
        ]
    )
    monitor = AlertMonitor(
        store,  # type: ignore[arg-type]
        AsiaResearch(),  # type: ignore[arg-type]
        LiveAlertStore(tmp_path / "asia"),
        enabled=True,
        quote_provider=quotes,
        now=clock,
    )
    state = monitor.run_once()
    assert state["phase"] == "idle"
    assert state["validQuoteCount"] == 4
    assert sorted(triggered) == ["SYN.NS", "SYN.SI", "SYN.SS", "SYN.TWO"]
    assert state["tickerStates"]["SYN.NS"]["calendar"] == "XNSE"
    assert state["tickerStates"]["SYN.TWO"]["calendar"] == "ROCO"
    assert state["tickerStates"]["SYN.SS"]["calendar"] == "XSHG"
    assert state["tickerStates"]["SYN.SI"]["calendar"] == "XSES"

    report = evaluate_runtime_freshness(
        store=store,
        latest=manifest,
        settings=Settings(data_root=tmp_path / "asia", alert_monitor_enabled=True),
        alert_monitor=monitor,
        now=clock(),
    )
    held = next(s for s in report.sources if s.source_id == "alert_quotes_held")
    assert held.status == "fresh"
    assert {line.key: line.calendar for line in held.lines} == {
        "SYN.NS": "XNSE",
        "SYN.SI": "XSES",
        "SYN.SS": "XSHG",
        "SYN.TWO": "ROCO",
    }

    clock.current = datetime(2026, 8, 3, 6, 0, tzinfo=UTC)
    quotes.responses = [
        {
            "SYN.NS": {"price": 101.0, "currency": "INR", "asOf": "2026-08-03T05:58:00+00:00"},
            "SYN.SS": {"price": 23.0, "currency": "CNY", "asOf": "2026-08-03T05:58:00+00:00"},
            "SYN.SI": {"price": 8.6, "currency": "SGD", "asOf": "2026-08-03T05:58:00+00:00"},
        }
    ]
    quotes.requests.clear()
    six_utc = monitor.run_once()
    assert quotes.requests == [["SYN.NS", "SYN.SI", "SYN.SS"]]
    assert six_utc["phase"] == "idle"
    assert six_utc["tickerStates"]["SYN.TWO"]["status"] == "closed"

    unk_triggered: list[str] = []
    unk_quotes = SequencedQuotes(
        [{"SYNUNK": {"price": 50.0, "currency": "USD", "asOf": "2026-08-03T14:58:00+00:00"}}]
    )
    unk_monitor = AlertMonitor(
        store,  # type: ignore[arg-type]
        SimpleNamespace(
            instruments=lambda _m: [
                SimpleNamespace(ticker="SYNUNK", exchange="", bloomberg_ticker="", held=True)
            ],
            alerts=_record_live_alerts(unk_triggered),
        ),  # type: ignore[arg-type]
        LiveAlertStore(tmp_path / "unk"),
        enabled=True,
        quote_provider=unk_quotes,
        now=lambda: datetime(2026, 8, 3, 15, 0, tzinfo=UTC),
    )
    unk_state = unk_monitor.run_once()
    assert unk_state["phase"] == "error"
    assert unk_state["lastError"] == "unknown_exchange"
    assert unk_state.get("lastSuccessAt") is None
    assert unk_state["validQuoteCount"] == 0
    assert unk_state["tickerStates"]["SYNUNK"]["status"] == "unknown"
    assert unk_state["tickerStates"]["SYNUNK"]["reason"] == "unknown_exchange"
    assert unk_state["tickerStates"]["SYNUNK"]["marketOpen"] is None
    assert unk_triggered == []
    assert len(unk_quotes.requests) == 1

    unk_report = evaluate_runtime_freshness(
        store=store,
        latest=manifest,
        settings=Settings(data_root=tmp_path / "unk", alert_monitor_enabled=True),
        alert_monitor=unk_monitor,
        now=datetime(2026, 8, 3, 15, 0, tzinfo=UTC),
    )
    unk_held = next(s for s in unk_report.sources if s.source_id == "alert_quotes_held")
    assert unk_held.failed is True
    assert "unknown_exchange" in unk_held.reason_codes


def test_live_store_defaults_reject_stale_closed_and_legacy_quotes(
    research_root: Path,
    tmp_path: Path,
    typed_fixture,
    seed_watchlist,
) -> None:
    store = ArtifactStore(tmp_path / "runtime")
    manifest = typed_fixture(research_root, store)
    watchlist = WatchlistStore(tmp_path / "runtime")
    seed_watchlist(watchlist, "BE")
    live = LiveAlertStore(tmp_path / "runtime")
    ledger = ResearchLedger(store, watchlist, live)
    pinned = ledger.pin_listing("BE", manifest)

    live.save(
        {
            "schemaVersion": 2,
            "snapshotRunId": manifest.run_id,
            "heldIntervalSeconds": 300,
            "tickerStates": {"BE": {"held": True, "calendar": "XNYS", "status": "fresh"}},
            "quotes": {
                "BE": {
                    "price": 120.0,
                    "currency": "USD",
                    "ticker": "BE",
                    "asOf": "2025-01-02T15:00:00+00:00",
                    "calendar": "XNYS",
                    "currentSession": True,
                    "validForAlerts": True,
                }
            },
            "alerts": {},
        }
    )
    assert live.quote("BE", snapshot_run_id=manifest.run_id, pinned=pinned, unit="USD") is None
    assert live.last_valid_quote("BE", pinned=pinned, unit="USD") == (
        120.0,
        "2025-01-02T15:00:00+00:00",
    )
    default_alerts = {a.alert_id: a for a in ledger.alerts("BE", manifest)}
    assert "BE:position:support-breach" not in default_alerts

    legacy = live.load()
    legacy["quotes"]["BE"].pop("validForAlerts")
    legacy["quotes"]["BE"].pop("currentSession")
    live.save(legacy)
    assert (
        live.quote(
            "BE",
            snapshot_run_id=manifest.run_id,
            pinned=pinned,
            unit="USD",
            now=datetime(2025, 1, 2, 15, 5, tzinfo=UTC),
        )
        is None
    )

    closed_row = live.load()
    closed_row["quotes"]["BE"]["asOf"] = "2025-01-02T20:55:00+00:00"
    closed_row["quotes"]["BE"]["validForAlerts"] = True
    closed_row["quotes"]["BE"]["currentSession"] = True
    live.save(closed_row)
    assert (
        live.quote(
            "BE",
            snapshot_run_id=manifest.run_id,
            pinned=pinned,
            unit="USD",
            now=datetime(2025, 1, 2, 21, 1, tzinfo=UTC),
        )
        is None
    )


def test_real_ledger_currency_mismatch_skips_live_price_rule_and_keeps_non_live_alerts(
    research_root: Path,
    tmp_path: Path,
    typed_fixture,
    seed_watchlist,
) -> None:
    store = ArtifactStore(tmp_path / "runtime")
    base_manifest = typed_fixture(research_root, store)
    tech_payload = store.read_json(base_manifest.run_id, "research/technical.json")
    for row in tech_payload["rows"]:
        if row.get("ticker") == "BE":
            row["price"] = 170.0
            row["currency"] = "USD"
            row["technical_score"] = 20
            row["as_of"] = "2026-08-03"
            row["structure"]["support20"] = 180.0
    new_tech = store.immutable_artifacts.put_json(
        key="research/technical.json",
        payload=tech_payload,
        kind="technical",
        as_of=tech_payload.get("as_of"),
    ).ref
    prior_refs = [
        ref
        for ref in store.immutable_snapshots.load(
            base_manifest.run_id, verify_artifacts=False
        ).manifest.artifacts
        if ref.key != "research/technical.json"
    ]
    store.immutable_snapshots.publish(
        scope="research", source="synthetic-eur-mismatch", artifacts=[*prior_refs, new_tech]
    )

    watchlist = WatchlistStore(tmp_path / "runtime")
    seed_watchlist(watchlist, "BE")
    live = LiveAlertStore(tmp_path / "runtime")
    ledger = ResearchLedger(store, watchlist, live)

    clock = MutableClock(datetime(2026, 8, 3, 15, 0, tzinfo=UTC))
    quotes = SequencedQuotes(
        [
            {
                "BE": {
                    "price": 150.0,
                    "currency": "EUR",
                    "ticker": "BE",
                    "asOf": "2026-08-03T15:00:00+00:00",
                }
            }
        ]
    )
    monitor = AlertMonitor(
        store,
        ledger,
        live,
        enabled=True,
        quote_provider=quotes,
        now=clock,
    )
    eur_state = monitor.run_once()
    assert "BE:position:support-breach" not in eur_state["alerts"]
    assert "BE:technical:weak" in eur_state["alerts"]
    assert "BE:portfolio:concentration" in eur_state["alerts"]
    weak_first_seen = eur_state["alerts"]["BE:technical:weak"]["firstSeenAt"]

    clock.current = datetime(2026, 8, 3, 21, 0, tzinfo=UTC)
    closed_state = monitor.run_once()
    assert closed_state["phase"] == "paused"
    assert "BE:position:support-breach" not in closed_state["alerts"]
    assert closed_state["alerts"]["BE:technical:weak"]["firstSeenAt"] == weak_first_seen
    assert "BE:portfolio:concentration" in closed_state["alerts"]


def test_news_and_macro_partial_missing_rows_are_not_masked(tmp_path: Path) -> None:
    now = datetime(2026, 12, 3, 15, 0, tzinfo=UTC)
    store = ArtifactStore(tmp_path)
    news_ref = _put_json(
        store,
        key=NEWS_STATUS_KEY,
        payload={
            "securities": {
                "AAA": {
                    "checked_at": (now - timedelta(minutes=30)).isoformat(),
                    "as_of": (now - timedelta(minutes=30)).isoformat(),
                    "error": None,
                }
            }
        },
        generated_at=now - timedelta(minutes=30),
    )
    macro_ref = _put_json(
        store,
        key=MACRO_STATUS_KEY,
        payload={
            "sources": {
                "bea": {
                    "publisher": "BEA",
                    "checked_at": (now - timedelta(minutes=30)).isoformat(),
                    "as_of": (now - timedelta(minutes=30)).isoformat(),
                    "availability": "available",
                    "ever_succeeded": True,
                    "error": None,
                }
            }
        },
        generated_at=now - timedelta(minutes=30),
    )
    store.immutable_snapshots.publish(
        scope="research", source="synthetic", artifacts=[news_ref, macro_ref], created_at=now
    )
    manifest = store.latest_manifest()
    assert manifest is not None

    from trading_max_api.models import SecuritySearchResult

    watchlist = WatchlistStore(tmp_path)
    for idx, sym in enumerate(("AAA", "BBB"), start=1):
        watchlist.add(
            SecuritySearchResult(
                ticker=sym,
                name=sym,
                exchange="NYSE",
                bloomberg_ticker=f"{sym} US Equity",
                figi=f"BBG00000010{idx}",
            )
        )
    wl_state = watchlist.load()
    for item in wl_state.items:
        item.added_at = now - timedelta(days=2)
    watchlist.save(wl_state)

    active_two = [item for item in calendar_sources(now.date()) if item.key in {"bea", "boe"}]
    report = evaluate_runtime_freshness(
        store=store,
        latest=manifest,
        settings=Settings(data_root=tmp_path, research_enabled=True, nightly_enabled=True),
        watchlist=watchlist,
        macro_catalog=active_two,
        now=now,
    )
    by_id = {s.source_id: s for s in report.sources}

    news = by_id["research_news"]
    assert news.status == "partial"
    assert news.partially_succeeded is True
    assert news.failed is True
    assert news.counts.expected == 2
    assert news.counts.fresh == 1
    assert news.counts.failed == 1
    assert news.counts.empty == 1
    news_lines = {line.key: line for line in news.lines}
    assert "BBB" in news_lines
    assert "empty_response" in news_lines["BBB"].reason_codes

    macro = by_id["macro_calendar"]
    assert macro.status == "partial"
    assert macro.partially_succeeded is True
    assert macro.failed is True
    assert macro.counts.expected == 2
    assert macro.counts.fresh == 1
    assert macro.counts.failed == 1
    macro_lines = {line.key: line for line in macro.lines}
    assert "boe" in macro_lines
    assert "empty_response" in macro_lines["boe"].reason_codes


def test_corrupt_artifact_integrity_error_is_isolated_to_affected_source(tmp_path: Path) -> None:
    import json

    now = datetime(2026, 12, 3, 15, 0, tzinfo=UTC)
    store = ArtifactStore(tmp_path)
    corrupt_envelope_ref = _put_json(
        store,
        key="account/intraday/broker_values.json",
        payload={"accounts": {"A": {"fetched_at": (now - timedelta(minutes=1)).isoformat()}}},
        generated_at=now - timedelta(minutes=1),
    )
    tampered_hash_ref = _put_json(
        store,
        key="research/market_snapshot.json",
        payload={
            "generated_at": (now - timedelta(minutes=10)).isoformat(),
            "tickers": ["SYNT"],
            "technical": {
                "tickers": ["SYNT"],
                "rows": [{"ticker": "SYNT", "asOf": now.isoformat()}],
            },
        },
        generated_at=now - timedelta(minutes=10),
    )
    stale_perf_ref = _put_json(
        store,
        key="account/synthetic_nav_metrics.json",
        payload={"A": {"twr": 0.1}},
        generated_at=now - timedelta(hours=4),
    )
    store.immutable_snapshots.publish(
        scope="all",
        source="synthetic",
        artifacts=[corrupt_envelope_ref, tampered_hash_ref, stale_perf_ref],
        created_at=now,
    )
    manifest = store.latest_manifest()
    assert manifest is not None

    store.immutable_artifacts.path_for(corrupt_envelope_ref.artifact_id).write_bytes(
        b"{broken-json"
    )
    tamper_path = store.immutable_artifacts.path_for(tampered_hash_ref.artifact_id)
    envelope = json.loads(tamper_path.read_text(encoding="utf-8"))
    envelope["payload"]["tampered"] = True
    tamper_path.write_text(json.dumps(envelope), encoding="utf-8")

    settings = Settings(
        data_root=tmp_path,
        intraday_enabled=True,
        performance_enabled=True,
        research_enabled=True,
        nightly_enabled=True,
    )
    report = evaluate_runtime_freshness(
        store=store,
        latest=manifest,
        settings=settings,
        broker_profiles=("invest",),
        now=now,
    )
    by_id = {s.source_id: s for s in report.sources}
    assert by_id["broker_live"].failed is True
    assert "artifact_unreadable" in by_id["broker_live"].reason_codes
    assert by_id["research_market"].failed is True
    assert "artifact_unreadable" in by_id["research_market"].reason_codes
    assert by_id["performance"].status == "stale"
    assert by_id["performance"].reason_codes == ["interval_missed"]

    app = create_app(settings, credential_store=InMemoryCredentialStore())
    with TestClient(app) as client:
        resp = client.get("/health?include_freshness=true")
        assert resp.status_code == 200
        assert resp.json()["dataFreshness"] is not None


def test_fundamentals_excludes_funds_supports_fund_only_and_drops_removed_tickers(
    tmp_path: Path,
) -> None:
    from trading_max_api.models import SecuritySearchResult

    now = datetime(2026, 12, 3, 15, 0, tzinfo=UTC)
    fresh_ts = (now - timedelta(minutes=20)).isoformat()
    old_ts = (now - timedelta(days=5)).isoformat()

    mixed_root = tmp_path / "mixed"
    store = ArtifactStore(mixed_root)
    market_ref = _put_json(
        store,
        key="research/market_snapshot.json",
        payload={
            "generated_at": fresh_ts,
            "tickers": ["EQ1", "SYNETF", "REMOVED"],
            "equity_tickers": ["EQ1", "REMOVED"],
            "fund_listings": {"SYNETF": {"isin": "IE0000000001", "mic": "XLON"}},
            "technical": {
                "generated_at": fresh_ts,
                "tickers": ["EQ1", "SYNETF", "REMOVED"],
                "rows": [
                    {"ticker": "EQ1", "asOf": fresh_ts},
                    {"ticker": "SYNETF", "asOf": fresh_ts, "asset_type": "ETF"},
                    {"ticker": "REMOVED", "asOf": old_ts},
                ],
                "rowClocks": {
                    "EQ1": {"state": "available", "lastSuccessfulAt": fresh_ts, "asOf": fresh_ts},
                    "SYNETF": {
                        "state": "available",
                        "lastSuccessfulAt": fresh_ts,
                        "asOf": fresh_ts,
                    },
                    "REMOVED": {
                        "state": "stale",
                        "lastSuccessfulAt": old_ts,
                        "lastAttemptAt": fresh_ts,
                    },
                },
            },
        },
        generated_at=now - timedelta(minutes=20),
    )
    tech_ref = _put_json(
        store,
        key="research/technical.json",
        payload={
            "generated_at": fresh_ts,
            "tickers": ["EQ1", "SYNETF", "REMOVED"],
            "rowClocks": {
                "EQ1": {"state": "available", "lastSuccessfulAt": fresh_ts, "asOf": fresh_ts},
                "SYNETF": {"state": "available", "lastSuccessfulAt": fresh_ts, "asOf": fresh_ts},
                "REMOVED": {
                    "state": "stale",
                    "lastSuccessfulAt": old_ts,
                    "lastAttemptAt": fresh_ts,
                },
            },
        },
        generated_at=now - timedelta(minutes=20),
    )
    fund_ref = _put_json(
        store,
        key="research/fundamentals.json",
        payload={
            "generated_at": fresh_ts,
            "tickers": ["EQ1", "REMOVED"],
            "rowClocks": {
                "EQ1": {"state": "available", "lastSuccessfulAt": fresh_ts, "asOf": fresh_ts},
                "REMOVED": {
                    "state": "stale",
                    "lastSuccessfulAt": old_ts,
                    "lastAttemptAt": fresh_ts,
                },
            },
        },
        generated_at=now - timedelta(minutes=20),
    )
    news_ref = _put_json(
        store,
        key=NEWS_STATUS_KEY,
        payload={
            "securities": {
                "EQ1": {"checked_at": fresh_ts, "as_of": fresh_ts, "error": None},
                "SYNETF": {"checked_at": fresh_ts, "as_of": fresh_ts, "error": None},
                "REMOVED": {"checked_at": fresh_ts, "as_of": old_ts, "error": "ValueError"},
            }
        },
        generated_at=now - timedelta(minutes=20),
    )
    store.immutable_snapshots.publish(
        scope="research",
        source="synthetic",
        artifacts=[market_ref, tech_ref, fund_ref, news_ref],
        created_at=now,
    )
    wl = WatchlistStore(mixed_root)
    for idx, sym in enumerate(("EQ1", "SYNETF"), start=1):
        wl.add(
            SecuritySearchResult(
                ticker=sym,
                name=sym,
                exchange="NYSE",
                bloomberg_ticker=f"{sym} US Equity",
                figi=f"BBG00000020{idx}",
            )
        )
    mixed_report = evaluate_runtime_freshness(
        store=store,
        latest=store.latest_manifest(),
        settings=Settings(data_root=mixed_root, research_enabled=True, nightly_enabled=True),
        watchlist=wl,
        broker_profiles=(),
        now=now,
    )
    by_id = {s.source_id: s for s in mixed_report.sources}
    assert by_id["research_fundamentals"].status == "fresh"
    assert by_id["research_fundamentals"].counts.expected == 1
    assert [line.key for line in by_id["research_fundamentals"].lines] == ["EQ1"]
    assert by_id["research_market"].status == "fresh"
    assert by_id["research_market"].counts.expected == 2
    assert by_id["research_technical"].status == "fresh"
    assert by_id["research_technical"].counts.expected == 2
    assert by_id["research_news"].status == "fresh"
    assert by_id["research_news"].counts.expected == 2

    fund_root = tmp_path / "fund-only"
    fstore = ArtifactStore(fund_root)
    fmarket = _put_json(
        fstore,
        key="research/market_snapshot.json",
        payload={
            "generated_at": fresh_ts,
            "tickers": ["ONLYETF"],
            "equity_tickers": [],
            "fund_listings": {"ONLYETF": {"isin": "IE0000000002", "mic": "XLON"}},
            "technical": {
                "generated_at": fresh_ts,
                "tickers": ["ONLYETF"],
                "rows": [{"ticker": "ONLYETF", "asOf": fresh_ts, "asset_type": "ETF"}],
            },
        },
        generated_at=now - timedelta(minutes=20),
    )
    fstore.immutable_snapshots.publish(
        scope="research", source="synthetic", artifacts=[fmarket], created_at=now
    )
    fwl = WatchlistStore(fund_root)
    fwl.add(
        SecuritySearchResult(
            ticker="ONLYETF",
            name="Only ETF",
            exchange="LSE",
            bloomberg_ticker="",
            figi="BBG000000301",
        )
    )
    fund_report = evaluate_runtime_freshness(
        store=fstore,
        latest=fstore.latest_manifest(),
        settings=Settings(data_root=fund_root, research_enabled=True, nightly_enabled=True),
        watchlist=fwl,
        now=now,
    )
    f_fund = next(s for s in fund_report.sources if s.source_id == "research_fundamentals")
    assert f_fund.status == "not_due"
    assert f_fund.failed is False
    assert f_fund.counts.expected == 0


def test_explicit_empty_broker_profiles_and_disabled_accounts_are_preserved(
    tmp_path: Path,
    monkeypatch,
) -> None:
    from trading_max_api.broker_runtime import broker_profiles_loader
    from trading_max_api.settings import SettingsRepository

    now = datetime(2026, 12, 3, 15, 0, tzinfo=UTC)
    store = ArtifactStore(tmp_path / "empty-sel")
    old_canon = _put_json(
        store,
        key="account/broker_snapshot_metrics.json",
        payload={
            "accounts": {
                "A": {"fetched_at": (now - timedelta(days=3)).isoformat()},
                "B": {"fetched_at": (now - timedelta(days=3)).isoformat()},
            }
        },
        generated_at=now - timedelta(days=3),
    )
    store.immutable_snapshots.publish(
        scope="accounts", source="synthetic", artifacts=[old_canon], created_at=now
    )
    manifest = store.latest_manifest()
    settings = Settings(
        data_root=tmp_path / "empty-sel",
        intraday_enabled=True,
        performance_enabled=True,
        research_enabled=True,
        nightly_enabled=True,
    )

    report = evaluate_runtime_freshness(
        store=store, latest=manifest, settings=settings, broker_profiles=(), now=now
    )
    by_id = {s.source_id: s for s in report.sources}
    for sid in ("broker_live", "broker_reconciliation", "performance"):
        assert by_id[sid].status == "not_due"
        assert by_id[sid].failed is False
        assert by_id[sid].counts.expected == 0

    local_repo = SettingsRepository(tmp_path / "local")
    try:
        assert broker_profiles_loader(local_repo, deployment_mode="local_workstation")() == ()
        local_report = evaluate_runtime_freshness(
            store=store,
            latest=manifest,
            settings=settings,
            broker_profiles=broker_profiles_loader(
                local_repo, deployment_mode="local_workstation"
            )(),
            now=now,
        )
        assert (
            next(s for s in local_report.sources if s.source_id == "broker_live").counts.expected
            == 0
        )
    finally:
        local_repo.close()

    repo = SettingsRepository(tmp_path / "disabled-last")
    try:
        repo.save_integration(
            provider="trading212",
            profile="invest",
            enabled=False,
            model=None,
            base_url="https://live.trading212.com/api/v0",
            credential_fingerprint="synthetic-fingerprint",
            test_status="succeeded",
        )
        assert broker_profiles_loader(repo, deployment_mode="personal_tailnet")() == ()
        dis_report = evaluate_runtime_freshness(
            store=store,
            latest=manifest,
            settings=settings,
            broker_profiles=broker_profiles_loader(repo, deployment_mode="personal_tailnet")(),
            now=now,
        )
        assert (
            next(s for s in dis_report.sources if s.source_id == "broker_live").counts.expected == 0
        )
    finally:
        repo.close()

    legacy = evaluate_runtime_freshness(
        store=ArtifactStore(tmp_path / "legacy"),
        latest=None,
        settings=settings,
        broker_profiles=None,
        now=now,
    )
    assert [
        line.key for line in next(s for s in legacy.sources if s.source_id == "broker_live").lines
    ] == ["invest", "isa"]


def test_alert_monitor_rejects_break_quote_on_reopen_and_rereads_clock_at_half_day_close(
    tmp_path: Path,
) -> None:
    manifest = SnapshotManifest(
        run_id="run-boundary",
        created_at=datetime(2026, 8, 3, 1, 0, tzinfo=UTC),
        scope="all",
        source="synthetic",
        artifacts=[],
    )
    store = SimpleNamespace(latest_manifest=lambda: manifest)
    provider = StaticSessionCalendarProvider(
        {
            "XSYN": [
                ExchangeSessionWindow(
                    calendar="XSYN",
                    session_date="2026-08-03",
                    open_at=datetime(2026, 8, 3, 1, 30, tzinfo=UTC),
                    close_at=datetime(2026, 8, 3, 7, 0, tzinfo=UTC),
                    break_start=datetime(2026, 8, 3, 3, 0, tzinfo=UTC),
                    break_end=datetime(2026, 8, 3, 4, 0, tzinfo=UTC),
                )
            ]
        }
    )
    triggered: list[str] = []

    class FakePin:
        base_venue = SimpleNamespace(us_otc=False, conflict=False, calendar="XSYN", mic="XSYN")

        def venue(self, *_claims):
            return self.base_venue

    research = SimpleNamespace(
        instruments=lambda _m: [
            SimpleNamespace(ticker="SYN", exchange="", bloomberg_ticker="", held=True)
        ],
        pin_listing=lambda _t, _m: FakePin(),
        alerts=_record_live_alerts(triggered),
    )
    clock = MutableClock(datetime(2026, 8, 3, 4, 5, tzinfo=UTC))
    quotes = SequencedQuotes(
        [{"SYN": {"price": 10.0, "currency": "USD", "asOf": "2026-08-03T03:59:00+00:00"}}]
    )
    monitor = AlertMonitor(
        store,  # type: ignore[arg-type]
        research,  # type: ignore[arg-type]
        LiveAlertStore(tmp_path / "reopen"),
        enabled=True,
        max_retries=0,
        quote_provider=quotes,
        calendar_provider=provider,
        now=clock,
    )
    rej = monitor.run_once()
    assert rej["phase"] == "error"
    assert rej["tickerStates"]["SYN"]["reason"] == "wrong_session_quote"
    assert rej.get("lastSuccessAt") is None
    assert triggered == []

    clock.current = datetime(2026, 8, 3, 4, 11, tzinfo=UTC)
    quotes.responses = [
        {"SYN": {"price": 11.0, "currency": "USD", "asOf": "2026-08-03T04:06:00+00:00"}}
    ]
    ok = monitor.run_once()
    assert ok["phase"] == "idle"
    assert triggered == ["SYN"]

    bf_clock = MutableClock(datetime(2026, 11, 27, 17, 59, 30, tzinfo=UTC))
    bf_triggered: list[str] = []

    class SlowHalfDayQuotes:
        def fetch(self, _tickers):
            bf_clock.current = datetime(2026, 11, 27, 18, 0, 10, tzinfo=UTC)
            return {
                "US1": {
                    "price": 100.0,
                    "currency": "USD",
                    "asOf": "2026-11-27T17:59:20+00:00",
                }
            }

    bf_monitor = AlertMonitor(
        store,  # type: ignore[arg-type]
        SimpleNamespace(
            instruments=lambda _m: [
                SimpleNamespace(
                    ticker="US1", exchange="NYSE", bloomberg_ticker="US1 US Equity", held=True
                )
            ],
            alerts=_record_live_alerts(bf_triggered),
        ),  # type: ignore[arg-type]
        LiveAlertStore(tmp_path / "bf"),
        enabled=True,
        quote_provider=SlowHalfDayQuotes(),
        now=bf_clock,
    )
    bf_state = bf_monitor.run_once()
    assert bf_state["phase"] == "paused"
    assert bf_state.get("lastSuccessAt") is None
    assert bf_state["validQuoteCount"] == 0
    assert bf_state["tickerStates"]["US1"]["reason"] == "early_close"
    assert bf_triggered == []


def test_failed_watchlist_cooldown_survives_unrelated_snapshot_publish_and_group_clocks_stay_isolated(
    tmp_path: Path,
) -> None:
    run_id = {"value": "run-1"}

    def current_manifest():
        return SnapshotManifest(
            run_id=run_id["value"],
            created_at=datetime(2026, 8, 3, 15, 0, tzinfo=UTC),
            scope="live",
            source="synthetic",
            artifacts=[],
        )

    store = SimpleNamespace(latest_manifest=current_manifest)
    tickers_list = [
        SimpleNamespace(
            ticker="WATCH1", exchange="NYSE", bloomberg_ticker="WATCH1 US Equity", held=False
        ),
    ]
    research = SimpleNamespace(
        instruments=lambda _m: list(tickers_list), alerts=lambda _t, _m, **kwargs: []
    )
    clock = MutableClock(datetime(2026, 8, 3, 15, 0, tzinfo=UTC))
    requests: list[list[str]] = []

    class SlowEmptyThenOk:
        def fetch(self, batch):
            requests.append(list(batch))
            clock.current += timedelta(minutes=1)
            return {}

    monitor = AlertMonitor(
        store,  # type: ignore[arg-type]
        research,  # type: ignore[arg-type]
        LiveAlertStore(tmp_path / "cooldown"),
        enabled=True,
        held_interval_seconds=300,
        watchlist_interval_seconds=900,
        max_retries=1,
        quote_provider=SlowEmptyThenOk(),
        now=clock,
    )
    first = monitor.run_once()
    assert first["tickerStates"]["WATCH1"]["lastAttemptAt"] == "2026-08-03T15:02:00+00:00"
    assert first["tickerStates"]["WATCH1"]["nextAttemptAt"] == "2026-08-03T15:17:00+00:00"
    assert requests == [["WATCH1"], ["WATCH1"]]

    run_id["value"] = "run-2"
    clock.current = datetime(2026, 8, 3, 15, 12, tzinfo=UTC)
    requests.clear()
    monitor.run_once()
    assert requests == []

    tickers_list.append(
        SimpleNamespace(
            ticker="NEWW", exchange="NYSE", bloomberg_ticker="NEWW US Equity", held=False
        )
    )
    clock.current = datetime(2026, 8, 3, 15, 13, tzinfo=UTC)
    requests.clear()
    monitor.run_once()
    assert requests == [["NEWW"], ["NEWW"]]

    clock.current = datetime(2026, 8, 3, 15, 17, tzinfo=UTC)
    requests.clear()
    monitor.run_once()
    assert requests == [["WATCH1"], ["WATCH1"]]

    clock.current = datetime(2026, 8, 4, 13, 35, tzinfo=UTC)
    requests.clear()
    monitor.run_once()
    assert ["NEWW", "WATCH1"] in requests

    iso_clock = MutableClock(datetime(2026, 8, 3, 17, 0, tzinfo=UTC))
    iso_monitor = AlertMonitor(
        store,  # type: ignore[arg-type]
        SimpleNamespace(
            instruments=lambda _m: [
                SimpleNamespace(
                    ticker="USHELD", exchange="NYSE", bloomberg_ticker="USHELD US Equity", held=True
                ),
                SimpleNamespace(ticker="LONW.L", exchange="LSE", bloomberg_ticker="", held=False),
            ],
            alerts=lambda _t, _m, **kwargs: [],
        ),  # type: ignore[arg-type]
        LiveAlertStore(tmp_path / "iso"),
        enabled=True,
        quote_provider=SequencedQuotes(
            [{"USHELD": {"price": 99.0, "currency": "USD", "asOf": "2026-08-03T16:59:00+00:00"}}]
        ),
        now=iso_clock,
    )
    iso_state = iso_monitor.run_once()
    assert iso_state["heldUpdatedAt"] == "2026-08-03T17:00:00+00:00"
    assert iso_state.get("watchlistUpdatedAt") is None


def test_health_freshness_read_never_creates_or_rewrites_product_state(tmp_path: Path) -> None:
    import hashlib
    import json

    empty_root = tmp_path / "empty"
    empty_root.mkdir()
    store = ArtifactStore(empty_root)
    watchlist = WatchlistStore(empty_root)
    watchlist.path.unlink(missing_ok=True)
    watchlist.bootstrap_path.unlink(missing_ok=True)
    before_files = sorted(str(p.relative_to(empty_root)) for p in empty_root.rglob("*"))

    evaluate_runtime_freshness(
        store=store,
        latest=None,
        settings=Settings(
            data_root=empty_root,
            intraday_enabled=False,
            performance_enabled=False,
            research_enabled=False,
            nightly_enabled=False,
            alert_monitor_enabled=False,
        ),
        watchlist=watchlist,
        now=datetime(2026, 12, 3, 15, 0, tzinfo=UTC),
    )
    evaluate_runtime_freshness(
        store=store,
        latest=None,
        settings=Settings(
            data_root=empty_root,
            intraday_enabled=True,
            performance_enabled=True,
            research_enabled=True,
            nightly_enabled=True,
            alert_monitor_enabled=True,
        ),
        watchlist=watchlist,
        now=datetime(2026, 12, 3, 15, 0, tzinfo=UTC),
    )
    after_files = sorted(str(p.relative_to(empty_root)) for p in empty_root.rglob("*"))
    assert after_files == before_files
    assert not watchlist.path.exists()
    assert not watchlist.bootstrap_path.exists()
    assert not (empty_root / "state").exists()

    legacy_root = tmp_path / "legacy-wl"
    app = create_app(
        Settings(
            data_root=legacy_root,
            intraday_enabled=False,
            performance_enabled=False,
            research_enabled=True,
            nightly_enabled=True,
            alert_monitor_enabled=False,
        ),
        credential_store=InMemoryCredentialStore(),
    )
    wl_path = legacy_root / "watchlist.json"
    bootstrap_marker = legacy_root / "watchlist-bootstrap.json"
    bootstrap_marker.unlink(missing_ok=True)
    legacy_payload = json.dumps(
        {
            "schemaVersion": 3,
            "updatedAt": "2026-01-01T00:00:00Z",
            "categories": [{"id": "new-ideas", "name": "New Ideas", "order": 1}],
            "items": [
                {
                    "ticker": "SYNT",
                    "name": "Synthetic Corp",
                    "exchange": "NYSE",
                    "bloombergTicker": "SYNT US Equity",
                    "figi": "BBG000000099",
                    "categoryId": "new-ideas",
                }
            ],
        }
    )
    wl_path.write_text(legacy_payload, encoding="utf-8")
    before_hash = hashlib.sha256(wl_path.read_bytes()).hexdigest()
    before_mtime = wl_path.stat().st_mtime_ns
    assert not bootstrap_marker.exists()
    with TestClient(app) as client:
        assert client.get("/health").status_code == 200
        assert client.get("/health?include_freshness=true").status_code == 200

    assert hashlib.sha256(wl_path.read_bytes()).hexdigest() == before_hash
    assert wl_path.stat().st_mtime_ns == before_mtime
    assert not bootstrap_marker.exists()


def test_concurrent_background_and_manual_alert_refresh_preserve_newest_quote_and_time(
    tmp_path: Path,
) -> None:
    import threading

    manifest = SnapshotManifest(
        run_id="run-conc",
        created_at=datetime(2026, 8, 3, 15, 0, tzinfo=UTC),
        scope="all",
        source="synthetic",
        artifacts=[],
    )
    store = SimpleNamespace(latest_manifest=lambda: manifest)
    research = SimpleNamespace(
        instruments=lambda _m: [
            SimpleNamespace(
                ticker="US1", exchange="NYSE", bloomberg_ticker="US1 US Equity", held=True
            )
        ],
        alerts=lambda _t, _m, **kwargs: [],
    )

    started = threading.Event()
    release = threading.Event()
    in_flight = 0
    max_in_flight = 0
    counter_lock = threading.Lock()
    call_num = 0
    clock = MutableClock(datetime(2026, 8, 3, 15, 0, tzinfo=UTC))

    class BlockingSingleProvider:
        def fetch(self, _tickers):
            nonlocal in_flight, max_in_flight, call_num
            with counter_lock:
                in_flight += 1
                max_in_flight = max(max_in_flight, in_flight)
                call_num += 1
                my_call = call_num
            try:
                if my_call == 1:
                    started.set()
                    release.wait(timeout=30)
                    return {
                        "US1": {
                            "price": 170.0,
                            "currency": "USD",
                            "asOf": "2026-08-03T15:00:00+00:00",
                        }
                    }
                clock.current = datetime(2026, 8, 3, 15, 2, tzinfo=UTC)
                return {
                    "US1": {"price": 185.0, "currency": "USD", "asOf": "2026-08-03T15:02:00+00:00"}
                }
            finally:
                with counter_lock:
                    in_flight -= 1

    live_single = LiveAlertStore(tmp_path / "single", now=clock)
    monitor = AlertMonitor(
        store,  # type: ignore[arg-type]
        research,  # type: ignore[arg-type]
        live_single,
        enabled=True,
        quote_provider=BlockingSingleProvider(),
        now=clock,
    )
    t1 = threading.Thread(target=monitor.run_once)
    t2 = threading.Thread(target=lambda: monitor.run_once(force=True))
    t1.start()
    try:
        assert started.wait(timeout=30)
        t2.start()
    finally:
        release.set()
    t1.join(timeout=30)
    t2.join(timeout=30)
    assert not t1.is_alive()
    assert not t2.is_alive()
    assert max_in_flight == 1
    persisted_single = live_single.load()
    assert persisted_single["quotes"]["US1"]["price"] == 185.0
    assert persisted_single["lastSuccessAt"] == "2026-08-03T15:02:00+00:00"

    old_clock = MutableClock(datetime(2026, 8, 3, 15, 0, tzinfo=UTC))
    shared_live = LiveAlertStore(tmp_path / "shared", now=old_clock)
    slow_entered = threading.Event()
    slow_release = threading.Event()

    class SlowOldProvider:
        def fetch(self, _tickers):
            slow_entered.set()
            slow_release.wait(timeout=30)
            return {}

    old_monitor = AlertMonitor(
        store,  # type: ignore[arg-type]
        research,  # type: ignore[arg-type]
        shared_live,
        enabled=True,
        max_retries=0,
        quote_provider=SlowOldProvider(),
        now=old_clock,
    )
    new_monitor = AlertMonitor(
        store,  # type: ignore[arg-type]
        research,  # type: ignore[arg-type]
        shared_live,
        enabled=True,
        max_retries=0,
        quote_provider=SequencedQuotes(
            [{"US1": {"price": 192.0, "currency": "USD", "asOf": "2026-08-03T15:01:00+00:00"}}]
        ),
        now=lambda: datetime(2026, 8, 3, 15, 1, tzinfo=UTC),
    )
    slow_thread = threading.Thread(target=old_monitor.run_once)
    slow_thread.start()
    try:
        assert slow_entered.wait(timeout=30)
        new_monitor.run_once(force=True)
        old_clock.current = datetime(2026, 8, 3, 15, 3, tzinfo=UTC)
    finally:
        slow_release.set()
    slow_thread.join(timeout=30)
    assert not slow_thread.is_alive()

    final = shared_live.load()
    assert final["quotes"]["US1"]["price"] == 192.0
    assert final["quotes"]["US1"]["asOf"] == "2026-08-03T15:01:00+00:00"
    assert final["lastSuccessAt"] == "2026-08-03T15:01:00+00:00"
    assert final["phase"] == "idle"
    assert final["lastError"] is None


def test_runtime_freshness_reports_awaiting_first_run_before_first_scheduled_slot(
    tmp_path: Path,
) -> None:
    from trading_max_api.models import SecuritySearchResult

    snap_at = datetime(2026, 12, 3, 6, 30, tzinfo=UTC)
    added_at = datetime(2026, 12, 3, 9, 0, tzinfo=UTC)
    before_slot = datetime(2026, 12, 3, 10, 0, tzinfo=UTC)
    after_slot = datetime(2026, 12, 3, 12, 1, tzinfo=UTC)

    store = ArtifactStore(tmp_path)
    market_ref = _put_json(
        store,
        key="research/market_snapshot.json",
        payload={
            "generated_at": snap_at.isoformat(),
            "tickers": ["OLDCO"],
            "equity_tickers": ["OLDCO"],
            "technical": {
                "generated_at": snap_at.isoformat(),
                "tickers": ["OLDCO"],
                "rows": [{"ticker": "OLDCO", "asOf": snap_at.isoformat()}],
            },
        },
        generated_at=snap_at,
    )
    fund_ref = _put_json(
        store,
        key="research/fundamentals.json",
        payload={
            "generated_at": snap_at.isoformat(),
            "tickers": ["OLDCO"],
            "rows": [{"ticker": "OLDCO", "asOf": snap_at.isoformat()}],
        },
        generated_at=snap_at,
    )
    news_ref = _put_json(
        store,
        key=NEWS_STATUS_KEY,
        payload={
            "securities": {
                "OLDCO": {"checked_at": snap_at.isoformat(), "as_of": snap_at.isoformat()}
            }
        },
        generated_at=snap_at,
    )
    store.immutable_snapshots.publish(
        scope="research",
        source="synthetic",
        artifacts=[market_ref, fund_ref, news_ref],
        created_at=snap_at,
    )
    manifest = store.latest_manifest()
    wl = WatchlistStore(tmp_path)
    for idx, sym in enumerate(("OLDCO", "NEWCO"), start=1):
        wl.add(
            SecuritySearchResult(
                ticker=sym,
                name=sym,
                exchange="NYSE",
                bloomberg_ticker=f"{sym} US Equity",
                figi=f"BBG00000040{idx}",
            )
        )
    state = wl.load()
    for item in state.items:
        item.added_at = snap_at - timedelta(days=1) if item.ticker == "OLDCO" else added_at
    wl.save(state)

    settings = Settings(
        data_root=tmp_path,
        research_enabled=True,
        nightly_enabled=True,
        nightly_timezone="Europe/London",
        full_refresh_times=("06:30", "12:00", "17:30", "22:30"),
    )

    report_before = evaluate_runtime_freshness(
        store=store, latest=manifest, settings=settings, watchlist=wl, now=before_slot
    )
    before_by_id = {s.source_id: s for s in report_before.sources}
    for sid in ("research_market", "research_fundamentals", "research_news"):
        src = before_by_id[sid]
        assert src.status == "not_due", sid
        assert src.failed is False, sid
        new_line = next(line for line in src.lines if line.key == "NEWCO")
        assert new_line.status == "not_due"
        assert new_line.failed is False
        assert "awaiting_first_run" in new_line.reason_codes
        assert new_line.due_at == datetime(2026, 12, 3, 12, 0, tzinfo=UTC)

    report_after = evaluate_runtime_freshness(
        store=store, latest=manifest, settings=settings, watchlist=wl, now=after_slot
    )
    after_by_id = {s.source_id: s for s in report_after.sources}
    for sid in ("research_market", "research_fundamentals", "research_news"):
        src = after_by_id[sid]
        assert src.failed is True, sid
        new_line = next(line for line in src.lines if line.key == "NEWCO")
        assert new_line.status == "never_succeeded"
        assert new_line.failed is True

    fail_at = datetime(2026, 12, 3, 9, 15, tzinfo=UTC)
    failed_market = _put_json(
        store,
        key="research/market_snapshot.json",
        payload={
            "generated_at": fail_at.isoformat(),
            "tickers": ["OLDCO", "NEWCO"],
            "equity_tickers": ["OLDCO", "NEWCO"],
            "technical": {
                "generated_at": fail_at.isoformat(),
                "tickers": ["OLDCO", "NEWCO"],
                "rows": [{"ticker": "OLDCO", "asOf": snap_at.isoformat()}],
                "missing": {"NEWCO": "empty"},
            },
        },
        generated_at=fail_at,
    )
    store.immutable_snapshots.publish(
        scope="research", source="synthetic", artifacts=[failed_market], created_at=fail_at
    )
    report_failed = evaluate_runtime_freshness(
        store=store,
        latest=store.latest_manifest(),
        settings=settings,
        watchlist=wl,
        now=before_slot,
    )
    mkt_failed = next(s for s in report_failed.sources if s.source_id == "research_market")
    assert mkt_failed.status == "partial"
    assert mkt_failed.failed is True
    assert (
        next(line for line in mkt_failed.lines if line.key == "NEWCO").status == "never_succeeded"
    )

    empty_store = ArtifactStore(tmp_path / "fresh-ws")
    live_sched = SimpleNamespace(
        enabled=True,
        interval_seconds=600,
        timezone_name="Europe/London",
        window_label=("00:00", "00:00"),
        weekdays=(1, 2, 3, 4, 5, 6, 7),
        enabled_at=datetime(2026, 12, 3, 9, 0, tzinfo=UTC),
    )
    ws_before = evaluate_runtime_freshness(
        store=empty_store,
        latest=None,
        settings=Settings(data_root=tmp_path / "fresh-ws", intraday_enabled=True),
        intraday_scheduler=live_sched,
        broker_profiles=("invest",),
        now=datetime(2026, 12, 3, 9, 5, tzinfo=UTC),
    )
    live_before = next(s for s in ws_before.sources if s.source_id == "broker_live")
    assert live_before.status == "not_due"
    assert live_before.failed is False
    assert "awaiting_first_run" in live_before.reason_codes

    ws_after = evaluate_runtime_freshness(
        store=empty_store,
        latest=None,
        settings=Settings(data_root=tmp_path / "fresh-ws", intraday_enabled=True),
        intraday_scheduler=live_sched,
        broker_profiles=("invest",),
        now=datetime(2026, 12, 3, 9, 11, tzinfo=UTC),
    )
    live_after = next(s for s in ws_after.sources if s.source_id == "broker_live")
    assert live_after.status == "never_succeeded"
    assert live_after.failed is True


def test_held_only_security_failures_and_omissions_are_reported_across_research_sources(
    tmp_path: Path,
) -> None:
    from trading_max_api.models import SecuritySearchResult
    from trading_max_api.typed_jobs import resolve_scheduled_research_universe

    now = datetime(2026, 12, 3, 15, 0, tzinfo=UTC)
    fresh_ts = (now - timedelta(minutes=20)).isoformat()

    def _make_watchlist(root: Path, *tickers: str) -> WatchlistStore:
        wl = WatchlistStore(root)
        for idx, sym in enumerate(tickers, start=1):
            wl.add(
                SecuritySearchResult(
                    ticker=sym,
                    name=sym,
                    exchange="NYSE",
                    bloomberg_ticker=f"{sym} US Equity",
                    figi=f"BBG00000090{idx}",
                )
            )
        state = wl.load()
        for item in state.items:
            item.added_at = now - timedelta(days=2)
        wl.save(state)
        return wl

    root_a = tmp_path / "held-failed"
    store_a = ArtifactStore(root_a)
    broker_payload = {
        "accounts": {
            "A": {
                "profile": "invest",
                "fetched_at": fresh_ts,
                "positions": [
                    {
                        "ticker": "HELD",
                        "broker_ticker": "HELD_US_EQ",
                        "quantity": "10",
                        "current_value_gbp": "1000",
                    },
                    {
                        "ticker": "HELDETF",
                        "broker_ticker": "HELDETFl_EQ",
                        "quantity": "5",
                        "current_value_gbp": "500",
                    },
                ],
            }
        }
    }
    broker_ref = _put_json(
        store_a,
        key="account/broker_snapshot_metrics.json",
        payload=broker_payload,
        generated_at=now - timedelta(minutes=10),
    )
    market_ref = _put_json(
        store_a,
        key="research/market_snapshot.json",
        payload={
            "generated_at": fresh_ts,
            "tickers": ["AAA", "HELD", "HELDETF.L"],
            "equity_tickers": ["AAA", "HELD"],
            "fund_listings": {"HELDETF.L": {"isin": "IE0000000099", "mic": "XLON"}},
            "technical": {
                "generated_at": fresh_ts,
                "tickers": ["AAA", "HELD", "HELDETF.L"],
                "rows": [
                    {"ticker": "AAA", "asOf": fresh_ts},
                    {"ticker": "HELD", "asOf": fresh_ts},
                    {"ticker": "HELDETF.L", "asOf": fresh_ts, "asset_type": "ETF"},
                ],
                "rowClocks": {
                    "AAA": {"state": "available", "lastSuccessfulAt": fresh_ts, "asOf": fresh_ts},
                    "HELD": {"state": "available", "lastSuccessfulAt": fresh_ts, "asOf": fresh_ts},
                    "HELDETF.L": {
                        "state": "available",
                        "lastSuccessfulAt": fresh_ts,
                        "asOf": fresh_ts,
                    },
                },
            },
        },
        generated_at=now - timedelta(minutes=20),
    )
    tech_ref = _put_json(
        store_a,
        key="research/technical.json",
        payload={
            "generated_at": fresh_ts,
            "tickers": ["AAA", "HELD", "HELDETF.L"],
            "rowClocks": {
                "AAA": {"state": "available", "lastSuccessfulAt": fresh_ts, "asOf": fresh_ts},
                "HELD": {
                    "state": "missing",
                    "reason": "fetch_error",
                    "lastAttemptAt": fresh_ts,
                },
                "HELDETF.L": {
                    "state": "available",
                    "lastSuccessfulAt": fresh_ts,
                    "asOf": fresh_ts,
                },
            },
        },
        generated_at=now - timedelta(minutes=20),
    )
    fund_ref = _put_json(
        store_a,
        key="research/fundamentals.json",
        payload={
            "generated_at": fresh_ts,
            "tickers": ["AAA", "HELD"],
            "rowClocks": {
                "AAA": {"state": "available", "lastSuccessfulAt": fresh_ts, "asOf": fresh_ts},
                "HELD": {"state": "available", "lastSuccessfulAt": fresh_ts, "asOf": fresh_ts},
            },
        },
        generated_at=now - timedelta(minutes=20),
    )
    news_ref = store_a.immutable_artifacts.put_json(
        key=NEWS_STATUS_KEY,
        kind="research.security_news.status",
        payload={
            "securities": {
                "AAA": {"checked_at": fresh_ts, "as_of": fresh_ts, "error": None},
                "HELD": {"checked_at": fresh_ts, "as_of": None, "error": "RuntimeError"},
                "HELDETF.L": {"checked_at": fresh_ts, "as_of": fresh_ts, "error": None},
            }
        },
        quality=ArtifactQuality(status="warning", warnings=["HELD"]),
    ).ref.model_copy(update={"generated_at": now - timedelta(minutes=20)})
    store_a.immutable_snapshots.publish(
        scope="research",
        source="synthetic",
        artifacts=[broker_ref, market_ref, tech_ref, fund_ref, news_ref],
        created_at=now,
    )
    wl_a = _make_watchlist(root_a, "AAA")

    shared = resolve_scheduled_research_universe(
        watchlist_tickers=["AAA"],
        profiles=("invest",),
        canonical_broker=broker_payload,
        include_direct_holdings=True,
    )
    assert set(shared.tickers) == {"AAA", "HELD", "HELDETF.L"}

    report_a = evaluate_runtime_freshness(
        store=store_a,
        latest=store_a.latest_manifest(),
        settings=Settings(data_root=root_a, research_enabled=True, nightly_enabled=True),
        watchlist=wl_a,
        broker_profiles=("invest",),
        now=now,
    )
    by_id_a = {s.source_id: s for s in report_a.sources}
    news_a = by_id_a["research_news"]
    assert news_a.status == "partial"
    assert news_a.failed is True
    assert news_a.counts.expected == 3
    assert news_a.counts.fresh == 2
    assert news_a.counts.failed == 1
    assert "fetch_error" in {line.key: line for line in news_a.lines}["HELD"].reason_codes

    tech_a = by_id_a["research_technical"]
    assert tech_a.status == "partial"
    assert tech_a.failed is True
    assert tech_a.counts.expected == 3
    assert {line.key: line for line in tech_a.lines}["HELD"].failed is True

    fund_a = by_id_a["research_fundamentals"]
    assert fund_a.status == "fresh"
    assert fund_a.counts.expected == 2
    assert {line.key for line in fund_a.lines} == {"AAA", "HELD"}

    news_omitted = _put_json(
        store_a,
        key=NEWS_STATUS_KEY,
        payload={
            "securities": {
                "AAA": {"checked_at": fresh_ts, "as_of": fresh_ts, "error": None},
                "HELDETF.L": {"checked_at": fresh_ts, "as_of": fresh_ts, "error": None},
            }
        },
        generated_at=now - timedelta(minutes=15),
    )
    store_a.immutable_snapshots.publish(
        scope="research",
        source="synthetic",
        artifacts=[broker_ref, market_ref, tech_ref, fund_ref, news_omitted],
        created_at=now,
    )
    report_b = evaluate_runtime_freshness(
        store=store_a,
        latest=store_a.latest_manifest(),
        settings=Settings(data_root=root_a, research_enabled=True, nightly_enabled=True),
        watchlist=wl_a,
        broker_profiles=("invest",),
        now=now,
    )
    news_b = next(s for s in report_b.sources if s.source_id == "research_news")
    assert news_b.status == "partial"
    assert news_b.failed is True
    assert news_b.counts.expected == 3
    assert news_b.counts.empty == 1
    assert "empty_response" in {line.key: line for line in news_b.lines}["HELD"].reason_codes

    exited_broker = _put_json(
        store_a,
        key="account/broker_snapshot_metrics.json",
        payload={
            "accounts": {
                "A": {
                    "profile": "invest",
                    "fetched_at": now.isoformat(),
                    "positions": [
                        {
                            "ticker": "HELD",
                            "broker_ticker": "HELD_US_EQ",
                            "quantity": "0",
                            "current_value_gbp": "0",
                        }
                    ],
                }
            }
        },
        generated_at=now,
    )
    store_a.immutable_snapshots.publish(
        scope="research",
        source="synthetic",
        artifacts=[exited_broker, market_ref, tech_ref, fund_ref, news_ref],
        created_at=now,
    )
    report_c = evaluate_runtime_freshness(
        store=store_a,
        latest=store_a.latest_manifest(),
        settings=Settings(data_root=root_a, research_enabled=True, nightly_enabled=True),
        watchlist=wl_a,
        broker_profiles=("invest",),
        now=now,
    )
    news_c = next(s for s in report_c.sources if s.source_id == "research_news")
    assert news_c.status == "fresh"
    assert news_c.failed is False
    assert news_c.counts.expected == 1
    assert [line.key for line in news_c.lines] == ["AAA"]

    root_d = tmp_path / "held-warning-no-broker"
    store_d = ArtifactStore(root_d)
    warn_news = store_d.immutable_artifacts.put_json(
        key=NEWS_STATUS_KEY,
        kind="research.security_news.status",
        payload={
            "securities": {
                "AAA": {"checked_at": fresh_ts, "as_of": fresh_ts, "error": None},
                "HELD": {"checked_at": fresh_ts, "as_of": None, "error": "fetch_error"},
            }
        },
        quality=ArtifactQuality(status="warning", warnings=["HELD"]),
    ).ref.model_copy(update={"generated_at": now - timedelta(minutes=15)})
    store_d.immutable_snapshots.publish(
        scope="research", source="synthetic", artifacts=[warn_news], created_at=now
    )
    wl_d = _make_watchlist(root_d, "AAA")
    report_d = evaluate_runtime_freshness(
        store=store_d,
        latest=store_d.latest_manifest(),
        settings=Settings(data_root=root_d, research_enabled=True, nightly_enabled=True),
        watchlist=wl_d,
        now=now,
    )
    news_d = next(s for s in report_d.sources if s.source_id == "research_news")
    assert news_d.status == "partial"
    assert news_d.failed is True
    assert news_d.counts.expected == 2
    assert news_d.counts.failed == 1
    assert "HELD" in {line.key for line in news_d.lines}


@pytest.mark.parametrize(
    ("artifact_day", "technical_day", "option_day", "support", "wall"),
    [
        ("2025-01-01", "2025-01-01", "2025-01-01", False, False),
        ("2026-08-03", "2026-07-28", "2026-07-30", True, True),
        ("2026-08-03", "2026-07-27", "2026-07-30", False, True),
        ("2026-08-03", "2026-07-28", "2026-07-29", True, False),
        ("2026-08-03", "", "", False, False),
        ("2026-08-03", "2026-08-04", "2026-08-04", False, False),
    ],
)
def test_production_alert_entrypoints_require_live_price_and_keep_non_live_alerts(
    research_root: Path,
    tmp_path: Path,
    typed_fixture,
    seed_watchlist,
    artifact_day: str,
    technical_day: str,
    option_day: str,
    support: bool,
    wall: bool,
) -> None:
    from trading_max_api.analysis_context import AnalysisContextBuilder

    data_root = tmp_path / "runtime"
    store = ArtifactStore(data_root)
    base_manifest = typed_fixture(research_root, store)

    tech_payload = store.read_json(base_manifest.run_id, "research/technical.json")
    tech_payload["as_of"] = artifact_day
    for row in tech_payload["rows"]:
        if row.get("ticker") == "BE":
            row["price"] = 170.0
            row["currency"] = "USD"
            row["as_of"] = technical_day
            row["technical_score"] = 20
            row["structure"]["support20"] = 180.0
    new_tech = store.immutable_artifacts.put_json(
        key="research/technical.json",
        payload=tech_payload,
        kind="technical",
        as_of=artifact_day,
    ).ref
    options_ref = store.immutable_artifacts.put_json(
        key="research/options.json",
        payload={
            "as_of": artifact_day,
            "rows": [
                {
                    "ticker": "BE",
                    "currency": "USD",
                    "spot": 170.0,
                    "expiry_count": 1,
                    "captured_at": f"{option_day}T20:00:00Z" if option_day else "",
                    "aggregate": {
                        "call_oi_wall": {"strike": 171.0},
                        "put_oi_wall": {"strike": 150.0},
                    },
                }
            ],
        },
        kind="options",
        as_of=artifact_day,
    ).ref
    prior_refs = [
        ref
        for ref in store.immutable_snapshots.load(
            base_manifest.run_id, verify_artifacts=False
        ).manifest.artifacts
        if ref.key not in {"research/technical.json", "research/options.json"}
    ]
    store.immutable_snapshots.publish(
        scope="research",
        source="synthetic-stale-price",
        artifacts=[*prior_refs, new_tech, options_ref],
    )
    manifest = store.latest_manifest()
    assert manifest is not None

    watchlist = WatchlistStore(data_root)
    seed_watchlist(watchlist, "BE")
    app = create_app(
        Settings(data_root=data_root, alert_monitor_enabled=False, embedded_worker=False),
        credential_store=InMemoryCredentialStore(),
    )
    ledger = app.state.research
    client = TestClient(app)

    default_ids = {a.alert_id for a in ledger.alerts("BE", manifest)}
    route_ids = {a["alertId"] for a in client.get("/v1/research/BE/alerts").json()}
    overview_ids = {a.alert_id for a in ledger.overview(manifest, ticker="BE").alerts}
    lens_ids = {
        a.alert_id for a in ledger.lens_snapshot("BE", "ledger", manifest, detail="full").alerts
    }
    ctx_alerts = AnalysisContextBuilder(store, watchlist).build(
        manifest, "technical_regime", ticker="BE"
    )["alerts"]
    ctx_ids = {a["alertId"] for a in ctx_alerts}

    for ids in (default_ids, route_ids, overview_ids, lens_ids, ctx_ids):
        assert "BE:position:support-breach" not in ids
        assert "BE:options:callWall" not in ids
        assert "BE:technical:weak" in ids
        assert "BE:portfolio:concentration" in ids

    snapshot_map = {a.alert_id: a for a in ledger.snapshot_alerts("BE", manifest)}
    assert "BE:position:support-breach" in snapshot_map
    assert snapshot_map["BE:position:support-breach"].as_of == (technical_day or artifact_day)
    assert "BE:options:callWall" in snapshot_map

    open_now = datetime(2026, 8, 3, 15, 5, tzinfo=UTC)
    app.state.alert_monitor.live_store._now = lambda: open_now
    app.state.alert_monitor.live_store.save(
        {
            "schemaVersion": 2,
            "snapshotRunId": manifest.run_id,
            "heldIntervalSeconds": 300,
            "tickerStates": {"BE": {"held": True, "calendar": "XNYS", "status": "fresh"}},
            "quotes": {
                "BE": {
                    "price": 170.0,
                    "currency": "USD",
                    "ticker": "BE",
                    "asOf": "2026-08-03T15:00:00+00:00",
                    "calendar": "XNYS",
                    "currentSession": True,
                    "validForAlerts": True,
                }
            },
            "alerts": {},
        }
    )
    live_route_ids = {a["alertId"] for a in client.get("/v1/research/BE/alerts").json()}
    quote_row = app.state.alert_monitor.live_store.load()["quotes"]["BE"]
    monitor_ids = {
        a.alert_id for a in ledger.alerts("BE", manifest, live_quote_row=quote_row, now=open_now)
    }
    for ids in (live_route_ids, monitor_ids):
        assert ("BE:position:support-breach" in ids) is support
        assert ("BE:options:callWall" in ids) is wall
    if artifact_day == "2025-01-01":
        assert {"BE:stale:technical", "BE:stale:options"} <= monitor_ids

    app.state.alert_monitor.live_store._now = lambda: datetime(2026, 8, 3, 21, 5, tzinfo=UTC)
    closed_route_ids = {a["alertId"] for a in client.get("/v1/research/BE/alerts").json()}
    assert "BE:position:support-breach" not in closed_route_ids
    assert "BE:options:callWall" not in closed_route_ids
    assert "BE:technical:weak" in closed_route_ids


def test_corrupt_single_ticker_pin_listing_does_not_kill_alert_monitor_thread(
    tmp_path: Path,
) -> None:
    import threading

    from trading_max.infrastructure import ArtifactIntegrityError

    now = datetime(2026, 8, 3, 15, 0, tzinfo=UTC)
    manifest = SnapshotManifest(
        run_id="run-corrupt-pin",
        created_at=now - timedelta(minutes=5),
        scope="all",
        source="synthetic",
        artifacts=[],
    )
    store = SimpleNamespace(latest_manifest=lambda: manifest)
    live = LiveAlertStore(tmp_path, now=lambda: now)

    faults = {"bad_pin": True, "cycle_boom": False}
    cycle_events = [threading.Event(), threading.Event(), threading.Event()]
    cycle_counter = {"n": 0}

    class FakePin:
        base_venue = SimpleNamespace(
            us_otc=False, conflict=False, calendar="XNYS", mic="XNYS", venues=("XNYS",)
        )

        def venue(self, *_claims):
            return self.base_venue

    def _instruments(_manifest):
        if faults["cycle_boom"]:
            faults["cycle_boom"] = False
            cycle_events[1].set()
            raise RuntimeError("transient cycle boom")
        return [
            SimpleNamespace(ticker="GOOD", exchange="NYSE", bloomberg_ticker="", held=True),
            SimpleNamespace(ticker="BAD", exchange="NYSE", bloomberg_ticker="", held=True),
        ]

    def _pin_listing(ticker, _manifest):
        if ticker == "BAD" and faults["bad_pin"]:
            raise ArtifactIntegrityError("corrupt listing envelope")
        return FakePin()

    def _alerts(
        ticker,
        _manifest,
        *,
        live_quote_row=None,
        require_live_price=True,
        now=None,
        calendar_provider=None,
    ):
        if live_quote_row is None:
            return []
        return [
            ResearchAlert(
                alert_id=f"{ticker}:position:support-breach",
                ticker=ticker,
                alert_type="position",
                severity="critical",
                title="Breach",
                message=f"{ticker} breached",
                as_of=str(live_quote_row["asOf"]),
            )
        ]

    class TrackingQuotes:
        def fetch(self, tickers):
            return {
                t: {
                    "price": 100.0,
                    "currency": "USD",
                    "ticker": t,
                    "asOf": "2026-08-03T15:00:00+00:00",
                }
                for t in tickers
            }

    research = SimpleNamespace(
        instruments=_instruments,
        pin_listing=_pin_listing,
        alerts=_alerts,
    )
    monitor = AlertMonitor(
        store,  # type: ignore[arg-type]
        research,  # type: ignore[arg-type]
        live,
        enabled=True,
        quote_provider=TrackingQuotes(),
        now=lambda: now,
    )
    orig_merge_save = live.merge_save

    def _signaling_merge_save(candidate, **kwargs):
        result = orig_merge_save(candidate, **kwargs)
        idx = cycle_counter["n"]
        cycle_counter["n"] += 1
        if idx == 0:
            cycle_events[0].set()
        elif not faults["bad_pin"] and result.get("phase") == "idle":
            cycle_events[2].set()
        return result

    live.merge_save = _signaling_merge_save  # type: ignore[method-assign]
    error_saved = threading.Event()
    orig_save = live.save

    def _signaling_save(state):
        orig_save(state)
        if state.get("lastError") == "alert_cycle_failed":
            error_saved.set()

    live.save = _signaling_save  # type: ignore[method-assign]

    monitor.start()
    try:
        assert monitor._thread is not None
        worker_ident = monitor._thread.ident

        assert cycle_events[0].wait(timeout=30.0)
        assert monitor._thread.is_alive()
        s1 = live.load()
        assert s1["phase"] == "partial"
        assert s1["validQuoteCount"] == 1
        assert s1["failedQuoteCount"] == 1
        assert s1["tickerStates"]["BAD"]["reason"] == "artifact_unreadable"
        assert s1["tickerStates"]["GOOD"]["status"] == "fresh"
        assert "GOOD:position:support-breach" in s1["alerts"]
        assert "BAD:position:support-breach" not in s1["alerts"]

        report = evaluate_runtime_freshness(
            store=store,
            latest=manifest,
            settings=Settings(data_root=tmp_path),
            alert_monitor=monitor,
            now=now,
        )
        held_src = next(s for s in report.sources if s.source_id == "alert_quotes_held")
        assert held_src.status == "partial"
        assert (
            "artifact_unreadable" in {line.key: line for line in held_src.lines}["BAD"].reason_codes
        )

        faults["cycle_boom"] = True
        monitor._wake.set()
        assert cycle_events[1].wait(timeout=30.0)
        assert error_saved.wait(timeout=30.0)
        assert monitor._thread.is_alive()
        assert monitor._thread.ident == worker_ident
        s2 = live.load()
        assert s2["phase"] == "error"
        assert s2["lastError"] == "alert_cycle_failed"
        assert s2["quotes"]["GOOD"]["price"] == 100.0

        faults["bad_pin"] = False
        monitor._wake.set()
        assert cycle_events[2].wait(timeout=30.0)
        assert monitor._thread.is_alive()
        assert monitor._thread.ident == worker_ident
        s3 = live.load()
        assert s3["phase"] == "idle"
        assert s3["validQuoteCount"] == 2
        assert s3["failedQuoteCount"] == 0
        assert s3["tickerStates"]["BAD"]["status"] == "fresh"
        assert "GOOD:position:support-breach" in s3["alerts"]
        assert "BAD:position:support-breach" in s3["alerts"]
    finally:
        monitor.close()


def test_xses_after_year_boundary_is_unknown_in_monitor_and_freshness(tmp_path: Path) -> None:
    from trading_max_api.alert_monitor import (
        ApiSessionCalendarProvider,
        classify_session_clock,
    )

    jan_2027 = datetime(2027, 1, 18, 4, 0, tzinfo=UTC)
    provider = ApiSessionCalendarProvider()
    assert classify_session_clock("XSES", jan_2027, provider) is None

    manifest = SnapshotManifest(
        run_id="run-xses-2027",
        created_at=jan_2027 - timedelta(minutes=10),
        scope="all",
        source="synthetic",
        artifacts=[],
    )
    store = SimpleNamespace(latest_manifest=lambda: manifest)
    live = LiveAlertStore(tmp_path, now=lambda: jan_2027)
    quotes = SequencedQuotes([{}])
    research = SimpleNamespace(
        instruments=lambda _m: [
            SimpleNamespace(ticker="SYN.SI", exchange="SES", bloomberg_ticker="", held=True)
        ],
        alerts=lambda _t, _m, **kwargs: [],
    )
    monitor = AlertMonitor(
        store,  # type: ignore[arg-type]
        research,  # type: ignore[arg-type]
        live,
        enabled=True,
        quote_provider=quotes,
        calendar_provider=provider,
        now=lambda: jan_2027,
    )

    pre_report = evaluate_runtime_freshness(
        store=store,
        latest=manifest,
        settings=Settings(data_root=tmp_path),
        alert_monitor=monitor,
        calendar_provider=provider,
        now=jan_2027,
    )
    pre_held = next(s for s in pre_report.sources if s.source_id == "alert_quotes_held")
    assert pre_held.failed is True
    assert pre_held.closed is False
    assert "unknown_exchange" in pre_held.reason_codes

    state = monitor.run_once()
    assert quotes.requests == []
    assert state["phase"] == "error"
    assert state["lastError"] == "unknown_exchange"
    assert state["closedQuoteCount"] == 0
    assert state["failedQuoteCount"] == 1
    assert state["tickerStates"]["SYN.SI"]["status"] == "unknown"
    assert state["tickerStates"]["SYN.SI"]["reason"] == "unknown_exchange"
    assert state["tickerStates"]["SYN.SI"]["calendar"] == "XSES"
    assert state["tickerStates"]["SYN.SI"]["marketOpen"] is None


def test_corrupt_per_account_performance_and_coverage_backed_research_bodies_are_detected(
    tmp_path: Path,
) -> None:
    from trading_max.research.news import NEWS_KEY

    now = datetime(2026, 12, 3, 15, 0, tzinfo=UTC)
    fresh_ts = (now - timedelta(minutes=10)).isoformat()
    store = ArtifactStore(tmp_path)

    perf_a = _put_json(
        store,
        key="account/performance_a.json",
        payload={"twr_total_return": 0.12},
        generated_at=now - timedelta(minutes=10),
    )
    tech_ref = _put_json(
        store,
        key="research/technical.json",
        payload={
            "generated_at": fresh_ts,
            "tickers": ["EQ1"],
            "rowClocks": {
                "EQ1": {"state": "available", "lastSuccessfulAt": fresh_ts, "asOf": fresh_ts}
            },
        },
        generated_at=now - timedelta(minutes=10),
    )
    fund_ref = _put_json(
        store,
        key="research/fundamentals.json",
        payload={
            "generated_at": fresh_ts,
            "tickers": ["EQ1"],
            "rowClocks": {
                "EQ1": {"state": "available", "lastSuccessfulAt": fresh_ts, "asOf": fresh_ts}
            },
        },
        generated_at=now - timedelta(minutes=10),
    )
    coverage_ref = _put_json(
        store,
        key="research/coverage.json",
        payload={
            "rows": [
                {
                    "ticker": "EQ1",
                    "datasets": {
                        "technical": {
                            "state": "available",
                            "lastSuccessfulAt": fresh_ts,
                            "asOf": fresh_ts,
                        },
                        "fundamentals": {
                            "state": "available",
                            "lastSuccessfulAt": fresh_ts,
                            "asOf": fresh_ts,
                        },
                    },
                }
            ]
        },
        generated_at=now - timedelta(minutes=10),
    )
    news_body = _put_json(
        store,
        key=NEWS_KEY,
        payload={"securities": {"EQ1": {"items": []}}},
        generated_at=now - timedelta(minutes=10),
    )
    news_status = _put_json(
        store,
        key=NEWS_STATUS_KEY,
        payload={"securities": {"EQ1": {"checked_at": fresh_ts, "as_of": fresh_ts, "error": None}}},
        generated_at=now - timedelta(minutes=10),
    )
    store.immutable_snapshots.publish(
        scope="all",
        source="synthetic",
        artifacts=[perf_a, tech_ref, fund_ref, coverage_ref, news_body, news_status],
        created_at=now,
    )
    manifest = store.latest_manifest()
    assert manifest is not None

    store.immutable_artifacts.path_for(perf_a.artifact_id).write_bytes(b"{corrupt-perf")
    store.immutable_artifacts.path_for(tech_ref.artifact_id).write_bytes(b"{corrupt-tech")
    store.immutable_artifacts.path_for(news_body.artifact_id).write_bytes(b"{corrupt-news")

    read_counts: dict[str, int] = {}
    orig_read_json = store.read_json

    def _counting_read(run_id: str, key: str):
        read_counts[key] = read_counts.get(key, 0) + 1
        return orig_read_json(run_id, key)

    store.read_json = _counting_read  # type: ignore[method-assign]
    settings = Settings(
        data_root=tmp_path,
        performance_enabled=True,
        research_enabled=True,
        nightly_enabled=True,
    )
    first = evaluate_runtime_freshness(
        store=store,
        latest=manifest,
        settings=settings,
        broker_profiles=("invest",),
        now=now,
    )
    by_id = {s.source_id: s for s in first.sources}
    assert by_id["performance"].failed is True
    assert "artifact_unreadable" in by_id["performance"].reason_codes
    assert by_id["research_technical"].failed is True
    assert "artifact_unreadable" in by_id["research_technical"].reason_codes
    assert by_id["research_news"].failed is True
    assert "artifact_unreadable" in by_id["research_news"].reason_codes
    assert by_id["research_fundamentals"].status == "fresh"
    assert by_id["research_fundamentals"].failed is False
    assert read_counts["research/fundamentals.json"] == 1

    second = evaluate_runtime_freshness(
        store=store,
        latest=manifest,
        settings=settings,
        broker_profiles=("invest",),
        now=now,
    )
    by_id_2 = {s.source_id: s for s in second.sources}
    assert by_id_2["research_fundamentals"].status == "fresh"
    assert by_id_2["performance"].failed is True
    assert by_id_2["research_technical"].failed is True
    assert read_counts["research/fundamentals.json"] == 1
    assert read_counts["account/performance_a.json"] == 2


def test_multi_instance_interleaving_preserves_newer_cycle_additions_and_removals(
    tmp_path: Path,
) -> None:
    store_new = LiveAlertStore(tmp_path)
    store_old = LiveAlertStore(tmp_path)
    assert store_new._lock is store_old._lock

    def _row(ticker: str, price: float, ts: str) -> tuple[dict, dict, dict]:
        return (
            {
                "held": True,
                "calendar": "XNYS",
                "status": "fresh",
                "reason": None,
                "marketOpen": True,
                "cycleStartedAt": ts,
                "lastAttemptAt": ts,
                "lastSuccessAt": ts,
            },
            {
                "price": price,
                "currency": "USD",
                "asOf": ts,
                "calendar": "XNYS",
                "currentSession": True,
                "validForAlerts": True,
            },
            {
                "alertId": f"{ticker}:technical:weak",
                "ticker": ticker,
                "alertType": "technical",
                "firstSeenAt": ts,
                "lastSeenAt": ts,
            },
        )

    ts_old = "2026-08-03T15:00:00+00:00"
    ts_new = "2026-08-03T15:01:00+00:00"
    a_new_s, a_new_q, a_new_al = _row("AAA", 101.0, ts_new)
    b_new_s, b_new_q, b_new_al = _row("BBB", 202.0, ts_new)
    a_old_s, a_old_q, a_old_al = _row("AAA", 100.0, ts_old)

    store_new.merge_save(
        {
            "schemaVersion": 2,
            "snapshotRunId": "NEW",
            "cycleStartedAt": ts_new,
            "lastAttemptAt": ts_new,
            "lastSuccessAt": ts_new,
            "heldUpdatedAt": ts_new,
            "phase": "idle",
            "tickerStates": {"AAA": a_new_s, "BBB": b_new_s},
            "quotes": {"AAA": a_new_q, "BBB": b_new_q},
            "alerts": {a_new_al["alertId"]: a_new_al, b_new_al["alertId"]: b_new_al},
        }
    )
    after_add = store_old.merge_save(
        {
            "schemaVersion": 2,
            "snapshotRunId": "OLD",
            "cycleStartedAt": ts_old,
            "lastAttemptAt": ts_old,
            "lastSuccessAt": ts_old,
            "heldUpdatedAt": ts_old,
            "phase": "idle",
            "tickerStates": {"AAA": a_old_s},
            "quotes": {"AAA": a_old_q},
            "alerts": {a_old_al["alertId"]: a_old_al},
        }
    )
    assert after_add["snapshotRunId"] == "NEW"
    assert set(after_add["tickerStates"]) == {"AAA", "BBB"}
    assert set(after_add["quotes"]) == {"AAA", "BBB"}
    assert after_add["quotes"]["AAA"]["price"] == 101.0
    assert after_add["quotes"]["BBB"]["price"] == 202.0
    assert set(after_add["alerts"]) == {"AAA:technical:weak", "BBB:technical:weak"}
    assert after_add["validQuoteCount"] == 2

    ts_prior = "2026-08-03T14:50:00+00:00"
    ts_mid = "2026-08-03T15:02:00+00:00"
    ts_top = "2026-08-03T15:03:00+00:00"
    a_prior_s, a_prior_q, a_prior_al = _row("AAA", 99.0, ts_prior)
    b_top_s, b_top_q, b_top_al = _row("BBB", 205.0, ts_top)
    a_mid_s, a_mid_q, a_mid_al = _row("AAA", 105.0, ts_mid)
    store_new.save(
        {
            "schemaVersion": 2,
            "snapshotRunId": "NEW2",
            "cycleStartedAt": ts_top,
            "lastAttemptAt": ts_top,
            "phase": "idle",
            "tickerStates": {"AAA": a_prior_s, "BBB": b_top_s},
            "quotes": {"AAA": a_prior_q, "BBB": b_top_q},
            "alerts": {a_prior_al["alertId"]: a_prior_al, b_top_al["alertId"]: b_top_al},
        }
    )
    after_mid = store_old.merge_save(
        {
            "schemaVersion": 2,
            "snapshotRunId": "OLD2",
            "cycleStartedAt": ts_mid,
            "lastAttemptAt": ts_mid,
            "phase": "idle",
            "tickerStates": {"AAA": a_mid_s},
            "quotes": {"AAA": a_mid_q},
            "alerts": {a_mid_al["alertId"]: a_mid_al},
        }
    )
    assert after_mid["snapshotRunId"] == "NEW2"
    assert set(after_mid["tickerStates"]) == {"AAA", "BBB"}
    assert after_mid["quotes"]["AAA"]["price"] == 105.0
    assert after_mid["quotes"]["BBB"]["price"] == 205.0

    ts_rem_old = "2026-08-03T15:04:00+00:00"
    ts_rem_new = "2026-08-03T15:05:00+00:00"
    a_rn_s, a_rn_q, a_rn_al = _row("AAA", 110.0, ts_rem_new)
    a_ro_s, a_ro_q, a_ro_al = _row("AAA", 108.0, ts_rem_old)
    b_ro_s, b_ro_q, b_ro_al = _row("BBB", 208.0, ts_rem_old)
    store_new.merge_save(
        {
            "schemaVersion": 2,
            "snapshotRunId": "NEW3",
            "cycleStartedAt": ts_rem_new,
            "lastAttemptAt": ts_rem_new,
            "phase": "idle",
            "tickerStates": {"AAA": a_rn_s},
            "quotes": {"AAA": a_rn_q},
            "alerts": {a_rn_al["alertId"]: a_rn_al},
        }
    )
    after_remove = store_old.merge_save(
        {
            "schemaVersion": 2,
            "snapshotRunId": "OLD3",
            "cycleStartedAt": ts_rem_old,
            "lastAttemptAt": ts_rem_old,
            "phase": "idle",
            "tickerStates": {"AAA": a_ro_s, "BBB": b_ro_s},
            "quotes": {"AAA": a_ro_q, "BBB": b_ro_q},
            "alerts": {a_ro_al["alertId"]: a_ro_al, b_ro_al["alertId"]: b_ro_al},
        }
    )
    assert after_remove["snapshotRunId"] == "NEW3"
    assert list(after_remove["tickerStates"]) == ["AAA"]
    assert list(after_remove["quotes"]) == ["AAA"]
    assert list(after_remove["alerts"]) == ["AAA:technical:weak"]
    assert after_remove["validQuoteCount"] == 1

    ts_emp_old = "2026-08-03T15:06:00+00:00"
    ts_emp_new = "2026-08-03T15:07:00+00:00"
    a_eo_s, a_eo_q, a_eo_al = _row("AAA", 111.0, ts_emp_old)
    store_new.merge_save(
        {
            "schemaVersion": 2,
            "snapshotRunId": "NEW4",
            "cycleStartedAt": ts_emp_new,
            "lastAttemptAt": ts_emp_new,
            "phase": "idle",
            "tickerStates": {},
            "quotes": {},
            "alerts": {},
        }
    )
    after_empty = store_old.merge_save(
        {
            "schemaVersion": 2,
            "snapshotRunId": "OLD4",
            "cycleStartedAt": ts_emp_old,
            "lastAttemptAt": ts_emp_old,
            "phase": "idle",
            "tickerStates": {"AAA": a_eo_s},
            "quotes": {"AAA": a_eo_q},
            "alerts": {a_eo_al["alertId"]: a_eo_al},
        }
    )
    assert after_empty["snapshotRunId"] == "NEW4"
    assert after_empty["tickerStates"] == {}
    assert after_empty["quotes"] == {}
    assert after_empty["alerts"] == {}
    assert after_empty["phase"] == "idle"


def test_first_due_matches_scheduler_slots_and_reports_failed_first_run_without_snapshot(
    tmp_path: Path,
) -> None:
    from trading_max_api.intraday_scheduler import IntradayScheduler
    from trading_max_api.models import JobRecord, JobStatus
    from trading_max_api.scheduler import NightlyScheduler

    class StubJobs:
        def __init__(self, records: list[JobRecord] | None = None) -> None:
            self.records: list[JobRecord] = list(records or [])

        def list(self, limit: int = 20) -> list[JobRecord]:
            return list(self.records[:limit])

        def submit(self, scope: str, *, skip_sync: bool, trigger: str, scheduled_for: datetime):
            raise AssertionError("freshness evaluation must not submit jobs")

    def _job(
        *,
        job_id: str,
        scope: str,
        trigger: str,
        status: JobStatus,
        scheduled_for: datetime,
        created_at: datetime,
        finished_at: datetime | None = None,
    ) -> JobRecord:
        return JobRecord(
            job_id=job_id,
            scope=scope,  # type: ignore[arg-type]
            trigger=trigger,  # type: ignore[arg-type]
            status=status,
            skip_sync=False,
            created_at=created_at,
            started_at=created_at,
            finished_at=finished_at,
            scheduled_for=scheduled_for,
            error="synthetic failure" if status == JobStatus.FAILED else None,
        )

    store = ArtifactStore(tmp_path)
    flow_calls = {"n": 0}
    jobs = StubJobs()
    live_sched = IntradayScheduler(
        jobs,
        enabled=True,
        timezone="UTC",
        interval_seconds=600,
        window_start="00:00",
        window_end="00:00",
        weekdays=(1, 2, 3, 4, 5, 6, 7),
        scope="live",
        trigger="live",
        flow_diagnostics=lambda: flow_calls.__setitem__("n", flow_calls["n"] + 1),  # type: ignore[arg-type,return-value]
        now=lambda: datetime(2026, 12, 3, 16, 0, tzinfo=UTC),
    )

    assert live_sched.first_due_at(datetime(2026, 12, 3, 16, 5, tzinfo=UTC)) == datetime(
        2026, 12, 3, 16, 10, tzinfo=UTC
    )

    at_1601 = datetime(2026, 12, 3, 16, 1, tzinfo=UTC)
    before_fail = evaluate_runtime_freshness(
        store=store,
        latest=None,
        settings=Settings(data_root=tmp_path, intraday_enabled=True),
        intraday_scheduler=live_sched,
        broker_profiles=("invest",),
        now=at_1601,
    )
    live_before = next(s for s in before_fail.sources if s.source_id == "broker_live")
    assert live_before.status == "not_due"
    assert live_before.failed is False
    assert "awaiting_first_run" in live_before.reason_codes
    assert live_before.lines[0].due_at == datetime(2026, 12, 3, 16, 10, tzinfo=UTC)

    jobs.records.append(
        _job(
            job_id="live-fail-1",
            scope="live",
            trigger="live",
            status=JobStatus.FAILED,
            scheduled_for=datetime(2026, 12, 3, 16, 0, tzinfo=UTC),
            created_at=datetime(2026, 12, 3, 16, 0, 5, tzinfo=UTC),
            finished_at=at_1601,
        )
    )
    after_fail = evaluate_runtime_freshness(
        store=store,
        latest=None,
        settings=Settings(data_root=tmp_path, intraday_enabled=True),
        intraday_scheduler=live_sched,
        broker_profiles=("invest",),
        now=at_1601,
    )
    live_failed = next(s for s in after_fail.sources if s.source_id == "broker_live")
    assert live_failed.status == "never_succeeded"
    assert live_failed.failed is True
    assert "fetch_error" in live_failed.reason_codes
    assert "awaiting_first_run" not in live_failed.reason_codes
    assert flow_calls["n"] == 0
    assert live_sched._consecutive_failures == 0

    win_jobs = StubJobs()
    win_sched = IntradayScheduler(
        win_jobs,
        enabled=True,
        timezone="UTC",
        interval_seconds=600,
        window_start="08:00",
        window_end="22:00",
        weekdays=(1, 2, 3, 4, 5),
        scope="live",
        trigger="live",
        now=lambda: datetime(2026, 12, 3, 7, 30, tzinfo=UTC),
    )
    assert win_sched.first_due_at(datetime(2026, 12, 3, 7, 30, tzinfo=UTC)) == datetime(
        2026, 12, 3, 8, 0, tzinfo=UTC
    )
    after_open_no_job = evaluate_runtime_freshness(
        store=store,
        latest=None,
        settings=Settings(data_root=tmp_path, intraday_enabled=True),
        intraday_scheduler=win_sched,
        broker_profiles=("invest",),
        now=datetime(2026, 12, 3, 8, 0, 30, tzinfo=UTC),
    )
    assert next(s for s in after_open_no_job.sources if s.source_id == "broker_live").failed is True

    win_jobs.records.append(
        _job(
            job_id="win-run-1",
            scope="live",
            trigger="live",
            status=JobStatus.RUNNING,
            scheduled_for=datetime(2026, 12, 3, 8, 0, tzinfo=UTC),
            created_at=datetime(2026, 12, 3, 8, 0, 1, tzinfo=UTC),
        )
    )
    after_open_running = evaluate_runtime_freshness(
        store=store,
        latest=None,
        settings=Settings(data_root=tmp_path, intraday_enabled=True),
        intraday_scheduler=win_sched,
        broker_profiles=("invest",),
        now=datetime(2026, 12, 3, 8, 0, 30, tzinfo=UTC),
    )
    running_live = next(s for s in after_open_running.sources if s.source_id == "broker_live")
    assert running_live.status == "not_due"
    assert running_live.failed is False
    assert "awaiting_first_run" in running_live.reason_codes

    perf_jobs = StubJobs(
        [
            _job(
                job_id="perf-fail-1",
                scope="performance",
                trigger="performance",
                status=JobStatus.FAILED,
                scheduled_for=datetime(2026, 12, 3, 16, 0, tzinfo=UTC),
                created_at=datetime(2026, 12, 3, 16, 0, 2, tzinfo=UTC),
                finished_at=at_1601,
            )
        ]
    )
    perf_sched = IntradayScheduler(
        perf_jobs,
        enabled=True,
        timezone="UTC",
        interval_seconds=1800,
        window_start="00:00",
        window_end="00:00",
        weekdays=(1, 2, 3, 4, 5, 6, 7),
        scope="performance",
        trigger="performance",
        performance=True,
        now=lambda: datetime(2026, 12, 3, 16, 0, tzinfo=UTC),
    )
    nightly_jobs = StubJobs(
        [
            _job(
                job_id="nightly-fail-1",
                scope="all",
                trigger="reconciliation",
                status=JobStatus.FAILED,
                scheduled_for=datetime(2026, 12, 3, 12, 0, tzinfo=UTC),
                created_at=datetime(2026, 12, 3, 16, 0, 3, tzinfo=UTC),
                finished_at=at_1601,
            )
        ]
    )
    nightly_sched = NightlyScheduler(
        nightly_jobs,
        enabled=True,
        timezone="UTC",
        local_times=("06:30", "12:00", "17:30", "22:30"),
        reconciliation_local_time="22:30",
        now=lambda: datetime(2026, 12, 3, 16, 0, tzinfo=UTC),
    )
    all_failed = evaluate_runtime_freshness(
        store=store,
        latest=None,
        settings=Settings(
            data_root=tmp_path,
            performance_enabled=True,
            research_enabled=True,
            nightly_enabled=True,
        ),
        performance_scheduler=perf_sched,
        scheduler=nightly_sched,
        broker_profiles=("invest",),
        now=at_1601,
    )
    by_id = {s.source_id: s for s in all_failed.sources}
    for sid in ("performance", "broker_reconciliation", "research_market", "macro_calendar"):
        assert by_id[sid].status == "never_succeeded", sid
        assert by_id[sid].failed is True, sid
        assert "fetch_error" in by_id[sid].reason_codes, sid


def test_alert_monitor_reuses_unchanged_alerts_and_recomputes_on_input_change(
    research_root: Path,
    tmp_path: Path,
    typed_fixture,
    monkeypatch,
    seed_watchlist,
) -> None:
    data_root = tmp_path / "runtime"
    store = ArtifactStore(data_root)
    base_manifest = typed_fixture(research_root, store)
    tech_payload = store.read_json(base_manifest.run_id, "research/technical.json")
    for row in tech_payload["rows"]:
        if row.get("ticker") == "BE":
            row["price"] = 170.0
            row["currency"] = "USD"
            row["technical_score"] = 20
            row["as_of"] = "2026-08-03"
            row["structure"]["support20"] = 180.0
    tech_ref = store.immutable_artifacts.put_json(
        key="research/technical.json",
        payload=tech_payload,
        kind="technical",
        as_of="2026-08-03",
    ).ref
    prior_refs = [
        ref
        for ref in store.immutable_snapshots.load(
            base_manifest.run_id, verify_artifacts=False
        ).manifest.artifacts
        if ref.key != "research/technical.json"
    ]
    store.immutable_snapshots.publish(
        scope="research",
        source="synthetic-cache-test",
        artifacts=[*prior_refs, tech_ref],
    )

    watchlist = WatchlistStore(data_root)
    seed_watchlist(watchlist, "BE")
    live = LiveAlertStore(data_root)
    ledger = ResearchLedger(store, watchlist, live)

    alert_calls: list[str] = []
    orig_alerts = ledger.alerts

    def _counting_alerts(ticker, manifest, **kwargs):
        alert_calls.append(ticker)
        return orig_alerts(ticker, manifest, **kwargs)

    monkeypatch.setattr(ledger, "alerts", _counting_alerts)

    clock = MutableClock(datetime(2026, 8, 3, 21, 0, tzinfo=UTC))
    quotes = SequencedQuotes(
        [
            {
                "BE": {
                    "price": 170.0,
                    "currency": "USD",
                    "ticker": "BE",
                    "asOf": "2026-08-04T15:00:00+00:00",
                }
            }
        ]
    )
    monitor = AlertMonitor(
        store,
        ledger,
        live,
        enabled=True,
        quote_provider=quotes,
        now=clock,
    )

    s1 = monitor.run_once()
    assert s1["phase"] == "paused"
    assert len(alert_calls) == 1
    assert "BE:technical:weak" in s1["alerts"]
    assert "BE:position:support-breach" not in s1["alerts"]
    weak_first_seen = s1["alerts"]["BE:technical:weak"]["firstSeenAt"]

    clock.current = datetime(2026, 8, 3, 21, 0, 30, tzinfo=UTC)
    s2 = monitor.run_once()
    assert len(alert_calls) == 1
    assert s2["alerts"]["BE:technical:weak"]["firstSeenAt"] == weak_first_seen
    assert "BE:position:support-breach" not in s2["alerts"]

    clock.current = datetime(2026, 8, 4, 15, 0, tzinfo=UTC)
    s3 = monitor.run_once()
    assert len(alert_calls) == 2
    assert "BE:position:support-breach" in s3["alerts"]
    assert s3["alerts"]["BE:technical:weak"]["firstSeenAt"] == weak_first_seen
    breach_first_seen = s3["alerts"]["BE:position:support-breach"]["firstSeenAt"]

    clock.current = datetime(2026, 8, 4, 15, 0, 30, tzinfo=UTC)
    s4 = monitor.run_once()
    assert len(alert_calls) == 2
    assert s4["alerts"]["BE:position:support-breach"]["firstSeenAt"] == breach_first_seen
    assert s4["alerts"]["BE:technical:weak"]["firstSeenAt"] == weak_first_seen

    clock.current = datetime(2026, 8, 20, 21, 0, tzinfo=UTC)
    s5 = monitor.run_once()
    assert len(alert_calls) == 3
    assert "BE:stale:technical" in s5["alerts"]
    assert "BE:position:support-breach" not in s5["alerts"]
    assert s5["alerts"]["BE:technical:weak"]["firstSeenAt"] == weak_first_seen

    clock.current = datetime(2026, 8, 20, 21, 0, 30, tzinfo=UTC)
    monitor.run_once()
    assert len(alert_calls) == 3

    store.immutable_snapshots.publish(
        scope="research",
        source="synthetic-cache-test-2",
        artifacts=[*prior_refs, tech_ref],
    )
    clock.current = datetime(2026, 8, 20, 21, 1, tzinfo=UTC)
    monitor.run_once()
    assert len(alert_calls) == 4


def test_cached_research_overview_and_ledger_withdraw_expired_live_alerts(
    research_root: Path,
    tmp_path: Path,
    typed_fixture,
    seed_watchlist,
) -> None:
    data_root = tmp_path / "runtime"
    store = ArtifactStore(data_root)
    base_manifest = typed_fixture(research_root, store)

    tech_payload = store.read_json(base_manifest.run_id, "research/technical.json")
    for row in tech_payload["rows"]:
        if row.get("ticker") == "BE":
            row["price"] = 170.0
            row["currency"] = "USD"
            row["as_of"] = "2026-08-03"
            row["technical_score"] = 20
            row["structure"]["support20"] = 180.0
    tech_ref = store.immutable_artifacts.put_json(
        key="research/technical.json",
        payload=tech_payload,
        kind="technical",
        as_of="2026-08-03",
    ).ref
    options_ref = store.immutable_artifacts.put_json(
        key="research/options.json",
        payload={
            "as_of": "2026-08-03",
            "rows": [
                {
                    "ticker": "BE",
                    "currency": "USD",
                    "spot": 170.0,
                    "expiry_count": 1,
                    "captured_at": "2026-08-03T15:00:00Z",
                    "aggregate": {
                        "call_oi_wall": {"strike": 171.0},
                        "put_oi_wall": {"strike": 150.0},
                    },
                }
            ],
        },
        kind="options",
        as_of="2026-08-03",
    ).ref
    prior_refs = [
        ref
        for ref in store.immutable_snapshots.load(
            base_manifest.run_id, verify_artifacts=False
        ).manifest.artifacts
        if ref.key not in {"research/technical.json", "research/options.json"}
    ]
    store.immutable_snapshots.publish(
        scope="research",
        source="synthetic-http-cache-alerts",
        artifacts=[*prior_refs, tech_ref, options_ref],
    )
    manifest = store.latest_manifest()
    assert manifest is not None

    watchlist = WatchlistStore(data_root)
    seed_watchlist(watchlist, "BE")
    app = create_app(
        Settings(data_root=data_root, alert_monitor_enabled=False, embedded_worker=False),
        credential_store=InMemoryCredentialStore(),
    )
    quote_clock = MutableClock(datetime(2026, 8, 3, 15, 5, tzinfo=UTC))
    app.state.alert_monitor.live_store._now = quote_clock
    app.state.alert_monitor.live_store.save(
        {
            "schemaVersion": 2,
            "snapshotRunId": manifest.run_id,
            "heldIntervalSeconds": 300,
            "tickerStates": {"BE": {"held": True, "calendar": "XNYS", "status": "fresh"}},
            "quotes": {
                "BE": {
                    "price": 170.0,
                    "currency": "USD",
                    "ticker": "BE",
                    "asOf": "2026-08-03T15:00:00+00:00",
                    "calendar": "XNYS",
                    "maxAgeSeconds": 1800,
                    "currentSession": True,
                    "validForAlerts": True,
                }
            },
            "alerts": {},
        }
    )
    client = TestClient(app)
    file_rev_before = app.state.alert_monitor.live_store.revision()

    direct_open = {a["alertId"] for a in client.get("/v1/research/BE/alerts").json()}
    overview_open_resp = client.get("/v1/research?ticker=BE")
    ledger_open_resp = client.get("/v1/research/BE/lens/ledger")
    assert overview_open_resp.status_code == 200
    assert ledger_open_resp.status_code == 200
    overview_open = {a["alertId"] for a in overview_open_resp.json()["alerts"]}
    ledger_open_body = ledger_open_resp.json()
    ledger_open = {a["alertId"] for a in ledger_open_body["alerts"]}
    for ids in (direct_open, overview_open, ledger_open):
        assert "BE:position:support-breach" in ids
        assert "BE:options:callWall" in ids
        assert "BE:technical:weak" in ids

    quote_clock.current = datetime(2026, 8, 3, 15, 31, tzinfo=UTC)
    assert app.state.alert_monitor.live_store.revision() == file_rev_before
    direct_aged = {a["alertId"] for a in client.get("/v1/research/BE/alerts").json()}
    overview_aged = {a["alertId"] for a in client.get("/v1/research?ticker=BE").json()["alerts"]}
    ledger_aged_body = client.get("/v1/research/BE/lens/ledger").json()
    ledger_aged = {a["alertId"] for a in ledger_aged_body["alerts"]}
    for ids in (direct_aged, overview_aged, ledger_aged):
        assert "BE:position:support-breach" not in ids
        assert "BE:options:callWall" not in ids
        assert "BE:technical:weak" in ids
        assert "BE:portfolio:concentration" in ids
    assert ledger_aged_body["dataRevision"] != ledger_open_body["dataRevision"]

    quote_clock.current = datetime(2026, 8, 3, 15, 10, tzinfo=UTC)
    assert "BE:position:support-breach" in {
        a["alertId"] for a in client.get("/v1/research?ticker=BE").json()["alerts"]
    }
    assert "BE:position:support-breach" in {
        a["alertId"] for a in client.get("/v1/research/BE/lens/ledger").json()["alerts"]
    }
    quote_clock.current = datetime(2026, 8, 3, 21, 5, tzinfo=UTC)
    assert app.state.alert_monitor.live_store.revision() == file_rev_before
    direct_closed = {a["alertId"] for a in client.get("/v1/research/BE/alerts").json()}
    overview_closed_resp = client.get("/v1/research?ticker=BE")
    ledger_closed_resp = client.get("/v1/research/BE/lens/ledger")
    assert overview_closed_resp.status_code == 200
    assert ledger_closed_resp.status_code == 200
    overview_closed = {a["alertId"] for a in overview_closed_resp.json()["alerts"]}
    ledger_closed = {a["alertId"] for a in ledger_closed_resp.json()["alerts"]}
    for ids in (direct_closed, overview_closed, ledger_closed):
        assert "BE:position:support-breach" not in ids
        assert "BE:options:callWall" not in ids
        assert "BE:technical:weak" in ids
        assert "BE:portfolio:concentration" in ids


def test_partial_two_account_holdings_preserves_news_failure_and_matches_scheduler_universe(
    tmp_path: Path,
) -> None:
    import json

    from trading_max.application.broker_stages import broker_snapshot_key
    from trading_max_api.models import SecuritySearchResult
    from trading_max_api.typed_jobs import (
        TypedJobManager,
        resolve_scheduled_research_universe,
    )

    now = datetime(2026, 12, 3, 15, 0, tzinfo=UTC)
    fresh_ts = (now - timedelta(minutes=15)).isoformat()

    partial_universe = resolve_scheduled_research_universe(
        watchlist_tickers=["AAA"],
        profiles=("invest", "isa"),
        canonical_broker={"accounts": {"A": {"fetched_at": fresh_ts, "positions": []}}},
    )
    assert partial_universe.broker_known is False

    empty_map_universe = resolve_scheduled_research_universe(
        watchlist_tickers=["AAA"],
        profiles=("invest", "isa"),
        canonical_broker={"accounts": {}},
    )
    assert empty_map_universe.broker_known is False

    complete_universe = resolve_scheduled_research_universe(
        watchlist_tickers=["AAA"],
        profiles=("invest", "isa"),
        canonical_broker={
            "accounts": {
                "A": {"fetched_at": fresh_ts, "positions": []},
                "B": {"fetched_at": fresh_ts, "positions": []},
            }
        },
    )
    assert complete_universe.broker_known is True

    for case_name, with_warnings in (("with-warnings", True), ("error-row-only", False)):
        root = tmp_path / case_name
        store = ArtifactStore(root)
        broker_ref = _put_json(
            store,
            key="account/broker_snapshot_metrics.json",
            payload={"accounts": {"A": {"fetched_at": fresh_ts, "positions": []}}},
            generated_at=now - timedelta(minutes=10),
        )
        news_ref = store.immutable_artifacts.put_json(
            key=NEWS_STATUS_KEY,
            kind="research.security_news.status",
            payload={
                "securities": {
                    "AAA": {"checked_at": fresh_ts, "as_of": fresh_ts, "error": None},
                    "HELD": {"checked_at": fresh_ts, "as_of": None, "error": "fetch_error"},
                }
            },
            quality=(
                ArtifactQuality(status="warning", warnings=["HELD"])
                if with_warnings
                else ArtifactQuality()
            ),
        ).ref.model_copy(update={"generated_at": now - timedelta(minutes=10)})
        store.immutable_snapshots.publish(
            scope="all",
            source="synthetic",
            artifacts=[broker_ref, news_ref],
            created_at=now,
        )
        wl = WatchlistStore(root)
        wl.add(
            SecuritySearchResult(
                ticker="AAA",
                name="AAA",
                exchange="NYSE",
                bloomberg_ticker="AAA US Equity",
                figi="BBG000000911",
            )
        )
        report = evaluate_runtime_freshness(
            store=store,
            latest=store.latest_manifest(),
            settings=Settings(data_root=root, research_enabled=True, nightly_enabled=True),
            watchlist=wl,
            broker_profiles=("invest", "isa"),
            now=now,
        )
        news_src = next(s for s in report.sources if s.source_id == "research_news")
        assert news_src.status == "partial", case_name
        assert news_src.failed is True, case_name
        assert news_src.counts.failed == 1, case_name
        assert "HELD" in {line.key for line in news_src.lines}, case_name
        assert "fetch_error" in {line.key: line for line in news_src.lines}["HELD"].reason_codes

    parity_root = tmp_path / "parity"
    pstore = ArtifactStore(parity_root)
    canon_ref = _put_json(
        pstore,
        key="account/broker_snapshot_metrics.json",
        payload={
            "accounts": {
                "A": {
                    "fetched_at": fresh_ts,
                    "positions": [{"ticker": "SNAPONLY", "quantity": "1"}],
                }
            }
        },
        generated_at=now - timedelta(minutes=10),
    )
    isa_profile_ref = _put_json(
        pstore,
        key=broker_snapshot_key("isa", intraday=False),
        payload={
            "profile": "isa",
            "fetched_at": fresh_ts,
            "positions": [{"ticker": "ISAPROF", "quantity": "3"}],
        },
        generated_at=now - timedelta(minutes=10),
    )
    pnews_ref = _put_json(
        pstore,
        key=NEWS_STATUS_KEY,
        payload={
            "securities": {
                "AAA": {"checked_at": fresh_ts, "as_of": fresh_ts, "error": None},
                "RAWONLY": {"checked_at": fresh_ts, "as_of": fresh_ts, "error": None},
                "ISAPROF": {"checked_at": fresh_ts, "as_of": None, "error": "fetch_error"},
            }
        },
        generated_at=now - timedelta(minutes=10),
    )
    pstore.immutable_snapshots.publish(
        scope="all",
        source="synthetic",
        artifacts=[canon_ref, isa_profile_ref, pnews_ref],
        created_at=now,
    )
    raw_dir = parity_root / "trading212" / "invest" / "snapshots"
    raw_dir.mkdir(parents=True, exist_ok=True)
    (raw_dir / "snapshot_20261203T144500Z.json").write_text(
        json.dumps(
            {
                "profile": "invest",
                "fetched_at_utc": fresh_ts,
                "account_summary": {
                    "currency": "GBP",
                    "totalValue": 100.0,
                    "cash": {"availableToTrade": 0.0, "inPies": 0.0, "reservedForOrders": 0.0},
                    "investments": {
                        "currentValue": 100.0,
                        "totalCost": 100.0,
                        "realizedProfitLoss": 0.0,
                        "unrealizedProfitLoss": 0.0,
                    },
                },
                "positions": [
                    {
                        "quantity": 2.0,
                        "averagePricePaid": 50.0,
                        "currentPrice": 50.0,
                        "walletImpact": {
                            "currency": "GBP",
                            "totalCost": 100.0,
                            "currentValue": 100.0,
                            "unrealizedProfitLoss": 0.0,
                            "fxImpact": 0.0,
                        },
                        "instrument": {
                            "ticker": "RAWONLY_US_EQ",
                            "name": "Raw Only Corp",
                            "isin": "US0000000091",
                            "currency": "USD",
                        },
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    pwl = WatchlistStore(parity_root)
    pwl.add(
        SecuritySearchResult(
            ticker="AAA",
            name="AAA",
            exchange="NYSE",
            bloomberg_ticker="AAA US Equity",
            figi="BBG000000912",
        )
    )
    jobs = TypedJobManager(pstore, pwl, broker_profiles_loader=lambda: ("invest", "isa"))
    try:
        sched_uni = jobs._scheduled_universe(
            watchlist_tickers=["AAA"], include_direct_holdings=True
        )
        parity_report = evaluate_runtime_freshness(
            store=pstore,
            latest=pstore.latest_manifest(),
            settings=Settings(data_root=parity_root, research_enabled=True, nightly_enabled=True),
            watchlist=pwl,
            broker_profiles=("invest", "isa"),
            now=now,
        )
        parity_news = next(s for s in parity_report.sources if s.source_id == "research_news")
        assert set(sched_uni.tickers) == {"AAA", "RAWONLY", "ISAPROF"}
        assert {line.key for line in parity_news.lines} == set(sched_uni.tickers)
        assert parity_news.status == "partial"
        assert parity_news.failed is True
    finally:
        jobs.close()


def test_warm_content_hash_caches_detect_post_read_corruption_deletion_and_recovery(
    tmp_path: Path,
) -> None:
    import pytest
    from trading_max.infrastructure import ArtifactIntegrityError
    from trading_max_api.freshness import (
        _read_cached_json,
        _verify_cached_json_readable,
    )

    now = datetime(2026, 12, 3, 15, 0, tzinfo=UTC)
    store = ArtifactStore(tmp_path)
    perf_a = _put_json(
        store,
        key="account/performance_a.json",
        payload={"twr_total_return": 0.12},
        generated_at=now - timedelta(minutes=10),
    )
    broker_ref = _put_json(
        store,
        key="account/broker_snapshot_metrics.json",
        payload={"accounts": {"A": {"fetched_at": (now - timedelta(minutes=2)).isoformat()}}},
        generated_at=now - timedelta(minutes=2),
    )
    cold_perf_b = _put_json(
        store,
        key="account/performance_b.json",
        payload={"twr_total_return": 0.08},
        generated_at=now - timedelta(minutes=10),
    )
    store.immutable_snapshots.publish(
        scope="all",
        source="synthetic",
        artifacts=[perf_a, broker_ref, cold_perf_b],
        created_at=now,
    )
    manifest = store.latest_manifest()
    assert manifest is not None
    refs = {item.key: item for item in manifest.artifacts}
    perf_a_path = store.immutable_artifacts.path_for(perf_a.artifact_id)
    broker_path = store.immutable_artifacts.path_for(broker_ref.artifact_id)
    perf_b_path = store.immutable_artifacts.path_for(cold_perf_b.artifact_id)
    original_perf_a = perf_a_path.read_bytes()
    original_broker = broker_path.read_bytes()

    perf_b_path.write_bytes(b"{cold-corrupt")
    assert _verify_cached_json_readable(store, manifest, refs["account/performance_b.json"]) == (
        True,
        True,
    )

    read_counts: dict[str, int] = {}
    orig_read = store.read_json

    def _counting_read(run_id: str, key: str):
        read_counts[key] = read_counts.get(key, 0) + 1
        return orig_read(run_id, key)

    store.read_json = _counting_read  # type: ignore[method-assign]
    assert _verify_cached_json_readable(store, manifest, refs["account/performance_a.json"]) == (
        True,
        False,
    )
    payload_ok, bad_ok = _read_cached_json(
        store, manifest, refs["account/broker_snapshot_metrics.json"]
    )
    assert isinstance(payload_ok, dict) and bad_ok is False
    assert _verify_cached_json_readable(store, manifest, refs["account/performance_a.json"]) == (
        True,
        False,
    )
    assert (
        _read_cached_json(store, manifest, refs["account/broker_snapshot_metrics.json"])[1] is False
    )
    assert read_counts["account/performance_a.json"] == 1
    assert read_counts["account/broker_snapshot_metrics.json"] == 1

    perf_a_path.write_bytes(b"{corrupt-after-warm")
    broker_path.write_bytes(b"{corrupt-broker-after-warm")
    with pytest.raises(ArtifactIntegrityError):
        orig_read(manifest.run_id, "account/performance_a.json")
    assert _verify_cached_json_readable(store, manifest, refs["account/performance_a.json"]) == (
        True,
        True,
    )
    assert _read_cached_json(store, manifest, refs["account/broker_snapshot_metrics.json"]) == (
        None,
        True,
    )
    settings = Settings(
        data_root=tmp_path,
        intraday_enabled=True,
        performance_enabled=True,
    )
    corrupt_report = evaluate_runtime_freshness(
        store=store,
        latest=manifest,
        settings=settings,
        broker_profiles=("invest",),
        now=now,
    )
    corrupt_by_id = {s.source_id: s for s in corrupt_report.sources}
    assert "artifact_unreadable" in corrupt_by_id["performance"].reason_codes
    assert "artifact_unreadable" in corrupt_by_id["broker_live"].reason_codes

    perf_a_path.write_bytes(original_perf_a)
    broker_path.write_bytes(original_broker)
    assert _verify_cached_json_readable(store, manifest, refs["account/performance_a.json"]) == (
        True,
        False,
    )
    assert (
        _read_cached_json(store, manifest, refs["account/broker_snapshot_metrics.json"])[1] is False
    )
    perf_a_path.unlink()
    broker_path.unlink()
    assert _verify_cached_json_readable(store, manifest, refs["account/performance_a.json"]) == (
        False,
        False,
    )
    assert _read_cached_json(store, manifest, refs["account/broker_snapshot_metrics.json"]) == (
        None,
        False,
    )

    perf_a_path.write_bytes(original_perf_a)
    broker_path.write_bytes(original_broker)
    recovered_report = evaluate_runtime_freshness(
        store=store,
        latest=manifest,
        settings=settings,
        broker_profiles=("invest",),
        now=now,
    )
    rec_by_id = {s.source_id: s for s in recovered_report.sources}
    assert rec_by_id["performance"].status == "fresh"
    assert rec_by_id["performance"].failed is False
    assert rec_by_id["broker_live"].status == "fresh"
    assert rec_by_id["broker_live"].failed is False


def test_cross_process_interleaved_commits_never_roll_back_newer_quote_as_of(
    tmp_path: Path,
) -> None:
    repo_root = Path(__file__).resolve().parents[3]
    ts_1600 = "2026-08-03T16:00:00+00:00"
    ts_1601 = "2026-08-03T16:01:00+00:00"
    ts_1602 = "2026-08-03T16:02:00+00:00"
    ts_1603 = "2026-08-03T16:03:00+00:00"
    ts_1605 = "2026-08-03T16:05:00+00:00"

    worker_code = f"""
import json, sys
from datetime import datetime
from pathlib import Path
from trading_max_api.alert_monitor import LiveAlertStore

data_root = Path(sys.argv[1])
now_dt = datetime.fromisoformat(sys.argv[2])
payload = json.loads(sys.argv[3])

store = LiveAlertStore(data_root, now=lambda: now_dt)
_initial = store.load()
print({_BARRIER_READY_PREFIX!r} + "{{}}", flush=True)
if sys.stdin.readline().strip() != "go":
    raise SystemExit(0)
store.merge_save(payload)
"""

    def _run_pair(run_dir: Path, first_payload: dict, second_payload: dict) -> dict:
        fixed_now = datetime.fromisoformat(ts_1605)
        store = LiveAlertStore(run_dir, now=lambda: fixed_now)
        store.save(
            {
                "schemaVersion": 2,
                "snapshotRunId": "run-1",
                "quotes": {},
                "alerts": {},
                "tickerStates": {},
            }
        )
        _run_barrier_pair(
            [
                sys.executable,
                "-c",
                worker_code,
                str(run_dir),
                ts_1605,
                json.dumps(first_payload),
            ],
            [
                sys.executable,
                "-c",
                worker_code,
                str(run_dir),
                ts_1605,
                json.dumps(second_payload),
            ],
            cwd=repo_root,
        )
        return store.load()

    round_1600_fresh_1603 = {
        "schemaVersion": 2,
        "snapshotRunId": "run-1",
        "cycleStartedAt": ts_1600,
        "lastAttemptAt": ts_1603,
        "lastSuccessAt": ts_1603,
        "heldUpdatedAt": ts_1603,
        "phase": "idle",
        "lastError": None,
        "tickerStates": {
            "BE": {
                "held": True,
                "calendar": "XNYS",
                "status": "fresh",
                "reason": None,
                "marketOpen": True,
                "sessionDate": "2026-08-03",
                "lastAttemptSessionDate": "2026-08-03",
                "cycleStartedAt": ts_1600,
                "lastAttemptAt": ts_1603,
                "lastSuccessAt": ts_1603,
                "lastValidPrice": 170.0,
                "lastValidAsOf": ts_1603,
                "lastValidCurrency": "USD",
                "lastValidSessionDate": "2026-08-03",
                "nextAttemptAt": "2026-08-03T16:08:00+00:00",
            }
        },
        "quotes": {
            "BE": {
                "price": 170.0,
                "currency": "USD",
                "asOf": ts_1603,
                "calendar": "XNYS",
                "sessionDate": "2026-08-03",
                "maxAgeSeconds": 1800,
                "currentSession": True,
                "validForAlerts": True,
            }
        },
        "alerts": {
            "BE:position:support-breach": {
                "alertId": "BE:position:support-breach",
                "ticker": "BE",
                "alertType": "position",
                "asOf": ts_1603,
                "firstSeenAt": ts_1603,
                "lastSeenAt": ts_1603,
            }
        },
    }
    round_1601_delayed_1602 = {
        "schemaVersion": 2,
        "snapshotRunId": "run-1",
        "cycleStartedAt": ts_1601,
        "lastAttemptAt": ts_1605,
        "lastSuccessAt": ts_1605,
        "heldUpdatedAt": ts_1605,
        "phase": "idle",
        "lastError": None,
        "tickerStates": {
            "BE": {
                "held": True,
                "calendar": "XNYS",
                "status": "fresh",
                "reason": None,
                "marketOpen": True,
                "sessionDate": "2026-08-03",
                "lastAttemptSessionDate": "2026-08-03",
                "cycleStartedAt": ts_1601,
                "lastAttemptAt": ts_1605,
                "lastSuccessAt": ts_1605,
                "lastValidPrice": 190.0,
                "lastValidAsOf": ts_1602,
                "lastValidCurrency": "USD",
                "lastValidSessionDate": "2026-08-03",
                "nextAttemptAt": "2026-08-03T16:10:00+00:00",
            }
        },
        "quotes": {
            "BE": {
                "price": 190.0,
                "currency": "USD",
                "asOf": ts_1602,
                "calendar": "XNYS",
                "sessionDate": "2026-08-03",
                "maxAgeSeconds": 1800,
                "currentSession": True,
                "validForAlerts": True,
            }
        },
        "alerts": {},
    }

    forward = _run_pair(tmp_path / "fwd", round_1600_fresh_1603, round_1601_delayed_1602)
    reverse = _run_pair(tmp_path / "rev", round_1601_delayed_1602, round_1600_fresh_1603)

    for label, result in (("forward", forward), ("reverse", reverse)):
        assert result["quotes"]["BE"]["asOf"] == ts_1603, label
        assert result["quotes"]["BE"]["price"] == 170.0, label
        assert result["quotes"]["BE"]["validForAlerts"] is True, label
        assert result["quotes"]["BE"]["currentSession"] is True, label
        assert result["tickerStates"]["BE"]["lastValidAsOf"] == ts_1603, label
        assert result["tickerStates"]["BE"]["lastValidPrice"] == 170.0, label
        assert result["tickerStates"]["BE"]["lastSuccessAt"] == ts_1603, label
        assert result["tickerStates"]["BE"]["cycleStartedAt"] == ts_1601, label
        assert result["tickerStates"]["BE"]["lastAttemptAt"] == ts_1605, label
        assert result["cycleStartedAt"] == ts_1601, label
        assert result["lastAttemptAt"] == ts_1605, label
        assert result["lastSuccessAt"] == ts_1603, label
        assert result["heldUpdatedAt"] == ts_1603, label
        assert "BE:position:support-breach" in result["alerts"], label
        assert result["alerts"]["BE:position:support-breach"]["asOf"] == ts_1603, label
        assert result["activeAlertCount"] == 1, label
        assert result["validQuoteCount"] == 1, label


def test_same_slot_failure_before_account_enrollment_is_not_attributed_to_new_account(
    tmp_path: Path,
) -> None:
    from trading_max_api.intraday_scheduler import IntradayScheduler
    from trading_max_api.models import JobRecord, JobStageRecord, JobStatus

    class StubJobs:
        def __init__(self, records: list[JobRecord]) -> None:
            self.records = list(records)

        def list(self, limit: int = 20) -> list[JobRecord]:
            return list(self.records[:limit])

        def submit(self, scope: str, *, skip_sync: bool, trigger: str, scheduled_for: datetime):
            raise AssertionError("freshness evaluation must not submit jobs")

    t_1600 = datetime(2026, 12, 3, 16, 0, tzinfo=UTC)
    t_1601 = datetime(2026, 12, 3, 16, 1, tzinfo=UTC)
    t_1608 = datetime(2026, 12, 3, 16, 8, tzinfo=UTC)
    t_1609 = datetime(2026, 12, 3, 16, 9, tzinfo=UTC)
    t_1610 = datetime(2026, 12, 3, 16, 10, tzinfo=UTC)
    t_1611 = datetime(2026, 12, 3, 16, 11, tzinfo=UTC)

    failed_1600_job = JobRecord(
        job_id="slot-1600-fail",
        scope="live",
        trigger="live",
        status=JobStatus.FAILED,
        skip_sync=False,
        created_at=t_1600 + timedelta(seconds=5),
        started_at=t_1600 + timedelta(seconds=5),
        finished_at=t_1601,
        scheduled_for=t_1600,
        error="invest: upstream failure",
    )
    jobs = StubJobs([failed_1600_job])
    live_sched = IntradayScheduler(
        jobs,
        enabled=True,
        timezone="UTC",
        interval_seconds=600,
        window_start="00:00",
        window_end="00:00",
        weekdays=(1, 2, 3, 4, 5, 6, 7),
        scope="live",
        trigger="live",
        now=lambda: t_1600,
    )
    preferences = SimpleNamespace(
        get_automation_preferences=lambda: SimpleNamespace(updated_at=t_1600.isoformat()),
        list_integrations=lambda: [
            SimpleNamespace(provider="trading212", profile="invest", updated_at=t_1600.isoformat()),
            SimpleNamespace(provider="trading212", profile="isa", updated_at=t_1608.isoformat()),
        ],
        get_profile=lambda: SimpleNamespace(assistant_enabled=False),
    )
    store = ArtifactStore(tmp_path)
    settings = Settings(data_root=tmp_path, intraday_enabled=True)

    report = evaluate_runtime_freshness(
        store=store,
        latest=None,
        settings=settings,
        preferences=preferences,
        intraday_scheduler=live_sched,
        broker_profiles=("invest", "isa"),
        now=t_1609,
    )
    live_src = next(s for s in report.sources if s.source_id == "broker_live")
    lines = {line.key: line for line in live_src.lines}
    assert lines["invest"].status == "never_succeeded"
    assert lines["invest"].failed is True
    assert "fetch_error" in lines["invest"].reason_codes
    assert lines["invest"].last_attempt_at == t_1601

    assert lines["isa"].status == "not_due"
    assert lines["isa"].failed is False
    assert "awaiting_first_run" in lines["isa"].reason_codes
    assert "fetch_error" not in lines["isa"].reason_codes
    assert lines["isa"].last_attempt_at is None
    assert lines["isa"].due_at == t_1610

    isa_only = evaluate_runtime_freshness(
        store=store,
        latest=None,
        settings=settings,
        preferences=preferences,
        intraday_scheduler=live_sched,
        broker_profiles=("isa",),
        now=t_1609,
    )
    isa_src = next(s for s in isa_only.sources if s.source_id == "broker_live")
    assert isa_src.status == "not_due"
    assert isa_src.failed is False
    assert isa_src.lines[0].last_attempt_at is None

    jobs.records = [
        failed_1600_job.model_copy(
            update={"job_id": "slot-1600-slow-fail", "finished_at": t_1608 + timedelta(seconds=30)}
        )
    ]
    slow_report = evaluate_runtime_freshness(
        store=store,
        latest=None,
        settings=settings,
        preferences=preferences,
        intraday_scheduler=live_sched,
        broker_profiles=("invest", "isa"),
        now=t_1609,
    )
    slow_lines = {
        line.key: line
        for line in next(s for s in slow_report.sources if s.source_id == "broker_live").lines
    }
    assert slow_lines["invest"].failed is True
    assert slow_lines["isa"].status == "not_due"
    assert slow_lines["isa"].failed is False
    assert slow_lines["isa"].last_attempt_at is None

    jobs.records[0].stages = [
        JobStageRecord(name="broker.sync", label="Sync", started_at=t_1608 + timedelta(seconds=10))
    ]
    delayed_sync = evaluate_runtime_freshness(
        store=store,
        latest=None,
        settings=settings,
        preferences=preferences,
        intraday_scheduler=live_sched,
        broker_profiles=("isa",),
        now=t_1609,
    )
    isa = next(s for s in delayed_sync.sources if s.source_id == "broker_live").lines[0]
    assert isa.failed is True
    assert isa.last_attempt_at == t_1608 + timedelta(seconds=30)

    jobs.records = [
        SimpleNamespace(
            job_id="slot-1610-invest-only",
            scope="live",
            trigger="live",
            status=JobStatus.FAILED,
            skip_sync=False,
            created_at=t_1610 + timedelta(seconds=2),
            started_at=t_1610 + timedelta(seconds=2),
            finished_at=t_1611,
            scheduled_for=t_1610,
            profiles=("invest",),
            tickers=[],
            stages=[],
            error="synthetic",
        )  # type: ignore[list-item]
    ]
    scoped_report = evaluate_runtime_freshness(
        store=store,
        latest=None,
        settings=settings,
        preferences=preferences,
        intraday_scheduler=live_sched,
        broker_profiles=("invest", "isa"),
        now=t_1611,
    )
    scoped_lines = {
        line.key: line
        for line in next(s for s in scoped_report.sources if s.source_id == "broker_live").lines
    }
    assert "fetch_error" in scoped_lines["invest"].reason_codes
    assert scoped_lines["isa"].last_attempt_at is None
    assert "fetch_error" not in scoped_lines["isa"].reason_codes

    jobs.records = [
        JobRecord(
            job_id="slot-1610-both-fail",
            scope="live",
            trigger="live",
            status=JobStatus.FAILED,
            skip_sync=False,
            created_at=t_1610 + timedelta(seconds=2),
            started_at=t_1610 + timedelta(seconds=2),
            finished_at=t_1611,
            scheduled_for=t_1610,
            error="synthetic failure",
        )
    ]
    both_report = evaluate_runtime_freshness(
        store=store,
        latest=None,
        settings=settings,
        preferences=preferences,
        intraday_scheduler=live_sched,
        broker_profiles=("invest", "isa"),
        now=t_1611,
    )
    both_lines = {
        line.key: line
        for line in next(s for s in both_report.sources if s.source_id == "broker_live").lines
    }
    assert both_lines["isa"].status == "never_succeeded"
    assert both_lines["isa"].failed is True
    assert "fetch_error" in both_lines["isa"].reason_codes
    assert both_lines["isa"].last_attempt_at == t_1611


def test_cross_snapshot_merge_reevaluates_live_alerts_for_liquidation_and_support_changes(
    tmp_path: Path,
    seed_watchlist,
) -> None:
    repo_root = Path(__file__).resolve().parents[3]
    ts_1600 = "2026-08-03T16:00:00+00:00"
    ts_1601 = "2026-08-03T16:01:00+00:00"
    ts_1602 = "2026-08-03T16:02:00+00:00"
    ts_1603 = "2026-08-03T16:03:00+00:00"
    ts_1605 = "2026-08-03T16:05:00+00:00"
    fixed_now = datetime.fromisoformat(ts_1605)

    def _publish_be_snapshot(
        store: ArtifactStore,
        *,
        held: bool,
        support20: float,
        fetched_at: str,
    ) -> str:
        positions = (
            [
                {
                    "ticker": "BE",
                    "quantity": 5.0,
                    "current_value_gbp": 500.0,
                    "currency": "USD",
                    "exchange": "NYSE",
                }
            ]
            if held
            else []
        )
        broker_ref = store.immutable_artifacts.put_json(
            key="account/broker_snapshot_metrics.json",
            payload={
                "accounts": {
                    "A": {
                        "total_value_gbp": 10000.0,
                        "fetched_at": fetched_at,
                        "positions": positions,
                    }
                }
            },
            kind="broker",
            as_of="2026-08-03",
        ).ref
        lookthrough_ref = store.immutable_artifacts.put_json(
            key="account/lookthrough_latest.json",
            payload={"as_of": "2026-08-03", "positions": [], "sources": []},
            kind="lookthrough",
            as_of="2026-08-03",
        ).ref
        market_ref = store.immutable_artifacts.put_json(
            key="research/market_snapshot.json",
            payload={
                "as_of": "2026-08-03",
                "rows": [
                    {
                        "ticker": "BE",
                        "currency": "USD",
                        "exchange": "NYSE",
                        "price": 185.0,
                    }
                ],
            },
            kind="market",
            as_of="2026-08-03",
        ).ref
        tech_ref = store.immutable_artifacts.put_json(
            key="research/technical.json",
            payload={
                "as_of": "2026-08-03",
                "rows": [
                    {
                        "ticker": "BE",
                        "currency": "USD",
                        "exchange": "NYSE",
                        "as_of": "2026-08-03",
                        "asOf": "2026-08-03",
                        "price": 185.0,
                        "score": 50,
                        "technical_score": 50,
                        "structure": {
                            "support20": support20,
                            "resistance20": 250.0,
                        },
                        "moving_averages": {"sma200": 100.0},
                    }
                ],
            },
            kind="technical",
            as_of="2026-08-03",
        ).ref
        published = store.immutable_snapshots.publish(
            scope="all",
            source="synthetic-cross-snapshot-merge",
            artifacts=[broker_ref, lookthrough_ref, market_ref, tech_ref],
        )
        return published.manifest.run_id

    monitor_worker = f"""
import json, sys
from datetime import datetime
from pathlib import Path
from trading_max_api.alert_monitor import AlertMonitor, LiveAlertStore
from trading_max_api.artifacts import ArtifactStore
from trading_max_api.research import ResearchLedger
from trading_max_api.watchlist import WatchlistStore

cfg = json.loads(sys.argv[1])
data_root = Path(cfg["data_root"])
pinned_run_id = cfg["run_id"]
start_dt = datetime.fromisoformat(cfg["start_iso"])
end_dt = datetime.fromisoformat(cfg["end_iso"])
quote_price = cfg["price"]
quote_as_of = cfg["as_of"]

class _PinnedLatestStore(ArtifactStore):
    def latest_manifest(self):
        return self.load_manifest(pinned_run_id)

class _StepClock:
    def __init__(self):
        self.current = start_dt
    def __call__(self):
        return self.current

clock = _StepClock()
store = _PinnedLatestStore(data_root)
watchlist = WatchlistStore(data_root)
live = LiveAlertStore(data_root, now=clock)
ledger = ResearchLedger(store, watchlist, live)

class _SingleQuote:
    def fetch(self, tickers):
        clock.current = end_dt
        return {{
            "BE": {{
                "price": quote_price,
                "currency": "USD",
                "ticker": "BE",
                "asOf": quote_as_of,
            }}
        }}

orig_merge_save = live.merge_save
def _barrier_merge_save(candidate, **kwargs):
    ready_payload = json.dumps(
        {{
            "alerts": sorted(candidate.get("alerts") or {{}}),
            "held": candidate.get("tickerStates", {{}}).get("BE", {{}}).get("held"),
        }}
    )
    print({_BARRIER_READY_PREFIX!r} + ready_payload, flush=True)
    if sys.stdin.readline().strip() != "go":
        raise SystemExit(0)
    return orig_merge_save(candidate, **kwargs)

live.merge_save = _barrier_merge_save
monitor = AlertMonitor(store, ledger, live, enabled=True, quote_provider=_SingleQuote(), now=clock)
monitor.run_once()
"""

    def _run_monitor_pair(
        run_dir: Path,
        *,
        r1_held: bool,
        r1_support: float,
        r2_held: bool,
        r2_support: float,
        first_is_r1: bool,
    ) -> tuple[dict, str, str, dict, dict]:
        store = ArtifactStore(run_dir)
        watchlist = WatchlistStore(run_dir)
        seed_watchlist(watchlist, "BE")
        run1_id = _publish_be_snapshot(
            store, held=r1_held, support20=r1_support, fetched_at="2026-08-03T15:59:00Z"
        )
        run2_id = _publish_be_snapshot(
            store, held=r2_held, support20=r2_support, fetched_at="2026-08-03T16:00:30Z"
        )
        live = LiveAlertStore(run_dir, now=lambda: fixed_now)
        live.save(
            {
                "schemaVersion": 2,
                "snapshotRunId": run1_id,
                "quotes": {},
                "alerts": {},
                "tickerStates": {},
            }
        )
        cfg1 = {
            "data_root": str(run_dir),
            "run_id": run1_id,
            "start_iso": ts_1600,
            "end_iso": ts_1603,
            "price": 170.0,
            "as_of": ts_1603,
        }
        cfg2 = {
            "data_root": str(run_dir),
            "run_id": run2_id,
            "start_iso": ts_1601,
            "end_iso": ts_1605,
            "price": 190.0,
            "as_of": ts_1602,
        }
        r1_cand, r2_cand = _run_barrier_pair(
            [sys.executable, "-c", monitor_worker, json.dumps(cfg1)],
            [sys.executable, "-c", monitor_worker, json.dumps(cfg2)],
            cwd=repo_root,
            reverse=not first_is_r1,
        )
        return live.load(), run1_id, run2_id, r1_cand, r2_cand

    for label, first_is_r1 in (("forward", True), ("reverse", False)):
        result, _r1, r2, r1_cand, r2_cand = _run_monitor_pair(
            tmp_path / f"liq-{label}",
            r1_held=True,
            r1_support=180.0,
            r2_held=False,
            r2_support=180.0,
            first_is_r1=first_is_r1,
        )
        assert r1_cand == {"alerts": ["BE:position:support-breach"], "held": True}, label
        assert r2_cand == {"alerts": [], "held": False}, label
        assert result["snapshotRunId"] == r2, label
        assert result["quotes"]["BE"]["asOf"] == ts_1603, label
        assert result["quotes"]["BE"]["price"] == 170.0, label
        assert result["quotes"]["BE"]["validForAlerts"] is True, label
        assert result["quotes"]["BE"]["currentSession"] is True, label
        assert result["tickerStates"]["BE"]["held"] is False, label
        assert result["tickerStates"]["BE"]["lastValidAsOf"] == ts_1603, label
        assert "BE:position:support-breach" not in result["alerts"], label
        assert result["alerts"] == {}, label
        assert result["activeAlertCount"] == 0, label
        assert result["validQuoteCount"] == 1, label

    for label, first_is_r1 in (("forward", True), ("reverse", False)):
        result, _r1, r2, r1_cand, r2_cand = _run_monitor_pair(
            tmp_path / f"sup-down-{label}",
            r1_held=True,
            r1_support=180.0,
            r2_held=True,
            r2_support=160.0,
            first_is_r1=first_is_r1,
        )
        assert r1_cand == {"alerts": ["BE:position:support-breach"], "held": True}, label
        assert r2_cand == {"alerts": [], "held": True}, label
        assert result["snapshotRunId"] == r2, label
        assert result["quotes"]["BE"]["asOf"] == ts_1603, label
        assert result["quotes"]["BE"]["price"] == 170.0, label
        assert result["tickerStates"]["BE"]["held"] is True, label
        assert "BE:position:support-breach" not in result["alerts"], label
        assert result["activeAlertCount"] == 0, label

    for label, first_is_r1 in (("forward", True), ("reverse", False)):
        result, _r1, r2, r1_cand, r2_cand = _run_monitor_pair(
            tmp_path / f"sup-up-{label}",
            r1_held=True,
            r1_support=160.0,
            r2_held=True,
            r2_support=180.0,
            first_is_r1=first_is_r1,
        )
        assert r1_cand == {"alerts": [], "held": True}, label
        assert r2_cand == {"alerts": [], "held": True}, label
        assert result["snapshotRunId"] == r2, label
        assert result["quotes"]["BE"]["asOf"] == ts_1603, label
        assert result["quotes"]["BE"]["price"] == 170.0, label
        assert result["tickerStates"]["BE"]["held"] is True, label
        assert "BE:position:support-breach" in result["alerts"], label
        assert result["alerts"]["BE:position:support-breach"]["asOf"] == ts_1603, label
        assert "180" in result["alerts"]["BE:position:support-breach"]["message"], label
        assert result["activeAlertCount"] == 1, label

    def _payload(
        run_id: str,
        *,
        held: bool,
        started: str,
        attempt: str,
        price: float,
        as_of: str,
        alerts: dict,
        row_started: str | None = None,
        row_attempt: str | None = None,
    ) -> dict:
        rs = row_started or started
        ra = row_attempt or attempt
        return {
            "schemaVersion": 2,
            "snapshotRunId": run_id,
            "cycleStartedAt": started,
            "lastAttemptAt": attempt,
            "lastSuccessAt": ra,
            "heldUpdatedAt": ra if held else None,
            "watchlistUpdatedAt": None if held else ra,
            "phase": "idle",
            "lastError": None,
            "tickerStates": {
                "BE": {
                    "held": held,
                    "calendar": "XNYS",
                    "status": "fresh",
                    "reason": None,
                    "marketOpen": True,
                    "sessionDate": "2026-08-03",
                    "lastAttemptSessionDate": "2026-08-03",
                    "cycleStartedAt": rs,
                    "lastAttemptAt": ra,
                    "lastSuccessAt": ra,
                    "lastValidPrice": price,
                    "lastValidAsOf": as_of,
                    "lastValidCurrency": "USD",
                    "lastValidSessionDate": "2026-08-03",
                    "alertEvalKey": f"key-{run_id}",
                    "nextAttemptAt": "2026-08-03T16:10:00+00:00",
                }
            },
            "quotes": {
                "BE": {
                    "price": price,
                    "currency": "USD",
                    "asOf": as_of,
                    "calendar": "XNYS",
                    "sessionDate": "2026-08-03",
                    "maxAgeSeconds": 1800,
                    "currentSession": True,
                    "validForAlerts": True,
                }
            },
            "alerts": alerts,
            "activeAlertCount": len(alerts),
        }

    breach_alert = {
        "BE:position:support-breach": {
            "alertId": "BE:position:support-breach",
            "ticker": "BE",
            "alertType": "position",
            "asOf": ts_1603,
            "firstSeenAt": ts_1603,
            "lastSeenAt": ts_1603,
        }
    }
    raw_worker = f"""
import json, sys
from datetime import datetime
from pathlib import Path
from trading_max_api.alert_monitor import LiveAlertStore

data_root = Path(sys.argv[1])
now_dt = datetime.fromisoformat(sys.argv[2])
payload = json.loads(sys.argv[3])
store = LiveAlertStore(data_root, now=lambda: now_dt)
_ = store.load()
print({_BARRIER_READY_PREFIX!r} + "{{}}", flush=True)
if sys.stdin.readline().strip() != "go":
    raise SystemExit(0)
store.merge_save(payload)
"""
    raw_r1 = _payload(
        "run-1",
        held=True,
        started=ts_1600,
        attempt=ts_1603,
        price=170.0,
        as_of=ts_1603,
        alerts=breach_alert,
    )
    raw_r2 = _payload(
        "run-2",
        held=False,
        started=ts_1601,
        attempt=ts_1605,
        price=190.0,
        as_of=ts_1602,
        alerts={},
    )
    for label, pair in (("forward", (raw_r1, raw_r2)), ("reverse", (raw_r2, raw_r1))):
        run_dir = tmp_path / f"raw-{label}"
        store = LiveAlertStore(run_dir, now=lambda: fixed_now)
        store.save(
            {
                "schemaVersion": 2,
                "snapshotRunId": "run-1",
                "quotes": {},
                "alerts": {},
                "tickerStates": {},
            }
        )
        _run_barrier_pair(
            [
                sys.executable,
                "-c",
                raw_worker,
                str(run_dir),
                ts_1605,
                json.dumps(pair[0]),
            ],
            [
                sys.executable,
                "-c",
                raw_worker,
                str(run_dir),
                ts_1605,
                json.dumps(pair[1]),
            ],
            cwd=repo_root,
        )
        merged = store.load()
        assert merged["snapshotRunId"] == "run-2", label
        assert merged["quotes"]["BE"]["asOf"] == ts_1603, label
        assert merged["quotes"]["BE"]["price"] == 170.0, label
        assert merged["tickerStates"]["BE"]["held"] is False, label
        assert "alertEvalKey" not in merged["tickerStates"]["BE"], label
        assert merged["alerts"] == {}, label
        assert merged["activeAlertCount"] == 0, label
        assert not (run_dir / "jobs").exists(), label
        assert not (run_dir / "logs").exists(), label
        assert not (run_dir / "state" / "watchlist.json").exists(), label

    for label, first_is_r1 in (("forward", True), ("reverse", False)):
        run_dir = tmp_path / f"direct-disk-{label}"
        art_store = ArtifactStore(run_dir)
        r1_id = _publish_be_snapshot(
            art_store, held=True, support20=160.0, fetched_at="2026-08-03T15:59:00Z"
        )
        r2_id = _publish_be_snapshot(
            art_store, held=True, support20=180.0, fetched_at="2026-08-03T16:00:30Z"
        )
        d_r1 = _payload(
            r1_id,
            held=True,
            started=ts_1600,
            attempt=ts_1603,
            price=170.0,
            as_of=ts_1603,
            alerts={},
        )
        d_r2 = _payload(
            r2_id,
            held=True,
            started=ts_1601,
            attempt=ts_1605,
            price=190.0,
            as_of=ts_1602,
            alerts={},
        )
        live_a = LiveAlertStore(run_dir, now=lambda: fixed_now)
        live_b = LiveAlertStore(run_dir, now=lambda: fixed_now)
        first_p, second_p = (d_r1, d_r2) if first_is_r1 else (d_r2, d_r1)
        live_a.merge_save(first_p)
        merged = live_b.merge_save(second_p)
        assert merged["snapshotRunId"] == r2_id, label
        assert merged["quotes"]["BE"]["asOf"] == ts_1603, label
        assert "BE:position:support-breach" in merged["alerts"], label
        assert "180" in merged["alerts"]["BE:position:support-breach"]["message"], label
        assert merged["activeAlertCount"] == 1, label
        assert not (run_dir / "state" / "watchlist.json").exists(), label

    ts_1550 = "2026-08-03T15:50:00+00:00"
    cd_r2 = _payload(
        "run-2",
        held=False,
        started=ts_1601,
        attempt=ts_1601,
        price=190.0,
        as_of=ts_1550,
        alerts={},
        row_started=ts_1550,
        row_attempt=ts_1550,
    )
    for label, pair in (("forward", (raw_r1, cd_r2)), ("reverse", (cd_r2, raw_r1))):
        run_dir = tmp_path / f"cooldown-{label}"
        live_a = LiveAlertStore(run_dir, now=lambda: fixed_now)
        live_b = LiveAlertStore(run_dir, now=lambda: fixed_now)
        live_a.merge_save(pair[0])
        merged = live_b.merge_save(pair[1])
        assert merged["snapshotRunId"] == "run-2", label
        assert merged["quotes"]["BE"]["asOf"] == ts_1603, label
        assert merged["tickerStates"]["BE"]["held"] is False, label
        assert "BE:position:support-breach" not in merged["alerts"], label
        assert merged["activeAlertCount"] == 0, label


def test_barrier_process_watchdog_terminates_hung_workers_and_reports_output(
    tmp_path: Path,
) -> None:
    import pytest

    class _OffsetMonotonic:
        def __init__(self) -> None:
            self.offset = 0.0

        def __call__(self) -> float:
            return time.monotonic() + self.offset

        def advance(self, seconds: float) -> None:
            self.offset += seconds

    hang_before_ready = (
        "import sys, threading\n"
        "print('worker-hung-before-barrier', flush=True)\n"
        "threading.Event().wait()\n"
    )
    ready_then_hang = (
        "import sys, threading\n"
        f"print({_BARRIER_READY_PREFIX!r} + '{{}}', flush=True)\n"
        "if sys.stdin.readline().strip() != 'go':\n"
        "    raise SystemExit(0)\n"
        "print('worker-hung-after-release', flush=True)\n"
        "threading.Event().wait()\n"
    )
    ok_worker = (
        "import sys\n"
        f"print({_BARRIER_READY_PREFIX!r} + '{{}}', flush=True)\n"
        "sys.stdin.readline()\n"
        "print('worker-ok-finished', flush=True)\n"
    )

    pre_clock = _OffsetMonotonic()
    pre_triggered = False

    def trigger_pre_timeout(label: str, line: str) -> None:
        nonlocal pre_triggered
        if label == "worker-1" and "worker-hung-before-barrier" in line:
            pre_triggered = True
            pre_clock.advance(_BARRIER_WATCHDOG_SECONDS + 1.0)

    with pytest.raises(AssertionError) as pre_exc:
        _run_barrier_pair(
            [sys.executable, "-c", hang_before_ready],
            [sys.executable, "-c", ok_worker],
            cwd=tmp_path,
            monotonic=pre_clock,
            on_output_line=trigger_pre_timeout,
        )
    pre_msg = str(pre_exc.value)
    assert pre_triggered is True
    assert f"watchdog={_BARRIER_WATCHDOG_SECONDS:.1f}s" in pre_msg
    assert "timed out while waiting for barrier" in pre_msg
    assert "worker-hung-before-barrier" in pre_msg
    assert "rc=None" not in pre_msg

    post_clock = _OffsetMonotonic()
    post_triggered = False

    def trigger_post_timeout(label: str, line: str) -> None:
        nonlocal post_triggered
        if label == "worker-1" and "worker-hung-after-release" in line:
            post_triggered = True
            post_clock.advance(_BARRIER_WATCHDOG_SECONDS + 1.0)

    with pytest.raises(AssertionError) as post_exc:
        _run_barrier_pair(
            [sys.executable, "-c", ready_then_hang],
            [sys.executable, "-c", ok_worker],
            cwd=tmp_path,
            monotonic=post_clock,
            on_output_line=trigger_post_timeout,
        )
    post_msg = str(post_exc.value)
    assert post_triggered is True
    assert f"watchdog={_BARRIER_WATCHDOG_SECONDS:.1f}s" in post_msg
    assert "timed out while finishing after release" in post_msg
    assert "worker-hung-after-release" in post_msg
    assert "rc=None" not in post_msg


def test_barrier_pair_terminates_first_worker_when_second_spawn_fails(
    tmp_path: Path,
    monkeypatch,
) -> None:
    import pytest

    spawned: list[subprocess.Popen[bytes]] = []
    real_popen = subprocess.Popen

    def tracking_popen(*args, **kwargs):
        proc = real_popen(*args, **kwargs)
        spawned.append(proc)
        return proc

    monkeypatch.setattr(subprocess, "Popen", tracking_popen)
    hang_worker = "import threading\nthreading.Event().wait()\n"

    with pytest.raises(FileNotFoundError):
        _run_barrier_pair(
            [sys.executable, "-c", hang_worker],
            [str(tmp_path / "missing-worker")],
            cwd=tmp_path,
        )

    assert len(spawned) == 1
    assert spawned[0].poll() is not None
    assert spawned[0].stdin is None or spawned[0].stdin.closed
    assert spawned[0].stdout is None or spawned[0].stdout.closed


def test_freshness_reuses_intact_json_only_across_snapshots(tmp_path: Path) -> None:
    from trading_max_api.freshness import _read_cached_json

    now = datetime(2026, 12, 13, 12, tzinfo=UTC)
    store = ArtifactStore(tmp_path)
    ref = _put_json(store, key="data.json", payload={"ok": True}, generated_at=now)
    values = []
    for offset in range(2):
        store.immutable_snapshots.publish(
            scope="all",
            source="synthetic",
            artifacts=[ref],
            created_at=now + timedelta(minutes=offset),
        )
        manifest = store.latest_manifest()
        assert manifest is not None
        value, bad = _read_cached_json(store, manifest, manifest.artifacts[0])
        assert value == {"ok": True} and not bad
        values.append(value)
    assert values[0] is values[1]
    store.immutable_artifacts.path_for(ref.artifact_id).unlink()
    assert _read_cached_json(store, manifest, manifest.artifacts[0]) == (None, False)


@pytest.mark.parametrize(
    ("exchange", "age", "limit"),
    [
        ("PNK", 5400, 7200),
        ("PNK", 7200, 7200),
        ("PNK", 7201, 7200),
        ("NYQ", 2700, 2700),
        ("NYQ", 2701, 2700),
    ],
)
def test_watchlist_quote_age_by_venue(tmp_path: Path, exchange: str, age: int, limit: int) -> None:
    now = datetime(2026, 12, 16, 18, tzinfo=UTC)
    manifest = SnapshotManifest(
        run_id="age", created_at=now, scope="all", source="synthetic", artifacts=[]
    )
    item = SimpleNamespace(ticker="SYN", exchange=exchange, held=False)
    triggered = []
    quote = {
        "price": 10.0,
        "currency": "USD",
        "asOf": (now - timedelta(seconds=age)).isoformat(),
        "exchangeName": exchange,
    }
    monitor = AlertMonitor(
        SimpleNamespace(latest_manifest=lambda: manifest),
        SimpleNamespace(instruments=lambda _: [item], alerts=_record_live_alerts(triggered)),
        LiveAlertStore(tmp_path),
        enabled=True,
        quote_provider=SequencedQuotes([{"SYN": quote}]),
        now=lambda: now,
    )
    state = monitor.run_once()
    if age <= limit:
        assert state["tickerStates"]["SYN"]["status"] == "fresh"
        assert state["quotes"]["SYN"]["maxAgeSeconds"] == limit
        assert triggered == ["SYN"]
    else:
        assert state["tickerStates"]["SYN"]["reason"] == "stale_quote"
        assert not triggered


def test_otc_watchlist_accepts_session_quotes_and_reports_stale_prices(tmp_path: Path) -> None:
    now = datetime(2026, 12, 16, 15, tzinfo=UTC)
    manifest = SnapshotManifest(
        run_id="otc", created_at=now, scope="all", source="synthetic", artifacts=[]
    )
    store = SimpleNamespace(latest_manifest=lambda: manifest)
    triggered = []
    items = [
        SimpleNamespace(
            ticker="SYNF", exchange="PNK", bloomberg_ticker="SYNF US Equity", held=False
        )
    ]
    monitor = AlertMonitor(
        store,
        SimpleNamespace(instruments=lambda _: items, alerts=_record_live_alerts(triggered)),
        LiveAlertStore(tmp_path),
        enabled=True,
        quote_provider=SequencedQuotes(
            [
                {
                    "SYNF": {
                        "price": 10.0,
                        "currency": "USD",
                        "asOf": now.isoformat(),
                        "exchangeName": "PNK",
                        "fullExchangeName": "OTC Markets OTCPK",
                    }
                }
            ]
        ),
        now=lambda: now,
    )
    state = monitor.run_once()
    assert state["tickerStates"]["SYNF"]["calendar"] == "XNYS"
    assert triggered == ["SYNF"]

    def watchlist(at):
        report = evaluate_runtime_freshness(
            store=store,
            latest=manifest,
            settings=Settings(data_root=tmp_path, alert_monitor_enabled=True),
            alert_monitor=monitor,
            now=at,
        )
        return next(s for s in report.sources if s.source_id == "alert_quotes_watchlist")

    assert watchlist(now).status == "fresh"
    assert watchlist(now + timedelta(hours=1)).status == "stale"
    items.append(SimpleNamespace(ticker="SYNUNK", exchange="", bloomberg_ticker="", held=False))
    closed = watchlist(now + timedelta(hours=7))
    assert closed.counts.closed == 1
    assert closed.status == "partial"
    assert "unknown_exchange" in closed.reason_codes


@pytest.mark.parametrize(
    "case", ["duplicate", "bare", "missing", "watchlist", "conflict", "ambiguous"]
)
def test_research_clocks_use_unique_held_fund_listing(tmp_path: Path, case: str) -> None:
    missing = case == "missing"
    now = datetime(2026, 12, 16, 15, tzinfo=UTC)
    store = ArtifactStore(tmp_path)
    identity = {"isin": "IE0000000099", "mic": "XLON"}
    position = {"ticker": "SYNF", "quantity": "2", **identity}
    clocks = (
        {} if missing else {"SYNF.L": {"state": "available", "lastSuccessfulAt": now.isoformat()}}
    )
    technical = {"rowClocks": clocks, "tickers": ["SYNF.L"]}
    payloads = {
        "account/broker_snapshot_metrics.json": {
            "accounts": {"A": {"fetched_at": now.isoformat(), "positions": [position]}}
        },
        "account/lookthrough_metrics.json": {"fundPositions": [position]},
        "account/etf_summary.json": {},
        "reference/security_master.json": {},
        "research/market_snapshot.json": {
            "technical": technical,
            "fund_listings": {"SYNF.L": identity},
        },
        "research/technical.json": technical,
    }
    if case == "bare":
        payloads["raw/trading212/invest.json"] = {
            "fetched_at": now.isoformat(),
            "positions": [{"ticker": "SYNF", "isin": identity["isin"], "quantity": "2"}],
        }
    if case == "conflict":
        payloads["research/market_snapshot.json"]["fund_listings"]["SYNF.L"] = {
            **identity,
            "mic": "XAMS",
        }
    if case == "ambiguous":
        payloads["account/broker_snapshot_metrics.json"]["accounts"]["A"]["positions"].append(
            {**position, "mic": "XAMS"}
        )
    store.immutable_snapshots.publish(
        scope="research",
        source="synthetic",
        artifacts=[
            _put_json(store, key=key, payload=payload, generated_at=now)
            for key, payload in payloads.items()
        ],
        created_at=now,
    )
    report = evaluate_runtime_freshness(
        store=store,
        latest=store.latest_manifest(),
        settings=Settings(data_root=tmp_path, research_enabled=True),
        watchlist=SimpleNamespace(
            peek_items=lambda: [SimpleNamespace(ticker="SYNF")] if case == "watchlist" else []
        ),
        broker_profiles=("invest",),
        now=now,
    )
    sources = {source.source_id: source for source in report.sources}
    for name in ("research_market", "research_technical"):
        source = sources[name]
        if case in {"watchlist", "conflict", "ambiguous"}:
            assert "SYNF" in {line.key for line in source.lines}
            assert source.failed
        else:
            assert [line.key for line in source.lines] == ["SYNF.L"]
            assert source.failed == missing


def test_publication_grace_is_limited_to_active_scheduled_jobs(tmp_path: Path) -> None:
    slot = datetime(2026, 12, 16, 22, 30, tzinfo=UTC)
    store = ArtifactStore(tmp_path)
    live = slot - timedelta(minutes=10)
    canonical = slot - timedelta(hours=1)
    refs = [
        _put_json(
            store,
            key=key,
            payload={"accounts": {"A": {"fetched_at": timestamp.isoformat()}}},
            generated_at=timestamp,
        )
        for key, timestamp in [
            ("account/broker_snapshot_metrics.json", canonical),
            ("account/intraday/broker_values.json", live),
        ]
    ]
    refs.append(
        _put_json(
            store,
            key="raw/trading212/invest.json",
            payload={"fetched_at": canonical.isoformat()},
            generated_at=canonical,
        )
    )
    refs.append(
        _put_json(
            store,
            key="account/synthetic_nav_metrics.json",
            payload={"A": {"twr": 0.1}},
            generated_at=slot - timedelta(minutes=30),
        )
    )
    store.immutable_snapshots.publish(
        scope="all", source="synthetic", artifacts=refs, created_at=slot
    )

    def statuses(seconds, status):
        scheduler = SimpleNamespace(
            enabled=True,
            last_job=SimpleNamespace(status=status, scheduled_for=slot),
            window_label=("00:00", "00:00"),
        )
        report = evaluate_runtime_freshness(
            store=store,
            latest=store.latest_manifest(),
            settings=Settings(data_root=tmp_path),
            intraday_scheduler=scheduler,
            performance_scheduler=scheduler,
            scheduler=scheduler,
            broker_profiles=("invest",),
            now=slot + timedelta(seconds=seconds),
        )
        sources = {source.source_id: source for source in report.sources}
        return [
            sources[key].status for key in ("broker_live", "broker_reconciliation", "performance")
        ]

    assert statuses(32, "running") == ["due"] * 3
    assert statuses(760, "queued") == ["stale", "due", "due"]
    assert statuses(901, "running") == ["stale"] * 3
    assert statuses(32, "failed") == ["stale"] * 3


@pytest.mark.parametrize("held, interval", [(True, 300), (False, 900), (True, 60)])
def test_alert_quote_poll_grace(tmp_path: Path, held: bool, interval: int) -> None:
    success = datetime(2026, 12, 16, 15, tzinfo=UTC)
    due = success + timedelta(seconds=interval)
    grace = min(interval, 90)
    manifest = SnapshotManifest(
        run_id="quotes", created_at=success, scope="all", source="synthetic", artifacts=[]
    )
    items = [SimpleNamespace(ticker=ticker, held=held) for ticker in ("SYN1", "SYN2")]
    states = {
        item.ticker: {"calendar": "XNYS", "lastSuccessAt": success.isoformat()} for item in items
    }
    monitor = SimpleNamespace(
        enabled=True,
        held_interval_seconds=interval,
        watchlist_interval_seconds=interval,
        research=SimpleNamespace(instruments=lambda _: items),
        status=lambda: {"tickerStates": states},
    )
    source_id = "alert_quotes_held" if held else "alert_quotes_watchlist"

    def quotes(delay):
        report = evaluate_runtime_freshness(
            store=SimpleNamespace(),
            latest=manifest,
            settings=Settings(data_root=tmp_path),
            alert_monitor=monitor,
            now=due + timedelta(seconds=delay),
        )
        return next(source for source in report.sources if source.source_id == source_id)

    assert quotes(-1).status == "fresh"
    assert quotes(0).status == "due"
    assert quotes(30).status == "due"
    assert quotes(grace).status == "due"
    assert quotes(grace + 1).status == "stale"
    states["SYN1"].update(lastAttemptAt=due.isoformat(), reason="empty_response")
    missing = quotes(1)
    assert missing.status == "partial"
    assert missing.counts.empty == 1


@pytest.mark.parametrize(
    ("profiles", "age", "other_issue"),
    [
        (("invest",), 0, None),
        (("invest",), 3, "data_source_stale"),
        (("invest", "isa"), 0, "data_source_partial"),
    ],
)
def test_stale_nav_price_is_private_and_resolves_with_new_prices(
    tmp_path, profiles, age, other_issue
):
    from trading_max.diagnostics.rules import evaluate_freshness_rule
    from trading_max.domain.freshness import build_freshness_report
    from trading_max_api.freshness import _eval_performance

    now = datetime(2026, 1, 14, 20, tzinfo=UTC)
    store = ArtifactStore(tmp_path)
    perf = _put_json(
        store, key="account/performance_a.json", payload={}, generated_at=now - timedelta(days=age)
    )
    for warnings in (["stale_price:AAA:2026-01-06"], []):
        nav = store.immutable_artifacts.put_bytes(
            key="account/nav/daily_nav_a.csv",
            content=b"Date,ValueGBP",
            quality=ArtifactQuality(warnings=warnings),
        ).ref
        store.immutable_snapshots.publish(scope="accounts", source="fixture", artifacts=[perf, nav])
        latest = store.latest_manifest()
        source = _eval_performance(
            store=store,
            latest=latest,
            refs={ref.key: ref for ref in latest.artifacts},
            profiles=profiles,
            enabled=True,
            interval_seconds=1800,
            timezone="UTC",
            now=now,
        )
        report = build_freshness_report([source], now=now)
        public = report.redacted()
        issues = evaluate_freshness_rule(report, now=now).active
        if other_issue:
            assert [(i.issue_code, i.stale_price_count) for i in issues] == [(other_issue, None)]
        elif warnings:
            price = next(line for line in source.lines if line.key == "stale_price:invest:AAA")
            assert price.stale and price.data_as_of.date() == date(2026, 1, 6)
            assert "AAA" not in public.model_dump_json()
            assert issues[0].stale_price_count == 1
            assert [(i.issue_code, i.subject) for i in issues] == [
                ("data_source_partial", "source:performance")
            ]
        else:
            assert not issues and source.status == "fresh"
