from __future__ import annotations

import importlib.util
import plistlib
import subprocess
from pathlib import Path
from types import ModuleType

import pytest


def _installer() -> ModuleType:
    root = Path(__file__).resolve().parents[3]
    path = root / "deploy" / "local" / "install-macos-service.py"
    specification = importlib.util.spec_from_file_location(
        "trading_max_local_service_installer",
        path,
    )
    assert specification is not None and specification.loader is not None
    module = importlib.util.module_from_spec(specification)
    specification.loader.exec_module(module)
    return module


def test_service_plist_is_loopback_state_aware_and_restartable(tmp_path: Path) -> None:
    installer = _installer()
    program = tmp_path / "checkout" / "deploy" / "local" / "run-api.sh"
    payload = installer._plist(  # noqa: SLF001 - contract test for installer output
        label="com.engram.trading-max.local.api",
        program=program,
        state_root=tmp_path / "state",
        log_root=tmp_path / "logs",
        environment={"PATH": "/usr/bin:/bin"},
        keep_alive=True,
    )

    assert payload["ProgramArguments"] == [str(program)]
    assert payload["WorkingDirectory"] == str(tmp_path / "checkout")
    assert payload["EnvironmentVariables"] == {
        "TRADING_MAX_STATE_ROOT": str(tmp_path / "state"),
        "PATH": "/usr/bin:/bin",
    }
    assert payload["RunAtLoad"] is True
    assert payload["KeepAlive"] == {"SuccessfulExit": False}


@pytest.mark.parametrize("linked_worktree", [False, True])
def test_installer_accepts_checkout_and_retains_selected_node(
    tmp_path: Path, monkeypatch, linked_worktree: bool
) -> None:
    installer = _installer()
    source = tmp_path / "source"
    source.mkdir()
    installer._run("git", "init", "-b", "main", str(source))
    installer._run(
        "git",
        "-C",
        str(source),
        "-c",
        "user.name=CI",
        "-c",
        "user.email=ci@example.invalid",
        "commit",
        "--allow-empty",
        "-m",
        "synthetic checkout",
    )
    checkout = source
    if linked_worktree:
        checkout = tmp_path / "linked checkout"
        installer._run("git", "-C", str(source), "worktree", "add", "--detach", str(checkout))
        assert (checkout / ".git").is_file()
    state = tmp_path / "state"
    (state / "secrets").mkdir(parents=True)
    (state / "secrets/trading_max.env").touch()
    build = checkout / "apps/web/.next"
    (build / "standalone").mkdir(parents=True)
    (build / "BUILD_ID").write_text("synthetic")
    (build / "standalone/server.js").touch()
    node = tmp_path / "custom node 22" / "node"
    node.parent.mkdir()
    node.write_text('#!/bin/sh\nprintf "v22.0.0\\n"\n')
    node.chmod(0o700)
    monkeypatch.setenv("TRADING_MAX_NODE_BINARY", str(node))
    home = tmp_path / "home"
    monkeypatch.setattr(Path, "home", lambda: home)
    agents = home / "Library/LaunchAgents"
    agents.mkdir(parents=True)
    legacy = agents / f"{installer.LABEL_PREFIX}.backup.plist"
    legacy.write_bytes(b"synthetic legacy agent")
    run = installer._run
    launches = []

    def run_without_launchd(*arguments: str, check: bool = True):
        if arguments[0] == "/bin/launchctl":
            launches.append(arguments)
            return subprocess.CompletedProcess(arguments, 0, "", "")
        return run(*arguments, check=check)

    monkeypatch.setattr(installer, "_run", run_without_launchd)
    installer.install(checkout, state)

    for name in ("api", "worker", "web"):
        payload = plistlib.loads((agents / f"{installer.LABEL_PREFIX}.{name}.plist").read_bytes())
        assert payload["EnvironmentVariables"]["TRADING_MAX_NODE_BINARY"] == str(node)
        assert payload["WorkingDirectory"] == str(checkout)
    assert len([command for command in launches if command[1] == "bootstrap"]) == 3
    assert not legacy.exists()
    assert any(command[1] == "bootout" and command[2].endswith(".backup") for command in launches)


