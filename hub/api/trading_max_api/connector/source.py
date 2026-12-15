"""Serve the portfolio tools from the authenticated workspace's published snapshot."""

from datetime import timedelta

from fastapi import FastAPI
from max_connector.contract.common import Model, ToolName
from max_connector.contract.facts import CountValue, FactPack
from max_connector.contract.link import Grant
from max_connector.contract.tools import (
    TOOLS_BY_NAME,
    BriefArgs,
    EventsArgs,
    ExposureArgs,
    HoldingArgs,
    PerformanceArgs,
    PreTradeCheckArgs,
)
from max_connector.runtime import ToolError
from trading_max.infrastructure import ArtifactIntegrityError, SnapshotIntegrityError

from .calendar import calendar
from .movements import contributions, decisions
from .portfolio import Portfolio
from .readings import Reading, on
from .returns import returns

PortfolioArgs = (
    BriefArgs | HoldingArgs | ExposureArgs | PerformanceArgs | EventsArgs | PreTradeCheckArgs
)


class TradingMaxSource:
    def __init__(self, app: FastAPI):
        self.app = app

    def read(
        self, tool: ToolName, arguments: Model, grant: Grant, *, profiles: frozenset[str]
    ) -> FactPack:
        if "portfolio.read" not in grant.scopes:
            raise ToolError("scope_denied")
        if not isinstance(arguments, TOOLS_BY_NAME[tool].arguments):
            raise ToolError("invalid_arguments")
        if not isinstance(arguments, PortfolioArgs):
            raise ToolError("not_available")
        try:
            if arguments.scope != "all" and arguments.scope not in profiles:
                raise ToolError("scope_denied")
            read = Reading(self.app.state.store, arguments.scope)
            if not read.published_profiles <= profiles:
                raise ToolError("snapshot_unavailable")
            if read.accounts:
                self._project(read, arguments)
            return read.pack(tool)
        except (FileNotFoundError, ArtifactIntegrityError, SnapshotIntegrityError):
            raise ToolError("snapshot_unavailable") from None

    @staticmethod
    def _project(read: Reading, args: PortfolioArgs) -> None:
        if isinstance(args, PerformanceArgs):
            returns(read, args)
            return
        positions = Portfolio(read)
        if isinstance(args, ExposureArgs):
            positions.exposure(args)
        elif isinstance(args, EventsArgs):
            if args.ticker:
                args = args.model_copy(update={"ticker": positions.resolve(args.ticker)})
            calendar(read, args)
        elif isinstance(args, BriefArgs):
            if args.since and args.since > read.day:
                raise ToolError("invalid_arguments", "since is after the broker observation")
            returns(read, args)
            if positions.complete:
                count = len(positions.rows)
                day = positions.as_of.astimezone(read.deps.timezone).date()
                read.add(
                    "Trading 212 positions",
                    f"The portfolio holds {count} direct listings. The earliest position observation is dated {day}.",
                    f"组合直接持有 {count} 种证券，持仓数据最早截至 {day}。",
                    CountValue(name="holdings", unit="count", value=count),
                    on("as_of", day),
                    as_of=positions.as_of,
                    quality=positions.quality,
                )
            contributions(read, since=args.since)
            calendar(
                read,
                EventsArgs(scope=read.scope, end=read.day + timedelta(days=30), headlines=False),
                limit=5,
            )
        elif isinstance(args, HoldingArgs | PreTradeCheckArgs):
            ticker = positions.resolve(args.ticker)
            if not positions.complete and ticker not in positions.rows:
                return
            positions.position(ticker, args)
            if isinstance(args, HoldingArgs):
                contributions(read, ticker=ticker)
            decisions(read, ticker, args)
            calendar(read, EventsArgs(scope=read.scope, ticker=ticker, headlines=False), limit=5)
