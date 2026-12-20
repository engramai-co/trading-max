"""Serve a seeded broker preview offline on loopback."""

from __future__ import annotations

import argparse
import copy
import json
import math
import os
import socket
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "hub" / "backend" / "src"), str(ROOT / "hub" / "api")]

from tools.build_broker_preview import CI_MARKER, MARKER  # noqa: E402

if TYPE_CHECKING:
    from trading_max_api.typed_jobs import TypedJobManager


@contextmanager
def offline_preview():
    from curl_cffi.requests import Session

    def offline(*args, **kwargs):
        print("broker preview: blocked outbound request", file=sys.stderr)
        raise ConnectionRefusedError("offline broker preview")

    def require_loopback(host):
        if host not in ("127.0.0.1", "::1", b"127.0.0.1", b"::1"):
            offline()

    def local_only(resolve):
        def lookup(host, *args, **kwargs):
            require_loopback(host)
            return resolve(host, *args, **kwargs)

        return lookup

    def local_socket(send):
        def guarded(sock, *args):
            if sock.family in (socket.AF_INET, socket.AF_INET6):
                require_loopback(args[-1][0])
            return send(sock, *args)

        return guarded

    with (
        patch.dict(os.environ, no_proxy="*"),
        patch.object(socket, "getaddrinfo", local_only(socket.getaddrinfo)),
        patch.object(socket, "gethostbyname", local_only(socket.gethostbyname)),
        patch.object(socket, "gethostbyname_ex", local_only(socket.gethostbyname_ex)),
        patch.object(socket.socket, "connect", local_socket(socket.socket.connect)),
        patch.object(socket.socket, "connect_ex", local_socket(socket.socket.connect_ex)),
        patch.object(socket.socket, "sendto", local_socket(socket.socket.sendto)),
        patch.object(Session, "request", offline),
    ):
        yield


def live_quote(symbol: str) -> dict:
    import yfinance as yf

    info = yf.Ticker(symbol).get_info()
    currency = str(info.get("currency") or "")
    currency = "GBX" if currency in {"GBp", "GBX"} else currency.upper()
    quotes = []
    now = datetime.now(UTC).timestamp()
    for session in ("regular", "pre", "post"):
        price = float(info.get(f"{session}MarketPrice") or 0)
        stamp = float(info.get(f"{session}MarketTime") or 0)
        if math.isfinite(price) and price > 0 and 0 < stamp <= now:
            quotes.append({"price": price, "currency": currency, "as_of": stamp})
    if not currency or not quotes:
        raise ValueError(f"{symbol}: live quote unavailable; broker preview was not refreshed")
    return max(quotes, key=lambda quote: quote["as_of"])


def is_preview(state: Path) -> bool:
    return ((state / MARKER).is_file() != (state / CI_MARKER).is_file()) and not (
        state / "SYNTHETIC_DEMO_ONLY"
    ).exists()


def refresh_broker_inputs(state: Path, *, quote_loader=live_quote) -> dict:
    from trading_max.ingestion.brokers.trading212 import ManagedAccountStore, snapshot_from_payload

    if not is_preview(state):
        raise ValueError("a broker-only mock preview state is required")
    inputs = {}
    for profile in ("invest", "isa"):
        paths = sorted((state / "trading212" / profile / "snapshots").glob("snapshot_*.json"))
        inputs[profile] = json.loads(paths[-1].read_text())
    symbols = {p["instrument"]["ticker"] for raw in inputs.values() for p in raw["positions"]}
    currencies = {
        p["instrument"]["currency"] for raw in inputs.values() for p in raw["positions"]
    } - {"GBP", "GBX"}
    symbols.update(f"GBP{currency}=X" for currency in currencies)
    with ThreadPoolExecutor(max_workers=4) as pool:
        quotes = dict(zip(sorted(symbols), pool.map(quote_loader, sorted(symbols)), strict=True))
    for symbol, quote in quotes.items():
        if not math.isfinite(float(quote["price"])) or float(quote["price"]) <= 0:
            raise ValueError(f"{symbol}: invalid market quote")
    stamp = datetime.now(UTC).isoformat()
    updated = {}
    for profile, raw in inputs.items():
        payload = copy.deepcopy(raw)
        for position in payload["positions"]:
            symbol = position["instrument"]["ticker"]
            currency = position["instrument"]["currency"]
            quote = quotes[symbol]
            if currency != quote["currency"]:
                raise ValueError(f"{symbol}: quote currency changed; reconcile broker inputs first")
            factor = (
                1
                if currency == "GBP"
                else 100
                if currency == "GBX"
                else quotes[f"GBP{currency}=X"]["price"]
            )
            value = float(position["quantity"]) * quote["price"] / factor
            position["currentPrice"] = quote["price"]
            wallet = position["walletImpact"]
            wallet["currentValue"] = value
            wallet["unrealizedProfitLoss"] = value - float(wallet["totalCost"])
        investment = sum(p["walletImpact"]["currentValue"] for p in payload["positions"])
        summary = payload["account_summary"]
        summary["totalValue"] = investment + float(summary["cash"]["availableToTrade"])
        summary["investments"]["currentValue"] = investment
        summary["investments"]["unrealizedProfitLoss"] = investment - float(
            summary["investments"]["totalCost"]
        )
        payload["fetched_at_utc"] = stamp
        payload["market_quote_times"] = {symbol: quote["as_of"] for symbol, quote in quotes.items()}
        snapshot_from_payload(profile, "demo", payload)
        updated[profile] = payload
    for profile, payload in updated.items():
        ManagedAccountStore(profile, data_root=state / "trading212").write_snapshot(payload)
    synthetic = (state / CI_MARKER).is_file()
    return {
        "mock_boundary": CI_MARKER if synthetic else "Trading 212 inputs only",
        "market_provider": "synthetic" if synthetic else "yahoo-finance",
        "quote_count": len(quotes),
        "observed_at": stamp,
    }


