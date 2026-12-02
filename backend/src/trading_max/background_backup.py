"""Durable backup queue, independent of interactive/deployment lifetimes."""

from __future__ import annotations

import json
import os
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .backup_repository import _BACKUP_ID, atomic_json, exclusive_lock, read_background_status
from .physical_recovery import (
    CHECKPOINT_RECEIPT,
    CheckpointIntegrityError,
    CheckpointReceiptError,
    _published_checkpoint,
    _valid_result,
    archive_checkpoint,
    checkpoint_issue,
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


def run_background(
    repository,
    state: Path,
    *,
    service: Path | None = None,
    force=False,
    maintain=None,
    wait_for_deployment=0,
) -> dict:
    status_path = repository.root / "background-status.json"
    started = time.monotonic()
    parent_progress = repository.progress
    parent_session = repository.verification_session
    last_progress = 0.0
    last_phase = None
    in_maintenance = False

    def save(state_name, **values):
        status.update(status=state_name, updatedAt=datetime.now(UTC).isoformat(), **values)
        atomic_json(status_path, status)

    def progress(details):
        nonlocal last_progress, last_phase
        # A deployment only waits for a bounded file operation, never the full
        # archival job. Completed objects/journal survive this cooperative yield.
        if service and (
            deployment_requested(service) or (not in_maintenance and deployment_active(service))
        ):
            raise InterruptedError("backup yielded to deployment; checkpoint retained")
        if parent_progress:
            parent_progress(details)
        if details["phase"] != last_phase or time.monotonic() - last_progress > 5:
            save(
                "running",
                progress=details,
                seconds=round(time.monotonic() - started, 3),
            )
            last_progress = time.monotonic()
            last_phase = details["phase"]

    with exclusive_lock(repository.root / ".background.lock"):
        status = read_background_status(repository.root)
        # Older status files only recorded the most recent run's error.
        if status.get("error"):
            status.setdefault("lastError", status["error"])
        rejected = status.setdefault("rejectedCheckpoints", {})
        issues = status.setdefault("checkpointIssues", {})
        wait_until = time.monotonic() + wait_for_deployment
        while service and deployment_active(service) and time.monotonic() < wait_until:
            time.sleep(0.25)
        if service and deployment_active(service):
            save("deferred", reason="deployment-active")
            return status
        queued = _queued_checkpoints(repository, status)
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
            return {**status, "status": "idle", "reason": "recovery-point-current"}
        repository.progress = progress
        repository.verification_session = VerificationSession()
        save(
            "running",
            startedAt=datetime.now(UTC).isoformat(),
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
        verified = False

        def record_verified(result):
            nonlocal last_backup, verified
            verified = True
            if not last_backup or datetime.fromisoformat(
                result["createdAt"]
            ) > datetime.fromisoformat(last_backup["createdAt"]):
                last_backup = result
                save(
                    "running",
                    lastSuccessAt=result["verifiedAt"],
                    lastBackupId=result["id"],
                    lastBackup=result,
                )

        try:
            # An entirely stale backlog cannot restore freshness. Capture once, then
            # resume it through the same queue if the job yields during archival.
            fresh_candidate = any(readable and date > cutoff for date, _, readable in queued)
            backup_ids = [backup_id for _, backup_id, _ in queued]
            if (not queued and not maintenance_only) or (due and queued and not fresh_candidate):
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
                save("running", checkpointId=backup_id, phase="archiving")

                def record_issue(issue, backup_id=backup_id):
                    reason = issue["reason"]
                    if issue["kind"] == "rejected":
                        rejected[backup_id] = {"reason": reason, "rejectedAt": issue["recordedAt"]}
                    else:
                        rejected.pop(backup_id, None)
                        issues[backup_id] = issue
                    save("running", lastError=reason)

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
            # A successful recovery point remains successful if optional bounded
            # storage maintenance fails. Its error is recorded separately.
            if maintain and (verified or maintenance_only):
                in_maintenance = True
                save("running", phase="maintenance", maintenancePending=True)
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
            save(
                final_status,
                error=rejection_reason if retrying or not succeeded else None,
                phase="maintenance-pending" if status.get("maintenancePending") else "complete",
                seconds=round(time.monotonic() - started, 3),
                pending=len(_queued_checkpoints(repository, status)),
            )
            return status
        except (InterruptedError, TimeoutError) as exc:
            save(
                "deferred",
                phase="resume-pending",
                error=str(exc),
                lastError=str(exc),
                seconds=round(time.monotonic() - started, 3),
            )
            return status
        except BaseException as exc:
            error = type(exc).__name__ + ": " + str(exc)
            save(
                "failed",
                error=error,
                lastError=error,
                seconds=round(time.monotonic() - started, 3),
            )
            raise
        finally:
            repository.progress = parent_progress
            repository.verification_session = parent_session
