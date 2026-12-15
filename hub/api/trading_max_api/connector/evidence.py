"""Keep a bounded local record of disclosed facts tied to retained publications."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from threading import Event

from fastapi import FastAPI
from max_connector.contract.common import Model, ToolName
from max_connector.contract.facts import Fact, FactPack
from max_connector.contract.link import Grant
from max_connector.contract.tools import VerifyArgs
from max_connector.runtime import ToolError

from .source import TradingMaxSource
from .workspace import Registration, Workspace, digest

MAX_FACTS = 4096
PORTFOLIO_TOOLS = {"brief", "holding", "exposure", "performance", "events", "pre_trade_check"}


class PublishedFacts:
    def __init__(self, app: FastAPI, registration: Registration) -> None:
        self.workspace = Workspace(app)
        self.registration = registration
        self.reader = TradingMaxSource(app)
        self.store = app.state.store
        self.executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="connected-ai")
        self.closed = Event()

    def close(self) -> None:
        self.closed.set()
        self.executor.shutdown(wait=False, cancel_futures=True)

    async def answer(self, tool: ToolName, arguments: Model, grant: Grant) -> FactPack:
        try:
            return await asyncio.get_running_loop().run_in_executor(
                self.executor, self._read, tool, arguments, grant
            )
        except ToolError:
            raise
        except Exception:
            raise ToolError("snapshot_unavailable") from None

    def _check(self, run_id: str | None = None) -> frozenset[str]:
        if self.closed.is_set():
            raise ToolError("machine_offline")
        selected = self.workspace.selection(run_id=run_id)
        if not selected or selected.binding != self.registration.binding:
            raise ToolError("snapshot_unavailable")
        return selected.profiles

    def _read(self, tool: ToolName, arguments: Model, grant: Grant) -> FactPack:
        profiles = self._check()
        if tool == "verify" and isinstance(arguments, VerifyArgs):
            return self._verify(arguments.id)
        if tool not in PORTFOLIO_TOOLS:
            raise ToolError("not_available")
        limited = Grant(agent=grant.agent, agent_name=grant.agent_name, scopes=["portfolio.read"])
        pack = self.reader.read(tool, arguments, limited, profiles=profiles)
        if (
            pack.disclosure != "ratios"
            or pack.tool != tool
            or any(fact.private for fact in pack.facts)
        ):
            raise ToolError("pack_rejected")
        if not pack.snapshot:
            raise ToolError("snapshot_unavailable")
        self.store.load_manifest(pack.snapshot, require_retained=True)
        self._check(pack.snapshot)
        reference = self.registration.reference
        snapshot = digest(reference, pack.snapshot)[:24]
        facts = []
        for fact in pack.facts:
            key = "ev_" + digest(snapshot, fact.model_dump(mode="json"))[:24]
            facts.append(
                Fact.model_validate(
                    fact.model_dump()
                    | {"id": key, "link": f"https://connect.tradingmax.engramai.co/e/{key}"}
                )
            )
        if facts:
            with self.workspace.database.transaction(immediate=True) as db:
                if self.closed.is_set():
                    raise ToolError("machine_offline")
                db.executemany(
                    """INSERT OR IGNORE INTO connected_ai_evidence
                       (fact_id,reference,run_id,fact_json) VALUES (?,?,?,?)""",
                    [(fact.id, reference, pack.snapshot, fact.model_dump_json()) for fact in facts],
                )
                db.execute(
                    """DELETE FROM connected_ai_evidence WHERE rowid <=
                       (SELECT rowid FROM connected_ai_evidence ORDER BY rowid DESC LIMIT 1 OFFSET ?)""",
                    (MAX_FACTS,),
                )
        self._check()
        return FactPack.model_validate(pack.model_dump() | {"snapshot": snapshot, "facts": facts})

    def _verify(self, fact_id: str) -> FactPack:
        reference = self.registration.reference
        with self.workspace.database.read() as db:
            row = db.execute(
                "SELECT * FROM connected_ai_evidence WHERE fact_id = ? AND reference = ?",
                (fact_id, reference),
            ).fetchone()
        if row is None:
            raise ToolError("evidence_not_found")
        try:
            self.store.load_manifest(row["run_id"], require_retained=True)
        except FileNotFoundError:
            raise ToolError("evidence_expired") from None
        fact = Fact.model_validate_json(row["fact_json"])
        if fact.id != fact_id or fact.private:
            raise ToolError("pack_rejected")
        if self.workspace.managed:
            self._check(row["run_id"])
        self._check()
        return FactPack(
            tool="verify",
            snapshot=digest(reference, row["run_id"])[:24],
            as_of=fact.as_of,
            disclosure="ratios",
            facts=[fact],
        )
