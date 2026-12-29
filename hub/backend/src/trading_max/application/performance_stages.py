"""Typed account performance stages."""

from __future__ import annotations

import csv
import io
from datetime import UTC, date, datetime, timedelta
from itertools import pairwise
from math import isfinite
from typing import Any

import pandas as pd
from exchange_calendars.errors import CalendarError

from trading_max.analytics.ledger import UNSOURCED_POSITION
from trading_max.analytics.performance import (
    PerformancePoint,
    calculate_performance,
)
from trading_max.domain import ArtifactQuality
from trading_max.domain.transaction_actions import UNMAPPED_ACTION
from trading_max.infrastructure import ContentAddressedArtifactStore, SnapshotStore
from trading_max.research.calendar import fx_rate_due, market_calendar

from .account_selection import selected_accounts
from .errors import StageExecutionError
from .stages import StageContext, StageResult


def _previous_byte_artifact(
    artifacts: ContentAddressedArtifactStore,
    snapshots: SnapshotStore,
    key: str,
):
    previous = snapshots.latest()
    if previous is None:
        return None
    ref = next((item for item in previous.manifest.artifacts if item.key == key), None)
    if ref is None:
        return None
    try:
        return artifacts.get_bytes(ref.artifact_id)
    except FileNotFoundError:
        return None


def _previous_json_artifact(
    artifacts: ContentAddressedArtifactStore,
    snapshots: SnapshotStore,
    key: str,
):
    previous = snapshots.latest()
    if previous is None:
        return None
    ref = next((item for item in previous.manifest.artifacts if item.key == key), None)
    if ref is None:
        return None
    try:
        return artifacts.get_json(ref.artifact_id)
    except FileNotFoundError:
        return None


def _upstream_json_artifact(
    artifacts: ContentAddressedArtifactStore,
    context: StageContext,
    key: str,
):
    for artifact_id in reversed(context.upstream_artifact_ids):
        try:
            ref = artifacts.get_ref(artifact_id)
        except FileNotFoundError:
            continue
        if ref.key == key:
            return artifacts.get_json(artifact_id)
    return None


def _upstream_byte_artifact(
    artifacts: ContentAddressedArtifactStore,
    context: StageContext,
    key: str,
):
    for artifact_id in context.upstream_artifact_ids:
        try:
            stored = artifacts.get_bytes(artifact_id)
        except FileNotFoundError:
            continue
        if stored.ref.key == key:
            return stored
    return None


def _performance_suppressed(rows: list[dict[str, str]]) -> bool:
    return any(row.get("PerformanceStatus", "") not in {"", "eligible"} for row in rows)


def _series(text: str) -> tuple[list[PerformancePoint], float | None]:
    rows = list(csv.DictReader(io.StringIO(text)))
    net_external_flows: float | None = sum(float(row.get("ExternalFlowGBP") or 0.0) for row in rows)
    if any(
        row.get("PerformanceStatus") in {"unavailable_fx", UNSOURCED_POSITION, UNMAPPED_ACTION}
        and not row.get("ExternalFlowGBP")
        for row in rows
    ):
        net_external_flows = None
    if _performance_suppressed(rows):
        rows = rows[-1:]
        rows = [{**row, "TWRWealth": ""} for row in rows]
    wealth_rows = [(index, row) for index, row in enumerate(rows) if row.get("TWRWealth")]
    if wealth_rows:
        first_index = wealth_rows[0][0]
        baseline_row = rows[max(0, first_index - 1)]
        baseline_date = baseline_row.get("Date")
        result = (
            [
                PerformancePoint(
                    as_of=datetime.fromisoformat(str(baseline_date)[:10]).replace(tzinfo=UTC),
                    value=1.0,
                    external_flow=0.0,
                )
            ]
            if baseline_date and first_index > 0
            else []
        )
        for _, row in wealth_rows:
            date_text = row.get("Date")
            if not date_text:
                continue
            result.append(
                PerformancePoint(
                    as_of=datetime.fromisoformat(date_text[:10]).replace(tzinfo=UTC),
                    value=float(row["TWRWealth"]),
                    external_flow=0.0,
                )
            )
        return result, net_external_flows

    result = []
    for row in rows:
        value_text = row.get("SyntheticNAVGBP") or row.get("ValueGBP")
        date_text = row.get("Date")
        if not value_text or not date_text:
            continue
        value = float(value_text)
        if value <= 0:
            continue
        observed = datetime.fromisoformat(date_text[:10]).replace(tzinfo=UTC)
        result.append(
            PerformancePoint(
                as_of=observed,
                value=value,
                external_flow=float(row.get("ExternalFlowGBP") or 0.0),
            )
        )
    return result, net_external_flows


def _benchmark_returns(
    points: list[PerformancePoint],
    technical: dict[str, Any] | None,
    *,
    ticker: str = "VOO",
) -> list[float] | None:
    """Align a GBP-adjusted benchmark to the account valuation intervals."""

    if not technical or technical.get("benchmark_currency") != "GBP":
        return None
    if technical.get("benchmark_return_basis") != "auto_adjusted_close":
        return None
    raw_series = technical.get("benchmark_series")
    raw_points = raw_series.get(ticker) if isinstance(raw_series, dict) else None
    if not isinstance(raw_points, list) or len(points) < 2:
        return None
    days = [point.as_of.date() for point in points]
    first, last = min(days), max(days)
    closes: dict[date, float] = {}
    for item in raw_points:
        if not isinstance(item, dict):
            continue
        try:
            observed = date.fromisoformat(str(item.get("date"))[:10])
            close = float(item.get("close"))
        except (TypeError, ValueError):
            continue
        if observed <= last and isfinite(close) and close > 0:
            closes[observed] = close
    opening = max((day for day in closes if day <= first), default=None)
    if opening is None or max(closes) == opening:
        return None
    missing = set(days).difference(closes)
    if missing:
        try:
            span = pd.date_range(opening, last)
            sessions = market_calendar("XNYS", opening.year, last.year).sessions
            due = set(span[span.isin(sessions) | fx_rate_due(span)].date)
        except (CalendarError, ValueError):
            return None
        for day in missing:
            previous = day
            while previous not in closes:
                if previous in due:
                    return None
                previous -= timedelta(days=1)
            closes[day] = closes[previous]
    aligned = [closes[day] for day in days]
    return [current / previous - 1.0 for previous, current in pairwise(aligned)]


