"""A pre-upgrade copy around the first startup of a newer desktop runtime.

The caller holds runtime.lock and stops every owned child before rollback.
Never replace the workspace directory or its lock inode during recovery.
The copy is taken while no service runs, byte for byte, including SQLite WAL
files. It exists only until the upgrade commits or rolls back.
"""

from __future__ import annotations

import ctypes
import errno
import hashlib
import json
import os
import shutil
import sys
import time
import uuid
from pathlib import Path

from . import __version__
from .desktop_workspace import MANIFEST, WorkspaceError, _text, _version, read_manifest
from .infrastructure import SnapshotStore
from .infrastructure.durable_files import atomic_json, exclusive_lock, sync_directory

_PRESERVE = {"runtime.lock", "runtime-status.json", "logs", "secrets"}
_TERMINAL = {"committed", "rolled-back"}
# Journals written by releases before 1.97.16 restore from a recovery repository instead.
_FORMAT = "pre-upgrade-copy"
_COPY = "pre-upgrade"
_INVENTORY = "pre-upgrade.json"
_CLONE_NOFOLLOW = 0x0001


def _is_uuid(name: str) -> bool:
    try:
        return str(uuid.UUID(name)) == name
    except ValueError:
        return False


def _copy_file(source: str, target: str, check) -> str:
    """An APFS clone, or a plain copy where cloning is unavailable."""
    check()
    if sys.platform == "darwin":
        clone = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True).clonefile
        clone.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_int]
        clone.restype = ctypes.c_int
        if clone(os.fsencode(source), os.fsencode(target), _CLONE_NOFOLLOW) == 0:
            return target
        error = ctypes.get_errno()
        if error not in {errno.EXDEV, errno.ENOTSUP, errno.EINVAL}:
            raise OSError(error, os.strerror(error), source)
    shutil.copy2(source, target, follow_symlinks=False)
    return target


def _inventory(root: Path, check=None) -> dict[str, list]:
    """Every entry below root except the preserved top-level ones, with its digest or link."""
    entries: dict[str, list] = {}
    for directory, folders, files in os.walk(root):
        relative = Path(directory).relative_to(root)
        if relative == Path():
            folders[:] = [name for name in folders if name not in _PRESERVE]
            files = [name for name in files if name not in _PRESERVE]
        for name in folders + files:
            path = Path(directory, name)
            if path.is_symlink():
                entries[str(relative / name)] = ["link", str(path.readlink())]
            elif path.is_dir():
                entries[str(relative / name)] = ["folder", ""]
            else:
                if check:
                    check()
                with path.open("rb") as stream:
                    digest = hashlib.file_digest(stream, "sha256").hexdigest()
                entries[str(relative / name)] = ["file", digest]
    return entries


def _sync_tree(root: Path) -> None:
    for directory, _folders, files in os.walk(root):
        for name in files:
            path = Path(directory, name)
            if not path.is_symlink():
                descriptor = os.open(path, os.O_RDONLY)
                try:
                    os.fsync(descriptor)
                finally:
                    os.close(descriptor)
        sync_directory(Path(directory))


def recover_interrupted(root: Path, recovery: Path) -> None:
    """Recover before compatibility inspection, including a moved manifest."""
    if not recovery.exists():
        return
    if recovery.is_symlink() or not root.is_dir() or root.is_symlink():
        raise WorkspaceError(
            _text(
                "工作区或恢复目录无法识别。", "The workspace or recovery folder is not recognised."
            )
        )
    matches = []
    for folder in recovery.iterdir():
        try:
            uuid.UUID(folder.name)
        except ValueError:
            continue
        journal = folder / "transaction.json"
        if folder.is_symlink() or journal.is_symlink():
            raise WorkspaceError(
                _text("恢复记录不能是符号链接。", "The recovery record cannot be a symbolic link.")
            )
        if not journal.is_file() or journal.stat().st_size > 65536:
            continue
        value = json.loads(journal.read_text())
        if isinstance(value, dict) and value.get("root") == str(root.absolute()):
            matches.append(folder.name)
    if len(matches) > 1:
        raise WorkspaceError(
            _text(
                "这个目录有多个工作区恢复记录，未自动覆盖数据。",
                "This folder has several workspace recovery records. No data was overwritten.",
            )
        )
    if matches:
        upgrade = WorkspaceUpgrade(root, recovery, matches[0])
        value = upgrade.read()
        if value and value["phase"] not in _TERMINAL:
            # A folder removed after the initial check must not be recreated.
            with exclusive_lock(root / "runtime.lock", create_parent=False):
                upgrade.rollback()


