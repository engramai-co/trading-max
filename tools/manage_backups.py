"""Create, verify or restore an independently deduplicated recovery snapshot."""

from __future__ import annotations

import argparse
import errno
import inspect
import json
import os
import signal
import sys
import time
import uuid
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path

try:
    from trading_max.background_backup import deployment_requested, run_background
    from trading_max.backup_repository import (
        BackupRepository,
        parse_bounded_utc,
        read_background_status,
    )
    from trading_max.checkpoint_migration import migrate_checkpoint
    from trading_max.pack_maintenance import nightly_packs
    from trading_max.physical_recovery import archive_checkpoint
    from trading_max.recovery_checkpoint import checkpoint
    from trading_max.service_retention import ServiceRetention
    from trading_max.storage_budget import nightly_storage

    _IMPORT_FAILURE: BaseException | None = None
except BaseException as exc:
    if __name__ != "__main__":
        raise
    _IMPORT_FAILURE = exc

_STATUS_WRITE_NOTE_PREFIX = "statusWriteError: "


class _BackupArgumentParser(argparse.ArgumentParser):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.last_error: str | None = None

    def error(self, message: str):
        self.last_error = message
        super().error(message)


def _is_background_argv(argv: list[str]) -> bool:
    index = 0
    while index < len(argv):
        argument = argv[index]
        if argument in ("--repository", "--max-seconds"):
            index += 2
            continue
        if argument.startswith(("--repository=", "--max-seconds=")) or argument.startswith("-"):
            index += 1
            continue
        return argument == "background"
    return False


def _format_exception(exc: BaseException, *, detail: str | None = None) -> str:
    try:
        message = str(exc)
    except Exception:
        message = repr(exc)
    if detail:
        return (
            f"{type(exc).__name__}: {message}: {detail}"
            if message
            else f"{type(exc).__name__}: {detail}"
        )
    return f"{type(exc).__name__}: {message}" if message else type(exc).__name__


def _status_write_error_from_exception(exc: BaseException) -> str | None:
    notes = getattr(exc, "__notes__", None)
    if not isinstance(notes, (list, tuple)):
        return None
    for note in reversed(notes):
        if isinstance(note, str) and note.startswith(_STATUS_WRITE_NOTE_PREFIX):
            return note.removeprefix(_STATUS_WRITE_NOTE_PREFIX)
    return None


def _new_background_run_id(instant: datetime) -> str:
    return f"{instant.astimezone(UTC).strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex[:12]}"


def _discard_broken_stream(
    stream_attr: str, *, force_detach: bool = False, flush_first: bool = True
) -> None:
    """Prevent CPython shutdown flush errors (exit 120) on an unusable standard stream."""
    stream = getattr(sys, stream_attr, None)
    if stream is None or getattr(stream, "closed", False):
        return
    if flush_first:
        with suppress(Exception):
            stream.flush()
            return
    try:
        fd = stream.fileno()
    except Exception:
        fd = None
    if isinstance(fd, int) and not isinstance(fd, bool) and fd >= 0:
        with suppress(OSError):
            devnull = os.open(os.devnull, os.O_WRONLY)
            try:
                os.dup2(devnull, fd)
            finally:
                os.close(devnull)
            with suppress(Exception):
                stream.flush()
                return
    original = getattr(sys, f"__{stream_attr}__", None)
    if force_detach or stream is original:
        with suppress(Exception):
            stream.close()
        setattr(sys, stream_attr, None)


