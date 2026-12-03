"""Tests for the desktop payload SQLite version gate and supervisor reporting."""

import hashlib
import importlib.util
import io
import json
import platform
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
SCRIPTS = ROOT / "apps/desktop/scripts"
for import_path in (SCRIPTS, ROOT / "backend/src"):
    if str(import_path) not in sys.path:
        sys.path.insert(0, str(import_path))

import prepare_payload  # noqa: E402
from trading_max.infrastructure import sqlite_version  # noqa: E402

SPEC = importlib.util.spec_from_file_location("desktop_supervisor", SCRIPTS / "supervisor.py")
supervisor = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(supervisor)

SAFE_SOURCE_ID = "2026-04-09 00:00:00 synthetic-3531-source-id"
AFFECTED_SOURCE_ID = "2025-07-30 19:33:53 synthetic-3504-source-id"
OFFICIAL_3446_BACKPORT_ID = (
    "2026-03-05 01:38:19 863c171b76cd36e0c71662d4a50d84da531cc7fbead893d02459577febdf6396"
)
OFFICIAL_3507_BACKPORT_ID = (
    "2026-03-05 01:44:06 c7facf7ac58d2cdac619a2da838c5fd5c5270f52b3458c7881b5a4fca1ca4791"
)


def _write_fake_python(
    path: Path, probe_output: str, *, version_output: str = "Python 3.12.13"
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "--version" ]; then\n'
        f"  printf '%s\\n' {version_output!r}\n"
        "  exit 0\n"
        "fi\n"
        f"printf '%s\\n' {probe_output!r}\n",
        encoding="utf-8",
    )
    path.chmod(0o755)
    return path


def _fingerprint(root: Path) -> dict[str, object]:
    result: dict[str, object] = {}
    for path in sorted(root.rglob("*")):
        rel = str(path.relative_to(root))
        if path.is_symlink():
            result[rel] = ("link", str(path.readlink()))
        elif path.is_dir():
            result[rel] = ("dir",)
        elif path.is_file():
            result[rel] = (
                "file",
                hashlib.sha256(path.read_bytes()).hexdigest(),
                path.stat().st_mode & 0o777,
            )
    return result


def _prepare_fake_repo(fake_root: Path, desktop: Path) -> None:
    (desktop / "scripts").mkdir(parents=True, exist_ok=True)
    for script_name in ("supervisor.py", "preview_data.py", "node-launcher.cjs"):
        (desktop / "scripts" / script_name).write_text("synthetic\n")

    for directory in (
        "backend/src/trading_max",
        "backend/migrations",
        "services/api/trading_max_api",
        "apps/web/.next/standalone",
    ):
        (fake_root / directory).mkdir(parents=True, exist_ok=True)
    (fake_root / "backend/src/trading_max/synthesis/_pi").mkdir(parents=True, exist_ok=True)
    (fake_root / "services/__init__.py").write_text("")
    (fake_root / "services/api/__init__.py").write_text("")
    (fake_root / "VERSION").write_text("1.97.6\n")
    (fake_root / "LICENSE").write_text("Apache-2.0\n")
    (fake_root / "apps/web/.next/standalone/server.js").write_text(
        "process.env.__NEXT_PRIVATE_STANDALONE_CONFIG = JSON.stringify(nextConfig)\n"
    )