def test_installer_rejects_directory_inside_checkout_before_writing_services(
    tmp_path: Path, monkeypatch
) -> None:
    installer = _installer()
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    installer._run("git", "init", str(checkout))
    nested = checkout / "nested"
    nested.mkdir()
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    with pytest.raises(ValueError, match="not a Git checkout"):
        installer.install(nested, tmp_path / "state")
    assert not (tmp_path / "home").exists()


def test_installer_refuses_while_upgrade_journal_is_blocked(tmp_path: Path, monkeypatch) -> None:
    import json

    installer = _installer()
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    installer._run("git", "init", "-b", "main", str(checkout))
    state = tmp_path / "state"
    (state / "secrets").mkdir(parents=True)
    (state / "secrets/trading_max.env").touch()
    (state / "runtime").mkdir(parents=True)
    (state / "runtime/upgrade-journal.json").write_text(
        json.dumps({"phase": "stopped_incompatible"}), encoding="utf-8"
    )
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    with pytest.raises(ValueError, match="unfinished or blocked"):
        installer.install(checkout, state)


def test_installer_holds_upgrade_locks_during_launchctl_writes(tmp_path: Path, monkeypatch) -> None:
    """R3 P2-5: install() keeps checkout and state upgrade locks held during launchctl mutations."""
    import fcntl
    import os

    installer = _installer()
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    installer._run("git", "init", "-b", "main", str(checkout))
    installer._run(
        "git",
        "-C",
        str(checkout),
        "-c",
        "user.name=CI",
        "-c",
        "user.email=ci@example.invalid",
        "commit",
        "--allow-empty",
        "-m",
        "init",
    )
    state = tmp_path / "state"
    (state / "secrets").mkdir(parents=True)
    (state / "secrets/trading_max.env").touch()
    (state / "runtime").mkdir(parents=True)
    build = checkout / "apps/web/.next"
    (build / "standalone").mkdir(parents=True)
    (build / "BUILD_ID").write_text("synthetic")
    (build / "standalone/server.js").touch()
    node = tmp_path / "node"
    node.write_text('#!/bin/sh\nprintf "v22.19.0\\n"\n')
    node.chmod(0o700)
    monkeypatch.setenv("TRADING_MAX_NODE_BINARY", str(node))
    home = tmp_path / "home"
    monkeypatch.setattr(Path, "home", lambda: home)

    real_run = installer._run
    observed_busy: dict[str, bool] = {}

    def probe_lock(path: Path) -> bool:
        if not path.is_file():
            return False
        fd = os.open(path, os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_UN)
            return False
        except BlockingIOError:
            return True
        finally:
            os.close(fd)

    def run_checking_locks(*arguments: str, check: bool = True):
        if arguments[0] == "/bin/launchctl" and arguments[1] == "bootstrap" and not observed_busy:
            observed_busy["checkout"] = probe_lock(checkout / ".git/trading-max-upgrade.lock")
            observed_busy["state_ext"] = probe_lock(
                state.parent / f".{state.name}.trading-max-upgrade.lock"
            )
            observed_busy["state_runtime"] = probe_lock(state / "runtime/upgrade.lock")
            return subprocess.CompletedProcess(arguments, 0, "", "")
        if arguments[0] == "/bin/launchctl":
            return subprocess.CompletedProcess(arguments, 0, "", "")
        return real_run(*arguments, check=check)

    monkeypatch.setattr(installer, "_run", run_checking_locks)
    installer.install(checkout, state)

    assert observed_busy == {"checkout": True, "state_ext": True, "state_runtime": True}
    # After install() completes, every lock must be released.
    assert not probe_lock(checkout / ".git/trading-max-upgrade.lock")
    assert not probe_lock(state.parent / f".{state.name}.trading-max-upgrade.lock")
    assert not probe_lock(state / "runtime/upgrade.lock")


