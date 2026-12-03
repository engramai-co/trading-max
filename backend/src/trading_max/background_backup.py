"""Durable backup queue, independent of interactive/deployment lifetimes."""

from __future__ import annotations

import json
import os
import time
import uuid
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .backup_repository import (
    _BACKUP_ID,
    atomic_json,
    exclusive_lock,
    parse_backup_id_utc,
    parse_bounded_utc,
    read_background_status,
)
from .physical_recovery import (
    CHECKPOINT_RECEIPT,
    CheckpointIntegrityError,
    CheckpointReceiptError,
    _published_checkpoint,
    _valid_result,
    archive_checkpoint,
    checkpoint_issue,
    latest_verified_manifest,
    read_checkpoint_metadata,
)
from .recovery_checkpoint import CheckpointSourceError, checkpoint
from .recovery_verification import VerificationSession


def deployment_requested(service: Path) -> bool:
    for path in service.glob(".deployment-request-*.json"):
        if path.is_symlink() or time.time() - path.stat().st_mtime > 300:
            continue
        try:
            pid = json.loads(path.read_bytes())["pid"]
            if type(pid) is not int or pid <= 0:
                continue
            os.kill(pid, 0)
            return True
        except (OSError, ValueError, KeyError):
            continue
    return False


def deployment_active(service: Path) -> bool:
    try:
        with exclusive_lock(service / ".deployment.lock"):
            return False
    except RuntimeError:
        return True


def _queued_checkpoints(repository, status: dict) -> list[tuple[datetime, str, bool]]:
    root = repository.root / "checkpoints"
    if root.is_symlink():
        raise ValueError("backup queue must not be a symlink")
    queued = []
    rejected = status.get("rejectedCheckpoints", {})
    issues = status.get("checkpointIssues", {})
    for directory in root.glob("*"):
        backup_id = directory.name
        if not _BACKUP_ID.fullmatch(backup_id):
            continue
        try:
            if directory.is_symlink() or not directory.is_dir():
                raise CheckpointReceiptError("checkpoint path is not a regular directory")
            receipt = directory / CHECKPOINT_RECEIPT
            issue = checkpoint_issue(directory)
            if issue and not (receipt.exists() or receipt.is_symlink()):
                if issue["kind"] == "rejected" and backup_id in rejected:
                    continue
                if issue["kind"] != "rejected" and backup_id in issues:
                    continue
            value = read_checkpoint_metadata(receipt, backup_id)
            valid_archived = value.get("archived") and _valid_result(
                value.get("result"), backup_id, value["createdAt"]
            )
            if not issue and valid_archived and not (directory / "state").exists():
                continue  # Normal terminal receipts survive later retention.
            readable = not issue and (not value.get("archived") or valid_archived)
        except (CheckpointIntegrityError, CheckpointReceiptError, OSError) as exc:
            # A missing or damaged receipt can still reconcile a published point.
            # An unreadable receipt needs another attempt and cannot prove freshness.
            if isinstance(exc, CheckpointIntegrityError):
                try:
                    manifest = _published_checkpoint(repository, backup_id)
                except CheckpointReceiptError:
                    manifest = None
                if manifest is not None:
                    queued.append((datetime.fromisoformat(manifest["createdAt"]), backup_id, True))
                    continue
            # Recheck under the writer lock. A blocked or damaged receipt must
            # not prevent delivery of the other queue entries.
            try:
                created_at = datetime.fromisoformat(backup_id.split("-", 1)[0])
            except ValueError:
                created_at = datetime.min.replace(tzinfo=UTC)
            queued.append((created_at, backup_id, False))
        else:
            queued.append((datetime.fromisoformat(value["createdAt"]), backup_id, readable))
    return sorted(queued, reverse=True)


def pending(repository) -> list[str]:
    return [
        backup_id
        for _, backup_id, _ in _queued_checkpoints(
            repository, read_background_status(repository.root)
        )
    ]


def maintenance_pending(result) -> bool:
    if not isinstance(result, dict):
        return False
    return any(result.get(key, 0) > 0 for key in ("remainingFiles", "remainingItems")) or any(
        maintenance_pending(value) for value in result.values() if isinstance(value, dict)
    )


