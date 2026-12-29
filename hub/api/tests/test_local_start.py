"""Exercise foreground supervision with synthetic processes and external state."""

from __future__ import annotations

import os
import select
import shutil
import signal
import subprocess
import sys
import time
from contextlib import suppress
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]


def _isolated_git_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.pop("XDG_CONFIG_HOME", None)
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    env["GIT_ATTR_NOSYSTEM"] = "1"
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


@pytest.fixture
def foreground_host(tmp_path: Path):
    checkout = tmp_path / "checkout with spaces"
    scripts = checkout / "deploy/local"
    scripts.mkdir(parents=True)
    for name in ("start.sh", "run-web.sh"):
        shutil.copy2(ROOT / "deploy/local" / name, scripts / name)
    build = checkout / "apps/web/.next"
    (build / "standalone").mkdir(parents=True)
    (build / "BUILD_ID").write_text("synthetic")
    (build / "standalone/server.js").touch()
    state = tmp_path / "state with spaces"
    (state / "secrets").mkdir(parents=True)
    (state / "secrets/trading_max.env").write_text(
        "TRADING_MAX_DEPLOYMENT_MODE=local_workstation\n"
    )
    binaries = tmp_path / "bin"
    binaries.mkdir()
    executable = binaries / "uv"
    executable.write_text(
        f"#!{sys.executable}\n"
        "import os, signal, subprocess, sys, time\n"
        "from pathlib import Path\n"
        "name = ('web' if Path(sys.argv[0]).name == 'node' else\n"
        "        'worker' if sys.argv[-1].endswith('worker_main') else 'api')\n"
        "root = Path(os.environ['TRADING_MAX_STATE_ROOT'])\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        "def stop(signum, frame):\n"
        "    child.wait(timeout=5)\n"
        "    raise SystemExit(0)\n"
        "signal.signal(signal.SIGTERM, stop)\n"
        "(root / (name + '.child')).write_text(str(child.pid))\n"
        "(root / (name + '.pid')).write_text(str(os.getpid()))\n"
        "while not all((root / (component + '.pid')).exists()\n"
        "              for component in ('api', 'worker', 'web')):\n"
        "    time.sleep(0.01)\n"
        "if (root / (name + '.exit')).exists():\n"
        "    child.terminate()\n"
        "    child.wait(timeout=5)\n"
        "    raise SystemExit(int((root / (name + '.exit')).read_text()))\n"
        "while True: time.sleep(1)\n"
    )
    executable.chmod(0o700)
    shutil.copy2(executable, binaries / "node")
    process = None

    def launch() -> subprocess.Popen[str]:
        nonlocal process
        environment = {
            **_isolated_git_env(),
            "PATH": str(binaries) + os.pathsep + os.environ["PATH"],
            "TRADING_MAX_STATE_ROOT": str(state),
            "TRADING_MAX_NODE_BINARY": str(binaries / "node"),
        }
        command = ["/bin/bash", str(scripts / "start.sh")]
        if signal.getsignal(signal.SIGINT) == signal.SIG_IGN:
            command = [
                sys.executable,
                "-c",
                "import os, signal, sys\n"
                "signal.signal(signal.SIGINT, signal.SIG_DFL)\n"
                "os.execv(sys.argv[1], sys.argv[1:])",
                *command,
            ]
        process = subprocess.Popen(
            command,
            env=environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        deadline = time.monotonic() + 10
        assert process.stdout is not None
        assert select.select([process.stdout], [], [], 10)[0], "start.sh did not finish startup"
        assert process.stdout.readline().startswith("Trading Max is starting at ")
        pid_files = [state / f"{name}.pid" for name in ("api", "worker", "web")]
        while not all(path.is_file() and path.read_text() for path in pid_files):
            if process.poll() is not None:
                pytest.fail(str(process.communicate()))
            if time.monotonic() > deadline:
                pytest.fail("synthetic foreground components did not start")
            time.sleep(0.01)
        return process

    yield launch, state
    if process is not None and process.poll() is None:
        process.terminate()
        try:
            process.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate()
    for path in [*state.glob("*.pid"), *state.glob("*.child")]:
        with suppress(ProcessLookupError):
            os.kill(int(path.read_text()), signal.SIGKILL)


def assert_components_stopped(state: Path) -> None:
    deadline = time.monotonic() + 2
    for name in ("api", "worker", "web"):
        for suffix in ("pid", "child"):
            path = state / f"{name}.{suffix}"
            pid = int(path.read_text())
            while True:
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    break
                if time.monotonic() >= deadline:
                    pytest.fail(f"{path.name} ({pid}) still exists after shutdown")
                time.sleep(0.01)


@pytest.mark.parametrize("component", ["api", "worker", "web"])
@pytest.mark.parametrize("exit_code", [0, 17])
def test_component_exit_stops_the_other_components(foreground_host, component, exit_code):
    launch, state = foreground_host
    (state / f"{component}.exit").write_text(str(exit_code))
    process = launch()
    _, stderr = process.communicate(timeout=10)
    assert process.returncode == (exit_code or 1)
    assert f"{component} exited; stopping the other processes" in stderr
    assert_components_stopped(state)


@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM])
def test_stop_signal_reaps_components_and_descendants(foreground_host, signum):
    launch, state = foreground_host
    process = launch()
    process.send_signal(signum)
    process.communicate(timeout=10)
    assert process.returncode == 128 + signum
    assert_components_stopped(state)