def _write_stdout_json_safely(
    payload: str,
    *,
    error_summary: str,
    status_write_error: str | None = None,
    exc: BaseException | None = None,
) -> None:
    """Write one complete JSON line via a single raw os.write on stdout when backed by an fd."""
    try:
        if sys.stdout is None:
            raise OSError("stdout is unavailable")
        if getattr(sys.stdout, "closed", False):
            raise ValueError("I/O operation on closed file")
        line = f"{payload}\n"
        try:
            fd = sys.stdout.fileno()
        except Exception:
            fd = None
        if isinstance(fd, int) and not isinstance(fd, bool) and fd >= 0:
            raw_encoding = getattr(sys.stdout, "encoding", None)
            encoding = raw_encoding if isinstance(raw_encoding, str) and raw_encoding else "utf-8"
            raw_errors = getattr(sys.stdout, "errors", None)
            errors = raw_errors if isinstance(raw_errors, str) and raw_errors else "strict"
            line_bytes = line.encode(encoding, errors)
            if hasattr(sys.stdout, "flush"):
                sys.stdout.flush()
            written = os.write(fd, line_bytes)
            if written != len(line_bytes):
                raise OSError(
                    errno.EIO,
                    f"short write to stdout: wrote {written} of {len(line_bytes)} bytes",
                )
        else:
            written_chars = sys.stdout.write(line)
            if (
                isinstance(written_chars, int)
                and not isinstance(written_chars, bool)
                and written_chars != len(line)
            ):
                raise OSError(
                    errno.EIO,
                    f"short write to stdout: wrote {written_chars} of {len(line)} chars",
                )
            if hasattr(sys.stdout, "flush"):
                sys.stdout.flush()
    except Exception as stdout_exc:
        _discard_broken_stream("stdout", flush_first=False)
        stdout_error = _format_exception(stdout_exc)
        if exc is not None:
            with suppress(Exception):
                exc.add_note(f"stdoutWriteError: {stdout_error}")
        try:
            diagnostic = {
                "at": datetime.now(UTC).isoformat(),
                "phase": "status-write-error",
                "error": error_summary,
                "stdoutWriteError": stdout_error,
            }
            if status_write_error is not None:
                diagnostic["statusWriteError"] = status_write_error
            if sys.stderr is not None:
                print(json.dumps(diagnostic), file=sys.stderr, flush=True)
        except Exception:
            _discard_broken_stream("stderr", flush_first=False)


def _emit_stdout_result_safely(result: object, *, run_id: str) -> None:
    """Serialize and write one background result JSON line without double-emitting on error."""
    payload_record = (
        dict(result) if isinstance(result, dict) else {"status": "failed", "result": repr(result)}
    )
    payload_record.setdefault("runId", run_id)
    try:
        payload = json.dumps(payload_record)
    except Exception as serialize_exc:
        payload = json.dumps(
            {
                "runId": run_id,
                "status": payload_record.get("status") or "failed",
                "reason": payload_record.get("reason"),
                "lastBackupId": payload_record.get("lastBackupId"),
                "error": payload_record.get("error"),
                "statusRecordError": _format_exception(serialize_exc),
            }
        )
    _write_stdout_json_safely(
        payload,
        error_summary=str(
            payload_record.get("error") or payload_record.get("status") or "background"
        ),
        status_write_error=payload_record.get("statusWriteError"),
    )


def _emit_stdout_record_safely(record: dict, exc: BaseException) -> None:
    """Write one JSON failure record to stdout without masking the original exception."""
    try:
        payload = json.dumps(record)
    except Exception as serialize_exc:
        fallback_error = _format_exception(exc)
        payload = json.dumps(
            {
                "runId": record.get("runId"),
                "status": "deferred" if isinstance(exc, KeyboardInterrupt) else "failed",
                "reason": "interrupted" if isinstance(exc, KeyboardInterrupt) else None,
                "error": fallback_error,
                "lastError": fallback_error,
                "statusRecordError": _format_exception(serialize_exc),
            }
        )
    _write_stdout_json_safely(
        payload,
        error_summary=record.get("error") or _format_exception(exc),
        status_write_error=record.get("statusWriteError"),
        exc=exc,
    )


_EMIT_PROGRESS_STDERR = True