DEFAULT_BACKGROUND_BUDGET_SECONDS = 1800.0
MAX_ADAPTIVE_BUDGET_SECONDS = 10_800.0
TIME_BUDGET_ERROR = "backup time budget exceeded"


class BackupTimeBudgetExceeded(TimeoutError):
    """Raised when the background progress callback detects an exhausted time budget."""


def adaptive_budget_seconds(
    base_seconds: float,
    consecutive_deferrals: int,
    *,
    max_seconds: float = MAX_ADAPTIVE_BUDGET_SECONDS,
) -> float:
    if isinstance(base_seconds, bool) or not 0 < base_seconds < float("inf"):
        raise ValueError("backup time budget must be finite and positive")
    if isinstance(max_seconds, bool) or not 0 < max_seconds < float("inf"):
        raise ValueError("maximum backup time budget must be finite and positive")
    cap = max(float(base_seconds), float(max_seconds))
    if consecutive_deferrals <= 0:
        return float(base_seconds)
    return min(float(base_seconds) * (2 ** min(consecutive_deferrals, 10)), cap)


def _valid_budget_deferral(value: object) -> dict | None:
    if not isinstance(value, dict):
        return None
    checkpoint_id = value.get("checkpointId")
    count = value.get("count")
    if (
        not isinstance(checkpoint_id, str)
        or not _BACKUP_ID.fullmatch(checkpoint_id)
        or type(count) is not int
        or count < 1
    ):
        return None
    return {"checkpointId": checkpoint_id, "count": count}


def _parse_utc(value: object) -> datetime | None:
    try:
        return parse_bounded_utc(value)
    except ValueError:
        return None