class WorkspaceUpgrade:
    def __init__(self, root: Path, recovery: Path, workspace_id: str, *, progress=None):
        self.root = root.absolute()
        self.workspace_id = str(uuid.UUID(workspace_id))
        if self.workspace_id != workspace_id:
            raise WorkspaceError(
                _text("工作区标识无法识别。", "The workspace identifier is not recognised.")
            )
        if not recovery.is_absolute() or recovery.resolve() != recovery or recovery.is_symlink():
            raise WorkspaceError(
                _text(
                    "恢复目录必须是独立的本地目录。",
                    "The recovery folder must be a separate local folder.",
                )
            )
        self.home = recovery / self.workspace_id
        if self.home == self.root or self.home.is_relative_to(self.root):
            raise WorkspaceError(
                _text(
                    "恢复目录不能位于工作区内。",
                    "The recovery folder cannot be inside the workspace.",
                )
            )
        for path in (recovery, self.home):
            if path.exists() and (path.is_symlink() or not path.is_dir()):
                raise WorkspaceError(
                    _text(
                        "恢复目录不可用；原有数据未修改。",
                        "The recovery folder is unavailable. Existing data was not changed.",
                    )
                )
            path.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.journal = self.home / "transaction.json"
        self.progress = progress

    def read(self) -> dict | None:
        if not self.journal.exists():
            return None
        if self.journal.is_symlink() or self.journal.stat().st_size > 65536:
            raise WorkspaceError(
                _text(
                    "恢复记录无法识别；未覆盖数据。",
                    "The recovery record is not recognised. No data was overwritten.",
                )
            )
        value = json.loads(self.journal.read_text())
        if (
            isinstance(value, dict)
            and value.get("workspaceId") == self.workspace_id
            and value.get("phase") in _TERMINAL
            and value.get("root") != str(self.root)
        ):
            return None  # A completed workspace can be moved to another folder.
        if (
            not isinstance(value, dict)
            or value.get("schema") != 1
            or value.get("workspaceId") != self.workspace_id
            or value.get("root") != str(self.root)
            or value.get("phase") not in _TERMINAL | {"prepared", "evacuating", "restoring"}
        ):
            raise WorkspaceError(
                _text(
                    "恢复记录与工作区不匹配；未覆盖数据。",
                    "The recovery record does not match the workspace. No data was overwritten.",
                )
            )
        if str(uuid.UUID(value["transactionId"])) != value["transactionId"]:
            raise WorkspaceError(
                _text(
                    "恢复事务标识无法识别。",
                    "The recovery transaction identifier is not recognised.",
                )
            )
        if value["phase"] not in _TERMINAL and value.get("format") != _FORMAT:
            raise WorkspaceError(
                _text(
                    "这次升级由更早的 App 开始，请用那个 App 版本完成恢复。未移动数据。",
                    "An earlier App started this upgrade. Finish its recovery with that App version. No data was moved.",
                )
            )
        for name in value.get("entries", []):
            if not isinstance(name, str) or Path(name).name != name or name in {".", "..", ""}:
                raise WorkspaceError(
                    _text(
                        "恢复记录包含不安全的路径。", "The recovery record contains an unsafe path."
                    )
                )
            if name in _PRESERVE:
                raise WorkspaceError(
                    _text(
                        "恢复记录不能替换凭据或进程锁。",
                        "The recovery record cannot replace credentials or the process lock.",
                    )
                )
        return value

    def save(self, value: dict, phase: str) -> None:
        value["phase"] = phase
        atomic_json(self.journal, value)

    def transaction(self, transaction_id: str) -> Path:
        transaction = self.home / transaction_id
        if transaction.is_symlink():
            raise WorkspaceError(
                _text(
                    "恢复事务目录无法识别。", "The recovery transaction folder is not recognised."
                )
            )
        return transaction

    def check_recovery_volume(self) -> None:
        # Recovery uses atomic entry renames. Refuse an unsupported cross-volume
        # upgrade before migrations, rather than discovering EXDEV on rollback.
        if self.root.stat().st_dev != self.home.stat().st_dev:
            raise WorkspaceError(
                _text(
                    "工作区与恢复目录需要位于同一磁盘卷；本次操作未修改数据。",
                    "The workspace and recovery folder must be on the same volume. No data was changed.",
                )
            )

    def prepare(self) -> dict | None:
        """Recover an interrupted attempt first; capture before starting services."""
        previous = self.read()
        if previous and previous["phase"] not in _TERMINAL:
            self.rollback()
        # No transaction is open here. Copies and inventories left by a killed capture
        # or commit are unused.
        for transaction in self.home.iterdir():
            if not _is_uuid(transaction.name) or transaction.is_symlink():
                continue
            leftover = transaction / _COPY
            if leftover.is_dir() and not leftover.is_symlink():
                shutil.rmtree(leftover)
            (transaction / _INVENTORY).unlink(missing_ok=True)
        manifest = read_manifest(self.root)
        if manifest["id"] != self.workspace_id:
            raise WorkspaceError(
                _text(
                    "工作区标识已变化；未启动服务。",
                    "The workspace identifier changed. The service was not started.",
                )
            )
        if _version(manifest["app_version"]) == _version(__version__):
            return None
        # No database exists until the first API startup. This empty folder has
        # nothing to migrate and the identity remains unchanged on failure.
        if not (self.root / "trading_max.db").exists():
            return None
        self.check_recovery_volume()
        # APFS clones share blocks. A filesystem without clones copies every file in full.
        required = sum(
            path.lstat().st_size
            for path in self.root.rglob("*")
            if path.relative_to(self.root).parts[0] not in _PRESERVE
        )
        if shutil.disk_usage(self.home).free < required + 64 * 1024**2:
            raise WorkspaceError(
                _text(
                    "磁盘空间不足以保存升级前副本。原有数据未修改。",
                    "There is not enough disk space for the pre-upgrade copy. Existing data was not changed.",
                )
            )
        # The supervisor only commits a workspace that already had a published
        # snapshot once the new version reports it ready with a healthy worker.
        latest = SnapshotStore(self.root).latest(verify_artifacts=False)
        deadline = time.monotonic() + 300

        def check() -> None:
            # copytree collects OSErrors and keeps copying. WorkspaceError stops it at once.
            if time.monotonic() > deadline:
                raise WorkspaceError(
                    _text(
                        "保存升级前副本超过 5 分钟。原有数据未修改，请稍后重试。",
                        "Saving the pre-upgrade copy took more than 5 minutes. Existing data was not changed. Try again later.",
                    )
                )

        def copy_file(source: str, target: str) -> str:
            return _copy_file(source, target, check)

        transaction_id = str(uuid.uuid4())
        transaction = self.home / transaction_id
        copy = transaction / _COPY
        copy.mkdir(parents=True, mode=0o700)
        try:
            for entry in sorted(self.root.iterdir()):
                if entry.name in _PRESERVE:
                    continue
                if self.progress:
                    self.progress({"phase": "copying", "entry": entry.name})
                if entry.is_dir() and not entry.is_symlink():
                    shutil.copytree(
                        entry, copy / entry.name, symlinks=True, copy_function=copy_file
                    )
                else:
                    copy_file(str(entry), str(copy / entry.name))
            _sync_tree(copy)
            atomic_json(transaction / _INVENTORY, {"entries": _inventory(copy, check)})
            sync_directory(self.home)
            check()
        except BaseException:
            shutil.rmtree(transaction, ignore_errors=True)
            raise
        value = {
            "schema": 1,
            "format": _FORMAT,
            "workspaceId": self.workspace_id,
            "root": str(self.root),
            "transactionId": transaction_id,
            "fromVersion": manifest["app_version"],
            "toVersion": __version__,
            "snapshotRunId": latest.manifest.run_id if latest else None,
        }
        self.save(value, "prepared")
        return value

    def commit(self) -> None:
        value = self.read()
        if not value or value["phase"] in _TERMINAL:
            return
        if value["phase"] != "prepared":
            raise WorkspaceError(
                _text(
                    "恢复尚未完成，不能确认升级。",
                    "Recovery has not finished, so the upgrade cannot be confirmed.",
                )
            )
        manifest = read_manifest(self.root)
        if manifest["id"] != self.workspace_id or value["toVersion"] != __version__:
            raise WorkspaceError(
                _text("升级版本或工作区已变化。", "The upgrade version or workspace changed.")
            )
        manifest["app_version"] = __version__
        atomic_json(self.root / MANIFEST, manifest)
        self.save(value, "committed")
        transaction = self.transaction(value["transactionId"])
        shutil.rmtree(transaction / _COPY)
        (transaction / _INVENTORY).unlink()

    def rollback(self) -> bool:
        value = self.read()
        if not value or value["phase"] in _TERMINAL:
            return False
        self.check_recovery_volume()
        current_manifest = self.root / MANIFEST
        if current_manifest.is_symlink():
            raise WorkspaceError(
                _text(
                    "工作区标记不能是符号链接；未恢复数据。",
                    "The workspace marker cannot be a symbolic link. No data was restored.",
                )
            )
        if current_manifest.exists():
            if current_manifest.stat().st_size > 8192:
                raise WorkspaceError(
                    _text(
                        "工作区标记无法识别；未恢复数据。",
                        "The workspace marker is not recognised. No data was restored.",
                    )
                )
            identity = json.loads(current_manifest.read_text())
            if not isinstance(identity, dict) or identity.get("id") != self.workspace_id:
                raise WorkspaceError(
                    _text(
                        "这个目录已变成另一工作区；未恢复或覆盖数据。",
                        "This folder is now another workspace. No data was restored or overwritten.",
                    )
                )
        elif value["phase"] == "prepared":
            raise WorkspaceError(
                _text(
                    "原工作区标记已丢失；未自动覆盖数据。",
                    "The original workspace marker is missing. No data was overwritten.",
                )
            )
        transaction = self.transaction(value["transactionId"])
        transaction.mkdir(mode=0o700, exist_ok=True)
        copy = transaction / _COPY
        inventory = transaction / _INVENTORY
        failed = transaction / "failed-start"
        for path in (copy, inventory, failed):
            if path.is_symlink():
                raise WorkspaceError(
                    _text(
                        "恢复事务目录包含符号链接。",
                        "The recovery transaction folder contains symbolic links.",
                    )
                )
        # Every resumed phase checks the copy before moving anything. While restoring,
        # the entries already moved back count together with those still in the copy.
        captured = json.loads(inventory.read_text())["entries"] if inventory.is_file() else None
        available = _inventory(copy) if copy.is_dir() else {}
        if value["phase"] == "restoring":
            restored = _inventory(self.root)
            if restored.keys() & available.keys():
                raise WorkspaceError(
                    _text(
                        "原目录出现新数据；未覆盖这些文件。",
                        "New data appeared in the original folder. Those files were not overwritten.",
                    )
                )
            available |= restored
        if available != captured:
            raise WorkspaceError(
                _text(
                    "升级前副本缺失或不完整。未覆盖数据。",
                    "The pre-upgrade copy is missing or incomplete. No data was overwritten.",
                )
            )
        if value["phase"] == "prepared":
            old_manifest = json.loads((copy / MANIFEST).read_text())
            if old_manifest.get("id") != self.workspace_id:
                raise WorkspaceError(
                    _text(
                        "升级前副本的工作区标识不匹配。未覆盖数据。",
                        "The pre-upgrade copy belongs to another workspace. No data was overwritten.",
                    )
                )
            failed.mkdir(mode=0o700, exist_ok=True)
            value["entries"] = sorted(
                p.name for p in self.root.iterdir() if p.name not in _PRESERVE
            )
            self.save(value, "evacuating")
        if value["phase"] == "evacuating":
            for name in value["entries"]:
                source, target = self.root / name, failed / name
                if source.exists() or source.is_symlink():
                    if target.exists() or target.is_symlink():
                        raise WorkspaceError(
                            _text(
                                "恢复目录出现冲突；已保留两份数据。",
                                "The recovery folder has a conflict. Both copies of the data were kept.",
                            )
                        )
                    source.rename(target)
                    sync_directory(self.root)
                    sync_directory(failed)
                elif not target.exists():
                    raise WorkspaceError(
                        _text(
                            "恢复中缺少待保留数据；未继续覆盖。",
                            "Data to keep is missing from the recovery. Overwriting stopped.",
                        )
                    )
            self.save(value, "restoring")
        if value["phase"] == "restoring":
            for source in sorted(copy.iterdir()):
                if source.name in _PRESERVE:
                    continue
                target = self.root / source.name
                if target.exists() or target.is_symlink():
                    raise WorkspaceError(
                        _text(
                            "原目录出现新数据；未覆盖这些文件。",
                            "New data appeared in the original folder. Those files were not overwritten.",
                        )
                    )
                source.rename(target)
                sync_directory(copy)
                sync_directory(self.root)
            if _inventory(self.root) != captured:
                raise WorkspaceError(
                    _text(
                        "还原后的工作区和升级前副本不一致。失败启动的数据已保留。",
                        "The restored workspace does not match the pre-upgrade copy. Data from the failed start was kept.",
                    )
                )
            self.save(value, "rolled-back")
            # The copy is now back in place. Keep the failed-start files for diagnosis.
            shutil.rmtree(copy)
            inventory.unlink()
        return True
