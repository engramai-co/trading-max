"""SQLite storage primitives for Pydantic AI's conversation store.

Pydantic AI owns the conversation logic: which messages are new, branching on
regenerate or edit, revision conflicts and scope checks. This module only
implements the five primitives its `ConversationStore` asks a backend for.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from pydantic import TypeAdapter, ValidationError
from pydantic_ai.conversation_store import (
    ConversationConflict,
    ConversationEntry,
    ConversationRecord,
    ConversationStore,
)
from pydantic_ai.messages import ModelRequest, ModelResponse, ToolReturnPart, UserPromptPart
from trading_max.infrastructure import SqliteDatabase

_RECORD = TypeAdapter(ConversationRecord)
_ENTRY = TypeAdapter(ConversationEntry)
_SKIPPED_TOOL_RETURN = "__maxai_skipped_tool_return__"
_RECORD_EXCLUDE: Any = {
    "title": True,
    "metadata": True,
    "deferred_tool_requests": {
        "validated_args": True,
        "calls": {"__all__": {"ui_visibility": True}},
        "approvals": {"__all__": {"ui_visibility": True}},
    },
}
_ENTRY_EXCLUDE: Any = {
    "message": {
        "duration": True,
        "pricing_provider": True,
        "request_timestamp": True,
        "parts": {"__all__": {"ui_visibility": True}},
        "failed_attempts": {"__all__": {"kind": True, "retry_after": True}},
    },
}
TITLE_LIMIT = 80

_PRUNE_UNREACHABLE = """
WITH RECURSIVE
roots(entry_id) AS (
    SELECT head_id FROM assistant_conversations WHERE head_id IS NOT NULL
    UNION
    SELECT value FROM assistant_conversations, json_each(assistant_conversations.branches_json)
),
reachable(entry_id) AS (
    SELECT entry_id FROM roots
    UNION
    SELECT entries.parent_id
    FROM assistant_conversation_entries AS entries
    JOIN reachable ON entries.entry_id = reachable.entry_id
    WHERE entries.parent_id IS NOT NULL
)
DELETE FROM assistant_conversation_entries
WHERE entry_id NOT IN (SELECT entry_id FROM reachable)
"""

_HISTORY = """
WITH RECURSIVE chain(entry_id, parent_id, entry_json, depth) AS (
    SELECT entry_id, parent_id, entry_json, 0
    FROM assistant_conversation_entries WHERE entry_id = ?
    UNION ALL
    SELECT entries.entry_id, entries.parent_id, entries.entry_json, chain.depth + 1
    FROM assistant_conversation_entries AS entries
    JOIN chain ON entries.entry_id = chain.parent_id
    WHERE ? IS NULL OR chain.depth + 1 < ?
)
SELECT parent_id, entry_json FROM chain ORDER BY depth DESC
"""


def _encode_entry(entry: ConversationEntry) -> str:
    message = entry.message
    if isinstance(message, ModelRequest) and any(
        isinstance(part, ToolReturnPart) and part.outcome == "skipped" for part in message.parts
    ):
        encoded = _ENTRY.dump_python(entry, mode="json", exclude=_ENTRY_EXCLUDE)
        for part in encoded["message"]["parts"]:
            if part["part_kind"] == "tool-return" and part["outcome"] == "skipped":
                part["outcome"] = "interrupted"
                part[_SKIPPED_TOOL_RETURN] = True
        return json.dumps(encoded, ensure_ascii=False, separators=(",", ":"))
    return _ENTRY.dump_json(entry, exclude=_ENTRY_EXCLUDE).decode()


def _decode_entry(entry_json: str) -> ConversationEntry:
    if _SKIPPED_TOOL_RETURN not in entry_json:
        return _ENTRY.validate_json(entry_json)
    entry = json.loads(entry_json)
    for part in entry["message"]["parts"]:
        if (
            part.get("part_kind") == "tool-return"
            and part.get("outcome") == "interrupted"
            and part.pop(_SKIPPED_TOOL_RETURN, None) is True
        ):
            part["outcome"] = "skipped"
    return _ENTRY.validate_python(entry)


def _title(entries: Sequence[ConversationEntry]) -> str | None:
    """The first user prompt, collapsed to one line, for conversation lists."""

    for entry in entries:
        if not isinstance(entry.message, ModelRequest):
            continue
        for part in entry.message.parts:
            if not isinstance(part, UserPromptPart):
                continue
            content = part.content
            text = (
                content
                if isinstance(content, str)
                else " ".join(item for item in content if isinstance(item, str))
            )
            text = " ".join(text.split())
            if text:
                return text[:TITLE_LIMIT]
    return None


def _timestamp(value: datetime) -> str:
    moment = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    return moment.astimezone(UTC).isoformat(timespec="microseconds")


def _block_key(metadata: Any) -> tuple[str, int] | None:
    if isinstance(metadata, dict) and metadata.get("protocol_version") == 2 and "block" in metadata:
        block = metadata["block"]
        if isinstance(block, dict):
            attempt_id, seq = block.get("attempt_id"), block.get("seq")
            if isinstance(attempt_id, str) and attempt_id and type(seq) is int and seq >= 1:
                return attempt_id, seq
        return ("", 0)
    return None


def _terminal_attempt(metadata: Any) -> str | None:
    if isinstance(metadata, dict) and metadata.get("protocol_version") == 2:
        outcome = metadata.get("outcome")
        if isinstance(outcome, dict) and isinstance(attempt := outcome.get("attempt_id"), str):
            return attempt
    return None


def _validate_v2_blocks(
    connection: Any,
    conversation_id: str,
    stored: Any,
    new_entries: tuple[ConversationEntry, ...],
) -> None:
    if not any(
        isinstance(entry.message, ModelResponse)
        and (
            _block_key(entry.message.metadata) is not None
            or _terminal_attempt(entry.message.metadata) is not None
        )
        for entry in new_entries
    ):
        return
    max_seq: dict[str, int] = {}
    closed: set[str] = set()
    active: str | None = None

    def record(is_user: bool, metadata: Any, *, strict: bool) -> None:
        nonlocal active
        if is_user:
            if active:
                closed.add(active)
            active = None
            return
        if (attempt := _terminal_attempt(metadata)) is not None:
            if strict and (attempt in closed or (active is not None and attempt != active)):
                raise ConversationConflict(conversation_id)
            closed.add(attempt)
            active = None
            return
        if (key := _block_key(metadata)) is None:
            return
        attempt_id, seq = key
        if strict and (
            not attempt_id or attempt_id in closed or seq != max_seq.get(attempt_id, 0) + 1
        ):
            raise ConversationConflict(conversation_id)
        if active and active != attempt_id:
            closed.add(active)
        if attempt_id:
            max_seq[attempt_id] = max(max_seq.get(attempt_id, 0), seq)
            active = attempt_id

    if stored is not None:
        if stored["head_id"] is not None:
            for row in connection.execute(_HISTORY, (stored["head_id"], None, None)).fetchall():
                msg = json.loads(row["entry_json"]).get("message") or {}
                is_user = msg.get("kind") == "request" and any(
                    part.get("part_kind") == "user-prompt" for part in msg.get("parts") or ()
                )
                record(is_user, msg.get("metadata"), strict=False)
        for branch_head in json.loads(stored["branches_json"]):
            for row in connection.execute(_HISTORY, (branch_head, None, None)).fetchall():
                meta = (json.loads(row["entry_json"]).get("message") or {}).get("metadata")
                if (key := _block_key(meta)) and key[0]:
                    max_seq[key[0]] = max(max_seq.get(key[0], 0), key[1])
                    if key[0] != active:
                        closed.add(key[0])

    for entry in new_entries:
        is_user = isinstance(entry.message, ModelRequest) and any(
            isinstance(part, UserPromptPart) for part in entry.message.parts
        )
        meta = entry.message.metadata if isinstance(entry.message, ModelResponse) else None
        record(is_user, meta, strict=True)


class SqliteConversationStore(ConversationStore):
    """Keep assistant conversations in the workspace database.

    Deleting a conversation also deletes the messages no other conversation
    still reaches, so a deleted chat leaves nothing behind in this database.
    """

    def __init__(self, database: SqliteDatabase) -> None:
        self._database = database

    async def read_record(self, conversation_id: str) -> ConversationRecord | None:
        return await asyncio.to_thread(self._db_read_record, conversation_id)

    async def read_records(
        self, *, scope: str | None = None, limit: int | None = None
    ) -> Sequence[ConversationRecord]:
        return await asyncio.to_thread(self._db_read_records, scope, limit)

    async def write_record(
        self,
        record: ConversationRecord,
        *,
        new_entries: Sequence[ConversationEntry] = (),
        expected_revision: str | None,
    ) -> None:
        await asyncio.to_thread(
            self._db_write_record, record, tuple(new_entries), expected_revision
        )

    async def delete_record(self, conversation_id: str, *, expected_revision: str) -> None:
        await asyncio.to_thread(self._db_delete_record, conversation_id, expected_revision)

    async def read_entry(self, entry_id: str) -> ConversationEntry:
        return await asyncio.to_thread(self._db_read_entry, entry_id)

    async def request_completed(self, key: str) -> bool:
        return await asyncio.to_thread(self._db_request_completed, key)

    def _db_request_completed(self, key: str) -> bool:
        with self._database.read() as connection:
            row = connection.execute(
                "SELECT 1 FROM assistant_conversation_entries WHERE json_valid(entry_json) "
                "AND json_extract(entry_json, '$.message.metadata.replay_key') = ? LIMIT 1",
                (key,),
            ).fetchone()
        return row is not None

    async def read_history(
        self, head_id: str | None, *, limit: int | None = None
    ) -> list[ConversationEntry]:
        if head_id is None or (limit is not None and limit <= 0):
            return []
        return await asyncio.to_thread(self._db_read_history, head_id, limit)

    async def conversation_page(
        self, scope: str, before: tuple[datetime, str] | None, limit: int
    ) -> list[dict[str, Any]]:
        return await asyncio.to_thread(self._db_conversation_page, scope, before, limit)

    def _db_read_record(self, conversation_id: str) -> ConversationRecord | None:
        with self._database.read() as connection:
            row = connection.execute(
                "SELECT record_json FROM assistant_conversations WHERE conversation_id = ?",
                (conversation_id,),
            ).fetchone()
        return None if row is None else _RECORD.validate_json(row["record_json"])

    def _db_read_records(self, scope: str | None, limit: int | None) -> list[ConversationRecord]:
        query = "SELECT record_json FROM assistant_conversations"
        parameters: list[object] = []
        if scope is not None:
            query += " WHERE scope = ?"
            parameters.append(scope)
        query += " ORDER BY updated_at DESC, conversation_id DESC"
        if limit is not None:
            query += " LIMIT ?"
            parameters.append(max(0, limit))
        with self._database.read() as connection:
            rows = connection.execute(query, parameters).fetchall()
        return [_RECORD.validate_json(row["record_json"]) for row in rows]

    def _db_conversation_page(
        self, scope: str, before: tuple[datetime, str] | None, limit: int
    ) -> list[dict[str, Any]]:
        query = (
            "SELECT conversation_id, title, updated_at, record_json "
            "FROM assistant_conversations WHERE scope = ?"
        )
        parameters = [scope]
        if before is not None:
            query += " AND (updated_at, conversation_id) < (?, ?)"
            parameters.extend((_timestamp(before[0]), before[1]))
        query += " ORDER BY updated_at DESC, conversation_id DESC"
        page = []
        with self._database.read() as connection:
            for row in connection.execute(query, parameters):
                try:
                    _RECORD.validate_json(row["record_json"])
                    updated = datetime.fromisoformat(row["updated_at"])
                except (ValidationError, ValueError):
                    continue
                page.append(
                    {"id": row["conversation_id"], "title": row["title"], "updatedAt": updated}
                )
                if len(page) == limit:
                    break
        return page

    def _db_write_record(
        self,
        record: ConversationRecord,
        new_entries: tuple[ConversationEntry, ...],
        expected_revision: str | None,
    ) -> None:
        now = _timestamp(datetime.now(UTC))
        with self._database.transaction(immediate=True) as connection:
            stored = connection.execute(
                "SELECT revision, title, head_id, branches_json "
                "FROM assistant_conversations WHERE conversation_id = ?",
                (record.conversation_id,),
            ).fetchone()
            if (stored["revision"] if stored is not None else None) != expected_revision:
                raise ConversationConflict(record.conversation_id)
            new_ids = {entry.id for entry in new_entries}
            if record.head_id is not None and record.head_id not in new_ids:
                exists = connection.execute(
                    "SELECT 1 FROM assistant_conversation_entries WHERE entry_id = ?",
                    (record.head_id,),
                ).fetchone()
                if exists is None:
                    raise ConversationConflict(record.conversation_id)
            _validate_v2_blocks(connection, record.conversation_id, stored, new_entries)
            connection.executemany(
                "INSERT OR IGNORE INTO assistant_conversation_entries "
                "(entry_id, parent_id, entry_json, created_at) VALUES (?, ?, ?, ?)",
                [
                    (
                        entry.id,
                        entry.parent_id,
                        _encode_entry(entry),
                        now,
                    )
                    for entry in new_entries
                ],
            )
            title = stored["title"] if stored is not None and stored["title"] else None
            if title is None:
                title = _title(new_entries)
            connection.execute(
                "INSERT INTO assistant_conversations "
                "(conversation_id, scope, head_id, branches_json, revision, title, "
                "updated_at, record_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(conversation_id) DO UPDATE SET scope = excluded.scope, "
                "head_id = excluded.head_id, branches_json = excluded.branches_json, "
                "revision = excluded.revision, title = excluded.title, "
                "updated_at = excluded.updated_at, record_json = excluded.record_json",
                (
                    record.conversation_id,
                    record.scope,
                    record.head_id,
                    json.dumps(list(record.branches)),
                    record.revision,
                    title,
                    _timestamp(record.updated_at),
                    _RECORD.dump_json(record, exclude=_RECORD_EXCLUDE).decode(),
                ),
            )

    def _db_delete_record(self, conversation_id: str, expected_revision: str) -> None:
        with self._database.transaction(immediate=True) as connection:
            deleted = connection.execute(
                "DELETE FROM assistant_conversations WHERE conversation_id = ? AND revision = ?",
                (conversation_id, expected_revision),
            ).rowcount
            if deleted != 1:
                raise ConversationConflict(conversation_id)
            connection.execute(_PRUNE_UNREACHABLE)

    async def delete_scope(self, scope: str) -> None:
        await asyncio.to_thread(self._db_delete_scope, scope)

    def _db_delete_scope(self, scope: str) -> None:
        with self._database.transaction(immediate=True) as connection:
            connection.execute("DELETE FROM assistant_conversations WHERE scope = ?", (scope,))
            connection.execute(_PRUNE_UNREACHABLE)

    def _db_read_entry(self, entry_id: str) -> ConversationEntry:
        with self._database.read() as connection:
            row = connection.execute(
                "SELECT entry_json FROM assistant_conversation_entries WHERE entry_id = ?",
                (entry_id,),
            ).fetchone()
        if row is None:
            raise KeyError(entry_id)
        return _decode_entry(row["entry_json"])

    def _db_read_history(self, head_id: str, limit: int | None) -> list[ConversationEntry]:
        with self._database.read() as connection:
            rows = connection.execute(_HISTORY, (head_id, limit, limit)).fetchall()
        if not rows:
            raise KeyError(head_id)
        if (limit is None or len(rows) < limit) and rows[0]["parent_id"] is not None:
            raise KeyError(rows[0]["parent_id"])
        return [_decode_entry(row["entry_json"]) for row in rows]


__all__ = ["SqliteConversationStore"]