def test_start_ignores_stale_init_lock_dir_and_respects_upgrade_journal(foreground_host):
    import json

    launch, state = foreground_host
    runtime = state / "runtime"
    runtime.mkdir(parents=True, exist_ok=True)
    (runtime / ".start.init.lock").mkdir()

    process = launch()
    process.send_signal(signal.SIGTERM)
    process.communicate(timeout=10)
    assert process.returncode == 128 + signal.SIGTERM
    assert_components_stopped(state)

    journal = runtime / "upgrade-journal.json"
    journal.write_text(json.dumps({"phase": "stopped_incompatible"}), encoding="utf-8")
    blocked = subprocess.run(
        ["/bin/bash", str(state.parent / "checkout with spaces/deploy/local/start.sh")],
        env={
            **_isolated_git_env(),
            "TRADING_MAX_STATE_ROOT": str(state),
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    assert blocked.returncode == 65
    assert "unfinished or blocked" in blocked.stderr


def test_start_first_run_compatible_with_system_python39(tmp_path: Path):
    """R3 P2-7: first start without .venv must run cleanly under system Python 3.9 and /bin/bash 3.2."""
    sys_py = Path("/usr/bin/python3")
    if not sys_py.is_file():
        pytest.skip("/usr/bin/python3 is not available on this host")
    checkout = tmp_path / "fresh checkout"
    scripts = checkout / "deploy/local"
    scripts.mkdir(parents=True)
    for name in ("start.sh", "run-web.sh"):
        shutil.copy2(ROOT / "deploy/local" / name, scripts / name)
    build = checkout / "apps/web/.next"
    (build / "standalone").mkdir(parents=True)
    (build / "BUILD_ID").write_text("synthetic")
    (build / "standalone/server.js").touch()

    state = tmp_path / "fresh state"
    setup_marker = tmp_path / "setup-called.txt"
    binaries = tmp_path / "bin"
    binaries.mkdir()
    os.symlink(sys_py, binaries / "python3")
    uv_bin = binaries / "uv"
    uv_bin.write_text(
        f"#!{sys_py}\n"
        "import os, sys\n"
        "from pathlib import Path\n"
        "if 'setup' in sys.argv:\n"
        f"    Path({str(setup_marker)!r}).write_text(' '.join(sys.argv[1:]), encoding='utf-8')\n"
        "    raise SystemExit(42)\n"
        "raise SystemExit(43)\n",
        encoding="utf-8",
    )
    uv_bin.chmod(0o700)

    res = subprocess.run(
        ["/bin/bash", str(scripts / "start.sh")],
        env={
            "HOME": str(tmp_path / "home"),
            "PATH": f"{binaries}:/usr/bin:/bin",
            "TRADING_MAX_STATE_ROOT": str(state),
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    assert "TypeError" not in res.stderr, res.stderr
    assert res.returncode == 42, res.stdout + res.stderr
    assert setup_marker.is_file()
    assert "trading-max setup" in setup_marker.read_text(encoding="utf-8")


def test_start_sigkill_during_npm_ci_prevents_late_write_once_locks_acquired(tmp_path: Path):
    """R4 P2-1: after SIGKILLing external start.sh, leftover npm/descendant must not write once all 3 locks are held."""
    import fcntl

    checkout = tmp_path / "checkout with spaces"
    scripts = checkout / "deploy/local"
    scripts.mkdir(parents=True)
    for name in ("start.sh", "run-web.sh"):
        shutil.copy2(ROOT / "deploy/local" / name, scripts / name)
    git_bin = shutil.which("git") or "/usr/bin/git"
    subprocess.run(
        [git_bin, "-c", "init.templateDir=", "init", "--template=", "-b", "main", str(checkout)],
        env=_isolated_git_env(),
        check=True,
        capture_output=True,
    )
    info_dir = checkout / ".git" / "info"
    info_dir.mkdir(parents=True, exist_ok=True)
    (info_dir / "exclude").write_text("", encoding="utf-8")

    state = tmp_path / "state with spaces"
    (state / "secrets").mkdir(parents=True)
    (state / "runtime").mkdir(parents=True)
    (state / "secrets/trading_max.env").write_text(
        "TRADING_MAX_DEPLOYMENT_MODE=local_workstation\n",
        encoding="utf-8",
    )

    npm_block = tmp_path / "npm-block.txt"
    npm_paused = tmp_path / "npm-paused.txt"
    late_write = tmp_path / "late-write-after-locks.txt"
    child_late_write = tmp_path / "child-late-write-after-locks.txt"
    npm_block.write_text("hold\n", encoding="utf-8")

    binaries = tmp_path / "bin"
    binaries.mkdir()
    child_script = (
        "import signal, sys, time; from pathlib import Path; "
        "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        "blk, out = Path(sys.argv[1]), Path(sys.argv[2]); "
        "deadline = time.monotonic() + 15.0; "
        "exec('while blk.exists() and time.monotonic() < deadline:\\n    time.sleep(0.02)'); "
        "out.write_text('child-wrote\\n', encoding='utf-8')"
    )
    npm_bin = binaries / "npm"
    npm_bin.write_text(
        f"#!{sys.executable}\n"
        "import os, signal, subprocess, sys, time\n"
        "from pathlib import Path\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        f"blk = Path({str(npm_block)!r})\n"
        f"paused = Path({str(npm_paused)!r})\n"
        f"late = Path({str(late_write)!r})\n"
        f"child_late = Path({str(child_late_write)!r})\n"
        f"sub = subprocess.Popen([sys.executable, '-c', {child_script!r}, str(blk), str(child_late)])\n"
        "paused.write_text(f'{os.getpid()} {sub.pid}\\n', encoding='utf-8')\n"
        "deadline = time.monotonic() + 15.0\n"
        "while blk.exists() and time.monotonic() < deadline:\n"
        "    time.sleep(0.02)\n"
        "late.write_text('npm-wrote\\n', encoding='utf-8')\n"
        "sub.wait(timeout=5)\n",
        encoding="utf-8",
    )
    npm_bin.chmod(0o700)

    proc = subprocess.Popen(
        ["/bin/bash", str(scripts / "start.sh")],
        cwd=checkout,
        env={
            **_isolated_git_env(),
            "PATH": str(binaries) + os.pathsep + os.environ["PATH"],
            "TRADING_MAX_STATE_ROOT": str(state),
        },
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    npm_pid: int | None = None
    sub_pid: int | None = None
    held_fds: list[int] = []
    try:
        deadline = time.monotonic() + 15.0
        while not npm_paused.is_file():
            if proc.poll() is not None:
                pytest.fail(f"start.sh exited before npm ci paused: {proc.communicate()}")
            if time.monotonic() > deadline:
                pytest.fail("start.sh never paused inside synthetic npm ci")
            time.sleep(0.02)
        parts = npm_paused.read_text(encoding="utf-8").strip().split()
        npm_pid, sub_pid = int(parts[0]), int(parts[1])

        os.kill(proc.pid, signal.SIGKILL)
        proc.wait(timeout=5)

        lock_paths = [
            checkout / ".git/trading-max-upgrade.lock",
            state.parent / f".{state.name}.trading-max-upgrade.lock",
            state / "runtime/upgrade.lock",
        ]
        acq_deadline = time.monotonic() + 10.0
        while time.monotonic() < acq_deadline:
            attempt: list[int] = []
            ok = True
            for lp in lock_paths:
                fd = os.open(lp, os.O_CREAT | os.O_RDWR, 0o600)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    attempt.append(fd)
                except BlockingIOError:
                    os.close(fd)
                    ok = False
                    break
            if ok:
                held_fds = attempt
                break
            for fd in attempt:
                os.close(fd)
            time.sleep(0.03)
        assert len(held_fds) == 3, "timed out acquiring all three upgrade locks after SIGKILL"

        npm_block.unlink(missing_ok=True)
        time.sleep(0.5)
        assert not late_write.exists(), "leftover npm wrote while all three upgrade locks were held"
        assert not child_late_write.exists(), (
            "leftover npm descendant wrote while all three upgrade locks were held"
        )
        for pid in (npm_pid, sub_pid):
            with pytest.raises(ProcessLookupError):
                os.kill(pid, 0)
    finally:
        npm_block.unlink(missing_ok=True)
        for fd in held_fds:
            with suppress(OSError):
                os.close(fd)
        for pid in (npm_pid, sub_pid):
            if pid is not None:
                with suppress(ProcessLookupError):
                    os.kill(pid, signal.SIGKILL)
        if proc.poll() is None:
            with suppress(ProcessLookupError):
                os.kill(proc.pid, signal.SIGKILL)
            with suppress(Exception):
                proc.wait(timeout=5)
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                with suppress(Exception):
                    stream.close()


@pytest.mark.parametrize("sessions", [False, True])
def test_local_web_launcher_limits_server_environment(tmp_path, sessions):
    script = tmp_path / "deploy/local/run-web.sh"
    script.parent.mkdir(parents=True)
    shutil.copy2(ROOT / "deploy/local/run-web.sh", script)
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    (secrets / "trading_max.env").write_text(
        "TRADING_MAX_API_TOKEN=synthetic-secret\n"
        "export DEEPSEEK_API_KEY=synthetic-secret\n"
        "T212_ISA_ENVIRONMENT=demo\n"
        "TRADING_MAX_ALLOWED_HOSTS=alias.example\n"
        "TRADING_MAX_ENV=production\n"
        f"TRADING_MAX_WEB_SESSIONS={int(sessions)}\n"
    )
    server = tmp_path / "apps/web/.next/standalone/server.js"
    server.parent.mkdir(parents=True)
    server.write_text(
        "import os\n"
        "assert 'TRADING_MAX_API_TOKEN' not in os.environ\n"
        "if os.environ.get('TRADING_MAX_WEB_SESSIONS') == '1':\n"
        "    assert 'PORTFOLIO_BACKEND_TOKEN' not in os.environ\n"
        "else:\n"
        "    assert os.environ['PORTFOLIO_BACKEND_TOKEN'] == 'synthetic-secret'\n"
        "assert os.environ['TRADING_MAX_ALLOWED_HOSTS'] == 'alias.example'\n"
        "print(*sorted(set(os.environ) - {'_', 'SHLVL', 'LC_CTYPE', '__CF_USER_TEXT_ENCODING'}))\n"
    )
    result = subprocess.run(
        ["/bin/bash", str(script)],
        env={
            "TRADING_MAX_STATE_ROOT": str(tmp_path),
            "TRADING_MAX_NODE_BINARY": sys.executable,
            "OPENAI_API_KEY": "synthetic-secret",
        },
        check=True,
        stdout=subprocess.PIPE,
        text=True,
    )
    assert set(result.stdout.split()) == {
        "HOSTNAME",
        "PORT",
        "TRADING_MAX_WEB_SESSIONS" if sessions else "PORTFOLIO_BACKEND_TOKEN",
        "PORTFOLIO_BACKEND_URL",
        "TRADING_MAX_ALLOWED_HOSTS",
        "TRADING_MAX_DEPLOYMENT_MODE",
        "TRADING_MAX_ENV",
        "TRADING_MAX_STATE_ROOT",
    }
