from __future__ import annotations

import importlib.util
import plistlib
import subprocess
from pathlib import Path
from types import ModuleType

import pytest


def _installer() -> ModuleType:
    root = Path(__file__).resolve().parents[4]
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
    payload = installer._plist(  # noqa: SLF001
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
            if arguments[1] == "print":
                if arguments[2].endswith(".backup"):
                    return subprocess.CompletedProcess(
                        arguments,
                        0,
                        (
                            f"working directory = {checkout}\n"
                            "environment = {\n"
                            f"\tTRADING_MAX_STATE_ROOT => {state}\n"
                            "}\n"
                        ),
                        "",
                    )
                return subprocess.CompletedProcess(arguments, 113, "", "")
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
        if arguments[0] == "/bin/launchctl" and arguments[1] == "print":
            return subprocess.CompletedProcess(arguments, 113, "", "")
        if arguments[0] == "/bin/launchctl":
            return subprocess.CompletedProcess(arguments, 0, "", "")
        return real_run(*arguments, check=check)

    monkeypatch.setattr(installer, "_run", run_checking_locks)
    installer.install(checkout, state)

    assert observed_busy == {"checkout": True, "state_ext": True, "state_runtime": True}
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
            installer._plist(  # noqa: SLF001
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
            installer._plist(  # noqa: SLF001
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

    with pytest.raises(ValueError, match="another checkout"):
        installer.uninstall(checkout_a, state_a)
    assert not any(c[0] == "/bin/launchctl" and c[1] == "bootout" for c in calls)
    assert api_plist.read_bytes() == api_bytes
    assert worker_plist.read_bytes() == worker_bytes

    worker_plist.unlink()
    loaded.discard(f"{installer.LABEL_PREFIX}.worker")
    calls.clear()
    with pytest.raises(ValueError, match="state root"):
        installer.uninstall(checkout_a, state_b)
    assert not any(c[0] == "/bin/launchctl" and c[1] == "bootout" for c in calls)
    assert api_plist.read_bytes() == api_bytes

    calls.clear()
    installer.uninstall(checkout_a, state_a)
    assert any(c[1] == "bootout" and c[2].endswith(".api") for c in calls)
    assert not api_plist.exists()

    loaded.add(f"{installer.LABEL_PREFIX}.worker")
    calls.clear()
    with pytest.raises(ValueError, match="cannot be verified"):
        installer.uninstall(checkout_a, state_a)
    assert not any(c[0] == "/bin/launchctl" and c[1] == "bootout" for c in calls)

    spaced = (tmp_path / "checkout with spaces").resolve()
    assert (
        installer._checkout_from_script(  # noqa: SLF001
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

    calls.clear()
    installer.uninstall(checkout, state_b)
    assert any(c[1] == "bootout" and c[2].endswith(".worker") for c in calls)


def _upgrade_ownership_snippet(root: Path) -> str:
    source = (root / "deploy/local/upgrade.sh").read_text(encoding="utf-8").splitlines()
    first = next(
        idx + 1
        for idx, line in enumerate(source)
        if '"$expected_sr" "$expected_mode" "$LAUNCHCTL" "$uid" "$default_sr"' in line
        and "<<" in line
    )
    last = source.index("PY", first)
    return "\n".join(source[first:last])


def _make_git_checkout(path: Path, installer: ModuleType) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    installer._run("git", "init", "-b", "main", str(path))
    installer._run(
        "git",
        "-C",
        str(path),
        "-c",
        "user.name=CI",
        "-c",
        "user.email=ci@example.invalid",
        "commit",
        "--allow-empty",
        "-m",
        "synthetic checkout",
    )
    build = path / "apps/web/.next"
    (build / "standalone").mkdir(parents=True)
    (build / "BUILD_ID").write_text("synthetic", encoding="utf-8")
    (build / "standalone/server.js").write_text("process.chdir(__dirname);\n", encoding="utf-8")
    for name in ("api", "worker", "web"):
        runner = path / f"deploy/local/run-{name}.sh"
        runner.parent.mkdir(parents=True, exist_ok=True)
        runner.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        runner.chmod(0o755)
    return path.resolve()


def _write_service_plists(
    installer: ModuleType,
    agents: Path,
    app_root: Path,
    state_root: Path,
    log_root: Path,
    *,
    program_overrides: dict[str, Path] | None = None,
    services: tuple[str, ...] = ("api", "worker", "web"),
    extra_env: dict[str, str] | None = None,
) -> dict[str, bytes]:
    agents.mkdir(parents=True, exist_ok=True)
    written: dict[str, bytes] = {}
    for name in services:
        program = (program_overrides or {}).get(name, app_root / f"deploy/local/run-{name}.sh")
        payload = installer._plist(  # noqa: SLF001
            label=f"{installer.LABEL_PREFIX}.{name}",
            program=program,
            state_root=state_root,
            log_root=log_root,
            environment={"PATH": "/usr/bin:/bin", **(extra_env or {})},
            keep_alive=True,
        )
        plist_path = agents / f"{installer.LABEL_PREFIX}.{name}.plist"
        raw = plistlib.dumps(payload, sort_keys=True)
        plist_path.write_bytes(raw)
        written[name] = raw
    return written


@pytest.mark.parametrize(
    ("case", "allowed"),
    [
        ("web_root", True),
        ("web_standalone_next_server", True),
        ("web_standalone_bare_next_server", True),
        ("web_standalone_next_server_prerelease", True),
        ("web_standalone_bare_node_server_js", True),
        ("web_standalone_node_server_js", True),
        ("web_standalone_node_server_js_registered", True),
        ("web_cwd_unreadable", True),
        ("web_standalone_no_plist_verified", True),
        ("web_standalone_no_plist_stripped_proc_env", True),
        ("api_standalone", False),
        ("worker_standalone", False),
        ("web_other_checkout_standalone", False),
        ("web_nested_standalone", False),
        ("web_apps_web_dir", False),
        ("web_standalone_symlink_escape", False),
        ("web_standalone_wrong_process", False),
        ("web_standalone_monitor_node_args", False),
        ("web_standalone_monitor_abs_node_args", False),
        ("web_standalone_env_node_args", False),
        ("web_standalone_monitor_rel_node_args", False),
        ("web_standalone_monitor_wrapping_registered_node", False),
        ("web_standalone_node_trailing_args", False),
        ("web_standalone_next_server_extra_args", False),
        ("web_standalone_next_server_prefix", False),
        ("web_standalone_wrong_registered_node", False),
        ("web_standalone_other_server_js", False),
        ("web_standalone_server_js_suffix", False),
        ("web_root_other_server_js", False),
        ("web_root_other_node_server_js_trailing_args", False),
        ("web_standalone_plist_wrong_service", False),
        ("web_standalone_plist_other_program", False),
        ("web_standalone_launchctl_wrong_service", False),
        ("web_standalone_launchctl_other_program", False),
        ("web_standalone_launchctl_other_checkout", False),
        ("web_standalone_proc_other_state_root", False),
        ("web_standalone_launchctl_other_state_root", False),
        ("web_standalone_no_plist_unverified_job", False),
        ("web_standalone_no_plist_missing_state_root", False),
        ("web_no_plist_no_cwd_tail_server_js", False),
        ("web_no_plist_no_cwd_node_server_js", False),
        ("web_no_plist_no_cwd_tail_script", False),
        ("web_root_other_tail_script", False),
    ],
)
def test_ownership_accepts_only_verified_standalone_web_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str, allowed: bool
) -> None:
    root = Path(__file__).resolve().parents[4]
    installer = _installer()
    upgrade_code = _upgrade_ownership_snippet(root)
    home = tmp_path / "home"
    monkeypatch.setattr(Path, "home", lambda: home)
    agents = home / "Library/LaunchAgents"
    log_root = home / "Library/Logs/Trading Max"
    app = _make_git_checkout(tmp_path / "synthetic app", installer)
    other = _make_git_checkout(tmp_path / "other app", installer)
    data = (tmp_path / "state a").resolve()
    other_data = (tmp_path / "state b").resolve()
    standalone = app / "apps/web/.next/standalone"
    other_standalone = other / "apps/web/.next/standalone"
    nested = standalone / "nested"
    nested.mkdir()
    custom_node = tmp_path / "custom node 22" / "node"
    if case in {
        "web_standalone_node_server_js",
        "web_standalone_monitor_wrapping_registered_node",
    }:
        custom_node.parent.mkdir(parents=True, exist_ok=True)
        custom_node.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        custom_node.chmod(0o755)

    if case == "web_standalone_symlink_escape":
        standalone.rename(tmp_path / "saved-standalone")
        standalone.symlink_to(other_standalone)

    program_overrides: dict[str, Path] = {}
    if case == "web_standalone_plist_wrong_service":
        program_overrides["web"] = app / "deploy/local/run-api.sh"
    elif case == "web_standalone_plist_other_program":
        program_overrides["web"] = Path("/usr/bin/python3")

    registered_node: str | None = None
    if case in {
        "web_standalone_node_server_js_registered",
        "web_standalone_monitor_wrapping_registered_node",
    }:
        registered_node = str(custom_node)
    elif case == "web_standalone_wrong_registered_node":
        registered_node = str(tmp_path / "node-22/node")

    extra_env = {"TRADING_MAX_NODE_BINARY": registered_node} if registered_node else None

    no_plist = case in {
        "web_standalone_no_plist_verified",
        "web_standalone_no_plist_stripped_proc_env",
        "web_standalone_no_plist_unverified_job",
        "web_standalone_no_plist_missing_state_root",
        "web_no_plist_no_cwd_tail_server_js",
        "web_no_plist_no_cwd_node_server_js",
        "web_no_plist_no_cwd_tail_script",
    }
    if no_plist:
        agents.mkdir(parents=True, exist_ok=True)
    else:
        _write_service_plists(
            installer,
            agents,
            app,
            data,
            log_root,
            program_overrides=program_overrides,
            extra_env=extra_env,
        )

    prefix = installer.LABEL_PREFIX
    pids = {"api": "101", "worker": "102", "web": "103"}

    def fake_run(args: list[str], **_kwargs):
        stdout = ""
        rc = 0
        if args[0] == "/bin/launchctl" and args[1] == "print":
            name = args[-1].rsplit(".", 1)[-1]
            if name not in pids:
                return subprocess.CompletedProcess(args, 113, "", "")
            job_wd = app
            job_prog = app / f"deploy/local/run-{name}.sh"
            job_sr: Path | None = data
            include_meta = True
            if name == "web":
                if case == "web_standalone_launchctl_wrong_service":
                    job_prog = app / "deploy/local/run-api.sh"
                elif case == "web_standalone_launchctl_other_program":
                    job_prog = Path("/usr/bin/python3")
                elif case == "web_standalone_launchctl_other_checkout":
                    job_prog = other / "deploy/local/run-web.sh"
                elif case == "web_standalone_launchctl_other_state_root":
                    job_sr = other_data
                elif case == "web_standalone_no_plist_missing_state_root":
                    job_sr = None
                elif case in {
                    "web_standalone_no_plist_unverified_job",
                    "web_no_plist_no_cwd_tail_server_js",
                    "web_no_plist_no_cwd_node_server_js",
                    "web_no_plist_no_cwd_tail_script",
                }:
                    include_meta = False
            lines = [f"{prefix}.{name} = {{", "\tstate = running", f"\tpid = {pids[name]}"]
            if include_meta:
                lines.append(f"\tworking directory = {job_wd}")
                lines.append(f"\tprogram = {job_prog}")
            if not no_plist:
                lines.append(f"\tpath = {agents}/{prefix}.{name}.plist")
            if job_sr is not None:
                env_lines = ["\tenvironment = {", f"\t\tTRADING_MAX_STATE_ROOT => {job_sr}"]
                if registered_node:
                    env_lines.append(f"\t\tTRADING_MAX_NODE_BINARY => {registered_node}")
                env_lines.append("\t}")
                lines.extend(env_lines)
            lines.append("}")
            stdout = "\n".join(lines) + "\n"
        elif "-Fn" in args:
            pid = args[args.index("-p") + 1]
            target_dir: Path | None = app
            if pid == pids["web"]:
                if case in {
                    "web_cwd_unreadable",
                    "web_no_plist_no_cwd_tail_server_js",
                    "web_no_plist_no_cwd_node_server_js",
                    "web_no_plist_no_cwd_tail_script",
                }:
                    target_dir = None
                elif case in {
                    "web_root",
                    "web_root_other_server_js",
                    "web_root_other_node_server_js_trailing_args",
                    "web_root_other_tail_script",
                }:
                    target_dir = app
                elif case == "web_other_checkout_standalone":
                    target_dir = other_standalone
                elif case == "web_nested_standalone":
                    target_dir = nested
                elif case == "web_apps_web_dir":
                    target_dir = app / "apps/web"
                else:
                    target_dir = standalone
            elif (pid == pids["api"] and case == "api_standalone") or (
                pid == pids["worker"] and case == "worker_standalone"
            ):
                target_dir = standalone
            if target_dir is None:
                rc = 1
            else:
                stdout = f"p{pid}\nn{target_dir}\n"
        elif args[0] == "ps" and "-o" in args and "args=" in args:
            pid = args[args.index("-p") + 1]
            if pid == pids["web"]:
                if case in {
                    "web_standalone_node_server_js",
                    "web_standalone_node_server_js_registered",
                }:
                    stdout = f"{custom_node} {standalone}/server.js\n"
                elif case == "web_standalone_bare_node_server_js":
                    stdout = f"node {standalone}/server.js\n"
                elif case == "web_standalone_bare_next_server":
                    stdout = "next-server\n"
                elif case == "web_standalone_next_server_prerelease":
                    stdout = "next-server (v16.4.6-canary.1)\n"
                elif case == "web_standalone_wrong_process":
                    stdout = "python\n"
                elif case == "web_standalone_monitor_node_args":
                    stdout = f"/usr/bin/python3 monitor.py node {standalone}/server.js\n"
                elif case == "web_standalone_monitor_abs_node_args":
                    stdout = (
                        f"/usr/bin/python3 /tmp/monitor.py /usr/bin/node {standalone}/server.js\n"
                    )
                elif case == "web_standalone_env_node_args":
                    stdout = f"/usr/bin/env node {standalone}/server.js\n"
                elif case == "web_standalone_monitor_rel_node_args":
                    stdout = f"/usr/bin/python3 sub/node {standalone}/server.js\n"
                elif case == "web_standalone_monitor_wrapping_registered_node":
                    stdout = f"/usr/bin/python3 {custom_node} {standalone}/server.js\n"
                elif case == "web_standalone_node_trailing_args":
                    stdout = f"/usr/bin/node {standalone}/server.js --watch\n"
                elif case == "web_standalone_next_server_extra_args":
                    stdout = "next-server (v16.4.6 --fake)\n"
                elif case == "web_standalone_next_server_prefix":
                    stdout = "monitor next-server (v16.4.6)\n"
                elif case == "web_standalone_wrong_registered_node":
                    stdout = f"/usr/local/bin/node {standalone}/server.js\n"
                elif case in {"web_standalone_other_server_js", "web_root_other_server_js"}:
                    stdout = f"/usr/bin/node {other_standalone}/server.js\n"
                elif case == "web_root_other_node_server_js_trailing_args":
                    stdout = f"/usr/bin/node {other_standalone}/server.js --watch\n"
                elif case == "web_standalone_server_js_suffix":
                    stdout = f"/usr/bin/node {standalone}/server.js.bak\n"
                elif case == "web_no_plist_no_cwd_tail_server_js":
                    stdout = f"tail -f {standalone}/server.js\n"
                elif case == "web_no_plist_no_cwd_node_server_js":
                    stdout = f"/usr/bin/node {standalone}/server.js\n"
                elif case == "web_no_plist_no_cwd_tail_script":
                    stdout = f"tail -f {app}/deploy/local/run-web.sh\n"
                elif case == "web_root_other_tail_script":
                    stdout = f"tail -f {other}/deploy/local/run-web.sh\n"
                else:
                    stdout = "next-server (v16.4.6)\n"
            else:
                stdout = "python\n"
        elif args[0] == "ps" and "eww" in args:
            pid = args[args.index("-p") + 1]
            if pid == pids["web"]:
                if case in {
                    "web_standalone_no_plist_stripped_proc_env",
                    "web_standalone_no_plist_missing_state_root",
                }:
                    stdout = "next-server (v16.4.6)\n"
                elif case == "web_standalone_proc_other_state_root":
                    stdout = f"next-server (v16.4.6) TRADING_MAX_STATE_ROOT={other_data}\n"
                else:
                    stdout = f"next-server (v16.4.6) TRADING_MAX_STATE_ROOT={data}\n"
            else:
                stdout = f"python TRADING_MAX_STATE_ROOT={data}\n"
        elif args[0] == "ps" and "-axo" in args:
            stdout = ""
        else:
            raise AssertionError(args)
        return subprocess.CompletedProcess(args, rc, stdout, "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(
        "sys.argv",
        [
            "-",
            str(agents),
            prefix,
            str(app),
            str(data),
            "service",
            "/bin/launchctl",
            "99",
            str(home / "Library/Application Support/Trading Max"),
        ],
    )

    checks = (
        lambda: installer._verify_agents_ownership(agents, app, data),  # noqa: SLF001
        lambda: exec(upgrade_code, {}),  # noqa: S102
    )
    for check in checks:
        if allowed:
            check()
        else:
            with pytest.raises((ValueError, SystemExit)):
                check()


@pytest.mark.parametrize(
    ("target_case", "should_succeed"),
    [
        ("same_install", True),
        ("other_checkout_other_state", False),
        ("other_checkout_same_state", False),
        ("same_checkout_other_state", False),
        ("other_checkout_legacy_plist", False),
        ("other_checkout_loaded_without_plist", False),
    ],
)
def test_install_checks_existing_service_ownership_before_mutating(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    target_case: str,
    should_succeed: bool,
) -> None:
    installer = _installer()
    home = tmp_path / "home"
    monkeypatch.setattr(Path, "home", lambda: home)
    agents = home / "Library/LaunchAgents"
    log_root = home / "Library/Logs/Trading Max"

    checkout_a = _make_git_checkout(tmp_path / "checkout-a", installer)
    checkout_b = _make_git_checkout(tmp_path / "checkout-b", installer)
    state_a = (tmp_path / "state-a").resolve()
    state_b = (tmp_path / "state-b").resolve()
    for state in (state_a, state_b):
        (state / "secrets").mkdir(parents=True)
        (state / "secrets/trading_max.env").write_text("", encoding="utf-8")

    node = tmp_path / "node"
    node.write_text('#!/bin/sh\nprintf "v22.19.0\\n"\n', encoding="utf-8")
    node.chmod(0o700)
    monkeypatch.setenv("TRADING_MAX_NODE_BINARY", str(node))

    if target_case == "other_checkout_legacy_plist":
        original_plists = _write_service_plists(
            installer, agents, checkout_a, state_a, log_root, services=("backup",)
        )
        loaded_labels: set[str] = set()
    elif target_case == "other_checkout_loaded_without_plist":
        agents.mkdir(parents=True, exist_ok=True)
        original_plists = {}
        loaded_labels = {f"{installer.LABEL_PREFIX}.api"}
    else:
        original_plists = _write_service_plists(installer, agents, checkout_a, state_a, log_root)
        loaded_labels = {
            f"{installer.LABEL_PREFIX}.api",
            f"{installer.LABEL_PREFIX}.worker",
            f"{installer.LABEL_PREFIX}.web",
        }

    target_app = (
        checkout_b
        if target_case
        in {
            "other_checkout_other_state",
            "other_checkout_same_state",
            "other_checkout_legacy_plist",
            "other_checkout_loaded_without_plist",
        }
        else checkout_a
    )
    target_state = (
        state_b
        if target_case
        in {
            "other_checkout_other_state",
            "same_checkout_other_state",
            "other_checkout_legacy_plist",
            "other_checkout_loaded_without_plist",
        }
        else state_a
    )

    real_run = subprocess.run
    mutations: list[list[str]] = []
    pids = {
        f"{installer.LABEL_PREFIX}.api": "201",
        f"{installer.LABEL_PREFIX}.worker": "202",
        f"{installer.LABEL_PREFIX}.web": "203",
    }

    def fake_run(args: list[str], **kwargs):
        if args[0] == "/bin/launchctl":
            if args[1] == "print":
                label = args[2].rsplit("/", 1)[-1]
                if label not in loaded_labels:
                    return subprocess.CompletedProcess(args, 113, "", "")
                name = label.rsplit(".", 1)[-1]
                lines = [
                    f"{label} = {{",
                    "\tstate = running",
                    f"\tpid = {pids[label]}",
                    f"\tworking directory = {checkout_a}",
                    f"\tprogram = {checkout_a}/deploy/local/run-{name}.sh",
                    "\tenvironment = {",
                    f"\t\tTRADING_MAX_STATE_ROOT => {state_a}",
                    "\t}",
                ]
                if name in original_plists:
                    lines.append(f"\tpath = {agents}/{label}.plist")
                lines.append("}")
                return subprocess.CompletedProcess(args, 0, "\n".join(lines) + "\n", "")
            mutations.append(list(args))
            return subprocess.CompletedProcess(args, 0, "", "")
        if "-Fn" in args:
            pid = args[args.index("-p") + 1]
            directory = (
                checkout_a / "apps/web/.next/standalone"
                if pid == pids[f"{installer.LABEL_PREFIX}.web"]
                else checkout_a
            )
            return subprocess.CompletedProcess(args, 0, f"p{pid}\nn{directory}\n", "")
        if args[0] == "ps" and "-o" in args and "args=" in args:
            pid = args[args.index("-p") + 1]
            text = (
                "next-server (v16.4.6)\n"
                if pid == pids[f"{installer.LABEL_PREFIX}.web"]
                else "python\n"
            )
            return subprocess.CompletedProcess(args, 0, text, "")
        if args[0] == "ps" and "eww" in args:
            pid = args[args.index("-p") + 1]
            text = (
                f"next-server (v16.4.6) TRADING_MAX_STATE_ROOT={state_a}\n"
                if pid == pids[f"{installer.LABEL_PREFIX}.web"]
                else f"python TRADING_MAX_STATE_ROOT={state_a}\n"
            )
            return subprocess.CompletedProcess(args, 0, text, "")
        if args[0] == "ps" and "-axo" in args:
            return subprocess.CompletedProcess(args, 0, "", "")
        return real_run(args, **kwargs)

    monkeypatch.setattr(subprocess, "run", fake_run)

    if should_succeed:
        installer.install(target_app, target_state)
        assert len([call for call in mutations if call[1] == "bootstrap"]) == 3
    else:
        with pytest.raises(ValueError):
            installer.install(target_app, target_state)
        assert mutations == []
        assert not log_root.exists()
        for name, expected_bytes in original_plists.items():
            assert (
                agents / f"{installer.LABEL_PREFIX}.{name}.plist"
            ).read_bytes() == expected_bytes
        if not original_plists:
            assert list(agents.iterdir()) == []