def _truthy_env(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


def report_progress(details: dict) -> None:
    # Keep stdout a single machine-readable result, including for deployments.
    if not _EMIT_PROGRESS_STDERR:
        return
    print(json.dumps({"at": datetime.now(UTC).isoformat(), **details}), file=sys.stderr, flush=True)


def _background_failure_record(
    repository: BackupRepository | None,
    exc: BaseException,
    *,
    run_id: str,
    started_instant: datetime,
    started_at: str,
    started_monotonic: float,
    detail: str | None = None,
    terminal_record: dict | None = None,
) -> dict:
    """Return this run's persisted background failure record or synthesize one for its runId."""
    error = _format_exception(exc, detail=detail)
    interrupted_error = (
        (str(exc) or type(exc).__name__) if isinstance(exc, KeyboardInterrupt) else error
    )
    status_write_error = _status_write_error_from_exception(exc)
    status_read_error: str | None = None
    try:
        if isinstance(terminal_record, dict) and terminal_record.get("runId") == run_id:
            record = dict(terminal_record)
            record.setdefault("startedAt", started_at)
            return record
        candidate = None
        if repository is not None and status_write_error is None:
            try:
                candidate = read_background_status(repository.root, max_bytes=1024 * 1024)
            except FileNotFoundError:
                candidate = None
            except Exception as read_exc:
                status_read_error = _format_exception(read_exc)
        if isinstance(candidate, dict) and candidate.get("runId") == run_id:
            with suppress(ValueError):
                updated_at = parse_bounded_utc(candidate.get("updatedAt"))
                matches_keyboard = (
                    isinstance(exc, KeyboardInterrupt)
                    and candidate.get("status") == "deferred"
                    and candidate.get("reason") == "interrupted"
                    and candidate.get("error") == interrupted_error
                )
                matches_failure = (
                    not isinstance(exc, KeyboardInterrupt)
                    and candidate.get("status") == "failed"
                    and candidate.get("error") == error
                )
                if updated_at >= started_instant and (matches_keyboard or matches_failure):
                    return candidate
        record: dict = {
            "runId": run_id,
            "status": "deferred" if isinstance(exc, KeyboardInterrupt) else "failed",
            "reason": "interrupted" if isinstance(exc, KeyboardInterrupt) else None,
            "startedAt": started_at,
            "updatedAt": datetime.now(UTC).isoformat(),
            "seconds": round(time.monotonic() - started_monotonic, 3),
            "error": interrupted_error,
            "lastError": interrupted_error,
        }
        if status_write_error is not None:
            record["statusWriteError"] = status_write_error
        if status_read_error is not None:
            record["statusReadError"] = status_read_error
        return record
    except Exception as record_exc:
        return {
            "runId": run_id,
            "status": "deferred" if isinstance(exc, KeyboardInterrupt) else "failed",
            "reason": "interrupted" if isinstance(exc, KeyboardInterrupt) else None,
            "startedAt": started_at,
            "updatedAt": started_at,
            "seconds": 0.0,
            "error": interrupted_error,
            "lastError": interrupted_error,
            "statusRecordError": _format_exception(record_exc),
        }


def main() -> int:
    global _EMIT_PROGRESS_STDERR
    started_instant = datetime.now(UTC)
    started_at = started_instant.isoformat()
    started_monotonic = time.monotonic()
    run_id = _new_background_run_id(started_instant)
    status_emitted = False

    def emit_record_once(record: dict, exc: BaseException) -> None:
        nonlocal status_emitted
        if status_emitted:
            return
        status_emitted = True
        _emit_stdout_record_safely(record, exc)

    def emit_result_once(result: object) -> None:
        nonlocal status_emitted
        if status_emitted:
            return
        status_emitted = True
        _emit_stdout_result_safely(result, run_id=run_id)

    if _IMPORT_FAILURE is not None:
        if _is_background_argv(sys.argv[1:]) and not (
            isinstance(_IMPORT_FAILURE, SystemExit) and _IMPORT_FAILURE.code in (None, 0)
        ):
            record = _background_failure_record(
                None,
                _IMPORT_FAILURE,
                run_id=run_id,
                started_instant=started_instant,
                started_at=started_at,
                started_monotonic=started_monotonic,
            )
            emit_record_once(record, _IMPORT_FAILURE)
        raise _IMPORT_FAILURE

    parser = _BackupArgumentParser(description=__doc__)
    parser.add_argument("--repository", type=Path, required=True)
    parser.add_argument("--max-seconds", type=float, default=1800)
    parser.add_argument(
        "--progress-stderr",
        action="store_true",
        help="emit periodic JSON progress lines on stderr even in background mode",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    create = sub.add_parser("create")
    create.add_argument("--state-root", type=Path, required=True)
    create.add_argument("--label", default="manual")
    create.add_argument(
        "--artifact-encoding", choices=("physical", "logical", "sealed"), default="physical"
    )
    create.add_argument("--retain-for-service", type=Path)
    capture = sub.add_parser("checkpoint")
    capture.add_argument("--state-root", type=Path, required=True)
    capture.add_argument("--label", default="deployment")
    capture.add_argument("--wait-seconds", type=float, default=30)
    archive = sub.add_parser("archive-checkpoint")
    archive.add_argument("checkpoint_id")
    background = sub.add_parser("background")
    background.add_argument("--state-root", type=Path, required=True)
    background.add_argument("--service-root", type=Path)
    background.add_argument("--force", action="store_true")
    sub.add_parser("status")
    archive_import = sub.add_parser("import-archive")
    archive_import.add_argument("archive", type=Path)
    archive_import.add_argument("--max-bytes", type=int, default=64 * 1024**3)
    checkpoint_import = sub.add_parser("import-checkpoint")
    checkpoint_import.add_argument("directory", type=Path)
    checkpoint_import.add_argument("--retire", action="store_true")
    verify = sub.add_parser("verify")
    verify.add_argument("backup_id")
    restore = sub.add_parser("restore")
    restore.add_argument("backup_id")
    restore.add_argument("destination", type=Path)
    try:
        args = parser.parse_args()
    except BaseException as exc:
        if _is_background_argv(sys.argv[1:]) and not (
            isinstance(exc, SystemExit) and exc.code in (None, 0)
        ):
            record = _background_failure_record(
                None,
                exc,
                run_id=run_id,
                started_instant=started_instant,
                started_at=started_at,
                started_monotonic=started_monotonic,
                detail=parser.last_error,
            )
            emit_record_once(record, exc)
        raise
    previous_emit_progress = _EMIT_PROGRESS_STDERR
    _EMIT_PROGRESS_STDERR = (
        args.command != "background"
        or args.progress_stderr
        or _truthy_env("TRADING_MAX_BACKUP_STDERR_PROGRESS")
    )
    try:
        deadline = time.monotonic() + args.max_seconds
        last_report = float("-inf")
        last_phase = None

        def progress(details: dict) -> None:
            nonlocal last_report, last_phase
            if args.command == "import-checkpoint" and deployment_requested(
                args.repository.expanduser().resolve().parent.parent
            ):
                raise InterruptedError("checkpoint import yielded to deployment; rerun to resume")
            if (
                args.command == "background"
                and args.service_root
                and deployment_requested(args.service_root)
            ):
                raise InterruptedError(
                    "backup yielded to requested deployment; durable progress retained"
                )
            interval = 300.0 if args.command == "background" else 5.0
            if (
                details["phase"] != last_phase
                or time.monotonic() - last_report >= interval
                or details["phase"].endswith("published")
            ):
                report_progress(details)
                last_report = time.monotonic()
                last_phase = details["phase"]
            # Check between files and maintenance stages, never interrupt an atomic
            # publication or a journaled removal halfway through its write.
            # Background runs own an adaptive budget inside run_background().
            if args.command != "background" and time.monotonic() > deadline:
                raise TimeoutError("backup time budget exceeded; inspect progress before retrying")

        if args.command == "background":
            repository = None
            terminal_record: dict = {}
            try:
                if not 0 < args.max_seconds < float("inf"):
                    parser.error("--max-seconds must be finite and positive")
                repository = BackupRepository(args.repository, progress=progress)

                term_raised = False

                def interrupted(*_):
                    nonlocal term_raised
                    if term_raised:
                        return
                    term_raised = True
                    raise InterruptedError(
                        "background backup interrupted; durable progress retained"
                    )

                signal.signal(signal.SIGTERM, interrupted)

                def maintain(result):
                    if not args.service_root:
                        return None
                    maintenance = ServiceRetention(args.service_root, repository=repository)
                    if maintenance.repository.root != repository.root:
                        raise ValueError(
                            "managed backup must use this service's recovery repository"
                        )
                    return {
                        "retention": maintenance.maintain_repository(result["id"]),
                        "packing": nightly_packs(
                            maintenance.service,
                            args.state_root,
                            result["id"],
                            progress=repository.progress,
                            repository=repository,
                        ),
                        "storage": nightly_storage(maintenance.service, args.state_root),
                    }

                bg_kwargs: dict = {
                    "service": args.service_root,
                    "force": args.force,
                    "maintain": maintain,
                    "wait_for_deployment": 20,
                    "max_seconds": args.max_seconds,
                }
                with suppress(TypeError, ValueError):
                    params = inspect.signature(run_background).parameters
                    accepts_kwargs = any(
                        param.kind is inspect.Parameter.VAR_KEYWORD for param in params.values()
                    )
                    if accepts_kwargs or "run_id" in params:
                        bg_kwargs["run_id"] = run_id
                    if accepts_kwargs or "status_out" in params:
                        bg_kwargs["status_out"] = terminal_record
                result = run_background(repository, args.state_root, **bg_kwargs)
            except BaseException as exc:
                if isinstance(exc, SystemExit) and exc.code in (None, 0):
                    raise
                record = _background_failure_record(
                    repository,
                    exc,
                    run_id=run_id,
                    started_instant=started_instant,
                    started_at=started_at,
                    started_monotonic=started_monotonic,
                    detail=parser.last_error,
                    terminal_record=terminal_record,
                )
                emit_record_once(record, exc)
                raise
            if isinstance(result, dict) and result.get("status") == "failed":
                try:
                    if sys.stderr is not None:
                        print(
                            f"warning: background backup failed: {result.get('error') or 'unknown error'}",
                            file=sys.stderr,
                        )
                except Exception:
                    _discard_broken_stream("stderr", flush_first=False)
            emit_result_once(result)
            return 0

        if not 0 < args.max_seconds < float("inf"):
            parser.error("--max-seconds must be finite and positive")

        repository = BackupRepository(args.repository, progress=progress)
        if args.command == "status":
            path = repository.root / "background-status.json"
            result = json.loads(path.read_bytes()) if path.exists() else {"status": "not-started"}
        elif args.command == "checkpoint":
            result = checkpoint(
                repository, args.state_root, label=args.label, wait_seconds=args.wait_seconds
            )
        elif args.command == "archive-checkpoint":
            result = archive_checkpoint(repository, args.checkpoint_id)
        elif args.command == "create":
            maintenance = (
                ServiceRetention(args.retain_for_service) if args.retain_for_service else None
            )
            if maintenance and maintenance.repository.root != repository.root:
                raise ValueError("nightly retention must use this service's backup repository")
            result = repository.create(
                args.state_root, label=args.label, artifact_encoding=args.artifact_encoding
            )
            if maintenance:
                maintenance.repository.progress = progress
                try:
                    progress({"phase": "packing", "backupId": result["id"]})
                    result["packing"] = nightly_packs(
                        maintenance.service, args.state_root, result["id"], progress=progress
                    )
                    progress({"phase": "retention", "backupId": result["id"]})
                    result["retention"] = maintenance.maintain_repository(result["id"])
                finally:
                    # A blocked cleanup must not hide continuing capacity growth.
                    report_progress({"phase": "storage-census"})
                    result["storage"] = nightly_storage(maintenance.service, args.state_root)
        elif args.command == "import-archive":
            result = repository.import_archive(args.archive, max_bytes=args.max_bytes)
        elif args.command == "import-checkpoint":
            result = migrate_checkpoint(repository, args.directory, retire=args.retire)
        elif args.command == "verify":
            result = repository.verify(args.backup_id)
        else:
            result = repository.restore(args.backup_id, args.destination)
        print(json.dumps(result))
        return 0
    finally:
        _EMIT_PROGRESS_STDERR = previous_emit_progress


if __name__ == "__main__":
    if _is_background_argv(sys.argv[1:]):
        try:
            raise SystemExit(main())
        finally:
            _discard_broken_stream("stdout", force_detach=True)
            _discard_broken_stream("stderr", force_detach=True)
    raise SystemExit(main())