def _payload(
    account: str,
    points: list[PerformancePoint],
    net_external_flows: float | None,
    benchmark_returns: list[float] | None = None,
) -> dict[str, Any]:
    metrics = calculate_performance(points, benchmark_returns=benchmark_returns)
    benchmark_total_return = None
    if benchmark_returns:
        wealth = 1.0
        for value in benchmark_returns:
            wealth *= 1.0 + value
        benchmark_total_return = wealth - 1.0
    return {
        "schema_version": 1,
        "account": account,
        "periods": metrics.periods,
        "twr_total_return": metrics.twr,
        "annualized_return": metrics.annualized_return,
        "annualized_volatility": metrics.volatility,
        "sharpe": metrics.sharpe,
        "sortino": metrics.sortino,
        "calmar_ratio": metrics.calmar,
        "information_ratio": metrics.information_ratio,
        "benchmark_ticker": "VOO" if benchmark_returns is not None else None,
        "benchmark_total_return": benchmark_total_return,
        "benchmark_currency": "GBP" if benchmark_returns is not None else None,
        "benchmark_return_basis": (
            "auto_adjusted_close" if benchmark_returns is not None else None
        ),
        "max_drawdown": metrics.max_drawdown,
        "current_drawdown": metrics.current_drawdown,
        "net_external_flows_gbp": net_external_flows,
        "nav_quality": "synthetic_market_nav",
    }


class AccountPerformanceStage:
    """Calculate TWR/risk metrics from immutable, cash-flow-aware NAV CSVs."""

    name = "accounts.performance"
    version = "performance-v5"
    required_for = frozenset({"all", "accounts"})
    dependencies = ("accounts.nav",)

    def __init__(
        self,
        artifacts: ContentAddressedArtifactStore,
        snapshots: SnapshotStore,
    ) -> None:
        self.artifacts = artifacts
        self.snapshots = snapshots

    def run(self, context: StageContext) -> StageResult:
        refs = []
        metrics_by_account: dict[str, dict[str, Any]] = {}
        warnings: list[str] = []
        technical = _upstream_json_artifact(
            self.artifacts,
            context,
            "research/technical.json",
        ) or _previous_json_artifact(
            self.artifacts,
            self.snapshots,
            "research/technical.json",
        )
        technical_payload = technical.payload if technical is not None else None
        for account_code, _ in selected_accounts(self.artifacts, context):
            key = f"account/nav/daily_nav_{account_code.lower()}.csv"
            current = _upstream_byte_artifact(self.artifacts, context, key)
            history = current or _previous_byte_artifact(
                self.artifacts,
                self.snapshots,
                key,
            )
            if history is None:
                raise StageExecutionError(
                    "account.nav_missing",
                    f"trusted NAV history is missing for account {account_code}",
                )
            nav_text = history.path.read_text(encoding="utf-8")
            suppressed = _performance_suppressed(list(csv.DictReader(io.StringIO(nav_text))))
            points, net_external_flows = _series(nav_text)
            if not points:
                raise StageExecutionError(
                    "account.nav_insufficient",
                    f"NAV history for account {account_code} has no valid valuation points",
                )
            has_return_interval = len(points) >= 2
            warning = (
                f"account {account_code} NAV has unverified cash-flow timing or share balances; "
                "return and risk metrics are unavailable"
                if suppressed
                else f"account {account_code} has only an initial NAV baseline; "
                "risk-adjusted performance requires a later valuation date"
            )
            if not has_return_interval:
                warnings.append(warning)
            try:
                benchmark_returns = _benchmark_returns(points, technical_payload)
                payload = _payload(
                    account_code,
                    points,
                    net_external_flows,
                    benchmark_returns,
                )
            except ValueError as exc:
                raise StageExecutionError(
                    "account.performance_invalid",
                    f"account {account_code}: {exc}",
                ) from exc
            stored = self.artifacts.put_json(
                key=f"account/performance_{account_code.lower()}.json",
                payload=payload,
                kind="performance",
                producer_version=self.version,
                dependency_artifact_ids=[
                    history.ref.artifact_id,
                    *(
                        [technical.ref.artifact_id]
                        if technical is not None and benchmark_returns is not None
                        else []
                    ),
                ],
                quality=ArtifactQuality(
                    status="verified" if has_return_interval else "warning",
                    coverage=f"{len(points)} NAV points",
                    warnings=[] if has_return_interval else [warning],
                ),
            )
            refs.append(stored.ref)
            metrics_by_account[account_code] = payload

        aggregate = self.artifacts.put_json(
            key="account/synthetic_nav_metrics.json",
            payload=metrics_by_account,
            kind="performance",
            producer_version=self.version,
            dependency_artifact_ids=[ref.artifact_id for ref in refs],
            quality=ArtifactQuality(
                status="warning" if warnings else "verified",
                coverage=f"{len(metrics_by_account)}/{len(selected_accounts(self.artifacts, context))} accounts",
                warnings=warnings,
            ),
        )
        return StageResult(
            artifacts=(*refs, aggregate.ref),
            warnings=tuple(warnings),
        )


__all__ = ["AccountPerformanceStage"]
