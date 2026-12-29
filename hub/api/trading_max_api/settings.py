"""Durable non-secret profile and integration metadata repositories."""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
from collections.abc import Callable
from contextlib import AbstractContextManager, ExitStack
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from pydantic_ai import CancellationToken
from trading_max.diagnostics.contracts import SettingsChangeCode
from trading_max.infrastructure import SqliteDatabase, default_migrations_dir
from trading_max.llm.spend import DAILY_CENTS, MONTHLY_CENTS
from trading_max.llm_defaults import (
    OPENAI_COMPLEX_MODEL,
    OPENAI_MIGRATABLE_PROVIDERS,
    is_gpt_6_2_model,
    normalize_openai_model,
    normalize_openai_route,
    normalize_reasoning_for_model,
)

from .assistant_settings import (
    ASSISTANT_CONSENT_REVISION,
    AssistantSettingsError,
    parse_assistant_route,
    resolve_complex_assistant_route,
    validate_assistant_integration,
)
from .llm_routing import (
    PROVIDER_REGISTRY,
    SYNTHESIS_WORKLOADS,
    LLMRoute,
    LLMRouteError,
    parse_route,
)
from .models import (
    AssistantChatConsent,
    AssistantPreferences,
    AssistantPreferencesUpdate,
    AutomationSettingsUpdate,
    IntegrationSummary,
    LLMRoutePolicy,
    LLMRoutePolicyUpdate,
    UserProfile,
    UserProfilePatch,
)

MIGRATIONS = default_migrations_dir()
DEFAULT_ACCOUNT_LABELS = {"A": "Invest", "B": "Stocks ISA", "C": "CFD"}


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(value: datetime | None = None) -> str:
    return (value or _now()).isoformat().replace("+00:00", "Z")


def _parse_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _integration_id(provider: str, profile: str | None = None) -> str:
    return f"{provider}:{profile or 'default'}"


def read_credential_reference(
    connection: sqlite3.Connection, provider: str, profile: str | None = None
) -> str | None:
    row = connection.execute(
        "SELECT credential_ref FROM integration_settings WHERE integration_id = ?",
        (_integration_id(provider, profile),),
    ).fetchone()
    return row[0] if row else None


@dataclass(frozen=True, slots=True)
class AutomationPreferences:
    live_enabled: bool
    performance_enabled: bool
    research_enabled: bool
    revision: int
    updated_at: datetime
    evidence_notices_enabled: bool = False


class ProfileRevisionConflict(ValueError):
    """A profile update was based on an older revision."""