def test_uninstall_checks_ownership_before_stopping_or_deleting_other_checkout(
    tmp_path: Path, monkeypatch
) -> None:
    """R4 P1-2: uninstall must verify ownership of every LaunchAgent before any bootout or unlink."""
    installer = _installer()
    checkout_a = (tmp_path / "checkout-a").resolve()
    checkout_b = (tmp_path / "checkout-b").resolve()
    state_a = (tmp_path / "state-a").resolve()
    state_b = (tmp_path / "state-b").resolve()
    for path in (checkout_a, checkout_b, state_a, state_b):
        path.mkdir(parents=True)

    home = tmp_path / "home"
    monkeypatch.setattr(Path, "home", lambda: home)
    agents = home / "Library/LaunchAgents"
    agents.mkdir(parents=True)
    log_root = home / "Library/Logs/Trading Max"

    api_plist = agents / f"{installer.LABEL_PREFIX}.api.plist"
    worker_plist = agents / f"{installer.LABEL_PREFIX}.worker.plist"
    with api_plist.open("wb") as fh:
        plistlib.dump(
            installer._plist(  # noqa: SLF001 - test fixture matching installer contract
                label=f"{installer.LABEL_PREFIX}.api",
                program=checkout_a / "deploy/local/run-api.sh",
                state_root=state_a,
                log_root=log_root,
                environment={"PATH": "/usr/bin:/bin"},
                keep_alive=True,
            ),
            fh,
        )
    with worker_plist.open("wb") as fh:
        plistlib.dump(
            installer._plist(  # noqa: SLF001 - test fixture matching installer contract
                label=f"{installer.LABEL_PREFIX}.worker",
                program=checkout_b / "deploy/local/run-worker.sh",
                state_root=state_b,
                log_root=log_root,
                environment={"PATH": "/usr/bin:/bin"},
                keep_alive=True,
            ),
            fh,
        )
    api_bytes = api_plist.read_bytes()
    worker_bytes = worker_plist.read_bytes()

    calls: list[tuple[str, ...]] = []
    loaded: set[str] = {
        f"{installer.LABEL_PREFIX}.api",
        f"{installer.LABEL_PREFIX}.worker",
    }

    def fake_run(*arguments: str, check: bool = True):
        calls.append(arguments)
        if arguments[0] == "/bin/launchctl" and arguments[1] == "print":
            label = arguments[2].rsplit("/", 1)[-1]
            if label in loaded:
                return subprocess.CompletedProcess(
                    arguments, 0, f"{label} = {{\n\tstate = running\n}}\n", ""
                )
            return subprocess.CompletedProcess(arguments, 113, "", "")
        if arguments[0] == "/bin/launchctl" and arguments[1] == "bootout":
            label = arguments[2].rsplit("/", 1)[-1]
            loaded.discard(label)
            return subprocess.CompletedProcess(arguments, 0, "", "")
        return subprocess.CompletedProcess(arguments, 0, "", "")

    monkeypatch.setattr(installer, "_run", fake_run)

    # 1. Mixed ownership (api -> A, worker -> B): uninstall from A must refuse with ZERO bootout/unlink.
    with pytest.raises(ValueError, match="another checkout"):
        installer.uninstall(checkout_a, state_a)
    assert not any(c[0] == "/bin/launchctl" and c[1] == "bootout" for c in calls)
    assert api_plist.read_bytes() == api_bytes
    assert worker_plist.read_bytes() == worker_bytes

    # 2. Same checkout A but different state root: uninstall with mismatched state_root must refuse.
    worker_plist.unlink()
    loaded.discard(f"{installer.LABEL_PREFIX}.worker")
    calls.clear()
    with pytest.raises(ValueError, match="state root"):
        installer.uninstall(checkout_a, state_b)
    assert not any(c[0] == "/bin/launchctl" and c[1] == "bootout" for c in calls)
    assert api_plist.read_bytes() == api_bytes

    # 3. Matching checkout A and state A succeeds and removes A's service.
    calls.clear()
    installer.uninstall(checkout_a, state_a)
    assert any(c[1] == "bootout" and c[2].endswith(".api") for c in calls)
    assert not api_plist.exists()

    # 4. Loaded job with missing plist on disk whose ownership cannot be proven must refuse.
    loaded.add(f"{installer.LABEL_PREFIX}.worker")
    calls.clear()
    with pytest.raises(ValueError, match="cannot be verified"):
        installer.uninstall(checkout_a, state_a)
    assert not any(c[0] == "/bin/launchctl" and c[1] == "bootout" for c in calls)

    # 5. Interpreter-prefixed ps args (e.g. '/usr/bin/env bash <path with spaces>/deploy/local/run-web.sh')
    # resolve to the exact checkout path rather than capturing '/usr/bin/env bash ...'.
    spaced = (tmp_path / "checkout with spaces").resolve()
    assert (
        installer._checkout_from_script(  # noqa: SLF001 - unit check for ps args parser
            f"/usr/bin/env bash {spaced}/deploy/local/run-web.sh"
        )
        == spaced
    )