class BrokerPreviewStage:
    name = "broker.sync"
    version = "broker-preview-live-quotes-v2"
    required_for = frozenset({"all", "accounts", "intraday"})
    dependencies: tuple[str, ...] = ()

    def __init__(self, state: Path):
        self.state = state

    def run(self, context):
        from trading_max.application.stages import StageResult

        return StageResult(metadata=refresh_broker_inputs(self.state))


def start_preview_workers(jobs: TypedJobManager, state: Path, *, poll_seconds: float) -> None:
    from trading_max.application.stages import StageRegistry

    def preview_profiles() -> tuple[str, ...]:
        return ("invest", "isa")

    jobs._broker_profiles_loader = preview_profiles
    stages = []
    for name in jobs.registry.names():
        stage = BrokerPreviewStage(state) if name == "broker.sync" else jobs.registry.get(name)
        if name == "accounts.snapshot" and hasattr(stage, "profiles_loader"):
            stage.profiles_loader = preview_profiles
        stages.append(stage)
    jobs.registry = StageRegistry(stages)
    if (state / CI_MARKER).is_file():
        from tools.ci_preview import configure

        configure(jobs.registry, state)
    jobs.start_worker_lanes(
        worker_id="broker-preview-worker", lease_seconds=90, poll_seconds=poll_seconds
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-root", type=Path, required=True)
    parser.add_argument("--port", type=int, default=8424)
    parser.add_argument("--web-port", type=int, default=3415)
    args = parser.parse_args()
    state = args.state_root.expanduser().resolve()
    if not is_preview(state):
        raise ValueError("serve only a built broker-only mock preview")
    os.environ["TRADING_MAX_STATE_ROOT"] = str(state)
    os.environ["TRADING_MAX_LOG_DIR"] = str(state / "logs")
    os.environ["TRADING_MAX_ENABLE_LEGACY_CREDENTIAL_LOOKUP"] = "false"
    with offline_preview():
        if (state / CI_MARKER).is_file():
            from tools.ci_preview import providers

            with providers(tick=True):
                serve(state, args.port, args.web_port)
        else:
            serve(state, args.port, args.web_port)


def serve(state: Path, port: int, web_port: int) -> None:
    import uvicorn
    from trading_max_api.app import create_app
    from trading_max_api.config import Settings
    from trading_max_api.credentials import InMemoryCredentialStore

    settings = Settings(
        data_root=state,
        api_port=port,
        embedded_worker=False,
        llm_provider="deepseek",
        allowed_origins=(f"http://127.0.0.1:{web_port}",),
        sector_monitor_enabled=True,
    )
    app = create_app(settings, credential_store=InMemoryCredentialStore())
    start_preview_workers(app.state.jobs, state, poll_seconds=settings.worker_poll_seconds)
    uvicorn.run(app, host="127.0.0.1", port=port, loop="asyncio")


if __name__ == "__main__":
    main()