class SettingsRepository:
    """SQLite-backed settings metadata with revision and audit semantics."""

    def __init__(self, data_root: Path) -> None:
        self.database = SqliteDatabase(data_root / "trading_max.db", migrations_dir=MIGRATIONS)
        self._assistant_access = CancellationToken()
        self._background_access = CancellationToken()
        self._dispatch_reader = sqlite3.connect(
            self.database.path.as_uri() + "?mode=ro",
            uri=True,
            timeout=0,
            check_same_thread=False,
            isolation_level=None,
        )
        self._dispatch_lock = threading.Lock()
        self.change_sink: Callable[[SettingsChangeCode], None] | None = None
        self._expire_legacy_chat_confirmations()

    def _expire_legacy_chat_confirmations(self) -> None:
        with self.database.read() as connection:
            stale = connection.execute(
                """SELECT p.revision FROM assistant_preferences p
                   WHERE p.accepted_consent_revision IS NOT NULL AND EXISTS (
                       SELECT 1 FROM settings_audit a WHERE a.action = 'integration.deleted'
                       AND a.integration_id IN (SELECT value FROM json_each(?))
                       AND rtrim(a.created_at, 'Z') > rtrim(p.updated_at, 'Z')
                   )""",
                (json.dumps([_integration_id(name) for name in PROVIDER_REGISTRY]),),
            ).fetchone()
        if stale:
            with self.database.durable_write() as connection:
                row = connection.execute(
                    """UPDATE assistant_preferences SET revision = revision + 1, updated_at = ?
                       WHERE revision = ? RETURNING revision, accepted_consent_revision""",
                    (_iso(), stale["revision"]),
                ).fetchone()
                if row:
                    self._advance_chat_consents(connection, *row)

    def record_change(self, code: SettingsChangeCode) -> None:
        try:
            if self.change_sink is not None:
                self.change_sink(code)
        except Exception:
            logging.getLogger(__name__).warning("Settings change diagnostic unavailable")

    def close(self, *, deadline: float | None = None) -> bool:
        acquired = (
            self._dispatch_lock.acquire()
            if deadline is None
            else self._dispatch_lock.acquire(timeout=max(0.0, deadline - time.monotonic()))
        )
        if not acquired:
            return False
        try:
            self._dispatch_reader.close()
        finally:
            self._dispatch_lock.release()
        return self.database.close(deadline=deadline)

    @staticmethod
    def _profile(row: Any) -> UserProfile:
        return UserProfile(
            assistant_enabled=bool(row["assistant_enabled"]),
            assistant_visible=bool(row["assistant_visible"]),
            profile_id=row["profile_id"],
            display_name=row["display_name"],
            initials=row["initials"],
            avatar_color=row["avatar_color"],
            locale=row["locale"],
            base_currency=row["base_currency"],
            timezone=row["timezone"],
            account_labels=json.loads(row["account_labels_json"]),
            revision=row["revision"],
            updated_at=_parse_datetime(row["updated_at"]) or _now(),
        )

    def get_profile(self) -> UserProfile:
        with self.database.read() as connection:
            return self._read_profile(connection)

    def _read_profile(self, connection: sqlite3.Connection) -> UserProfile:
        row = connection.execute(
            """SELECT p.*, a.enabled AND a.accepted_consent_revision = ? AS assistant_enabled,
                      a.visible AS assistant_visible
               FROM user_profile p LEFT JOIN assistant_preferences a
               ON a.preference_id = p.profile_id WHERE p.profile_id = 'local'""",
            (ASSISTANT_CONSENT_REVISION,),
        ).fetchone()
        if row is None:
            raise RuntimeError("local profile was not initialized")
        return self._profile(row)

    @staticmethod
    def _automation_preferences(row: Any) -> AutomationPreferences:
        return AutomationPreferences(
            live_enabled=bool(row["live_enabled"]),
            performance_enabled=bool(row["performance_enabled"]),
            research_enabled=bool(row["research_enabled"]),
            revision=int(row["revision"]),
            updated_at=_parse_datetime(row["updated_at"]) or _now(),
            evidence_notices_enabled=bool(row["evidence_notices_enabled"]),
        )

    def ensure_automation_preferences(
        self,
        *,
        nightly_enabled: bool,
        intraday_enabled: bool,
        performance_enabled: bool | None = None,
        research_enabled: bool | None = None,
    ) -> AutomationPreferences:
        """Seed runtime toggles from deployment defaults exactly once."""

        with self.database.durable_write() as connection:
            connection.execute(
                """INSERT OR IGNORE INTO automation_preferences (
                       preference_id, nightly_enabled, intraday_enabled,
                       live_enabled, performance_enabled, research_enabled,
                       revision, updated_at
                   ) VALUES ('local', ?, ?, ?, ?, ?, 1, ?)""",
                (
                    int(nightly_enabled),
                    int(intraday_enabled),
                    int(intraday_enabled),
                    int(
                        performance_enabled if performance_enabled is not None else nightly_enabled
                    ),
                    int(research_enabled if research_enabled is not None else nightly_enabled),
                    _iso(),
                ),
            )
        return self.get_automation_preferences()

    def get_automation_preferences(self) -> AutomationPreferences:
        with self.database.read() as connection:
            row = connection.execute(
                "SELECT * FROM automation_preferences WHERE preference_id = 'local'"
            ).fetchone()
        if row is None:
            raise RuntimeError("automation preferences were not initialized")
        return self._automation_preferences(row)

    def update_automation_preferences(
        self,
        request: AutomationSettingsUpdate,
        *,
        actor: str = "local",
    ) -> AutomationPreferences:
        current = self.get_automation_preferences()
        if not any(
            value is not None
            for value in (
                request.live_enabled,
                request.performance_enabled,
                request.research_enabled,
                request.evidence_notices_enabled,
            )
        ):
            raise ValueError("at least one automation setting must be supplied")
        if request.expected_revision is not None and request.expected_revision != current.revision:
            raise ValueError(
                "automation settings revision conflict: "
                f"expected {request.expected_revision}, current {current.revision}"
            )
        revision = current.revision + 1
        updated_at = _iso()
        live_enabled = (
            request.live_enabled if request.live_enabled is not None else current.live_enabled
        )
        performance_enabled = (
            request.performance_enabled
            if request.performance_enabled is not None
            else current.performance_enabled
        )
        research_enabled = (
            request.research_enabled
            if request.research_enabled is not None
            else current.research_enabled
        )
        evidence_notices_enabled = (
            request.evidence_notices_enabled
            if request.evidence_notices_enabled is not None
            else current.evidence_notices_enabled
        )
        with self.database.durable_write() as connection:
            updated = connection.execute(
                """UPDATE automation_preferences
                   SET nightly_enabled = ?, intraday_enabled = ?,
                       live_enabled = ?, performance_enabled = ?, research_enabled = ?,
                       evidence_notices_enabled = ?, revision = ?, updated_at = ?
                   WHERE preference_id = 'local' AND revision = ?""",
                (
                    int(research_enabled),
                    int(live_enabled),
                    int(live_enabled),
                    int(performance_enabled),
                    int(research_enabled),
                    int(evidence_notices_enabled),
                    revision,
                    updated_at,
                    current.revision,
                ),
            )
            if updated.rowcount != 1:
                raise ValueError(
                    "automation settings revision conflict; reload the current settings"
                )
            self._audit(
                connection,
                actor=actor,
                action="automation.updated",
                integration_id=None,
                revision=revision,
                metadata={
                    "live_enabled": live_enabled,
                    "performance_enabled": performance_enabled,
                    "research_enabled": research_enabled,
                    "evidence_notices_enabled": evidence_notices_enabled,
                },
            )
        return self.get_automation_preferences()

    def update_profile(self, patch: UserProfilePatch, *, actor: str = "local") -> UserProfile:
        with self.database.durable_write() as connection:
            current = self._read_profile(connection)
            if patch.expected_revision is not None and patch.expected_revision != current.revision:
                raise ProfileRevisionConflict(
                    "Settings changed in another window. Reload before saving."
                )
            changes = patch.model_dump(
                by_alias=False,
                exclude={"expected_revision"},
                exclude_unset=True,
                exclude_none=True,
            )
            values = current.model_dump(mode="python", by_alias=False)
            values.update(changes)
            if str(values["base_currency"]).upper() != "GBP":
                raise ValueError("only GBP is supported as the base currency")
            values["base_currency"] = str(values["base_currency"]).upper()
            try:
                ZoneInfo(values["timezone"])
            except (KeyError, TypeError, ValueError) as exc:
                raise ValueError("timezone must be a valid IANA timezone") from exc
            updated_at = _iso()
            revision = current.revision + 1
            labels = values["account_labels"] or DEFAULT_ACCOUNT_LABELS
            if set(labels) - set(DEFAULT_ACCOUNT_LABELS):
                raise ValueError("account_labels may only contain A, B, and C")
            if any(
                not isinstance(label, str) or not 1 <= len(label.strip()) <= 80
                for label in labels.values()
            ):
                raise ValueError("account labels must contain 1-80 characters")
            connection.execute(
                """UPDATE user_profile SET display_name = ?, initials = ?, avatar_color = ?,
                   locale = ?, base_currency = ?, timezone = ?, account_labels_json = ?,
                   revision = ?, updated_at = ? WHERE profile_id = 'local'""",
                (
                    values["display_name"].strip(),
                    values["initials"].strip().upper(),
                    values["avatar_color"],
                    values["locale"],
                    values["base_currency"].upper(),
                    values["timezone"],
                    json.dumps(labels, ensure_ascii=False, sort_keys=True),
                    revision,
                    updated_at,
                ),
            )
            self._audit(
                connection,
                actor=actor,
                action="profile.updated",
                integration_id=None,
                revision=revision,
                metadata={"fields": sorted(changes)},
            )
            return self._read_profile(connection)

    @staticmethod
    def _reasoning_target_route(route: str | None, complex_route: str | None) -> str | None:
        if complex_route:
            return complex_route
        if isinstance(route, str):
            provider = route.partition("/")[0]
            if provider in OPENAI_MIGRATABLE_PROVIDERS:
                return f"{provider}/{OPENAI_COMPLEX_MODEL}"
        return route

    @classmethod
    def _normalized_reasoning(
        cls,
        route: str | None,
        complex_route: str | None,
        reasoning: str | None,
        *,
        background_briefs_enabled: bool,
    ) -> str | None:
        target = cls._reasoning_target_route(route, complex_route)
        if target and is_gpt_6_2_model(target):
            return normalize_reasoning_for_model(target, reasoning)
        if background_briefs_enabled and isinstance(route, str) and is_gpt_6_2_model(route):
            return normalize_reasoning_for_model(route, reasoning)
        return reasoning

    @staticmethod
    def _summary(row: Any) -> IntegrationSummary:
        spec = PROVIDER_REGISTRY.get(row["provider"])
        model = (
            normalize_openai_model(row["provider"], row["model"])
            if isinstance(row["model"], str)
            else row["model"]
        )
        has_credential = bool(row["credential_ref"] and row["credential_fingerprint"])
        optional_key = spec is not None and spec.auth_method == "optional_api_key"
        keyless_configured = bool(
            optional_key and model and row["base_url"] and row["last_test_status"] == "succeeded"
        )
        assistant_models = []
        if spec is not None and spec.freeform_models and row["last_test_status"] == "succeeded":
            assistant_models = json.loads(row["assistant_models_json"] or "[]")
            if model:
                assistant_models.insert(0, model)
        return IntegrationSummary(
            integration_id=row["integration_id"],
            assistant_models=assistant_models,
            provider=row["provider"],
            profile=row["profile"],
            enabled=bool(row["enabled"]),
            configured=has_credential or keyless_configured,
            model=model,
            base_url=row["base_url"],
            credential_fingerprint=row["credential_fingerprint"],
            needs_secret=not optional_key and not has_credential,
            last_test_at=_parse_datetime(row["last_test_at"]),
            last_test_status=row["last_test_status"] or "untested",
            last_error_code=row["last_error_code"],
            revision=row["revision"],
            updated_at=_parse_datetime(row["updated_at"]) or _now(),
        )

    def list_integrations(self) -> list[IntegrationSummary]:
        with self.database.read() as connection:
            rows = connection.execute(
                "SELECT * FROM integration_settings ORDER BY provider, profile"
            ).fetchall()
        return [self._summary(row) for row in rows]

    def state_instance_id(self) -> str:
        with self.database.read() as connection:
            row = connection.execute(
                "SELECT instance_id FROM state_instance WHERE singleton = 1"
            ).fetchone()
        if row is None or not isinstance(row["instance_id"], str) or not row["instance_id"]:
            raise RuntimeError("state instance identity was not initialized")
        return row["instance_id"]

    def has_broker_settings_history(self) -> bool:
        with self.database.read() as connection:
            row = connection.execute(
                "SELECT 1 FROM settings_audit WHERE integration_id LIKE 'trading212:%' LIMIT 1"
            ).fetchone()
        return row is not None

    def get_integration(
        self, provider: str, profile: str | None = None
    ) -> IntegrationSummary | None:
        integration_id = _integration_id(provider, profile)
        with self.database.read() as connection:
            row = connection.execute(
                "SELECT * FROM integration_settings WHERE integration_id = ?",
                (integration_id,),
            ).fetchone()
        return self._summary(row) if row is not None else None

    @staticmethod
    def _assistant_row(connection: sqlite3.Connection) -> sqlite3.Row:
        return connection.execute(
            """SELECT p.*, (
                   SELECT json_group_object(i.provider, c.destination)
                   FROM assistant_chat_consents c JOIN integration_settings i USING (integration_id)
                   WHERE c.preferences_revision = p.revision AND c.integration_revision = i.revision
               ) AS chat_destinations, (
                   SELECT created_at FROM settings_audit
                   WHERE action = 'integration.deleted'
                     AND integration_id = substr(p.route, 1, instr(p.route, '/') - 1) || ':default'
                   ORDER BY audit_id DESC LIMIT 1
               ) AS connection_deleted_at
               FROM assistant_preferences p WHERE preference_id = 'local'"""
        ).fetchone()

    @classmethod
    def _assistant_preferences(cls, row: Any) -> AssistantPreferences:
        row = dict(row)
        accepted_at = _parse_datetime(row["accepted_at"])
        deleted_at = _parse_datetime(row.get("connection_deleted_at"))
        if accepted_at and deleted_at and deleted_at >= accepted_at:
            row.update(
                enabled=0,
                accepted_destination=None,
                accepted_consent_revision=None,
                chat_destinations="{}",
            )
            accepted_at = None
        route = (
            normalize_openai_route(row["route"]) if isinstance(row["route"], str) else row["route"]
        )
        complex_route = (
            normalize_openai_route(row["complex_route"])
            if isinstance(row["complex_route"], str)
            else row["complex_route"]
        )
        background_briefs_enabled = bool(row["background_briefs_enabled"])
        reasoning = cls._normalized_reasoning(
            route,
            complex_route,
            row["reasoning"],
            background_briefs_enabled=background_briefs_enabled,
        )
        return AssistantPreferences(
            enabled=bool(row["enabled"]),
            visible=bool(row["visible"]),
            route=route,
            complex_route=complex_route,
            reasoning=reasoning,
            background_briefs_enabled=background_briefs_enabled,
            share_valuation_assumptions=bool(row["share_valuation_assumptions"]),
            accepted_consent_revision=row["accepted_consent_revision"],
            accepted_at=accepted_at,
            accepted_destination=row["accepted_destination"],
            chat_destinations=json.loads(row.get("chat_destinations", "{}")),
            revision=int(row["revision"]),
            updated_at=_parse_datetime(row["updated_at"]) or _now(),
        )

    def get_assistant_preferences(self) -> AssistantPreferences:
        with self.database.read() as connection:
            row = self._assistant_row(connection)
        return self._assistant_preferences(row)

    def assistant_connection_snapshot(
        self,
        *,
        background: bool = False,
    ) -> tuple[AssistantPreferences, IntegrationSummary | None, CancellationToken]:
        with self.database.transaction():
            current = self.get_assistant_preferences()
            provider = (current.route or "").partition("/")[0]
            integration = self.get_integration(provider) if provider else None
            return (
                current,
                integration,
                self._background_access if background else self._assistant_access,
            )

    def assistant_dispatch_state(
        self, integration_id: str
    ) -> tuple[int, int | None, int, int | None, int]:
        with self._dispatch_lock:
            return self._dispatch_reader.execute(
                """SELECT p.enabled, p.accepted_consent_revision, p.revision, i.revision,
                          p.background_briefs_enabled AND p.visible
                   FROM assistant_preferences p LEFT JOIN integration_settings i ON i.integration_id = ?
                       AND (p.route LIKE i.provider || '/%' OR EXISTS (
                           SELECT 1 FROM assistant_chat_consents c WHERE c.integration_id = i.integration_id
                           AND c.preferences_revision = p.revision AND c.integration_revision = i.revision
                       ))
                   WHERE p.preference_id = 'local'""",
                (integration_id,),
            ).fetchone()

    def _cancel_background_access(self) -> None:
        previous, self._background_access = self._background_access, CancellationToken()
        previous.cancel()

    def _cancel_assistant_access(self) -> None:
        self._cancel_background_access()
        previous, self._assistant_access = self._assistant_access, CancellationToken()
        previous.cancel()

    @staticmethod
    def _advance_chat_consents(connection: sqlite3.Connection, revision: int, consent: int | None):
        if consent != ASSISTANT_CONSENT_REVISION:
            connection.execute("DELETE FROM assistant_chat_consents")
            return
        connection.execute(
            "UPDATE assistant_chat_consents SET preferences_revision = ? WHERE preferences_revision = ?",
            (revision, revision - 1),
        )

    def _assistant_integration_changed(
        self, connection: sqlite3.Connection, provider: str, *, invalidate_pending: bool = False
    ) -> None:
        if provider not in PROVIDER_REGISTRY:
            return
        revoked = connection.execute(
            "DELETE FROM assistant_chat_consents WHERE integration_id = ?",
            (_integration_id(provider),),
        ).rowcount
        row = connection.execute(
            """UPDATE assistant_preferences SET revision = revision + 1, updated_at = ?
               WHERE route LIKE ? OR ? RETURNING revision, accepted_consent_revision""",
            (_iso(), provider + "/%", invalidate_pending or revoked),
        ).fetchone()
        if row:
            self._advance_chat_consents(connection, *row)
            self._cancel_assistant_access()

    def _save_chat_consent(
        self,
        connection: sqlite3.Connection,
        current: AssistantPreferences,
        change: AssistantChatConsent,
    ) -> None:
        route = parse_assistant_route(change.route)
        if route.provider == (current.route or "").partition("/")[0]:
            raise AssistantSettingsError(
                "provider_route_invalid", "use the default provider settings"
            )
        if change.accepted_consent_revision is None:
            if current.chat_destinations.get(route.provider) != change.expected_destination:
                raise AssistantSettingsError(
                    "assistant_preferences_conflict", "review the current destination"
                )
            connection.execute(
                "DELETE FROM assistant_chat_consents WHERE integration_id = ?",
                (_integration_id(route.provider),),
            )
            return
        if (
            current.accepted_consent_revision != ASSISTANT_CONSENT_REVISION
            or change.accepted_consent_revision != ASSISTANT_CONSENT_REVISION
        ):
            raise AssistantSettingsError(
                "assistant_consent_required", "review the current disclosure"
            )
        integration, destination = validate_assistant_integration(
            route, self.get_integration(route.provider), restrict_to_eligible=True
        )
        if destination != change.expected_destination:
            raise AssistantSettingsError(
                "assistant_preferences_conflict", "review the current destination"
            )
        connection.execute(
            """INSERT OR REPLACE INTO assistant_chat_consents
               (integration_id, destination, integration_revision, preferences_revision)
               VALUES (?, ?, ?, ?)""",
            (integration.integration_id, destination, integration.revision, current.revision),
        )

    def save_assistant_preferences(
        self,
        update: AssistantPreferencesUpdate,
        *,
        actor: str = "local",
    ) -> AssistantPreferences:
        with self.database.durable_write() as connection:
            raw_row = self._assistant_row(connection)
            previous = self._assistant_preferences(raw_row)
            if (
                update.expected_revision is not None
                and update.expected_revision != previous.revision
            ):
                raise AssistantSettingsError(
                    "assistant_preferences_conflict", "reload the current assistant preferences"
                )
            changes = update.model_dump(by_alias=False, exclude_unset=True)
            enabled = previous.enabled if update.enabled is None else update.enabled
            visible = previous.visible if update.visible is None else update.visible
            visibility_only = "visible" in changes and changes.keys() <= {
                "visible",
                "expected_revision",
            }
            if update.chat_consent is not None:
                if update.expected_revision is None or changes.keys() != {
                    "chat_consent",
                    "expected_revision",
                }:
                    raise AssistantSettingsError(
                        "assistant_preferences_conflict", "review this connection separately"
                    )
                self._save_chat_consent(connection, previous, update.chat_consent)
            elif visibility_only and visible == previous.visible:
                return previous
            if update.chat_consent is not None or visibility_only:
                return self._commit_assistant_preferences(
                    connection,
                    actor=actor,
                    enabled=previous.enabled,
                    visible=visible,
                    persisted_route_id=raw_row["route"],
                    persisted_complex_route_id=raw_row["complex_route"],
                    persisted_reasoning=raw_row["reasoning"],
                    background=previous.background_briefs_enabled,
                    assumptions=previous.share_valuation_assumptions,
                    consent=previous.accepted_consent_revision,
                    accepted_destination=previous.accepted_destination,
                    accepted_at_iso=raw_row["accepted_at"] if previous.accepted_at else None,
                    updated_at_iso=_iso(),
                    revision=previous.revision + 1,
                    access_changed=update.chat_consent is not None,
                )
            route_explicit = "route" in changes
            complex_route_explicit = "complex_route" in changes
            reasoning_explicit = "reasoning" in changes

            persisted_route_id = changes["route"] if route_explicit else raw_row["route"]
            if route_explicit and persisted_route_id is not None:
                persisted_route_id = parse_assistant_route(persisted_route_id).route_id
            effective_route_id = (
                normalize_openai_route(persisted_route_id)
                if isinstance(persisted_route_id, str)
                else persisted_route_id
            )

            persisted_reasoning = (
                changes["reasoning"] if reasoning_explicit else raw_row["reasoning"]
            )
            background = (
                previous.background_briefs_enabled
                if update.background_briefs_enabled is None
                else update.background_briefs_enabled
            )
            assumptions = (
                previous.share_valuation_assumptions
                if update.share_valuation_assumptions is None
                else update.share_valuation_assumptions
            )
            provider_changed = (effective_route_id or "").partition("/")[0] != (
                previous.route or ""
            ).partition("/")[0]
            if complex_route_explicit:
                persisted_complex_route_id = changes["complex_route"]
            elif provider_changed:
                persisted_complex_route_id = None
            else:
                persisted_complex_route_id = raw_row["complex_route"]
            effective_complex_route_id = (
                normalize_openai_route(persisted_complex_route_id)
                if isinstance(persisted_complex_route_id, str)
                else persisted_complex_route_id
            )
            consent = changes.get("accepted_consent_revision", previous.accepted_consent_revision)
            consent_updated = "accepted_consent_revision" in changes
            if consent_updated and consent not in (None, ASSISTANT_CONSENT_REVISION):
                raise AssistantSettingsError(
                    "assistant_consent_required", "accept the current assistant consent revision"
                )
            if consent_updated and consent is None and update.enabled is None:
                enabled = False
            if provider_changed and not consent_updated:
                consent = None
            if enabled and consent != ASSISTANT_CONSENT_REVISION:
                raise AssistantSettingsError(
                    "assistant_consent_required", "accept the current assistant consent revision"
                )
            granting_consent = consent_updated and consent is not None
            accepted_destination = previous.accepted_destination if consent is not None else None
            if (
                enabled
                or granting_consent
                or effective_complex_route_id is not None
                or (effective_route_id is not None and route_explicit)
            ):
                route = parse_assistant_route(effective_route_id)
                effective_route_id = route.route_id
                complex_route = resolve_complex_assistant_route(route, effective_complex_route_id)
                if effective_complex_route_id is not None:
                    effective_complex_route_id = complex_route.route_id
                    if complex_route_explicit:
                        persisted_complex_route_id = complex_route.route_id
                spec = PROVIDER_REGISTRY[route.provider]
                destination = spec.base_url
                requires_connection = enabled or (granting_consent and spec.local)
                selecting_complex = (
                    spec.freeform_models
                    and effective_complex_route_id is not None
                    and complex_route_explicit
                )
                integration = (
                    self.get_integration(route.provider)
                    if requires_connection or selecting_complex
                    else None
                )
                if requires_connection:
                    available_route = (
                        complex_route
                        if effective_route_id == previous.route
                        and integration is not None
                        and route.model not in integration.assistant_models
                        and complex_route.model in integration.assistant_models
                        else route
                    )
                    _, destination = validate_assistant_integration(available_route, integration)
                if selecting_complex:
                    validate_assistant_integration(complex_route, integration)
                if granting_consent:
                    if (spec.local or update.expected_consent_destination is not None) and (
                        update.expected_consent_destination != destination
                    ):
                        raise AssistantSettingsError(
                            "assistant_preferences_conflict",
                            "review the current assistant destination",
                        )
                    accepted_destination = destination
                if enabled and accepted_destination != destination:
                    raise AssistantSettingsError(
                        "assistant_consent_required", "accept the current assistant destination"
                    )
            effective_reasoning = self._normalized_reasoning(
                effective_route_id,
                effective_complex_route_id,
                persisted_reasoning,
                background_briefs_enabled=background,
            )
            if reasoning_explicit:
                persisted_reasoning = effective_reasoning
            access_changed = (
                enabled,
                effective_route_id,
                effective_complex_route_id,
                effective_reasoning,
                assumptions,
                consent,
                accepted_destination,
            ) != (
                previous.enabled,
                previous.route,
                previous.complex_route,
                previous.reasoning,
                previous.share_valuation_assumptions,
                previous.accepted_consent_revision,
                previous.accepted_destination,
            )
            raw_persisted = (
                bool(raw_row["enabled"]),
                raw_row["route"],
                raw_row["complex_route"],
                raw_row["reasoning"],
                bool(raw_row["share_valuation_assumptions"]),
                raw_row["accepted_consent_revision"],
                raw_row["accepted_destination"],
                bool(raw_row["background_briefs_enabled"]),
                bool(raw_row["visible"]),
            )
            new_persisted = (
                enabled,
                persisted_route_id,
                persisted_complex_route_id,
                persisted_reasoning,
                assumptions,
                consent,
                accepted_destination,
                background,
                visible,
            )
            if (
                not access_changed
                and background == previous.background_briefs_enabled
                and visible == previous.visible
                and raw_persisted == new_persisted
            ):
                return previous
            now = _now()
            accepted_at = (
                None
                if consent is None
                else previous.accepted_at
                if consent == previous.accepted_consent_revision
                and accepted_destination == previous.accepted_destination
                and not provider_changed
                else now
            )
            revision = previous.revision + 1
            if provider_changed and previous.chat_destinations:
                connection.execute("DELETE FROM assistant_chat_consents")
            saved = self._commit_assistant_preferences(
                connection,
                actor=actor,
                enabled=enabled,
                visible=visible,
                persisted_route_id=persisted_route_id,
                persisted_complex_route_id=persisted_complex_route_id,
                persisted_reasoning=persisted_reasoning,
                background=background,
                assumptions=assumptions,
                consent=consent,
                accepted_destination=accepted_destination,
                accepted_at_iso=_iso(accepted_at) if accepted_at is not None else None,
                updated_at_iso=_iso(now),
                revision=revision,
                access_changed=access_changed,
            )

        if (saved.route, saved.complex_route) != (previous.route, previous.complex_route):
            self.record_change("model_route_changed")
        return saved

    def _commit_assistant_preferences(
        self,
        connection: sqlite3.Connection,
        *,
        actor: str,
        enabled: bool,
        visible: bool,
        persisted_route_id: str | None,
        persisted_complex_route_id: str | None,
        persisted_reasoning: str | None,
        background: bool,
        assumptions: bool,
        consent: int | None,
        accepted_destination: str | None,
        accepted_at_iso: str | None,
        updated_at_iso: str,
        revision: int,
        access_changed: bool,
    ) -> AssistantPreferences:
        connection.execute(
            """UPDATE assistant_preferences SET enabled = ?, visible = ?, route = ?, complex_route = ?, reasoning = ?,
               background_briefs_enabled = ?, share_valuation_assumptions = ?,
               accepted_consent_revision = ?, accepted_destination = ?, accepted_at = ?, revision = ?, updated_at = ?
               WHERE preference_id = 'local'""",
            (
                int(enabled),
                int(visible),
                persisted_route_id,
                persisted_complex_route_id,
                persisted_reasoning,
                int(background),
                int(assumptions),
                consent,
                accepted_destination,
                accepted_at_iso,
                revision,
                updated_at_iso,
            ),
        )
        self._advance_chat_consents(connection, revision, consent)
        self._audit(
            connection,
            actor=actor,
            action="assistant_preferences.updated",
            integration_id=None,
            revision=revision,
            metadata={
                "enabled": enabled,
                "visible": visible,
                "accepted_consent_revision": consent,
            },
        )
        if access_changed:
            self._cancel_assistant_access()
        else:
            self._cancel_background_access()
        return self.get_assistant_preferences()

    def register_assistant_model(
        self,
        route: LLMRoute,
        *,
        preferences_revision: int,
        provider_revision: int,
        actor: str = "local",
    ) -> AssistantPreferences:
        """Record a successful tool test against the exact connection it used."""
        with self.database.durable_write() as connection:
            current = self.get_assistant_preferences()
            integration = self.get_integration(route.provider)
            if (
                current.revision != preferences_revision
                or integration is None
                or integration.revision != provider_revision
            ):
                raise AssistantSettingsError(
                    "assistant_settings_changed", "review the current assistant connection"
                )
            if route.model in integration.assistant_models:
                return current
            current_models = [
                model for model in integration.assistant_models if model != integration.model
            ]
            revision = integration.revision + 1
            connection.execute(
                """UPDATE integration_settings SET assistant_models_json = ?, revision = ?, updated_at = ?
                   WHERE integration_id = ?""",
                (
                    json.dumps([*current_models, route.model]),
                    revision,
                    _iso(),
                    integration.integration_id,
                ),
            )
            self._assistant_integration_changed(connection, route.provider)
            self._audit(
                connection,
                actor=actor,
                action="integration.assistant_model_registered",
                integration_id=integration.integration_id,
                revision=revision,
                metadata={},
            )
            return self.get_assistant_preferences()

    def get_route_policy(self) -> LLMRoutePolicy:
        with self.database.read() as connection:
            row = connection.execute(
                "SELECT * FROM llm_route_policy WHERE policy_id = 'active'"
            ).fetchone()
        if row is None:  # pragma: no cover
            raise RuntimeError("active LLM route policy was not initialized")
        try:
            overrides = json.loads(row["overrides_json"])
        except json.JSONDecodeError as exc:  # pragma: no cover
            raise RuntimeError("active LLM route policy is corrupted") from exc
        if not isinstance(overrides, dict) or any(
            not isinstance(key, str) or not isinstance(value, str)
            for key, value in overrides.items()
        ):
            raise RuntimeError("active LLM route policy has invalid overrides")
        return LLMRoutePolicy(
            daily_limit_cents=DAILY_CENTS
            if row["daily_limit_cents"] is None
            else row["daily_limit_cents"],
            monthly_limit_cents=MONTHLY_CENTS
            if row["monthly_limit_cents"] is None
            else row["monthly_limit_cents"],
            default_route=normalize_openai_route(row["default_route"]),
            overrides={key: normalize_openai_route(value) for key, value in overrides.items()},
            revision=row["revision"],
            updated_at=_parse_datetime(row["updated_at"]) or _now(),
        )

    def get_runtime_route(self, workload: str | None = None) -> LLMRoute:
        policy = self.get_route_policy()
        value = policy.overrides.get(workload or "", policy.default_route)
        try:
            if workload is not None and workload not in SYNTHESIS_WORKLOADS:
                raise LLMRouteError("not a synthesis workload")
            return parse_route(value, workload=workload or "portfolio")
        except LLMRouteError as exc:
            raise RuntimeError(f"invalid persisted LLM route policy: {exc}") from exc

    def save_route_policy(
        self,
        request: LLMRoutePolicyUpdate,
        *,
        actor: str = "local",
    ) -> LLMRoutePolicy:
        try:
            default_route = parse_route(request.default_route, workload="portfolio").route_id
            invalid_workloads = set(request.overrides) - set(SYNTHESIS_WORKLOADS)
            if invalid_workloads:
                raise LLMRouteError(
                    f"unknown LLM workloads: {', '.join(sorted(invalid_workloads))}"
                )
            overrides = {}
            for workload, route in request.overrides.items():
                if route.strip():
                    overrides[workload] = parse_route(route, workload=workload).route_id
        except LLMRouteError as exc:
            raise ValueError(str(exc)) from exc

        current = self.get_route_policy()
        if request.expected_revision is not None and request.expected_revision != current.revision:
            raise ValueError(
                f"LLM route policy revision conflict: expected {request.expected_revision}, "
                f"current {current.revision}"
            )
        daily = (
            current.daily_limit_cents
            if request.daily_limit_cents is None
            else request.daily_limit_cents
        )
        monthly = (
            current.monthly_limit_cents
            if request.monthly_limit_cents is None
            else request.monthly_limit_cents
        )
        revision = current.revision + 1
        now = _now()
        with self.database.durable_write() as connection:
            updated = connection.execute(
                """UPDATE llm_route_policy
                   SET default_route = ?, overrides_json = ?, revision = ?, updated_at = ?,
                       daily_limit_cents = ?,
                       monthly_limit_cents = ?
                   WHERE policy_id = 'active' AND revision = ?""",
                (
                    default_route,
                    json.dumps(overrides, ensure_ascii=False, sort_keys=True),
                    revision,
                    _iso(now),
                    daily,
                    monthly,
                    current.revision,
                ),
            )
            if updated.rowcount != 1:
                raise ValueError("LLM route policy revision conflict; reload the current policy")
            self._audit(
                connection,
                actor=actor,
                action="llm_route_policy.updated",
                integration_id=None,
                revision=revision,
                metadata={
                    "default_route": default_route,
                    "override_workloads": sorted(overrides),
                },
            )
        if (default_route, overrides) != (current.default_route, current.overrides):
            self.record_change("model_route_changed")
        return LLMRoutePolicy(
            default_route=default_route,
            overrides=overrides,
            daily_limit_cents=daily,
            monthly_limit_cents=monthly,
            revision=revision,
            updated_at=now,
        )

    def get_runtime_llm(self) -> dict[str, str | None]:
        """Return legacy runtime metadata for callers not yet route-aware."""

        route = self.get_runtime_route()
        row = self.get_integration(route.provider)
        if row is not None and row.enabled and row.configured:
            return {
                "provider": route.provider,
                "model": row.model or route.model,
                "base_url": row.base_url,
            }
        return {"provider": "fake", "model": "trading-max-fake-v1", "base_url": None}

    def credential_reference(self, provider: str, profile: str | None = None) -> str:
        return _integration_id(provider, profile)

    def selected_credential_reference(
        self, provider: str, profile: str | None = None
    ) -> str | None:
        with self.database.read() as connection:
            return read_credential_reference(connection, provider, profile)

    def save_integration(
        self,
        *,
        provider: str,
        profile: str | None,
        enabled: bool,
        model: str | None,
        base_url: str | None,
        credential_fingerprint: str | None,
        test_status: str,
        error_code: str | None = None,
        actor: str = "local",
        use_as_default: bool = False,
        stop: threading.Event | None = None,
        credential_ref: str | None = None,
        publish: AbstractContextManager[None] | None = None,
    ) -> IntegrationSummary:
        route = (
            parse_route(f"{provider}/{model}", workload="portfolio").route_id
            if use_as_default
            else None
        )
        if route and not enabled:
            raise ValueError("the default provider must be enabled")
        integration_id = _integration_id(provider, profile)
        now = _iso()
        tested_at = now if test_status != "untested" else None
        with ExitStack() as completion, self.database.durable_write(stop=stop) as connection:
            if publish is not None:
                completion.enter_context(publish)
            previous = connection.execute(
                "SELECT * FROM integration_settings WHERE integration_id = ?",
                (integration_id,),
            ).fetchone()
            revision = int(previous["revision"]) + 1 if previous else 1
            spec = PROVIDER_REGISTRY.get(provider)
            same_connection = (
                previous is not None
                and previous["base_url"] == base_url
                and previous["credential_ref"] == (credential_ref or integration_id)
                and previous["credential_fingerprint"] == credential_fingerprint
            )
            previous_models = None
            if (
                spec is not None
                and spec.freeform_models
                and model
                and test_status == "succeeded"
                and same_connection
                and previous["last_test_status"] == "succeeded"
            ):
                previous_models = json.dumps(
                    [saved for saved in self._summary(previous).assistant_models if saved != model]
                )
            connection.execute(
                """INSERT INTO integration_settings (
                    integration_id, provider, profile, enabled, model, base_url,
                    credential_ref, credential_fingerprint, last_test_at,
                    last_test_status, last_error_code, revision, updated_at, assistant_models_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(integration_id) DO UPDATE SET
                    enabled=excluded.enabled, model=excluded.model, base_url=excluded.base_url,
                    credential_ref=excluded.credential_ref,
                    credential_fingerprint=excluded.credential_fingerprint,
                    last_test_at=excluded.last_test_at, last_test_status=excluded.last_test_status,
                    last_error_code=excluded.last_error_code, revision=excluded.revision,
                    updated_at=excluded.updated_at, assistant_models_json=excluded.assistant_models_json""",
                (
                    integration_id,
                    provider,
                    profile,
                    int(enabled),
                    model,
                    base_url,
                    credential_ref or integration_id,
                    credential_fingerprint,
                    tested_at,
                    test_status,
                    error_code,
                    revision,
                    now,
                    previous_models,
                ),
            )
            recreated = (
                previous is None
                and spec is not None
                and connection.execute(
                    "SELECT 1 FROM settings_audit WHERE integration_id = ? AND action = 'integration.deleted' LIMIT 1",
                    (integration_id,),
                ).fetchone()
                is not None
            )
            if spec is not None and (spec.local or recreated):
                connection.execute(
                    """UPDATE assistant_preferences SET enabled = 0, accepted_consent_revision = NULL,
                       accepted_destination = NULL, accepted_at = NULL
                       WHERE route LIKE ? AND accepted_consent_revision IS NOT NULL
                       AND (accepted_destination IS NOT ? OR ?)""",
                    (provider + "/%", base_url or spec.base_url, recreated),
                )
            self._assistant_integration_changed(
                connection,
                provider,
                invalidate_pending=recreated or (previous is not None and not same_connection),
            )
            self._audit(
                connection,
                actor=actor,
                action=f"integration.{test_status}",
                integration_id=integration_id,
                revision=revision,
                metadata={"provider": provider, "profile": profile, "enabled": enabled},
            )
            if route:
                policy = connection.execute(
                    "SELECT revision, default_route FROM llm_route_policy WHERE policy_id = 'active'"
                ).fetchone()
                connection.execute(
                    """UPDATE llm_route_policy SET default_route = ?,
                       revision = revision + 1, updated_at = ? WHERE policy_id = 'active'""",
                    (route, now),
                )
                self._audit(
                    connection,
                    actor=actor,
                    action="llm_route_policy.updated",
                    integration_id=integration_id,
                    revision=policy["revision"] + 1,
                    metadata={"default_route": route},
                )
            result = self.get_integration(provider, profile)
            if result is None:  # pragma: no cover
                raise RuntimeError("integration metadata was not persisted")
        prior = previous["credential_fingerprint"] if previous else None
        if provider == "openai-codex":
            self.record_change("chatgpt_login_succeeded")
        elif credential_fingerprint != prior:
            if not credential_fingerprint:
                self.record_change("model_disconnected")
            elif spec is None:
                self.record_change("broker_replaced" if prior else "broker_connected")
            else:
                self.record_change("model_replaced" if prior else "model_connected")
        if route and route != policy["default_route"]:
            self.record_change("model_route_changed")
        return result

    def set_integration_enabled(
        self, provider: str, enabled: bool, *, actor: str = "local"
    ) -> IntegrationSummary:
        integration_id = _integration_id(provider)
        with self.database.durable_write() as connection:
            connection.execute(
                "UPDATE integration_settings SET enabled = ?, revision = revision + 1, updated_at = ? WHERE integration_id = ?",
                (int(enabled), _iso(), integration_id),
            )
            row = connection.execute(
                "SELECT revision FROM integration_settings WHERE integration_id = ?",
                (integration_id,),
            ).fetchone()
            if row is None:
                raise ValueError("integration is not configured")
            self._assistant_integration_changed(connection, provider)
            self._audit(
                connection,
                actor=actor,
                action="integration.enabled",
                integration_id=integration_id,
                revision=row["revision"],
                metadata={"provider": provider, "enabled": enabled},
            )
        result = self.get_integration(provider)
        if result is None:  # pragma: no cover
            raise RuntimeError("integration metadata was not persisted")
        return result

    def remove_integration(
        self,
        *,
        provider: str,
        profile: str | None,
        actor: str = "local",
    ) -> None:
        integration_id = _integration_id(provider, profile)
        with self.database.durable_write() as connection:
            row = connection.execute(
                "SELECT revision, credential_fingerprint FROM integration_settings WHERE integration_id = ?",
                (integration_id,),
            ).fetchone()
            revision = int(row["revision"]) + 1 if row else 1
            connection.execute(
                """UPDATE assistant_preferences SET enabled = 0, accepted_consent_revision = NULL,
                   accepted_destination = NULL, accepted_at = NULL WHERE route LIKE ?""",
                (provider + "/%",),
            )
            connection.execute(
                "DELETE FROM integration_settings WHERE integration_id = ?",
                (integration_id,),
            )
            self._audit(
                connection,
                actor=actor,
                action="integration.deleted",
                integration_id=integration_id,
                revision=revision,
                metadata={"provider": provider, "profile": profile},
            )
            self._assistant_integration_changed(connection, provider, invalidate_pending=True)

        if row and row["credential_fingerprint"]:
            if provider == "openai-codex":
                self.record_change("chatgpt_logged_out")
            elif provider in PROVIDER_REGISTRY:
                self.record_change("model_disconnected")
            else:
                self.record_change("broker_disconnected")

    @staticmethod
    def _audit(
        connection: Any,
        *,
        actor: str,
        action: str,
        integration_id: str | None,
        revision: int,
        metadata: dict[str, Any],
    ) -> None:
        connection.execute(
            """INSERT INTO settings_audit
               (created_at, actor, action, integration_id, revision, metadata_json)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (_iso(), actor, action, integration_id, revision, json.dumps(metadata, sort_keys=True)),
        )


__all__ = ["AutomationPreferences", "SettingsRepository"]