@pytest.mark.parametrize("layout", ["own_only", "inherited_then_own", "inherited_only"])
def test_uninstall_refuses_loaded_job_serving_another_state_root_without_plist(
    tmp_path: Path, monkeypatch, layout: str
) -> None:
    """A loaded job with no plist and no PID whose effective environment names state B stays running.

    `launchctl print` lists the inherited environment before the job's own block,
    and the job's own value wins.
    """
    installer = _installer()
    checkout = (tmp_path / "checkout").resolve()
    checkout.mkdir()
    home = tmp_path / "home"
    monkeypatch.setattr(Path, "home", lambda: home)
    (home / "Library/LaunchAgents").mkdir(parents=True)
    default_state = (home / "Library/Application Support/Trading Max").resolve(strict=False)
    state_b = (tmp_path / "state-b").resolve()
    worker = f"{installer.LABEL_PREFIX}.worker"
    calls: list[tuple[str, ...]] = []
    inherited_value = {
        "own_only": None,
        "inherited_then_own": default_state,
        "inherited_only": state_b,
    }
    own_value = {"own_only": state_b, "inherited_then_own": state_b, "inherited_only": None}

    def env_block(name: str, value: Path | None) -> str:
        lines = [f"\t{name} = {{\n", "\t\tPATH => /usr/bin:/bin\n"]
        if value is not None:
            lines.append(f"\t\tTRADING_MAX_STATE_ROOT => {value}\n")
        lines.append("\t}\n")
        return "".join(lines)

    def fake_run(*arguments: str, check: bool = True):
        calls.append(arguments)
        if arguments[0] == "/bin/launchctl" and arguments[1] == "print":
            if arguments[2].rsplit("/", 1)[-1] == worker:
                stdout = (
                    f"{worker} = {{\n"
                    "\tstate = waiting\n"
                    f"\tprogram = {checkout}/deploy/local/run-worker.sh\n"
                    f"\tworking directory = {checkout}\n"
                    + (
                        env_block("inherited environment", inherited_value[layout])
                        if layout != "own_only"
                        else ""
                    )
                    + env_block("environment", own_value[layout])
                    + "}\n"
                )
                return subprocess.CompletedProcess(arguments, 0, stdout, "")
            return subprocess.CompletedProcess(arguments, 113, "", "")
        return subprocess.CompletedProcess(arguments, 0, "", "")

    monkeypatch.setattr(installer, "_run", fake_run)

    with pytest.raises(ValueError, match="another state root"):
        installer.uninstall(checkout, default_state)
    assert not any(c[0] == "/bin/launchctl" and c[1] == "bootout" for c in calls)

    # The same loaded job is removable when the caller names its own state root.
    calls.clear()
    installer.uninstall(checkout, state_b)
    assert any(c[1] == "bootout" and c[2].endswith(".worker") for c in calls)