def _valid_backup_id(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        parse_backup_id_utc(value)
    except ValueError:
        return None
    return value


def _status_last_success(status: dict) -> tuple[str | None, datetime | None, datetime | None]:
    last_backup = status.get("lastBackup")
    if not isinstance(last_backup, dict):
        last_backup = {}
    raw_id = last_backup.get("id") or status.get("lastBackupId")
    backup_id = _valid_backup_id(raw_id)
    created_at = _parse_utc(last_backup.get("createdAt")) or _parse_utc(status.get("lastSuccessAt"))
    verified_at = _parse_utc(last_backup.get("verifiedAt")) or _parse_utc(
        status.get("lastSuccessAt")
    )
    return backup_id, created_at, verified_at


def _effective_last_success(
    root: Path, status: dict
) -> tuple[str | None, str | None, datetime | None]:
    status_id, status_created, _ = _status_last_success(status)
    newer = latest_verified_manifest(root, since=status_created, exclude_id=status_id)
    if newer is not None:
        return status_id, newer[0], newer[1]
    return status_id, status_id, status_created


def _active_time_budget_runs(status: dict) -> dict | None:
    """Return the validated consecutive time-budget streak since status's last success."""
    if not isinstance(status, dict) or status.get("status") == "failed":
        return None
    raw = status.get("timeBudgetRuns")
    if not isinstance(raw, dict):
        return None
    count = raw.get("count")
    if type(count) is not int or count < 1:
        return None
    since_id_raw = raw.get("sinceBackupId")
    since_id = None if since_id_raw is None else _valid_backup_id(since_id_raw)
    if since_id_raw is not None and since_id is None:
        return None
    since_created_raw = raw.get("sinceCreatedAt")
    since_created = None if since_created_raw is None else _parse_utc(since_created_raw)
    if since_created_raw is not None and since_created is None:
        return None
    if since_id is not None and since_created is None:
        return None
    status_id_raw = raw.get("statusBackupId", since_id)
    status_id = None if status_id_raw is None else _valid_backup_id(status_id_raw)
    if status_id_raw is not None and status_id is None:
        return None
    last_ended_raw = raw.get("lastEndedAt")
    last_ended = None if last_ended_raw is None else _parse_utc(last_ended_raw)
    if last_ended_raw is not None and last_ended is None:
        return None
    current_id, current_created, current_verified = _status_last_success(status)
    if current_id != status_id:
        return None
    if current_created is not None and (since_created is None or current_created > since_created):
        return None
    if current_verified is not None and last_ended is not None and current_verified > last_ended:
        return None
    return {
        "count": count,
        "statusBackupId": status_id,
        "sinceBackupId": since_id,
        "sinceCreatedAt": since_created,
        "lastEndedAt": last_ended,
    }


_UNSET = object()
_STATUS_WRITE_NOTE_PREFIX = "statusWriteError: "


def _format_exception(exc: BaseException) -> str:
    try:
        message = str(exc)
    except Exception:
        message = repr(exc)
    return f"{type(exc).__name__}: {message}" if message else type(exc).__name__


def new_background_run_id(instant: datetime | None = None) -> str:
    now = (instant or datetime.now(UTC)).astimezone(UTC)
    return f"{now.strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex[:12]}"


def backup_stalled(
    root: Path,
    status: dict,
    *,
    latest_verified: tuple[str, datetime] | object | None = _UNSET,
) -> bool:
    """True iff >=2 consecutive background runs since the last successful recovery
    point ended on the time budget and no newer verified manifest exists on disk.

    A recovery point counts as verified only when its publish-time verification
    record matches the manifest SHA-256 on disk now. Legacy 1.97.2 manifests
    without a verification record never clear stalled here.
    """
    streak = _active_time_budget_runs(status)
    if streak is None or streak["count"] < 2:
        return False
    if latest_verified is not _UNSET:
        if latest_verified is None:
            return True
        best_id, best_created = latest_verified
        since_created = streak["sinceCreatedAt"]
        since_id = streak["sinceBackupId"]
        if since_created is not None and best_created <= since_created:
            return True
        if best_id != since_id:
            return False
    return (
        latest_verified_manifest(
            root,
            since=streak["sinceCreatedAt"],
            exclude_id=streak["sinceBackupId"],
            first_match=True,
        )
        is None
    )


def run_background(
    repository,
    state: Path,
    *,
    service: Path | None = None,
    force=False,
    maintain=None,
    wait_for_deployment=0,
    max_seconds: float | None = None,
    max_budget_seconds: float = MAX_ADAPTIVE_BUDGET_SECONDS,
    run_id: str | None = None,
    status_out: dict | None = None,
) -> dict:
    if max_seconds is not None and (
        isinstance(max_seconds, bool) or not 0 < max_seconds < float("inf")
    ):
        raise ValueError("backup time budget must be finite and positive")
    if isinstance(max_budget_seconds, bool) or not 0 < max_budget_seconds < float("inf"):
        raise ValueError("maximum backup time budget must be finite and positive")
    status_path = repository.root / "background-status.json"
    run_started_instant = datetime.now(UTC)
    run_started_at = run_started_instant.isoformat()
    effective_run_id = run_id or new_background_run_id(run_started_instant)
    started = time.monotonic()
    parent_progress = repository.progress
    parent_session = repository.verification_session
    last_progress = started
    last_phase = None
    current_phase = None
    in_maintenance = False
    deadline: float | None = None
    run_started_recorded = False
    status: dict = {}

    def save(state_name, **values):
        status.update(
            runId=effective_run_id,
            status=state_name,
            updatedAt=datetime.now(UTC).isoformat(),
            **values,
        )
        atomic_json(status_path, status)

    def save_terminal_status(state_name: str, exc: BaseException | None = None, **values) -> dict:
        updated_at = datetime.now(UTC).isoformat()
        terminal_fields = {"runId": effective_run_id, "status": state_name, "updatedAt": updated_at}
        if not run_started_recorded:
            terminal_fields["startedAt"] = run_started_at
        if status_loaded:
            status.update(**terminal_fields, **values)
            try:
                if not status_path.is_symlink():
                    atomic_json(status_path, status)
                result_record = dict(status)
            except Exception as write_exc:
                write_error = _format_exception(write_exc)
                if exc is not None:
                    with suppress(Exception):
                        exc.add_note(f"{_STATUS_WRITE_NOTE_PREFIX}{write_error}")
                result_record = {**status, "statusWriteError": write_error}
        else:
            result_record = {**status, **terminal_fields, **values}
        if status_out is not None:
            status_out.clear()
            status_out.update(result_record)
        return result_record

    def progress(details):
        nonlocal last_progress, last_phase, current_phase
        phase = details["phase"]
        current_phase = phase
        # A deployment only waits for a bounded file operation, never the full
        # archival job. Completed objects/journal survive this cooperative yield.
        if service and (
            deployment_requested(service) or (not in_maintenance and deployment_active(service))
        ):
            raise InterruptedError("backup yielded to deployment; checkpoint retained")
        if parent_progress:
            parent_progress(details)
        now = time.monotonic()
        if phase != last_phase or now - last_progress > 5:
            save(
                "running",
                progress=details,
                seconds=round(now - started, 3),
            )
            last_progress = now
            last_phase = phase
        if deadline is not None and now > deadline:
            if service and (
                deployment_requested(service) or (not in_maintenance and deployment_active(service))
            ):
                raise InterruptedError("backup yielded to deployment; checkpoint retained")
            raise BackupTimeBudgetExceeded(TIME_BUDGET_ERROR)

    with exclusive_lock(repository.root / ".background.lock"):
        status_loaded = False
        prior_streak = None
        prior_deferral = None
        active_checkpoint_id: str | None = None
        active_checkpoint_verified = False
        budget_seconds: float | None = None
        try:
            status = read_background_status(repository.root)
            status_loaded = True
            # Older status files only recorded the most recent run's error.
            if status.get("error"):
                status.setdefault("lastError", status["error"])
            rejected = status.setdefault("rejectedCheckpoints", {})
            issues = status.setdefault("checkpointIssues", {})
            prior_streak = _active_time_budget_runs(status)
            cleared_stale_deferral = False
            if status.get("timeBudgetRuns") is not None and prior_streak is None:
                status["timeBudgetRuns"] = None
                cleared_stale_deferral = True
            wait_until = time.monotonic() + wait_for_deployment
            while service and deployment_active(service) and time.monotonic() < wait_until:
                time.sleep(0.25)
            if service and deployment_active(service):
                return save_terminal_status("deferred", reason="deployment-active")
            queued = _queued_checkpoints(repository, status)
            queued_ids = {backup_id for _, backup_id, _ in queued}
            prior_deferral = _valid_budget_deferral(status.get("budgetDeferral"))
            if prior_deferral is not None and prior_deferral["checkpointId"] not in queued_ids:
                prior_deferral = None
                status["budgetDeferral"] = None
                cleared_stale_deferral = True
            elif status.get("budgetDeferral") is not None and prior_deferral is None:
                status["budgetDeferral"] = None
                cleared_stale_deferral = True
            if (
                prior_streak is not None
                and latest_verified_manifest(
                    repository.root,
                    since=prior_streak["sinceCreatedAt"],
                    exclude_id=prior_streak["sinceBackupId"],
                    first_match=True,
                )
                is not None
            ):
                prior_streak = None
                status["timeBudgetRuns"] = None
                cleared_stale_deferral = True
            last_backup = status.get("lastBackup")
            last = (last_backup or {}).get("createdAt") or status.get("lastSuccessAt")
            cutoff = datetime.now(UTC) - timedelta(hours=24)
            due = not last or datetime.fromisoformat(last) <= cutoff
            maintenance_only = (
                not queued
                and not force
                and not due
                and last_backup
                and (status.get("maintenanceError") or status.get("maintenancePending"))
                and maintain
            )
            if not queued and not force and not due and not maintenance_only:
                idle_result = {
                    **status,
                    "runId": effective_run_id,
                    "status": "idle",
                    "reason": "recovery-point-current",
                }
                if cleared_stale_deferral:
                    try:
                        if not status_path.is_symlink():
                            atomic_json(status_path, status)
                    except Exception as write_exc:
                        idle_result["statusWriteError"] = _format_exception(write_exc)
                if status_out is not None:
                    status_out.clear()
                    status_out.update(idle_result)
                return idle_result
            started = time.monotonic()
            last_progress = started
            fresh_candidate = any(readable and date > cutoff for date, _, readable in queued)
            will_capture = (not queued and not maintenance_only) or (
                due and queued and not fresh_candidate
            )
            initial_deferrals = (
                prior_deferral["count"]
                if (
                    not will_capture
                    and queued
                    and prior_deferral is not None
                    and prior_deferral["checkpointId"] == queued[0][1]
                )
                else 0
            )
            budget_seconds = (
                adaptive_budget_seconds(
                    max_seconds, initial_deferrals, max_seconds=max_budget_seconds
                )
                if max_seconds is not None
                else None
            )
            deadline = started + budget_seconds if budget_seconds is not None else None
            repository.progress = progress
            repository.verification_session = VerificationSession()
            save(
                "running",
                startedAt=run_started_at,
                checkpointId=None,
                budgetSeconds=budget_seconds,
                error=None,
                reason=None,
                seconds=0,
                phase="starting",
                progress=None,
                maintenance=None,
                maintenanceError=None,
                captureError=None,
                retryingCheckpoints={},
                pending=len(queued),
            )
            run_started_recorded = True
            verified = False

            def record_verified(result):
                nonlocal last_backup, verified, active_checkpoint_verified
                nonlocal prior_deferral, prior_streak
                verified = True
                if result["id"] == active_checkpoint_id:
                    active_checkpoint_verified = True
                updates = {}
                if prior_deferral is not None and prior_deferral["checkpointId"] == result["id"]:
                    prior_deferral = None
                    updates["budgetDeferral"] = None
                if not last_backup or datetime.fromisoformat(
                    result["createdAt"]
                ) > datetime.fromisoformat(last_backup["createdAt"]):
                    last_backup = result
                    prior_streak = None
                    updates.update(
                        lastSuccessAt=result["verifiedAt"],
                        lastBackupId=result["id"],
                        lastBackup=result,
                        timeBudgetRuns=None,
                    )
                if updates:
                    save("running", **updates)

            # An entirely stale backlog cannot restore freshness. Capture once, then
            # resume it through the same queue if the job yields during archival.
            backup_ids = [backup_id for _, backup_id, _ in queued]
            if will_capture:
                try:
                    fresh = checkpoint(repository, state, label="nightly")
                except CheckpointSourceError as exc:
                    if not backup_ids:
                        raise
                    save("running", captureError=str(exc), lastError=str(exc))
                else:
                    backup_ids.insert(0, fresh["id"])
                    save("running", pending=len(backup_ids))
            retrying = status["retryingCheckpoints"]
            rejection_reason = None
            for backup_id in backup_ids:
                active_checkpoint_id = backup_id
                active_checkpoint_verified = False
                current_phase = "archiving"
                if (
                    max_seconds is not None
                    and prior_deferral is not None
                    and backup_id == prior_deferral["checkpointId"]
                ):
                    needed = adaptive_budget_seconds(
                        max_seconds, prior_deferral["count"], max_seconds=max_budget_seconds
                    )
                    if budget_seconds is None or needed > budget_seconds:
                        budget_seconds = needed
                        deadline = started + budget_seconds
                save(
                    "running",
                    checkpointId=backup_id,
                    phase="archiving",
                    budgetSeconds=budget_seconds,
                )

                def record_issue(issue, backup_id=backup_id):
                    nonlocal prior_deferral
                    reason = issue["reason"]
                    updates = {"lastError": reason}
                    if issue["kind"] == "rejected":
                        rejected[backup_id] = {"reason": reason, "rejectedAt": issue["recordedAt"]}
                    else:
                        rejected.pop(backup_id, None)
                        issues[backup_id] = issue
                    if prior_deferral is not None and prior_deferral["checkpointId"] == backup_id:
                        prior_deferral = None
                        updates["budgetDeferral"] = None
                    save("running", **updates)

                try:
                    archive_checkpoint(
                        repository, backup_id, on_verified=record_verified, on_issue=record_issue
                    )
                except CheckpointIntegrityError as exc:
                    rejection_reason = str(exc)
                except CheckpointReceiptError as exc:
                    if issues.get(backup_id, {}).get("kind") != "manifest-conflict":
                        retrying[backup_id] = str(exc)
                    rejection_reason = str(exc)
                    save("running", lastError=rejection_reason)
                save("running", pending=status["pending"] - 1)
            active_checkpoint_id = None
            active_checkpoint_verified = False
            # A successful recovery point remains successful if optional bounded
            # storage maintenance fails. Its error is recorded separately.
            if maintain and (verified or maintenance_only):
                in_maintenance = True
                current_phase = "maintenance"
                save("running", checkpointId=None, phase="maintenance", maintenancePending=True)
                try:
                    status["maintenance"] = maintain(last_backup)
                    status["maintenanceError"] = None
                    status["maintenancePending"] = maintenance_pending(status["maintenance"])
                except (InterruptedError, TimeoutError):
                    raise
                except (OSError, ValueError, RuntimeError) as exc:
                    status["maintenanceError"] = type(exc).__name__ + ": " + str(exc)
            succeeded = verified or maintenance_only
            final_status = "deferred" if retrying else "succeeded" if succeeded else "failed"
            remaining = _queued_checkpoints(repository, status)
            remaining_ids = {backup_id for _, backup_id, _ in remaining}
            if prior_deferral is not None and prior_deferral["checkpointId"] not in remaining_ids:
                prior_deferral = None
                status["budgetDeferral"] = None
            if final_status == "failed":
                prior_streak = None
                status["timeBudgetRuns"] = None
            return save_terminal_status(
                final_status,
                error=rejection_reason if retrying or not succeeded else None,
                phase="maintenance-pending" if status.get("maintenancePending") else "complete",
                seconds=round(time.monotonic() - started, 3),
                pending=len(remaining),
            )
        except InterruptedError as exc:
            return save_terminal_status(
                "deferred",
                exc,
                phase="resume-pending",
                reason="interrupted",
                error=str(exc),
                lastError=str(exc),
                seconds=round(time.monotonic() - started, 3),
            )
        except KeyboardInterrupt as exc:
            error = str(exc) or type(exc).__name__
            save_terminal_status(
                "deferred",
                exc,
                phase="resume-pending",
                reason="interrupted",
                error=error,
                lastError=error,
                seconds=round(time.monotonic() - started, 3),
            )
            raise
        except BackupTimeBudgetExceeded as exc:
            deferral_update = {}
            now_iso = datetime.now(UTC).isoformat()
            if active_checkpoint_id is not None and not active_checkpoint_verified:
                same_checkpoint = (
                    prior_deferral is not None
                    and prior_deferral["checkpointId"] == active_checkpoint_id
                )
                deferral_update["budgetDeferral"] = {
                    "checkpointId": active_checkpoint_id,
                    "count": prior_deferral["count"] + 1 if same_checkpoint else 1,
                    "deferredAt": now_iso,
                    "budgetSeconds": budget_seconds,
                    "phase": current_phase or last_phase or status.get("phase"),
                }
            if not in_maintenance and not active_checkpoint_verified:
                status_id, since_id, since_created = _effective_last_success(
                    repository.root, status
                )
                same_anchor = (
                    prior_streak is not None
                    and prior_streak["statusBackupId"] == status_id
                    and prior_streak["sinceBackupId"] == since_id
                    and prior_streak["sinceCreatedAt"] == since_created
                )
                deferral_update["timeBudgetRuns"] = {
                    "count": prior_streak["count"] + 1 if same_anchor else 1,
                    "statusBackupId": status_id,
                    "sinceBackupId": since_id,
                    "sinceCreatedAt": since_created.isoformat() if since_created else None,
                    "lastEndedAt": now_iso,
                }
            return save_terminal_status(
                "deferred",
                exc,
                phase="resume-pending",
                reason="time-budget",
                error=str(exc),
                lastError=str(exc),
                seconds=round(time.monotonic() - started, 3),
                **deferral_update,
            )
        except TimeoutError as exc:
            if not status_loaded:
                error = _format_exception(exc)
                save_terminal_status(
                    "failed",
                    exc,
                    reason=None,
                    error=error,
                    lastError=error,
                    seconds=round(time.monotonic() - started, 3),
                )
                raise
            return save_terminal_status(
                "deferred",
                exc,
                phase="resume-pending",
                reason="timeout",
                error=str(exc),
                lastError=str(exc),
                seconds=round(time.monotonic() - started, 3),
            )
        except BaseException as exc:
            error = _format_exception(exc)
            updates = {"timeBudgetRuns": None} if isinstance(exc, Exception) else {}
            save_terminal_status(
                "failed",
                exc,
                reason=None,
                error=error,
                lastError=error,
                seconds=round(time.monotonic() - started, 3),
                **updates,
            )
            raise
        finally:
            repository.progress = parent_progress
            repository.verification_session = parent_session
