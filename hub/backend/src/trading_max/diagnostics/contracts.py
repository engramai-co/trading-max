"""Versioned contracts for Hub diagnostic issues and the read-only admin API."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Annotated, Literal

from pydantic import Field, model_validator

from trading_max.domain.contracts import DomainModel
from trading_max.infrastructure.job_queue import base_worker_id

DIAGNOSTICS_SCHEMA_VERSION: Literal[1] = 1
RESOLVED_ISSUE_RETENTION_DAYS = 90
MAX_DIAGNOSTIC_CURSOR_LENGTH = 256
DIAGNOSTIC_SUBJECT_PATTERN = r"^[a-z0-9]+:[a-z0-9_.-]+$"
DIAGNOSTIC_EVENT_ID_PATTERN = r"^evt_[0-9a-f]{24}$"
DIAGNOSTIC_CURSOR_PATTERN = r"^v1\.[0-9a-f]{32}\.(?:0|[1-9][0-9]{0,18})$"
DIAGNOSTIC_PAGE_CURSOR_PATTERN = r"^v1\.[0-9a-f]{32}\.(?:c\.)?(?:0|[1-9][0-9]{0,18})$"
_PAGE_CURSOR_RE = re.compile(
    r"^v1\.(?P<epoch>[0-9a-f]{32})\.(?P<catchup>c\.)?(?P<seq>0|[1-9][0-9]{0,18})$"
)
_SUBJECT_RE = re.compile(DIAGNOSTIC_SUBJECT_PATTERN)

DiagnosticIssueCode = Literal[
    "data_source_stale",
    "data_source_partial",
    "worker_stalled",
    "account_refresh_failed",
    "disk_space_low",
    "backup_overdue",
    "assistant_turn_failed",
    "model_spend_limit",
    "assistant_tool_partial_failure",
    "assistant_turn_recovered",
    "service_restart_loop",
    "diagnostics_rule_failed",
    "diagnostics_store_unavailable",
    "diagnostics_round_timeout",
    "diagnostics_monitoring_gap",
]

SettingsChangeCode = Literal[
    "broker_connected",
    "broker_replaced",
    "broker_disconnected",
    "model_connected",
    "model_replaced",
    "model_disconnected",
    "model_route_changed",
    "chatgpt_login_started",
    "chatgpt_login_succeeded",
    "chatgpt_logged_out",
    "device_enrolled",
    "device_revoked",
]


class SettingsChange(DomainModel):
    code: SettingsChangeCode
    at: datetime


DiagnosticImpact = Literal["outage", "degraded", "minor"]
DiagnosticIssueStatus = Literal["active", "resolved", "merged"]
DiagnosticEvaluationStatus = Literal["never", "ok", "degraded"]
RuntimeSafetyStatus = Literal["ok", "degraded", "unknown"]

AdminErrorCode = Literal[
    "admin_auth_required",
    "admin_credential_invalid",
    "admin_credential_revoked",
    "admin_browser_access_forbidden",
    "admin_method_not_allowed",
    "invalid_cursor",
    "cursor_expired",
    "diagnostics_unavailable",
]

PINNED_ISSUE_CODES: frozenset[str] = frozenset({"backup_overdue"})
IMPACT_RANK: dict[str, int] = {"outage": 0, "degraded": 1, "minor": 2}


class CursorInvalidError(ValueError):
    """Raised when a supplied admin issue cursor is syntactically invalid."""


class CursorExpiredError(ValueError):
    """Raised when a supplied admin issue cursor no longer matches retained history."""


class ActiveAdminCredentialExistsError(ValueError):
    """Raised when issuing an admin credential while another credential is still active."""


class DiagnosticsUnavailableError(RuntimeError):
    """Raised when the independent diagnostics database cannot be opened or queried."""


def encode_cursor(epoch: str, seq: int, *, catchup: bool = False) -> str:
    if not re.fullmatch(r"[0-9a-f]{32}", epoch) or seq < 0:
        raise ValueError("invalid cursor components")
    if catchup:
        return f"v1.{epoch}.c.{seq}"
    return f"v1.{epoch}.{seq}"


def decode_page_cursor(raw: str) -> tuple[str, int, bool]:
    if len(raw) > MAX_DIAGNOSTIC_CURSOR_LENGTH:
        raise CursorInvalidError("cursor exceeds maximum length")
    match = _PAGE_CURSOR_RE.fullmatch(raw)
    if match is None:
        raise CursorInvalidError("malformed cursor")
    return match.group("epoch"), int(match.group("seq")), bool(match.group("catchup"))


def decode_cursor(raw: str) -> tuple[str, int]:
    epoch, seq, is_catchup = decode_page_cursor(raw)
    if is_catchup:
        raise CursorInvalidError("catchup cursor is not an incremental watermark")
    return epoch, seq


def validate_subject(subject: str) -> str:
    if not _SUBJECT_RE.fullmatch(subject) or len(subject) > 128:
        raise ValueError(f"invalid diagnostic subject: {subject!r}")
    return subject


def issue_dedup_key(issue_code: DiagnosticIssueCode | SettingsChangeCode, subject: str) -> str:
    return f"{issue_code}:{validate_subject(subject)}"


def worker_start_instance_key(
    *,
    worker_id: str | None = None,
    pid: int | None = None,
    started_at: datetime | None = None,
) -> str:
    """Build a per-launch worker instance key including start time so PID reuse stays distinct."""

    raw_worker_id = (worker_id or "").strip()
    clean_worker_id = base_worker_id(raw_worker_id) if raw_worker_id else "unknown"
    parts = [f"worker:{clean_worker_id}"]
    if pid is not None:
        parts.append(f"pid:{pid}")
    if started_at is not None:
        utc = (
            started_at.replace(tzinfo=UTC)
            if started_at.utcoffset() is None
            else started_at.astimezone(UTC)
        )
        parts.append(f"ts:{utc.isoformat(timespec='microseconds')}")
    return ":".join(parts)


class AdminErrorDetail(DomainModel):
    """Structured error payload for admin API failures."""

    code: AdminErrorCode
    resync_required: bool = False


class AdminErrorResponse(DomainModel):
    """Error envelope returned by the read-only admin API."""

    detail: AdminErrorDetail


class DiagnosticIssue(DomainModel):
    """One deduplicated Hub diagnostic issue without internal IDs or raw errors."""

    event_id: str = Field(pattern=DIAGNOSTIC_EVENT_ID_PATTERN)
    issue_code: DiagnosticIssueCode
    subject: str = Field(min_length=1, max_length=128, pattern=DIAGNOSTIC_SUBJECT_PATTERN)
    impact: DiagnosticImpact
    status: DiagnosticIssueStatus
    first_seen_at: datetime
    last_confirmed_at: datetime
    stale_price_count: int | None = Field(default=None, gt=0)
    resolved_at: datetime | None = None
    merged_into_event_id: Annotated[str, Field(pattern=DIAGNOSTIC_EVENT_ID_PATTERN)] | None = None

    @model_validator(mode="after")
    def _validate_merge_target(self) -> DiagnosticIssue:
        if self.status == "merged":
            if self.merged_into_event_id is None:
                raise ValueError("merged issue must specify merged_into_event_id")
            if self.merged_into_event_id == self.event_id:
                raise ValueError("merged_into_event_id must differ from event_id")
        elif self.merged_into_event_id is not None:
            raise ValueError("only merged issues may specify merged_into_event_id")
        return self


class RuntimeSafetyChecks(DomainModel):
    """Tri-state runtime safety status for web Host guard and Hub SQLite libraries."""

    host_guard: RuntimeSafetyStatus = "unknown"
    api_sqlite: RuntimeSafetyStatus = "unknown"
    worker_sqlite: RuntimeSafetyStatus = "unknown"


class DataVolume(DomainModel):
    """Capacity and available bytes on the volume containing the Hub data."""

    available_bytes: int = Field(ge=0)
    capacity_bytes: int = Field(gt=0)


class InstallationSize(DomainModel):
    """Last complete, non-overlapping allocated sizes on the managed Mac."""

    measured_at: datetime
    data_bytes: int = Field(ge=0)
    research_bytes: int = Field(ge=0)
    deployment_bytes: int = Field(ge=0)
    backup_bytes: int = Field(ge=0)
    log_bytes: int = Field(ge=0)


class Performance(DomainModel):
    """UTC epoch hour and histograms per ADR-0151."""

    instance: str
    hour: int
    api: dict[str, list[list[int]]] = Field(
        description="Group to rows of hours ago, count, 5xx, then ten bucket counts."
    )
    jobs: dict[str, list[list[int]]] = Field(
        description="Scope/trigger to hours ago, count, failed, then negative queue and positive runtime bins of count*10 + bucket index."
    )
    models: list[tuple[str, str, str, int, int, int, int]] = Field(
        description="UTC date, provider, model, settled requests, input tokens, output tokens, nano USD."
    )
    unsettled: dict[str, int] = Field(
        default_factory=dict,
        description="UTC dates with unsettled request counts in the same eight days.",
    )


class AdminStateResponse(DomainModel):
    """Current active diagnostic snapshot and evaluation metadata."""

    schema_version: Literal[1] = DIAGNOSTICS_SCHEMA_VERSION
    evaluated_at: datetime | None = None
    evaluation_status: DiagnosticEvaluationStatus = "never"
    backup_configured: bool = False
    recovery_point_age_seconds: int | None = Field(
        default=None, ge=0, description="Age of the last verified backup capture at evaluatedAt."
    )
    retention_days: int = Field(default=RESOLVED_ISSUE_RETENTION_DAYS, ge=1)
    cursor: str = Field(pattern=DIAGNOSTIC_CURSOR_PATTERN)
    active_issues: list[DiagnosticIssue] = Field(default_factory=list)
    runtime_safety: RuntimeSafetyChecks = Field(default_factory=RuntimeSafetyChecks)
    data_volume: DataVolume | None = None
    installation_size: InstallationSize | None = None
    performance: Performance | None = None


class AdminIssuesResponse(DomainModel):
    """Incremental cursor-paginated diagnostic issue updates."""

    schema_version: Literal[1] = DIAGNOSTICS_SCHEMA_VERSION
    evaluated_at: datetime | None = None
    next_cursor: str = Field(pattern=DIAGNOSTIC_PAGE_CURSOR_PATTERN)
    has_more: bool = False
    issues: list[DiagnosticIssue] = Field(default_factory=list)
    settings_changes: list[SettingsChange] = Field(default_factory=list)


@dataclass(frozen=True, slots=True)
class AdminCredentialMetadata:
    """Non-secret metadata for one Hub admin read-only credential."""

    credential_id: str
    label: str
    created_at: datetime
    revoked_at: datetime | None = None

    @property
    def active(self) -> bool:
        return self.revoked_at is None


@dataclass(frozen=True, slots=True)
class IssuedAdminCredential:
    """One-time credential output containing the plaintext bearer token."""

    credential_id: str
    label: str
    created_at: datetime
    token: str


@dataclass(frozen=True, slots=True)
class BackupPolicy:
    """Server-side backup schedule policy evaluated by the backup rule."""

    configured: bool = False
    expected_interval_seconds: int = 86400
    grace_seconds: int = 0
    last_success_at: datetime | None = None
    configured_at: datetime | None = None
    verified_capture_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class ObservedIssue:
    """Active fault observed during one diagnostic rule evaluation."""

    issue_code: DiagnosticIssueCode
    subject: str
    impact: DiagnosticImpact
    observed_at: datetime | None = None
    stale_price_count: int | None = None


@dataclass(frozen=True, slots=True)
class IncidentSegment:
    """One contiguous failure segment derived from a bounded recent history window."""

    issue_code: DiagnosticIssueCode
    subject: str
    impact: DiagnosticImpact
    fingerprint: str
    first_seen_at: datetime
    last_evidence_at: datetime
    resolved_at: datetime | None = None
    is_leading: bool = False


@dataclass(frozen=True, slots=True)
class PointInTimeEvent:
    """Already-ended event derived deterministically from a persisted source ID."""

    issue_code: DiagnosticIssueCode | SettingsChangeCode
    subject: str
    impact: DiagnosticImpact
    fingerprint: str
    first_seen_at: datetime
    resolved_at: datetime


@dataclass(frozen=True, slots=True)
class RuleEvaluationResult:
    """Outcome of evaluating one isolated Hub diagnostic rule."""

    succeeded: bool = True
    mode: Literal["snapshot", "windowed"] = "snapshot"
    active: tuple[ObservedIssue, ...] = ()
    segments: tuple[IncidentSegment, ...] = ()
    leading_resolutions: dict[str, datetime] = field(default_factory=dict)
    point_in_time: tuple[PointInTimeEvent, ...] = ()
    missing_subjects: tuple[str, ...] = ()


__all__ = [
    "DIAGNOSTICS_SCHEMA_VERSION",
    "DIAGNOSTIC_CURSOR_PATTERN",
    "DIAGNOSTIC_EVENT_ID_PATTERN",
    "DIAGNOSTIC_PAGE_CURSOR_PATTERN",
    "DIAGNOSTIC_SUBJECT_PATTERN",
    "IMPACT_RANK",
    "MAX_DIAGNOSTIC_CURSOR_LENGTH",
    "PINNED_ISSUE_CODES",
    "RESOLVED_ISSUE_RETENTION_DAYS",
    "ActiveAdminCredentialExistsError",
    "AdminCredentialMetadata",
    "AdminErrorCode",
    "AdminErrorDetail",
    "AdminErrorResponse",
    "AdminIssuesResponse",
    "AdminStateResponse",
    "BackupPolicy",
    "CursorExpiredError",
    "CursorInvalidError",
    "DataVolume",
    "DiagnosticEvaluationStatus",
    "DiagnosticImpact",
    "DiagnosticIssue",
    "DiagnosticIssueCode",
    "DiagnosticIssueStatus",
    "DiagnosticsUnavailableError",
    "IncidentSegment",
    "InstallationSize",
    "IssuedAdminCredential",
    "ObservedIssue",
    "PointInTimeEvent",
    "RuleEvaluationResult",
    "RuntimeSafetyChecks",
    "RuntimeSafetyStatus",
    "SettingsChange",
    "SettingsChangeCode",
    "decode_cursor",
    "decode_page_cursor",
    "encode_cursor",
    "issue_dedup_key",
    "validate_subject",
    "worker_start_instance_key",
]