class DesktopSqliteGateTests(unittest.TestCase):
    def test_payload_gate_covers_pass_fail_backport_and_unparsable(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            safe = _write_fake_python(
                root / "safe/bin/python3.12",
                '{"version":"3.51.3","source_id":"' + SAFE_SOURCE_ID + '"}',
            )
            passed = prepare_payload.validate_payload_python_sqlite(safe)
            self.assertTrue(passed.allowed)
            self.assertEqual(passed.status, "ok")

            affected = _write_fake_python(
                root / "affected/bin/python3.12",
                '{"version":"3.50.4","source_id":"' + AFFECTED_SOURCE_ID + '"}',
            )
            with self.assertRaises(SystemExit) as err:
                prepare_payload.validate_payload_python_sqlite(affected)
            self.assertIn("3.50.4", str(err.exception))
            self.assertNotIn("\n", str(err.exception))

            for version, official_id in (
                ("3.44.6", OFFICIAL_3446_BACKPORT_ID),
                ("3.50.7", OFFICIAL_3507_BACKPORT_ID),
            ):
                backport = _write_fake_python(
                    root / f"backport-{version}/bin/python3.12",
                    '{"version":"' + version + '","source_id":"' + official_id + '"}',
                )
                allowed = prepare_payload.validate_payload_python_sqlite(backport)
                self.assertTrue(allowed.allowed)
                self.assertEqual(allowed.status, "backport")

                unknown_backport = _write_fake_python(
                    root / f"unknown-{version}/bin/python3.12",
                    '{"version":"' + version + '","source_id":"unlisted-source-id"}',
                )
                with self.assertRaises(SystemExit):
                    prepare_payload.validate_payload_python_sqlite(unknown_backport)

            unparsable = _write_fake_python(
                root / "unparsable/bin/python3.12",
                '{"version":"not-a-version","source_id":"' + OFFICIAL_3507_BACKPORT_ID + '"}',
            )
            with self.assertRaises(SystemExit) as bad_err:
                prepare_payload.validate_payload_python_sqlite(unparsable)
            self.assertIn("unparsable", str(bad_err.exception))
            self.assertNotIn("\n", str(bad_err.exception))

    def test_payload_gate_executes_real_interpreter_subprocess(self):
        actual = sqlite_version.get_sqlite_runtime_info()
        executable = Path(sys.executable)
        if actual.allowed:
            info = prepare_payload.validate_payload_python_sqlite(executable)
            self.assertEqual(info, actual)
        else:
            with self.assertRaises(SystemExit) as err:
                prepare_payload.validate_payload_python_sqlite(executable)
            message = str(err.exception)
            self.assertIn(actual.version, message)
            self.assertIn(actual.source_id, message)
            self.assertNotIn("sqlite_source_id", message)
            self.assertNotIn("\n", message)

    def test_prepare_payload_main_rejects_affected_python_before_touching_payload(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            desktop = root / "apps/desktop"
            payload = desktop / "payload"
            payload.mkdir(parents=True)
            (payload / ".build-payload").write_text("existing\n")
            (payload / "marker.txt").write_text("keep me")

            python_home = root / "cpython"
            _write_fake_python(
                python_home / "bin/python3.12",
                '{"version":"3.50.4","source_id":"' + AFFECTED_SOURCE_ID + '"}',
            )
            node = root / "node"
            node.write_text("#!/bin/sh\nprintf 'v22.22.2\\n'\n")
            node.chmod(0o755)

            with (
                patch.object(prepare_payload, "DESKTOP", desktop),
                patch.object(sys, "platform", "darwin"),
                patch.object(platform, "machine", return_value="arm64"),
                patch.object(prepare_payload, "run") as run,
                patch.object(
                    sys,
                    "argv",
                    ["prepare_payload.py", "--python-home", str(python_home), "--node", str(node)],
                ),
                self.assertRaises(SystemExit) as err,
            ):
                prepare_payload.main()
            self.assertIn("3.50.4", str(err.exception))
            run.assert_not_called()
            self.assertEqual((payload / "marker.txt").read_text(), "keep me")

    def test_prepare_payload_main_writes_sqlite_metadata_to_build_info(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            desktop = root / "apps/desktop"
            fake_root = root / "repo"
            _prepare_fake_repo(fake_root, desktop)

            python_home = root / "cpython"
            _write_fake_python(
                python_home / "bin/python3.12",
                '{"version":"3.53.1","source_id":"' + SAFE_SOURCE_ID + '"}',
            )
            node = root / "node/bin/node"
            node.parent.mkdir(parents=True)
            node.write_text("#!/bin/sh\nprintf 'v22.22.2\\n'\n")
            node.chmod(0o755)
            (root / "node/LICENSE").write_text("MIT\n")

            with (
                patch.object(prepare_payload, "ROOT", fake_root),
                patch.object(prepare_payload, "DESKTOP", desktop),
                patch.object(sys, "platform", "darwin"),
                patch.object(platform, "machine", return_value="arm64"),
                patch.object(prepare_payload, "install_python_dependencies"),
                patch.object(prepare_payload, "install_pi_dependencies"),
                patch.object(prepare_payload, "run"),
                patch.object(
                    prepare_payload.subprocess,
                    "check_output",
                    side_effect=lambda cmd, **_kwargs: (
                        "v22.22.2\n"
                        if str(cmd[0]).endswith("node")
                        else "Python 3.12.13\n"
                        if str(cmd[0]).endswith("python3.12")
                        else "deadbeef\n"
                    ),
                ),
                patch.object(
                    sys,
                    "argv",
                    ["prepare_payload.py", "--python-home", str(python_home), "--node", str(node)],
                ),
            ):
                prepare_payload.main()

            build_info = json.loads((desktop / "payload/build-info.json").read_text())
            self.assertEqual(build_info["sqlite_version"], "3.53.1")
            self.assertEqual(build_info["sqlite_source_id"], SAFE_SOURCE_ID)
            self.assertTrue(build_info["sqlite"]["allowed"])
            self.assertEqual(build_info["sqlite"]["status"], "ok")
            self.assertEqual(list(desktop.glob(".payload-staging-*")), [])

    def test_failing_second_gate_leaves_old_payload_fingerprint_identical(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            desktop = root / "apps/desktop"
            fake_root = root / "repo"
            _prepare_fake_repo(fake_root, desktop)

            payload = desktop / "payload"
            (payload / "python/bin").mkdir(parents=True)
            (payload / ".build-payload").write_text("generated desktop runtime payload\n")
            (payload / "python/bin/python3.12").write_text("old-python\n")
            (payload / "python/bin/python3").symlink_to("python3.12")
            (payload / "node").write_text("old-node\n")
            (payload / "build-info.json").write_text('{"product_version":"1.97.5"}\n')
            before = _fingerprint(payload)

            python_home = root / "cpython"
            source_python = python_home / "bin/python3.12"
            source_python.parent.mkdir(parents=True)
            # First gate inspects python_home directly (3.53.1); second gate inspects the
            # copied staged interpreter (3.50.4).
            source_python.write_text(
                "#!/bin/sh\n"
                'if [ "$1" = "--version" ]; then\n'
                "  printf 'Python 3.12.13\\n'\n"
                "  exit 0\n"
                "fi\n"
                f'if [ "$0" = {str(source_python)!r} ]; then\n'
                f'  printf \'%s\\n\' \'{{"version":"3.53.1","source_id":"{SAFE_SOURCE_ID}"}}\'\n'
                "else\n"
                f'  printf \'%s\\n\' \'{{"version":"3.50.4","source_id":"{AFFECTED_SOURCE_ID}"}}\'\n'
                "fi\n",
                encoding="utf-8",
            )
            source_python.chmod(0o755)
            node = root / "node/bin/node"
            node.parent.mkdir(parents=True)
            node.write_text("#!/bin/sh\nprintf 'v22.22.2\\n'\n")
            node.chmod(0o755)
            (root / "node/LICENSE").write_text("MIT\n")

            with (
                patch.object(prepare_payload, "ROOT", fake_root),
                patch.object(prepare_payload, "DESKTOP", desktop),
                patch.object(sys, "platform", "darwin"),
                patch.object(platform, "machine", return_value="arm64"),
                patch.object(prepare_payload, "install_python_dependencies"),
                patch.object(prepare_payload, "install_pi_dependencies"),
                patch.object(prepare_payload, "run"),
                patch.object(
                    prepare_payload.subprocess,
                    "check_output",
                    side_effect=lambda cmd, **_kwargs: (
                        "v22.22.2\n"
                        if str(cmd[0]).endswith("node")
                        else "Python 3.12.13\n"
                        if str(cmd[0]).endswith("python3.12")
                        else "deadbeef\n"
                    ),
                ),
                patch.object(
                    sys,
                    "argv",
                    ["prepare_payload.py", "--python-home", str(python_home), "--node", str(node)],
                ),
                self.assertRaises(SystemExit) as err,
            ):
                prepare_payload.main()

            self.assertIn("3.50.4", str(err.exception))
            self.assertEqual(_fingerprint(payload), before)
            self.assertEqual(list(desktop.glob(".payload-staging-*")), [])

    def test_failed_swap_recovers_old_payload_fingerprint(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            desktop = root / "apps/desktop"
            fake_root = root / "repo"
            _prepare_fake_repo(fake_root, desktop)

            payload = desktop / "payload"
            (payload / "python/bin").mkdir(parents=True)
            (payload / ".build-payload").write_text("generated desktop runtime payload\n")
            (payload / "python/bin/python3.12").write_text("old-python\n")
            (payload / "build-info.json").write_text('{"product_version":"1.97.5"}\n')
            before = _fingerprint(payload)

            python_home = root / "cpython"
            _write_fake_python(
                python_home / "bin/python3.12",
                '{"version":"3.53.1","source_id":"' + SAFE_SOURCE_ID + '"}',
            )
            node = root / "node/bin/node"
            node.parent.mkdir(parents=True)
            node.write_text("#!/bin/sh\nprintf 'v22.22.2\\n'\n")
            node.chmod(0o755)
            (root / "node/LICENSE").write_text("MIT\n")

            real_rename = Path.rename

            def fail_staged_promote(self_path: Path, target: Path):
                if self_path.name == "payload" and target == payload:
                    raise OSError("simulated swap failure")
                return real_rename(self_path, target)

            with (
                patch.object(prepare_payload, "ROOT", fake_root),
                patch.object(prepare_payload, "DESKTOP", desktop),
                patch.object(sys, "platform", "darwin"),
                patch.object(platform, "machine", return_value="arm64"),
                patch.object(prepare_payload, "install_python_dependencies"),
                patch.object(prepare_payload, "install_pi_dependencies"),
                patch.object(prepare_payload, "run"),
                patch.object(
                    prepare_payload.subprocess,
                    "check_output",
                    side_effect=lambda cmd, **_kwargs: (
                        "v22.22.2\n"
                        if str(cmd[0]).endswith("node")
                        else "Python 3.12.13\n"
                        if str(cmd[0]).endswith("python3.12")
                        else "deadbeef\n"
                    ),
                ),
                patch.object(Path, "rename", fail_staged_promote),
                patch.object(
                    sys,
                    "argv",
                    ["prepare_payload.py", "--python-home", str(python_home), "--node", str(node)],
                ),
                self.assertRaises(OSError),
            ):
                prepare_payload.main()

            self.assertEqual(_fingerprint(payload), before)
            self.assertEqual(list(desktop.glob(".payload-staging-*")), [])

    def test_gitignore_covers_payload_staging_and_previous_payload_recovers(self):
        git = shutil.which("git")
        self.assertIsNotNone(git)
        for candidate in (
            "apps/desktop/.payload-staging-interrupted/payload/python/bin/python3.12",
            "apps/desktop/.payload-staging-interrupted/previous-payload/python/bin/python3.12",
            "apps/desktop/.payload.lock",
        ):
            ignored = subprocess.run(  # noqa: S603 - fixed git check-ignore invocation in test
                [git, "check-ignore", "-q", candidate],
                cwd=ROOT,
                check=False,
            )
            self.assertEqual(ignored.returncode, 0, candidate)

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            desktop = root / "apps/desktop"
            fake_root = root / "repo"
            _prepare_fake_repo(fake_root, desktop)

            staging_dir = desktop / ".payload-staging-interrupted"
            previous = staging_dir / "previous-payload"
            (previous / "python/bin").mkdir(parents=True)
            (previous / ".build-payload").write_text("generated desktop runtime payload\n")
            (previous / "python/bin/python3.12").write_text("old-python\n")
            (previous / "build-info.json").write_text('{"product_version":"1.97.5"}\n')
            expected_before = _fingerprint(previous)

            # Simulate an interrupted swap where payload is missing and old payload is in
            # previous-payload, then retry with an affected interpreter: recovery must restore
            # the old payload before failing the gate.
            affected_home = root / "affected-cpython"
            _write_fake_python(
                affected_home / "bin/python3.12",
                '{"version":"3.50.4","source_id":"' + AFFECTED_SOURCE_ID + '"}',
            )
            node = root / "node/bin/node"
            node.parent.mkdir(parents=True)
            node.write_text("#!/bin/sh\nprintf 'v22.22.2\\n'\n")
            node.chmod(0o755)
            (root / "node/LICENSE").write_text("MIT\n")

            with (
                patch.object(prepare_payload, "ROOT", fake_root),
                patch.object(prepare_payload, "DESKTOP", desktop),
                patch.object(sys, "platform", "darwin"),
                patch.object(platform, "machine", return_value="arm64"),
                patch.object(
                    sys,
                    "argv",
                    [
                        "prepare_payload.py",
                        "--python-home",
                        str(affected_home),
                        "--node",
                        str(node),
                    ],
                ),
                self.assertRaises(SystemExit) as err,
            ):
                prepare_payload.main()
            self.assertIn("3.50.4", str(err.exception))
            self.assertEqual(_fingerprint(desktop / "payload"), expected_before)
            self.assertEqual(list(desktop.glob(".payload-staging-*")), [])

            # Multiple ambiguous previous-payload directories must not be deleted silently.
            first_staging = desktop / ".payload-staging-one"
            first_staging.mkdir()
            (desktop / "payload").rename(first_staging / "previous-payload")
            second_backup = desktop / ".payload-staging-two/previous-payload"
            second_backup.mkdir(parents=True)
            (second_backup / ".build-payload").write_text("generated desktop runtime payload\n")
            with self.assertRaises(SystemExit) as multi_err:
                prepare_payload.recover_interrupted_payload(desktop, desktop / "payload")
            self.assertIn("Multiple interrupted previous-payload", str(multi_err.exception))
            self.assertTrue((first_staging / "previous-payload").is_dir())
            self.assertTrue(second_backup.is_dir())

            # Removing the duplicate leaves a single recognisable previous-payload that a valid
            # rebuild restores and then replaces cleanly.
            shutil.rmtree(second_backup.parent)
            safe_home = root / "safe-cpython"
            _write_fake_python(
                safe_home / "bin/python3.12",
                '{"version":"3.53.1","source_id":"' + SAFE_SOURCE_ID + '"}',
            )
            with (
                patch.object(prepare_payload, "ROOT", fake_root),
                patch.object(prepare_payload, "DESKTOP", desktop),
                patch.object(sys, "platform", "darwin"),
                patch.object(platform, "machine", return_value="arm64"),
                patch.object(prepare_payload, "install_python_dependencies"),
                patch.object(prepare_payload, "install_pi_dependencies"),
                patch.object(prepare_payload, "run"),
                patch.object(
                    prepare_payload.subprocess,
                    "check_output",
                    side_effect=lambda cmd, **_kwargs: (
                        "v22.22.2\n"
                        if str(cmd[0]).endswith("node")
                        else "Python 3.12.13\n"
                        if str(cmd[0]).endswith("python3.12")
                        else "deadbeef\n"
                    ),
                ),
                patch.object(
                    sys,
                    "argv",
                    [
                        "prepare_payload.py",
                        "--python-home",
                        str(safe_home),
                        "--node",
                        str(node),
                    ],
                ),
            ):
                prepare_payload.main()
            self.assertTrue((desktop / "payload/build-info.json").is_file())
            self.assertEqual(list(desktop.glob(".payload-staging-*")), [])

    def test_empty_payload_placeholder_restores_recognisable_previous_payload_and_preserves_ambiguous_or_unmarked(
        self,
    ):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            desktop = root / "apps/desktop"
            fake_root = root / "repo"
            _prepare_fake_repo(fake_root, desktop)

            payload = desktop / "payload"
            payload.mkdir(parents=True)

            # Single recognisable previous-payload behind an empty payload/ (such as CI mkdir -p)
            # must be restored before any staging cleanup, even if the subsequent gate rejects.
            staging_dir = desktop / ".payload-staging-interrupted"
            previous = staging_dir / "previous-payload"
            (previous / "python/bin").mkdir(parents=True)
            (previous / ".build-payload").write_text("generated desktop runtime payload\n")
            (previous / "python/bin/python3.12").write_text("old-python\n")
            (previous / "build-info.json").write_text('{"product_version":"1.97.5"}\n')
            expected_before = _fingerprint(previous)

            affected_home = root / "affected-cpython"
            _write_fake_python(
                affected_home / "bin/python3.12",
                '{"version":"3.50.4","source_id":"' + AFFECTED_SOURCE_ID + '"}',
            )
            node = root / "node/bin/node"
            node.parent.mkdir(parents=True)
            node.write_text("#!/bin/sh\nprintf 'v22.22.2\\n'\n")
            node.chmod(0o755)
            (root / "node/LICENSE").write_text("MIT\n")

            with (
                patch.object(prepare_payload, "ROOT", fake_root),
                patch.object(prepare_payload, "DESKTOP", desktop),
                patch.object(sys, "platform", "darwin"),
                patch.object(platform, "machine", return_value="arm64"),
                patch.object(
                    sys,
                    "argv",
                    [
                        "prepare_payload.py",
                        "--python-home",
                        str(affected_home),
                        "--node",
                        str(node),
                    ],
                ),
                self.assertRaises(SystemExit) as err,
            ):
                prepare_payload.main()
            self.assertIn("3.50.4", str(err.exception))
            self.assertEqual(_fingerprint(payload), expected_before)
            self.assertEqual(list(desktop.glob(".payload-staging-*")), [])

            # Empty payload/ + unmarked non-empty previous-payload must fail and preserve both.
            shutil.rmtree(payload)
            payload.mkdir()
            unmarked_staging = desktop / ".payload-staging-unmarked"
            unmarked_backup = unmarked_staging / "previous-payload"
            unmarked_backup.mkdir(parents=True)
            (unmarked_backup / "unknown.txt").write_text("keep-unmarked\n")
            with self.assertRaises(SystemExit) as unmarked_err:
                prepare_payload.recover_interrupted_payload(desktop, payload)
            self.assertIn("unmarked previous-payload", str(unmarked_err.exception))
            self.assertTrue(payload.is_dir())
            self.assertEqual(list(payload.iterdir()), [])
            self.assertEqual((unmarked_backup / "unknown.txt").read_text(), "keep-unmarked\n")

            # Empty payload/ + multiple previous-payload copies must fail and preserve all copies.
            shutil.rmtree(unmarked_staging)
            first_backup = desktop / ".payload-staging-one/previous-payload"
            second_backup = desktop / ".payload-staging-two/previous-payload"
            for candidate, label in ((first_backup, "one"), (second_backup, "two")):
                candidate.mkdir(parents=True)
                (candidate / ".build-payload").write_text("generated desktop runtime payload\n")
                (candidate / "marker.txt").write_text(label)
            with self.assertRaises(SystemExit) as multi_err:
                prepare_payload.recover_interrupted_payload(desktop, payload)
            self.assertIn("Multiple interrupted previous-payload", str(multi_err.exception))
            self.assertTrue(payload.is_dir())
            self.assertEqual(list(payload.iterdir()), [])
            self.assertEqual((first_backup / "marker.txt").read_text(), "one")
            self.assertEqual((second_backup / "marker.txt").read_text(), "two")

            # Empty payload/ + stale staging without previous-payload cleans stale staging safely.
            shutil.rmtree(first_backup.parent)
            shutil.rmtree(second_backup.parent)
            (desktop / ".payload-staging-stale/payload").mkdir(parents=True)
            self.assertFalse(prepare_payload.recover_interrupted_payload(desktop, payload))
            self.assertTrue(payload.is_dir())
            self.assertEqual(list(payload.iterdir()), [])
            self.assertEqual(list(desktop.glob(".payload-staging-*")), [])

    def test_concurrent_main_callers_preserve_active_staging_and_cross_process_lock_blocks(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            desktop = root / "apps/desktop"
            fake_root = root / "repo"
            _prepare_fake_repo(fake_root, desktop)

            python_home = root / "cpython"
            _write_fake_python(
                python_home / "bin/python3.12",
                '{"version":"3.53.1","source_id":"' + SAFE_SOURCE_ID + '"}',
            )
            node = root / "node/bin/node"
            node.parent.mkdir(parents=True)
            node.write_text("#!/bin/sh\nprintf 'v22.22.2\\n'\n")
            node.chmod(0o755)
            (root / "node/LICENSE").write_text("MIT\n")

            entered_staging = threading.Event()
            allow_finish = threading.Event()
            first_errors: list[BaseException] = []
            second_errors: list[BaseException] = []

            def paused_install_python_deps(python_exe: Path, _site: Path, _req: Path) -> None:
                staged_dir = python_exe.parents[2]
                (staged_dir / "in-progress-marker.txt").write_text("caller-one-active\n")
                entered_staging.set()
                if not allow_finish.wait(timeout=10):
                    raise TimeoutError("timed out waiting for concurrent caller check")
                # Must not have been deleted by the second caller while paused.
                self.assertEqual(
                    (staged_dir / "in-progress-marker.txt").read_text(),
                    "caller-one-active\n",
                )

            def run_caller(errors: list[BaseException]) -> None:
                try:
                    prepare_payload.main()
                except BaseException as exc:
                    errors.append(exc)

            with (
                patch.object(prepare_payload, "ROOT", fake_root),
                patch.object(prepare_payload, "DESKTOP", desktop),
                patch.object(sys, "platform", "darwin"),
                patch.object(platform, "machine", return_value="arm64"),
                patch.object(
                    prepare_payload,
                    "install_python_dependencies",
                    side_effect=paused_install_python_deps,
                ),
                patch.object(prepare_payload, "install_pi_dependencies"),
                patch.object(prepare_payload, "run"),
                patch.object(
                    prepare_payload.subprocess,
                    "check_output",
                    side_effect=lambda cmd, **_kwargs: (
                        "v22.22.2\n"
                        if str(cmd[0]).endswith("node")
                        else "Python 3.12.13\n"
                        if str(cmd[0]).endswith("python3.12")
                        else "deadbeef\n"
                    ),
                ),
                patch.object(
                    sys,
                    "argv",
                    ["prepare_payload.py", "--python-home", str(python_home), "--node", str(node)],
                ),
            ):
                caller1 = threading.Thread(target=run_caller, args=(first_errors,))
                caller1.start()
                self.assertTrue(entered_staging.wait(timeout=10))

                active_staging = list(desktop.glob(".payload-staging-*"))
                self.assertEqual(len(active_staging), 1)
                self.assertTrue((active_staging[0] / "payload/in-progress-marker.txt").is_file())

                caller2 = threading.Thread(target=run_caller, args=(second_errors,))
                caller2.start()
                caller2.join(timeout=10)
                self.assertFalse(caller2.is_alive())
                self.assertEqual(len(second_errors), 1)
                self.assertIsInstance(second_errors[0], SystemExit)
                self.assertIn("already in progress", str(second_errors[0]))
                self.assertTrue((active_staging[0] / "payload/in-progress-marker.txt").is_file())

                # Verify a separate OS process also sees the lock as busy and leaves staging intact.
                probe_proc = subprocess.run(  # noqa: S603 - fixed local python invocation in test
                    [
                        sys.executable,
                        "-c",
                        (
                            "import sys; "
                            f"sys.path.insert(0, {str(SCRIPTS)!r}); "
                            "import prepare_payload; "
                            f"from pathlib import Path; "
                            f"prepare_payload.recover_interrupted_payload(Path({str(desktop)!r}), Path({str(desktop / 'payload')!r}))"
                        ),
                    ],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertNotEqual(probe_proc.returncode, 0)
                self.assertIn("already in progress", probe_proc.stderr)
                self.assertTrue((active_staging[0] / "payload/in-progress-marker.txt").is_file())

                allow_finish.set()
                caller1.join(timeout=10)
                self.assertFalse(caller1.is_alive())
                self.assertEqual(first_errors, [])

            self.assertTrue((desktop / "payload/build-info.json").is_file())
            self.assertEqual(
                (desktop / "payload/in-progress-marker.txt").read_text(),
                "caller-one-active\n",
            )
            self.assertEqual(list(desktop.glob(".payload-staging-*")), [])
            self.assertFalse(
                prepare_payload.recover_interrupted_payload(desktop, desktop / "payload")
            )

    def test_supervisor_logs_sqlite_once_and_writes_runtime_status_even_when_affected(self):
        for version, source_id, expected_allowed, expected_status in (
            ("3.53.1", SAFE_SOURCE_ID, True, "ok"),
            ("3.50.4", AFFECTED_SOURCE_ID, False, "affected"),
            ("3.44.6", OFFICIAL_3446_BACKPORT_ID, True, "backport"),
            ("3.50.7", OFFICIAL_3507_BACKPORT_ID, True, "backport"),
            ("not-a-version", SAFE_SOURCE_ID, False, "unparsable"),
        ):
            with self.subTest(version=version), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary) / "state"
                runtime = Path(temporary) / "runtime"
                (runtime / "seed").mkdir(parents=True)
                (runtime / "seed/value.json").write_text("{}")
                info = sqlite_version.evaluate_sqlite_version(version, source_id)

                class _FakeProc:
                    pid = 99999

                    def poll(self):
                        return None

                    def terminate(self):
                        pass

                    def wait(self, timeout=None):
                        return 0

                def fake_popen(*_args, **_kwargs):
                    supervisor.STOP.set()
                    return _FakeProc()

                stdout = io.StringIO()
                args = type(
                    "Args",
                    (),
                    {
                        "state_root": root,
                        "workspace_id": None,
                        "recovery_root": None,
                        "parent_pid": 1,
                        "api_port": 0,
                        "web_port": 0,
                    },
                )()
                supervisor.STOP.clear()
                with (
                    patch.object(supervisor, "RUNTIME", runtime),
                    patch.object(supervisor, "_sqlite_runtime_dict", return_value=info.to_dict()),
                    patch.object(supervisor, "await_url"),
                    patch.object(supervisor.subprocess, "Popen", side_effect=fake_popen),
                    patch.object(supervisor.threading, "Thread"),
                    patch.object(sys, "stdout", stdout),
                ):
                    code = supervisor.supervise(args)
                supervisor.STOP.clear()

                self.assertEqual(code, 0)
                logged_lines = [
                    json.loads(line)
                    for line in stdout.getvalue().splitlines()
                    if "desktop_supervisor_sqlite" in line
                ]
                self.assertEqual(len(logged_lines), 1)
                self.assertEqual(logged_lines[0]["version"], info.version)
                self.assertEqual(logged_lines[0]["source_id"], info.source_id)
                self.assertEqual(logged_lines[0]["allowed"], expected_allowed)
                self.assertEqual(logged_lines[0]["status"], expected_status)

                status_payload = json.loads((root / "runtime-status.json").read_text())
                self.assertEqual(status_payload["sqlite"], info.to_dict())


if __name__ == "__main__":
    unittest.main()
