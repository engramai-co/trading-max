"""Exercise deploy/local/upgrade.sh across synthetic release tags and broker preview state."""

from __future__ import annotations

import base64
import fcntl
import hashlib
import io
import json
import os
import plistlib
import pty
import re
import shutil
import signal
import socket
import sqlite3
import stat
import subprocess
import sys
import tarfile
import time
import urllib.request
from contextlib import closing, suppress
from pathlib import Path

import pytest
from trading_max.cli import setup as cli_setup
from trading_max.infrastructure.migration_lock import HUB

from tools.build_broker_preview import create_broker_inputs, prepare_destination

from .conftest import seed_typed_snapshot_from_fixture

ROOT = Path(__file__).resolve().parents[3]
PROBE_NUMBER = f"{len(HUB) + 1:04d}"
LEGACY_PROBE = f"{PROBE_NUMBER}_upgrade_probe.sql"
HUB_PROBE = f"{PROBE_NUMBER}_hub_upgrade_probe.sql"
GIT = shutil.which("git")
PS = shutil.which("ps") or "/bin/ps"
MACOS_SERVICE_MODE = pytest.mark.skipif(
    sys.platform != "darwin", reason="exercises the macOS LaunchAgent service mode"
)
if GIT is None:  # pragma: no cover
    raise RuntimeError("git executable is required")


_ISOLATED_GIT_CONFIG_ARGS: tuple[str, ...] = (
    "-c",
    "init.templateDir=",
    "-c",
    "gc.auto=0",
    "-c",
    "maintenance.auto=false",
    "-c",
    "core.fsmonitor=false",
    "-c",
    "commit.gpgsign=false",
    "-c",
    "tag.gpgsign=false",
    "-c",
    f"core.excludesFile={os.devnull}",
    "-c",
    f"core.attributesFile={os.devnull}",
)


def _isolated_git_env(
    base_env: dict[str, str] | os._Environ[str] | None = None,
    *,
    home: Path | None = None,
) -> dict[str, str]:
    source = os.environ if base_env is None else base_env
    env = {k: v for k, v in source.items() if not k.startswith("GIT_")}
    if home is not None:
        env["HOME"] = str(home)
        env["XDG_CONFIG_HOME"] = str(home / ".config")
    else:
        env.pop("XDG_CONFIG_HOME", None)
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    env["GIT_ATTR_NOSYSTEM"] = "1"
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _git(*arguments: str, cwd: Path) -> str:
    result = subprocess.run(
        [GIT, *_ISOLATED_GIT_CONFIG_ARGS, *arguments],
        cwd=cwd,
        env=_isolated_git_env(),
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"git {' '.join(arguments)} failed in {cwd} with exit code {result.returncode}:\n"
            f"{result.stdout}{result.stderr}"
        )
    return result.stdout.strip()


def _configure_isolated_repo(repo: Path) -> None:
    info_dir = repo / ".git" / "info"
    info_dir.mkdir(parents=True, exist_ok=True)
    exclude = info_dir / "exclude"
    if not exclude.exists():
        exclude.write_text("", encoding="utf-8")
    for key, value in (
        ("user.name", "CI"),
        ("user.email", "ci@example.invalid"),
        ("gc.auto", "0"),
        ("maintenance.auto", "false"),
        ("core.fsmonitor", "false"),
        ("commit.gpgsign", "false"),
        ("tag.gpgsign", "false"),
        ("core.excludesFile", os.devnull),
        ("core.attributesFile", os.devnull),
    ):
        _git("config", key, value, cwd=repo)


def _free_ports(count: int = 2) -> list[int]:
    """Bind simultaneous loopback sockets so the OS assigns distinct free ports."""
    claims = os.environ.get("TRADING_MAX_CI_PORT_CLAIMS")
    sockets: list[socket.socket] = []
    ports: list[int] = []
    try:
        while len(ports) < count:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sockets.append(sock)
            sock.bind(("127.0.0.1", 0))
            port = int(sock.getsockname()[1])
            if claims:
                try:
                    (Path(claims) / f"port-{port}").touch(exist_ok=False)
                except FileExistsError:
                    if len(sockets) >= count + 16:
                        raise RuntimeError("Could not claim distinct upgrade ports") from None
                    continue
            ports.append(port)
        return ports
    finally:
        for sock in sockets:
            sock.close()


def _parse_semver(text: str) -> tuple[int, int, int] | None:
    text = text.strip().lstrip("v")
    parts = text.split(".")
    if len(parts) != 3 or not all(p.isdigit() for p in parts):
        return None
    return (int(parts[0]), int(parts[1]), int(parts[2]))


def _find_node22() -> Path | None:
    candidates: list[Path] = []
    if env_node := os.environ.get("TRADING_MAX_NODE_BINARY"):
        candidates.append(Path(env_node))
    if path_node := shutil.which("node"):
        candidates.append(Path(path_node))
    nvm_dir = Path.home() / ".nvm" / "versions" / "node"
    if nvm_dir.is_dir():
        for entry in sorted(nvm_dir.glob("v22.*/bin/node"), reverse=True):
            candidates.append(entry)
    for candidate in candidates:
        if not candidate.is_file() or not os.access(candidate, os.X_OK):
            continue
        probe = subprocess.run(
            [str(candidate), "--version"],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
        ver = _parse_semver(probe.stdout) if probe.returncode == 0 else None
        if ver is not None and ver[0] == 22 and ver >= (22, 19, 0):
            return candidate.resolve()
    return None


def _write_executable(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        path.unlink()
    path.write_text(content, encoding="utf-8")
    path.chmod(0o755)
    return path


def _host_site_packages() -> str:
    for entry in sys.path:
        p = Path(entry)
        if p.name == "site-packages" and (p / "fastapi").exists():
            return str(p)
    return next(p for p in sys.path if p.endswith("site-packages"))


def _configure_synthetic_venv(checkout: Path, py_paths: list[Path]) -> Path:
    base_py = Path(sys.executable).resolve()
    venv_dir = checkout / ".venv"
    venv_bin = venv_dir / "bin"
    venv_bin.mkdir(parents=True, exist_ok=True)
    py_link = venv_bin / "python"
    if py_link.exists() or py_link.is_symlink():
        py_link.unlink()
    py_link.symlink_to(base_py)
    (venv_dir / "pyvenv.cfg").write_text(
        f"home = {base_py.parent}\ninclude-system-site-packages = false\n",
        encoding="utf-8",
    )
    sp = (
        venv_dir
        / "lib"
        / f"python{sys.version_info.major}.{sys.version_info.minor}"
        / "site-packages"
    )
    sp.mkdir(parents=True, exist_ok=True)
    (sp / "host_deps.pth").write_text(f"{_host_site_packages()}\n", encoding="utf-8")
    path_list = [str(p) for p in py_paths]
    (sp / "sitecustomize.py").write_text(
        "import os, sys\n"
        "os.environ.setdefault('PYTHON_KEYRING_BACKEND', 'keyring.backends.null.Keyring')\n"
        f"for _p in reversed({path_list!r}):\n"
        "    if _p not in sys.path:\n"
        "        sys.path.insert(0, _p)\n",
        encoding="utf-8",
    )
    return py_link


def _build_mock_launchctl(bin_dir: Path, home: Path) -> Path:
    """Create a launchctl mock backed by real child processes inside a minimal launchd env."""
    state_dir = home / ".mock-launchd"
    script = bin_dir / "launchctl"
    return _write_executable(
        script,
        f"#!{sys.executable}\n"
        "from __future__ import annotations\n"
        "import json, os, plistlib, signal, subprocess, sys, time\n"
        "from pathlib import Path\n"
        f"STATE_DIR = Path({str(state_dir)!r})\n"
        "STATE_DIR.mkdir(parents=True, exist_ok=True)\n"
        "CALLS = STATE_DIR / 'calls.log'\n"
        "with CALLS.open('a', encoding='utf-8') as fh:\n"
        "    fh.write(json.dumps(sys.argv[1:]) + '\\n')\n"
        "\n"
        "def label_file(label: str) -> Path:\n"
        "    return STATE_DIR / f'{label}.json'\n"
        "\n"
        "def parse_target(target: str) -> str:\n"
        "    return target.split('/')[-1]\n"
        "\n"
        "def alive(pid: int) -> bool:\n"
        "    try:\n"
        "        os.kill(pid, 0)\n"
        "        return True\n"
        "    except ProcessLookupError:\n"
        "        return False\n"
        "\n"
        "def stop_pid(pid: int) -> None:\n"
        "    try:\n"
        "        os.killpg(pid, signal.SIGTERM)\n"
        "    except ProcessLookupError:\n"
        "        return\n"
        "    deadline = time.monotonic() + 10\n"
        "    while time.monotonic() < deadline:\n"
        "        if not alive(pid):\n"
        "            return\n"
        "        time.sleep(0.05)\n"
        "    try:\n"
        "        os.killpg(pid, signal.SIGKILL)\n"
        "    except ProcessLookupError:\n"
        "        pass\n"
        "\n"
        "def launchd_base_env() -> dict[str, str]:\n"
        "    base: dict[str, str] = {}\n"
        "    for key in ('HOME', 'USER', 'LOGNAME', 'TMPDIR', 'LANG', 'LC_ALL', 'PYTHON_KEYRING_BACKEND'):\n"
        "        if key in os.environ:\n"
        "            base[key] = os.environ[key]\n"
        "    base.setdefault('PYTHON_KEYRING_BACKEND', 'keyring.backends.null.Keyring')\n"
        "    return base\n"
        "\n"
        "def start_from_plist(plist_path: Path) -> int:\n"
        "    payload = plistlib.loads(plist_path.read_bytes())\n"
        "    args = [str(item) for item in payload['ProgramArguments']]\n"
        "    cwd = str(payload.get('WorkingDirectory') or Path.cwd())\n"
        "    env = launchd_base_env()\n"
        "    for k, v in (payload.get('EnvironmentVariables') or {}).items():\n"
        "        env[str(k)] = str(v)\n"
        "    out_path = Path(payload['StandardOutPath'])\n"
        "    err_path = Path(payload['StandardErrorPath'])\n"
        "    out_path.parent.mkdir(parents=True, exist_ok=True)\n"
        "    err_path.parent.mkdir(parents=True, exist_ok=True)\n"
        "    with out_path.open('ab') as out_f, err_path.open('ab') as err_f:\n"
        "        proc = subprocess.Popen(\n"
        "            args,\n"
        "            cwd=cwd,\n"
        "            env=env,\n"
        "            stdin=subprocess.DEVNULL,\n"
        "            stdout=out_f,\n"
        "            stderr=err_f,\n"
        "            start_new_session=True,\n"
        "        )\n"
        "    return proc.pid\n"
        "\n"
        "args = sys.argv[1:]\n"
        "if not args:\n"
        "    raise SystemExit(64)\n"
        "cmd = args[0]\n"
        "if cmd == 'print':\n"
        "    label = parse_target(args[1])\n"
        "    record_path = label_file(label)\n"
        "    if not record_path.is_file():\n"
        "        raise SystemExit(113)\n"
        "    record = json.loads(record_path.read_text(encoding='utf-8'))\n"
        "    pid = record.get('pid')\n"
        "    if isinstance(pid, int) and alive(pid):\n"
        "        print(f'{label} = {{\\n\\tstate = running\\n\\tpid = {pid}\\n}}')\n"
        "        raise SystemExit(0)\n"
        "    print(f'{label} = {{\\n\\tstate = not running\\n}}')\n"
        "    raise SystemExit(0)\n"
        "if cmd == 'bootstrap':\n"
        "    plist_path = Path(args[2])\n"
        "    payload = plistlib.loads(plist_path.read_bytes())\n"
        "    label = str(payload['Label'])\n"
        "    fail_boot = STATE_DIR / 'FAIL_BOOTSTRAP'\n"
        "    if fail_boot.is_file():\n"
        "        msg = fail_boot.read_text(encoding='utf-8').strip()\n"
        "        if not msg or msg == label or (Path(payload['WorkingDirectory']) / msg).exists():\n"
        "            print(f'forced bootstrap failure for {label}', file=sys.stderr)\n"
        "            raise SystemExit(37)\n"
        "    record_path = label_file(label)\n"
        "    if record_path.is_file():\n"
        "        existing = json.loads(record_path.read_text(encoding='utf-8'))\n"
        "        if isinstance(existing.get('pid'), int) and alive(existing['pid']):\n"
        "            raise SystemExit(0)\n"
        "    pid = start_from_plist(plist_path)\n"
        "    record_path.write_text(json.dumps({'label': label, 'plist': str(plist_path), 'pid': pid}), encoding='utf-8')\n"
        "    raise SystemExit(0)\n"
        "if cmd == 'kickstart':\n"
        "    target = args[-1]\n"
        "    label = parse_target(target)\n"
        "    record_path = label_file(label)\n"
        "    if not record_path.is_file():\n"
        "        raise SystemExit(113)\n"
        "    record = json.loads(record_path.read_text(encoding='utf-8'))\n"
        "    if isinstance(record.get('pid'), int):\n"
        "        stop_pid(record['pid'])\n"
        "    pid = start_from_plist(Path(record['plist']))\n"
        "    record['pid'] = pid\n"
        "    record_path.write_text(json.dumps(record), encoding='utf-8')\n"
        "    raise SystemExit(0)\n"
        "if cmd == 'bootout':\n"
        "    label = parse_target(args[1])\n"
        "    pause_label_file = STATE_DIR / 'PAUSE_BOOTOUT_LABEL'\n"
        "    if pause_label_file.is_file() and label in pause_label_file.read_text(encoding='utf-8').splitlines():\n"
        "        (STATE_DIR / 'BOOTOUT_PAUSED').write_text(label, encoding='utf-8')\n"
        "        for _ in range(150):\n"
        "            if not pause_label_file.is_file():\n"
        "                break\n"
        "            time.sleep(0.05)\n"
        "    fail_label_file = STATE_DIR / 'FAIL_BOOTOUT_LABEL'\n"
        "    if fail_label_file.is_file() and label in fail_label_file.read_text(encoding='utf-8').splitlines():\n"
        "        print(f'forced bootout failure for {label}', file=sys.stderr)\n"
        "        raise SystemExit(1)\n"
        "    record_path = label_file(label)\n"
        "    if not record_path.is_file():\n"
        "        raise SystemExit(0)\n"
        "    record = json.loads(record_path.read_text(encoding='utf-8'))\n"
        "    if isinstance(record.get('pid'), int):\n"
        "        stop_pid(record['pid'])\n"
        "    record_path.unlink(missing_ok=True)\n"
        "    raise SystemExit(0)\n"
        "raise SystemExit(64)\n",
    )


def _build_tool_shims(bin_dir: Path, checkout: Path) -> Path:
    """Provide offline uv, npm, and Node 22 shims that still run real checkout Python."""
    real_node = _find_node22()
    if real_node is not None:
        bin_dir.mkdir(parents=True, exist_ok=True)
        node_link = bin_dir / "node"
        if node_link.exists() or node_link.is_symlink():
            node_link.unlink()
        node_link.symlink_to(real_node)
        node_bin = real_node
    else:
        node_bin = _write_executable(
            bin_dir / "node",
            f"#!{sys.executable}\n"
            "import http.server, os, signal, sys\n"
            "from pathlib import Path\n"
            "if len(sys.argv) >= 2 and sys.argv[1] == '--version':\n"
            "    print('v22.22.2')\n"
            "    raise SystemExit(0)\n"
            "if len(sys.argv) >= 2 and sys.argv[1].endswith('server.js'):\n"
            "    host = os.environ.get('HOSTNAME', '127.0.0.1')\n"
            "    port = int(os.environ.get('PORT', '3413'))\n"
            "    version = (Path(sys.argv[1]).parents[2] / 'BUILD_ID').read_text(encoding='utf-8').strip()\n"
            "    class Handler(http.server.BaseHTTPRequestHandler):\n"
            "        def do_GET(self):\n"
            "            body = version.encode('utf-8')\n"
            "            self.send_response(200)\n"
            "            self.send_header('Content-Type', 'text/plain')\n"
            "            self.send_header('Content-Length', str(len(body)))\n"
            "            self.end_headers()\n"
            "            self.wfile.write(body)\n"
            "        def log_message(self, *_args):\n"
            "            pass\n"
            "    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))\n"
            "    http.server.ThreadingHTTPServer((host, port), Handler).serve_forever()\n"
            "raise SystemExit(0)\n",
        )

    host_site = _host_site_packages()
    base_py = str(Path(sys.executable).resolve())
    py_ver_dir = f"python{sys.version_info.major}.{sys.version_info.minor}"
    _write_executable(
        bin_dir / "uv",
        f"#!{sys.executable}\n"
        "import os, subprocess, sys, tomllib\n"
        "from pathlib import Path\n"
        f"CHECKOUT = Path({str(checkout)!r})\n"
        f"REAL_PYTHON = Path({sys.executable!r})\n"
        f"BASE_PYTHON = Path({base_py!r})\n"
        f"HOST_SITE = {host_site!r}\n"
        f"PY_VER_DIR = {py_ver_dir!r}\n"
        "CALLS_LOG = CHECKOUT.parent / 'shim-calls.log'\n"
        "with CALLS_LOG.open('a', encoding='utf-8') as fh:\n"
        "    fh.write('uv ' + ' '.join(sys.argv[1:]) + '\\n')\n"
        "def resolve_workspace_paths() -> list[str]:\n"
        "    root_toml = CHECKOUT / 'pyproject.toml'\n"
        "    if not root_toml.is_file():\n"
        "        print('missing pyproject.toml', file=sys.stderr)\n"
        "        raise SystemExit(2)\n"
        "    data = tomllib.loads(root_toml.read_text(encoding='utf-8'))\n"
        "    members = data.get('tool', {}).get('uv', {}).get('workspace', {}).get('members', [])\n"
        "    if not isinstance(members, list) or not members:\n"
        "        print('missing [tool.uv.workspace].members', file=sys.stderr)\n"
        "        raise SystemExit(2)\n"
        "    entries = []\n"
        "    has_api_member = False\n"
        "    for member in members:\n"
        "        mdir = CHECKOUT / str(member)\n"
        "        mpkg = mdir / 'pyproject.toml'\n"
        "        if not mdir.is_dir() or not mpkg.is_file():\n"
        "            print(f'missing workspace member: {member}', file=sys.stderr)\n"
        "            raise SystemExit(2)\n"
        "        mdata = tomllib.loads(mpkg.read_text(encoding='utf-8'))\n"
        "        mname = str(mdata.get('project', {}).get('name') or '')\n"
        "        if (mdir / 'src').is_dir():\n"
        "            entries.append(str(mdir / 'src'))\n"
        "        else:\n"
        "            entries.append(str(mdir))\n"
        "        if mname == 'trading-max-api' or (mdir / 'trading_max_api' / '__init__.py').is_file():\n"
        "            has_api_member = True\n"
        "    if not has_api_member and (CHECKOUT / 'services' / 'api' / 'trading_max_api' / '__init__.py').is_file():\n"
        "        entries.append(str(CHECKOUT))\n"
        "    return entries\n"
        "args = sys.argv[1:]\n"
        "if not args:\n"
        "    raise SystemExit(2)\n"
        "if args[0] == 'sync':\n"
        "    if (CHECKOUT / 'FORCE_UV_FAIL').exists() or (CHECKOUT.parent / 'FORCE_UV_GLOBAL_FAIL').exists():\n"
        "        print('forced uv sync failure', file=sys.stderr)\n"
        "        raise SystemExit(37)\n"
        "    py_list = resolve_workspace_paths()\n"
        "    venv_dir = CHECKOUT / '.venv'\n"
        "    if (venv_dir / 'bin').is_dir():\n"
        "        py_link = venv_dir / 'bin/python'\n"
        "        if py_link.exists() or py_link.is_symlink():\n"
        "            py_link.unlink()\n"
        "        py_link.symlink_to(BASE_PYTHON)\n"
        "        (venv_dir / 'pyvenv.cfg').write_text(\n"
        "            f'home = {BASE_PYTHON.parent}\\ninclude-system-site-packages = false\\n',\n"
        "            encoding='utf-8',\n"
        "        )\n"
        "        sp = venv_dir / 'lib' / PY_VER_DIR / 'site-packages'\n"
        "        sp.mkdir(parents=True, exist_ok=True)\n"
        "        (sp / 'host_deps.pth').write_text(f'{HOST_SITE}\\n', encoding='utf-8')\n"
        "        (sp / 'sitecustomize.py').write_text(\n"
        "            'import os, sys\\n'\n"
        "            \"os.environ.setdefault('PYTHON_KEYRING_BACKEND', 'keyring.backends.null.Keyring')\\n\"\n"
        "            f'for _p in reversed({py_list!r}):\\n'\n"
        "            '    if _p not in sys.path:\\n'\n"
        "            '        sys.path.insert(0, _p)\\n',\n"
        "            encoding='utf-8',\n"
        "        )\n"
        "    raise SystemExit(0)\n"
        "if args[0] == 'run':\n"
        "    rest = args[1:]\n"
        "    while rest and rest[0].startswith('--'):\n"
        "        flag = rest.pop(0)\n"
        "        if flag in {'--package', '--group', '--directory'} and rest:\n"
        "            rest.pop(0)\n"
        "    if not rest:\n"
        "        raise SystemExit(2)\n"
        "    env = os.environ.copy()\n"
        "    py_paths = ':'.join(resolve_workspace_paths())\n"
        "    env['PYTHONPATH'] = py_paths + (f':{env[\"PYTHONPATH\"]}' if env.get('PYTHONPATH') else '')\n"
        "    env.setdefault('PYTHON_KEYRING_BACKEND', 'keyring.backends.null.Keyring')\n"
        "    run_py = CHECKOUT / '.venv/bin/python'\n"
        "    exec_py = str(run_py) if run_py.exists() else str(REAL_PYTHON)\n"
        "    cmd = rest.pop(0)\n"
        "    if cmd == 'trading-max':\n"
        "        if (CHECKOUT / 'FORCE_SETUP_FAIL').exists():\n"
        "            print('forced setup failure', file=sys.stderr)\n"
        "            raise SystemExit(1)\n"
        "        os.execvpe(exec_py, [exec_py, '-m', 'trading_max.cli', *rest], env)\n"
        "    if cmd in {'python', 'python3'}:\n"
        "        if 'install-macos-service.py' in ' '.join(rest) and (CHECKOUT.parent / 'FORCE_ROLLBACK_INSTALL_FAIL').exists():\n"
        "            if (CHECKOUT / 'VERSION').read_text(encoding='utf-8').strip() == '1.97.17':\n"
        "                print('forced install-macos-service failure during rollback', file=sys.stderr)\n"
        "                raise SystemExit(29)\n"
        "        os.execvpe(exec_py, [exec_py, *rest], env)\n"
        "    os.execvpe(cmd, [cmd, *rest], env)\n"
        "raise SystemExit(2)\n",
    )

    _write_executable(
        bin_dir / "npm",
        f"#!{sys.executable}\n"
        "import json, shlex, sys\n"
        "from pathlib import Path\n"
        f"CHECKOUT = Path({str(checkout)!r})\n"
        "CALLS_LOG = CHECKOUT.parent / 'shim-calls.log'\n"
        "with CALLS_LOG.open('a', encoding='utf-8') as fh:\n"
        "    fh.write('npm ' + ' '.join(sys.argv[1:]) + '\\n')\n"
        "args = sys.argv[1:]\n"
        "if args == ['run', 'oauth:install']:\n"
        "    if (CHECKOUT / 'FORCE_OAUTH_FAIL').exists():\n"
        "        print('forced oauth install failure', file=sys.stderr)\n"
        "        raise SystemExit(1)\n"
        "    root_pkg = json.loads((CHECKOUT / 'package.json').read_text(encoding='utf-8'))\n"
        "    script_cmd = str((root_pkg.get('scripts') or {}).get('oauth:install') or '')\n"
        "    toks = shlex.split(script_cmd)\n"
        "    prefix_rel = ''\n"
        "    for i, tok in enumerate(toks):\n"
        "        if tok == '--prefix' and i + 1 < len(toks):\n"
        "            prefix_rel = toks[i + 1]\n"
        "            break\n"
        "        if tok.startswith('--prefix='):\n"
        "            prefix_rel = tok.split('=', 1)[1]\n"
        "            break\n"
        "    if not prefix_rel or not (CHECKOUT / prefix_rel / 'package.json').is_file():\n"
        "        print(f'invalid oauth:install prefix: {prefix_rel!r}', file=sys.stderr)\n"
        "        raise SystemExit(1)\n"
        "    pkg = CHECKOUT / prefix_rel / 'node_modules/@earendil-works/pi-ai/package.json'\n"
        "    pkg.parent.mkdir(parents=True, exist_ok=True)\n"
        "    pkg.write_text(json.dumps({'version': 'synthetic'}), encoding='utf-8')\n"
        "    raise SystemExit(0)\n"
        "if 'ci' in args:\n"
        "    if (CHECKOUT / 'apps/web/FORCE_NPM_CI_FAIL').exists() or (CHECKOUT.parent / 'FORCE_NPM_GLOBAL_FAIL').exists():\n"
        "        print('forced npm ci failure', file=sys.stderr)\n"
        "        raise SystemExit(1)\n"
        "    raise SystemExit(0)\n"
        "if 'build' in args:\n"
        "    if (CHECKOUT / 'apps/web/FORCE_WEB_BUILD_FAIL').exists():\n"
        "        print('forced web build failure', file=sys.stderr)\n"
        "        raise SystemExit(1)\n"
        "    version = (CHECKOUT / 'VERSION').read_text(encoding='utf-8').strip()\n"
        "    next_dir = CHECKOUT / 'apps/web/.next'\n"
        "    standalone = next_dir / 'standalone'\n"
        "    standalone.mkdir(parents=True, exist_ok=True)\n"
        "    (next_dir / 'BUILD_ID').write_text(f'synthetic-{version}\\n', encoding='utf-8')\n"
        "    (standalone / 'server.js').write_text(\n"
        "        \"const http = require('node:http');\\n\"\n"
        "        \"const fs = require('node:fs');\\n\"\n"
        "        \"const path = require('node:path');\\n\"\n"
        '        "process.chdir(__dirname);\\n"\n'
        "        \"const host = process.env.HOSTNAME || '127.0.0.1';\\n\"\n"
        "        \"const port = Number(process.env.PORT || '3413');\\n\"\n"
        "        \"const buildId = fs.readFileSync(path.join(__dirname, '..', 'BUILD_ID'), 'utf8').trim();\\n\"\n"
        '        "const server = http.createServer((_req, res) => {\\n"\n'
        "        \"  if (_req.url === '/api/backend/dashboard/lens/overview?detail=summary') {\\n\"\n"
        "        \"    const target = new URL('/v1/dashboard/lens/overview?detail=summary', process.env.PORTFOLIO_BACKEND_URL);\\n\"\n"
        '        "    return http.get(target, upstream => { res.writeHead(upstream.statusCode); upstream.pipe(res); });\\n"\n'
        '        "  }\\n"\n'
        "        \"  res.writeHead(200, { 'Content-Type': 'text/plain' });\\n\"\n"
        '        "  res.end(buildId);\\n"\n'
        '        "});\\n"\n'
        "        \"process.on('SIGTERM', () => server.close(() => process.exit(0)));\\n\"\n"
        '        "server.listen(port, host);\\n",\n'
        "        encoding='utf-8',\n"
        "    )\n"
        "    raise SystemExit(0)\n"
        "raise SystemExit(0)\n",
    )
    return node_bin


def _set_package_version(checkout: Path, version: str) -> None:
    hub_init = checkout / "hub/backend/src/trading_max/__init__.py"
    init = hub_init if hub_init.is_file() else checkout / "backend/src/trading_max/__init__.py"
    text, count = re.subn(
        r'__version__ = "[^"]+"', f'__version__ = "{version}"', init.read_text(encoding="utf-8")
    )
    assert count == 1, "synthetic checkout needs exactly one __version__ assignment"
    init.write_text(text, encoding="utf-8")


def _render_synthetic_root_pyproject(
    *,
    version: str,
    members: tuple[str, ...],
    packaged_api: bool,
) -> str:
    rendered_members = ", ".join(f'"{member}"' for member in members)
    if packaged_api:
        return (
            "[project]\n"
            'name = "trading-max"\n'
            f'version = "{version}"\n'
            'requires-python = ">=3.12,<3.13"\n'
            "dependencies = [\n"
            '    "trading-max-api",\n'
            "]\n"
            "\n"
            "[tool.uv]\n"
            "package = false\n"
            "\n"
            "[tool.uv.workspace]\n"
            f"members = [{rendered_members}]\n"
            "\n"
            "[tool.uv.sources]\n"
            "trading-max-api = { workspace = true }\n"
            "trading-max-backend = { workspace = true }\n"
        )
    return (
        "[project]\n"
        'name = "trading-max"\n'
        f'version = "{version}"\n'
        'requires-python = ">=3.12,<3.13"\n'
        "dependencies = [\n"
        '    "fastapi>=0.141,<1",\n'
        '    "httpx>=0.28,<1",\n'
        '    "keyring>=25,<26",\n'
        '    "uvicorn[standard]>=0.52,<1",\n'
        '    "yfinance>=0.2.54",\n'
        "]\n"
        "\n"
        "[tool.uv]\n"
        "package = false\n"
        "\n"
        "[tool.uv.workspace]\n"
        f"members = [{rendered_members}]\n"
    )


def _write_synthetic_api_pyproject(dest: Path, *, version: str) -> None:
    source = ROOT / "services/api/pyproject.toml"
    if not source.is_file():
        source = ROOT / "hub/api/pyproject.toml"
    text, count = re.subn(
        r'(?m)^version = "[^"]+"$',
        f'version = "{version}"',
        source.read_text(encoding="utf-8"),
        count=1,
    )
    assert count == 1, "API package pyproject.toml needs exactly one version assignment"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(text, encoding="utf-8")


def _rewrite_api_entrypoint_scripts(checkout: Path, *, legacy: bool) -> None:
    module_prefix = "services.api.trading_max_api" if legacy else "trading_max_api"
    for script_rel in (
        "deploy/local/run-api.sh",
        "deploy/local/run-worker.sh",
        "deploy/local/start.sh",
    ):
        script_path = checkout / script_rel
        if not script_path.is_file():
            continue
        text = script_path.read_text(encoding="utf-8")
        updated = re.sub(
            r"(?<![A-Za-z0-9_.])-m\s+(?:services\.api\.)?trading_max_api(\.worker_main)?\b",
            lambda m: f"-m {module_prefix}{m.group(1) or ''}",
            text,
        )
        if updated != text:
            script_path.write_text(updated, encoding="utf-8")


def _rewrite_api_uvicorn_and_imports(api_pkg_dir: Path, *, legacy: bool) -> None:
    main_py = api_pkg_dir / "__main__.py"
    if main_py.is_file():
        main_text = main_py.read_text(encoding="utf-8")
        prefix = "services.api." if legacy else ""
        updated_main = re.sub(
            r'"(?:services\.api\.)?trading_max_api\.app:(app|create_app)"',
            rf'"{prefix}trading_max_api.app:\1"',
            main_text,
        )
        if updated_main != main_text:
            main_py.write_text(updated_main, encoding="utf-8")
    if not legacy:
        for api_py in api_pkg_dir.rglob("*.py"):
            text = api_py.read_text(encoding="utf-8")
            updated = text.replace("services.api.trading_max_api", "trading_max_api")
            if updated != text:
                api_py.write_text(updated, encoding="utf-8")


def _rewrite_package_json_api_scripts(checkout: Path, *, legacy: bool) -> None:
    pkg_path = checkout / "package.json"
    if not pkg_path.is_file():
        return
    text = pkg_path.read_text(encoding="utf-8")
    prefix = "services.api." if legacy else ""
    updated = re.sub(
        r"uvicorn\s+(?:services\.api\.)?trading_max_api\.app:(app|create_app)\b",
        rf"uvicorn {prefix}trading_max_api.app:\1",
        text,
    )
    if updated != text:
        pkg_path.write_text(updated, encoding="utf-8")


def _rewrite_package_json_oauth_prefix(checkout: Path, *, legacy: bool) -> None:
    pkg_path = checkout / "package.json"
    if not pkg_path.is_file():
        return
    text = pkg_path.read_text(encoding="utf-8")
    if legacy:
        updated = text.replace(
            "hub/backend/src/trading_max/synthesis/_pi",
            "backend/src/trading_max/synthesis/_pi",
        )
    else:
        updated = re.sub(
            r"(?<!hub/)backend/src/trading_max/synthesis/_pi",
            "hub/backend/src/trading_max/synthesis/_pi",
            text,
        )
    if updated != text:
        pkg_path.write_text(updated, encoding="utf-8")


def _rewrite_onboarding_api_module(backend_src_dir: Path, *, legacy: bool) -> None:
    onboarding_py = backend_src_dir / "trading_max" / "onboarding.py"
    if not onboarding_py.is_file():
        return
    text = onboarding_py.read_text(encoding="utf-8")
    target = '"-m", "services.api.trading_max_api"' if legacy else '"-m", "trading_max_api"'
    updated = re.sub(
        r'"-m",\s*"(?:services\.api\.)?trading_max_api"',
        target,
        text,
    )
    if updated != text:
        onboarding_py.write_text(updated, encoding="utf-8")


def _configure_legacy_checkout_files(checkout: Path, *, version: str) -> None:
    (checkout / "pyproject.toml").write_text(
        _render_synthetic_root_pyproject(
            version=version,
            members=("backend",),
            packaged_api=False,
        ),
        encoding="utf-8",
    )
    (checkout / "services/api/pyproject.toml").unlink(missing_ok=True)
    for init_rel in ("services/__init__.py", "services/api/__init__.py"):
        init_dest = checkout / init_rel
        init_src = ROOT / init_rel
        init_dest.parent.mkdir(parents=True, exist_ok=True)
        if init_src.is_file():
            shutil.copy2(init_src, init_dest)
        elif not init_dest.is_file():
            init_dest.write_text("", encoding="utf-8")
    _rewrite_api_entrypoint_scripts(checkout, legacy=True)
    _rewrite_api_uvicorn_and_imports(checkout / "services/api/trading_max_api", legacy=True)
    _rewrite_package_json_api_scripts(checkout, legacy=True)
    _rewrite_package_json_oauth_prefix(checkout, legacy=True)
    _rewrite_onboarding_api_module(checkout / "backend/src", legacy=True)


_LEGACY_CHECKOUT_TREE_MAP: tuple[tuple[str, str], ...] = (
    ("hub/backend/src", "backend/src"),
    ("hub/backend/migrations", "backend/migrations"),
    ("hub/api/trading_max_api", "services/api/trading_max_api"),
    ("deploy/local", "deploy/local"),
)
_LEGACY_CHECKOUT_FILE_MAP: tuple[tuple[str, str], ...] = (
    ("VERSION", "VERSION"),
    (".gitignore", ".gitignore"),
    ("hub/backend/pyproject.toml", "backend/pyproject.toml"),
    ("package.json", "package.json"),
    ("apps/web/package.json", "apps/web/package.json"),
)


def _copy_legacy_checkout_sources(checkout: Path) -> None:
    ignore = shutil.ignore_patterns("__pycache__", "*.py[cod]", ".DS_Store", "node_modules")
    for src_rel, dest_rel in _LEGACY_CHECKOUT_TREE_MAP:
        shutil.copytree(ROOT / src_rel, checkout / dest_rel, ignore=ignore)
    for src_rel, dest_rel in _LEGACY_CHECKOUT_FILE_MAP:
        dest = checkout / dest_rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / src_rel, dest)
    helper = checkout / "backend/src/trading_max/synthesis/_pi"
    helper.mkdir(parents=True, exist_ok=True)
    (helper / "package.json").write_text('{"name":"synthetic-login","private":true}\n')
    package = checkout / "package.json"
    metadata = json.loads(package.read_text())
    metadata["scripts"]["oauth:install"] = (
        "npm --prefix backend/src/trading_max/synthesis/_pi ci --ignore-scripts --no-audit --no-fund"
    )
    package.write_text(json.dumps(metadata))


def _stage_probe(checkout: Path, migration: Path) -> None:
    lock = migration.parent.parent / "src/trading_max/infrastructure/migration_lock.py"
    last = f"  {next(reversed(HUB))}\n"
    entry = f"{hashlib.sha256(migration.read_bytes()).hexdigest()}  {migration.name}\n"
    source = lock.read_text(encoding="utf-8")
    assert source.count(last) == 1
    lock.write_text(source.replace(last, last + entry), encoding="utf-8")
    _git("add", str(lock.relative_to(checkout)), str(migration.relative_to(checkout)), cwd=checkout)


def _create_synthetic_checkout(tmp_path: Path, *, dir_name: str = "checkout with spaces") -> Path:
    checkout = tmp_path / dir_name
    checkout.mkdir()
    _copy_legacy_checkout_sources(checkout)
    _configure_legacy_checkout_files(checkout, version="1.97.16")

    _configure_synthetic_venv(checkout, [checkout / "backend" / "src", checkout])

    _git("init", "--template=", "-b", "main", cwd=checkout)
    _configure_isolated_repo(checkout)
    (checkout / "VERSION").write_text("1.97.16\n", encoding="utf-8")
    _set_package_version(checkout, "1.97.16")
    _git("add", ".", cwd=checkout)
    _git("commit", "-m", "synthetic v1.97.16", cwd=checkout)
    _git("tag", "-a", "v1.97.16", "-m", "Synthetic 1.97.16", cwd=checkout)
    _git("tag", "archive/tauri-final-2026-12", cwd=checkout)

    (checkout / "VERSION").write_text("1.97.17\n", encoding="utf-8")
    _set_package_version(checkout, "1.97.17")
    _git("add", "VERSION", "backend/src/trading_max/__init__.py", cwd=checkout)
    _git("commit", "-m", "synthetic v1.97.17", cwd=checkout)
    _git("tag", "-a", "v1.97.17", "-m", "Synthetic 1.97.17", cwd=checkout)

    (checkout / "VERSION").write_text("1.97.18\n", encoding="utf-8")
    (checkout / "apps/web/FORCE_WEB_BUILD_FAIL").write_text("fail\n", encoding="utf-8")
    _git("add", "VERSION", "apps/web/FORCE_WEB_BUILD_FAIL", cwd=checkout)
    _git("commit", "-m", "synthetic failing build v1.97.18", cwd=checkout)
    _git("tag", "-a", "v1.97.18", "-m", "Synthetic 1.97.18", cwd=checkout)

    _git("checkout", "--detach", "refs/tags/v1.97.17", cwd=checkout)
    (checkout / "VERSION").write_text("1.97.19\n", encoding="utf-8")
    system_py = checkout / "services/api/trading_max_api/routes/system.py"
    system_py.write_text(
        system_py.read_text(encoding="utf-8").replace(
            'status="ready" if ready else "not_ready"',
            'status="not_ready"',
        ),
        encoding="utf-8",
    )
    _git("add", "VERSION", "services/api/trading_max_api/routes/system.py", cwd=checkout)
    _git("commit", "-m", "synthetic broken readiness v1.97.19", cwd=checkout)
    _git("tag", "-a", "v1.97.19", "-m", "Synthetic 1.97.19", cwd=checkout)

    _git("checkout", "--detach", "refs/tags/v1.97.17", cwd=checkout)
    (checkout / "VERSION").write_text("1.97.20\n", encoding="utf-8")
    probe = checkout / "backend/migrations" / LEGACY_PROBE
    probe.write_text(
        "CREATE TABLE IF NOT EXISTS upgrade_schema_probe (id INTEGER PRIMARY KEY, note TEXT NOT NULL);\n",
        encoding="utf-8",
    )
    _stage_probe(checkout, probe)
    system_py.write_text(
        system_py.read_text(encoding="utf-8").replace(
            'status="ready" if ready else "not_ready"',
            'status="not_ready"',
        ),
        encoding="utf-8",
    )
    _git(
        "add",
        "VERSION",
        "services/api/trading_max_api/routes/system.py",
        cwd=checkout,
    )
    _git("commit", "-m", "synthetic schema migration failing readiness v1.97.20", cwd=checkout)
    _git("tag", "-a", "v1.97.20", "-m", "Synthetic 1.97.20", cwd=checkout)

    _git("checkout", "-B", "main", "refs/tags/v1.97.16", cwd=checkout)
    return checkout


def _seed_broker_preview_state(
    state_root: Path,
    research_root: Path | None,
    monkeypatch: pytest.MonkeyPatch,
    *,
    api_port: int,
    web_port: int,
) -> None:
    """Create a synthetic broker-mock-preview state directory without network calls."""
    from trading_max_api.artifacts import ArtifactStore

    prepare_destination(state_root)
    fake_markets = {
        "NVDA": {
            "source": "yahoo-finance",
            "symbol": "NVDA",
            "name": "NVIDIA Corp",
            "currency": "USD",
            "exchange": "NASDAQ",
            "quote": 120.0,
            "daily": {"2026-01-02": 100.0, "2026-03-02": 110.0},
            "splits": {},
        },
        "VWRP.L": {
            "source": "yahoo-finance",
            "symbol": "VWRP.L",
            "name": "Vanguard FTSE All-World UCITS ETF",
            "currency": "GBP",
            "exchange": "LSE",
            "quote": 105.0,
            "daily": {"2026-01-02": 100.0, "2026-03-02": 102.0},
            "splits": {},
        },
        "GBPUSD=X": {
            "source": "yahoo-finance",
            "symbol": "GBPUSD=X",
            "name": "GBP/USD",
            "currency": "USD",
            "exchange": "CCY",
            "quote": 1.25,
            "daily": {"2026-01-02": 1.25, "2026-03-02": 1.25},
            "splits": {},
        },
    }
    monkeypatch.setattr(
        "tools.build_broker_preview.fetch_market_inputs",
        lambda symbol, _start, _cache: (symbol, fake_markets[symbol]),
    )
    fixture = {
        "start_date": "2026-01-01",
        "deposit_date": "2026-01-01",
        "fills": [
            {"date": "2026-01-05", "fraction": 0.5},
            {"date": "2026-03-05", "fraction": 0.5},
        ],
        "accounts": {
            "invest": {"positions": {"NVDA": 10}, "cash_gbp": 500.0},
            "isa": {"positions": {"VWRP.L": 10}, "cash_gbp": 500.0},
        },
    }
    create_broker_inputs(state_root, fixture)
    if research_root is not None:
        seed_typed_snapshot_from_fixture(research_root, ArtifactStore(state_root))
    assert cli_setup(state_root) == 0

    env_path = state_root / "secrets" / "trading_max.env"
    lines = [
        line
        for line in env_path.read_text(encoding="utf-8").splitlines()
        if not line.startswith(
            (
                "TRADING_MAX_API_PORT=",
                "PORTFOLIO_BACKEND_URL=",
                "TRADING_MAX_ALLOWED_ORIGINS=",
                "TRADING_MAX_WEB_PORT=",
                "TRADING_MAX_SECTOR_MONITOR_ENABLED=",
                "TRADING_MAX_DASHBOARD_PREWARM_SECONDS=",
                "PYTHON_KEYRING_BACKEND=",
            )
        )
    ]
    lines.extend(
        [
            f"TRADING_MAX_API_PORT={api_port}",
            f"TRADING_MAX_WEB_PORT={web_port}",
            f"PORTFOLIO_BACKEND_URL=http://127.0.0.1:{api_port}",
            f"TRADING_MAX_ALLOWED_ORIGINS=http://127.0.0.1:{web_port},http://localhost:{web_port}",
            "TRADING_MAX_SECTOR_MONITOR_ENABLED=false",
            "TRADING_MAX_DASHBOARD_PREWARM_SECONDS=0",
            "PYTHON_KEYRING_BACKEND=keyring.backends.null.Keyring",
        ]
    )
    env_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    env_path.chmod(0o600)


def _fetch_json(url: str) -> dict:
    with urllib.request.urlopen(url, timeout=3) as response:  # noqa: S310
        assert response.status == 200
        return json.load(response)


def _wait_ready(api_port: int, web_port: int, timeout: float = 30.0) -> tuple[dict, str]:
    deadline = time.monotonic() + timeout
    last_err = ""
    while time.monotonic() < deadline:
        try:
            ready = _fetch_json(f"http://127.0.0.1:{api_port}/ready")
            if (
                ready.get("status") == "ready"
                and ready.get("bootstrapError") is None
                and isinstance(ready.get("worker"), dict)
                and ready["worker"].get("healthy") is True
            ):
                with urllib.request.urlopen(  # noqa: S310
                    f"http://127.0.0.1:{web_port}/", timeout=3
                ) as web_resp:
                    if web_resp.status == 200:
                        return ready, web_resp.read().decode("utf-8").strip()
        except Exception as exc:
            last_err = str(exc)
        time.sleep(0.25)
    raise AssertionError(f"service did not become ready on {api_port}/{web_port}: {last_err}")


def _collect_descendants(root_pid: int) -> tuple[list[int], list[int]]:
    res = subprocess.run(
        [PS, "-axo", "pid=,ppid=,pgid="],
        capture_output=True,
        text=True,
        check=False,
        timeout=5,
    )
    if res.returncode != 0:
        return [], []
    by_parent: dict[int, list[tuple[int, int]]] = {}
    for line in res.stdout.splitlines():
        parts = line.split()
        if len(parts) == 3 and all(p.isdigit() for p in parts):
            pid, ppid, pgid = int(parts[0]), int(parts[1]), int(parts[2])
            by_parent.setdefault(ppid, []).append((pid, pgid))
    pids: list[int] = []
    pgids: set[int] = set()
    queue = [root_pid]
    seen = {root_pid}
    while queue:
        cur = queue.pop(0)
        for cpid, cpgid in by_parent.get(cur, []):
            pids.append(cpid)
            pgids.add(cpgid)
            if cpid not in seen:
                seen.add(cpid)
                queue.append(cpid)
    return pids, sorted(pgids)


def _wait_for_upgrade_locks(checkout: Path, state: Path) -> None:
    deadline = time.monotonic() + 5
    for path in (
        checkout / ".git/trading-max-upgrade.lock",
        state.with_name(f".{state.name}.trading-max-upgrade.lock"),
        state / "runtime/upgrade.lock",
    ):
        with path.open("r+") as lock:
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        pytest.fail(f"upgrade lock still held after SIGKILL: {path}")
                    time.sleep(0.05)


def _wait_for_process_group_exit(pid: int, pgid: int) -> None:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        table = subprocess.check_output([PS, "-axo", "pid=,pgid="], text=True, timeout=5)
        if all(
            int(process) != pid and int(group) != pgid
            for process, group in (line.split() for line in table.splitlines())
        ):
            return
        time.sleep(0.05)
    pytest.fail(f"process {pid} or group {pgid} still present after SIGKILL")


def _pid_running(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except (ProcessLookupError, PermissionError):
        return False
    res = subprocess.run(
        [PS, "-p", str(pid), "-o", "state="],
        capture_output=True,
        text=True,
        check=False,
        timeout=5,
    )
    state = res.stdout.strip()
    return bool(state) and not state.startswith("Z")


def _stop_pid_tree(pid: int) -> None:
    desc_pids, pgids = _collect_descendants(pid)
    all_pids = [pid, *desc_pids]
    with suppress(ProcessLookupError, PermissionError):
        os.kill(pid, signal.SIGTERM)
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        if not any(_pid_running(p) for p in all_pids):
            return
        time.sleep(0.1)
    for pgid in pgids:
        if pgid > 1 and pgid != os.getpgrp():
            with suppress(ProcessLookupError, PermissionError):
                os.killpg(pgid, signal.SIGKILL)
    for p in all_pids:
        with suppress(ProcessLookupError, PermissionError):
            os.kill(p, signal.SIGKILL)


def _cleanup_mock_services(home: Path, state_root: Path) -> None:
    mock_dir = home / ".mock-launchd"
    if mock_dir.is_dir():
        for rec in mock_dir.glob("*.json"):
            with suppress(Exception):
                pid = json.loads(rec.read_text(encoding="utf-8")).get("pid")
                if isinstance(pid, int):
                    with suppress(ProcessLookupError, PermissionError):
                        os.killpg(pid, signal.SIGTERM)
        deadline = time.monotonic() + 8.0
        for rec in mock_dir.glob("*.json"):
            with suppress(Exception):
                pid = json.loads(rec.read_text(encoding="utf-8")).get("pid")
                if isinstance(pid, int):
                    while time.monotonic() < deadline:
                        if not _pid_running(pid):
                            break
                        time.sleep(0.1)
                    with suppress(ProcessLookupError, PermissionError):
                        os.killpg(pid, signal.SIGKILL)
                    with suppress(ProcessLookupError, PermissionError):
                        os.kill(pid, signal.SIGKILL)
    pid_file = state_root / "runtime" / "start.pid"
    if pid_file.is_file():
        with suppress(Exception):
            pid = int(pid_file.read_text(encoding="utf-8").strip())
            _stop_pid_tree(pid)


@pytest.fixture
def upgrade_env(tmp_path: Path, research_root: Path, monkeypatch: pytest.MonkeyPatch, request):
    home = tmp_path / "home"
    home.mkdir()
    state_root = tmp_path / "custom state root"
    bin_dir = tmp_path / "bin"
    api_port, web_port = _free_ports(2)
    checkout = _create_synthetic_checkout(tmp_path)
    launchctl = _build_mock_launchctl(bin_dir, home)
    node_bin = _build_tool_shims(bin_dir, checkout)

    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("TRADING_MAX_STATE_ROOT", str(state_root))
    monkeypatch.setenv("TRADING_MAX_LAUNCHCTL", str(launchctl))
    monkeypatch.setenv("TRADING_MAX_NODE_BINARY", str(node_bin))
    monkeypatch.setenv("PYTHON_KEYRING_BACKEND", "keyring.backends.null.Keyring")

    _seed_broker_preview_state(
        state_root,
        None if getattr(request, "param", "") == "before_first_sync" else research_root,
        monkeypatch,
        api_port=api_port,
        web_port=web_port,
    )

    env = {
        **_isolated_git_env(home=home),
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "TRADING_MAX_STATE_ROOT": str(state_root),
        "TRADING_MAX_LAUNCHCTL": str(launchctl),
        "TRADING_MAX_NODE_BINARY": str(node_bin),
        "TRADING_MAX_API_PORT": str(api_port),
        "TRADING_MAX_WEB_PORT": str(web_port),
        "PYTHON_KEYRING_BACKEND": "keyring.backends.null.Keyring",
    }
    subprocess.run(
        [str(bin_dir / "npm"), "run", "oauth:install"],
        cwd=checkout,
        env=env,
        check=True,
        timeout=30,
    )
    subprocess.run(
        [str(bin_dir / "npm"), "--prefix", "apps/web", "run", "build"],
        cwd=checkout,
        env=env,
        check=True,
        timeout=30,
    )

    try:
        yield {
            "tmp_path": tmp_path,
            "home": home,
            "state_root": state_root,
            "checkout": checkout,
            "bin_dir": bin_dir,
            "launchctl": launchctl,
            "node_bin": node_bin,
            "api_port": api_port,
            "web_port": web_port,
            "env": env,
        }
    finally:
        _cleanup_mock_services(home, state_root)


def test_upgrade_missing_pointer_preserves_existing_snapshot(upgrade_env: dict) -> None:
    checkout = upgrade_env["checkout"]
    state = upgrade_env["state_root"]
    latest = state / "latest.json"
    run = json.loads(latest.read_bytes())["run_id"]
    manifest = state / "snapshots" / run / "manifest.json"
    original = manifest.read_bytes()
    latest.unlink()
    result = subprocess.run(
        ["/bin/bash", "deploy/local/upgrade.sh", "--trust-local-tag", "v1.97.17"],
        cwd=checkout,
        env=upgrade_env["env"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 64
    assert "latest.json" in result.stderr and "repair" in result.stderr
    assert not (state / "runtime/upgrade-journal.json").exists()
    assert not (checkout / ".git/trading-max-upgrade-journal.json").exists()
    assert not latest.exists() and manifest.read_bytes() == original


@pytest.mark.parametrize("upgrade_env", ["before_first_sync"], indirect=True)
def test_upgrade_waits_for_first_snapshot_without_stopping_services(
    upgrade_env: dict, research_root: Path
) -> None:
    from trading_max_api.artifacts import ArtifactStore

    checkout = upgrade_env["checkout"]
    state = upgrade_env["state_root"]
    env = upgrade_env["env"]
    api_port = upgrade_env["api_port"]
    head = _git("rev-parse", "HEAD", cwd=checkout)
    command = ["/bin/bash", "deploy/local/upgrade.sh", "--trust-local-tag", "v1.97.17"]
    assert not (state / "latest.json").exists()
    proc = subprocess.Popen(
        ["/bin/bash", "deploy/local/start.sh"], cwd=checkout, env=env, start_new_session=True
    )
    try:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            with suppress(OSError):
                ready = _fetch_json(f"http://127.0.0.1:{api_port}/ready")
                if (ready.get("worker") or {}).get("healthy"):
                    break
            time.sleep(0.25)
        else:
            pytest.fail("worker did not start")
        assert ready["status"] == "not_ready"
        refused = subprocess.run(
            command,
            cwd=checkout,
            env={
                **env,
                "TRADING_MAX_UPGRADE_WAIT_SECONDS": "2",
                "TRADING_MAX_UPGRADE_ROLLBACK_WAIT_SECONDS": "2",
            },
            capture_output=True,
            text=True,
            timeout=90,
        )
        assert refused.returncode == 64, refused.stdout + refused.stderr
        assert "first sync" in refused.stderr
        assert proc.poll() is None
        assert (
            _fetch_json(f"http://127.0.0.1:{api_port}/ready")["worker"]["pid"]
            == ready["worker"]["pid"]
        )
        assert _git("rev-parse", "HEAD", cwd=checkout) == head
        assert not (state / "runtime/upgrade-journal.json").exists()
        assert not (checkout / ".git/trading-max-upgrade-journal.json").exists()
        seed_typed_snapshot_from_fixture(research_root, ArtifactStore(state))
        _wait_ready(api_port, upgrade_env["web_port"])
        result = subprocess.run(
            command, cwd=checkout, env=env, capture_output=True, text=True, timeout=90
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert _git("rev-parse", "HEAD", cwd=checkout) == _git(
            "rev-parse", "v1.97.17^{}", cwd=checkout
        )
    finally:
        if proc.poll() is None:
            _stop_pid_tree(proc.pid)
        proc.wait(timeout=10)


def test_upgrade_to_native_login_skips_legacy_install(upgrade_env: dict) -> None:
    checkout = upgrade_env["checkout"]
    previous = _git("rev-parse", "HEAD", cwd=checkout).strip()
    _git("checkout", "--detach", "v1.97.17", cwd=checkout)
    _git("rm", "-r", "backend/src/trading_max/synthesis/_pi", cwd=checkout)
    shutil.copy2(ROOT / "package.json", checkout / "package.json")
    for version in ("1.97.59", "1.97.60"):
        (checkout / "VERSION").write_text(version + "\n")
        _set_package_version(checkout, version)
        _git("commit", "-am", "native device login " + version, cwd=checkout)
        _git("tag", "-a", "v" + version, "-m", version, cwd=checkout)
    _git("checkout", "--detach", previous, cwd=checkout)
    log = checkout.parent / "shim-calls.log"
    log.write_text("")
    for tag in ("v1.97.59", "v1.97.60"):
        result = subprocess.run(
            ["/bin/bash", "deploy/local/upgrade.sh", "--trust-local-tag", tag],
            cwd=checkout,
            env=upgrade_env["env"],
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert result.returncode == 0, result.stderr + result.stdout
        assert "oauth:install" not in log.read_text()


def test_upgrade_refuses_dirty_checkout_and_invalid_or_missing_tags(upgrade_env: dict) -> None:
    checkout = upgrade_env["checkout"]
    env = upgrade_env["env"]
    upgrade = str(checkout / "deploy/local/upgrade.sh")

    for bad_tag in ("archive/tauri-final-2026-12", "main", "v1.97", "v1.97.16-rc1"):
        res = subprocess.run(
            ["/bin/bash", upgrade, "--trust-local-tag", bad_tag],
            cwd=checkout,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        assert res.returncode == 64
        assert "not a release tag" in res.stderr

    no_trust = subprocess.run(
        ["/bin/bash", upgrade, "v1.97.17"],
        cwd=checkout,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert no_trust.returncode == 65
    assert "--trust-local-tag" in no_trust.stderr

    missing = subprocess.run(
        ["/bin/bash", upgrade, "--trust-local-tag", "v9.9.9"],
        cwd=checkout,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert missing.returncode == 65
    assert "does not exist" in missing.stderr

    untracked = checkout / "UNTRACKED_NOTE.txt"
    untracked.write_text("dirty\n", encoding="utf-8")
    dirty_untracked = subprocess.run(
        ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.17"],
        cwd=checkout,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert dirty_untracked.returncode == 66
    assert "dirty checkout" in dirty_untracked.stderr
    untracked.unlink()

    (checkout / "README.txt").write_text("tracked\n", encoding="utf-8")
    _git("add", "README.txt", cwd=checkout)
    dirty_staged = subprocess.run(
        ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.17"],
        cwd=checkout,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert dirty_staged.returncode == 66
    _git("reset", "HEAD", "README.txt", cwd=checkout)
    (checkout / "README.txt").unlink()
    assert not (upgrade_env["home"] / "Backups").exists()


@MACOS_SERVICE_MODE
def test_upgrade_login_service_mode_live_wal_backup_rollback_and_uninstall(
    upgrade_env: dict,
) -> None:
    checkout = upgrade_env["checkout"]
    state_root = upgrade_env["state_root"]
    home = upgrade_env["home"]
    env = upgrade_env["env"]
    api_port = upgrade_env["api_port"]
    web_port = upgrade_env["web_port"]
    upgrade = str(checkout / "deploy/local/upgrade.sh")

    subprocess.run(
        [
            sys.executable,
            str(checkout / "deploy/local/install-macos-service.py"),
            "install",
            "--app-root",
            str(checkout),
            "--state-root",
            str(state_root),
        ],
        cwd=checkout,
        env=env,
        check=True,
        timeout=30,
    )
    ready_before, web_before = _wait_ready(api_port, web_port)
    assert ready_before["status"] == "ready"
    assert web_before == "synthetic-1.97.16"

    env_file = state_root / "secrets/trading_max.env"
    expected_env = env_file.read_bytes()
    legacy_env = expected_env.replace(b"TRADING_MAX_STATE_ROOT=", b"TRADING_MAX_DATA_ROOT=")
    env_file.write_bytes(legacy_env)
    agents = list((home / "Library/LaunchAgents").glob("com.engram.trading-max.local.*.plist"))
    assert len(agents) == 3
    for agent in agents:
        payload = plistlib.loads(agent.read_bytes())
        variables = payload["EnvironmentVariables"]
        variables["TRADING_MAX_DATA_ROOT"] = variables.pop("TRADING_MAX_STATE_ROOT")
        agent.write_bytes(plistlib.dumps(payload))
    env_file.chmod(0o644)
    (state_root / "runtime/start.pid").write_text("999999\n", encoding="utf-8")

    db_path = state_root / "trading_max.db"
    cache_db_path = state_root / "runtime/history-query-cache-v1/index.sqlite3"
    cache_db_path.parent.mkdir(parents=True, exist_ok=True)
    cache_conn = sqlite3.connect(cache_db_path, isolation_level=None)
    live_conn = sqlite3.connect(db_path, isolation_level=None)
    try:
        cache_conn.execute("PRAGMA journal_mode=WAL")
        cache_conn.execute("CREATE TABLE IF NOT EXISTS cache_probe (k TEXT PRIMARY KEY)")
        cache_conn.execute("INSERT OR REPLACE INTO cache_probe VALUES ('wal-cache-row')")
        assert cache_db_path.with_name("index.sqlite3-wal").is_file()

        live_conn.execute("PRAGMA journal_mode=WAL")
        live_conn.execute("CREATE TABLE IF NOT EXISTS upgrade_probe (label TEXT PRIMARY KEY)")
        live_conn.execute("INSERT OR REPLACE INTO upgrade_probe VALUES ('live-wal-row')")
        wal_path = db_path.with_name("trading_max.db-wal")
        assert wal_path.is_file() and wal_path.stat().st_size > 0

        mismatch = subprocess.run(
            [
                "/bin/bash",
                upgrade,
                "--trust-local-tag",
                "--state-root",
                str(home / "other-state"),
                "v1.97.17",
            ],
            cwd=checkout,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        assert mismatch.returncode == 64
        assert "state root mismatch" in mismatch.stderr

        conflict_port = subprocess.run(
            ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.17"],
            cwd=checkout,
            env={**env, "TRADING_MAX_WEB_PORT": str(web_port + 1)},
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        assert conflict_port.returncode == 64
        assert "conflicts" in conflict_port.stderr

        env_without_state_or_ports = {
            k: v
            for k, v in env.items()
            if k not in {"TRADING_MAX_STATE_ROOT", "TRADING_MAX_WEB_PORT", "TRADING_MAX_API_PORT"}
        }
        up_res = subprocess.run(
            ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.17"],
            cwd=checkout,
            env=env_without_state_or_ports,
            capture_output=True,
            text=True,
            check=False,
            timeout=90,
        )
    finally:
        live_conn.close()
        cache_conn.close()
        env_file.chmod(0o600)
        (state_root / "runtime/start.pid").unlink(missing_ok=True)

    assert up_res.returncode == 0, up_res.stdout + up_res.stderr
    assert env_file.read_bytes() == expected_env
    for agent in agents:
        variables = plistlib.loads(agent.read_bytes())["EnvironmentVariables"]
        assert variables["TRADING_MAX_STATE_ROOT"] == str(state_root)
        assert "TRADING_MAX_DATA_ROOT" not in variables
    assert (checkout / "VERSION").read_text(encoding="utf-8").strip() == "1.97.17"
    ready_after, web_after = _wait_ready(api_port, web_port)
    assert ready_after["status"] == "ready"
    assert ready_after["worker"]["healthy"] is True
    assert web_after == "synthetic-1.97.17"
    health = _fetch_json(f"http://127.0.0.1:{api_port}/health")
    assert health["api"]["version"] == "1.97.17"
    snapshot = _fetch_json(f"http://127.0.0.1:{api_port}/v1/snapshots/latest")
    assert snapshot["runId"] == ready_after["latestRunId"]

    backup_root = home / "Backups" / "Trading Max"
    assert stat.S_IMODE(backup_root.stat().st_mode) == 0o700
    online_v17 = sorted(backup_root.glob("online-*-to-v1.97.17"))
    assert len(online_v17) == 1
    backups_v17 = sorted(backup_root.glob("upgrade-*-to-v1.97.17"))
    assert len(backups_v17) == 1
    backup_v17 = backups_v17[0]
    backup_db = backup_v17 / "trading_max.db"
    assert backup_db.is_file()
    assert not (backup_v17 / "trading_max.db-wal").exists()
    assert not (backup_v17 / "trading_max.db-shm").exists()
    assert not (backup_v17 / "runtime/start.pid").exists()
    assert not (backup_v17 / "runtime/upgrade-journal.json").exists()
    with sqlite3.connect(backup_db) as check_conn:
        assert check_conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert check_conn.execute("SELECT label FROM upgrade_probe").fetchall() == [
            ("live-wal-row",)
        ]
    backup_cache_db = backup_v17 / "runtime/history-query-cache-v1/index.sqlite3"
    assert backup_cache_db.is_file()
    with sqlite3.connect(backup_cache_db) as cache_check:
        assert cache_check.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert cache_check.execute("SELECT k FROM cache_probe").fetchall() == [("wal-cache-row",)]
    assert (backup_v17 / "BROKER_MOCK_ONLY").is_file()
    assert stat.S_IMODE((backup_v17 / "secrets").stat().st_mode) == 0o700
    assert stat.S_IMODE((backup_v17 / "secrets/trading_max.env").stat().st_mode) == 0o600

    global_uv_fail = upgrade_env["tmp_path"] / "FORCE_UV_GLOBAL_FAIL"
    global_npm_fail = upgrade_env["tmp_path"] / "FORCE_NPM_GLOBAL_FAIL"
    fail_build = subprocess.run(
        ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.18"],
        cwd=checkout,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=90,
    )
    assert fail_build.returncode != 0
    assert (checkout / "VERSION").read_text(encoding="utf-8").strip() == "1.97.17"
    backups_v18 = sorted(backup_root.glob("upgrade-*-to-v1.97.18"))
    assert len(backups_v18) == 1
    assert str(backups_v18[0]) in fail_build.stderr
    ready_rb1, web_rb1 = _wait_ready(api_port, web_port)
    assert ready_rb1["status"] == "ready"
    assert web_rb1 == "synthetic-1.97.17"
    assert not global_uv_fail.exists() and not global_npm_fail.exists()

    env_file.write_bytes(legacy_env)
    fail_ready_env = {
        **env,
        "TRADING_MAX_UPGRADE_WAIT_SECONDS": "4",
        "TRADING_MAX_UPGRADE_ROLLBACK_WAIT_SECONDS": "30",
    }
    fail_ready = subprocess.run(
        ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.19"],
        cwd=checkout,
        env=fail_ready_env,
        capture_output=True,
        text=True,
        check=False,
        timeout=90,
    )
    assert fail_ready.returncode != 0
    assert env_file.read_bytes() == expected_env
    assert (checkout / "VERSION").read_text(encoding="utf-8").strip() == "1.97.17"
    backups_v19 = sorted(backup_root.glob("upgrade-*-to-v1.97.19"))
    assert len(backups_v19) == 1
    assert str(backups_v19[0]) in fail_ready.stderr
    ready_rb2, web_rb2 = _wait_ready(api_port, web_port)
    assert ready_rb2["status"] == "ready"
    assert web_rb2 == "synthetic-1.97.17"

    uninstall = subprocess.run(
        [
            sys.executable,
            str(checkout / "deploy/local/install-macos-service.py"),
            "uninstall",
        ],
        cwd=checkout,
        env=env,
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    assert "State was preserved" in uninstall.stdout
    agents_dir = home / "Library" / "LaunchAgents"
    assert not list(agents_dir.glob("com.engram.trading-max.local.*.plist"))
    assert (state_root / "BROKER_MOCK_ONLY").is_file()
    assert (state_root / "latest.json").is_file()
    assert (state_root / "trading_max.db").is_file()
    assert (state_root / "secrets/trading_max.env").is_file()
    assert backup_v17.is_dir() and backups_v18[0].is_dir() and backups_v19[0].is_dir()


@MACOS_SERVICE_MODE
def test_schema_migration_failure_keeps_services_stopped_and_refuses_downgrade(
    upgrade_env: dict,
) -> None:
    """Finding 1: after a real schema migration fails, old worker never opens migrated DB."""
    checkout = upgrade_env["checkout"]
    state_root = upgrade_env["state_root"]
    home = upgrade_env["home"]
    env = upgrade_env["env"]
    api_port = upgrade_env["api_port"]
    web_port = upgrade_env["web_port"]
    upgrade = str(checkout / "deploy/local/upgrade.sh")

    subprocess.run(
        [
            sys.executable,
            str(checkout / "deploy/local/install-macos-service.py"),
            "install",
            "--app-root",
            str(checkout),
            "--state-root",
            str(state_root),
        ],
        cwd=checkout,
        env=env,
        check=True,
        timeout=30,
    )
    _wait_ready(api_port, web_port)

    up17 = subprocess.run(
        ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.17"],
        cwd=checkout,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=90,
    )
    assert up17.returncode == 0, up17.stdout + up17.stderr
    _wait_ready(api_port, web_port)

    worker_log = home / "Library" / "Logs" / "Trading Max" / "trading-max-worker.jsonl"
    assert worker_log.is_file()
    before_17_starts = sum(
        1
        for line in worker_log.read_text(encoding="utf-8").splitlines()
        if '"worker runtime build"' in line and '"1.97.17"' in line
    )
    assert before_17_starts == 1

    calls_log = home / ".mock-launchd" / "calls.log"
    calls_before = len(calls_log.read_text(encoding="utf-8").splitlines())

    fail_schema = subprocess.run(
        ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.20"],
        cwd=checkout,
        env={
            **env,
            "TRADING_MAX_UPGRADE_WAIT_SECONDS": "4",
            "TRADING_MAX_UPGRADE_ROLLBACK_WAIT_SECONDS": "30",
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=90,
    )
    assert fail_schema.returncode != 0
    assert "keeping services STOPPED" in fail_schema.stderr

    after_17_starts = sum(
        1
        for line in worker_log.read_text(encoding="utf-8").splitlines()
        if '"worker runtime build"' in line and '"1.97.17"' in line
    )
    assert after_17_starts == before_17_starts

    agents_dir = home / "Library" / "LaunchAgents"
    assert not list(agents_dir.glob("com.engram.trading-max.local.*.plist"))
    for port in (api_port, web_port):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            assert sock.connect_ex(("127.0.0.1", port)) != 0

    new_calls = [
        json.loads(line)
        for line in calls_log.read_text(encoding="utf-8").splitlines()[calls_before:]
    ]
    bootstraps = [c for c in new_calls if c and c[0] == "bootstrap"]
    assert len(bootstraps) == 3

    with closing(
        sqlite3.connect(f"{(state_root / 'trading_max.db').as_uri()}?mode=ro", uri=True)
    ) as cur_conn:
        migs = {r[0] for r in cur_conn.execute("SELECT version FROM schema_migrations").fetchall()}
        assert LEGACY_PROBE in migs
    backups_v20 = sorted((home / "Backups" / "Trading Max").glob("upgrade-*-to-v1.97.20"))
    assert len(backups_v20) == 1
    with closing(
        sqlite3.connect(
            f"{(backups_v20[0] / 'trading_max.db').as_uri()}?mode=ro&immutable=1",
            uri=True,
        )
    ) as bak_conn:
        bak_migs = {
            r[0] for r in bak_conn.execute("SELECT version FROM schema_migrations").fetchall()
        }
        assert LEGACY_PROBE not in bak_migs

    blocked = subprocess.run(
        ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.17"],
        cwd=checkout,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert blocked.returncode == 65
    assert "unfinished or blocked upgrade journal" in blocked.stderr

    partial_bak = backups_v20[0].parent / f".partial-{backups_v20[0].name}"
    shutil.copytree(backups_v20[0], partial_bak)
    try:
        partial_res = subprocess.run(
            ["/bin/bash", upgrade, "--restore-backup", str(partial_bak)],
            cwd=checkout,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        assert partial_res.returncode != 0
        assert "refusing incomplete partial backup directory" in partial_res.stderr
    finally:
        shutil.rmtree(partial_bak, ignore_errors=True)

    wrong_bak = backups_v20[0].parent / "unrelated-backup-copy"
    shutil.copytree(backups_v20[0], wrong_bak)
    try:
        wrong_res = subprocess.run(
            ["/bin/bash", upgrade, "--restore-backup", str(wrong_bak)],
            cwd=checkout,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        assert wrong_res.returncode != 0
        assert "does not match this transaction" in wrong_res.stderr
    finally:
        shutil.rmtree(wrong_bak, ignore_errors=True)

    stray_worker = subprocess.Popen(
        [
            str(checkout / ".venv/bin/python"),
            "-m",
            "services.api.trading_max_api.worker_main",
        ],
        cwd=checkout,
        env={
            **env,
            "TRADING_MAX_STATE_ROOT": str(state_root),
        },
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        time.sleep(0.3)
        assert stray_worker.poll() is None
        busy_restore = subprocess.run(
            ["/bin/bash", upgrade, "--restore-backup", str(backups_v20[0])],
            cwd=checkout,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        assert busy_restore.returncode == 65
        assert "cannot restore backup" in busy_restore.stderr
    finally:
        if stray_worker.poll() is None:
            _stop_pid_tree(stray_worker.pid)

    restore_res = subprocess.run(
        ["/bin/bash", upgrade, "--restore-backup", str(backups_v20[0])],
        cwd=checkout,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert restore_res.returncode == 0, restore_res.stdout + restore_res.stderr
    preserved_dirs = list(state_root.parent.glob(f"{state_root.name}.before-restore-*"))
    assert len(preserved_dirs) == 1
    with sqlite3.connect(state_root / "trading_max.db") as restored_conn:
        restored_migs = {
            r[0] for r in restored_conn.execute("SELECT version FROM schema_migrations").fetchall()
        }
        assert LEGACY_PROBE not in restored_migs

    state_journal = json.loads(
        (state_root / "runtime/upgrade-journal.json").read_text(encoding="utf-8")
    )
    git_journal = json.loads(
        (checkout / ".git/trading-max-upgrade-journal.json").read_text(encoding="utf-8")
    )
    assert state_journal["phase"] == "restored"
    assert git_journal["phase"] == "restored"
    state_hist = (state_root / "runtime/upgrade-history.jsonl").read_text(encoding="utf-8")
    git_hist = (checkout / ".git/trading-max-upgrade-history.jsonl").read_text(encoding="utf-8")
    assert "restored_from_backup" in state_hist
    assert "restored_from_backup" in git_hist

    missing_db_bak = backups_v20[0].parent / "missing-db-backup"
    shutil.copytree(backups_v20[0], missing_db_bak)
    (missing_db_bak / "trading_max.db").unlink()
    try:
        missing_res = subprocess.run(
            ["/bin/bash", upgrade, "--restore-backup", str(missing_db_bak)],
            cwd=checkout,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        assert missing_res.returncode != 0
        assert "backup is missing required main database" in missing_res.stderr
        assert not (missing_db_bak / "trading_max.db").exists()
    finally:
        shutil.rmtree(missing_db_bak, ignore_errors=True)

    subprocess.run(
        [
            sys.executable,
            str(checkout / "deploy/local/install-macos-service.py"),
            "install",
            "--app-root",
            str(checkout),
            "--state-root",
            str(state_root),
        ],
        cwd=checkout,
        env=env,
        check=True,
        timeout=30,
    )
    ready_restored, web_restored = _wait_ready(api_port, web_port)
    assert ready_restored["status"] == "ready"
    assert web_restored == "synthetic-1.97.17"

    _git("checkout", "--detach", "refs/tags/v1.97.17", cwd=checkout)
    (checkout / "VERSION").write_text("1.97.26\n", encoding="utf-8")
    (checkout / "backend/src/trading_max/__init__.py").write_text(
        (checkout / "backend/src/trading_max/__init__.py")
        .read_text(encoding="utf-8")
        .replace('__version__ = "1.97.17"', '__version__ = "1.97.26"'),
        encoding="utf-8",
    )
    _git("add", "VERSION", "backend/src/trading_max/__init__.py", cwd=checkout)
    _git("commit", "-m", "synthetic v1.97.26", cwd=checkout)
    _git("tag", "-a", "v1.97.26", "-m", "Synthetic 1.97.26", cwd=checkout)
    _git("checkout", "--detach", "refs/tags/v1.97.17", cwd=checkout)

    follow_up = subprocess.run(
        ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.26"],
        cwd=checkout,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=90,
    )
    assert follow_up.returncode == 0, follow_up.stdout + follow_up.stderr
    ready_v26, web_v26 = _wait_ready(api_port, web_port)
    assert ready_v26["status"] == "ready"
    assert web_v26 == "synthetic-1.97.26"

    downgrade_mig = subprocess.run(
        ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.16"],
        cwd=checkout,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert downgrade_mig.returncode == 64


def _start_upgrade_foreground(upgrade_env: dict) -> subprocess.Popen:
    checkout = upgrade_env["checkout"]
    return subprocess.Popen(
        ["/bin/bash", str(checkout / "deploy/local/start.sh")],
        cwd=checkout,
        env=upgrade_env["env"],
        start_new_session=True,
    )


def test_build_error_propagation_and_offline_rollback(upgrade_env: dict) -> None:
    with _start_upgrade_foreground(upgrade_env) as foreground:
        try:
            _wait_ready(upgrade_env["api_port"], upgrade_env["web_port"])
            _check_build_error_propagation_and_offline_rollback(upgrade_env)
        finally:
            if foreground.poll() is None:
                _stop_pid_tree(foreground.pid)


def _check_build_error_propagation_and_offline_rollback(upgrade_env: dict) -> None:
    checkout = upgrade_env["checkout"]
    env = upgrade_env["env"]
    api_port = upgrade_env["api_port"]
    web_port = upgrade_env["web_port"]
    upgrade = str(checkout / "deploy/local/upgrade.sh")
    shim_calls = upgrade_env["tmp_path"] / "shim-calls.log"

    assert (
        subprocess.run(
            ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.17"],
            cwd=checkout,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=90,
        ).returncode
        == 0
    )
    _wait_ready(api_port, web_port)

    _git("checkout", "--detach", "refs/tags/v1.97.17", cwd=checkout)
    (checkout / "VERSION").write_text("1.97.21\n", encoding="utf-8")
    (checkout / "FORCE_UV_FAIL").write_text("1\n", encoding="utf-8")
    _git("add", "VERSION", "FORCE_UV_FAIL", cwd=checkout)
    _git("commit", "-m", "v1.97.21 uv sync fail", cwd=checkout)
    _git("tag", "-a", "v1.97.21", "-m", "v1.97.21", cwd=checkout)

    _git("checkout", "--detach", "refs/tags/v1.97.17", cwd=checkout)
    (checkout / "VERSION").write_text("1.97.22\n", encoding="utf-8")
    (checkout / "FORCE_OAUTH_FAIL").write_text("1\n", encoding="utf-8")
    _git("add", "VERSION", "FORCE_OAUTH_FAIL", cwd=checkout)
    _git("commit", "-m", "v1.97.22 oauth fail", cwd=checkout)
    _git("tag", "-a", "v1.97.22", "-m", "v1.97.22", cwd=checkout)

    _git("checkout", "--detach", "refs/tags/v1.97.17", cwd=checkout)
    (checkout / "VERSION").write_text("1.97.23\n", encoding="utf-8")
    (checkout / "apps/web/FORCE_NPM_CI_FAIL").write_text("1\n", encoding="utf-8")
    _git("add", "VERSION", "apps/web/FORCE_NPM_CI_FAIL", cwd=checkout)
    _git("commit", "-m", "v1.97.23 npm ci fail", cwd=checkout)
    _git("tag", "-a", "v1.97.23", "-m", "v1.97.23", cwd=checkout)

    _git("checkout", "--detach", "refs/tags/v1.97.17", cwd=checkout)

    shim_calls.unlink(missing_ok=True)
    global_uv_fail = upgrade_env["tmp_path"] / "FORCE_UV_GLOBAL_FAIL"
    global_npm_fail = upgrade_env["tmp_path"] / "FORCE_NPM_GLOBAL_FAIL"
    global_uv_fail.write_text("offline\n", encoding="utf-8")
    global_npm_fail.write_text("offline\n", encoding="utf-8")
    try:
        res_uv = subprocess.run(
            ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.21"],
            cwd=checkout,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=90,
        )
    finally:
        global_uv_fail.unlink(missing_ok=True)
        global_npm_fail.unlink(missing_ok=True)

    assert res_uv.returncode != 0
    assert "Rollback to v1.97.17 succeeded" in res_uv.stderr
    calls_21 = shim_calls.read_text(encoding="utf-8").splitlines()
    assert not any("oauth:install" in c for c in calls_21)
    assert not any("ci" in c.split() for c in calls_21)
    assert not any("trading-max setup" in c for c in calls_21)
    _wait_ready(api_port, web_port)

    shim_calls.unlink(missing_ok=True)
    res_oauth = subprocess.run(
        ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.22"],
        cwd=checkout,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=90,
    )
    assert res_oauth.returncode != 0
    calls_22 = shim_calls.read_text(encoding="utf-8").splitlines()
    assert not any("--prefix apps/web ci" in c for c in calls_22)
    assert not any("trading-max setup" in c for c in calls_22)
    _wait_ready(api_port, web_port)

    shim_calls.unlink(missing_ok=True)
    res_npm = subprocess.run(
        ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.23"],
        cwd=checkout,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=90,
    )
    assert res_npm.returncode != 0
    calls_23 = shim_calls.read_text(encoding="utf-8").splitlines()
    assert not any("apps/web run build" in c for c in calls_23)
    assert not any("trading-max setup" in c for c in calls_23)
    _wait_ready(api_port, web_port)


@MACOS_SERVICE_MODE
def test_service_installer_error_propagation_and_offline_rollback(upgrade_env: dict) -> None:
    checkout = upgrade_env["checkout"]
    state_root = upgrade_env["state_root"]
    home = upgrade_env["home"]
    env = upgrade_env["env"]
    api_port = upgrade_env["api_port"]
    web_port = upgrade_env["web_port"]
    upgrade = str(checkout / "deploy/local/upgrade.sh")

    subprocess.run(
        [
            sys.executable,
            str(checkout / "deploy/local/install-macos-service.py"),
            "install",
            "--app-root",
            str(checkout),
            "--state-root",
            str(state_root),
        ],
        cwd=checkout,
        env=env,
        check=True,
        timeout=30,
    )
    _wait_ready(api_port, web_port)

    _check_build_error_propagation_and_offline_rollback(upgrade_env)

    _git("checkout", "--detach", "refs/tags/v1.97.17", cwd=checkout)
    (checkout / "VERSION").write_text("1.97.24\n", encoding="utf-8")
    (checkout / "FORCE_BOOTSTRAP_FAIL").write_text("1\n", encoding="utf-8")
    _git("add", "VERSION", "FORCE_BOOTSTRAP_FAIL", cwd=checkout)
    _git("commit", "-m", "v1.97.24 bootstrap fail", cwd=checkout)
    _git("tag", "-a", "v1.97.24", "-m", "v1.97.24", cwd=checkout)

    _git("checkout", "--detach", "refs/tags/v1.97.17", cwd=checkout)

    (home / ".mock-launchd/FAIL_BOOTSTRAP").write_text("FORCE_BOOTSTRAP_FAIL\n", encoding="utf-8")
    try:
        res_inst = subprocess.run(
            ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.24"],
            cwd=checkout,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=90,
        )
    finally:
        (home / ".mock-launchd/FAIL_BOOTSTRAP").unlink(missing_ok=True)

    assert res_inst.returncode != 0
    assert "failed to start services on v1.97.24" in res_inst.stderr
    assert "Rollback to v1.97.17 succeeded" in res_inst.stderr
    _wait_ready(api_port, web_port)

    rb_install_fail = upgrade_env["tmp_path"] / "FORCE_ROLLBACK_INSTALL_FAIL"
    rb_install_fail.write_text("1\n", encoding="utf-8")
    try:
        res_fb = subprocess.run(
            ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.19"],
            cwd=checkout,
            env={
                **env,
                "TRADING_MAX_UPGRADE_WAIT_SECONDS": "3",
                "TRADING_MAX_UPGRADE_ROLLBACK_WAIT_SECONDS": "30",
            },
            capture_output=True,
            text=True,
            check=False,
            timeout=90,
        )
    finally:
        rb_install_fail.unlink(missing_ok=True)
    assert res_fb.returncode != 0
    assert "restoring saved LaunchAgent definitions" in res_fb.stderr
    assert "Rollback to v1.97.17 succeeded" in res_fb.stderr
    _wait_ready(api_port, web_port)


def test_canonical_remote_tag_verification_and_fetch_errors(upgrade_env: dict) -> None:
    """Finding 8 & 10: canonical remote provenance, tampered local tags, and fetch errors."""
    checkout = upgrade_env["checkout"]
    tmp_path = upgrade_env["tmp_path"]
    bin_dir = upgrade_env["bin_dir"]
    env = upgrade_env["env"]
    upgrade = str(checkout / "deploy/local/upgrade.sh")

    _git("checkout", "--detach", "refs/tags/v1.97.16", cwd=checkout)
    (checkout / "VERSION").write_text("1.97.99\n", encoding="utf-8")
    _git("add", "VERSION", cwd=checkout)
    _git("commit", "-m", "orphan v1.97.99", cwd=checkout)
    _git("tag", "-a", "v1.97.99", "-m", "orphan", cwd=checkout)
    _git("branch", "-f", "main", "refs/tags/v1.97.17^{commit}", cwd=checkout)
    _git("checkout", "--detach", "refs/tags/v1.97.16", cwd=checkout)

    bare = tmp_path / "canonical.git"
    _git("clone", "--bare", str(checkout), str(bare), cwd=tmp_path)
    _git("checkout", "-B", "main", "refs/tags/v1.97.16", cwd=checkout)
    _git("remote", "add", "origin", "https://github.com/engramai-co/trading-max.git", cwd=checkout)

    target_url_file = tmp_path / "CANONICAL_MIRROR_URL"
    target_url_file.write_text(bare.as_uri(), encoding="utf-8")
    _write_executable(
        bin_dir / "git",
        f"#!{sys.executable}\n"
        "import os, sys\n"
        "from pathlib import Path\n"
        f"REAL_GIT = {GIT!r}\n"
        f"URL_FILE = Path({str(target_url_file)!r})\n"
        "args = sys.argv[1:]\n"
        "prefix = []\n"
        "i = 0\n"
        "while i < len(args) and args[i] in {'-C', '-c'}:\n"
        "    prefix.extend(args[i:i+2])\n"
        "    i += 2\n"
        "sub = args[i] if i < len(args) else ''\n"
        "if sub in {'ls-remote', 'fetch'}:\n"
        "    mirror = URL_FILE.read_text(encoding='utf-8').strip()\n"
        "    os.execv(REAL_GIT, [REAL_GIT, '-c', f'url.{mirror}.insteadOf=https://github.com/engramai-co/trading-max.git', *args])\n"
        "os.execv(REAL_GIT, [REAL_GIT, *args])\n",
    )

    v16_commit = _git("rev-parse", "refs/tags/v1.97.16^{commit}", cwd=checkout)
    _git("tag", "-f", "-a", "v1.97.17", "-m", "tampered", v16_commit, cwd=checkout)
    tampered = subprocess.run(
        ["/bin/bash", upgrade, "v1.97.17"],
        cwd=checkout,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert tampered.returncode == 65
    assert "does not match canonical remote" in tampered.stderr

    _git("tag", "-d", "v1.97.17", cwd=checkout)

    orphan = subprocess.run(
        ["/bin/bash", upgrade, "v1.97.99"],
        cwd=checkout,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert orphan.returncode == 65
    assert "not reachable from origin/main" in orphan.stderr

    target_url_file.write_text(f"file://{tmp_path / 'nonexistent-remote.git'}", encoding="utf-8")
    net_fail = subprocess.run(
        ["/bin/bash", upgrade, "v1.97.17"],
        cwd=checkout,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert net_fail.returncode == 65
    assert "failed to query canonical remote" in net_fail.stderr
    assert "does not exist" not in net_fail.stderr

    _git(
        "remote", "set-url", "origin", "git://github.com/engramai-co/trading-max.git", cwd=checkout
    )
    try:
        git_proto_res = subprocess.run(
            ["/bin/bash", upgrade, "v1.97.17"],
            cwd=checkout,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        assert git_proto_res.returncode == 65
        assert "Refusing unauthenticated transport" in git_proto_res.stderr
    finally:
        _git(
            "remote",
            "set-url",
            "origin",
            "https://github.com/engramai-co/trading-max.git",
            cwd=checkout,
        )

    target_url_file.write_text(bare.as_uri(), encoding="utf-8")
    ok = subprocess.run(
        ["/bin/bash", upgrade, "v1.97.17"],
        cwd=checkout,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=90,
    )
    assert ok.returncode == 0, ok.stdout + ok.stderr
    assert (checkout / "VERSION").read_text(encoding="utf-8").strip() == "1.97.17"


def test_backup_safety_symlinks_permissions_unreadable_and_lock_timeout(upgrade_env: dict) -> None:
    """Findings 2, 3, 11, 12, 14: symlinks, unreadable dir, backup permissions, DB lock timeout, Node check."""
    checkout = upgrade_env["checkout"]
    state_root = upgrade_env["state_root"]
    tmp_path = upgrade_env["tmp_path"]
    env = upgrade_env["env"]
    upgrade = str(checkout / "deploy/local/upgrade.sh")

    for bad_ver in ("v22.0.0", "v23.11.1"):
        bad_node = _write_executable(
            tmp_path / f"node-{bad_ver}", f"#!/bin/sh\nprintf '{bad_ver}\\n'\n"
        )
        res_node = subprocess.run(
            ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.17"],
            cwd=checkout,
            env={**env, "TRADING_MAX_NODE_BINARY": str(bad_node)},
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        assert res_node.returncode == 65
        assert not (upgrade_env["home"] / "Backups").exists()

    real_ext_db = tmp_path / "external.db"
    shutil.copy2(state_root / "trading_max.db", real_ext_db)
    (state_root / "trading_max.db").unlink()
    (state_root / "trading_max.db").symlink_to(real_ext_db)
    sym_res = subprocess.run(
        ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.17"],
        cwd=checkout,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert sym_res.returncode == 64
    assert "symlink" in sym_res.stderr
    (state_root / "trading_max.db").unlink()
    shutil.move(real_ext_db, state_root / "trading_max.db")

    if os.geteuid() != 0:
        unreadable = state_root / "unreadable-dir"
        unreadable.mkdir()
        unreadable.chmod(0o000)
        try:
            unread_res = subprocess.run(
                ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.17"],
                cwd=checkout,
                env=env,
                capture_output=True,
                text=True,
                check=False,
                timeout=30,
            )
            assert unread_res.returncode == 64
        finally:
            unreadable.chmod(0o700)
            unreadable.rmdir()

    shared_backup_root = tmp_path / "shared-backups"
    shared_backup_root.mkdir(mode=0o755)
    lock_conn = sqlite3.connect(state_root / "trading_max.db", isolation_level=None)
    try:
        lock_conn.execute("PRAGMA locking_mode=EXCLUSIVE")
        lock_conn.execute("BEGIN EXCLUSIVE")
        t0 = time.monotonic()
        timeout_res = subprocess.run(
            ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.17"],
            cwd=checkout,
            env={
                **env,
                "TRADING_MAX_BACKUP_ROOT": str(shared_backup_root),
                "TRADING_MAX_UPGRADE_BACKUP_TIMEOUT_SECONDS": "1",
            },
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
        elapsed = time.monotonic() - t0
    finally:
        lock_conn.execute("ROLLBACK")
        lock_conn.close()

    assert timeout_res.returncode != 0
    assert elapsed < 10.0
    assert "timed out backing up SQLite" in timeout_res.stderr
    assert stat.S_IMODE(shared_backup_root.stat().st_mode) == 0o755
    private_sub = shared_backup_root / f"trading-max-backups-{os.getuid()}"
    assert private_sub.is_dir() and stat.S_IMODE(private_sub.stat().st_mode) == 0o700
    assert not list(private_sub.glob(".partial-*"))

    latest_path = state_root / "latest.json"
    orig_latest = latest_path.read_bytes()
    try:
        latest_payload = json.loads(orig_latest.decode("utf-8"))
        latest_payload["manifest_sha256"] = "0" * 64
        latest_path.write_text(json.dumps(latest_payload) + "\n", encoding="utf-8")
        bad_snap_res = subprocess.run(
            ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.17"],
            cwd=checkout,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        assert bad_snap_res.returncode != 0
        assert "failed pre-stop online backup" in bad_snap_res.stderr
        assert (checkout / "VERSION").read_text(encoding="utf-8").strip() == "1.97.16"
    finally:
        latest_path.write_bytes(orig_latest)

    sym_target = tmp_path / "symlink-backup-target"
    sym_target.mkdir()
    sym_target.chmod(0o755)
    sym_custom = tmp_path / "symlink-backup-root"
    sym_custom.symlink_to(sym_target)
    sym_custom_res = subprocess.run(
        ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.17"],
        cwd=checkout,
        env={**env, "TRADING_MAX_BACKUP_ROOT": str(sym_custom)},
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert sym_custom_res.returncode != 0
    assert "refusing symlinked backup root" in sym_custom_res.stderr
    assert (sym_target.stat().st_mode & 0o777) == 0o755

    sym_nested = sym_custom / "nested"
    sym_nested_res = subprocess.run(
        ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.17"],
        cwd=checkout,
        env={**env, "TRADING_MAX_BACKUP_ROOT": str(sym_nested)},
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert sym_nested_res.returncode != 0
    assert "refusing symlinked ancestor" in sym_nested_res.stderr

    default_backups_parent = upgrade_env["home"] / "Backups"
    default_backups_parent.mkdir(parents=True, exist_ok=True)
    default_backup_path = default_backups_parent / "Trading Max"
    if default_backup_path.is_dir() and not default_backup_path.is_symlink():
        shutil.rmtree(default_backup_path)
    default_backup_path.symlink_to(sym_target)
    env_no_bak = {k: v for k, v in env.items() if k != "TRADING_MAX_BACKUP_ROOT"}
    try:
        sym_default_res = subprocess.run(
            ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.17"],
            cwd=checkout,
            env=env_no_bak,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        assert sym_default_res.returncode != 0
        assert "refusing symlinked backup root" in sym_default_res.stderr
        assert (sym_target.stat().st_mode & 0o777) == 0o755
    finally:
        default_backup_path.unlink(missing_ok=True)
        sym_custom.unlink(missing_ok=True)


@MACOS_SERVICE_MODE
def test_partial_stop_and_rollback_stop_failures(upgrade_env: dict) -> None:
    """Finding 4: partial stop restores stopped subset; rollback refuses checkout if stop fails."""
    checkout = upgrade_env["checkout"]
    state_root = upgrade_env["state_root"]
    home = upgrade_env["home"]
    env = upgrade_env["env"]
    api_port = upgrade_env["api_port"]
    web_port = upgrade_env["web_port"]
    upgrade = str(checkout / "deploy/local/upgrade.sh")

    subprocess.run(
        [
            sys.executable,
            str(checkout / "deploy/local/install-macos-service.py"),
            "install",
            "--app-root",
            str(checkout),
            "--state-root",
            str(state_root),
        ],
        cwd=checkout,
        env=env,
        check=True,
        timeout=30,
    )
    _wait_ready(api_port, web_port)

    fail_bootout = home / ".mock-launchd/FAIL_BOOTOUT_LABEL"
    fail_bootout.write_text("com.engram.trading-max.local.worker\n", encoding="utf-8")
    try:
        partial_res = subprocess.run(
            ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.17"],
            cwd=checkout,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
    finally:
        fail_bootout.unlink(missing_ok=True)

    assert partial_res.returncode != 0
    assert "Restoring previously running service subset: web" in partial_res.stderr
    assert (checkout / "VERSION").read_text(encoding="utf-8").strip() == "1.97.16"
    ready_after, web_after = _wait_ready(api_port, web_port)
    assert ready_after["status"] == "ready"
    assert web_after == "synthetic-1.97.16"

    rec_stop = subprocess.run(
        ["/bin/bash", upgrade, "--recover"],
        cwd=checkout,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert rec_stop.returncode == 0, rec_stop.stdout + rec_stop.stderr

    calls_log = home / ".mock-launchd/calls.log"
    calls_before = len(calls_log.read_text(encoding="utf-8").splitlines())
    import threading

    stop_watcher = threading.Event()

    def inject_rollback_bootout_fail() -> None:
        while not stop_watcher.is_set():
            lines = calls_log.read_text(encoding="utf-8").splitlines()[calls_before:]
            if sum(1 for entry in lines if json.loads(entry)[0] == "bootstrap") >= 3:
                fail_bootout.write_text("com.engram.trading-max.local.worker\n", encoding="utf-8")
                return
            time.sleep(0.05)

    watcher = threading.Thread(target=inject_rollback_bootout_fail, daemon=True)
    watcher.start()
    try:
        rb_stop_fail = subprocess.run(
            ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.19"],
            cwd=checkout,
            env={
                **env,
                "TRADING_MAX_UPGRADE_WAIT_SECONDS": "2",
                "TRADING_MAX_UPGRADE_ROLLBACK_WAIT_SECONDS": "20",
            },
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
    finally:
        stop_watcher.set()
        watcher.join(timeout=2)
        fail_bootout.unlink(missing_ok=True)

    assert rb_stop_fail.returncode != 0
    assert "did not stop cleanly" in rb_stop_fail.stderr
    assert (checkout / "VERSION").read_text(encoding="utf-8").strip() == "1.97.19"
    assert (checkout / "apps/web/.next/BUILD_ID").read_text(
        encoding="utf-8"
    ).strip() == "synthetic-1.97.19"


def test_stale_pid_cross_state_root_port_leak_and_duplicate_start(upgrade_env: dict) -> None:
    """Findings 5, 11, 13: stale PID safety, cross-state isolation, argv redaction, duplicate start.sh."""
    checkout = upgrade_env["checkout"]
    state_root = upgrade_env["state_root"]
    tmp_path = upgrade_env["tmp_path"]
    env = upgrade_env["env"]
    api_port = upgrade_env["api_port"]
    web_port = upgrade_env["web_port"]
    upgrade = str(checkout / "deploy/local/upgrade.sh")

    (state_root / "runtime").mkdir(parents=True, exist_ok=True)
    sleeper = subprocess.Popen(["/bin/sleep", "30"])
    try:
        (state_root / "runtime/start.pid").write_text(f"{sleeper.pid}\n", encoding="utf-8")
        stale_res = subprocess.run(
            ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.17"],
            cwd=checkout,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        assert stale_res.returncode == 65
        assert sleeper.poll() is None
    finally:
        sleeper.terminate()
        sleeper.wait(timeout=5)
        (state_root / "runtime/start.pid").unlink(missing_ok=True)

    secret_marker = "synthetic-argv-secret-do-not-print"
    listener = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import socket, time; s=socket.socket(); s.bind(('127.0.0.1', int(__import__('sys').argv[1]))); s.listen(1); time.sleep(30)",
            str(api_port),
            f"--token={secret_marker}",
        ]
    )
    try:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
                if probe.connect_ex(("127.0.0.1", api_port)) == 0:
                    break
            time.sleep(0.05)
        port_res = subprocess.run(
            ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.17"],
            cwd=checkout,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        assert port_res.returncode == 65
        assert secret_marker not in port_res.stderr
        assert secret_marker not in port_res.stdout
    finally:
        listener.terminate()
        listener.wait(timeout=5)

    other_state = tmp_path / "other state root"
    shutil.copytree(state_root, other_state)
    other_env_path = other_state / "secrets/trading_max.env"
    other_env_path.write_text(
        other_env_path.read_text(encoding="utf-8").replace(str(state_root), str(other_state)),
        encoding="utf-8",
    )
    other_env_path.chmod(0o600)
    other_env = {**env, "TRADING_MAX_STATE_ROOT": str(other_state)}
    other_fg = subprocess.Popen(
        ["/bin/bash", str(checkout / "deploy/local/start.sh")],
        cwd=checkout,
        env=other_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        _wait_ready(api_port, web_port)
        dup_start = subprocess.run(
            ["/bin/bash", str(checkout / "deploy/local/start.sh")],
            cwd=checkout,
            env=other_env,
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
        assert dup_start.returncode == 65
        assert "already running" in dup_start.stderr

        cross_res = subprocess.run(
            ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.17"],
            cwd=checkout,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        assert cross_res.returncode == 65
        assert other_fg.poll() is None
    finally:
        _stop_pid_tree(other_fg.pid)
        other_fg.communicate(timeout=5)


def test_concurrent_upgrade_lock_and_sigkill_recover(upgrade_env: dict) -> None:
    """Finding 7: concurrent upgrades serialize/reject, and --recover recovers from SIGKILL."""
    checkout = upgrade_env["checkout"]
    tmp_path = upgrade_env["tmp_path"]
    env = upgrade_env["env"]
    api_port = upgrade_env["api_port"]
    web_port = upgrade_env["web_port"]
    upgrade = str(checkout / "deploy/local/upgrade.sh")

    _git("checkout", "--detach", "refs/tags/v1.97.17", cwd=checkout)
    (checkout / "VERSION").write_text("1.97.25\n", encoding="utf-8")
    _git("add", "VERSION", cwd=checkout)
    _git("commit", "-m", "v1.97.25", cwd=checkout)
    _git("tag", "-a", "v1.97.25", "-m", "v1.97.25", cwd=checkout)
    _git("checkout", "--detach", "refs/tags/v1.97.16", cwd=checkout)

    pause_marker = tmp_path / "PAUSE_UV_SYNC"
    paused_flag = tmp_path / "UV_PAUSED"
    uv_path = upgrade_env["bin_dir"] / "uv"
    orig_uv = uv_path.read_text(encoding="utf-8")
    uv_path.write_text(
        orig_uv.replace(
            "if args[0] == 'sync':",
            "if args[0] == 'sync':\n"
            f"    if ({str(pause_marker)!r} and __import__('pathlib').Path({str(pause_marker)!r}).exists()):\n"
            f"        __import__('pathlib').Path({str(paused_flag)!r}).write_text('1')\n"
            "        import time as _t\n"
            "        for _ in range(150):\n"
            f"            if not __import__('pathlib').Path({str(pause_marker)!r}).exists(): break\n"
            "            _t.sleep(0.1)",
        ),
        encoding="utf-8",
    )
    pause_marker.write_text("1\n", encoding="utf-8")
    p1_log = tmp_path / "p1.log"

    with p1_log.open("wb") as log_f:
        p1 = subprocess.Popen(
            ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.25"],
            cwd=checkout,
            env=env,
            stdout=log_f,
            stderr=subprocess.STDOUT,
        )
    try:
        deadline = time.monotonic() + 20.0
        while not paused_flag.exists():
            if p1.poll() is not None:
                pytest.fail(
                    f"p1 exited early: {p1_log.read_text(encoding='utf-8', errors='replace')}"
                )
            if time.monotonic() > deadline:
                pytest.fail("p1 never reached paused uv sync")
            time.sleep(0.1)

        p2 = subprocess.run(
            ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.17"],
            cwd=checkout,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
        assert p2.returncode == 65
        assert "already in progress" in p2.stderr

        p1.kill()
        p1.wait(timeout=5)
    finally:
        pause_marker.unlink(missing_ok=True)
        paused_flag.unlink(missing_ok=True)
        uv_path.write_text(orig_uv, encoding="utf-8")
        if p1.poll() is None:
            p1.kill()
            p1.wait(timeout=5)

    _wait_for_upgrade_locks(checkout, upgrade_env["state_root"])
    blocked = subprocess.run(
        ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.17"],
        cwd=checkout,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    assert blocked.returncode == 65
    assert "--recover" in blocked.stderr

    interrupted_dependency = next(
        (checkout / ".venv/lib").glob("python*/site-packages/host_deps.pth")
    )
    interrupted_dependency.unlink()
    rec = subprocess.run(
        ["/bin/bash", upgrade, "--recover"],
        cwd=checkout,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert rec.returncode == 0, rec.stdout + rec.stderr
    assert interrupted_dependency.is_file()
    assert (checkout / "VERSION").read_text(encoding="utf-8").strip() == "1.97.16"
    for port in (api_port, web_port):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            assert sock.connect_ex(("127.0.0.1", port)) != 0


def test_upgrade_foreground_start_mode_running_stopped_and_rollback(upgrade_env: dict) -> None:
    checkout = upgrade_env["checkout"]
    state_root = upgrade_env["state_root"]
    home = upgrade_env["home"]
    env = upgrade_env["env"]
    api_port = upgrade_env["api_port"]
    web_port = upgrade_env["web_port"]
    upgrade = str(checkout / "deploy/local/upgrade.sh")

    assert not (home / "Library/LaunchAgents").exists()

    fg_proc = subprocess.Popen(
        ["/bin/bash", str(checkout / "deploy/local/start.sh")],
        cwd=checkout,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        ready_before, web_before = _wait_ready(api_port, web_port)
        assert ready_before["status"] == "ready"
        assert web_before == "synthetic-1.97.16"

        res = subprocess.run(
            ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.17"],
            cwd=checkout,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=90,
        )
        assert res.returncode == 0, res.stdout + res.stderr
        assert fg_proc.wait(timeout=5) is not None
        assert (checkout / "VERSION").read_text(encoding="utf-8").strip() == "1.97.17"
        ready_after, web_after = _wait_ready(api_port, web_port)
        assert ready_after["status"] == "ready"
        assert web_after == "synthetic-1.97.17"

        fg_log = (state_root / "logs" / "start-foreground.log").read_text(encoding="utf-8")
        assert f"http://127.0.0.1:{web_port}" in fg_log

        pid_file = state_root / "runtime/start.pid"
        assert pid_file.is_file()
        assert (state_root / "runtime/start.meta").is_file()
        new_pid = int(pid_file.read_text(encoding="utf-8").strip())
        _stop_pid_tree(new_pid)
    finally:
        if fg_proc.poll() is None:
            _stop_pid_tree(fg_proc.pid)
            fg_proc.communicate()

    fail_res = subprocess.run(
        ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.18"],
        cwd=checkout,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=90,
    )
    assert fail_res.returncode != 0
    assert (checkout / "VERSION").read_text(encoding="utf-8").strip() == "1.97.17"
    assert "Rollback to v1.97.17 succeeded" in fail_res.stderr
    assert "Backups/Trading Max" in fail_res.stderr
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        assert sock.connect_ex(("127.0.0.1", api_port)) != 0
        assert sock.connect_ex(("127.0.0.1", web_port)) != 0


def test_sigkill_reaps_sigterm_ignoring_pgid_and_refuses_live_subprocesses(
    upgrade_env: dict,
) -> None:
    """R2 Finding 1: SIGKILL reaps SIGTERM-ignoring supervised PGID, prevents late writes, and blocks live --recover."""
    checkout = upgrade_env["checkout"]
    state_root = upgrade_env["state_root"]
    tmp_path = upgrade_env["tmp_path"]
    env = upgrade_env["env"]
    upgrade = str(checkout / "deploy/local/upgrade.sh")

    _git("checkout", "--detach", "refs/tags/v1.97.17", cwd=checkout)
    (checkout / "VERSION").write_text("1.97.25\n", encoding="utf-8")
    _git("add", "VERSION", cwd=checkout)
    _git("commit", "-m", "v1.97.25", cwd=checkout)
    _git("tag", "-a", "v1.97.25", "-m", "v1.97.25", cwd=checkout)
    _git("checkout", "--detach", "refs/tags/v1.97.16", cwd=checkout)

    pause_marker = tmp_path / "PAUSE_UV_IGNORE_TERM"
    paused_flag = tmp_path / "UV_IGNORE_TERM_PAUSED"
    late_write = tmp_path / "LATE_WRITE_MARKER"
    calls_log = tmp_path / "shim-calls.log"
    uv_path = upgrade_env["bin_dir"] / "uv"
    orig_uv = uv_path.read_text(encoding="utf-8")
    uv_path.write_text(
        orig_uv.replace(
            "if args[0] == 'sync':",
            "if args[0] == 'sync':\n"
            f"    if __import__('pathlib').Path({str(pause_marker)!r}).exists():\n"
            "        import signal as _s, time as _t\n"
            "        _s.signal(_s.SIGTERM, _s.SIG_IGN)\n"
            "        if os.fork() == 0:\n"
            "            _s.signal(_s.SIGTERM, _s.SIG_IGN)\n"
            f"            __import__('pathlib').Path({str(paused_flag)!r}).write_text(str(os.getpid()))\n"
            "            _t.sleep(1.2)\n"
            f"            __import__('pathlib').Path({str(late_write)!r}).write_text('late-child', encoding='utf-8')\n"
            "            os._exit(0)\n"
            "        for _ in range(150):\n"
            "            _t.sleep(0.1)\n"
            f"        __import__('pathlib').Path({str(late_write)!r}).write_text('late-main', encoding='utf-8')\n"
            "        raise SystemExit(0)",
        ),
        encoding="utf-8",
    )
    pause_marker.write_text("1\n", encoding="utf-8")
    p1 = subprocess.Popen(
        ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.25"],
        cwd=checkout,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    try:
        deadline = time.monotonic() + 20.0
        while not paused_flag.exists() or not paused_flag.stat().st_size:
            if p1.poll() is not None:
                pytest.fail(
                    f"p1 exited early: {p1.stdout.read().decode('utf-8', errors='replace') if p1.stdout else ''}"
                )
            if time.monotonic() > deadline:
                pytest.fail("uv sync never paused")
            time.sleep(0.05)

        cj = json.loads(
            (checkout / ".git/trading-max-upgrade-journal.json").read_text(encoding="utf-8")
        )
        assert cj["active_subprocesses"], "active_subprocesses must be recorded in journal"
        child_pid = int(paused_flag.read_text())
        recorded_pgid = int(cj["active_subprocesses"][0]["pgid"])

        calls_before_kill = (
            len(calls_log.read_text(encoding="utf-8").splitlines()) if calls_log.is_file() else 0
        )
        p1.kill()
        p1.wait(timeout=5)
        if p1.stdout:
            p1.stdout.close()

        _wait_for_process_group_exit(child_pid, recorded_pgid)
        _wait_for_upgrade_locks(checkout, state_root)
        assert not late_write.exists(), (
            "SIGTERM-ignoring subprocess or child wrote after upgrade SIGKILL"
        )
        if calls_log.is_file():
            after_lines = calls_log.read_text(encoding="utf-8").splitlines()[calls_before_kill:]
            assert not any("oauth:install" in ln or "npm " in ln for ln in after_lines)
    finally:
        pause_marker.unlink(missing_ok=True)
        paused_flag.unlink(missing_ok=True)
        late_write.unlink(missing_ok=True)
        uv_path.write_text(orig_uv, encoding="utf-8")
        if p1.poll() is None:
            p1.kill()
            p1.wait(timeout=5)

    stray = subprocess.Popen(["/bin/sleep", "30"], start_new_session=True)
    try:
        lstart = subprocess.run(
            [PS, "-p", str(stray.pid), "-o", "lstart="],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        entry = [
            {
                "pid": stray.pid,
                "pgid": stray.pid,
                "lstart": " ".join(lstart.split()),
                "role": "uv-sync",
            }
        ]
        for j_path in (
            checkout / ".git/trading-max-upgrade-journal.json",
            state_root / "runtime/upgrade-journal.json",
        ):
            payload = json.loads(j_path.read_text(encoding="utf-8"))
            payload["active_subprocesses"] = entry
            j_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

        refused_rec = subprocess.run(
            ["/bin/bash", upgrade, "--recover"],
            cwd=checkout,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        assert refused_rec.returncode == 65
        assert "still running" in refused_rec.stderr or "still active" in refused_rec.stderr
    finally:
        stray.terminate()
        stray.wait(timeout=5)

    ok_rec = subprocess.run(
        ["/bin/bash", upgrade, "--recover"],
        cwd=checkout,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert ok_rec.returncode == 0, ok_rec.stdout + ok_rec.stderr
    assert (checkout / "VERSION").read_text(encoding="utf-8").strip() == "1.97.16"


@MACOS_SERVICE_MODE
def test_recover_service_state_root_isolation_and_checkout_binding(
    upgrade_env: dict, research_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    checkout = upgrade_env["checkout"]
    state_a = upgrade_env["state_root"]
    home = upgrade_env["home"]
    tmp_path = upgrade_env["tmp_path"]
    env = upgrade_env["env"]
    api_port = upgrade_env["api_port"]
    web_port = upgrade_env["web_port"]
    upgrade = str(checkout / "deploy/local/upgrade.sh")

    default_state_b = home / "Library/Application Support/Trading Max"
    api_b, web_b = _free_ports(2)
    _seed_broker_preview_state(
        default_state_b,
        research_root,
        monkeypatch,
        api_port=api_b,
        web_port=web_b,
    )
    b_env_before = (default_state_b / "secrets/trading_max.env").read_bytes()

    subprocess.run(
        [
            sys.executable,
            str(checkout / "deploy/local/install-macos-service.py"),
            "install",
            "--app-root",
            str(checkout),
            "--state-root",
            str(state_a),
        ],
        cwd=checkout,
        env=env,
        check=True,
        timeout=30,
    )
    _wait_ready(api_port, web_port)

    pause_marker = tmp_path / "PAUSE_STATE_A"
    paused_flag = tmp_path / "STATE_A_PAUSED"
    uv_path = upgrade_env["bin_dir"] / "uv"
    orig_uv = uv_path.read_text(encoding="utf-8")
    uv_path.write_text(
        orig_uv.replace(
            "if args[0] == 'sync':",
            "if args[0] == 'sync':\n"
            f"    if __import__('pathlib').Path({str(pause_marker)!r}).exists():\n"
            f"        __import__('pathlib').Path({str(paused_flag)!r}).write_text('1', encoding='utf-8')\n"
            "        import time as _t\n"
            "        for _ in range(150): _t.sleep(0.1)",
        ),
        encoding="utf-8",
    )
    pause_marker.write_text("1\n", encoding="utf-8")
    p1 = subprocess.Popen(
        ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.17"],
        cwd=checkout,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    try:
        deadline = time.monotonic() + 20.0
        while not paused_flag.exists():
            if p1.poll() is not None:
                pytest.fail(
                    f"p1 exited early: {p1.stdout.read().decode('utf-8', errors='replace') if p1.stdout else ''}"
                )
            if time.monotonic() > deadline:
                pytest.fail("uv sync never paused")
            time.sleep(0.05)
        p1.kill()
        p1.wait(timeout=5)
        if p1.stdout:
            p1.stdout.close()
    finally:
        pause_marker.unlink(missing_ok=True)
        paused_flag.unlink(missing_ok=True)
        uv_path.write_text(orig_uv, encoding="utf-8")
    _wait_for_upgrade_locks(checkout, state_a)

    uid = os.getuid()
    for svc in ("api", "worker", "web"):
        pr = subprocess.run(
            [
                str(upgrade_env["launchctl"]),
                "print",
                f"gui/{uid}/com.engram.trading-max.local.{svc}",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert pr.returncode != 0
    for plist in (home / "Library/LaunchAgents").glob("com.engram.trading-max.local.*.plist"):
        plist.unlink()

    env_no_sr = {k: v for k, v in env.items() if k != "TRADING_MAX_STATE_ROOT"}
    wrong_sr = subprocess.run(
        ["/bin/bash", upgrade, "--state-root", str(default_state_b), "--recover"],
        cwd=checkout,
        env=env_no_sr,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert wrong_sr.returncode == 65
    assert "conflicts with interrupted upgrade journal state root" in wrong_sr.stderr

    other_parent = tmp_path / "other-co"
    other_parent.mkdir()
    checkout_b = _create_synthetic_checkout(other_parent)
    wrong_co = subprocess.run(
        [
            "/bin/bash",
            str(checkout_b / "deploy/local/upgrade.sh"),
            "--state-root",
            str(state_a),
            "--recover",
        ],
        cwd=checkout_b,
        env=env_no_sr,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert wrong_co.returncode == 65
    assert "failed to reconcile upgrade journals" in wrong_co.stderr

    rec_a = subprocess.run(
        ["/bin/bash", upgrade, "--recover"],
        cwd=checkout,
        env=env_no_sr,
        capture_output=True,
        text=True,
        check=False,
        timeout=45,
    )
    assert rec_a.returncode == 0, rec_a.stdout + rec_a.stderr
    assert (checkout / "VERSION").read_text(encoding="utf-8").strip() == "1.97.16"
    ready_a, web_a = _wait_ready(api_port, web_port)
    assert ready_a["status"] == "ready"
    assert web_a == "synthetic-1.97.16"
    assert (default_state_b / "secrets/trading_max.env").read_bytes() == b_env_before
    assert not (default_state_b / "runtime/upgrade-journal.json").exists()

    subprocess.run(
        [sys.executable, str(checkout / "deploy/local/install-macos-service.py"), "uninstall"],
        cwd=checkout,
        env=env,
        check=True,
        timeout=30,
    )


def test_recover_keeps_previously_stopped_foreground_stopped(upgrade_env: dict) -> None:
    checkout = upgrade_env["checkout"]
    state_a = upgrade_env["state_root"]
    env = upgrade_env["env"]
    api_port = upgrade_env["api_port"]
    web_port = upgrade_env["web_port"]
    upgrade = str(checkout / "deploy/local/upgrade.sh")

    with _start_upgrade_foreground(upgrade_env) as foreground:
        try:
            _wait_ready(api_port, web_port)
        finally:
            _stop_pid_tree(foreground.pid)

    p2 = subprocess.Popen(
        ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.19"],
        cwd=checkout,
        env={**env, "TRADING_MAX_UPGRADE_WAIT_SECONDS": "20"},
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    try:
        deadline = time.monotonic() + 30.0
        while not (state_a / "runtime/start.pid").is_file():
            if p2.poll() is not None:
                pytest.fail(
                    f"p2 exited early: {p2.stdout.read().decode('utf-8', errors='replace') if p2.stdout else ''}"
                )
            if time.monotonic() > deadline:
                pytest.fail("v1.97.19 verifying foreground start.pid never appeared")
            time.sleep(0.1)
        while time.monotonic() < deadline:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                if s.connect_ex(("127.0.0.1", api_port)) == 0:
                    break
            time.sleep(0.1)
        sj_mid = json.loads((state_a / "runtime/upgrade-journal.json").read_text(encoding="utf-8"))
        assert sj_mid["foreground_was_running"] is False
        p2.kill()
        p2.wait(timeout=5)
        if p2.stdout:
            p2.stdout.close()
    finally:
        if p2.poll() is None:
            p2.kill()
            p2.wait(timeout=5)
    _wait_for_upgrade_locks(checkout, state_a)

    rec_fg = subprocess.run(
        ["/bin/bash", upgrade, "--recover"],
        cwd=checkout,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=45,
    )
    assert rec_fg.returncode == 0, rec_fg.stdout + rec_fg.stderr
    assert (checkout / "VERSION").read_text(encoding="utf-8").strip() == "1.97.16"
    for port in (api_port, web_port):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            assert sock.connect_ex(("127.0.0.1", port)) != 0


def test_write_journal_failure_and_setup_entered_false_fingerprint(upgrade_env: dict) -> None:
    """R2 Finding 3: write_journal failures before setup halt setup, and --recover checks fingerprint even if setup_entered=false."""
    checkout = upgrade_env["checkout"]
    state_root = upgrade_env["state_root"]
    tmp_path = upgrade_env["tmp_path"]
    env = upgrade_env["env"]
    upgrade = str(checkout / "deploy/local/upgrade.sh")

    npm_path = upgrade_env["bin_dir"] / "npm"
    orig_npm = npm_path.read_text(encoding="utf-8")
    calls_log = tmp_path / "shim-calls.log"
    inject_flag = tmp_path / "BREAK_STATE_JOURNAL_ON_BUILD"
    inject_flag.write_text("1", encoding="utf-8")
    npm_path.write_text(
        orig_npm.replace(
            "    (next_dir / 'BUILD_ID').write_text(f'synthetic-{version}\\n', encoding='utf-8')",
            "    (next_dir / 'BUILD_ID').write_text(f'synthetic-{version}\\n', encoding='utf-8')\n"
            f"    if __import__('pathlib').Path({str(inject_flag)!r}).exists():\n"
            f"        __import__('pathlib').Path({str(inject_flag)!r}).unlink()\n"
            f"        sj = __import__('pathlib').Path({str(state_root / 'runtime/upgrade-journal.json')!r})\n"
            "        sj.unlink(missing_ok=True)\n"
            "        sj.mkdir(parents=True, exist_ok=True)\n"
            "        (sj / 'blocker').write_text('nonempty', encoding='utf-8')",
        ),
        encoding="utf-8",
    )
    calls_before = (
        len(calls_log.read_text(encoding="utf-8").splitlines()) if calls_log.is_file() else 0
    )
    try:
        jfail = subprocess.run(
            ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.17"],
            cwd=checkout,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        assert jfail.returncode != 0
        after_calls = calls_log.read_text(encoding="utf-8").splitlines()[calls_before:]
        assert not any("trading-max setup" in c for c in after_calls)
    finally:
        npm_path.write_text(orig_npm, encoding="utf-8")
        inject_flag.unlink(missing_ok=True)
        sj_p = state_root / "runtime/upgrade-journal.json"
        if sj_p.is_dir():
            shutil.rmtree(sj_p)
        cj_p = checkout / ".git/trading-max-upgrade-journal.json"
        for jp in (sj_p, cj_p):
            if jp.is_file():
                d = json.loads(jp.read_text(encoding="utf-8"))
                if d.get("phase") not in {"completed", "rolled_back", "restored"}:
                    d["phase"] = "rolled_back"
                    jp.write_text(json.dumps(d) + "\n", encoding="utf-8")
        subprocess.run(
            ["/bin/bash", upgrade, "--recover"], cwd=checkout, env=env, check=False, timeout=30
        )

    pause_marker = tmp_path / "PAUSE_F3_BUILD"
    paused_flag = tmp_path / "F3_BUILD_PAUSED"
    uv_path = upgrade_env["bin_dir"] / "uv"
    orig_uv = uv_path.read_text(encoding="utf-8")
    uv_path.write_text(
        orig_uv.replace(
            "if args[0] == 'sync':",
            "if args[0] == 'sync':\n"
            f"    if __import__('pathlib').Path({str(pause_marker)!r}).exists():\n"
            f"        __import__('pathlib').Path({str(paused_flag)!r}).write_text('1', encoding='utf-8')\n"
            "        import time as _t\n"
            "        for _ in range(150): _t.sleep(0.1)",
        ),
        encoding="utf-8",
    )
    pause_marker.write_text("1", encoding="utf-8")
    p = subprocess.Popen(
        ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.17"],
        cwd=checkout,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    try:
        deadline = time.monotonic() + 20.0
        while not paused_flag.exists():
            if time.monotonic() > deadline:
                pytest.fail("v1.97.17 sync never paused")
            time.sleep(0.05)
        p.kill()
        p.wait(timeout=5)
        if p.stdout:
            p.stdout.close()
    finally:
        pause_marker.unlink(missing_ok=True)
        paused_flag.unlink(missing_ok=True)
        uv_path.write_text(orig_uv, encoding="utf-8")
    _wait_for_upgrade_locks(checkout, state_root)

    sj_data = json.loads((state_root / "runtime/upgrade-journal.json").read_text(encoding="utf-8"))
    assert sj_data["phase"] == "building"
    assert sj_data["setup_entered"] is False
    assert Path(sj_data["quiescent_fingerprint_file"]).is_file()

    with sqlite3.connect(state_root / "trading_max.db") as conn:
        conn.execute("CREATE TABLE r2_tamper_probe (id INTEGER PRIMARY KEY);")
        conn.commit()

    rec_bad = subprocess.run(
        ["/bin/bash", upgrade, "--recover"],
        cwd=checkout,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert rec_bad.returncode != 0
    assert "restore-backup" in rec_bad.stderr
    sj_after = json.loads((state_root / "runtime/upgrade-journal.json").read_text(encoding="utf-8"))
    assert sj_after["phase"] == "stopped_incompatible"

    bak = Path(sj_after["backup_dir"])
    rest = subprocess.run(
        ["/bin/bash", upgrade, "--restore-backup", str(bak)],
        cwd=checkout,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert rest.returncode == 0, rest.stdout + rest.stderr


def test_post_setup_compatibility_row_mutation_missing_db_and_corrupt_artifact(
    upgrade_env: dict,
) -> None:
    """R2 Finding 4: row-level DB data change, disappeared secondary DB, and corrupted snapshot artifact all halt as stopped_incompatible."""
    checkout = upgrade_env["checkout"]
    state_root = upgrade_env["state_root"]
    env = upgrade_env["env"]
    upgrade = str(checkout / "deploy/local/upgrade.sh")

    secondary_db = state_root / "index.sqlite3"
    with sqlite3.connect(secondary_db) as sconn:
        sconn.execute("CREATE TABLE meta (k TEXT PRIMARY KEY, v TEXT NOT NULL);")
        sconn.execute("INSERT INTO meta (k, v) VALUES ('schema', '1');")
        sconn.commit()

    setup_marker_target = "def main(argv: list[str] | None = None) -> int:"
    cli_py = checkout / "backend/src/trading_max/cli.py"
    sys_py = checkout / "services/api/trading_max_api/routes/system.py"

    def make_setup_mutator_tag(tag: str, ver: str, hook_code: str) -> None:
        _git("checkout", "--detach", "refs/tags/v1.97.17", cwd=checkout)
        (checkout / "VERSION").write_text(f"{ver}\n", encoding="utf-8")
        sys_py.write_text(
            sys_py.read_text(encoding="utf-8").replace(
                'status="ready" if ready else "not_ready"',
                'status="not_ready"',
            ),
            encoding="utf-8",
        )
        if tag == "v1.97.33":
            (checkout / "deploy/local/start.sh").write_text("exit 1\n")
            _git("add", "deploy/local/start.sh", cwd=checkout)
        orig_cli = cli_py.read_text(encoding="utf-8")
        assert setup_marker_target in orig_cli
        cli_py.write_text(
            orig_cli.replace(
                'if args.command == "setup":',
                f'if args.command == "setup":\n{hook_code}',
            ),
            encoding="utf-8",
        )
        _git(
            "add",
            "VERSION",
            "services/api/trading_max_api/routes/system.py",
            "backend/src/trading_max/cli.py",
            cwd=checkout,
        )
        _git("commit", "-m", f"synthetic {tag}", cwd=checkout)
        _git("tag", "-a", tag, "-m", tag, cwd=checkout)

    make_setup_mutator_tag(
        "v1.97.30",
        "1.97.30",
        "        with sqlite3.connect(state_root / 'trading_max.db') as _c:\n"
        "            _c.execute(\"INSERT INTO automation_preferences (preference_id, nightly_enabled, intraday_enabled, revision, updated_at) VALUES ('local', 0, 0, 1, '2001-01-01T00:00:00+00:00') ON CONFLICT(preference_id) DO UPDATE SET revision = revision + 1, updated_at = '2001-01-01T00:00:00+00:00'\")\n"
        "            _c.commit()\n",
    )
    make_setup_mutator_tag(
        "v1.97.31",
        "1.97.31",
        "        (state_root / 'index.sqlite3').unlink(missing_ok=True)\n",
    )
    make_setup_mutator_tag(
        "v1.97.32",
        "1.97.32",
        "        _found = False\n"
        "        for _art in sorted((state_root / 'artifacts' / 'sha256').rglob('*')):\n"
        "            if _art.is_file():\n"
        "                _art.write_bytes(b'corrupted-artifact-bytes')\n"
        "                _found = True\n"
        "                break\n"
        "        assert _found, 'no artifact found under artifacts/sha256 to corrupt'\n",
    )
    make_setup_mutator_tag(
        "v1.97.33",
        "1.97.33",
        "        with (state_root / 'secrets/trading_max.env').open('a') as f:\n"
        "            f.write('LOCAL_SETTING=changed\\n')\n",
    )
    _git("checkout", "--detach", "refs/tags/v1.97.16", cwd=checkout)

    for tag in ("v1.97.30", "v1.97.31", "v1.97.32", "v1.97.33"):
        if tag == "v1.97.33":
            path = state_root / "secrets/trading_max.env"
            path.write_bytes(
                path.read_bytes().replace(b"TRADING_MAX_STATE_ROOT=", b"TRADING_MAX_DATA_ROOT=")
            )
        res = subprocess.run(
            ["/bin/bash", upgrade, "--trust-local-tag", tag],
            cwd=checkout,
            env={**env, "TRADING_MAX_UPGRADE_WAIT_SECONDS": "3"},
            capture_output=True,
            text=True,
            check=False,
            timeout=90,
        )
        assert res.returncode != 0
        assert "keeping services STOPPED" in res.stderr, (
            f"{tag} failed to detect state change: {res.stderr}"
        )
        if tag == "v1.97.33":
            assert "secrets/trading_max.env changed during failed upgrade" in res.stderr
        sj = json.loads((state_root / "runtime/upgrade-journal.json").read_text(encoding="utf-8"))
        assert sj["phase"] == "stopped_incompatible"
        rest = subprocess.run(
            ["/bin/bash", upgrade, "--restore-backup", sj["backup_dir"]],
            cwd=checkout,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        assert rest.returncode == 0, rest.stdout + rest.stderr


def test_orphan_worker_and_external_launch_blocked_by_upgrade_lock(upgrade_env: dict) -> None:
    """R2 Finding 5: orphaned worker_main with closed ports is stopped, cross-checkout worker blocks, and start/installer honor upgrade lock."""
    checkout = upgrade_env["checkout"]
    state_root = upgrade_env["state_root"]
    tmp_path = upgrade_env["tmp_path"]
    env = upgrade_env["env"]
    upgrade = str(checkout / "deploy/local/upgrade.sh")

    other_root = tmp_path / "other-worker-co"
    other_root.mkdir()
    checkout_other = _create_synthetic_checkout(other_root)
    cross_worker = subprocess.Popen(
        [
            str(checkout_other / ".venv/bin/python"),
            "-m",
            "services.api.trading_max_api.worker_main",
        ],
        cwd=checkout_other,
        env={
            **env,
            "TRADING_MAX_STATE_ROOT": str(state_root),
        },
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        time.sleep(0.4)
        blocked_res = subprocess.run(
            ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.17"],
            cwd=checkout,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        assert blocked_res.returncode == 65
        assert "check failed" in blocked_res.stderr
        assert cross_worker.poll() is None
    finally:
        if cross_worker.poll() is None:
            _stop_pid_tree(cross_worker.pid)

    pause_marker = tmp_path / "PAUSE_EXT_LOCK"
    paused_flag = tmp_path / "EXT_LOCK_PAUSED"
    uv_path = upgrade_env["bin_dir"] / "uv"
    orig_uv = uv_path.read_text(encoding="utf-8")
    uv_path.write_text(
        orig_uv.replace(
            "if args[0] == 'sync':",
            "if args[0] == 'sync':\n"
            f"    if __import__('pathlib').Path({str(pause_marker)!r}).exists():\n"
            f"        __import__('pathlib').Path({str(paused_flag)!r}).write_text('1', encoding='utf-8')\n"
            "        import time as _t\n"
            "        for _ in range(150):\n"
            f"            if not __import__('pathlib').Path({str(pause_marker)!r}).exists(): break\n"
            "            _t.sleep(0.1)",
        ),
        encoding="utf-8",
    )
    pause_marker.write_text("1", encoding="utf-8")
    p_up = subprocess.Popen(
        ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.17"],
        cwd=checkout,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    try:
        deadline = time.monotonic() + 20.0
        while not paused_flag.exists():
            if time.monotonic() > deadline:
                pytest.fail("upgrade sync never paused for external launch lock check")
            time.sleep(0.05)

        ext_start = subprocess.run(
            ["/bin/bash", str(checkout / "deploy/local/start.sh")],
            cwd=checkout,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
        assert ext_start.returncode != 0

        ext_install = subprocess.run(
            [
                sys.executable,
                str(checkout / "deploy/local/install-macos-service.py"),
                "install",
                "--app-root",
                str(checkout),
                "--state-root",
                str(state_root),
            ],
            cwd=checkout,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
        assert ext_install.returncode != 0
    finally:
        pause_marker.unlink(missing_ok=True)
        paused_flag.unlink(missing_ok=True)
        uv_path.write_text(orig_uv, encoding="utf-8")
        if p_up.poll() is None:
            p_up.kill()
            p_up.wait(timeout=5)
        if p_up.stdout:
            p_up.stdout.close()
    _wait_for_upgrade_locks(checkout, state_root)
    subprocess.run(
        ["/bin/bash", upgrade, "--recover"], cwd=checkout, env=env, check=True, timeout=30
    )

    orphan_worker = subprocess.Popen(
        [
            str(checkout / ".venv/bin/python"),
            "-m",
            "services.api.trading_max_api.worker_main",
        ],
        cwd=checkout,
        env={
            **env,
            "TRADING_MAX_STATE_ROOT": str(state_root),
        },
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        time.sleep(0.6)
        assert orphan_worker.poll() is None
        res_clean = subprocess.run(
            ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.17"],
            cwd=checkout,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        assert res_clean.returncode == 0, res_clean.stdout + res_clean.stderr
        assert orphan_worker.wait(timeout=5) is not None
    finally:
        if orphan_worker.poll() is None:
            _stop_pid_tree(orphan_worker.pid)


@MACOS_SERVICE_MODE
def test_cutover_bootout_signal_and_post_stop_compensation(upgrade_env: dict) -> None:
    """R2 Finding 8: SIGTERM mid-bootout reconciles unloaded services; post-stop failure + FAIL_BOOTSTRAP stays stop_failed."""
    checkout = upgrade_env["checkout"]
    state_root = upgrade_env["state_root"]
    home = upgrade_env["home"]
    env = upgrade_env["env"]
    api_port = upgrade_env["api_port"]
    web_port = upgrade_env["web_port"]
    upgrade = str(checkout / "deploy/local/upgrade.sh")

    subprocess.run(
        [
            sys.executable,
            str(checkout / "deploy/local/install-macos-service.py"),
            "install",
            "--app-root",
            str(checkout),
            "--state-root",
            str(state_root),
        ],
        cwd=checkout,
        env=env,
        check=True,
        timeout=30,
    )
    _wait_ready(api_port, web_port)

    mock_dir = home / ".mock-launchd"
    pause_label = mock_dir / "PAUSE_BOOTOUT_LABEL"
    bootout_paused = mock_dir / "BOOTOUT_PAUSED"
    pause_label.write_text("com.engram.trading-max.local.worker\n", encoding="utf-8")
    p = subprocess.Popen(
        ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.17"],
        cwd=checkout,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    try:
        deadline = time.monotonic() + 20.0
        while not bootout_paused.is_file():
            if time.monotonic() > deadline:
                pytest.fail("bootout never paused on worker")
            time.sleep(0.05)
        p.send_signal(signal.SIGTERM)
        pause_label.unlink(missing_ok=True)
        rc = p.wait(timeout=20)
        assert rc != 0
    finally:
        pause_label.unlink(missing_ok=True)
        bootout_paused.unlink(missing_ok=True)
        if p.poll() is None:
            p.kill()
            p.wait(timeout=5)
        if p.stdout:
            p.stdout.close()

    sj = json.loads((state_root / "runtime/upgrade-journal.json").read_text(encoding="utf-8"))
    assert sj["phase"] == "stop_failed"
    rec = subprocess.run(
        ["/bin/bash", upgrade, "--recover"],
        cwd=checkout,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=45,
    )
    assert rec.returncode == 0, rec.stdout + rec.stderr
    ready_ok, web_ok = _wait_ready(api_port, web_port)
    assert ready_ok["status"] == "ready"
    assert web_ok == "synthetic-1.97.16"

    next_blocker = checkout / "apps/web/.next/UNREADABLE_PROBE"
    next_blocker.write_text("locked", encoding="utf-8")
    next_blocker.chmod(0o000)
    (mock_dir / "FAIL_BOOTSTRAP").write_text("com.engram.trading-max.local.web\n", encoding="utf-8")
    try:
        post_stop_fail = subprocess.run(
            ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.17"],
            cwd=checkout,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        assert post_stop_fail.returncode != 0
    finally:
        (mock_dir / "FAIL_BOOTSTRAP").unlink(missing_ok=True)
        next_blocker.chmod(0o644)
        next_blocker.unlink(missing_ok=True)

    sj2 = json.loads((state_root / "runtime/upgrade-journal.json").read_text(encoding="utf-8"))
    assert sj2["phase"] == "stop_failed"
    rec2 = subprocess.run(
        ["/bin/bash", upgrade, "--recover"],
        cwd=checkout,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=45,
    )
    assert rec2.returncode == 0, rec2.stdout + rec2.stderr


def test_save_runtime_integrity_and_moved_branch_rollback(upgrade_env: dict) -> None:
    """R2 Finding 9: unreadable .next aborts before rm/checkout; moved branch detaches to exact PREVIOUS_COMMIT on rollback."""
    checkout = upgrade_env["checkout"]
    tmp_path = upgrade_env["tmp_path"]
    env = upgrade_env["env"]
    upgrade = str(checkout / "deploy/local/upgrade.sh")

    unreadable = checkout / "apps/web/.next/unreadable.dat"
    unreadable.write_text("secret", encoding="utf-8")
    unreadable.chmod(0o000)
    try:
        fail_save = subprocess.run(
            ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.17"],
            cwd=checkout,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=45,
        )
        assert fail_save.returncode != 0
        assert (checkout / "VERSION").read_text(encoding="utf-8").strip() == "1.97.16"
        assert (checkout / "apps/web/.next/BUILD_ID").read_text(
            encoding="utf-8"
        ).strip() == "synthetic-1.97.16"
    finally:
        unreadable.chmod(0o644)
        unreadable.unlink(missing_ok=True)

    subprocess.run(
        ["/bin/bash", upgrade, "--recover"], cwd=checkout, env=env, check=False, timeout=30
    )

    prev_commit = _git("rev-parse", "refs/tags/v1.97.16^{commit}", cwd=checkout)
    _git("checkout", "-B", "main", prev_commit, cwd=checkout)

    _git("checkout", "--detach", "refs/tags/v1.97.17", cwd=checkout)
    (checkout / "VERSION").write_text("1.97.25\n", encoding="utf-8")
    _git("add", "VERSION", cwd=checkout)
    _git("commit", "-m", "v1.97.25", cwd=checkout)
    _git("tag", "-a", "v1.97.25", "-m", "v1.97.25", cwd=checkout)
    _git("checkout", "main", cwd=checkout)

    pause_marker = tmp_path / "PAUSE_BRANCH_MOVE"
    paused_flag = tmp_path / "BRANCH_MOVE_PAUSED"
    uv_path = upgrade_env["bin_dir"] / "uv"
    orig_uv = uv_path.read_text(encoding="utf-8")
    uv_path.write_text(
        orig_uv.replace(
            "if args[0] == 'sync':",
            "if args[0] == 'sync':\n"
            f"    if __import__('pathlib').Path({str(pause_marker)!r}).exists():\n"
            f"        __import__('pathlib').Path({str(paused_flag)!r}).write_text('1', encoding='utf-8')\n"
            "        import time as _t\n"
            "        for _ in range(150): _t.sleep(0.1)",
        ),
        encoding="utf-8",
    )
    pause_marker.write_text("1", encoding="utf-8")
    p = subprocess.Popen(
        ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.25"],
        cwd=checkout,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    try:
        deadline = time.monotonic() + 20.0
        while not paused_flag.exists():
            if time.monotonic() > deadline:
                pytest.fail("uv sync never paused for moved branch check")
            time.sleep(0.05)
        _git("update-ref", "refs/heads/main", "refs/tags/v1.97.17^{commit}", cwd=checkout)
        p.kill()
        p.wait(timeout=5)
        if p.stdout:
            p.stdout.close()
    finally:
        pause_marker.unlink(missing_ok=True)
        paused_flag.unlink(missing_ok=True)
        uv_path.write_text(orig_uv, encoding="utf-8")
    _wait_for_upgrade_locks(checkout, upgrade_env["state_root"])

    rec = subprocess.run(
        ["/bin/bash", upgrade, "--recover"],
        cwd=checkout,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=45,
    )
    assert rec.returncode == 0, rec.stdout + rec.stderr
    assert _git("rev-parse", "HEAD", cwd=checkout) == prev_commit
    assert (checkout / "VERSION").read_text(encoding="utf-8").strip() == "1.97.16"
    assert "detaching to exact commit" in rec.stderr


@MACOS_SERVICE_MODE
def test_service_web_port_precedence_and_plist_only_refusal(upgrade_env: dict) -> None:
    """R2 Finding 11: bootstrap TRADING_MAX_WEB_PORT overrides plist and plist-only port is refused before stop."""
    checkout = upgrade_env["checkout"]
    state_root = upgrade_env["state_root"]
    home = upgrade_env["home"]
    env = upgrade_env["env"]
    api_port = upgrade_env["api_port"]
    web_port = upgrade_env["web_port"]
    upgrade = str(checkout / "deploy/local/upgrade.sh")

    subprocess.run(
        [
            sys.executable,
            str(checkout / "deploy/local/install-macos-service.py"),
            "install",
            "--app-root",
            str(checkout),
            "--state-root",
            str(state_root),
        ],
        cwd=checkout,
        env=env,
        check=True,
        timeout=30,
    )
    _wait_ready(api_port, web_port)

    import plistlib

    web_plist = home / "Library/LaunchAgents/com.engram.trading-max.local.web.plist"
    pl = plistlib.loads(web_plist.read_bytes())
    other_web_port = _free_ports(1)[0]

    env_file = state_root / "secrets/trading_max.env"
    orig_env_text = env_file.read_text(encoding="utf-8")
    env_without_web = (
        "\n".join(
            line
            for line in orig_env_text.splitlines()
            if not line.strip().startswith("TRADING_MAX_WEB_PORT=")
        )
        + "\n"
    )
    env_file.write_text(env_without_web, encoding="utf-8")
    pl["EnvironmentVariables"]["TRADING_MAX_WEB_PORT"] = str(other_web_port)
    web_plist.write_bytes(plistlib.dumps(pl))
    try:
        plist_only_res = subprocess.run(
            ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.17"],
            cwd=checkout,
            env={k: v for k, v in env.items() if k != "TRADING_MAX_WEB_PORT"},
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        assert plist_only_res.returncode == 64
        assert "which reinstall does not preserve" in plist_only_res.stderr
    finally:
        env_file.write_text(orig_env_text, encoding="utf-8")

    up_ok = subprocess.run(
        ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.17"],
        cwd=checkout,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=90,
    )
    assert up_ok.returncode == 0, up_ok.stdout + up_ok.stderr
    ready_after, web_after = _wait_ready(api_port, web_port)
    assert ready_after["status"] == "ready"
    assert web_after == "synthetic-1.97.17"


@MACOS_SERVICE_MODE
def test_verify_services_rejects_live_sleep_worker_with_stale_recent_heartbeat(
    upgrade_env: dict,
) -> None:
    """R2 Finding 13: live dummy worker process with a <120s-old previous heartbeat is rejected and rolled back."""
    checkout = upgrade_env["checkout"]
    state_root = upgrade_env["state_root"]
    env = upgrade_env["env"]
    api_port = upgrade_env["api_port"]
    web_port = upgrade_env["web_port"]
    upgrade = str(checkout / "deploy/local/upgrade.sh")

    subprocess.run(
        [
            sys.executable,
            str(checkout / "deploy/local/install-macos-service.py"),
            "install",
            "--app-root",
            str(checkout),
            "--state-root",
            str(state_root),
        ],
        cwd=checkout,
        env=env,
        check=True,
        timeout=30,
    )
    _wait_ready(api_port, web_port)

    subprocess.run(
        ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.17"],
        cwd=checkout,
        env=env,
        check=True,
        timeout=90,
    )
    previous, _ = _wait_ready(api_port, web_port)
    previous_pid = int(previous["worker"]["pid"])

    _git("checkout", "--detach", "refs/tags/v1.97.17", cwd=checkout)
    (checkout / "VERSION").write_text("1.97.28\n", encoding="utf-8")
    (checkout / "backend/src/trading_max/__init__.py").write_text(
        (checkout / "backend/src/trading_max/__init__.py")
        .read_text(encoding="utf-8")
        .replace('__version__ = "1.97.17"', '__version__ = "1.97.28"'),
        encoding="utf-8",
    )
    (checkout / "deploy/local/run-worker.sh").write_text(
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        'ROOT="$(cd "$(dirname "$0")/../.." && pwd)"\n'
        '"$ROOT/.venv/bin/python" -c \'\n'
        "import os, sqlite3\n"
        "from datetime import UTC, datetime, timedelta\n"
        'sr = os.environ["TRADING_MAX_STATE_ROOT"]\n'
        "now = datetime.now(UTC)\n"
        'with sqlite3.connect(os.path.join(sr, "trading_max.db")) as conn:\n'
        "    conn.execute(\n"
        '        "UPDATE worker_heartbeats SET status = ?, last_seen_at = ?, started_at = ? WHERE pid = ?",\n'
        '        ("idle", now.isoformat(), (now - timedelta(seconds=30)).isoformat(), PREVIOUS_PID),\n'
        "    )\n"
        "    conn.commit()\n"
        "'\n"
        "exec /bin/sleep 60\n".replace("PREVIOUS_PID", str(previous_pid)),
        encoding="utf-8",
    )
    _git(
        "add",
        "VERSION",
        "backend/src/trading_max/__init__.py",
        "deploy/local/run-worker.sh",
        cwd=checkout,
    )
    _git("commit", "-m", "synthetic live-sleep worker v1.97.28", cwd=checkout)
    _git("tag", "-a", "v1.97.28", "-m", "Synthetic 1.97.28", cwd=checkout)
    _git("checkout", "--detach", "refs/tags/v1.97.17", cwd=checkout)

    fail_worker = subprocess.run(
        ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.28"],
        cwd=checkout,
        env={
            **env,
            "TRADING_MAX_UPGRADE_WAIT_SECONDS": "8",
            "TRADING_MAX_UPGRADE_ROLLBACK_WAIT_SECONDS": "30",
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=90,
    )
    assert fail_worker.returncode != 0
    assert "worker heartbeat" in fail_worker.stderr, fail_worker.stderr
    assert "Rollback to v1.97.17 succeeded" in fail_worker.stderr
    assert (checkout / "VERSION").read_text(encoding="utf-8").strip() == "1.97.17"
    ready_rb, web_rb = _wait_ready(api_port, web_port)
    assert ready_rb["status"] == "ready"
    assert web_rb == "synthetic-1.97.17"


def _make_incompatible_migration_tag(
    checkout: Path, version: str, *, fail_start: bool = True
) -> str:
    """Create an annotated release tag that applies a real SQL migration then fails startup fast."""
    tag = f"v{version}"
    _git("checkout", "--detach", "refs/tags/v1.97.16", cwd=checkout)
    (checkout / "VERSION").write_text(f"{version}\n", encoding="utf-8")
    init_py = checkout / "backend/src/trading_max/__init__.py"
    init_py.write_text(
        init_py.read_text(encoding="utf-8").replace(
            '__version__ = "1.97.16"', f'__version__ = "{version}"'
        ),
        encoding="utf-8",
    )
    mig = checkout / f"backend/migrations/{PROBE_NUMBER}_r3_{version.replace('.', '_')}.sql"
    mig.write_text(
        f"CREATE TABLE IF NOT EXISTS r3_probe_{version.replace('.', '_')} (id INTEGER PRIMARY KEY);\n",
        encoding="utf-8",
    )
    _stage_probe(checkout, mig)
    to_add = ["VERSION", "backend/src/trading_max/__init__.py"]
    if fail_start:
        marker = checkout / "FORCE_START_FAIL_R3"
        marker.write_text("1\n", encoding="utf-8")
        to_add.append("FORCE_START_FAIL_R3")
        start_sh = checkout / "deploy/local/start.sh"
        start_sh.write_text("#!/usr/bin/env bash\nexit 19\n", encoding="utf-8")
        start_sh.chmod(0o755)
        to_add.append("deploy/local/start.sh")
    _git("add", *to_add, cwd=checkout)
    _git("commit", "-m", f"synthetic incompatible {tag}", cwd=checkout)
    _git("tag", "-a", tag, "-m", f"Synthetic {tag}", cwd=checkout)
    _git("checkout", "--detach", "refs/tags/v1.97.16", cwd=checkout)
    return tag


def _prepend_pythonpath(env: dict[str, str], site_dir: Path) -> dict[str, str]:
    existing = env.get("PYTHONPATH", "")
    return {
        **env,
        "PYTHONPATH": f"{site_dir}:{existing}" if existing else str(site_dir),
    }


def test_r3_p1_1_early_exit_build_command_retains_pgid_and_stops_descendant(
    upgrade_env: dict,
) -> None:
    """R3 P1-1: build command exiting first must not drop same-PGID descendant record or allow late writes."""
    checkout = upgrade_env["checkout"]
    tmp_path = upgrade_env["tmp_path"]
    env = upgrade_env["env"]
    upgrade = str(checkout / "deploy/local/upgrade.sh")

    late_write = tmp_path / "r3-early-exit-late-write.txt"
    desc_pid_file = tmp_path / "r3-desc-pid.txt"
    oauth_paused = tmp_path / "r3-oauth-paused.txt"
    pause_oauth = tmp_path / "r3-pause-oauth.txt"
    spawn_marker = tmp_path / "r3-spawn-early-exit.txt"

    uv_path = upgrade_env["bin_dir"] / "uv"
    npm_path = upgrade_env["bin_dir"] / "npm"
    orig_uv = uv_path.read_text(encoding="utf-8")
    orig_npm = npm_path.read_text(encoding="utf-8")

    uv_path.write_text(
        orig_uv.replace(
            "if args[0] == 'sync':",
            "if args[0] == 'sync':\n"
            f"    if __import__('pathlib').Path({str(spawn_marker)!r}).exists():\n"
            "        import signal as _s, time as _t\n"
            "        _cpid = os.fork()\n"
            "        if _cpid == 0:\n"
            "            _s.signal(_s.SIGTERM, _s.SIG_IGN)\n"
            f"            __import__('pathlib').Path({str(desc_pid_file)!r}).write_text(f'{{os.getpid()}} {{os.getpgrp()}}', encoding='utf-8')\n"
            "            _t.sleep(1.2)\n"
            f"            __import__('pathlib').Path({str(late_write)!r}).write_text('late-descendant-write', encoding='utf-8')\n"
            "            os._exit(0)\n"
            f"        ready = __import__('pathlib').Path({str(desc_pid_file)!r})\n"
            "        for _ in range(500):\n"
            "            if ready.exists() and ready.stat().st_size: raise SystemExit(0)\n"
            "            _t.sleep(0.01)\n"
            "        raise TimeoutError('descendant did not signal readiness')",
        ),
        encoding="utf-8",
    )
    npm_path.write_text(
        orig_npm.replace(
            "if args == ['run', 'oauth:install']:",
            "if args == ['run', 'oauth:install']:\n"
            f"    if __import__('pathlib').Path({str(pause_oauth)!r}).exists():\n"
            f"        __import__('pathlib').Path({str(oauth_paused)!r}).write_text('1', encoding='utf-8')\n"
            "        import time as _t\n"
            "        for _ in range(200):\n"
            "            _t.sleep(0.05)",
        ),
        encoding="utf-8",
    )
    spawn_marker.write_text("1\n", encoding="utf-8")
    pause_oauth.write_text("1\n", encoding="utf-8")

    p1 = subprocess.Popen(
        ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.17"],
        cwd=checkout,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    try:
        deadline = time.monotonic() + 25.0
        while not oauth_paused.exists():
            if p1.poll() is not None:
                pytest.fail(
                    f"upgrade exited unexpectedly: {p1.stdout.read().decode('utf-8', errors='replace') if p1.stdout else ''}"
                )
            if time.monotonic() > deadline:
                pytest.fail("next phase oauth:install never started")
            time.sleep(0.03)

        d_pid, d_pgid = map(int, desc_pid_file.read_text().split())
        p1.kill()
        p1.wait(timeout=5)
        if p1.stdout:
            p1.stdout.close()

        _wait_for_process_group_exit(d_pid, d_pgid)
        _wait_for_upgrade_locks(checkout, upgrade_env["state_root"])
        assert not late_write.exists(), (
            "descendant left behind by early-exiting build command wrote after main SIGKILL"
        )
    finally:
        for f in (spawn_marker, pause_oauth, oauth_paused, late_write):
            f.unlink(missing_ok=True)
        if desc_pid_file.is_file():
            with suppress(ProcessLookupError, ValueError):
                _, d_pgid = map(int, desc_pid_file.read_text().split())
                os.killpg(d_pgid, signal.SIGKILL)
        uv_path.write_text(orig_uv, encoding="utf-8")
        npm_path.write_text(orig_npm, encoding="utf-8")
        if p1.poll() is None:
            p1.kill()
            p1.wait(timeout=5)

    rec = subprocess.run(
        ["/bin/bash", upgrade, "--recover"],
        cwd=checkout,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=45,
    )
    assert rec.returncode == 0, rec.stdout + rec.stderr


@MACOS_SERVICE_MODE
def test_service_installer_stops_after_upgrade_sigkill(upgrade_env: dict) -> None:
    checkout = upgrade_env["checkout"]
    tmp_path = upgrade_env["tmp_path"]
    env = upgrade_env["env"]
    upgrade = str(checkout / "deploy/local/upgrade.sh")
    uv_path = upgrade_env["bin_dir"] / "uv"
    orig_uv = uv_path.read_text(encoding="utf-8")

    subprocess.run(
        [
            sys.executable,
            str(checkout / "deploy/local/install-macos-service.py"),
            "install",
            "--app-root",
            str(checkout),
            "--state-root",
            str(upgrade_env["state_root"]),
        ],
        cwd=checkout,
        env=env,
        check=True,
        timeout=30,
    )
    _wait_ready(upgrade_env["api_port"], upgrade_env["web_port"])

    install_pause = tmp_path / "r3-pause-install.txt"
    install_paused = tmp_path / "r3-install-paused.txt"
    install_late = tmp_path / "r3-install-late.txt"
    uv_path.write_text(
        orig_uv.replace(
            "if cmd in {'python', 'python3'}:",
            "if cmd in {'python', 'python3'}:\n"
            f"        if 'install-macos-service.py' in ' '.join(rest) and __import__('pathlib').Path({str(install_pause)!r}).exists():\n"
            "            import signal as _s, time as _t\n"
            "            _s.signal(_s.SIGTERM, _s.SIG_IGN)\n"
            f"            __import__('pathlib').Path({str(install_paused)!r}).write_text(str(os.getpid()), encoding='utf-8')\n"
            "            _t.sleep(1.2)\n"
            f"            __import__('pathlib').Path({str(install_late)!r}).write_text('late-install', encoding='utf-8')\n"
            "            raise SystemExit(0)",
        ),
        encoding="utf-8",
    )
    install_pause.write_text("1\n", encoding="utf-8")
    p2 = subprocess.Popen(
        ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.17"],
        cwd=checkout,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    try:
        deadline = time.monotonic() + 25.0
        while not install_paused.exists() or not install_paused.stat().st_size:
            if p2.poll() is not None:
                pytest.fail(
                    f"p2 exited early: {p2.stdout.read().decode('utf-8', errors='replace') if p2.stdout else ''}"
                )
            if time.monotonic() > deadline:
                pytest.fail("install-macos-service never reached pause")
            time.sleep(0.05)
        cj = json.loads(
            (checkout / ".git/trading-max-upgrade-journal.json").read_text(encoding="utf-8")
        )
        installer_pid = int(install_paused.read_text())
        installer = next(
            item for item in cj["active_subprocesses"] if item["role"] == "install-services"
        )
        p2.kill()
        p2.wait(timeout=5)
        if p2.stdout:
            p2.stdout.close()
        _wait_for_process_group_exit(installer_pid, int(installer["pgid"]))
        assert not install_late.exists(), "install-macos-service child kept writing after SIGKILL"
    finally:
        for f in (install_pause, install_paused, install_late):
            f.unlink(missing_ok=True)
        uv_path.write_text(orig_uv, encoding="utf-8")
        if p2.poll() is None:
            p2.kill()
            p2.wait(timeout=5)


@MACOS_SERVICE_MODE
def test_r3_p1_2_recover_and_restore_reject_other_checkout_launch_agent(
    upgrade_env: dict, research_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R3 P1-2: --recover and --restore-backup must reject same-named LaunchAgents owned by checkout B."""
    checkout_a = upgrade_env["checkout"]
    state_a = upgrade_env["state_root"]
    home = upgrade_env["home"]
    tmp_path = upgrade_env["tmp_path"]
    env = upgrade_env["env"]
    upgrade_a = str(checkout_a / "deploy/local/upgrade.sh")
    agents_dir = home / "Library/LaunchAgents"
    calls_log = home / ".mock-launchd/calls.log"

    tag_bad = _make_incompatible_migration_tag(checkout_a, "1.97.41", fail_start=False)
    subprocess.run(
        [
            sys.executable,
            str(checkout_a / "deploy/local/install-macos-service.py"),
            "install",
            "--app-root",
            str(checkout_a),
            "--state-root",
            str(state_a),
        ],
        cwd=checkout_a,
        env=env,
        check=True,
        timeout=30,
    )
    _wait_ready(upgrade_env["api_port"], upgrade_env["web_port"])

    fail_boot = home / ".mock-launchd/FAIL_BOOTSTRAP"
    fail_boot.write_text("com.engram.trading-max.local.api\n", encoding="utf-8")
    try:
        res = subprocess.run(
            ["/bin/bash", upgrade_a, "--trust-local-tag", tag_bad],
            cwd=checkout_a,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        assert res.returncode != 0
    finally:
        fail_boot.unlink(missing_ok=True)

    cj_a = json.loads(
        (checkout_a / ".git/trading-max-upgrade-journal.json").read_text(encoding="utf-8")
    )
    assert cj_a["phase"] == "stopped_incompatible"
    assert cj_a["mode"] == "service"
    backup_a = cj_a["backup_dir"]

    b_parent = tmp_path / "checkout-b-host"
    b_parent.mkdir()
    checkout_b = _create_synthetic_checkout(b_parent)
    state_b = tmp_path / "state-b"
    api_b, web_b = _free_ports(2)
    _seed_broker_preview_state(state_b, research_root, monkeypatch, api_port=api_b, web_port=web_b)

    agents_dir.mkdir(parents=True, exist_ok=True)
    worker_plist = agents_dir / "com.engram.trading-max.local.worker.plist"
    worker_script_b = checkout_b / "deploy/local/run-worker.sh"
    worker_script_b.write_text(
        "#!/usr/bin/env bash\nexec /bin/sleep 60\n",
        encoding="utf-8",
    )
    worker_script_b.chmod(0o755)
    plist_payload = {
        "Label": "com.engram.trading-max.local.worker",
        "ProgramArguments": [str(worker_script_b)],
        "WorkingDirectory": str(checkout_b),
        "EnvironmentVariables": {
            "TRADING_MAX_STATE_ROOT": str(state_b),
            "PATH": env["PATH"],
        },
        "StandardOutPath": str(tmp_path / "b-worker.out.log"),
        "StandardErrorPath": str(tmp_path / "b-worker.err.log"),
    }
    worker_plist.write_bytes(plistlib.dumps(plist_payload, sort_keys=True))
    plist_bytes_before = worker_plist.read_bytes()

    uid = os.getuid()
    subprocess.run(
        [str(upgrade_env["launchctl"]), "bootstrap", f"gui/{uid}", str(worker_plist)],
        env=env,
        check=True,
        timeout=15,
    )
    record_b = json.loads(
        (home / ".mock-launchd/com.engram.trading-max.local.worker.json").read_text(
            encoding="utf-8"
        )
    )
    b_pid = int(record_b["pid"])
    assert _pid_running(b_pid)

    def mutating_calls_since(offset: int) -> list[list[str]]:
        lines = calls_log.read_text(encoding="utf-8").splitlines()[offset:]
        parsed = [json.loads(ln) for ln in lines if ln.strip()]
        return [c for c in parsed if c and c[0] in {"bootout", "bootstrap", "kickstart"}]

    try:
        before_n = len(calls_log.read_text(encoding="utf-8").splitlines())
        restore_res = subprocess.run(
            ["/bin/bash", upgrade_a, "--restore-backup", backup_a],
            cwd=checkout_a,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        assert restore_res.returncode == 65, restore_res.stdout + restore_res.stderr
        assert "another checkout" in restore_res.stderr
        assert mutating_calls_since(before_n) == []
        assert worker_plist.read_bytes() == plist_bytes_before
        assert _pid_running(b_pid)

        for jp in (
            checkout_a / ".git/trading-max-upgrade-journal.json",
            state_a / "runtime/upgrade-journal.json",
        ):
            doc = json.loads(jp.read_text(encoding="utf-8"))
            doc["phase"] = "building"
            jp.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")

        before_n2 = len(calls_log.read_text(encoding="utf-8").splitlines())
        rec_res = subprocess.run(
            ["/bin/bash", upgrade_a, "--recover"],
            cwd=checkout_a,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        assert rec_res.returncode == 65, rec_res.stdout + rec_res.stderr
        assert "another checkout" in rec_res.stderr
        assert mutating_calls_since(before_n2) == []
        assert worker_plist.read_bytes() == plist_bytes_before
        assert _pid_running(b_pid)

        subprocess.run(
            [
                str(upgrade_env["launchctl"]),
                "bootout",
                f"gui/{uid}/com.engram.trading-max.local.worker",
            ],
            env=env,
            check=True,
            timeout=15,
        )
        before_n3 = len(calls_log.read_text(encoding="utf-8").splitlines())
        restore_stopped_plist = subprocess.run(
            ["/bin/bash", upgrade_a, "--restore-backup", backup_a],
            cwd=checkout_a,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        assert restore_stopped_plist.returncode == 65, (
            restore_stopped_plist.stdout + restore_stopped_plist.stderr
        )
        assert "another checkout" in restore_stopped_plist.stderr
        assert mutating_calls_since(before_n3) == []
        assert worker_plist.read_bytes() == plist_bytes_before

        subprocess.run(
            [str(upgrade_env["launchctl"]), "bootstrap", f"gui/{uid}", str(worker_plist)],
            env=env,
            check=True,
            timeout=15,
        )
        record_b2 = json.loads(
            (home / ".mock-launchd/com.engram.trading-max.local.worker.json").read_text(
                encoding="utf-8"
            )
        )
        b_pid = int(record_b2["pid"])
        worker_plist.unlink()
        before_n4 = len(calls_log.read_text(encoding="utf-8").splitlines())
        rec_no_plist = subprocess.run(
            ["/bin/bash", upgrade_a, "--recover"],
            cwd=checkout_a,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        assert rec_no_plist.returncode == 65, rec_no_plist.stdout + rec_no_plist.stderr
        assert mutating_calls_since(before_n4) == []
        assert _pid_running(b_pid)
    finally:
        with suppress(Exception):
            os.killpg(b_pid, signal.SIGKILL)
        worker_plist.unlink(missing_ok=True)
        (home / ".mock-launchd/com.engram.trading-max.local.worker.json").unlink(missing_ok=True)


@pytest.mark.parametrize("phase", ["completed", "rolled_back", "restored"])
def test_restore_retry_after_clearing_sessions_with_terminal_journals(
    upgrade_env: dict, phase: str
) -> None:
    checkout = upgrade_env["checkout"]
    root = upgrade_env["state_root"]
    script = checkout / "deploy/local/upgrade.sh"
    checkout_journal = checkout / ".git/trading-max-upgrade-journal.json"
    state_journal = root / "runtime/upgrade-journal.json"
    intent_file = root.with_name(f".{root.name}.trading-max-restore.json")

    def run(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["/bin/bash", *args],
            cwd=checkout,
            env=upgrade_env["env"],
            capture_output=True,
            text=True,
            timeout=90,
        )

    with closing(sqlite3.connect(root / "trading_max.db")) as db:
        db.execute(
            "INSERT INTO device_sessions VALUES ('a', 'web', 'test', zeroblob(32), 1, 2, NULL)"
        )
        db.commit()
    upgraded = run(str(script), "--trust-local-tag", "v1.97.17")
    assert upgraded.returncode == 0, upgraded.stdout + upgraded.stderr
    for path in (checkout_journal, state_journal):
        old = json.loads(path.read_text())
        assert old["phase"] == "completed"
        path.write_text(json.dumps({**old, "phase": phase}))

    restore = (str(script), "--restore-backup", old["backup_dir"])
    original = script.read_text()
    probe = "\nclear_device_sessions(intent)\n"
    assert original.count(probe) == 1
    script.write_text(original.replace(probe, probe + "os._exit(77)\n"))
    try:
        interrupted = run(*restore)
    finally:
        script.write_text(original)
    assert "restore swap failed" in interrupted.stderr, interrupted.stdout + interrupted.stderr
    intent = json.loads(intent_file.read_text())
    assert intent["clearing_device_sessions"]
    assert intent["transaction_id"] != old["transaction_id"]
    with closing(sqlite3.connect(root / "trading_max.db")) as db:
        assert db.execute("SELECT COUNT(*) FROM device_sessions").fetchone() == (0,)
    blocked = run("deploy/local/start.sh")
    assert blocked.returncode == 65 and "restore swap is unfinished" in blocked.stderr

    pending = state_journal.read_text()
    state_journal.write_text(json.dumps({**json.loads(pending), "transaction_id": "foreign"}))
    refused = run(*restore)
    assert refused.returncode == 65 and "divergent transaction IDs" in refused.stderr
    state_journal.write_text(pending)
    retried = run(*restore)
    assert retried.returncode == 0, retried.stdout + retried.stderr
    assert not intent_file.exists()
    assert list(root.parent.glob(f"{root.name}.before-restore-*")) == [Path(intent["failed_copy"])]
    for path in (checkout_journal, state_journal):
        done = json.loads(path.read_text())
        assert done["phase"] == "restored"
        assert done["transaction_id"] == intent["transaction_id"]
        assert done["previous_commit"] == old["target_commit"]
        assert done["last_restored_swap_id"] == intent["swap_id"]
    with closing(sqlite3.connect(root / "trading_max.db")) as db:
        assert db.execute("SELECT COUNT(*) FROM device_sessions").fetchone() == (0,)


def test_r3_p1_3_restore_rename_interruption_retry_and_cross_checkout_lock(
    upgrade_env: dict,
) -> None:
    """R3 P1-3: SIGKILL after rename 1 or rename 2 must remain locked against other checkouts and be retryable."""
    checkout_a = upgrade_env["checkout"]
    state_a = upgrade_env["state_root"]
    tmp_path = upgrade_env["tmp_path"]
    env = upgrade_env["env"]
    upgrade_a = str(checkout_a / "deploy/local/upgrade.sh")

    b_parent = tmp_path / "other-checkout-b"
    b_parent.mkdir()
    checkout_b = _create_synthetic_checkout(b_parent)

    def trigger_incompatible(ver: str) -> str:
        tag = _make_incompatible_migration_tag(checkout_a, ver, fail_start=True)
        res = subprocess.run(
            ["/bin/bash", upgrade_a, "--trust-local-tag", tag],
            cwd=checkout_a,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        assert res.returncode != 0
        cj = json.loads(
            (checkout_a / ".git/trading-max-upgrade-journal.json").read_text(encoding="utf-8")
        )
        assert cj["phase"] == "stopped_incompatible"
        return str(cj["backup_dir"])

    site_dir = tmp_path / "rename-hook-site"
    site_dir.mkdir()
    (site_dir / "sitecustomize.py").write_text(
        "import os, time\n"
        "from pathlib import Path\n"
        "_real_rename = os.rename\n"
        "def _hooked_rename(src, dst, *args, **kwargs):\n"
        "    res = _real_rename(src, dst, *args, **kwargs)\n"
        "    mode = os.environ.get('R3_PAUSE_RENAME_MODE', '')\n"
        "    flag = os.environ.get('R3_PAUSE_RENAME_FLAG', '')\n"
        "    target = os.environ.get('R3_PAUSE_STATE_ROOT', '')\n"
        "    if mode == 'after1' and flag and str(src) == target and '.before-restore-' in str(dst):\n"
        "        Path(flag).write_text(f'{src}\\n{dst}\\n', encoding='utf-8')\n"
        "        for _ in range(400):\n"
        "            time.sleep(0.05)\n"
        "    elif mode == 'after2' and flag and '.restoring-' in str(src) and str(dst) == target:\n"
        "        Path(flag).write_text(f'{src}\\n{dst}\\n', encoding='utf-8')\n"
        "        for _ in range(400):\n"
        "            time.sleep(0.05)\n"
        "    return res\n"
        "os.rename = _hooked_rename\n",
        encoding="utf-8",
    )

    backup_1 = trigger_incompatible("1.97.42")
    flag1 = tmp_path / "paused-after-rename1.txt"
    p_r1 = subprocess.Popen(
        ["/bin/bash", upgrade_a, "--restore-backup", backup_1],
        cwd=checkout_a,
        env={
            **_prepend_pythonpath(env, site_dir),
            "R3_PAUSE_RENAME_MODE": "after1",
            "R3_PAUSE_RENAME_FLAG": str(flag1),
            "R3_PAUSE_STATE_ROOT": str(state_a.resolve()),
        },
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    try:
        deadline = time.monotonic() + 25.0
        while not flag1.exists():
            if p_r1.poll() is not None:
                pytest.fail(
                    f"restore exited before rename1 hook: {p_r1.stdout.read().decode('utf-8', errors='replace') if p_r1.stdout else ''}"
                )
            if time.monotonic() > deadline:
                pytest.fail("rename1 hook never fired")
            time.sleep(0.03)

        assert not state_a.exists(), "expected live state_root absent between rename 1 and rename 2"
        b_start_live = subprocess.run(
            ["/bin/bash", str(checkout_b / "deploy/local/start.sh")],
            cwd=checkout_b,
            env={**env, "TRADING_MAX_STATE_ROOT": str(state_a)},
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
        assert b_start_live.returncode == 65

        p_r1.kill()
        p_r1.wait(timeout=5)
        if p_r1.stdout:
            p_r1.stdout.close()
    finally:
        if p_r1.poll() is None:
            p_r1.kill()
            p_r1.wait(timeout=5)

    time.sleep(0.3)
    assert not state_a.exists()
    b_start_dead = subprocess.run(
        ["/bin/bash", str(checkout_b / "deploy/local/start.sh")],
        cwd=checkout_b,
        env={**env, "TRADING_MAX_STATE_ROOT": str(state_a)},
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    assert b_start_dead.returncode == 65
    assert not state_a.exists()

    retry1 = subprocess.run(
        ["/bin/bash", upgrade_a, "--restore-backup", backup_1],
        cwd=checkout_a,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=45,
    )
    assert retry1.returncode == 0, retry1.stdout + retry1.stderr
    assert state_a.is_dir()
    with closing(sqlite3.connect(state_a / "trading_max.db")) as conn:
        migs = {r[0] for r in conn.execute("SELECT version FROM schema_migrations").fetchall()}
        assert f"{PROBE_NUMBER}_r3_1_97_42.sql" not in migs
    assert (
        json.loads((state_a / "runtime/upgrade-journal.json").read_text(encoding="utf-8"))["phase"]
        == "restored"
    )
    assert (
        json.loads(
            (checkout_a / ".git/trading-max-upgrade-journal.json").read_text(encoding="utf-8")
        )["phase"]
        == "restored"
    )
    before_dirs_after_1 = sorted(state_a.parent.glob(f"{state_a.name}.before-restore-*"))
    assert len(before_dirs_after_1) == 1

    backup_2 = trigger_incompatible("1.97.43")
    flag2 = tmp_path / "paused-after-rename2.txt"
    p_r2 = subprocess.Popen(
        ["/bin/bash", upgrade_a, "--restore-backup", backup_2],
        cwd=checkout_a,
        env={
            **_prepend_pythonpath(env, site_dir),
            "R3_PAUSE_RENAME_MODE": "after2",
            "R3_PAUSE_RENAME_FLAG": str(flag2),
            "R3_PAUSE_STATE_ROOT": str(state_a.resolve()),
        },
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    try:
        deadline = time.monotonic() + 25.0
        while not flag2.exists():
            if p_r2.poll() is not None:
                pytest.fail(
                    f"restore exited before rename2 hook: {p_r2.stdout.read().decode('utf-8', errors='replace') if p_r2.stdout else ''}"
                )
            if time.monotonic() > deadline:
                pytest.fail("rename2 hook never fired")
            time.sleep(0.03)

        assert state_a.is_dir()
        b_start_win = subprocess.run(
            ["/bin/bash", str(checkout_b / "deploy/local/start.sh")],
            cwd=checkout_b,
            env={**env, "TRADING_MAX_STATE_ROOT": str(state_a)},
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
        assert b_start_win.returncode == 65, b_start_win.stdout + b_start_win.stderr
        b_inst_win = subprocess.run(
            [
                sys.executable,
                str(checkout_b / "deploy/local/install-macos-service.py"),
                "install",
                "--app-root",
                str(checkout_b),
                "--state-root",
                str(state_a),
            ],
            cwd=checkout_b,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
        assert b_inst_win.returncode != 0, b_inst_win.stdout + b_inst_win.stderr

        p_r2.kill()
        p_r2.wait(timeout=5)
        if p_r2.stdout:
            p_r2.stdout.close()
    finally:
        if p_r2.poll() is None:
            p_r2.kill()
            p_r2.wait(timeout=5)

    time.sleep(0.3)
    b_start_post_kill = subprocess.run(
        ["/bin/bash", str(checkout_b / "deploy/local/start.sh")],
        cwd=checkout_b,
        env={**env, "TRADING_MAX_STATE_ROOT": str(state_a)},
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    assert b_start_post_kill.returncode == 65

    retry2 = subprocess.run(
        ["/bin/bash", upgrade_a, "--restore-backup", backup_2],
        cwd=checkout_a,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=45,
    )
    assert retry2.returncode == 0, retry2.stdout + retry2.stderr
    before_dirs_after_2 = sorted(state_a.parent.glob(f"{state_a.name}.before-restore-*"))
    assert len(before_dirs_after_2) == 2
    assert (
        json.loads((state_a / "runtime/upgrade-journal.json").read_text(encoding="utf-8"))["phase"]
        == "restored"
    )


def test_r3_p1_4_restore_rejects_online_backup_missing_latest_corrupt_secondary_and_row_loss(
    upgrade_env: dict,
) -> None:
    """R3 P1-4: restore rejects online backup by default, missing latest.json, corrupt secondary DB, and row loss."""
    checkout = upgrade_env["checkout"]
    state_root = upgrade_env["state_root"]
    tmp_path = upgrade_env["tmp_path"]
    env = upgrade_env["env"]
    upgrade = str(checkout / "deploy/local/upgrade.sh")

    with closing(sqlite3.connect(state_root / "trading_max.db")) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS r3_ledger (id INTEGER PRIMARY KEY, note TEXT)")
        conn.execute("INSERT INTO r3_ledger (id, note) VALUES (1, 'committed-row-1')")
        conn.execute("INSERT INTO r3_ledger (id, note) VALUES (2, 'committed-row-2')")
        conn.commit()
    assert (state_root / "latest.json").is_file()
    secondary_rel = Path("runtime/history-query-cache-v1/index.sqlite3")
    secondary_db = state_root / secondary_rel
    secondary_db.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(secondary_db)) as sconn:
        sconn.execute("CREATE TABLE IF NOT EXISTS cache_meta (k TEXT PRIMARY KEY, v TEXT)")
        sconn.execute("INSERT OR REPLACE INTO cache_meta (k, v) VALUES ('seed', 'ok')")
        sconn.commit()
    assert secondary_db.is_file()

    tag_bad = _make_incompatible_migration_tag(checkout, "1.97.44", fail_start=True)
    res = subprocess.run(
        ["/bin/bash", upgrade, "--trust-local-tag", tag_bad],
        cwd=checkout,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert res.returncode != 0
    cj = json.loads(
        (checkout / ".git/trading-max-upgrade-journal.json").read_text(encoding="utf-8")
    )
    assert cj["phase"] == "stopped_incompatible"
    final_backup = Path(cj["backup_dir"])
    online_backup = Path(cj["online_backup_dir"])
    assert final_backup.is_dir()
    assert online_backup.is_dir()

    pristine = tmp_path / "pristine-final-copy"
    shutil.copytree(final_backup, pristine)

    def reset_final_backup() -> None:
        shutil.rmtree(final_backup)
        shutil.copytree(pristine, final_backup)

    online_refused = subprocess.run(
        ["/bin/bash", upgrade, "--restore-backup", str(online_backup)],
        cwd=checkout,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert online_refused.returncode == 64, online_refused.stdout + online_refused.stderr
    assert "online" in online_refused.stderr.lower()

    (final_backup / "latest.json").unlink()
    missing_latest = subprocess.run(
        ["/bin/bash", upgrade, "--restore-backup", str(final_backup)],
        cwd=checkout,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert missing_latest.returncode == 64, missing_latest.stdout + missing_latest.stderr
    reset_final_backup()

    (final_backup / secondary_rel).write_bytes(b"not a sqlite database at all")
    corrupt_sec = subprocess.run(
        ["/bin/bash", upgrade, "--restore-backup", str(final_backup)],
        cwd=checkout,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert corrupt_sec.returncode == 64, corrupt_sec.stdout + corrupt_sec.stderr
    reset_final_backup()

    with closing(sqlite3.connect(final_backup / "trading_max.db")) as conn:
        conn.execute("DELETE FROM r3_ledger WHERE id = 2")
        conn.commit()
    for suf in ("-wal", "-shm", "-journal"):
        (final_backup / f"trading_max.db{suf}").unlink(missing_ok=True)
    row_loss = subprocess.run(
        ["/bin/bash", upgrade, "--restore-backup", str(final_backup)],
        cwd=checkout,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert row_loss.returncode == 64, row_loss.stdout + row_loss.stderr
    reset_final_backup()

    pristine_online = tmp_path / "pristine-online-copy"
    shutil.copytree(online_backup, pristine_online)
    try:
        (online_backup / secondary_rel).write_bytes(b"corrupt-online-secondary")
        bad_online = subprocess.run(
            ["/bin/bash", upgrade, "--restore-backup", str(online_backup), "--allow-online-backup"],
            cwd=checkout,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        assert bad_online.returncode == 64, bad_online.stdout + bad_online.stderr
    finally:
        shutil.rmtree(online_backup)
        shutil.copytree(pristine_online, online_backup)

    ok_restore = subprocess.run(
        ["/bin/bash", upgrade, "--restore-backup", str(final_backup)],
        cwd=checkout,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=45,
    )
    assert ok_restore.returncode == 0, ok_restore.stdout + ok_restore.stderr
    with closing(sqlite3.connect(state_root / "trading_max.db")) as conn:
        rows = conn.execute("SELECT id, note FROM r3_ledger ORDER BY id").fetchall()
        assert rows == [(1, "committed-row-1"), (2, "committed-row-2")]

    tag_bad2 = _make_incompatible_migration_tag(checkout, "1.97.47", fail_start=True)
    res2 = subprocess.run(
        ["/bin/bash", upgrade, "--trust-local-tag", tag_bad2],
        cwd=checkout,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert res2.returncode != 0
    cj2 = json.loads(
        (checkout / ".git/trading-max-upgrade-journal.json").read_text(encoding="utf-8")
    )
    online_2 = Path(cj2["online_backup_dir"])
    ok_online = subprocess.run(
        ["/bin/bash", upgrade, "--restore-backup", str(online_2), "--allow-online-backup"],
        cwd=checkout,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=45,
    )
    assert ok_online.returncode == 0, ok_online.stdout + ok_online.stderr


def test_r3_p2_5_installer_and_start_hold_upgrade_lock_through_writes(
    upgrade_env: dict,
) -> None:
    """R3 P2-5: reverse-order race where installer or start.sh passes checks first must block upgrade.sh."""
    checkout = upgrade_env["checkout"]
    state_root = upgrade_env["state_root"]
    home = upgrade_env["home"]
    tmp_path = upgrade_env["tmp_path"]
    env = upgrade_env["env"]
    upgrade = str(checkout / "deploy/local/upgrade.sh")

    mock_dir = home / ".mock-launchd"
    mock_dir.mkdir(parents=True, exist_ok=True)
    pause_label = mock_dir / "PAUSE_BOOTOUT_LABEL"
    paused_flag = mock_dir / "BOOTOUT_PAUSED"
    pause_label.write_text("com.engram.trading-max.local.api\n", encoding="utf-8")
    p_inst = subprocess.Popen(
        [
            sys.executable,
            str(checkout / "deploy/local/install-macos-service.py"),
            "install",
            "--app-root",
            str(checkout),
            "--state-root",
            str(state_root),
        ],
        cwd=checkout,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 15.0
        while not paused_flag.exists():
            if p_inst.poll() is not None:
                pytest.fail(f"installer exited early: {p_inst.communicate()}")
            if time.monotonic() > deadline:
                pytest.fail("installer never reached launchctl bootout pause")
            time.sleep(0.03)

        blocked_up = subprocess.run(
            ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.17"],
            cwd=checkout,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=20,
        )
        assert blocked_up.returncode == 65, blocked_up.stdout + blocked_up.stderr
        assert "already in progress" in blocked_up.stderr
    finally:
        pause_label.unlink(missing_ok=True)
        paused_flag.unlink(missing_ok=True)
        out, err = p_inst.communicate(timeout=20)
        assert p_inst.returncode == 0, out + err

    subprocess.run(
        [
            sys.executable,
            str(checkout / "deploy/local/install-macos-service.py"),
            "uninstall",
        ],
        cwd=checkout,
        env=env,
        check=True,
        timeout=20,
    )

    npm_path = upgrade_env["bin_dir"] / "npm"
    orig_npm = npm_path.read_text(encoding="utf-8")
    pause_build = tmp_path / "r3-start-pause-build.txt"
    build_paused = tmp_path / "r3-start-build-paused.txt"
    npm_path.write_text(
        orig_npm.replace(
            "if 'build' in args:",
            "if 'build' in args:\n"
            f"    if __import__('pathlib').Path({str(pause_build)!r}).exists():\n"
            f"        __import__('pathlib').Path({str(build_paused)!r}).write_text('1', encoding='utf-8')\n"
            "        import time as _t\n"
            "        for _ in range(300):\n"
            f"            if not __import__('pathlib').Path({str(pause_build)!r}).exists():\n"
            "                break\n"
            "            _t.sleep(0.05)",
        ),
        encoding="utf-8",
    )
    shutil.rmtree(checkout / "apps/web/.next", ignore_errors=True)
    pause_build.write_text("1\n", encoding="utf-8")
    p_start = subprocess.Popen(
        ["/bin/bash", str(checkout / "deploy/local/start.sh")],
        cwd=checkout,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        deadline = time.monotonic() + 15.0
        while not build_paused.exists():
            if p_start.poll() is not None:
                pytest.fail(f"start.sh exited early: {p_start.communicate()}")
            if time.monotonic() > deadline:
                pytest.fail("start.sh never paused inside npm build")
            time.sleep(0.03)

        blocked_up2 = subprocess.run(
            ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.17"],
            cwd=checkout,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=20,
        )
        assert blocked_up2.returncode == 65, blocked_up2.stdout + blocked_up2.stderr
        assert "already in progress" in blocked_up2.stderr
    finally:
        pause_build.unlink(missing_ok=True)
        build_paused.unlink(missing_ok=True)
        npm_path.write_text(orig_npm, encoding="utf-8")
        if p_start.poll() is None:
            _stop_pid_tree(p_start.pid)
        with suppress(Exception):
            p_start.communicate(timeout=10)


@MACOS_SERVICE_MODE
def test_r3_p2_6_completed_journal_persisted_before_deleting_fallback_evidence(
    upgrade_env: dict,
) -> None:
    """R3 P2-6: failing to persist 'completed' journal must keep fallback runtime, plists, and fingerprint intact."""
    checkout = upgrade_env["checkout"]
    state_root = upgrade_env["state_root"]
    tmp_path = upgrade_env["tmp_path"]
    env = upgrade_env["env"]
    upgrade = str(checkout / "deploy/local/upgrade.sh")

    site_dir = tmp_path / "journal-fail-site"
    site_dir.mkdir()
    (site_dir / "sitecustomize.py").write_text(
        "import json, os\n"
        "from pathlib import Path\n"
        "_real_replace = os.replace\n"
        "def _hooked_replace(src, dst, *args, **kwargs):\n"
        "    target_name = os.environ.get('R3_FAIL_COMPLETED_TARGET', '')\n"
        "    if target_name and Path(str(dst)).name == target_name:\n"
        "        try:\n"
        "            payload = json.loads(Path(str(src)).read_text(encoding='utf-8'))\n"
        "        except Exception:\n"
        "            payload = {}\n"
        "        if payload.get('phase') == 'completed':\n"
        "            raise OSError('injected failure persisting completed journal')\n"
        "    return _real_replace(src, dst, *args, **kwargs)\n"
        "os.replace = _hooked_replace\n",
        encoding="utf-8",
    )

    subprocess.run(
        [
            sys.executable,
            str(checkout / "deploy/local/install-macos-service.py"),
            "install",
            "--app-root",
            str(checkout),
            "--state-root",
            str(state_root),
        ],
        cwd=checkout,
        env=env,
        check=True,
        timeout=30,
    )
    _wait_ready(upgrade_env["api_port"], upgrade_env["web_port"])

    res = subprocess.run(
        ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.17"],
        cwd=checkout,
        env={
            **_prepend_pythonpath(env, site_dir),
            "R3_FAIL_COMPLETED_TARGET": "trading-max-upgrade-journal.json",
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=90,
    )
    assert res.returncode != 0, res.stdout + res.stderr
    cj = json.loads(
        (checkout / ".git/trading-max-upgrade-journal.json").read_text(encoding="utf-8")
    )
    assert cj["phase"] == "verifying"
    fp_file = Path(cj["quiescent_fingerprint_file"])
    saved_rt = Path(cj["saved_runtime_dir"])
    saved_plists = Path(cj["saved_plists_dir"])
    assert fp_file.is_file(), "quiescent fingerprint was deleted before completed journal persisted"
    assert saved_rt.is_dir(), "saved runtime dir was deleted before completed journal persisted"
    assert saved_plists.is_dir(), "saved plists dir was deleted before completed journal persisted"

    rec1 = subprocess.run(
        ["/bin/bash", upgrade, "--recover"],
        cwd=checkout,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert "missing pre-migration quiescent fingerprint" not in rec1.stderr
    assert rec1.returncode == 0, rec1.stdout + rec1.stderr
    assert not fp_file.exists()
    assert not saved_rt.exists()
    assert not saved_plists.exists()

    res2 = subprocess.run(
        ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.17"],
        cwd=checkout,
        env={
            **_prepend_pythonpath(env, site_dir),
            "R3_FAIL_COMPLETED_TARGET": "upgrade-journal.json",
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=90,
    )
    assert res2.returncode != 0, res2.stdout + res2.stderr
    cj2 = json.loads(
        (checkout / ".git/trading-max-upgrade-journal.json").read_text(encoding="utf-8")
    )
    sj2 = json.loads((state_root / "runtime/upgrade-journal.json").read_text(encoding="utf-8"))
    assert cj2["phase"] == "completed"
    assert sj2["phase"] == "verifying"
    fp2 = Path(cj2["quiescent_fingerprint_file"])
    rt2 = Path(cj2["saved_runtime_dir"])
    pl2 = Path(cj2["saved_plists_dir"])
    assert fp2.is_file(), (
        "quiescent fingerprint was deleted before both journals persisted completed"
    )
    assert rt2.is_dir(), "saved runtime was deleted before both journals persisted completed"
    assert pl2.is_dir(), "saved plists were deleted before both journals persisted completed"

    env_no_sr = {k: v for k, v in env.items() if k != "TRADING_MAX_STATE_ROOT"}
    rec2 = subprocess.run(
        ["/bin/bash", upgrade, "--recover"],
        cwd=checkout,
        env=env_no_sr,
        capture_output=True,
        text=True,
        check=False,
        timeout=45,
    )
    assert rec2.returncode == 0, rec2.stdout + rec2.stderr
    assert (checkout / "VERSION").read_text(encoding="utf-8").strip() == "1.97.17"
    assert (
        json.loads((state_root / "runtime/upgrade-journal.json").read_text(encoding="utf-8"))[
            "phase"
        ]
        == "completed"
    )
    assert not fp2.exists()
    assert not rt2.exists()
    assert not pl2.exists()

    fp2.write_text("{}\n", encoding="utf-8")
    rec3 = subprocess.run(
        ["/bin/bash", upgrade, "--recover"],
        cwd=checkout,
        env=env_no_sr,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert rec3.returncode == 0, rec3.stdout + rec3.stderr
    assert not fp2.exists()


def test_r3_p2_8_streaming_table_and_file_hashing_bounded_memory(
    upgrade_env: dict,
) -> None:
    """R3 P2-8: backup, compatibility check, and restore hashing must stream in bounded memory."""
    checkout = upgrade_env["checkout"]
    state_root = upgrade_env["state_root"]
    tmp_path = upgrade_env["tmp_path"]
    env = upgrade_env["env"]
    upgrade = str(checkout / "deploy/local/upgrade.sh")

    chunk_64k = b"A" * 65536
    chunk_32k = b"B" * 32768
    with closing(sqlite3.connect(state_root / "trading_max.db")) as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS r3_big_blobs (id INTEGER PRIMARY KEY, payload BLOB)"
        )
        conn.executemany(
            "INSERT INTO r3_big_blobs (id, payload) VALUES (?, ?)",
            [(i, chunk_64k) for i in range(280)],
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS r3_without_rowid "
            "(k1 TEXT NOT NULL, k2 INTEGER NOT NULL, payload BLOB, PRIMARY KEY (k1, k2)) WITHOUT ROWID"
        )
        conn.executemany(
            "INSERT INTO r3_without_rowid (k1, k2, payload) VALUES (?, ?, ?)",
            [(f"key-{i:04d}", i, chunk_32k) for i in range(100)],
        )
        conn.commit()

    big_file = state_root / "runtime" / "large-synthetic-payload.bin"
    big_file.parent.mkdir(parents=True, exist_ok=True)
    with big_file.open("wb") as fh:
        block = b"Z" * (1024 * 1024)
        for _ in range(24):
            fh.write(block)

    mem_log = tmp_path / "tracemalloc-peaks.jsonl"
    site_dir = tmp_path / "tracemalloc-site"
    site_dir.mkdir()
    (site_dir / "sitecustomize.py").write_text(
        "import atexit, json, os, sys, tracemalloc\n"
        "from pathlib import Path\n"
        "_log_path = os.environ.get('R3_TRACEMALLOC_LOG', '')\n"
        "if _log_path:\n"
        "    tracemalloc.start(1)\n"
        "    def _dump():\n"
        "        cur, peak = tracemalloc.get_traced_memory()\n"
        "        rec = {'argv0': sys.argv[0] if sys.argv else '', 'peak': peak, 'cur': cur}\n"
        "        with Path(_log_path).open('a', encoding='utf-8') as f:\n"
        "            f.write(json.dumps(rec) + '\\n')\n"
        "    atexit.register(_dump)\n",
        encoding="utf-8",
    )

    tag_bad = _make_incompatible_migration_tag(checkout, "1.97.45", fail_start=True)
    mem_env = {**_prepend_pythonpath(env, site_dir), "R3_TRACEMALLOC_LOG": str(mem_log)}
    res = subprocess.run(
        ["/bin/bash", upgrade, "--trust-local-tag", tag_bad],
        cwd=checkout,
        env=mem_env,
        capture_output=True,
        text=True,
        check=False,
        timeout=90,
    )
    assert res.returncode != 0
    cj = json.loads(
        (checkout / ".git/trading-max-upgrade-journal.json").read_text(encoding="utf-8")
    )
    assert cj["phase"] == "stopped_incompatible"
    backup_dir = cj["backup_dir"]

    restore_res = subprocess.run(
        ["/bin/bash", upgrade, "--restore-backup", backup_dir],
        cwd=checkout,
        env=mem_env,
        capture_output=True,
        text=True,
        check=False,
        timeout=90,
    )
    assert restore_res.returncode == 0, restore_res.stdout + restore_res.stderr

    baseline_probe = subprocess.run(
        [
            str(checkout / ".venv/bin/python"),
            "-c",
            "import tracemalloc; tracemalloc.start(1); "
            "from trading_max.domain import SnapshotManifest; "
            "from trading_max.infrastructure import ContentAddressedArtifactStore, compressed_json; "
            "print(tracemalloc.get_traced_memory()[1])",
        ],
        cwd=checkout,
        env=env,
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    import_baseline_mib = int(baseline_probe.stdout.strip()) / (1024 * 1024)

    peaks = [
        json.loads(line)["peak"]
        for line in mem_log.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert peaks, "expected tracemalloc peaks to be recorded"
    max_peak_mib = max(peaks) / (1024 * 1024)
    delta_mib = max_peak_mib - import_baseline_mib
    assert delta_mib < 10.0, (
        f"streaming hashing memory overhead too high: peak={max_peak_mib:.2f} MiB, "
        f"import_baseline={import_baseline_mib:.2f} MiB, delta={delta_mib:.2f} MiB"
    )

    upgrade_text = Path(upgrade).read_text(encoding="utf-8")
    start_idx = upgrade_text.index("_write_fingerprint_lib() {\n")
    body_start = upgrade_text.index("<<'PY'\n", start_idx) + len("<<'PY'\n")
    body_end = upgrade_text.index("\nPY\n", body_start)
    fp_lib_dir = tmp_path / "standalone-fp-lib"
    fp_lib_dir.mkdir()
    (fp_lib_dir / "tm_fp_lib.py").write_text(
        upgrade_text[body_start:body_end] + "\n", encoding="utf-8"
    )
    fp_probe = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys, tracemalloc; from pathlib import Path; "
            "sys.path.insert(0, sys.argv[1]); import tm_fp_lib; "
            "tracemalloc.start(1); "
            "tm_fp_lib.compute_backup_fingerprint(Path(sys.argv[2])); "
            "print(tracemalloc.get_traced_memory()[1])",
            str(fp_lib_dir),
            str(backup_dir),
        ],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    standalone_peak_mib = int(fp_probe.stdout.strip()) / (1024 * 1024)
    assert standalone_peak_mib < 4.0, (
        f"standalone compute_backup_fingerprint peaked at {standalone_peak_mib:.2f} MiB"
    )

    tag_bad2 = _make_incompatible_migration_tag(checkout, "1.97.46", fail_start=True)
    res2 = subprocess.run(
        ["/bin/bash", upgrade, "--trust-local-tag", tag_bad2],
        cwd=checkout,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=90,
    )
    assert res2.returncode != 0
    cj2 = json.loads(
        (checkout / ".git/trading-max-upgrade-journal.json").read_text(encoding="utf-8")
    )
    bak2 = Path(cj2["backup_dir"])
    with closing(sqlite3.connect(bak2 / "trading_max.db")) as conn:
        conn.execute(
            "UPDATE r3_without_rowid SET payload = ? WHERE k1 = 'key-0050' AND k2 = 50",
            (b"X" * 32768,),
        )
        conn.commit()
    for suf in ("-wal", "-shm", "-journal"):
        (bak2 / f"trading_max.db{suf}").unlink(missing_ok=True)
    mut_res = subprocess.run(
        ["/bin/bash", upgrade, "--restore-backup", str(bak2)],
        cwd=checkout,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=45,
    )
    assert mut_res.returncode == 64, mut_res.stdout + mut_res.stderr


def test_r4_p1_1_terminal_and_standalone_restore_require_allow_online_backup_and_manifest(
    upgrade_env: dict,
) -> None:
    """R4 P1-1: after upgrade finishes (or with no journal), online backup requires --allow-online-backup and manifest is required."""
    checkout = upgrade_env["checkout"]
    state_root = upgrade_env["state_root"]
    env = upgrade_env["env"]
    upgrade = str(checkout / "deploy/local/upgrade.sh")
    cj_path = checkout / ".git/trading-max-upgrade-journal.json"
    sj_path = state_root / "runtime/upgrade-journal.json"

    with closing(sqlite3.connect(state_root / "trading_max.db")) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS r4_receipts (id INTEGER PRIMARY KEY, note TEXT)")
        conn.execute("INSERT INTO r4_receipts (id, note) VALUES (1, 'receipt-1')")
        conn.commit()

    up_res = subprocess.run(
        ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.17"],
        cwd=checkout,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=90,
    )
    assert up_res.returncode == 0, up_res.stdout + up_res.stderr
    cj_done = json.loads(cj_path.read_text(encoding="utf-8"))
    sj_done = json.loads(sj_path.read_text(encoding="utf-8"))
    assert cj_done["phase"] == "completed"
    assert sj_done["phase"] == "completed"

    online_backup = Path(cj_done["online_backup_dir"])
    final_backup = Path(cj_done["backup_dir"])
    online_manifest = online_backup.parent / f".{online_backup.name}.manifest.json"
    assert online_backup.is_dir() and final_backup.is_dir()
    assert json.loads(online_manifest.read_text(encoding="utf-8"))["backup_kind"] == "online"

    with closing(sqlite3.connect(state_root / "trading_max.db")) as conn:
        conn.execute("INSERT INTO r4_receipts (id, note) VALUES (2, 'receipt-2')")
        conn.commit()

    def read_receipts() -> list[tuple[int, str]]:
        with closing(sqlite3.connect(state_root / "trading_max.db")) as conn:
            return conn.execute("SELECT id, note FROM r4_receipts ORDER BY id").fetchall()

    def before_restore_dirs() -> list[Path]:
        return sorted(state_root.parent.glob(f"{state_root.name}.before-restore-*"))

    assert read_receipts() == [(1, "receipt-1"), (2, "receipt-2")]
    assert before_restore_dirs() == []

    orig_cj = cj_path.read_text(encoding="utf-8")
    orig_sj = sj_path.read_text(encoding="utf-8")
    for term_phase in ("completed", "rolled_back", "restored"):
        if term_phase != "completed":
            c_doc = json.loads(orig_cj)
            s_doc = json.loads(orig_sj)
            c_doc["phase"] = term_phase
            s_doc["phase"] = term_phase
            cj_path.write_text(json.dumps(c_doc), encoding="utf-8")
            sj_path.write_text(json.dumps(s_doc), encoding="utf-8")
        refused = subprocess.run(
            ["/bin/bash", upgrade, "--restore-backup", str(online_backup)],
            cwd=checkout,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        assert refused.returncode == 64, (
            f"phase={term_phase} should refuse online backup: {refused.stdout}{refused.stderr}"
        )
        assert "online" in refused.stderr.lower()
        assert read_receipts() == [(1, "receipt-1"), (2, "receipt-2")]
        assert before_restore_dirs() == []
        assert json.loads(cj_path.read_text(encoding="utf-8"))["phase"] == term_phase
        assert json.loads(sj_path.read_text(encoding="utf-8"))["phase"] == term_phase

    cj_path.write_text(orig_cj, encoding="utf-8")
    sj_path.write_text(orig_sj, encoding="utf-8")
    orig_online_manifest = online_manifest.read_bytes()
    try:
        forged = json.loads(orig_online_manifest.decode("utf-8"))
        forged["backup_kind"] = "upgrade"
        online_manifest.write_text(json.dumps(forged), encoding="utf-8")
        forged_res = subprocess.run(
            ["/bin/bash", upgrade, "--restore-backup", str(online_backup)],
            cwd=checkout,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        assert forged_res.returncode == 64, forged_res.stdout + forged_res.stderr
        assert read_receipts() == [(1, "receipt-1"), (2, "receipt-2")]
        assert before_restore_dirs() == []
    finally:
        online_manifest.write_bytes(orig_online_manifest)

    cj_path.unlink()
    sj_path.unlink()

    standalone_online_refused = subprocess.run(
        ["/bin/bash", upgrade, "--restore-backup", str(online_backup)],
        cwd=checkout,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert standalone_online_refused.returncode == 64, (
        standalone_online_refused.stdout + standalone_online_refused.stderr
    )
    assert "online" in standalone_online_refused.stderr.lower()
    assert read_receipts() == [(1, "receipt-1"), (2, "receipt-2")]
    assert before_restore_dirs() == []

    renamed_online = online_backup.parent / "custom-named-snapshot"
    renamed_manifest = online_backup.parent / ".custom-named-snapshot.manifest.json"
    shutil.copytree(online_backup, renamed_online)
    shutil.copy2(online_manifest, renamed_manifest)
    try:
        renamed_refused = subprocess.run(
            ["/bin/bash", upgrade, "--restore-backup", str(renamed_online)],
            cwd=checkout,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        assert renamed_refused.returncode == 64, renamed_refused.stdout + renamed_refused.stderr
        assert "online" in renamed_refused.stderr.lower()
        assert read_receipts() == [(1, "receipt-1"), (2, "receipt-2")]
        assert before_restore_dirs() == []
    finally:
        shutil.rmtree(renamed_online, ignore_errors=True)
        renamed_manifest.unlink(missing_ok=True)

    no_manifest_bak = final_backup.parent / "upgrade-missing-manifest"
    shutil.copytree(final_backup, no_manifest_bak)
    try:
        no_man_res = subprocess.run(
            ["/bin/bash", upgrade, "--restore-backup", str(no_manifest_bak)],
            cwd=checkout,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        assert no_man_res.returncode == 64, no_man_res.stdout + no_man_res.stderr
        assert "manifest" in no_man_res.stderr.lower()
        assert read_receipts() == [(1, "receipt-1"), (2, "receipt-2")]
        assert before_restore_dirs() == []
    finally:
        shutil.rmtree(no_manifest_bak, ignore_errors=True)

    explicit_ok = subprocess.run(
        ["/bin/bash", upgrade, "--restore-backup", str(online_backup), "--allow-online-backup"],
        cwd=checkout,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=45,
    )
    assert explicit_ok.returncode == 0, explicit_ok.stdout + explicit_ok.stderr
    assert read_receipts() == [(1, "receipt-1")]
    saved_dirs = before_restore_dirs()
    assert len(saved_dirs) == 1
    with closing(sqlite3.connect(saved_dirs[0] / "trading_max.db")) as conn:
        assert conn.execute("SELECT id, note FROM r4_receipts ORDER BY id").fetchall() == [
            (1, "receipt-1"),
            (2, "receipt-2"),
        ]

    with closing(sqlite3.connect(state_root / "trading_max.db")) as conn:
        conn.execute("INSERT INTO r4_receipts (id, note) VALUES (3, 'receipt-3')")
        conn.commit()
    final_ok = subprocess.run(
        ["/bin/bash", upgrade, "--restore-backup", str(final_backup)],
        cwd=checkout,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=45,
    )
    assert final_ok.returncode == 0, final_ok.stdout + final_ok.stderr
    assert read_receipts() == [(1, "receipt-1")]


@MACOS_SERVICE_MODE
def test_r4_p1_2_restore_runbook_uninstall_leaves_other_checkout_service_untouched(
    upgrade_env: dict, research_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R4 P1-2: following the README restore runbook from checkout A must leave checkout B's LaunchAgent untouched."""
    checkout_a = upgrade_env["checkout"]
    state_a = upgrade_env["state_root"]
    home = upgrade_env["home"]
    tmp_path = upgrade_env["tmp_path"]
    env = upgrade_env["env"]
    agents_dir = home / "Library/LaunchAgents"
    calls_log = home / ".mock-launchd/calls.log"
    installer_a = str(checkout_a / "deploy/local/install-macos-service.py")

    up_res = subprocess.run(
        ["/bin/bash", str(checkout_a / "deploy/local/upgrade.sh"), "--trust-local-tag", "v1.97.17"],
        cwd=checkout_a,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=90,
    )
    assert up_res.returncode == 0, up_res.stdout + up_res.stderr
    backup_a = json.loads(
        (checkout_a / ".git/trading-max-upgrade-journal.json").read_text(encoding="utf-8")
    )["backup_dir"]

    b_parent = tmp_path / "r4-checkout-b-host"
    b_parent.mkdir()
    checkout_b = _create_synthetic_checkout(b_parent)
    state_b = tmp_path / "r4-state-b"
    api_b, web_b = _free_ports(2)
    _seed_broker_preview_state(state_b, research_root, monkeypatch, api_port=api_b, web_port=web_b)

    agents_dir.mkdir(parents=True, exist_ok=True)
    worker_plist = agents_dir / "com.engram.trading-max.local.worker.plist"
    worker_script_b = checkout_b / "deploy/local/run-worker.sh"
    worker_script_b.write_text("#!/usr/bin/env bash\nexec /bin/sleep 60\n", encoding="utf-8")
    worker_script_b.chmod(0o755)
    plist_payload = {
        "Label": "com.engram.trading-max.local.worker",
        "ProgramArguments": [str(worker_script_b)],
        "EnvironmentVariables": {
            "TRADING_MAX_STATE_ROOT": str(state_b),
            "PATH": env["PATH"],
        },
        "WorkingDirectory": str(checkout_b),
        "StandardOutPath": str(tmp_path / "b-worker.out.log"),
        "StandardErrorPath": str(tmp_path / "b-worker.err.log"),
        "RunAtLoad": True,
    }
    with worker_plist.open("wb") as fh:
        plistlib.dump(plist_payload, fh, sort_keys=True)
    worker_plist.chmod(0o600)
    b_plist_bytes = worker_plist.read_bytes()

    uid = str(os.getuid())
    subprocess.run(
        [env["TRADING_MAX_LAUNCHCTL"], "bootstrap", f"gui/{uid}", str(worker_plist)],
        env=env,
        check=True,
        timeout=15,
    )
    b_record = json.loads(
        (home / ".mock-launchd/com.engram.trading-max.local.worker.json").read_text(
            encoding="utf-8"
        )
    )
    b_pid = int(b_record["pid"])
    assert _pid_running(b_pid)

    try:
        for extra_args in ([], ["--state-root", str(state_a)]):
            before_lines = (
                calls_log.read_text(encoding="utf-8").splitlines() if calls_log.is_file() else []
            )
            un_res = subprocess.run(
                [sys.executable, installer_a, "uninstall", *extra_args],
                cwd=checkout_a,
                env=env,
                capture_output=True,
                text=True,
                check=False,
                timeout=20,
            )
            assert un_res.returncode != 0, (
                f"uninstall {extra_args} must refuse checkout B service: {un_res.stdout}{un_res.stderr}"
            )
            assert "another checkout" in un_res.stderr.lower()
            after_lines = (
                calls_log.read_text(encoding="utf-8").splitlines() if calls_log.is_file() else []
            )
            new_calls = after_lines[len(before_lines) :]
            assert not any("bootout" in line for line in new_calls), new_calls
            assert worker_plist.is_file()
            assert worker_plist.read_bytes() == b_plist_bytes
            assert _pid_running(b_pid)

        rest_res = subprocess.run(
            [
                "/bin/bash",
                str(checkout_a / "deploy/local/upgrade.sh"),
                "--state-root",
                str(state_a),
                "--restore-backup",
                backup_a,
            ],
            cwd=checkout_a,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=20,
        )
        assert rest_res.returncode == 65, rest_res.stdout + rest_res.stderr
        assert worker_plist.read_bytes() == b_plist_bytes
        assert _pid_running(b_pid)

        env_b = {**env, "TRADING_MAX_STATE_ROOT": str(state_b)}
        ok_b = subprocess.run(
            [
                sys.executable,
                str(checkout_b / "deploy/local/install-macos-service.py"),
                "uninstall",
                "--state-root",
                str(state_b),
            ],
            cwd=checkout_b,
            env=env_b,
            capture_output=True,
            text=True,
            check=False,
            timeout=20,
        )
        assert ok_b.returncode == 0, ok_b.stdout + ok_b.stderr
        assert not worker_plist.exists()
        assert not _pid_running(b_pid)
    finally:
        if _pid_running(b_pid):
            _stop_pid_tree(b_pid)
        worker_plist.unlink(missing_ok=True)


def test_r4_p2_2_linux_foreground_upgrade_never_calls_launchctl(upgrade_env: dict) -> None:
    """R4 P2-2: foreground upgrade/recover/restore on Linux must not invoke launchctl while keeping process/port checks."""
    checkout = upgrade_env["checkout"]
    state_root = upgrade_env["state_root"]
    home = upgrade_env["home"]
    tmp_path = upgrade_env["tmp_path"]
    env = upgrade_env["env"]
    upgrade = str(checkout / "deploy/local/upgrade.sh")

    linux_bin = tmp_path / "linux-shims"
    linux_bin.mkdir()
    _write_executable(
        linux_bin / "uname",
        '#!/bin/sh\nif [ "$1" = "-s" ]; then\n  printf "Linux\\n"\n  exit 0\nfi\nexec /usr/bin/uname "$@"\n',
    )
    launchctl_marker = tmp_path / "launchctl-invoked.log"
    trap_launchctl = _write_executable(
        linux_bin / "trap-launchctl",
        f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{launchctl_marker}"\nexit 99\n',
    )

    linux_env_missing = {
        **env,
        "PATH": f"{linux_bin}:{env['PATH']}",
        "TRADING_MAX_LAUNCHCTL": str(tmp_path / "nonexistent/launchctl"),
    }
    res1 = subprocess.run(
        ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.17"],
        cwd=checkout,
        env=linux_env_missing,
        capture_output=True,
        text=True,
        check=False,
        timeout=90,
    )
    assert res1.returncode == 0, res1.stdout + res1.stderr
    assert "FileNotFoundError" not in res1.stderr
    assert (checkout / "VERSION").read_text(encoding="utf-8").strip() == "1.97.17"

    agents_dir = home / "Library/LaunchAgents"
    agents_dir.mkdir(parents=True, exist_ok=True)
    dummy_plist = agents_dir / "com.engram.trading-max.local.api.plist"
    dummy_plist.write_text("not-used-on-linux", encoding="utf-8")

    linux_env_trap = {
        **env,
        "PATH": f"{linux_bin}:{env['PATH']}",
        "TRADING_MAX_LAUNCHCTL": str(trap_launchctl),
    }
    rec_res = subprocess.run(
        ["/bin/bash", upgrade, "--recover"],
        cwd=checkout,
        env=linux_env_trap,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert rec_res.returncode == 0, rec_res.stdout + rec_res.stderr

    backup_dir = json.loads(
        (checkout / ".git/trading-max-upgrade-journal.json").read_text(encoding="utf-8")
    )["backup_dir"]
    rest_res = subprocess.run(
        ["/bin/bash", upgrade, "--restore-backup", backup_dir],
        cwd=checkout,
        env=linux_env_trap,
        capture_output=True,
        text=True,
        check=False,
        timeout=45,
    )
    assert rest_res.returncode == 0, rest_res.stdout + rest_res.stderr
    assert not launchctl_marker.exists(), launchctl_marker.read_text(encoding="utf-8")

    blocker = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import socket, sys, time; "
            "s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1); "
            "s.bind(('127.0.0.1', int(sys.argv[1]))); s.listen(1); "
            "print('READY', flush=True); time.sleep(30)",
            str(upgrade_env["api_port"]),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert blocker.stdout is not None
        assert blocker.stdout.readline().strip() == "READY"
        conflict_res = subprocess.run(
            ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.18"],
            cwd=checkout,
            env=linux_env_trap,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        assert conflict_res.returncode == 65, conflict_res.stdout + conflict_res.stderr
        assert "port conflict" in conflict_res.stderr.lower()
    finally:
        blocker.terminate()
        blocker.communicate(timeout=5)

    cj_path = checkout / ".git/trading-max-upgrade-journal.json"
    sj_path = state_root / "runtime/upgrade-journal.json"
    head_sha = _git("rev-parse", "HEAD", cwd=checkout)
    svc_journal = {
        "transaction_id": "linux-svc-probe",
        "phase": "building",
        "mode": "service",
        "app_root": str(checkout.resolve()),
        "state_root": str(state_root.resolve()),
        "previous_commit": head_sha,
        "target_commit": head_sha,
    }
    cj_path.write_text(json.dumps(svc_journal), encoding="utf-8")
    sj_path.write_text(json.dumps(svc_journal), encoding="utf-8")
    svc_res = subprocess.run(
        ["/bin/bash", upgrade, "--recover"],
        cwd=checkout,
        env=linux_env_trap,
        capture_output=True,
        text=True,
        check=False,
        timeout=20,
    )
    assert svc_res.returncode == 65, svc_res.stdout + svc_res.stderr
    assert "macos" in svc_res.stderr.lower()
    assert not launchctl_marker.exists(), launchctl_marker.read_text(encoding="utf-8")


def _create_hub_layout_tags(checkout: Path, bin_dir: Path, env: dict[str, str]) -> dict[str, str]:
    """Add synthetic hub/ layout release tags using git mv and -m trading_max_api entry points."""
    orig_head = _git("rev-parse", "HEAD", cwd=checkout)
    branch_probe = subprocess.run(
        [GIT, *_ISOLATED_GIT_CONFIG_ARGS, "symbolic-ref", "--quiet", "--short", "HEAD"],
        cwd=checkout,
        env=_isolated_git_env(),
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    orig_branch = branch_probe.stdout.strip() if branch_probe.returncode == 0 else ""
    shutil.rmtree(
        checkout / "backend/src/trading_max/synthesis/_pi/node_modules", ignore_errors=True
    )

    _git("checkout", "--detach", "refs/tags/v1.97.17", cwd=checkout)
    (checkout / "hub").mkdir(exist_ok=True)
    _git("mv", "backend", "hub/backend", cwd=checkout)
    _git("mv", "services/api", "hub/api", cwd=checkout)
    if (checkout / "services/__init__.py").is_file():
        _git("rm", "-f", "services/__init__.py", cwd=checkout)

    _rewrite_api_uvicorn_and_imports(checkout / "hub/api/trading_max_api", legacy=False)
    for api_py in (checkout / "hub/api/trading_max_api").rglob("*.py"):
        text = api_py.read_text(encoding="utf-8")
        updated = text.replace(
            'parents[3] / "backend" / "migrations"',
            'parents[3] / "hub" / "backend" / "migrations"',
        )
        if updated != text:
            api_py.write_text(updated, encoding="utf-8")

    cli_py = checkout / "hub/backend/src/trading_max/cli.py"
    cli_text = cli_py.read_text(encoding="utf-8")
    cli_updated = cli_text.replace(
        'app_root / "backend" / "migrations"',
        'app_root / "hub" / "backend" / "migrations"',
    )
    if cli_updated != cli_text:
        cli_py.write_text(cli_updated, encoding="utf-8")
    _rewrite_onboarding_api_module(checkout / "hub/backend/src", legacy=False)

    _rewrite_api_entrypoint_scripts(checkout, legacy=False)
    _rewrite_package_json_api_scripts(checkout, legacy=False)
    _rewrite_package_json_oauth_prefix(checkout, legacy=False)

    (checkout / "pyproject.toml").write_text(
        _render_synthetic_root_pyproject(
            version="1.97.22",
            members=("hub/backend", "hub/api"),
            packaged_api=True,
        ),
        encoding="utf-8",
    )
    _write_synthetic_api_pyproject(checkout / "hub/api/pyproject.toml", version="1.97.22")

    gitignore = checkout / ".gitignore"
    gi_text = gitignore.read_text(encoding="utf-8")
    if "!hub/backend/src/trading_max/reference/data/" not in gi_text:
        gitignore.write_text(
            gi_text.rstrip()
            + "\n!hub/backend/src/trading_max/reference/data/\n"
            + "!hub/backend/src/trading_max/reference/data/*.json\n",
            encoding="utf-8",
        )

    (checkout / "VERSION").write_text("1.97.22\n", encoding="utf-8")
    _set_package_version(checkout, "1.97.22")
    _git("add", "-A", cwd=checkout)
    _git("commit", "-m", "synthetic hub layout v1.97.22", cwd=checkout)
    _git("tag", "-a", "v1.97.22", "-m", "Synthetic 1.97.22", cwd=checkout)
    v22_sha = _git("rev-parse", "HEAD", cwd=checkout)

    (checkout / "VERSION").write_text("1.97.23\n", encoding="utf-8")
    _set_package_version(checkout, "1.97.23")
    hub_system_py = checkout / "hub/api/trading_max_api/routes/system.py"
    hub_system_py.write_text(
        hub_system_py.read_text(encoding="utf-8").replace(
            'status="ready" if ready else "not_ready"',
            'status="not_ready"',
        ),
        encoding="utf-8",
    )
    _git(
        "add",
        "VERSION",
        "hub/backend/src/trading_max/__init__.py",
        "hub/api/trading_max_api/routes/system.py",
        cwd=checkout,
    )
    _git("commit", "-m", "synthetic hub layout broken readiness v1.97.23", cwd=checkout)
    _git("tag", "-a", "v1.97.23", "-m", "Synthetic 1.97.23", cwd=checkout)
    v23_sha = _git("rev-parse", "HEAD", cwd=checkout)

    _git("checkout", "--detach", "refs/tags/v1.97.22", cwd=checkout)
    (checkout / "VERSION").write_text("1.97.24\n", encoding="utf-8")
    _set_package_version(checkout, "1.97.24")
    probe = checkout / "hub/backend/migrations" / HUB_PROBE
    probe.write_text(
        "CREATE TABLE IF NOT EXISTS hub_upgrade_probe (id INTEGER PRIMARY KEY, note TEXT NOT NULL);\n",
        encoding="utf-8",
    )
    _stage_probe(checkout, probe)
    hub_system_py.write_text(
        hub_system_py.read_text(encoding="utf-8").replace(
            'status="ready" if ready else "not_ready"',
            'status="not_ready"',
        ),
        encoding="utf-8",
    )
    _git(
        "add",
        "VERSION",
        "hub/backend/src/trading_max/__init__.py",
        "hub/api/trading_max_api/routes/system.py",
        cwd=checkout,
    )
    _git("commit", "-m", "synthetic hub schema migration failing readiness v1.97.24", cwd=checkout)
    _git("tag", "-a", "v1.97.24", "-m", "Synthetic 1.97.24", cwd=checkout)
    v24_sha = _git("rev-parse", "HEAD", cwd=checkout)

    _git("checkout", "--detach", "refs/tags/v1.97.22", cwd=checkout)
    (checkout / "VERSION").write_text("1.97.25\n", encoding="utf-8")
    _set_package_version(checkout, "1.97.25")
    _git("add", "VERSION", "hub/backend/src/trading_max/__init__.py", cwd=checkout)
    _git("commit", "-m", "synthetic hub layout v1.97.25", cwd=checkout)
    _git("tag", "-a", "v1.97.25", "-m", "Synthetic 1.97.25", cwd=checkout)
    v25_sha = _git("rev-parse", "HEAD", cwd=checkout)

    if orig_branch:
        _git("checkout", "-B", orig_branch, orig_head, cwd=checkout)
    else:
        _git("checkout", "--detach", orig_head, cwd=checkout)
    shutil.rmtree(checkout / "hub", ignore_errors=True)
    subprocess.run(
        [str(bin_dir / "npm"), "run", "oauth:install"],
        cwd=checkout,
        env=env,
        check=True,
        timeout=30,
    )
    return {
        "v1.97.22": v22_sha,
        "v1.97.23": v23_sha,
        "v1.97.24": v24_sha,
        "v1.97.25": v25_sha,
    }


def _ps_args_for_pids(pids: list[int]) -> list[str]:
    out: list[str] = []
    for pid in pids:
        res = subprocess.run(
            [PS, "-p", str(pid), "-o", "args="],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
        if res.returncode == 0 and res.stdout.strip():
            out.append(res.stdout.strip())
    return out


def test_bridge_cross_layout_upgrade_downgrade_and_external_app_root(upgrade_env: dict) -> None:
    """Bridge upgrade.sh upgrades legacy->hub and hub->hub, honors TRADING_MAX_APP_ROOT, and refuses downgrades."""
    checkout = upgrade_env["checkout"]
    state_root = upgrade_env["state_root"]
    bin_dir = upgrade_env["bin_dir"]
    tmp_path = upgrade_env["tmp_path"]
    env = upgrade_env["env"]
    api_port = upgrade_env["api_port"]
    web_port = upgrade_env["web_port"]

    tags = _create_hub_layout_tags(checkout, bin_dir, env)

    copied_dir = tmp_path / "external-upgrade-runner"
    copied_dir.mkdir()
    copied_upgrade = copied_dir / "upgrade.sh"
    shutil.copy2(checkout / "deploy/local/upgrade.sh", copied_upgrade)
    copied_upgrade.chmod(0o755)

    missing_root_res = subprocess.run(
        ["/bin/bash", str(copied_upgrade), "--trust-local-tag", "v1.97.22"],
        cwd=copied_dir,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert missing_root_res.returncode == 65
    assert "not a Git checkout" in missing_root_res.stderr

    fg_proc = subprocess.Popen(
        ["/bin/bash", str(checkout / "deploy/local/start.sh")],
        cwd=checkout,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        ready_before, web_before = _wait_ready(api_port, web_port)
        assert ready_before["status"] == "ready"
        assert web_before == "synthetic-1.97.16"

        ext_env = {**env, "TRADING_MAX_APP_ROOT": str(checkout)}
        up_hub = subprocess.run(
            ["/bin/bash", str(copied_upgrade), "--trust-local-tag", "v1.97.22"],
            cwd=copied_dir,
            env=ext_env,
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
        assert up_hub.returncode == 0, up_hub.stdout + up_hub.stderr
        assert _git("rev-parse", "HEAD", cwd=checkout) == tags["v1.97.22"]
        assert (checkout / "VERSION").read_text(encoding="utf-8").strip() == "1.97.22"
        assert (checkout / "hub/backend/migrations/0001_initial.sql").is_file()
        assert not (checkout / "backend/migrations").exists()
        assert (
            checkout
            / "hub/backend/src/trading_max/synthesis/_pi/node_modules/@earendil-works/pi-ai/package.json"
        ).is_file()
        assert not (checkout / "backend/src/trading_max/synthesis/_pi/node_modules").exists()

        ready_hub, web_hub = _wait_ready(api_port, web_port)
        assert ready_hub["status"] == "ready"
        assert web_hub == "synthetic-1.97.22"
        health_hub = _fetch_json(f"http://127.0.0.1:{api_port}/health")
        assert health_hub["api"]["version"] == "1.97.22"

        new_fg_pid = int((state_root / "runtime/start.pid").read_text(encoding="utf-8").strip())
        desc_pids, _ = _collect_descendants(new_fg_pid)
        proc_args = _ps_args_for_pids([new_fg_pid, *desc_pids])
        assert any("-m trading_max_api" in cmd for cmd in proc_args), proc_args
        assert not any("services.api.trading_max_api" in cmd for cmd in proc_args), proc_args

        downgrade_res = subprocess.run(
            [
                "/bin/bash",
                str(checkout / "deploy/local/upgrade.sh"),
                "--trust-local-tag",
                "v1.97.17",
            ],
            cwd=checkout,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        assert downgrade_res.returncode == 64
        assert "refusing downgrade" in downgrade_res.stderr

        up_hub2 = subprocess.run(
            [
                "/bin/bash",
                str(checkout / "deploy/local/upgrade.sh"),
                "--trust-local-tag",
                "v1.97.25",
            ],
            cwd=checkout,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
        assert up_hub2.returncode == 0, up_hub2.stdout + up_hub2.stderr
        assert _git("rev-parse", "HEAD", cwd=checkout) == tags["v1.97.25"]
        ready_hub2, web_hub2 = _wait_ready(api_port, web_port)
        assert ready_hub2["status"] == "ready"
        assert web_hub2 == "synthetic-1.97.25"
    finally:
        if fg_proc.poll() is None:
            _stop_pid_tree(fg_proc.pid)
        pid_file = state_root / "runtime/start.pid"
        if pid_file.is_file():
            with suppress(Exception):
                _stop_pid_tree(int(pid_file.read_text(encoding="utf-8").strip()))


@MACOS_SERVICE_MODE
def test_bridge_cross_layout_service_rollback_and_restore_backup(upgrade_env: dict) -> None:
    """Failing hub upgrade rolls back offline to legacy layout, and incompatible migration restores across layouts."""
    checkout = upgrade_env["checkout"]
    state_root = upgrade_env["state_root"]
    bin_dir = upgrade_env["bin_dir"]
    env = upgrade_env["env"]
    api_port = upgrade_env["api_port"]
    web_port = upgrade_env["web_port"]
    upgrade = str(checkout / "deploy/local/upgrade.sh")

    tags = _create_hub_layout_tags(checkout, bin_dir, env)
    prev_sha = _git("rev-parse", "HEAD", cwd=checkout)

    subprocess.run(
        [
            sys.executable,
            str(checkout / "deploy/local/install-macos-service.py"),
            "install",
            "--app-root",
            str(checkout),
            "--state-root",
            str(state_root),
        ],
        cwd=checkout,
        env=env,
        check=True,
        timeout=30,
    )
    ready_before, web_before = _wait_ready(api_port, web_port)
    assert ready_before["status"] == "ready"
    assert web_before == "synthetic-1.97.16"

    calls_log = checkout.parent / "shim-calls.log"
    calls_before = (
        len(calls_log.read_text(encoding="utf-8").splitlines()) if calls_log.is_file() else 0
    )
    rb_env = {**env, "TRADING_MAX_UPGRADE_WAIT_SECONDS": "6"}
    rb_res = subprocess.run(
        ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.23"],
        cwd=checkout,
        env=rb_env,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    assert rb_res.returncode != 0
    assert _git("rev-parse", "HEAD", cwd=checkout) == prev_sha
    assert (checkout / "VERSION").read_text(encoding="utf-8").strip() == "1.97.16"
    assert (checkout / "backend/migrations/0001_initial.sql").is_file()
    assert not (checkout / "hub/backend/migrations").exists()
    assert (
        checkout
        / "backend/src/trading_max/synthesis/_pi/node_modules/@earendil-works/pi-ai/package.json"
    ).is_file()
    assert not (checkout / "hub/backend/src/trading_max/synthesis/_pi/node_modules").exists()

    ready_after_rb, web_after_rb = _wait_ready(api_port, web_port)
    assert ready_after_rb["status"] == "ready"
    assert web_after_rb == "synthetic-1.97.16"
    new_calls = calls_log.read_text(encoding="utf-8").splitlines()[calls_before:]
    assert sum(1 for line in new_calls if line.startswith("uv sync")) == 1, new_calls
    assert sum(1 for line in new_calls if line == "npm run oauth:install") == 1, new_calls

    journal = json.loads(
        (checkout / ".git/trading-max-upgrade-journal.json").read_text(encoding="utf-8")
    )
    assert journal["phase"] == "rolled_back"

    incompat_res = subprocess.run(
        ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.24"],
        cwd=checkout,
        env=rb_env,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    assert incompat_res.returncode != 0
    journal2 = json.loads(
        (checkout / ".git/trading-max-upgrade-journal.json").read_text(encoding="utf-8")
    )
    assert journal2["phase"] == "stopped_incompatible"
    backup_dir = journal2["backup_dir"]
    assert backup_dir and Path(backup_dir).is_dir()

    _git("checkout", "--detach", tags["v1.97.24"], cwd=checkout)
    assert (checkout / "hub/backend/migrations" / HUB_PROBE).is_file()
    restore_res = subprocess.run(
        ["/bin/bash", upgrade, "--state-root", str(state_root), "--restore-backup", backup_dir],
        cwd=checkout,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    assert restore_res.returncode == 0, restore_res.stdout + restore_res.stderr
    assert _git("rev-parse", "HEAD", cwd=checkout) == prev_sha
    assert (checkout / "backend/migrations/0001_initial.sql").is_file()
    assert not (checkout / "hub/backend/migrations").exists()
    assert (
        checkout
        / "backend/src/trading_max/synthesis/_pi/node_modules/@earendil-works/pi-ai/package.json"
    ).is_file()

    with closing(sqlite3.connect(state_root / "trading_max.db")) as conn:
        migs = {r[0] for r in conn.execute("SELECT version FROM schema_migrations").fetchall()}
    assert HUB_PROBE not in migs
    journal3 = json.loads(
        (checkout / ".git/trading-max-upgrade-journal.json").read_text(encoding="utf-8")
    )
    assert journal3["phase"] == "restored"


def test_bridge_cross_layout_sigkill_recover_back_to_old_layout(upgrade_env: dict) -> None:
    """SIGKILL after checking out hub/ layout recovers offline via --recover back to legacy layout."""
    checkout = upgrade_env["checkout"]
    state_root = upgrade_env["state_root"]
    bin_dir = upgrade_env["bin_dir"]
    tmp_path = upgrade_env["tmp_path"]
    env = upgrade_env["env"]
    api_port = upgrade_env["api_port"]
    web_port = upgrade_env["web_port"]
    upgrade = str(checkout / "deploy/local/upgrade.sh")

    _create_hub_layout_tags(checkout, bin_dir, env)
    prev_sha = _git("rev-parse", "HEAD", cwd=checkout)

    fg_proc = subprocess.Popen(
        ["/bin/bash", str(checkout / "deploy/local/start.sh")],
        cwd=checkout,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    pause_marker = tmp_path / "PAUSE_CROSS_LAYOUT_RECOVER"
    paused_flag = tmp_path / "CROSS_LAYOUT_RECOVER_PAUSED"
    uv_path = bin_dir / "uv"
    orig_uv = uv_path.read_text(encoding="utf-8")
    force_uv_fail = checkout.parent / "FORCE_UV_GLOBAL_FAIL"
    force_npm_fail = checkout.parent / "FORCE_NPM_GLOBAL_FAIL"
    p_up: subprocess.Popen[str] | None = None
    try:
        ready_before, web_before = _wait_ready(api_port, web_port)
        assert ready_before["status"] == "ready"
        assert web_before == "synthetic-1.97.16"

        uv_path.write_text(
            orig_uv.replace(
                "if args[0] == 'sync':",
                "if args[0] == 'sync':\n"
                f"    if __import__('pathlib').Path({str(pause_marker)!r}).exists():\n"
                f"        __import__('pathlib').Path({str(paused_flag)!r}).write_text('1', encoding='utf-8')\n"
                "        import time as _t\n"
                "        for _ in range(150):\n"
                f"            if not __import__('pathlib').Path({str(pause_marker)!r}).exists(): break\n"
                "            _t.sleep(0.1)",
            ),
            encoding="utf-8",
        )
        pause_marker.write_text("1", encoding="utf-8")
        p_up = subprocess.Popen(
            ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.22"],
            cwd=checkout,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        deadline = time.monotonic() + 45.0
        while not paused_flag.exists():
            if p_up.poll() is not None:
                pytest.fail(f"upgrade exited early before uv sync pause: {p_up.communicate()}")
            if time.monotonic() > deadline:
                pytest.fail("upgrade never paused during hub checkout uv sync")
            time.sleep(0.05)

        assert (checkout / "hub/backend/migrations/0001_initial.sql").is_file()
        assert not (checkout / "backend/migrations").exists()

        p_up.kill()
        p_up.wait(timeout=5)
        if p_up.stdout:
            p_up.stdout.close()
        pause_marker.unlink(missing_ok=True)
        uv_path.write_text(orig_uv, encoding="utf-8")
        time.sleep(0.4)

        force_uv_fail.write_text("offline\n", encoding="utf-8")
        force_npm_fail.write_text("offline\n", encoding="utf-8")

        rec_res = subprocess.run(
            ["/bin/bash", upgrade, "--recover"],
            cwd=checkout,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=90,
        )
        assert rec_res.returncode == 0, rec_res.stdout + rec_res.stderr
        assert _git("rev-parse", "HEAD", cwd=checkout) == prev_sha
        assert (checkout / "VERSION").read_text(encoding="utf-8").strip() == "1.97.16"
        assert (checkout / "backend/migrations/0001_initial.sql").is_file()
        assert not (checkout / "hub/backend/migrations").exists()
        assert (
            checkout
            / "backend/src/trading_max/synthesis/_pi/node_modules/@earendil-works/pi-ai/package.json"
        ).is_file()
        assert not (checkout / "hub/backend/src/trading_max/synthesis/_pi/node_modules").exists()

        ready_after, web_after = _wait_ready(api_port, web_port)
        assert ready_after["status"] == "ready"
        assert web_after == "synthetic-1.97.16"
        journal = json.loads(
            (checkout / ".git/trading-max-upgrade-journal.json").read_text(encoding="utf-8")
        )
        assert journal["phase"] == "rolled_back"
    finally:
        pause_marker.unlink(missing_ok=True)
        paused_flag.unlink(missing_ok=True)
        force_uv_fail.unlink(missing_ok=True)
        force_npm_fail.unlink(missing_ok=True)
        uv_path.write_text(orig_uv, encoding="utf-8")
        if p_up is not None and p_up.poll() is None:
            p_up.kill()
            p_up.wait(timeout=5)
        if fg_proc.poll() is None:
            _stop_pid_tree(fg_proc.pid)
        pid_file = state_root / "runtime/start.pid"
        if pid_file.is_file():
            with suppress(Exception):
                _stop_pid_tree(int(pid_file.read_text(encoding="utf-8").strip()))


def test_upgrade_lock_waits_for_complete_ready_line(tmp_path: Path) -> None:
    source = (ROOT / "deploy/local/upgrade.sh").read_text()
    locks = source[source.index("acquire_lock_file() {") : source.index("run_supervised() {")]
    locks = locks.replace(r'ready_file.write_text("OK\n", encoding="utf-8")', "ready_file.touch()")
    probe = """
set -euo pipefail
TMP_WORK_DIR=$PWD
APP_ROOT=$PWD STATE_ROOT=$PWD TARGET_TAG= TX_TOKEN=
STATE_LOCK_PID= STATE_EXT_LOCK_PID= CHECKOUT_LOCK_PID=
resolve_python() { echo "$PYTHON"; }
die() { exit "$1"; }
stage=0
sleep() {
  if [[ ! -f "$ready_file" ]]; then command sleep "$@"; return; fi
  case "$stage" in
    0) stage=1 ;;
    1) printf OK > "$ready_file"; stage=2 ;;
    2) echo >> "$ready_file"; stage=3 ;;
  esac
}
trap release_locks EXIT
acquire_lock_file probe.lock checkout CHECKOUT_LOCK_PID
[[ $stage == 3 ]]
kill -0 "$CHECKOUT_LOCK_PID"
"""
    subprocess.run(
        ["/bin/bash", "-c", locks + probe],
        cwd=tmp_path,
        env={"PYTHON": sys.executable, "PATH": os.defpath},
        check=True,
        timeout=8,
    )
    with (tmp_path / "probe.lock").open("r+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)


def test_uvicorn_targets_recognize_the_factory_and_legacy_apps():
    source = (ROOT / "deploy/local/upgrade.sh").read_text()
    constants = source[
        source.index("UVICORN_APP_TARGETS =") : source.index("def proc_argv_from_procfs")
    ]
    parser = source[
        source.index("def check_uvicorn_tokens") : source.index("def check_trading_max_cli_tokens")
    ]
    cases = """
assert check_uvicorn_tokens(["--factory", "--port", "8421", "trading_max_api.app:create_app"])
assert check_uvicorn_tokens(["trading_max_api.app:create_app", "--factory"])
assert check_uvicorn_tokens(["--", "trading_max_api.app:app"])
assert check_uvicorn_tokens(["services.api.trading_max_api.app:app"])
assert not check_uvicorn_tokens(["--app-dir", "trading_max_api.app:app", "other.app:create_app"])
assert not check_uvicorn_tokens(["--factory", "other.app:create_app"])
"""
    subprocess.run([sys.executable, "-I", "-c", constants + parser + cases], check=True)


def test_writer_scan_ignores_long_arguments_mentioning_a_script(tmp_path: Path) -> None:
    source = (ROOT / "deploy/local/upgrade.sh").read_text()
    imports = source[: source.index("mode_arg = sys.argv[1]")].rsplit("<<'PY'", 1)[1]
    parser = source[source.index("SHELL_NAMES =") : source.index("def path_in_dir")]
    namespace = {}
    exec(imports + parser, namespace)  # noqa: S102
    classify = namespace["classify_tm_process"]

    args = "x" * 8192 + " /example/deploy/local/start.sh"
    assert classify({"args": f"/bin/bash /example/other.sh {args}"}) is None

    worker = tmp_path / "Trading Max/deploy/local/run-worker.sh"
    worker.parent.mkdir(parents=True)
    worker.touch()
    parsed = classify({"args": f"/bin/bash {worker} {args}"})
    assert parsed["kind"] == "local_script"
    assert parsed["script_path"] == str(worker)


def test_bridge_recognizes_and_stops_legacy_and_new_process_names(upgrade_env: dict) -> None:
    """Process inspection recognizes and stops both -m services.api.trading_max_api and -m trading_max_api writers."""
    checkout = upgrade_env["checkout"]
    state_root = upgrade_env["state_root"]
    bin_dir = upgrade_env["bin_dir"]
    tmp_path = upgrade_env["tmp_path"]
    env = upgrade_env["env"]
    api_port = upgrade_env["api_port"]
    upgrade = str(checkout / "deploy/local/upgrade.sh")

    _create_hub_layout_tags(checkout, bin_dir, env)

    other_root = tmp_path / "other-new-proc-co"
    other_root.mkdir()
    checkout_other = _create_synthetic_checkout(other_root)
    other_api_pkg = checkout_other / "services/api/trading_max_api"
    for api_py in other_api_pkg.rglob("*.py"):
        txt = api_py.read_text(encoding="utf-8")
        if "services.api.trading_max_api" in txt:
            api_py.write_text(
                txt.replace("services.api.trading_max_api", "trading_max_api"),
                encoding="utf-8",
            )
    cross_new_worker = subprocess.Popen(
        [
            str(checkout_other / ".venv/bin/python"),
            "-m",
            "trading_max_api.worker_main",
        ],
        cwd=checkout_other,
        env={
            **env,
            "PYTHONPATH": f"{checkout_other / 'backend' / 'src'}:{checkout_other / 'services' / 'api'}",
            "TRADING_MAX_STATE_ROOT": str(state_root),
        },
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        time.sleep(0.4)
        blocked_new = subprocess.run(
            ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.17"],
            cwd=checkout,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        assert blocked_new.returncode == 65
        assert "check failed" in blocked_new.stderr
        assert cross_new_worker.poll() is None
    finally:
        if cross_new_worker.poll() is None:
            _stop_pid_tree(cross_new_worker.pid)

    other_run_worker = checkout_other / "deploy/local/run-worker.sh"
    other_run_worker.write_text(
        f'#!/bin/sh\n"{sys.executable}" -c "import time; time.sleep(30)"\n',
        encoding="utf-8",
    )
    other_run_worker.chmod(0o755)
    cross_run_script = subprocess.Popen(
        ["/bin/sh", str(other_run_worker)],
        cwd=checkout_other,
        env={
            **env,
            "TRADING_MAX_STATE_ROOT": str(state_root),
        },
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        time.sleep(0.4)
        blocked_run = subprocess.run(
            ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.17"],
            cwd=checkout,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        assert blocked_run.returncode == 65
        assert "check failed" in blocked_run.stderr
        assert cross_run_script.poll() is None
    finally:
        if cross_run_script.poll() is None:
            _stop_pid_tree(cross_run_script.pid)

    legacy_orphan = subprocess.Popen(
        [
            str(checkout / ".venv/bin/python"),
            "-m",
            "services.api.trading_max_api.worker_main",
        ],
        cwd=checkout,
        env={
            **env,
            "TRADING_MAX_STATE_ROOT": str(state_root),
        },
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        time.sleep(0.6)
        assert legacy_orphan.poll() is None
        legacy_orphan_pid = legacy_orphan.pid
        res_to_hub = subprocess.run(
            ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.22"],
            cwd=checkout,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
        assert res_to_hub.returncode == 0, res_to_hub.stdout + res_to_hub.stderr
        assert legacy_orphan.wait(timeout=5) is not None
        assert not _pid_running(legacy_orphan_pid)
    finally:
        if legacy_orphan.poll() is None:
            _stop_pid_tree(legacy_orphan.pid)

    (state_root / "runtime/start.pid").unlink(missing_ok=True)
    (state_root / "runtime/start.meta").unlink(missing_ok=True)
    new_orphan_worker = subprocess.Popen(
        [
            str(checkout / ".venv/bin/python"),
            "-m",
            "trading_max_api.worker_main",
        ],
        cwd=checkout,
        env={
            **env,
            "TRADING_MAX_STATE_ROOT": str(state_root),
        },
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    detached_new_api = subprocess.Popen(
        [
            str(checkout / ".venv/bin/python"),
            "-m",
            "trading_max_api",
        ],
        cwd=checkout,
        env={
            **env,
            "TRADING_MAX_STATE_ROOT": str(state_root),
        },
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline:
            try:
                _fetch_json(f"http://127.0.0.1:{api_port}/health")
                break
            except Exception:
                time.sleep(0.2)
        else:
            pytest.fail("detached -m trading_max_api did not start listening")
        assert new_orphan_worker.poll() is None
        assert detached_new_api.poll() is None

        res_to_v25 = subprocess.run(
            ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.25"],
            cwd=checkout,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
        assert res_to_v25.returncode == 0, res_to_v25.stdout + res_to_v25.stderr
        assert new_orphan_worker.wait(timeout=5) is not None
        assert detached_new_api.wait(timeout=5) is not None
        assert (checkout / "VERSION").read_text(encoding="utf-8").strip() == "1.97.25"
    finally:
        if new_orphan_worker.poll() is None:
            _stop_pid_tree(new_orphan_worker.pid)
        if detached_new_api.poll() is None:
            _stop_pid_tree(detached_new_api.pid)
        pid_file = state_root / "runtime/start.pid"
        if pid_file.is_file():
            with suppress(Exception):
                _stop_pid_tree(int(pid_file.read_text(encoding="utf-8").strip()))


def test_bridge_restore_backup_verifies_runtime_when_head_already_on_old_commit(
    upgrade_env: dict,
) -> None:
    """--restore-backup restores incomplete runtime even when HEAD already matches previous_commit, and fails preserving backups if anything is missing."""
    checkout = upgrade_env["checkout"]
    state_root = upgrade_env["state_root"]
    bin_dir = upgrade_env["bin_dir"]
    env = upgrade_env["env"]
    api_port = upgrade_env["api_port"]
    web_port = upgrade_env["web_port"]
    upgrade = str(checkout / "deploy/local/upgrade.sh")

    _create_hub_layout_tags(checkout, bin_dir, env)
    prev_sha = _git("rev-parse", "HEAD", cwd=checkout)
    uv_path = bin_dir / "uv"
    orig_uv = uv_path.read_text(encoding="utf-8")
    force_uv_fail = checkout.parent / "FORCE_UV_GLOBAL_FAIL"
    force_npm_fail = checkout.parent / "FORCE_NPM_GLOBAL_FAIL"
    sabotage_trigger = checkout.parent / "SABOTAGE_RUNTIME_ONCE"
    locked_manifest: Path | None = None
    stashed_pi_dir: Path | None = None
    saved_runtime_dir: Path | None = None
    fg_proc: subprocess.Popen[bytes] | None = None

    try:
        sabotage_trigger.write_text("1", encoding="utf-8")
        uv_path.write_text(
            orig_uv.replace(
                "    if cmd == 'trading-max':",
                "    if cmd == 'trading-max':\n"
                f"        if __import__('pathlib').Path({str(sabotage_trigger)!r}).exists():\n"
                f"            __import__('pathlib').Path({str(sabotage_trigger)!r}).unlink()\n"
                "            for _rt in (CHECKOUT / '.git').glob('upgrade-runtime-*'):\n"
                "                _mf = _rt / 'manifest.json'\n"
                "                if _mf.is_file():\n"
                "                    _mf.chmod(0o000)\n"
                f"            __import__('pathlib').Path({str(force_uv_fail)!r}).write_text('offline\\n', encoding='utf-8')\n"
                f"            __import__('pathlib').Path({str(force_npm_fail)!r}).write_text('offline\\n', encoding='utf-8')",
            ),
            encoding="utf-8",
        )

        rb_env = {**env, "TRADING_MAX_UPGRADE_WAIT_SECONDS": "6"}
        incompat_res = subprocess.run(
            ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.24"],
            cwd=checkout,
            env=rb_env,
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
        assert incompat_res.returncode != 0
        uv_path.write_text(orig_uv, encoding="utf-8")

        journal = json.loads(
            (checkout / ".git/trading-max-upgrade-journal.json").read_text(encoding="utf-8")
        )
        assert journal["phase"] == "stopped_incompatible"
        assert journal.get("previous_runtime_verified") is False
        assert _git("rev-parse", "HEAD", cwd=checkout) == prev_sha
        assert not (checkout / "apps/web/.next/BUILD_ID").exists()

        backup_dir = Path(journal["backup_dir"])
        saved_runtime_dir = Path(journal["saved_runtime_dir"])
        locked_manifest = saved_runtime_dir / "manifest.json"
        assert backup_dir.is_dir()
        assert saved_runtime_dir.is_dir()
        assert (saved_runtime_dir / "apps/web/.next/BUILD_ID").read_text(
            encoding="utf-8"
        ).strip() == "synthetic-1.97.16"

        fail_restore_1 = subprocess.run(
            [
                "/bin/bash",
                upgrade,
                "--state-root",
                str(state_root),
                "--restore-backup",
                str(backup_dir),
            ],
            cwd=checkout,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        assert fail_restore_1.returncode != 0
        assert saved_runtime_dir.is_dir()
        assert backup_dir.is_dir()
        journal_after_fail1 = json.loads(
            (checkout / ".git/trading-max-upgrade-journal.json").read_text(encoding="utf-8")
        )
        assert journal_after_fail1["phase"] == "stopped_incompatible"
        with closing(sqlite3.connect(state_root / "trading_max.db")) as conn:
            migs_still = {
                r[0] for r in conn.execute("SELECT version FROM schema_migrations").fetchall()
            }
        assert HUB_PROBE in migs_still

        locked_manifest.chmod(0o600)
        locked_manifest = None
        saved_pi_dir = saved_runtime_dir / "backend/src/trading_max/synthesis/_pi/node_modules"
        stashed_pi_dir = checkout.parent / "stashed-pi-nm"
        saved_pi_dir.rename(stashed_pi_dir)

        fail_restore_2 = subprocess.run(
            [
                "/bin/bash",
                upgrade,
                "--state-root",
                str(state_root),
                "--restore-backup",
                str(backup_dir),
            ],
            cwd=checkout,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        assert fail_restore_2.returncode != 0
        assert saved_runtime_dir.is_dir()
        assert backup_dir.is_dir()
        journal_after_fail2 = json.loads(
            (checkout / ".git/trading-max-upgrade-journal.json").read_text(encoding="utf-8")
        )
        assert journal_after_fail2["phase"] == "stopped_incompatible"

        stashed_pi_dir.rename(saved_pi_dir)
        stashed_pi_dir = None

        ok_restore = subprocess.run(
            [
                "/bin/bash",
                upgrade,
                "--state-root",
                str(state_root),
                "--restore-backup",
                str(backup_dir),
            ],
            cwd=checkout,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=90,
        )
        assert ok_restore.returncode == 0, ok_restore.stdout + ok_restore.stderr
        assert _git("rev-parse", "HEAD", cwd=checkout) == prev_sha
        assert (checkout / "apps/web/.next/BUILD_ID").read_text(
            encoding="utf-8"
        ).strip() == "synthetic-1.97.16"
        assert (
            checkout
            / "backend/src/trading_max/synthesis/_pi/node_modules/@earendil-works/pi-ai/package.json"
        ).is_file()
        assert backup_dir.is_dir()
        with closing(sqlite3.connect(state_root / "trading_max.db")) as conn:
            migs_restored = {
                r[0] for r in conn.execute("SELECT version FROM schema_migrations").fetchall()
            }
        assert HUB_PROBE not in migs_restored
        journal_restored = json.loads(
            (checkout / ".git/trading-max-upgrade-journal.json").read_text(encoding="utf-8")
        )
        assert journal_restored["phase"] == "restored"
        assert journal_restored.get("previous_runtime_verified") is True

        fg_proc = subprocess.Popen(
            ["/bin/bash", str(checkout / "deploy/local/start.sh")],
            cwd=checkout,
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        ready_after, web_after = _wait_ready(api_port, web_port)
        assert ready_after["status"] == "ready"
        assert web_after == "synthetic-1.97.16"
    finally:
        if locked_manifest is not None and locked_manifest.exists():
            with suppress(OSError):
                locked_manifest.chmod(0o600)
        if stashed_pi_dir is not None and stashed_pi_dir.exists() and saved_runtime_dir is not None:
            with suppress(OSError):
                stashed_pi_dir.rename(
                    saved_runtime_dir / "backend/src/trading_max/synthesis/_pi/node_modules"
                )
        sabotage_trigger.unlink(missing_ok=True)
        force_uv_fail.unlink(missing_ok=True)
        force_npm_fail.unlink(missing_ok=True)
        uv_path.write_text(orig_uv, encoding="utf-8")
        if fg_proc is not None and fg_proc.poll() is None:
            _stop_pid_tree(fg_proc.pid)
        pid_file = state_root / "runtime/start.pid"
        if pid_file.is_file():
            with suppress(Exception):
                _stop_pid_tree(int(pid_file.read_text(encoding="utf-8").strip()))


def test_bridge_process_prefix_collision_and_non_python_editors_ignored(
    tmp_path: Path, research_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Prefix-colliding sibling checkouts block instead of being killed, and editors/grep/python -c are ignored."""
    home = tmp_path / "home"
    home.mkdir()
    state_root = tmp_path / "shared-state"
    bin_dir = tmp_path / "bin"
    api_port, web_port = _free_ports(2)

    checkout_a = _create_synthetic_checkout(tmp_path, dir_name="trading-max")
    checkout_b = _create_synthetic_checkout(tmp_path, dir_name="trading-max-next")
    launchctl = _build_mock_launchctl(bin_dir, home)
    node_bin = _build_tool_shims(bin_dir, checkout_a)

    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("TRADING_MAX_STATE_ROOT", str(state_root))
    monkeypatch.setenv("TRADING_MAX_LAUNCHCTL", str(launchctl))
    monkeypatch.setenv("TRADING_MAX_NODE_BINARY", str(node_bin))
    monkeypatch.setenv("PYTHON_KEYRING_BACKEND", "keyring.backends.null.Keyring")

    _seed_broker_preview_state(
        state_root, research_root, monkeypatch, api_port=api_port, web_port=web_port
    )
    env = {
        **_isolated_git_env(home=home),
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "TRADING_MAX_STATE_ROOT": str(state_root),
        "TRADING_MAX_LAUNCHCTL": str(launchctl),
        "TRADING_MAX_NODE_BINARY": str(node_bin),
        "TRADING_MAX_API_PORT": str(api_port),
        "TRADING_MAX_WEB_PORT": str(web_port),
        "PYTHON_KEYRING_BACKEND": "keyring.backends.null.Keyring",
    }
    subprocess.run(
        [str(bin_dir / "npm"), "run", "oauth:install"],
        cwd=checkout_a,
        env=env,
        check=True,
        timeout=30,
    )
    subprocess.run(
        [str(bin_dir / "npm"), "--prefix", "apps/web", "run", "build"],
        cwd=checkout_a,
        env=env,
        check=True,
        timeout=30,
    )

    for api_py in (checkout_b / "services/api/trading_max_api").rglob("*.py"):
        txt = api_py.read_text(encoding="utf-8")
        if "services.api.trading_max_api" in txt:
            api_py.write_text(
                txt.replace("services.api.trading_max_api", "trading_max_api"),
                encoding="utf-8",
            )
    b_venv_py = _configure_synthetic_venv(
        checkout_b, [checkout_b / "backend" / "src", checkout_b / "services" / "api"]
    )

    upgrade_a = str(checkout_a / "deploy/local/upgrade.sh")
    sibling_worker = subprocess.Popen(
        [str(b_venv_py), "-m", "trading_max_api.worker_main"],
        cwd=checkout_b,
        env={
            **env,
            "TRADING_MAX_STATE_ROOT": str(state_root),
        },
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        time.sleep(0.5)
        assert sibling_worker.poll() is None
        res_prefix = subprocess.run(
            ["/bin/bash", upgrade_a, "--trust-local-tag", "v1.97.17"],
            cwd=checkout_a,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        assert res_prefix.returncode == 65, res_prefix.stdout + res_prefix.stderr
        assert (
            "other checkout writer" in res_prefix.stderr or "writer conflict" in res_prefix.stderr
        )
        assert sibling_worker.poll() is None
    finally:
        if sibling_worker.poll() is None:
            _stop_pid_tree(sibling_worker.pid)

    contradictory_worker = subprocess.Popen(
        [str(b_venv_py), "-m", "trading_max_api.worker_main"],
        cwd=checkout_a,
        env={
            **env,
            "TRADING_MAX_STATE_ROOT": str(state_root),
        },
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        time.sleep(0.5)
        assert contradictory_worker.poll() is None
        res_contra = subprocess.run(
            ["/bin/bash", upgrade_a, "--trust-local-tag", "v1.97.17"],
            cwd=checkout_a,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        assert res_contra.returncode == 65, res_contra.stdout + res_contra.stderr
        assert contradictory_worker.poll() is None
    finally:
        if contradictory_worker.poll() is None:
            _stop_pid_tree(contradictory_worker.pid)

    if sys.platform == "darwin":
        default_state = home / "Library/Application Support/Trading Max"
    else:
        default_state = home / ".local/share/trading-max"
    def_api_port, def_web_port = _free_ports(2)
    _seed_broker_preview_state(
        default_state, research_root, monkeypatch, api_port=def_api_port, web_port=def_web_port
    )

    default_env = {
        k: v for k, v in env.items() if k not in {"TRADING_MAX_STATE_ROOT", "TRADING_MAX_DATA_ROOT"}
    }
    default_env["TRADING_MAX_API_PORT"] = str(def_api_port)
    default_env["TRADING_MAX_WEB_PORT"] = str(def_web_port)
    if sys.platform != "darwin":
        default_env["XDG_DATA_HOME"] = str(home / ".local/share")

    (checkout_a / "deploy/macos").mkdir(parents=True, exist_ok=True)
    macos_run_api = checkout_a / "deploy/macos/run-api.sh"
    macos_run_api.write_text("#!/usr/bin/env bash\n", encoding="utf-8")
    _git("add", "deploy/macos/run-api.sh", cwd=checkout_a)
    _git("commit", "-m", "add macos run-api stub for editor test", cwd=checkout_a)

    fifo_path = tmp_path / "grep-hold.fifo"
    os.mkfifo(fifo_path)
    innocent_procs: list[subprocess.Popen] = []
    pty_masters: list[int] = []
    try:
        vim_bin = shutil.which("vim")
        if vim_bin:
            master_fd, slave_fd = pty.openpty()
            pty_masters.append(master_fd)
            p_vim = subprocess.Popen(
                [vim_bin, "-u", "NONE", "-n", "deploy/macos/run-api.sh"],
                cwd=checkout_a,
                env=default_env,
                stdin=slave_fd,
                stdout=slave_fd,
                stderr=slave_fd,
                start_new_session=True,
            )
            os.close(slave_fd)
            innocent_procs.append(p_vim)

        grep_bin = shutil.which("grep")
        if grep_bin:
            p_grep = subprocess.Popen(
                [
                    grep_bin,
                    "trading_max_api",
                    str(checkout_a / "deploy/local/run-api.sh"),
                    str(fifo_path),
                ],
                cwd=checkout_a,
                env=default_env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            innocent_procs.append(p_grep)

        p_py_c = subprocess.Popen(
            [
                str(checkout_a / ".venv/bin/python"),
                "-c",
                "import time; time.sleep(60)",
                "-m",
                "trading_max_api.worker_main",
            ],
            cwd=checkout_a,
            env=default_env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        innocent_procs.append(p_py_c)

        p_sh_c = subprocess.Popen(
            ["/bin/bash", "-c", "sleep 60", "deploy/local/run-api.sh"],
            cwd=checkout_a,
            env=default_env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        innocent_procs.append(p_sh_c)

        time.sleep(0.4)
        for proc in innocent_procs:
            assert proc.poll() is None

        res_default = subprocess.run(
            ["/bin/bash", upgrade_a, "--trust-local-tag", "v1.97.17"],
            cwd=checkout_a,
            env=default_env,
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
        assert res_default.returncode == 0, res_default.stdout + res_default.stderr
        assert (checkout_a / "VERSION").read_text(encoding="utf-8").strip() == "1.97.17"
        for proc in innocent_procs:
            assert proc.poll() is None, f"unrelated process {proc.args!r} was terminated"
    finally:
        for proc in innocent_procs:
            if proc.poll() is None:
                _stop_pid_tree(proc.pid)
        for fd in pty_masters:
            with suppress(OSError):
                os.close(fd)
        _cleanup_mock_services(home, state_root)
        _cleanup_mock_services(home, default_state)


@MACOS_SERVICE_MODE
def test_bridge_checkout_named_hub_service_upgrade_and_recover(
    tmp_path: Path, research_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A checkout directory literally named 'hub' passes LaunchAgent ownership verification on upgrade and recover."""
    home = tmp_path / "home"
    home.mkdir()
    state_root = tmp_path / "hub-state"
    bin_dir = tmp_path / "bin"
    api_port, web_port = _free_ports(2)
    checkout = _create_synthetic_checkout(tmp_path, dir_name="hub")
    launchctl = _build_mock_launchctl(bin_dir, home)
    node_bin = _build_tool_shims(bin_dir, checkout)

    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("TRADING_MAX_STATE_ROOT", str(state_root))
    monkeypatch.setenv("TRADING_MAX_LAUNCHCTL", str(launchctl))
    monkeypatch.setenv("TRADING_MAX_NODE_BINARY", str(node_bin))
    monkeypatch.setenv("PYTHON_KEYRING_BACKEND", "keyring.backends.null.Keyring")

    _seed_broker_preview_state(
        state_root, research_root, monkeypatch, api_port=api_port, web_port=web_port
    )
    env = {
        **_isolated_git_env(home=home),
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "TRADING_MAX_STATE_ROOT": str(state_root),
        "TRADING_MAX_LAUNCHCTL": str(launchctl),
        "TRADING_MAX_NODE_BINARY": str(node_bin),
        "TRADING_MAX_API_PORT": str(api_port),
        "TRADING_MAX_WEB_PORT": str(web_port),
        "PYTHON_KEYRING_BACKEND": "keyring.backends.null.Keyring",
    }
    subprocess.run(
        [str(bin_dir / "npm"), "run", "oauth:install"],
        cwd=checkout,
        env=env,
        check=True,
        timeout=30,
    )
    subprocess.run(
        [str(bin_dir / "npm"), "--prefix", "apps/web", "run", "build"],
        cwd=checkout,
        env=env,
        check=True,
        timeout=30,
    )

    try:
        subprocess.run(
            [
                sys.executable,
                str(checkout / "deploy/local/install-macos-service.py"),
                "install",
                "--app-root",
                str(checkout),
                "--state-root",
                str(state_root),
            ],
            cwd=checkout,
            env=env,
            check=True,
            timeout=30,
        )
        ready_before, web_before = _wait_ready(api_port, web_port)
        assert ready_before["status"] == "ready"
        assert web_before == "synthetic-1.97.16"

        upgrade = str(checkout / "deploy/local/upgrade.sh")
        up_res = subprocess.run(
            ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.17"],
            cwd=checkout,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
        assert up_res.returncode == 0, up_res.stdout + up_res.stderr
        assert (checkout / "VERSION").read_text(encoding="utf-8").strip() == "1.97.17"
        ready_after, web_after = _wait_ready(api_port, web_port)
        assert ready_after["status"] == "ready"
        assert web_after == "synthetic-1.97.17"

        rec_res = subprocess.run(
            ["/bin/bash", upgrade, "--recover"],
            cwd=checkout,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        assert rec_res.returncode == 0, rec_res.stdout + rec_res.stderr
    finally:
        _cleanup_mock_services(home, state_root)


def test_bridge_app_root_override_validation_before_python_and_conflict_refusal(
    upgrade_env: dict,
) -> None:
    """TRADING_MAX_APP_ROOT validates git root & project markers before running project Python and rejects conflicting in-checkout overrides."""
    checkout_a = upgrade_env["checkout"]
    tmp_path = upgrade_env["tmp_path"]
    env = upgrade_env["env"]

    copied_dir = tmp_path / "standalone-upgrade-dir"
    copied_dir.mkdir()
    copied_upgrade = copied_dir / "upgrade.sh"
    shutil.copy2(checkout_a / "deploy/local/upgrade.sh", copied_upgrade)
    copied_upgrade.chmod(0o755)

    def write_python_trap(root: Path, marker: Path) -> None:
        trap = root / ".venv/bin/python"
        trap.parent.mkdir(parents=True, exist_ok=True)
        _write_executable(
            trap,
            f'#!/bin/sh\nprintf "EXECUTED\\n" > "{marker}"\nexit 99\n',
        )

    other_repo = tmp_path / "non-project-git-repo"
    other_repo.mkdir()
    _git("init", "--template=", "-b", "main", cwd=other_repo)
    _configure_isolated_repo(other_repo)
    (other_repo / "README.md").write_text("other\n", encoding="utf-8")
    non_proj_marker = tmp_path / "non-proj-python-ran.txt"
    write_python_trap(other_repo, non_proj_marker)

    res_non_proj = subprocess.run(
        ["/bin/bash", str(copied_upgrade), "--trust-local-tag", "v1.97.17"],
        cwd=copied_dir,
        env={**env, "TRADING_MAX_APP_ROOT": str(other_repo)},
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert res_non_proj.returncode == 65, res_non_proj.stdout + res_non_proj.stderr
    assert "not a Trading Max checkout" in res_non_proj.stderr
    assert not non_proj_marker.exists()

    subdir_host = tmp_path / "subdir-check-host"
    subdir_host.mkdir()
    checkout_sub = _create_synthetic_checkout(subdir_host)
    sub_marker = tmp_path / "subdir-python-ran.txt"
    write_python_trap(checkout_sub / "deploy", sub_marker)
    res_subdir = subprocess.run(
        ["/bin/bash", str(copied_upgrade), "--trust-local-tag", "v1.97.17"],
        cwd=copied_dir,
        env={**env, "TRADING_MAX_APP_ROOT": str(checkout_sub / "deploy")},
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert res_subdir.returncode == 65, res_subdir.stdout + res_subdir.stderr
    assert "repository root checkout" in res_subdir.stderr
    assert not sub_marker.exists()

    checkout_b_host = tmp_path / "valid-checkout-b-host"
    checkout_b_host.mkdir()
    checkout_b = _create_synthetic_checkout(checkout_b_host)
    b_head_before = _git("rev-parse", "HEAD", cwd=checkout_b)
    b_marker = tmp_path / "checkout-b-python-ran.txt"
    write_python_trap(checkout_b, b_marker)

    res_conflict = subprocess.run(
        [
            "/bin/bash",
            str(checkout_a / "deploy/local/upgrade.sh"),
            "--trust-local-tag",
            "v1.97.17",
        ],
        cwd=checkout_a,
        env={**env, "TRADING_MAX_APP_ROOT": str(checkout_b)},
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert res_conflict.returncode == 65, res_conflict.stdout + res_conflict.stderr
    assert "conflicts with checkout script root" in res_conflict.stderr
    assert not b_marker.exists()
    assert _git("rev-parse", "HEAD", cwd=checkout_b) == b_head_before
    assert not (checkout_b / ".git/trading-max-upgrade.lock").exists()

    link_to_a = tmp_path / "symlink-to-checkout-a"
    link_to_a.symlink_to(checkout_a)
    res_same = subprocess.run(
        [
            "/bin/bash",
            str(checkout_a / "deploy/local/upgrade.sh"),
            "--trust-local-tag",
            "v1.97.17",
        ],
        cwd=checkout_a,
        env={**env, "TRADING_MAX_APP_ROOT": str(link_to_a)},
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    assert res_same.returncode == 0, res_same.stdout + res_same.stderr
    assert (checkout_a / "VERSION").read_text(encoding="utf-8").strip() == "1.97.17"


def test_bridge_head_tree_layout_and_symlink_safe_pi_cleanup(upgrade_env: dict) -> None:
    """Layout detection uses HEAD git tree, same-layout upgrades never delete unowned hub/ dirs, and symlinked ancestors are never followed."""
    checkout = upgrade_env["checkout"]
    bin_dir = upgrade_env["bin_dir"]
    tmp_path = upgrade_env["tmp_path"]
    env = upgrade_env["env"]
    upgrade = str(checkout / "deploy/local/upgrade.sh")
    calls_log = checkout.parent / "shim-calls.log"

    exclude_file = checkout / ".git/info/exclude"
    exclude_file.write_text(
        exclude_file.read_text(encoding="utf-8") + "\nhub/\n",
        encoding="utf-8",
    )
    exp_mig = checkout / "hub/backend/migrations/0099_local_experiment.sql"
    exp_mig.parent.mkdir(parents=True, exist_ok=True)
    exp_mig.write_text("SELECT 1;\n", encoding="utf-8")
    exp_pi_marker = checkout / "hub/backend/src/trading_max/synthesis/_pi/node_modules/exp/keep.txt"
    exp_pi_marker.parent.mkdir(parents=True, exist_ok=True)
    exp_pi_marker.write_text("do-not-delete\n", encoding="utf-8")

    calls_before = (
        len(calls_log.read_text(encoding="utf-8").splitlines()) if calls_log.is_file() else 0
    )
    rb_res = subprocess.run(
        ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.18"],
        cwd=checkout,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    assert rb_res.returncode != 0
    rb_journal = json.loads(
        (checkout / ".git/trading-max-upgrade-journal.json").read_text(encoding="utf-8")
    )
    assert rb_journal["phase"] == "rolled_back"
    new_calls = calls_log.read_text(encoding="utf-8").splitlines()[calls_before:]
    assert sum(1 for line in new_calls if line == "npm run oauth:install") == 1, new_calls
    assert (
        checkout
        / "backend/src/trading_max/synthesis/_pi/node_modules/@earendil-works/pi-ai/package.json"
    ).is_file()
    assert exp_pi_marker.read_text(encoding="utf-8") == "do-not-delete\n"

    same_layout_res = subprocess.run(
        ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.17"],
        cwd=checkout,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    assert same_layout_res.returncode == 0, same_layout_res.stdout + same_layout_res.stderr
    assert (checkout / "VERSION").read_text(encoding="utf-8").strip() == "1.97.17"
    assert exp_pi_marker.read_text(encoding="utf-8") == "do-not-delete\n"
    same_j = json.loads(
        (checkout / ".git/trading-max-upgrade-journal.json").read_text(encoding="utf-8")
    )
    assert same_j["phase"] == "completed"
    assert same_j["target_pi_nm_stashed"] is False
    assert same_j["target_pi_nm_stash_dir"] == ""

    shutil.rmtree(checkout / "hub")
    exclude_file.write_text(
        exclude_file.read_text(encoding="utf-8").replace("\nhub/\n", "\n"),
        encoding="utf-8",
    )
    _create_hub_layout_tags(checkout, bin_dir, env)

    outside_dir = tmp_path / "outside-pi-target"
    outside_sentinel = outside_dir / "node_modules/sentinel.txt"
    outside_sentinel.parent.mkdir(parents=True, exist_ok=True)
    outside_sentinel.write_text("must-survive\n", encoding="utf-8")

    npm_path = bin_dir / "npm"
    orig_npm = npm_path.read_text(encoding="utf-8")
    symlink_flag = tmp_path / "INJECT_PI_SYMLINK"
    symlink_flag.write_text("1", encoding="utf-8")
    try:
        npm_path.write_text(
            orig_npm.replace(
                "    (next_dir / 'BUILD_ID').write_text(f'synthetic-{version}\\n', encoding='utf-8')",
                "    (next_dir / 'BUILD_ID').write_text(f'synthetic-{version}\\n', encoding='utf-8')\n"
                f"    if __import__('pathlib').Path({str(symlink_flag)!r}).exists():\n"
                f"        __import__('pathlib').Path({str(symlink_flag)!r}).unlink()\n"
                "        _pi = CHECKOUT / 'backend/src/trading_max/synthesis/_pi'\n"
                "        __import__('shutil').rmtree(_pi, ignore_errors=True)\n"
                "        _pi.parent.mkdir(parents=True, exist_ok=True)\n"
                f"        _pi.symlink_to({str(outside_dir)!r})",
            ),
            encoding="utf-8",
        )
        hub_res = subprocess.run(
            ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.22"],
            cwd=checkout,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
        assert hub_res.returncode == 0, hub_res.stdout + hub_res.stderr
        assert outside_sentinel.is_file()
        assert outside_sentinel.read_text(encoding="utf-8") == "must-survive\n"
        assert (checkout / "backend/src/trading_max/synthesis/_pi").is_symlink()
    finally:
        npm_path.write_text(orig_npm, encoding="utf-8")
        symlink_flag.unlink(missing_ok=True)


def test_bridge_released_v20_first_hop_in_place_rename_and_hub_move(
    tmp_path: Path, research_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exercise the real 3-hop chain: released v1.97.20 -> bridge v1.97.23 -> in-place rename v1.97.25 -> hub move v1.97.27."""
    released_upgrade_bytes = subprocess.check_output(
        [
            GIT,
            *_ISOLATED_GIT_CONFIG_ARGS,
            "-C",
            str(ROOT),
            "show",
            "v1.97.20:deploy/local/upgrade.sh",
        ],
        env=_isolated_git_env(),
        timeout=30,
    )
    released_start_bytes = subprocess.check_output(
        [
            GIT,
            *_ISOLATED_GIT_CONFIG_ARGS,
            "-C",
            str(ROOT),
            "show",
            "v1.97.20:deploy/local/start.sh",
        ],
        env=_isolated_git_env(),
        timeout=30,
    )

    home = tmp_path / "home"
    home.mkdir()
    state_root = tmp_path / "chain-state"
    bin_dir = tmp_path / "bin"
    api_port, web_port = _free_ports(2)
    checkout = tmp_path / "chain-checkout"
    checkout.mkdir()

    _copy_legacy_checkout_sources(checkout)
    _configure_legacy_checkout_files(checkout, version="1.97.20")

    bridge_upgrade_bytes = (ROOT / "deploy/local/upgrade.sh").read_bytes()
    bridge_start_bytes = (ROOT / "deploy/local/start.sh").read_bytes()

    _configure_synthetic_venv(checkout, [checkout / "backend" / "src", checkout])

    _git("init", "--template=", "-b", "main", cwd=checkout)
    _configure_isolated_repo(checkout)

    (checkout / "deploy/local/upgrade.sh").write_bytes(released_upgrade_bytes)
    (checkout / "deploy/local/upgrade.sh").chmod(0o755)
    (checkout / "deploy/local/start.sh").write_bytes(released_start_bytes)
    (checkout / "deploy/local/start.sh").chmod(0o755)
    (checkout / "VERSION").write_text("1.97.20\n", encoding="utf-8")
    _set_package_version(checkout, "1.97.20")
    _git("add", "-A", cwd=checkout)
    _git("commit", "-m", "synthetic released v1.97.20", cwd=checkout)
    _git("tag", "-a", "v1.97.20", "-m", "Synthetic 1.97.20", cwd=checkout)
    v20_sha = _git("rev-parse", "HEAD", cwd=checkout)

    (checkout / "deploy/local/upgrade.sh").write_bytes(bridge_upgrade_bytes)
    (checkout / "deploy/local/upgrade.sh").chmod(0o755)
    (checkout / "deploy/local/start.sh").write_bytes(bridge_start_bytes)
    (checkout / "deploy/local/start.sh").chmod(0o755)
    _rewrite_api_entrypoint_scripts(checkout, legacy=True)
    (checkout / "pyproject.toml").write_text(
        _render_synthetic_root_pyproject(
            version="1.97.23",
            members=("backend",),
            packaged_api=False,
        ),
        encoding="utf-8",
    )
    (checkout / "VERSION").write_text("1.97.23\n", encoding="utf-8")
    _set_package_version(checkout, "1.97.23")
    _git("add", "-A", cwd=checkout)
    _git("commit", "-m", "synthetic bridge v1.97.23", cwd=checkout)
    _git("tag", "-a", "v1.97.23", "-m", "Synthetic 1.97.23", cwd=checkout)
    v23_sha = _git("rev-parse", "HEAD", cwd=checkout)

    (checkout / "VERSION").write_text("1.97.24\n", encoding="utf-8")
    _set_package_version(checkout, "1.97.24")
    (checkout / "apps/web/FORCE_WEB_BUILD_FAIL").write_text("fail\n", encoding="utf-8")
    _git("add", "-A", cwd=checkout)
    _git("commit", "-m", "synthetic broken bridge v1.97.24", cwd=checkout)
    _git("tag", "-a", "v1.97.24", "-m", "Synthetic 1.97.24", cwd=checkout)

    _git("checkout", "--detach", "refs/tags/v1.97.23", cwd=checkout)
    _write_synthetic_api_pyproject(checkout / "services/api/pyproject.toml", version="1.97.25")
    (checkout / "pyproject.toml").write_text(
        _render_synthetic_root_pyproject(
            version="1.97.25",
            members=("backend", "services/api"),
            packaged_api=True,
        ),
        encoding="utf-8",
    )
    _rewrite_api_uvicorn_and_imports(checkout / "services/api/trading_max_api", legacy=False)
    _rewrite_api_entrypoint_scripts(checkout, legacy=False)
    _rewrite_package_json_api_scripts(checkout, legacy=False)
    _rewrite_onboarding_api_module(checkout / "backend/src", legacy=False)
    (checkout / "VERSION").write_text("1.97.25\n", encoding="utf-8")
    _set_package_version(checkout, "1.97.25")
    _git("add", "-A", cwd=checkout)
    _git("commit", "-m", "synthetic in-place import rename v1.97.25", cwd=checkout)
    _git("tag", "-a", "v1.97.25", "-m", "Synthetic 1.97.25", cwd=checkout)
    v25_sha = _git("rev-parse", "HEAD", cwd=checkout)

    (checkout / "hub").mkdir(exist_ok=True)
    _git("mv", "backend", "hub/backend", cwd=checkout)
    _git("mv", "services/api", "hub/api", cwd=checkout)
    if (checkout / "services/__init__.py").is_file():
        _git("rm", "-f", "services/__init__.py", cwd=checkout)
    for api_py in (checkout / "hub/api/trading_max_api").rglob("*.py"):
        text = api_py.read_text(encoding="utf-8")
        updated = text.replace(
            'parents[3] / "backend" / "migrations"',
            'parents[3] / "hub" / "backend" / "migrations"',
        )
        if updated != text:
            api_py.write_text(updated, encoding="utf-8")
    cli_py = checkout / "hub/backend/src/trading_max/cli.py"
    cli_py.write_text(
        cli_py.read_text(encoding="utf-8").replace(
            'app_root / "backend" / "migrations"',
            'app_root / "hub" / "backend" / "migrations"',
        ),
        encoding="utf-8",
    )
    gi = checkout / ".gitignore"
    gi_text = gi.read_text(encoding="utf-8")
    if "!hub/backend/src/trading_max/reference/data/" not in gi_text:
        gi.write_text(
            gi_text.rstrip()
            + "\n!hub/backend/src/trading_max/reference/data/\n"
            + "hub/backend/src/trading_max/reference/data/*\n"
            + "!hub/backend/src/trading_max/reference/data/*.json\n",
            encoding="utf-8",
        )
    (checkout / "VERSION").write_text("1.97.26\n", encoding="utf-8")
    _set_package_version(checkout, "1.97.26")
    _git("add", "-A", cwd=checkout)
    _git("commit", "-m", "synthetic misconfigured hub move v1.97.26", cwd=checkout)
    _git("tag", "-a", "v1.97.26", "-m", "Synthetic 1.97.26", cwd=checkout)

    (checkout / "pyproject.toml").write_text(
        _render_synthetic_root_pyproject(
            version="1.97.27",
            members=("hub/backend", "hub/api"),
            packaged_api=True,
        ),
        encoding="utf-8",
    )
    _write_synthetic_api_pyproject(checkout / "hub/api/pyproject.toml", version="1.97.27")
    _rewrite_package_json_oauth_prefix(checkout, legacy=False)
    (checkout / "VERSION").write_text("1.97.27\n", encoding="utf-8")
    _set_package_version(checkout, "1.97.27")
    _git("add", "-A", cwd=checkout)
    _git("commit", "-m", "synthetic valid hub move v1.97.27", cwd=checkout)
    _git("tag", "-a", "v1.97.27", "-m", "Synthetic 1.97.27", cwd=checkout)
    v27_sha = _git("rev-parse", "HEAD", cwd=checkout)

    _git("checkout", "-B", "main", v20_sha, cwd=checkout)
    shutil.rmtree(checkout / "hub", ignore_errors=True)

    launchctl = _build_mock_launchctl(bin_dir, home)
    node_bin = _build_tool_shims(bin_dir, checkout)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("TRADING_MAX_STATE_ROOT", str(state_root))
    monkeypatch.setenv("TRADING_MAX_LAUNCHCTL", str(launchctl))
    monkeypatch.setenv("TRADING_MAX_NODE_BINARY", str(node_bin))
    monkeypatch.setenv("PYTHON_KEYRING_BACKEND", "keyring.backends.null.Keyring")

    _seed_broker_preview_state(
        state_root, research_root, monkeypatch, api_port=api_port, web_port=web_port
    )
    env = {
        **_isolated_git_env(home=home),
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "TRADING_MAX_STATE_ROOT": str(state_root),
        "TRADING_MAX_LAUNCHCTL": str(launchctl),
        "TRADING_MAX_NODE_BINARY": str(node_bin),
        "TRADING_MAX_API_PORT": str(api_port),
        "TRADING_MAX_WEB_PORT": str(web_port),
        "PYTHON_KEYRING_BACKEND": "keyring.backends.null.Keyring",
    }
    subprocess.run(
        [str(bin_dir / "npm"), "run", "oauth:install"],
        cwd=checkout,
        env=env,
        check=True,
        timeout=30,
    )
    subprocess.run(
        [str(bin_dir / "npm"), "--prefix", "apps/web", "run", "build"],
        cwd=checkout,
        env=env,
        check=True,
        timeout=30,
    )

    fg_proc = subprocess.Popen(
        ["/bin/bash", str(checkout / "deploy/local/start.sh")],
        cwd=checkout,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        ready0, web0 = _wait_ready(api_port, web_port)
        assert ready0["status"] == "ready"
        assert web0 == "synthetic-1.97.20"

        upgrade = str(checkout / "deploy/local/upgrade.sh")
        bad_hop1 = subprocess.run(
            ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.24"],
            cwd=checkout,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
        assert bad_hop1.returncode != 0
        assert _git("rev-parse", "HEAD", cwd=checkout) == v20_sha
        ready_rb, web_rb = _wait_ready(api_port, web_port)
        assert ready_rb["status"] == "ready"
        assert web_rb == "synthetic-1.97.20"

        hop1 = subprocess.run(
            ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.23"],
            cwd=checkout,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
        assert hop1.returncode == 0, hop1.stdout + hop1.stderr
        assert _git("rev-parse", "HEAD", cwd=checkout) == v23_sha
        assert (checkout / "deploy/local/upgrade.sh").read_bytes() == bridge_upgrade_bytes
        assert (checkout / "deploy/local/upgrade.sh").read_bytes() != released_upgrade_bytes
        ready1, web1 = _wait_ready(api_port, web_port)
        assert ready1["status"] == "ready"
        assert web1 == "synthetic-1.97.23"

        hop2 = subprocess.run(
            ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.25"],
            cwd=checkout,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
        assert hop2.returncode == 0, hop2.stdout + hop2.stderr
        assert _git("rev-parse", "HEAD", cwd=checkout) == v25_sha
        assert (checkout / "backend/migrations/0001_initial.sql").is_file()
        assert (checkout / "services/api/trading_max_api/__init__.py").is_file()
        assert not (checkout / "hub").exists()
        ready2, web2 = _wait_ready(api_port, web_port)
        assert ready2["status"] == "ready"
        assert web2 == "synthetic-1.97.25"
        fg2_pid = int((state_root / "runtime/start.pid").read_text(encoding="utf-8").strip())
        desc2, _ = _collect_descendants(fg2_pid)
        args2 = _ps_args_for_pids([fg2_pid, *desc2])
        assert any("-m trading_max_api" in cmd for cmd in args2), args2
        assert not any("services.api.trading_max_api" in cmd for cmd in args2), args2

        bad_hop3 = subprocess.run(
            ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.26"],
            cwd=checkout,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
        assert bad_hop3.returncode != 0
        assert _git("rev-parse", "HEAD", cwd=checkout) == v25_sha
        ready_rb3, web_rb3 = _wait_ready(api_port, web_port)
        assert ready_rb3["status"] == "ready"
        assert web_rb3 == "synthetic-1.97.25"

        hop3 = subprocess.run(
            ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.27"],
            cwd=checkout,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
        assert hop3.returncode == 0, hop3.stdout + hop3.stderr
        assert _git("rev-parse", "HEAD", cwd=checkout) == v27_sha
        assert (checkout / "hub/backend/migrations/0001_initial.sql").is_file()
        assert (checkout / "hub/api/trading_max_api/__init__.py").is_file()
        assert not (checkout / "backend/migrations").exists()
        assert not (checkout / "backend/src/trading_max/synthesis/_pi/node_modules").exists()
        assert (
            checkout
            / "hub/backend/src/trading_max/synthesis/_pi/node_modules/@earendil-works/pi-ai/package.json"
        ).is_file()
        ready3, web3 = _wait_ready(api_port, web_port)
        assert ready3["status"] == "ready"
        assert web3 == "synthetic-1.97.27"
    finally:
        if fg_proc.poll() is None:
            _stop_pid_tree(fg_proc.pid)
        pid_file = state_root / "runtime/start.pid"
        if pid_file.is_file():
            with suppress(Exception):
                _stop_pid_tree(int(pid_file.read_text(encoding="utf-8").strip()))
        _cleanup_mock_services(home, state_root)


def test_bridge_readme_two_step_commands_are_copy_paste_valid_shell() -> None:
    """deploy/local/README.md names v1.97.23 for hop 1 and uses a required shell variable for hop 2 without hardcoded tags or angle-bracket redirections."""
    readme = (ROOT / "deploy/local/README.md").read_text(encoding="utf-8")
    assert "TRADING_MAX_APP_ROOT=/path/to/trading-max /path/to/upgrade.sh v1.97.23" in readme
    assert "v1.97.21" not in readme
    section_match = re.search(
        r"### Upgrading across the Hub layout move\n(.*?)(?=\n## |\Z)",
        readme,
        flags=re.DOTALL,
    )
    assert section_match is not None
    section = section_match.group(1)
    bash_blocks = re.findall(r"```bash\n(.*?)```", section, flags=re.DOTALL)
    assert len(bash_blocks) >= 2
    assert "deploy/local/upgrade.sh v1.97.23" in bash_blocks[0]
    assert "${TARGET_TAG:?" in bash_blocks[1]
    assert not re.search(r"\bv\d+\.\d+\.\d+\b", bash_blocks[1]), bash_blocks[1]
    for snippet in bash_blocks:
        assert not re.search(r"<[A-Za-z0-9_-]+>", snippet), snippet
        check = subprocess.run(
            ["/bin/bash", "-n"],
            input=snippet,
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
        assert check.returncode == 0, f"{snippet}\n{check.stderr}"

    unset_env = {k: v for k, v in os.environ.items() if k != "TARGET_TAG"}
    unset_run = subprocess.run(
        ["/bin/bash", "-c", bash_blocks[1]],
        env=unset_env,
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    assert unset_run.returncode != 0
    assert "TARGET_TAG" in unset_run.stderr


@pytest.fixture(scope="module")
def _worker_flag_probe_env(
    tmp_path_factory: pytest.TempPathFactory,
) -> dict:
    tmp_path = tmp_path_factory.mktemp("worker-flag-probe")
    home = tmp_path / "home"
    home.mkdir()
    state_root = tmp_path / "state"
    bin_dir = tmp_path / "bin"
    api_port, web_port = _free_ports(2)
    checkout = _create_synthetic_checkout(tmp_path)
    _configure_synthetic_venv(
        checkout,
        [checkout / "backend" / "src", checkout, checkout / "services" / "api"],
    )
    launchctl = _build_mock_launchctl(bin_dir, home)
    node_bin = _build_tool_shims(bin_dir, checkout)
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("HOME", str(home))
        mp.setenv("TRADING_MAX_STATE_ROOT", str(state_root))
        mp.setenv("TRADING_MAX_LAUNCHCTL", str(launchctl))
        mp.setenv("TRADING_MAX_NODE_BINARY", str(node_bin))
        mp.setenv("PYTHON_KEYRING_BACKEND", "keyring.backends.null.Keyring")
        prepare_destination(state_root)
        assert cli_setup(state_root) == 0
    env_path = state_root / "secrets" / "trading_max.env"
    lines = [
        line
        for line in env_path.read_text(encoding="utf-8").splitlines()
        if not line.startswith(
            ("TRADING_MAX_API_PORT=", "TRADING_MAX_WEB_PORT=", "TRADING_MAX_API_HOST=")
        )
    ]
    lines.extend(
        [
            "TRADING_MAX_API_HOST=127.0.0.1",
            f"TRADING_MAX_API_PORT={api_port}",
            f"TRADING_MAX_WEB_PORT={web_port}",
        ]
    )
    env_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    env = {
        **_isolated_git_env(home=home),
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "TRADING_MAX_STATE_ROOT": str(state_root),
        "TRADING_MAX_LAUNCHCTL": str(launchctl),
        "TRADING_MAX_NODE_BINARY": str(node_bin),
        "TRADING_MAX_API_PORT": str(api_port),
        "TRADING_MAX_WEB_PORT": str(web_port),
        "PYTHON_KEYRING_BACKEND": "keyring.backends.null.Keyring",
    }
    env.pop("PYTHONPATH", None)
    return {
        "tmp_path": tmp_path,
        "checkout": checkout,
        "state_root": state_root,
        "env": env,
    }


@pytest.mark.parametrize(
    "py_flags",
    [
        ["-R"],
        ["-u"],
        ["-X", "dev"],
        ["-Xdev"],
        ["-W", "ignore"],
        ["-Wignore"],
        ["-IR"],
    ],
    ids=["R", "u", "X_dev", "Xdev", "W_ignore", "Wignore", "IR"],
)
@pytest.mark.parametrize(
    "module_name",
    [
        "services.api.trading_max_api.worker_main",
        "trading_max_api.worker_main",
    ],
    ids=["legacy_mod", "new_mod"],
)
def test_bridge_verify_stopped_recognizes_python_interpreter_flags(
    _worker_flag_probe_env: dict,
    py_flags: list[str],
    module_name: str,
) -> None:
    """Real worker processes launched with Python interpreter flags must be detected by stop-write verification for both module names."""
    checkout = _worker_flag_probe_env["checkout"]
    state_root = _worker_flag_probe_env["state_root"]
    env = _worker_flag_probe_env["env"]
    upgrade = str(checkout / "deploy/local/upgrade.sh")
    dummy_backup = _worker_flag_probe_env["tmp_path"] / "nonexistent-backup"

    worker = subprocess.Popen(
        [str(checkout / ".venv/bin/python"), *py_flags, "-m", module_name],
        cwd=checkout,
        env={
            **env,
            "TRADING_MAX_STATE_ROOT": str(state_root),
        },
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        time.sleep(0.45)
        assert worker.poll() is None, f"worker exited early for flags={py_flags} mod={module_name}"
        res = subprocess.run(
            [
                "/bin/bash",
                upgrade,
                "--state-root",
                str(state_root),
                "--restore-backup",
                str(dummy_backup),
            ],
            cwd=checkout,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        assert res.returncode == 65, res.stdout + res.stderr
        assert "writers still active" in res.stderr, res.stderr
        assert str(worker.pid) in res.stderr, res.stderr
        assert worker.poll() is None
    finally:
        if worker.poll() is None:
            _stop_pid_tree(worker.pid)


def test_bridge_nested_worktree_and_cwd_only_process_ownership_conflicts(
    tmp_path: Path, research_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nested A/.worktrees/B checkouts, contradictory roots, and cwd-only processes must be treated as conflicts without killing them."""
    home = tmp_path / "home"
    home.mkdir()
    state_root = tmp_path / "shared-state"
    bin_dir = tmp_path / "bin"
    api_port, web_port = _free_ports(2)

    checkout_a = _create_synthetic_checkout(tmp_path, dir_name="checkout-a")
    exclude_file = checkout_a / ".git/info/exclude"
    exclude_file.write_text(
        exclude_file.read_text(encoding="utf-8") + "\n.worktrees/\n",
        encoding="utf-8",
    )
    nested_parent = checkout_a / ".worktrees"
    nested_parent.mkdir()
    checkout_b = nested_parent / "B"
    _git("worktree", "add", "--detach", str(checkout_b), "HEAD", cwd=checkout_a)
    for api_py in (checkout_b / "services/api/trading_max_api").rglob("*.py"):
        txt = api_py.read_text(encoding="utf-8")
        if "services.api.trading_max_api" in txt:
            api_py.write_text(
                txt.replace("services.api.trading_max_api", "trading_max_api"),
                encoding="utf-8",
            )
    b_venv_py = _configure_synthetic_venv(
        checkout_b, [checkout_b / "backend" / "src", checkout_b / "services" / "api"]
    )

    launchctl = _build_mock_launchctl(bin_dir, home)
    node_bin = _build_tool_shims(bin_dir, checkout_a)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("TRADING_MAX_STATE_ROOT", str(state_root))
    monkeypatch.setenv("TRADING_MAX_LAUNCHCTL", str(launchctl))
    monkeypatch.setenv("TRADING_MAX_NODE_BINARY", str(node_bin))
    monkeypatch.setenv("PYTHON_KEYRING_BACKEND", "keyring.backends.null.Keyring")

    _seed_broker_preview_state(
        state_root, research_root, monkeypatch, api_port=api_port, web_port=web_port
    )
    env = {
        **_isolated_git_env(home=home),
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "TRADING_MAX_STATE_ROOT": str(state_root),
        "TRADING_MAX_LAUNCHCTL": str(launchctl),
        "TRADING_MAX_NODE_BINARY": str(node_bin),
        "TRADING_MAX_API_PORT": str(api_port),
        "TRADING_MAX_WEB_PORT": str(web_port),
        "PYTHON_KEYRING_BACKEND": "keyring.backends.null.Keyring",
    }
    env.pop("PYTHONPATH", None)
    subprocess.run(
        [str(bin_dir / "npm"), "run", "oauth:install"],
        cwd=checkout_a,
        env=env,
        check=True,
        timeout=30,
    )
    subprocess.run(
        [str(bin_dir / "npm"), "--prefix", "apps/web", "run", "build"],
        cwd=checkout_a,
        env=env,
        check=True,
        timeout=30,
    )

    upgrade_a = str(checkout_a / "deploy/local/upgrade.sh")

    nested_worker = subprocess.Popen(
        [str(b_venv_py), "-m", "trading_max_api.worker_main"],
        cwd=checkout_b,
        env={
            **env,
            "TRADING_MAX_STATE_ROOT": str(state_root),
        },
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        time.sleep(0.5)
        assert nested_worker.poll() is None
        res_nested = subprocess.run(
            ["/bin/bash", upgrade_a, "--trust-local-tag", "v1.97.17"],
            cwd=checkout_a,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        assert res_nested.returncode == 65, res_nested.stdout + res_nested.stderr
        assert "writer conflict" in res_nested.stderr, res_nested.stderr
        assert str(nested_worker.pid) in res_nested.stderr, res_nested.stderr
        assert "manually" in res_nested.stderr, res_nested.stderr
        assert nested_worker.poll() is None
    finally:
        if nested_worker.poll() is None:
            _stop_pid_tree(nested_worker.pid)

    contra_pp_worker = subprocess.Popen(
        [
            str(checkout_a / ".venv/bin/python"),
            "-m",
            "services.api.trading_max_api.worker_main",
        ],
        cwd=checkout_a,
        env={
            **env,
            "PYTHONPATH": f"{checkout_b / 'backend' / 'src'}{os.pathsep}{checkout_b}",
            "TRADING_MAX_STATE_ROOT": str(state_root),
        },
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        time.sleep(0.5)
        assert contra_pp_worker.poll() is None
        res_contra_pp = subprocess.run(
            ["/bin/bash", upgrade_a, "--trust-local-tag", "v1.97.17"],
            cwd=checkout_a,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        assert res_contra_pp.returncode == 65, res_contra_pp.stdout + res_contra_pp.stderr
        assert "writer conflict" in res_contra_pp.stderr, res_contra_pp.stderr
        assert str(contra_pp_worker.pid) in res_contra_pp.stderr, res_contra_pp.stderr
        assert "manually" in res_contra_pp.stderr, res_contra_pp.stderr
        assert contra_pp_worker.poll() is None
    finally:
        if contra_pp_worker.poll() is None:
            _stop_pid_tree(contra_pp_worker.pid)

    userbase = tmp_path / "cwd-only-userbase"
    ub_site = (
        userbase
        / "lib"
        / f"python{sys.version_info.major}.{sys.version_info.minor}"
        / "site-packages"
    )
    ub_site.mkdir(parents=True, exist_ok=True)
    (ub_site / "tm_b_only.pth").write_text(
        f"{checkout_b / 'backend' / 'src'}\n"
        f"{checkout_b / 'services' / 'api'}\n"
        f"{_host_site_packages()}\n",
        encoding="utf-8",
    )
    base_py = Path(sys.executable).resolve()
    cwd_only_env = {k: v for k, v in env.items() if k not in {"PYTHONPATH", "VIRTUAL_ENV"}}
    cwd_only_env["PYTHONUSERBASE"] = str(userbase)
    cwd_only_env["TRADING_MAX_STATE_ROOT"] = str(state_root)
    cwd_only_worker = subprocess.Popen(
        [str(base_py), "-m", "trading_max_api.worker_main"],
        cwd=checkout_a,
        env=cwd_only_env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        time.sleep(0.5)
        assert cwd_only_worker.poll() is None
        res_cwd_only = subprocess.run(
            ["/bin/bash", upgrade_a, "--trust-local-tag", "v1.97.17"],
            cwd=checkout_a,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        assert res_cwd_only.returncode == 65, res_cwd_only.stdout + res_cwd_only.stderr
        assert "writer conflict" in res_cwd_only.stderr, res_cwd_only.stderr
        assert "only cwd matches" in res_cwd_only.stderr, res_cwd_only.stderr
        assert str(cwd_only_worker.pid) in res_cwd_only.stderr, res_cwd_only.stderr
        assert "manually" in res_cwd_only.stderr, res_cwd_only.stderr
        assert cwd_only_worker.poll() is None
    finally:
        if cwd_only_worker.poll() is None:
            _stop_pid_tree(cwd_only_worker.pid)

    brew_py312 = Path("/opt/homebrew/bin/python3.12")
    if sys.platform == "darwin" and brew_py312.is_file() and os.access(brew_py312, os.X_OK):
        brew_venv = checkout_b / ".venv-brew"
        subprocess.run([str(brew_py312), "-m", "venv", str(brew_venv)], check=True, timeout=30)
        brew_sp = brew_venv / "lib/python3.12/site-packages"
        brew_sp.mkdir(parents=True, exist_ok=True)
        (brew_sp / "checkout_b.pth").write_text(
            f"{checkout_b / 'backend' / 'src'}\n"
            f"{checkout_b / 'services' / 'api'}\n"
            f"{_host_site_packages()}\n",
            encoding="utf-8",
        )
        brew_env = {k: v for k, v in env.items() if k not in {"PYTHONPATH", "VIRTUAL_ENV"}}
        brew_env["PYTHON_KEYRING_BACKEND"] = "keyring.backends.null.Keyring"
        brew_env["TRADING_MAX_STATE_ROOT"] = str(state_root)
        brew_worker = subprocess.Popen(
            [str(brew_venv / "bin/python"), "-m", "trading_max_api.worker_main"],
            cwd=checkout_a,
            env=brew_env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        try:
            time.sleep(0.5)
            assert brew_worker.poll() is None
            res_brew = subprocess.run(
                ["/bin/bash", upgrade_a, "--trust-local-tag", "v1.97.17"],
                cwd=checkout_a,
                env=env,
                capture_output=True,
                text=True,
                check=False,
                timeout=30,
            )
            assert res_brew.returncode == 65, res_brew.stdout + res_brew.stderr
            assert "writer conflict" in res_brew.stderr, res_brew.stderr
            assert "only cwd matches" in res_brew.stderr, res_brew.stderr
            assert str(brew_worker.pid) in res_brew.stderr, res_brew.stderr
            assert "manually" in res_brew.stderr, res_brew.stderr
            assert brew_worker.poll() is None
        finally:
            if brew_worker.poll() is None:
                _stop_pid_tree(brew_worker.pid)
            shutil.rmtree(brew_venv, ignore_errors=True)

    _cleanup_mock_services(home, state_root)


def test_bridge_restore_backup_verifies_commit_and_web_build_id_separately(
    upgrade_env: dict,
) -> None:
    """Restore verifies both commit and Web BUILD_ID separately for snapshot-restored and rebuilt checkouts, preserving snapshots and retryable journals on mismatch."""
    checkout = upgrade_env["checkout"]
    state_root = upgrade_env["state_root"]
    bin_dir = upgrade_env["bin_dir"]
    env = upgrade_env["env"]
    upgrade = str(checkout / "deploy/local/upgrade.sh")

    _create_hub_layout_tags(checkout, bin_dir, env)
    prev_sha = _git("rev-parse", "HEAD", cwd=checkout)

    (checkout / ".build-info.json").write_text(
        json.dumps({"version": "1.97.16", "git_commit": prev_sha}, indent=2) + "\n",
        encoding="utf-8",
    )

    rb_env = {**env, "TRADING_MAX_UPGRADE_WAIT_SECONDS": "6"}
    incompat_res = subprocess.run(
        ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.24"],
        cwd=checkout,
        env=rb_env,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    assert incompat_res.returncode != 0
    journal = json.loads(
        (checkout / ".git/trading-max-upgrade-journal.json").read_text(encoding="utf-8")
    )
    assert journal["phase"] == "stopped_incompatible"
    assert journal["previous_runtime_verified"] is True
    assert journal["previous_runtime_source"] == "saved"
    assert journal["previous_verified_commit"] == prev_sha
    assert journal["previous_verified_web_build_id"] == "synthetic-1.97.16"
    assert _git("rev-parse", "HEAD", cwd=checkout) == prev_sha

    backup_dir = Path(journal["backup_dir"])
    saved_runtime_dir = Path(journal["saved_runtime_dir"])
    saved_manifest = saved_runtime_dir / "manifest.json"
    assert backup_dir.is_dir()
    assert saved_runtime_dir.is_dir()

    force_uv_fail = checkout.parent / "FORCE_UV_GLOBAL_FAIL"
    force_npm_fail = checkout.parent / "FORCE_NPM_GLOBAL_FAIL"
    locked_manifest: Path | None = None
    try:
        (checkout / "apps/web/.next/BUILD_ID").write_text("WRONG-BUILD-ID\n", encoding="utf-8")
        saved_manifest.chmod(0o000)
        locked_manifest = saved_manifest
        force_uv_fail.write_text("offline\n", encoding="utf-8")
        force_npm_fail.write_text("offline\n", encoding="utf-8")

        fail_tampered = subprocess.run(
            [
                "/bin/bash",
                upgrade,
                "--state-root",
                str(state_root),
                "--restore-backup",
                str(backup_dir),
            ],
            cwd=checkout,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        assert fail_tampered.returncode != 0
        assert saved_runtime_dir.is_dir()
        assert backup_dir.is_dir()
        j_fail = json.loads(
            (checkout / ".git/trading-max-upgrade-journal.json").read_text(encoding="utf-8")
        )
        assert j_fail["phase"] == "stopped_incompatible"

        locked_manifest.chmod(0o600)
        locked_manifest = None

        ok_restore = subprocess.run(
            [
                "/bin/bash",
                upgrade,
                "--state-root",
                str(state_root),
                "--restore-backup",
                str(backup_dir),
            ],
            cwd=checkout,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=90,
        )
        assert ok_restore.returncode == 0, ok_restore.stdout + ok_restore.stderr
        assert (checkout / "apps/web/.next/BUILD_ID").read_text(
            encoding="utf-8"
        ).strip() == "synthetic-1.97.16"
        j_done = json.loads(
            (checkout / ".git/trading-max-upgrade-journal.json").read_text(encoding="utf-8")
        )
        assert j_done["phase"] == "restored"
    finally:
        if locked_manifest is not None and locked_manifest.exists():
            with suppress(OSError):
                locked_manifest.chmod(0o600)
        force_uv_fail.unlink(missing_ok=True)
        force_npm_fail.unlink(missing_ok=True)

    uv_path = bin_dir / "uv"
    npm_path = bin_dir / "npm"
    orig_uv = uv_path.read_text(encoding="utf-8")
    orig_npm = npm_path.read_text(encoding="utf-8")
    sabotage_flag = checkout.parent / "SABOTAGE_SNAPSHOT_FOR_REBUILD"
    rebuild_bid_flag = checkout.parent / "USE_REBUILT_BUILD_ID"
    locked_manifest_2: Path | None = None
    try:
        sabotage_flag.write_text("1", encoding="utf-8")
        uv_path.write_text(
            orig_uv.replace(
                "    if cmd == 'trading-max':",
                "    if cmd == 'trading-max':\n"
                f"        if __import__('pathlib').Path({str(sabotage_flag)!r}).exists():\n"
                f"            __import__('pathlib').Path({str(sabotage_flag)!r}).unlink()\n"
                "            for _rt in (CHECKOUT / '.git').glob('upgrade-runtime-*'):\n"
                "                _mf = _rt / 'manifest.json'\n"
                "                if _mf.is_file():\n"
                "                    _mf.chmod(0o000)\n"
                f"            __import__('pathlib').Path({str(rebuild_bid_flag)!r}).write_text('1', encoding='utf-8')",
            ),
            encoding="utf-8",
        )
        npm_path.write_text(
            orig_npm.replace(
                "    (next_dir / 'BUILD_ID').write_text(f'synthetic-{version}\\n', encoding='utf-8')",
                f"    _bid = f'rebuilt-{{version}}-own' if __import__('pathlib').Path({str(rebuild_bid_flag)!r}).exists() else f'synthetic-{{version}}'\n"
                "    (next_dir / 'BUILD_ID').write_text(f'{_bid}\\n', encoding='utf-8')",
            ),
            encoding="utf-8",
        )
        incompat_res_2 = subprocess.run(
            ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.24"],
            cwd=checkout,
            env=rb_env,
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
        assert incompat_res_2.returncode != 0
        uv_path.write_text(orig_uv, encoding="utf-8")
        npm_path.write_text(orig_npm, encoding="utf-8")

        journal_2 = json.loads(
            (checkout / ".git/trading-max-upgrade-journal.json").read_text(encoding="utf-8")
        )
        assert journal_2["phase"] == "stopped_incompatible"
        assert journal_2["previous_runtime_verified"] is True
        assert journal_2["previous_runtime_source"] == "rebuilt"
        assert journal_2["previous_verified_commit"] == prev_sha
        assert journal_2["previous_verified_web_build_id"] == "rebuilt-1.97.16-own"

        binfo = json.loads((checkout / ".build-info.json").read_text(encoding="utf-8"))
        assert binfo["git_commit"] == prev_sha
        assert binfo["web_build_id"] == "rebuilt-1.97.16-own"
        assert (checkout / "apps/web/.next/BUILD_ID").read_text(
            encoding="utf-8"
        ).strip() == "rebuilt-1.97.16-own"

        backup_dir_2 = Path(journal_2["backup_dir"])
        saved_runtime_dir_2 = Path(journal_2["saved_runtime_dir"])
        locked_manifest_2 = saved_runtime_dir_2 / "manifest.json"
        rebuilt_next_copy = checkout.parent / "rebuilt-next-copy"
        shutil.copytree(checkout / "apps/web/.next", rebuilt_next_copy)
        force_uv_fail.write_text("offline\n", encoding="utf-8")
        force_npm_fail.write_text("offline\n", encoding="utf-8")

        (checkout / "apps/web/.next/BUILD_ID").write_text("WRONG-REBUILT-ID\n", encoding="utf-8")
        fail_rebuilt_mismatch = subprocess.run(
            [
                "/bin/bash",
                upgrade,
                "--state-root",
                str(state_root),
                "--restore-backup",
                str(backup_dir_2),
            ],
            cwd=checkout,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        assert fail_rebuilt_mismatch.returncode != 0
        assert saved_runtime_dir_2.is_dir()
        assert backup_dir_2.is_dir()
        j_fail_2 = json.loads(
            (checkout / ".git/trading-max-upgrade-journal.json").read_text(encoding="utf-8")
        )
        assert j_fail_2["phase"] == "stopped_incompatible"

        shutil.rmtree(checkout / "apps/web/.next", ignore_errors=True)
        shutil.copytree(rebuilt_next_copy, checkout / "apps/web/.next")
        ok_rebuilt_restore = subprocess.run(
            [
                "/bin/bash",
                upgrade,
                "--state-root",
                str(state_root),
                "--restore-backup",
                str(backup_dir_2),
            ],
            cwd=checkout,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=90,
        )
        assert ok_rebuilt_restore.returncode == 0, (
            ok_rebuilt_restore.stdout + ok_rebuilt_restore.stderr
        )
        assert (checkout / "apps/web/.next/BUILD_ID").read_text(
            encoding="utf-8"
        ).strip() == "rebuilt-1.97.16-own"
        j_done_2 = json.loads(
            (checkout / ".git/trading-max-upgrade-journal.json").read_text(encoding="utf-8")
        )
        assert j_done_2["phase"] == "restored"
    finally:
        if locked_manifest_2 is not None and locked_manifest_2.exists():
            with suppress(OSError):
                locked_manifest_2.chmod(0o600)
        sabotage_flag.unlink(missing_ok=True)
        rebuild_bid_flag.unlink(missing_ok=True)
        force_uv_fail.unlink(missing_ok=True)
        force_npm_fail.unlink(missing_ok=True)
        uv_path.write_text(orig_uv, encoding="utf-8")
        npm_path.write_text(orig_npm, encoding="utf-8")


def test_bridge_cross_layout_rollback_and_recover_preserve_preexisting_target_helper(
    upgrade_env: dict,
) -> None:
    """Rollback and --recover preserve pre-existing target-side helper caches and only remove helper dirs created by the transaction."""
    checkout = upgrade_env["checkout"]
    bin_dir = upgrade_env["bin_dir"]
    tmp_path = upgrade_env["tmp_path"]
    env = upgrade_env["env"]
    upgrade = str(checkout / "deploy/local/upgrade.sh")

    _create_hub_layout_tags(checkout, bin_dir, env)
    exclude_file = checkout / ".git/info/exclude"
    exclude_orig = exclude_file.read_text(encoding="utf-8")
    exclude_file.write_text(exclude_orig + "\nhub/\n", encoding="utf-8")

    preexisting_keep = (
        checkout / "hub/backend/src/trading_max/synthesis/_pi/node_modules/preexisting/keep.txt"
    )
    preexisting_keep.parent.mkdir(parents=True, exist_ok=True)
    preexisting_keep.write_text("keep-preexisting-cache\n", encoding="utf-8")

    uv_path = bin_dir / "uv"
    npm_path = bin_dir / "npm"
    orig_uv = uv_path.read_text(encoding="utf-8")
    orig_npm = npm_path.read_text(encoding="utf-8")
    uv_fail_once = tmp_path / "FAIL_UV_SYNC_ONCE"
    pause_build = tmp_path / "PAUSE_WEB_BUILD"
    build_paused = tmp_path / "WEB_BUILD_PAUSED"
    force_web_fail = tmp_path / "FAIL_WEB_BUILD_ONCE"

    try:
        uv_fail_once.write_text("1", encoding="utf-8")
        uv_path.write_text(
            orig_uv.replace(
                "if args[0] == 'sync':",
                "if args[0] == 'sync':\n"
                f"    if __import__('pathlib').Path({str(uv_fail_once)!r}).exists():\n"
                f"        __import__('pathlib').Path({str(uv_fail_once)!r}).unlink()\n"
                "        print('forced target uv sync failure before npm', file=sys.stderr)\n"
                "        raise SystemExit(37)",
            ),
            encoding="utf-8",
        )
        res_uv_fail = subprocess.run(
            ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.22"],
            cwd=checkout,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
        assert res_uv_fail.returncode != 0
        j1 = json.loads(
            (checkout / ".git/trading-max-upgrade-journal.json").read_text(encoding="utf-8")
        )
        assert j1["phase"] == "rolled_back"
        assert j1["target_pi_nm_preexisted"] is True
        assert j1["target_pi_nm_created"] is False
        assert j1["target_pi_nm_stashed"] is False
        assert j1["target_pi_nm_stash_dir"] == ""
        assert preexisting_keep.is_file()
        assert preexisting_keep.read_text(encoding="utf-8") == "keep-preexisting-cache\n"

        uv_path.write_text(orig_uv, encoding="utf-8")
        pause_build.write_text("1", encoding="utf-8")
        npm_path.write_text(
            orig_npm.replace(
                "if 'build' in args:",
                "if 'build' in args:\n"
                f"    if __import__('pathlib').Path({str(pause_build)!r}).exists():\n"
                f"        __import__('pathlib').Path({str(build_paused)!r}).write_text('1', encoding='utf-8')\n"
                "        __import__('time').sleep(60)\n"
                f"    if __import__('pathlib').Path({str(force_web_fail)!r}).exists():\n"
                f"        __import__('pathlib').Path({str(force_web_fail)!r}).unlink()\n"
                "        print('forced web build failure after oauth install', file=sys.stderr)\n"
                "        raise SystemExit(1)",
            ),
            encoding="utf-8",
        )
        proc = subprocess.Popen(
            ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.22"],
            cwd=checkout,
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        try:
            deadline = time.monotonic() + 45.0
            while time.monotonic() < deadline and not build_paused.is_file():
                assert proc.poll() is None, "upgrade exited before pausing in web build"
                time.sleep(0.1)
            assert build_paused.is_file()
            os.kill(proc.pid, signal.SIGKILL)
            proc.wait(timeout=15)
        finally:
            if proc.poll() is None:
                _stop_pid_tree(proc.pid)
        pause_build.unlink(missing_ok=True)
        build_paused.unlink(missing_ok=True)
        time.sleep(0.5)

        rec_res = subprocess.run(
            ["/bin/bash", upgrade, "--recover"],
            cwd=checkout,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
        assert rec_res.returncode == 0, rec_res.stdout + rec_res.stderr
        j2 = json.loads(
            (checkout / ".git/trading-max-upgrade-journal.json").read_text(encoding="utf-8")
        )
        assert j2["phase"] == "rolled_back"
        assert j2["target_pi_nm_preexisted"] is True
        assert j2["target_pi_nm_created"] is False
        assert j2["target_pi_nm_stashed"] is True
        assert j2["target_pi_nm_stash_dir"] != ""
        assert not Path(j2["target_pi_nm_stash_dir"]).exists()
        assert preexisting_keep.is_file()
        assert preexisting_keep.read_text(encoding="utf-8") == "keep-preexisting-cache\n"
        assert not (
            checkout / "hub/backend/src/trading_max/synthesis/_pi/node_modules/@earendil-works"
        ).exists()

        shutil.rmtree(checkout / "hub")
        exclude_file.write_text(exclude_orig, encoding="utf-8")
        force_web_fail.write_text("1", encoding="utf-8")
        res_created_cleanup = subprocess.run(
            ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.22"],
            cwd=checkout,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
        assert res_created_cleanup.returncode != 0
        j3 = json.loads(
            (checkout / ".git/trading-max-upgrade-journal.json").read_text(encoding="utf-8")
        )
        assert j3["phase"] == "rolled_back"
        assert j3["target_pi_nm_preexisted"] is False
        assert j3["target_pi_nm_created"] is True
        assert j3["target_pi_nm_stashed"] is False
        assert j3["target_pi_nm_stash_dir"] == ""
        assert not (checkout / "hub/backend/src/trading_max/synthesis/_pi/node_modules").exists()
    finally:
        uv_path.write_text(orig_uv, encoding="utf-8")
        npm_path.write_text(orig_npm, encoding="utf-8")
        uv_fail_once.unlink(missing_ok=True)
        pause_build.unlink(missing_ok=True)
        build_paused.unlink(missing_ok=True)
        force_web_fail.unlink(missing_ok=True)
        exclude_file.write_text(exclude_orig, encoding="utf-8")
        shutil.rmtree(checkout / "hub", ignore_errors=True)


def test_bridge_cross_layout_real_offline_npm_ci_preserves_preexisting_target_helper(
    upgrade_env: dict,
) -> None:
    """Real forced-offline npm ci wipes node_modules, so stashing restores preexisting target helper on rollback/--recover and deletes the stash on success."""
    real_npm = shutil.which("npm")
    assert real_npm is not None, "real npm executable is required"
    real_npm_dir = str(Path(real_npm).parent)

    checkout = upgrade_env["checkout"]
    bin_dir = upgrade_env["bin_dir"]
    tmp_path = upgrade_env["tmp_path"]
    env = upgrade_env["env"]
    upgrade = str(checkout / "deploy/local/upgrade.sh")

    _create_hub_layout_tags(checkout, bin_dir, env)
    orig_head = _git("rev-parse", "HEAD", cwd=checkout)
    branch_probe = subprocess.run(
        [GIT, *_ISOLATED_GIT_CONFIG_ARGS, "symbolic-ref", "--quiet", "--short", "HEAD"],
        cwd=checkout,
        env=_isolated_git_env(),
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    orig_branch = branch_probe.stdout.strip() if branch_probe.returncode == 0 else ""

    _git("checkout", "--detach", "refs/tags/v1.97.22", cwd=checkout)
    hub_pi_dir = checkout / "hub/backend/src/trading_max/synthesis/_pi"
    vendor_dir = hub_pi_dir / "vendor"
    vendor_dir.mkdir(parents=True, exist_ok=True)
    tgz_path = vendor_dir / "pi-ai-0.0.1.tgz"
    pkg_bytes = json.dumps(
        {
            "name": "@earendil-works/pi-ai",
            "version": "0.0.1-synthetic-offline",
            "main": "index.js",
        },
        indent=2,
    ).encode("utf-8")
    index_bytes = b"export const syntheticOffline = true;\n"
    with tarfile.open(tgz_path, "w:gz") as tf:
        for arcname, data in (
            ("package/package.json", pkg_bytes),
            ("package/index.js", index_bytes),
        ):
            info = tarfile.TarInfo(name=arcname)
            info.size = len(data)
            info.mode = 0o644
            tf.addfile(info, io.BytesIO(data))

    integrity = "sha512-" + base64.b64encode(hashlib.sha512(tgz_path.read_bytes()).digest()).decode(
        "ascii"
    )
    (hub_pi_dir / "package.json").write_text(
        json.dumps(
            {
                "name": "@trading-max/chatgpt-device-login",
                "private": True,
                "type": "module",
                "engines": {"node": ">=22.19.0"},
                "dependencies": {"@earendil-works/pi-ai": "file:./vendor/pi-ai-0.0.1.tgz"},
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    (hub_pi_dir / "package-lock.json").write_text(
        json.dumps(
            {
                "name": "@trading-max/chatgpt-device-login",
                "lockfileVersion": 3,
                "requires": True,
                "packages": {
                    "": {
                        "name": "@trading-max/chatgpt-device-login",
                        "dependencies": {"@earendil-works/pi-ai": "file:./vendor/pi-ai-0.0.1.tgz"},
                        "engines": {"node": ">=22.19.0"},
                    },
                    "node_modules/@earendil-works/pi-ai": {
                        "version": "0.0.1-synthetic-offline",
                        "resolved": "file:vendor/pi-ai-0.0.1.tgz",
                        "integrity": integrity,
                    },
                },
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    (checkout / "VERSION").write_text("1.97.26\n", encoding="utf-8")
    _set_package_version(checkout, "1.97.26")
    _git("add", "-A", cwd=checkout)
    _git("commit", "-m", "synthetic hub offline npm ci v1.97.26", cwd=checkout)
    _git("tag", "-a", "v1.97.26", "-m", "Synthetic 1.97.26", cwd=checkout)

    if orig_branch:
        _git("checkout", "-B", orig_branch, orig_head, cwd=checkout)
    else:
        _git("checkout", "--detach", orig_head, cwd=checkout)
    shutil.rmtree(checkout / "hub", ignore_errors=True)
    subprocess.run(
        [str(bin_dir / "npm"), "run", "oauth:install"],
        cwd=checkout,
        env=env,
        check=True,
        timeout=30,
    )

    exclude_file = checkout / ".git/info/exclude"
    exclude_orig = exclude_file.read_text(encoding="utf-8")
    exclude_file.write_text(exclude_orig + "\nhub/\n", encoding="utf-8")

    preexisting_keep = (
        checkout / "hub/backend/src/trading_max/synthesis/_pi/node_modules/preexisting/keep.txt"
    )
    preexisting_keep.parent.mkdir(parents=True, exist_ok=True)
    preexisting_keep.write_text("keep-preexisting-cache\n", encoding="utf-8")

    npm_path = bin_dir / "npm"
    orig_npm = npm_path.read_text(encoding="utf-8")
    npm_cache_dir = tmp_path / "offline-npm-cache"
    observe_path = tmp_path / "build-observation.json"
    force_web_fail = tmp_path / "REAL_NPM_FAIL_WEB_BUILD"
    pause_build = tmp_path / "REAL_NPM_PAUSE_WEB_BUILD"
    build_paused = tmp_path / "REAL_NPM_WEB_BUILD_PAUSED"

    oauth_block_old = (
        "if args == ['run', 'oauth:install']:\n"
        "    if (CHECKOUT / 'FORCE_OAUTH_FAIL').exists():\n"
        "        print('forced oauth install failure', file=sys.stderr)\n"
        "        raise SystemExit(1)\n"
        "    root_pkg = json.loads((CHECKOUT / 'package.json').read_text(encoding='utf-8'))\n"
        "    script_cmd = str((root_pkg.get('scripts') or {}).get('oauth:install') or '')\n"
        "    toks = shlex.split(script_cmd)\n"
        "    prefix_rel = ''\n"
        "    for i, tok in enumerate(toks):\n"
        "        if tok == '--prefix' and i + 1 < len(toks):\n"
        "            prefix_rel = toks[i + 1]\n"
        "            break\n"
        "        if tok.startswith('--prefix='):\n"
        "            prefix_rel = tok.split('=', 1)[1]\n"
        "            break\n"
        "    if not prefix_rel or not (CHECKOUT / prefix_rel / 'package.json').is_file():\n"
        "        print(f'invalid oauth:install prefix: {prefix_rel!r}', file=sys.stderr)\n"
        "        raise SystemExit(1)\n"
        "    pkg = CHECKOUT / prefix_rel / 'node_modules/@earendil-works/pi-ai/package.json'\n"
        "    pkg.parent.mkdir(parents=True, exist_ok=True)\n"
        "    pkg.write_text(json.dumps({'version': 'synthetic'}), encoding='utf-8')\n"
        "    raise SystemExit(0)\n"
    )
    assert oauth_block_old in orig_npm
    oauth_block_new = (
        "if args == ['run', 'oauth:install']:\n"
        "    if (CHECKOUT / 'FORCE_OAUTH_FAIL').exists():\n"
        "        print('forced oauth install failure', file=sys.stderr)\n"
        "        raise SystemExit(1)\n"
        "    import os, subprocess\n"
        "    clean_parts = [p for p in os.environ.get('PATH', '').split(os.pathsep) if p and p != "
        f"{str(bin_dir)!r}]\n"
        "    real_env = {\n"
        "        **os.environ,\n"
        f"        'PATH': {real_npm_dir!r} + (os.pathsep + os.pathsep.join(clean_parts) if clean_parts else ''),\n"
        "        'npm_config_offline': 'true',\n"
        "        'npm_config_prefer_offline': 'true',\n"
        f"        'npm_config_cache': {str(npm_cache_dir)!r},\n"
        "        'npm_config_registry': 'http://127.0.0.1:9',\n"
        "        'npm_config_update_notifier': 'false',\n"
        "    }\n"
        f"    res = subprocess.run([{real_npm!r}, 'run', 'oauth:install'], cwd=CHECKOUT, env=real_env, check=False)\n"
        "    raise SystemExit(res.returncode)\n"
    )
    build_hook = (
        "if 'build' in args:\n"
        "    _installed_pkg = CHECKOUT / 'hub/backend/src/trading_max/synthesis/_pi/node_modules/@earendil-works/pi-ai/package.json'\n"
        "    _target_keep = CHECKOUT / 'hub/backend/src/trading_max/synthesis/_pi/node_modules/preexisting/keep.txt'\n"
        "    _jpath = CHECKOUT / '.git/trading-max-upgrade-journal.json'\n"
        "    _jdata = json.loads(_jpath.read_text(encoding='utf-8')) if _jpath.is_file() else {}\n"
        "    _sdir = str(_jdata.get('target_pi_nm_stash_dir') or '')\n"
        "    _skeep = (Path(_sdir) / 'node_modules/preexisting/keep.txt') if _sdir else None\n"
        f"    Path({str(observe_path)!r}).write_text(json.dumps({{\n"
        "        'installed_pkg_exists': _installed_pkg.is_file(),\n"
        "        'installed_pkg_version': json.loads(_installed_pkg.read_text(encoding='utf-8')).get('version') if _installed_pkg.is_file() else None,\n"
        "        'target_keep_exists': _target_keep.exists(),\n"
        "        'journal_stashed': _jdata.get('target_pi_nm_stashed'),\n"
        "        'journal_stash_dir': _sdir,\n"
        "        'stash_keep_text': _skeep.read_text(encoding='utf-8') if (_skeep and _skeep.is_file()) else None,\n"
        "    }), encoding='utf-8')\n"
        f"    if Path({str(pause_build)!r}).exists():\n"
        f"        Path({str(build_paused)!r}).write_text('1', encoding='utf-8')\n"
        "        __import__('time').sleep(60)\n"
        f"    if Path({str(force_web_fail)!r}).exists():\n"
        f"        Path({str(force_web_fail)!r}).unlink()\n"
        "        print('forced web build failure after real offline npm ci', file=sys.stderr)\n"
        "        raise SystemExit(1)\n"
    )
    patched_npm = orig_npm.replace(oauth_block_old, oauth_block_new, 1).replace(
        "if 'build' in args:\n", build_hook, 1
    )
    assert patched_npm != orig_npm

    try:
        npm_path.write_text(patched_npm, encoding="utf-8")

        force_web_fail.write_text("1", encoding="utf-8")
        res_fail = subprocess.run(
            ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.26"],
            cwd=checkout,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
        assert res_fail.returncode != 0
        assert observe_path.is_file(), res_fail.stdout + res_fail.stderr
        obs1 = json.loads(observe_path.read_text(encoding="utf-8"))
        assert obs1["installed_pkg_exists"] is True
        assert obs1["installed_pkg_version"] == "0.0.1-synthetic-offline"
        assert obs1["target_keep_exists"] is False
        assert obs1["journal_stashed"] is True
        assert obs1["journal_stash_dir"] != ""
        assert obs1["stash_keep_text"] == "keep-preexisting-cache\n"

        j1 = json.loads(
            (checkout / ".git/trading-max-upgrade-journal.json").read_text(encoding="utf-8")
        )
        assert j1["phase"] == "rolled_back"
        assert j1["target_pi_nm_preexisted"] is True
        assert j1["target_pi_nm_created"] is False
        assert j1["target_pi_nm_stashed"] is True
        assert j1["target_pi_nm_stash_dir"] == obs1["journal_stash_dir"]
        assert not Path(j1["target_pi_nm_stash_dir"]).exists()
        assert _git("rev-parse", "HEAD", cwd=checkout) == orig_head
        assert preexisting_keep.is_file()
        assert preexisting_keep.read_text(encoding="utf-8") == "keep-preexisting-cache\n"
        assert not (
            checkout / "hub/backend/src/trading_max/synthesis/_pi/node_modules/@earendil-works"
        ).exists()

        observe_path.unlink(missing_ok=True)
        pause_build.write_text("1", encoding="utf-8")
        proc = subprocess.Popen(
            ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.26"],
            cwd=checkout,
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        try:
            deadline = time.monotonic() + 45.0
            while time.monotonic() < deadline and not build_paused.is_file():
                assert proc.poll() is None, "upgrade exited before pausing in web build"
                time.sleep(0.1)
            assert build_paused.is_file()
            os.kill(proc.pid, signal.SIGKILL)
            proc.wait(timeout=15)
        finally:
            if proc.poll() is None:
                _stop_pid_tree(proc.pid)
        pause_build.unlink(missing_ok=True)
        build_paused.unlink(missing_ok=True)
        time.sleep(0.5)

        obs2 = json.loads(observe_path.read_text(encoding="utf-8"))
        assert obs2["installed_pkg_exists"] is True
        assert obs2["installed_pkg_version"] == "0.0.1-synthetic-offline"
        assert obs2["target_keep_exists"] is False
        assert obs2["journal_stashed"] is True
        assert obs2["stash_keep_text"] == "keep-preexisting-cache\n"

        rec_res = subprocess.run(
            ["/bin/bash", upgrade, "--recover"],
            cwd=checkout,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
        assert rec_res.returncode == 0, rec_res.stdout + rec_res.stderr
        j2 = json.loads(
            (checkout / ".git/trading-max-upgrade-journal.json").read_text(encoding="utf-8")
        )
        assert j2["phase"] == "rolled_back"
        assert j2["target_pi_nm_preexisted"] is True
        assert j2["target_pi_nm_created"] is False
        assert j2["target_pi_nm_stashed"] is True
        assert j2["target_pi_nm_stash_dir"] == obs2["journal_stash_dir"]
        assert not Path(j2["target_pi_nm_stash_dir"]).exists()
        assert preexisting_keep.is_file()
        assert preexisting_keep.read_text(encoding="utf-8") == "keep-preexisting-cache\n"
        assert not (
            checkout / "hub/backend/src/trading_max/synthesis/_pi/node_modules/@earendil-works"
        ).exists()

        observe_path.unlink(missing_ok=True)
        res_ok = subprocess.run(
            ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.26"],
            cwd=checkout,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
        assert res_ok.returncode == 0, res_ok.stdout + res_ok.stderr
        j3 = json.loads(
            (checkout / ".git/trading-max-upgrade-journal.json").read_text(encoding="utf-8")
        )
        assert j3["phase"] == "completed"
        assert j3["target_pi_nm_preexisted"] is True
        assert j3["target_pi_nm_created"] is False
        assert j3["target_pi_nm_stashed"] is True
        assert j3["target_pi_nm_stash_dir"] != ""
        assert not Path(j3["target_pi_nm_stash_dir"]).exists()
        installed_pkg = (
            checkout
            / "hub/backend/src/trading_max/synthesis/_pi/node_modules/@earendil-works/pi-ai/package.json"
        )
        assert installed_pkg.is_file()
        assert (
            json.loads(installed_pkg.read_text(encoding="utf-8"))["version"]
            == "0.0.1-synthetic-offline"
        )
        assert not preexisting_keep.exists()
        assert not (checkout / "backend/src/trading_max/synthesis/_pi/node_modules").exists()
    finally:
        npm_path.write_text(orig_npm, encoding="utf-8")
        observe_path.unlink(missing_ok=True)
        force_web_fail.unlink(missing_ok=True)
        pause_build.unlink(missing_ok=True)
        build_paused.unlink(missing_ok=True)
        exclude_file.write_text(exclude_orig, encoding="utf-8")


def test_state_scan_treats_interrupted_journal_writes_as_transient(tmp_path: Path) -> None:
    script = (ROOT / "deploy/local/upgrade.sh").read_text(encoding="utf-8")
    transient_match = re.search(
        r"^def is_transient\(rel_path: Path\) -> bool:\n(?:    .*\n|\n)+", script, re.M
    )
    assert transient_match is not None
    interrupted_match = re.search(
        r"^def is_interrupted_journal_tmp\(root_dir: Path, rel_path: Path\) -> bool:\n(?:    .*\n|\n)+",
        script,
        re.M,
    )
    assert interrupted_match is not None
    constants = re.search(r"^TRANSIENT_REL_PATHS = \{\n(?:    .*\n)+\}\n", script, re.M)
    assert constants is not None
    pattern = re.search(r"^INTERRUPTED_JOURNAL_TMP_RE = .*\n", script, re.M)
    assert pattern is not None
    namespace: dict[str, object] = {"Path": Path, "os": os, "re": re, "stat": stat}
    source = (
        pattern.group(0)
        + constants.group(0)
        + transient_match.group(0)
        + interrupted_match.group(0)
    )
    exec(source, namespace)  # noqa: S102
    is_transient = namespace["is_transient"]
    is_interrupted_journal_tmp = namespace["is_interrupted_journal_tmp"]

    assert is_transient(Path("runtime/upgrade-journal.json"))
    assert not is_transient(Path("runtime/.upgrade-journal.json.20048.tmp"))
    assert not is_transient(Path("runtime/.upgrade-journal.json.user-note.tmp"))
    assert not is_transient(Path("runtime/.upgrade-journal.json.987654.tmp"))
    assert not is_transient(Path("runtime/.upgrade-journal.json.20048.tmp.bak"))
    assert not is_transient(Path("data/.upgrade-journal.json.20048.tmp"))
    assert not is_transient(Path("runtime/other.tmp"))

    runtime_dir = tmp_path / "runtime"
    data_dir = tmp_path / "data"
    runtime_dir.mkdir()
    data_dir.mkdir()
    for rel in (
        "runtime/.upgrade-journal.json.20048.tmp",
        "runtime/.upgrade-journal.json.1.tmp",
        "runtime/.upgrade-journal.json.0.tmp",
        "runtime/.upgrade-journal.json.0123.tmp",
        "runtime/.upgrade-journal.json.user-note.tmp",
        "runtime/.upgrade-journal.json.20048.tmp.bak",
        "data/.upgrade-journal.json.20048.tmp",
        "runtime/other.tmp",
    ):
        (tmp_path / rel).write_text("synthetic\n", encoding="utf-8")
    numeric_dir = runtime_dir / ".upgrade-journal.json.987654.tmp"
    numeric_dir.mkdir()
    (numeric_dir / "keep.txt").write_text("keep\n", encoding="utf-8")
    link_target = runtime_dir / "link-target.txt"
    link_target.write_text("target\n", encoding="utf-8")
    (runtime_dir / ".upgrade-journal.json.20049.tmp").symlink_to(link_target)

    assert is_interrupted_journal_tmp(tmp_path, Path("runtime/.upgrade-journal.json.20048.tmp"))
    assert is_interrupted_journal_tmp(tmp_path, Path("runtime/.upgrade-journal.json.1.tmp"))
    assert not is_interrupted_journal_tmp(tmp_path, Path("runtime/.upgrade-journal.json.0.tmp"))
    assert not is_interrupted_journal_tmp(tmp_path, Path("runtime/.upgrade-journal.json.0123.tmp"))
    assert not is_interrupted_journal_tmp(
        tmp_path, Path("runtime/.upgrade-journal.json.user-note.tmp")
    )
    assert not is_interrupted_journal_tmp(
        tmp_path, Path("runtime/.upgrade-journal.json.20048.tmp.bak")
    )
    assert not is_interrupted_journal_tmp(tmp_path, Path("data/.upgrade-journal.json.20048.tmp"))
    assert not is_interrupted_journal_tmp(tmp_path, Path("runtime/other.tmp"))
    assert not is_interrupted_journal_tmp(
        tmp_path, Path("runtime/.upgrade-journal.json.987654.tmp")
    )
    assert not is_interrupted_journal_tmp(
        tmp_path, Path("runtime/.upgrade-journal.json.987654.tmp/keep.txt")
    )
    assert not is_interrupted_journal_tmp(tmp_path, Path("runtime/.upgrade-journal.json.20049.tmp"))


def test_journal_write_preserves_existing_temporary_entries(tmp_path: Path) -> None:
    fp = _load_tm_fp_lib(tmp_path)
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    journal = runtime / "upgrade-journal.json"
    journal.write_bytes(b"original")
    pid = os.getpid()
    occupied = runtime / f".upgrade-journal.json.{pid}.tmp"
    occupied.write_bytes(b"keep")
    directory = runtime / f".upgrade-journal.json.{pid + 1}.tmp"
    directory.mkdir()
    link = runtime / f".upgrade-journal.json.{pid + 2}.tmp"
    link.symlink_to(occupied)
    entries = set(runtime.iterdir())

    fp.write_atomic(journal, b"updated")

    assert journal.read_bytes() == b"updated"
    assert stat.S_IMODE(journal.stat().st_mode) == 0o600
    assert occupied.read_bytes() == b"keep"
    assert directory.is_dir()
    assert link.is_symlink()
    assert set(runtime.iterdir()) == entries


def test_failed_journal_replace_removes_only_its_own_file(tmp_path: Path) -> None:
    fp = _load_tm_fp_lib(tmp_path)
    runtime = tmp_path / "runtime"
    journal = runtime / "upgrade-journal.json"
    journal.mkdir(parents=True)
    occupied = runtime / f".upgrade-journal.json.{os.getpid()}.tmp"
    occupied.write_bytes(b"keep")
    with pytest.raises(OSError):
        fp.write_atomic(journal, b"unpublished")

    assert journal.is_dir()
    assert occupied.read_bytes() == b"keep"
    assert set(runtime.iterdir()) == {journal, occupied}


def test_bridge_journal_tmp_backup_restore_and_failed_upgrade_scope(upgrade_env: dict) -> None:
    """Backup and --restore-backup preserve PID/non-PID/dir runtime entries, while failed-upgrade checks only exempt new regular PID journal temp files."""
    checkout = upgrade_env["checkout"]
    state_root = upgrade_env["state_root"]
    bin_dir = upgrade_env["bin_dir"]
    tmp_path = upgrade_env["tmp_path"]
    env = upgrade_env["env"]
    upgrade = str(checkout / "deploy/local/upgrade.sh")

    runtime_dir = state_root / "runtime"
    runtime_dir.mkdir(parents=True, exist_ok=True)
    pid_file = runtime_dir / ".upgrade-journal.json.12345.tmp"
    non_pid_file = runtime_dir / ".upgrade-journal.json.user-note.tmp"
    numeric_dir_keep = runtime_dir / ".upgrade-journal.json.987654.tmp" / "keep.txt"
    control_file = runtime_dir / "control-note.txt"
    pid_file.write_text("preexisting-pid-tmp\n", encoding="utf-8")
    non_pid_file.write_text("preexisting-user-note\n", encoding="utf-8")
    numeric_dir_keep.parent.mkdir(parents=True, exist_ok=True)
    numeric_dir_keep.write_text("preexisting-numeric-dir-keep\n", encoding="utf-8")
    control_file.write_text("control-value\n", encoding="utf-8")

    site = next((checkout / ".venv/lib").glob("python*/site-packages/sitecustomize.py"))
    with site.open("a", encoding="utf-8") as stream:
        stream.write(
            "if sys.argv[1:2] in (['backup-online'], ['backup-upgrade']):\n"
            "    import json, time\n"
            "    from pathlib import Path\n"
            "    replace = os.replace\n"
            "    def delay_child_journal(src, dst):\n"
            "        if dst.name == 'upgrade-journal.json':\n"
            "            active = json.loads(src.read_text())['active_subprocesses']\n"
            "            if any(entry['role'] == sys.argv[1] for entry in active):\n"
            f"                (Path({str(tmp_path)!r}) / sys.argv[1]).write_text(src.name)\n"
            "                time.sleep(0.5)\n"
            "        replace(src, dst)\n"
            "    os.replace = delay_child_journal\n"
        )

    up_res = subprocess.run(
        ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.17"],
        cwd=checkout,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=90,
    )
    assert up_res.returncode == 0, up_res.stdout + up_res.stderr
    j_ok = json.loads(
        (checkout / ".git/trading-max-upgrade-journal.json").read_text(encoding="utf-8")
    )
    assert j_ok["phase"] == "completed"
    backup_dir = Path(j_ok["backup_dir"])
    for kind, directory in (("online", Path(j_ok["online_backup_dir"])), ("upgrade", backup_dir)):
        journal_tmp = (tmp_path / f"backup-{kind}").read_text()
        assert not (directory / "runtime" / journal_tmp).exists()
    assert (backup_dir / "runtime/.upgrade-journal.json.12345.tmp").read_text(
        encoding="utf-8"
    ) == "preexisting-pid-tmp\n"
    assert (backup_dir / "runtime/.upgrade-journal.json.user-note.tmp").read_text(
        encoding="utf-8"
    ) == "preexisting-user-note\n"
    assert (backup_dir / "runtime/.upgrade-journal.json.987654.tmp/keep.txt").read_text(
        encoding="utf-8"
    ) == "preexisting-numeric-dir-keep\n"
    assert (backup_dir / "runtime/control-note.txt").read_text(
        encoding="utf-8"
    ) == "control-value\n"

    assert pid_file.read_bytes() == b"preexisting-pid-tmp\n"
    pid_file.unlink()
    non_pid_file.write_text("mutated\n", encoding="utf-8")
    shutil.rmtree(numeric_dir_keep.parent)
    control_file.unlink()

    restore_res = subprocess.run(
        [
            "/bin/bash",
            upgrade,
            "--state-root",
            str(state_root),
            "--restore-backup",
            str(backup_dir),
        ],
        cwd=checkout,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=90,
    )
    assert restore_res.returncode == 0, restore_res.stdout + restore_res.stderr
    assert pid_file.read_text(encoding="utf-8") == "preexisting-pid-tmp\n"
    assert non_pid_file.read_text(encoding="utf-8") == "preexisting-user-note\n"
    assert numeric_dir_keep.read_text(encoding="utf-8") == "preexisting-numeric-dir-keep\n"
    assert control_file.read_text(encoding="utf-8") == "control-value\n"

    _git("checkout", "--detach", "refs/tags/v1.97.16", cwd=checkout)
    subprocess.run(
        [str(bin_dir / "npm"), "--prefix", "apps/web", "run", "build"],
        cwd=checkout,
        env=env,
        check=True,
        timeout=30,
    )
    head_16 = _git("rev-parse", "HEAD", cwd=checkout)
    (checkout / ".build-info.json").write_text(
        json.dumps(
            {
                "version": "1.97.16",
                "git_commit": head_16,
                "web_build_id": "synthetic-1.97.16",
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    npm_path = bin_dir / "npm"
    orig_npm = npm_path.read_text(encoding="utf-8")
    pause_build = tmp_path / "J_TMP_PAUSE_BUILD"
    build_paused = tmp_path / "J_TMP_BUILD_PAUSED"
    patched_npm = orig_npm.replace(
        "if 'build' in args:\n",
        "if 'build' in args:\n"
        f"    if Path({str(pause_build)!r}).exists():\n"
        f"        Path({str(build_paused)!r}).write_text(str(__import__('os').getpid()), encoding='utf-8')\n"
        "        __import__('time').sleep(60)\n",
        1,
    )
    assert patched_npm != orig_npm

    def interrupt_in_build() -> None:
        pause_build.write_text("1", encoding="utf-8")
        build_paused.unlink(missing_ok=True)
        proc = subprocess.Popen(
            ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.17"],
            cwd=checkout,
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        paused_pid: int | None = None
        try:
            deadline = time.monotonic() + 45.0
            while time.monotonic() < deadline and not build_paused.is_file():
                assert proc.poll() is None, "upgrade exited before pausing in web build"
                time.sleep(0.1)
            assert build_paused.is_file()
            paused_pid = int(build_paused.read_text(encoding="utf-8").strip())
            os.kill(proc.pid, signal.SIGKILL)
            proc.wait(timeout=15)
        finally:
            if proc.poll() is None:
                _stop_pid_tree(proc.pid)
        pause_build.unlink(missing_ok=True)
        build_paused.unlink(missing_ok=True)
        if paused_pid is not None:
            reap_deadline = time.monotonic() + 10.0
            while time.monotonic() < reap_deadline:
                try:
                    os.kill(paused_pid, 0)
                except ProcessLookupError:
                    break
                time.sleep(0.1)
        time.sleep(0.2)

    try:
        npm_path.write_text(patched_npm, encoding="utf-8")

        interrupt_in_build()
        new_pid_tmp = runtime_dir / ".upgrade-journal.json.20048.tmp"
        new_pid_tmp.write_text('{"partial": true}\n', encoding="utf-8")
        rec_pid = subprocess.run(
            ["/bin/bash", upgrade, "--recover"],
            cwd=checkout,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=90,
        )
        assert rec_pid.returncode == 0, rec_pid.stdout + rec_pid.stderr
        j_pid = json.loads(
            (checkout / ".git/trading-max-upgrade-journal.json").read_text(encoding="utf-8")
        )
        assert j_pid["phase"] == "rolled_back"
        new_pid_tmp.unlink(missing_ok=True)

        interrupt_in_build()
        new_non_pid = runtime_dir / ".upgrade-journal.json.user-extra.tmp"
        new_non_pid.write_text("user-added\n", encoding="utf-8")
        rec_non_pid = subprocess.run(
            ["/bin/bash", upgrade, "--recover"],
            cwd=checkout,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=90,
        )
        assert rec_non_pid.returncode != 0
        assert "unexpected persistent file added during failed upgrade" in (
            rec_non_pid.stdout + rec_non_pid.stderr
        )
        j_non_pid = json.loads(
            (checkout / ".git/trading-max-upgrade-journal.json").read_text(encoding="utf-8")
        )
        assert j_non_pid["phase"] == "stopped_incompatible"
        res_clean_1 = subprocess.run(
            [
                "/bin/bash",
                upgrade,
                "--state-root",
                str(state_root),
                "--restore-backup",
                j_non_pid["backup_dir"],
            ],
            cwd=checkout,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=90,
        )
        assert res_clean_1.returncode == 0, res_clean_1.stdout + res_clean_1.stderr

        interrupt_in_build()
        new_num_dir_file = runtime_dir / ".upgrade-journal.json.54321.tmp" / "keep.txt"
        new_num_dir_file.parent.mkdir(parents=True, exist_ok=True)
        new_num_dir_file.write_text("dir-added\n", encoding="utf-8")
        rec_num_dir = subprocess.run(
            ["/bin/bash", upgrade, "--recover"],
            cwd=checkout,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=90,
        )
        assert rec_num_dir.returncode != 0
        assert "unexpected persistent file added during failed upgrade" in (
            rec_num_dir.stdout + rec_num_dir.stderr
        )
        j_num_dir = json.loads(
            (checkout / ".git/trading-max-upgrade-journal.json").read_text(encoding="utf-8")
        )
        assert j_num_dir["phase"] == "stopped_incompatible"
        res_clean_2 = subprocess.run(
            [
                "/bin/bash",
                upgrade,
                "--state-root",
                str(state_root),
                "--restore-backup",
                j_num_dir["backup_dir"],
            ],
            cwd=checkout,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=90,
        )
        assert res_clean_2.returncode == 0, res_clean_2.stdout + res_clean_2.stderr

        interrupt_in_build()
        symlink_tmp = runtime_dir / ".upgrade-journal.json.54322.tmp"
        symlink_tmp.symlink_to(control_file)
        rec_symlink = subprocess.run(
            ["/bin/bash", upgrade, "--recover"],
            cwd=checkout,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=90,
        )
        assert rec_symlink.returncode != 0
        assert "refusing symlink inside state directory" in (
            rec_symlink.stdout + rec_symlink.stderr
        )
        j_sym = json.loads(
            (checkout / ".git/trading-max-upgrade-journal.json").read_text(encoding="utf-8")
        )
        assert j_sym["phase"] == "building"
        symlink_tmp.unlink()
        rec_after_unlink = subprocess.run(
            ["/bin/bash", upgrade, "--recover"],
            cwd=checkout,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=90,
        )
        assert rec_after_unlink.returncode == 0, rec_after_unlink.stdout + rec_after_unlink.stderr
    finally:
        npm_path.write_text(orig_npm, encoding="utf-8")
        pause_build.unlink(missing_ok=True)
        build_paused.unlink(missing_ok=True)


def test_bridge_target_helper_restore_breakpoints_same_fs_and_cross_device(
    upgrade_env: dict,
) -> None:
    """Interrupted target-helper restore after moving original completes on --recover for both same-fs rename and cross-device copy."""
    checkout = upgrade_env["checkout"]
    bin_dir = upgrade_env["bin_dir"]
    tmp_path = upgrade_env["tmp_path"]
    env = upgrade_env["env"]
    upgrade = str(checkout / "deploy/local/upgrade.sh")

    _create_hub_layout_tags(checkout, bin_dir, env)
    orig_head = _git("rev-parse", "HEAD", cwd=checkout)

    exclude_file = checkout / ".git/info/exclude"
    exclude_orig = exclude_file.read_text(encoding="utf-8")
    exclude_file.write_text(exclude_orig + "\nhub/\n", encoding="utf-8")

    hub_pi_dir = checkout / "hub/backend/src/trading_max/synthesis/_pi"
    preexisting_nm = hub_pi_dir / "node_modules"
    preexisting_keep = preexisting_nm / "preexisting/keep.txt"
    preexisting_link = preexisting_nm / "preexisting/keep-link.txt"

    def seed_preexisting_helper() -> None:
        shutil.rmtree(preexisting_nm, ignore_errors=True)
        preexisting_keep.parent.mkdir(parents=True, exist_ok=True)
        preexisting_keep.write_text("keep-helper-original\n", encoding="utf-8")
        preexisting_link.symlink_to("keep.txt")

    npm_path = bin_dir / "npm"
    orig_npm = npm_path.read_text(encoding="utf-8")
    force_web_fail = tmp_path / "BP_FORCE_WEB_FAIL"
    patched_npm = orig_npm.replace(
        "if 'build' in args:\n",
        "if 'build' in args:\n"
        f"    if Path({str(force_web_fail)!r}).exists():\n"
        f"        Path({str(force_web_fail)!r}).unlink()\n"
        "        print('forced web build failure for helper restore breakpoint', file=sys.stderr)\n"
        "        raise SystemExit(1)\n",
        1,
    )
    assert patched_npm != orig_npm

    site_dir = tmp_path / "helper-breakpoint-site"
    site_dir.mkdir()
    (site_dir / "sitecustomize.py").write_text(
        "import errno, importlib.util, json, os, sys\n"
        "from pathlib import Path\n"
        "for _sp in sys.path:\n"
        "    _cand = Path(_sp) / 'sitecustomize.py'\n"
        "    if _cand.is_file() and _cand.resolve() != Path(__file__).resolve():\n"
        "        _spec = importlib.util.spec_from_file_location('_venv_sitecustomize', _cand)\n"
        "        if _spec and _spec.loader:\n"
        "            _mod = importlib.util.module_from_spec(_spec)\n"
        "            _spec.loader.exec_module(_mod)\n"
        "        break\n"
        "_real_rename = os.rename\n"
        "_real_replace = os.replace\n"
        "def _hooked_rename(src, dst, *args, **kwargs):\n"
        "    sp = Path(str(src))\n"
        "    dp = Path(str(dst))\n"
        "    if (\n"
        "        os.environ.get('TM_BP_FORCE_EXDEV') == '1'\n"
        "        and sp.name == 'node_modules'\n"
        "        and sp.parent.name.startswith('upgrade-target-pi-')\n"
        "        and dp.name == 'node_modules'\n"
        "    ):\n"
        "        ex_flag = os.environ.get('TM_BP_EXDEV_LOG', '')\n"
        "        if ex_flag:\n"
        "            Path(ex_flag).write_text('exdev\\n', encoding='utf-8')\n"
        "        raise OSError(errno.EXDEV, 'Injected cross-device link')\n"
        "    res = _real_rename(src, dst, *args, **kwargs)\n"
        "    if (\n"
        "        os.environ.get('TM_BP_EXIT_AFTER_CROSS_RENAME') == '1'\n"
        "        and sp.name == 'node_modules'\n"
        "        and sp.parent.name.startswith('.tm-upgrade-restore-')\n"
        "        and dp.name == 'node_modules'\n"
        "    ):\n"
        "        obs_path = os.environ.get('TM_BP_OBS_FILE', '')\n"
        "        j_path = Path(os.environ['TM_BP_JOURNAL_PATH'])\n"
        "        j_data = json.loads(j_path.read_text(encoding='utf-8')) if j_path.is_file() else {}\n"
        "        owner_p = sp.parent / '.tm-upgrade-owner.json'\n"
        "        owner_doc = json.loads(owner_p.read_text(encoding='utf-8')) if owner_p.is_file() else None\n"
        "        if obs_path:\n"
        "            Path(obs_path).write_text(\n"
        "                json.dumps({\n"
        "                    'stage_dir': str(sp.parent),\n"
        "                    'owner_doc': owner_doc,\n"
        "                    'journal_tmp_dir': j_data.get('target_pi_nm_restore_tmp_dir'),\n"
        "                    'journal_restoring': j_data.get('target_pi_nm_restoring'),\n"
        "                    'journal_sha': j_data.get('target_pi_nm_stash_sha256'),\n"
        "                    'stash_item_exists': (Path(j_data.get('target_pi_nm_stash_dir', '')) / 'node_modules').exists(),\n"
        "                }),\n"
        "                encoding='utf-8',\n"
        "            )\n"
        "        os._exit(98)\n"
        "    return res\n"
        "def _hooked_replace(src, dst, *args, **kwargs):\n"
        "    dp = Path(str(dst))\n"
        "    if (\n"
        "        os.environ.get('TM_BP_EXIT_BEFORE_RESTORED_OK') == '1'\n"
        "        and dp.name == 'restored.ok'\n"
        "        and dp.parent.name.startswith('upgrade-target-pi-')\n"
        "    ):\n"
        "        obs_path = os.environ.get('TM_BP_OBS_FILE', '')\n"
        "        j_path = Path(os.environ['TM_BP_JOURNAL_PATH'])\n"
        "        j_data = json.loads(j_path.read_text(encoding='utf-8')) if j_path.is_file() else {}\n"
        "        if obs_path:\n"
        "            Path(obs_path).write_text(\n"
        "                json.dumps({\n"
        "                    'stash_item_exists': (dp.parent / 'node_modules').exists(),\n"
        "                    'journal_restoring': j_data.get('target_pi_nm_restoring'),\n"
        "                    'journal_sha': j_data.get('target_pi_nm_stash_sha256'),\n"
        "                    'journal_tmp_dir': j_data.get('target_pi_nm_restore_tmp_dir'),\n"
        "                }),\n"
        "                encoding='utf-8',\n"
        "            )\n"
        "        os._exit(99)\n"
        "    return _real_replace(src, dst, *args, **kwargs)\n"
        "os.rename = _hooked_rename\n"
        "os.replace = _hooked_replace\n",
        encoding="utf-8",
    )

    checkout_journal = checkout / ".git/trading-max-upgrade-journal.json"
    try:
        npm_path.write_text(patched_npm, encoding="utf-8")

        seed_preexisting_helper()
        obs_same = tmp_path / "obs-same-fs.json"
        force_web_fail.write_text("1", encoding="utf-8")
        res_same_break = subprocess.run(
            ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.22"],
            cwd=checkout,
            env={
                **_prepend_pythonpath(env, site_dir),
                "TM_BP_EXIT_BEFORE_RESTORED_OK": "1",
                "TM_BP_OBS_FILE": str(obs_same),
                "TM_BP_JOURNAL_PATH": str(checkout_journal),
            },
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
        assert res_same_break.returncode != 0
        assert obs_same.is_file(), res_same_break.stdout + res_same_break.stderr
        same_obs = json.loads(obs_same.read_text(encoding="utf-8"))
        assert same_obs["stash_item_exists"] is False
        assert same_obs["journal_restoring"] is True
        assert re.fullmatch(r"[0-9a-f]{64}", str(same_obs["journal_sha"] or ""))
        assert same_obs["journal_tmp_dir"] == ""

        j_same_broken = json.loads(checkout_journal.read_text(encoding="utf-8"))
        assert j_same_broken["phase"] == "rollback_failed"
        assert j_same_broken["target_pi_nm_restoring"] is True
        assert j_same_broken["target_pi_nm_stash_sha256"] == same_obs["journal_sha"]
        same_stash_dir = Path(j_same_broken["target_pi_nm_stash_dir"])
        assert not (same_stash_dir / "node_modules").exists()
        assert not (same_stash_dir / "restored.ok").exists()
        assert preexisting_keep.read_text(encoding="utf-8") == "keep-helper-original\n"

        preexisting_keep.write_text("tampered-content\n", encoding="utf-8")
        rec_tampered = subprocess.run(
            ["/bin/bash", upgrade, "--recover"],
            cwd=checkout,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
        assert rec_tampered.returncode != 0
        assert not (same_stash_dir / "restored.ok").exists()

        preexisting_keep.write_text("keep-helper-original\n", encoding="utf-8")
        rec_same = subprocess.run(
            ["/bin/bash", upgrade, "--recover"],
            cwd=checkout,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
        assert rec_same.returncode == 0, rec_same.stdout + rec_same.stderr
        j_same_ok = json.loads(checkout_journal.read_text(encoding="utf-8"))
        assert j_same_ok["phase"] == "rolled_back"
        assert not same_stash_dir.exists()
        assert _git("rev-parse", "HEAD", cwd=checkout) == orig_head
        assert preexisting_keep.read_text(encoding="utf-8") == "keep-helper-original\n"
        assert preexisting_link.is_symlink()
        assert os.readlink(preexisting_link) == "keep.txt"

        seed_preexisting_helper()
        obs_cross_1 = tmp_path / "obs-cross-1.json"
        exdev_log_1 = tmp_path / "exdev-1.log"
        force_web_fail.write_text("1", encoding="utf-8")
        res_cross_1 = subprocess.run(
            ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.22"],
            cwd=checkout,
            env={
                **_prepend_pythonpath(env, site_dir),
                "TM_BP_FORCE_EXDEV": "1",
                "TM_BP_EXDEV_LOG": str(exdev_log_1),
                "TM_BP_EXIT_BEFORE_RESTORED_OK": "1",
                "TM_BP_OBS_FILE": str(obs_cross_1),
                "TM_BP_JOURNAL_PATH": str(checkout_journal),
            },
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
        assert res_cross_1.returncode != 0
        assert exdev_log_1.is_file(), res_cross_1.stdout + res_cross_1.stderr
        assert obs_cross_1.is_file(), res_cross_1.stdout + res_cross_1.stderr
        cross_obs_1 = json.loads(obs_cross_1.read_text(encoding="utf-8"))
        assert cross_obs_1["stash_item_exists"] is False
        assert cross_obs_1["journal_restoring"] is True
        assert re.fullmatch(r"[0-9a-f]{64}", str(cross_obs_1["journal_sha"] or ""))
        assert Path(cross_obs_1["journal_tmp_dir"]).name.startswith(".tm-upgrade-restore-")

        j_cross_1_broken = json.loads(checkout_journal.read_text(encoding="utf-8"))
        assert j_cross_1_broken["phase"] == "rollback_failed"
        cross_stash_dir_1 = Path(j_cross_1_broken["target_pi_nm_stash_dir"])
        assert not (cross_stash_dir_1 / "node_modules").exists()
        assert not (cross_stash_dir_1 / "restored.ok").exists()
        assert preexisting_keep.read_text(encoding="utf-8") == "keep-helper-original\n"

        rec_cross_1 = subprocess.run(
            ["/bin/bash", upgrade, "--recover"],
            cwd=checkout,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
        assert rec_cross_1.returncode == 0, rec_cross_1.stdout + rec_cross_1.stderr
        j_cross_1_ok = json.loads(checkout_journal.read_text(encoding="utf-8"))
        assert j_cross_1_ok["phase"] == "rolled_back"
        assert not cross_stash_dir_1.exists()
        assert _git("rev-parse", "HEAD", cwd=checkout) == orig_head
        assert preexisting_keep.read_text(encoding="utf-8") == "keep-helper-original\n"
        assert not list(hub_pi_dir.glob(".tm-upgrade-restore-*"))

        seed_preexisting_helper()
        obs_cross_2 = tmp_path / "obs-cross-2.json"
        exdev_log_2 = tmp_path / "exdev-2.log"
        force_web_fail.write_text("1", encoding="utf-8")
        res_cross_2 = subprocess.run(
            ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.22"],
            cwd=checkout,
            env={
                **_prepend_pythonpath(env, site_dir),
                "TM_BP_FORCE_EXDEV": "1",
                "TM_BP_EXDEV_LOG": str(exdev_log_2),
                "TM_BP_EXIT_AFTER_CROSS_RENAME": "1",
                "TM_BP_OBS_FILE": str(obs_cross_2),
                "TM_BP_JOURNAL_PATH": str(checkout_journal),
            },
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
        assert res_cross_2.returncode != 0
        assert exdev_log_2.is_file(), res_cross_2.stdout + res_cross_2.stderr
        assert obs_cross_2.is_file(), res_cross_2.stdout + res_cross_2.stderr
        cross_obs_2 = json.loads(obs_cross_2.read_text(encoding="utf-8"))
        stage_dir_2 = Path(cross_obs_2["stage_dir"])
        assert stage_dir_2.is_dir()
        assert cross_obs_2["journal_tmp_dir"] == str(stage_dir_2)
        assert cross_obs_2["journal_restoring"] is True
        assert cross_obs_2["owner_doc"]["dir_name"] == stage_dir_2.name
        assert cross_obs_2["owner_doc"]["stash_sha256"] == cross_obs_2["journal_sha"]
        j_cross_2_broken = json.loads(checkout_journal.read_text(encoding="utf-8"))
        cross_stash_dir_2 = Path(j_cross_2_broken["target_pi_nm_stash_dir"])
        partial_stash_keep = cross_stash_dir_2 / "node_modules/preexisting/keep.txt"
        if partial_stash_keep.exists():
            partial_stash_keep.unlink()

        rec_cross_2 = subprocess.run(
            ["/bin/bash", upgrade, "--recover"],
            cwd=checkout,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
        assert rec_cross_2.returncode == 0, rec_cross_2.stdout + rec_cross_2.stderr
        j_cross_2_ok = json.loads(checkout_journal.read_text(encoding="utf-8"))
        assert j_cross_2_ok["phase"] == "rolled_back"
        assert not stage_dir_2.exists()
        assert not cross_stash_dir_2.exists()
        assert preexisting_keep.read_text(encoding="utf-8") == "keep-helper-original\n"
        assert not list(hub_pi_dir.glob(".tm-upgrade-restore-*"))
    finally:
        npm_path.write_text(orig_npm, encoding="utf-8")
        force_web_fail.unlink(missing_ok=True)
        exclude_file.write_text(exclude_orig, encoding="utf-8")
        shutil.rmtree(checkout / "hub", ignore_errors=True)


def test_bridge_target_helper_rollback_preserves_preexisting_sibling_restore_dir(
    upgrade_env: dict,
) -> None:
    """Normal and cross-device helper rollback preserve preexisting sibling _pi/.tm-upgrade-restoring-node_modules and only clean confirmed tx temp dirs."""
    checkout = upgrade_env["checkout"]
    bin_dir = upgrade_env["bin_dir"]
    tmp_path = upgrade_env["tmp_path"]
    env = upgrade_env["env"]
    upgrade = str(checkout / "deploy/local/upgrade.sh")

    _create_hub_layout_tags(checkout, bin_dir, env)
    orig_head = _git("rev-parse", "HEAD", cwd=checkout)

    exclude_file = checkout / ".git/info/exclude"
    exclude_orig = exclude_file.read_text(encoding="utf-8")
    exclude_file.write_text(exclude_orig + "\nhub/\n", encoding="utf-8")

    hub_pi_dir = checkout / "hub/backend/src/trading_max/synthesis/_pi"
    preexisting_keep = hub_pi_dir / "node_modules/preexisting/keep.txt"
    sibling_dir = hub_pi_dir / ".tm-upgrade-restoring-node_modules"
    sibling_keep = sibling_dir / "keep-sibling.txt"
    preexisting_keep.parent.mkdir(parents=True, exist_ok=True)
    preexisting_keep.write_text("keep-helper-original\n", encoding="utf-8")
    sibling_dir.mkdir(parents=True, exist_ok=True)
    sibling_keep.write_text("do-not-delete-sibling\n", encoding="utf-8")

    npm_path = bin_dir / "npm"
    orig_npm = npm_path.read_text(encoding="utf-8")
    force_web_fail = tmp_path / "SIBLING_FORCE_WEB_FAIL"
    patched_npm = orig_npm.replace(
        "if 'build' in args:\n",
        "if 'build' in args:\n"
        f"    if Path({str(force_web_fail)!r}).exists():\n"
        f"        Path({str(force_web_fail)!r}).unlink()\n"
        "        print('forced web build failure for sibling preserve check', file=sys.stderr)\n"
        "        raise SystemExit(1)\n",
        1,
    )
    assert patched_npm != orig_npm

    site_dir = tmp_path / "sibling-exdev-site"
    site_dir.mkdir()
    exdev_marker = tmp_path / "sibling-exdev.log"
    (site_dir / "sitecustomize.py").write_text(
        "import errno, importlib.util, os, sys\n"
        "from pathlib import Path\n"
        "for _sp in sys.path:\n"
        "    _cand = Path(_sp) / 'sitecustomize.py'\n"
        "    if _cand.is_file() and _cand.resolve() != Path(__file__).resolve():\n"
        "        _spec = importlib.util.spec_from_file_location('_venv_sitecustomize', _cand)\n"
        "        if _spec and _spec.loader:\n"
        "            _mod = importlib.util.module_from_spec(_spec)\n"
        "            _spec.loader.exec_module(_mod)\n"
        "        break\n"
        "_real_rename = os.rename\n"
        "def _hooked_rename(src, dst, *args, **kwargs):\n"
        "    sp = Path(str(src))\n"
        "    dp = Path(str(dst))\n"
        "    if (\n"
        "        os.environ.get('TM_SIB_FORCE_EXDEV') == '1'\n"
        "        and sp.name == 'node_modules'\n"
        "        and sp.parent.name.startswith('upgrade-target-pi-')\n"
        "        and dp.name == 'node_modules'\n"
        "    ):\n"
        f"        Path({str(exdev_marker)!r}).write_text('exdev\\n', encoding='utf-8')\n"
        "        raise OSError(errno.EXDEV, 'Injected cross-device link')\n"
        "    return _real_rename(src, dst, *args, **kwargs)\n"
        "os.rename = _hooked_rename\n",
        encoding="utf-8",
    )

    try:
        npm_path.write_text(patched_npm, encoding="utf-8")

        force_web_fail.write_text("1", encoding="utf-8")
        res_same = subprocess.run(
            ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.22"],
            cwd=checkout,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
        assert res_same.returncode != 0
        j1 = json.loads(
            (checkout / ".git/trading-max-upgrade-journal.json").read_text(encoding="utf-8")
        )
        assert j1["phase"] == "rolled_back"
        assert _git("rev-parse", "HEAD", cwd=checkout) == orig_head
        assert preexisting_keep.read_text(encoding="utf-8") == "keep-helper-original\n"
        assert sibling_keep.read_text(encoding="utf-8") == "do-not-delete-sibling\n"
        assert not list(hub_pi_dir.glob(".tm-upgrade-restore-*"))

        force_web_fail.write_text("1", encoding="utf-8")
        res_cross = subprocess.run(
            ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.22"],
            cwd=checkout,
            env={
                **_prepend_pythonpath(env, site_dir),
                "TM_SIB_FORCE_EXDEV": "1",
            },
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
        assert res_cross.returncode != 0
        assert exdev_marker.is_file(), res_cross.stdout + res_cross.stderr
        j2 = json.loads(
            (checkout / ".git/trading-max-upgrade-journal.json").read_text(encoding="utf-8")
        )
        assert j2["phase"] == "rolled_back"
        assert _git("rev-parse", "HEAD", cwd=checkout) == orig_head
        assert preexisting_keep.read_text(encoding="utf-8") == "keep-helper-original\n"
        assert sibling_keep.read_text(encoding="utf-8") == "do-not-delete-sibling\n"
        assert not list(hub_pi_dir.glob(".tm-upgrade-restore-*"))

        script = (ROOT / "deploy/local/upgrade.sh").read_text(encoding="utf-8")
        cleanup_match = re.search(
            r"^def cleanup_owned_target_pi_restore_tmp\(\n(?:    .*\n|\n|\).*\n)+?(?=\n\ndef |\n\n[A-Z])",
            script,
            re.M,
        )
        assert cleanup_match is not None
        ns: dict[str, object] = {"Path": Path, "json": json, "os": os, "shutil": shutil}
        exec(cleanup_match.group(0), ns)  # noqa: S102
        cleanup_fn = ns["cleanup_owned_target_pi_restore_tmp"]
        foreign_dir = hub_pi_dir / ".tm-upgrade-restore-tx999-foreign"
        foreign_keep = foreign_dir / "keep.txt"
        foreign_dir.mkdir(parents=True, exist_ok=True)
        foreign_keep.write_text("foreign\n", encoding="utf-8")
        assert cleanup_fn(checkout, "hub/backend", "tx999", "", str(sibling_dir)) is False
        assert cleanup_fn(checkout, "hub/backend", "tx999", "", str(foreign_dir)) is False
        assert sibling_keep.read_text(encoding="utf-8") == "do-not-delete-sibling\n"
        assert foreign_keep.read_text(encoding="utf-8") == "foreign\n"
    finally:
        npm_path.write_text(orig_npm, encoding="utf-8")
        force_web_fail.unlink(missing_ok=True)
        exclude_file.write_text(exclude_orig, encoding="utf-8")
        shutil.rmtree(checkout / "hub", ignore_errors=True)


def _load_tm_fp_lib(tmp_path: Path):
    import importlib.util

    script = (ROOT / "deploy/local/upgrade.sh").read_text(encoding="utf-8")
    match = re.search(
        r"_write_fingerprint_lib\(\)\s*\{\n.*?<<'PY'\n(.*?)\nPY\n\}",
        script,
        re.S,
    )
    assert match is not None
    lib_path = tmp_path / "_extracted_tm_fp_lib.py"
    lib_path.write_text(match.group(1) + "\n", encoding="utf-8")
    spec = importlib.util.spec_from_file_location("_extracted_tm_fp_lib", lib_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.parametrize("cross_device", [False, True], ids=["same_fs", "cross_device"])
def test_bridge_target_helper_relative_dir_symlinks_rollback_and_recover(
    upgrade_env: dict, cross_device: bool
) -> None:
    """Relative directory and .bin symlinks keep identical identity across original, stashed, and restored trees on rollback and --recover."""
    checkout = upgrade_env["checkout"]
    bin_dir = upgrade_env["bin_dir"]
    tmp_path = upgrade_env["tmp_path"]
    env = upgrade_env["env"]
    upgrade = str(checkout / "deploy/local/upgrade.sh")

    _create_hub_layout_tags(checkout, bin_dir, env)
    orig_head = _git("rev-parse", "HEAD", cwd=checkout)

    exclude_file = checkout / ".git/info/exclude"
    exclude_orig = exclude_file.read_text(encoding="utf-8")
    exclude_file.write_text(exclude_orig + "\nhub/\n", encoding="utf-8")

    hub_pi_dir = checkout / "hub/backend/src/trading_max/synthesis/_pi"
    sibling_dir = hub_pi_dir / "sibling-dir"
    preexisting_nm = hub_pi_dir / "node_modules"
    apps_web_rel = os.path.relpath(checkout / "apps/web", preexisting_nm)
    assert apps_web_rel.startswith("..")
    sibling_rel = "../sibling-dir"
    bin_rel = "../pkg/bin/runner"

    def seed_tree() -> None:
        shutil.rmtree(preexisting_nm, ignore_errors=True)
        shutil.rmtree(sibling_dir, ignore_errors=True)
        sibling_dir.mkdir(parents=True, exist_ok=True)
        (sibling_dir / "note.txt").write_text("sibling-target\n", encoding="utf-8")
        (preexisting_nm / ".bin").mkdir(parents=True, exist_ok=True)
        (preexisting_nm / "pkg/bin").mkdir(parents=True, exist_ok=True)
        (preexisting_nm / "z-package").mkdir(parents=True, exist_ok=True)
        runner = preexisting_nm / "pkg/bin/runner"
        runner.write_text("#!/bin/sh\necho runner\n", encoding="utf-8")
        runner.chmod(0o755)
        keep = preexisting_nm / "z-package/keep.txt"
        keep.write_text("keep-relative-symlink-tree\n", encoding="utf-8")
        keep.chmod(0o644)
        (preexisting_nm / ".bin/runner-link").symlink_to(bin_rel)
        (preexisting_nm / "a-linked-workspace").symlink_to(apps_web_rel)
        (preexisting_nm / "b-sibling-link").symlink_to(sibling_rel)

    def assert_tree_intact() -> None:
        assert preexisting_nm.is_dir() and not preexisting_nm.is_symlink()
        ws_link = preexisting_nm / "a-linked-workspace"
        sib_link = preexisting_nm / "b-sibling-link"
        bin_link = preexisting_nm / ".bin/runner-link"
        runner = preexisting_nm / "pkg/bin/runner"
        keep = preexisting_nm / "z-package/keep.txt"
        assert ws_link.is_symlink()
        assert os.readlink(ws_link) == apps_web_rel
        assert sib_link.is_symlink()
        assert os.readlink(sib_link) == sibling_rel
        assert bin_link.is_symlink()
        assert os.readlink(bin_link) == bin_rel
        assert runner.is_file() and not runner.is_symlink()
        assert runner.read_text(encoding="utf-8") == "#!/bin/sh\necho runner\n"
        assert stat.S_IMODE(os.lstat(runner).st_mode) == 0o755
        assert keep.is_file() and not keep.is_symlink()
        assert keep.read_text(encoding="utf-8") == "keep-relative-symlink-tree\n"
        assert stat.S_IMODE(os.lstat(keep).st_mode) == 0o644

    fp_lib = _load_tm_fp_lib(tmp_path)
    seed_tree()
    orig_entries = fp_lib.collect_entry_identity(preexisting_nm)
    orig_digest = fp_lib.digest_entry_identity(orig_entries)
    by_path = {entry["path"]: entry for entry in orig_entries}
    assert by_path["a-linked-workspace"]["type"] == "symlink"
    assert by_path["a-linked-workspace"]["target"] == apps_web_rel
    assert by_path["b-sibling-link"]["type"] == "symlink"
    assert by_path["b-sibling-link"]["target"] == sibling_rel
    assert by_path[".bin/runner-link"]["type"] == "symlink"
    assert by_path[".bin/runner-link"]["target"] == bin_rel
    assert by_path["pkg/bin/runner"]["type"] == "file"
    assert by_path["pkg/bin/runner"]["mode"] == "0755"
    assert by_path["z-package/keep.txt"]["mode"] == "0644"

    dangling_probe = tmp_path / "isolated-probe-stash/deep/node_modules"
    dangling_probe.parent.mkdir(parents=True, exist_ok=True)
    os.rename(preexisting_nm, dangling_probe)
    assert not (dangling_probe / "a-linked-workspace").exists()
    assert not (dangling_probe / "b-sibling-link").exists()
    stashed_entries = fp_lib.collect_entry_identity(dangling_probe)
    assert stashed_entries == orig_entries
    assert fp_lib.digest_entry_identity(stashed_entries) == orig_digest
    os.rename(dangling_probe, preexisting_nm)
    assert fp_lib.collect_entry_identity(preexisting_nm) == orig_entries
    assert fp_lib.compute_entry_digest(preexisting_nm) == orig_digest

    npm_path = bin_dir / "npm"
    orig_npm = npm_path.read_text(encoding="utf-8")
    force_web_fail = tmp_path / "SYM_FORCE_WEB_FAIL"
    stash_manifest_snap = tmp_path / "sym-stash-manifest-snap.json"
    patched_npm = orig_npm.replace(
        "if 'build' in args:\n",
        "if 'build' in args:\n"
        "    _jp = CHECKOUT / '.git/trading-max-upgrade-journal.json'\n"
        "    if _jp.is_file():\n"
        "        _jd = json.loads(_jp.read_text(encoding='utf-8'))\n"
        "        _sd = _jd.get('target_pi_nm_stash_dir') or ''\n"
        "        if _sd and (Path(_sd) / 'manifest.json').is_file():\n"
        f"            Path({str(stash_manifest_snap)!r}).write_text((Path(_sd) / 'manifest.json').read_text(encoding='utf-8'), encoding='utf-8')\n"
        f"    if Path({str(force_web_fail)!r}).exists():\n"
        f"        Path({str(force_web_fail)!r}).unlink()\n"
        "        print('forced web build failure for relative symlink helper check', file=sys.stderr)\n"
        "        raise SystemExit(1)\n",
        1,
    )
    assert patched_npm != orig_npm

    site_dir = tmp_path / "sym-helper-site"
    site_dir.mkdir()
    (site_dir / "sitecustomize.py").write_text(
        "import errno, importlib.util, os, sys\n"
        "from pathlib import Path\n"
        "for _sp in sys.path:\n"
        "    _cand = Path(_sp) / 'sitecustomize.py'\n"
        "    if _cand.is_file() and _cand.resolve() != Path(__file__).resolve():\n"
        "        _spec = importlib.util.spec_from_file_location('_venv_sitecustomize', _cand)\n"
        "        if _spec and _spec.loader:\n"
        "            _mod = importlib.util.module_from_spec(_spec)\n"
        "            _spec.loader.exec_module(_mod)\n"
        "        break\n"
        "_real_rename = os.rename\n"
        "_real_replace = os.replace\n"
        "def _hooked_rename(src, dst, *args, **kwargs):\n"
        "    sp = Path(str(src))\n"
        "    dp = Path(str(dst))\n"
        "    if (\n"
        "        os.environ.get('TM_SYM_FORCE_EXDEV') == '1'\n"
        "        and sp.name == 'node_modules'\n"
        "        and dp.name == 'node_modules'\n"
        "        and (\n"
        "            sp.parent.name.startswith('upgrade-target-pi-')\n"
        "            or dp.parent.name.startswith('upgrade-target-pi-')\n"
        "        )\n"
        "    ):\n"
        "        log_p = os.environ.get('TM_SYM_EXDEV_LOG', '')\n"
        "        if log_p:\n"
        "            direction = 'restore' if sp.parent.name.startswith('upgrade-target-pi-') else 'stash'\n"
        "            with Path(log_p).open('a', encoding='utf-8') as fh:\n"
        "                fh.write(direction + '\\n')\n"
        "        raise OSError(errno.EXDEV, 'Injected cross-device link')\n"
        "    return _real_rename(src, dst, *args, **kwargs)\n"
        "def _hooked_replace(src, dst, *args, **kwargs):\n"
        "    dp = Path(str(dst))\n"
        "    if (\n"
        "        os.environ.get('TM_SYM_EXIT_BEFORE_RESTORED_OK') == '1'\n"
        "        and dp.name == 'restored.ok'\n"
        "        and dp.parent.name.startswith('upgrade-target-pi-')\n"
        "    ):\n"
        "        os._exit(96)\n"
        "    return _real_replace(src, dst, *args, **kwargs)\n"
        "os.rename = _hooked_rename\n"
        "os.replace = _hooked_replace\n",
        encoding="utf-8",
    )

    checkout_journal = checkout / ".git/trading-max-upgrade-journal.json"
    exdev_log_auto = tmp_path / "sym-exdev-auto.log"
    exdev_log_bp = tmp_path / "sym-exdev-bp.log"
    try:
        npm_path.write_text(patched_npm, encoding="utf-8")

        seed_tree()
        force_web_fail.write_text("1", encoding="utf-8")
        run_env = _prepend_pythonpath(env, site_dir) if cross_device else dict(env)
        if cross_device:
            run_env["TM_SYM_FORCE_EXDEV"] = "1"
            run_env["TM_SYM_EXDEV_LOG"] = str(exdev_log_auto)
        res_auto = subprocess.run(
            ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.22"],
            cwd=checkout,
            env=run_env,
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
        assert res_auto.returncode != 0
        j_auto = json.loads(checkout_journal.read_text(encoding="utf-8"))
        assert j_auto["phase"] == "rolled_back", res_auto.stdout + res_auto.stderr
        assert _git("rev-parse", "HEAD", cwd=checkout) == orig_head
        assert not Path(j_auto["target_pi_nm_stash_dir"]).exists()
        assert not list(hub_pi_dir.glob(".tm-upgrade-restore-*"))
        assert_tree_intact()
        assert fp_lib.collect_entry_identity(preexisting_nm) == orig_entries
        assert fp_lib.compute_entry_digest(preexisting_nm) == orig_digest
        assert stash_manifest_snap.is_file()
        manifest_doc = json.loads(stash_manifest_snap.read_text(encoding="utf-8"))
        assert manifest_doc["content_sha256"] == orig_digest
        assert manifest_doc["entries"] == orig_entries
        if cross_device:
            directions = exdev_log_auto.read_text(encoding="utf-8").splitlines()
            assert "stash" in directions and "restore" in directions

        seed_tree()
        force_web_fail.write_text("1", encoding="utf-8")
        bp_env = {
            **_prepend_pythonpath(env, site_dir),
            "TM_SYM_EXIT_BEFORE_RESTORED_OK": "1",
        }
        if cross_device:
            bp_env["TM_SYM_FORCE_EXDEV"] = "1"
            bp_env["TM_SYM_EXDEV_LOG"] = str(exdev_log_bp)
        res_bp = subprocess.run(
            ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.22"],
            cwd=checkout,
            env=bp_env,
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
        assert res_bp.returncode != 0
        j_bp = json.loads(checkout_journal.read_text(encoding="utf-8"))
        assert j_bp["phase"] == "rollback_failed", res_bp.stdout + res_bp.stderr
        assert j_bp["target_pi_nm_restoring"] is True
        stash_bp_dir = Path(j_bp["target_pi_nm_stash_dir"])
        assert not (stash_bp_dir / "node_modules").exists()
        assert not (stash_bp_dir / "restored.ok").exists()
        if cross_device:
            directions_bp = exdev_log_bp.read_text(encoding="utf-8").splitlines()
            assert "stash" in directions_bp and "restore" in directions_bp

        rec_res = subprocess.run(
            ["/bin/bash", upgrade, "--recover"],
            cwd=checkout,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
        assert rec_res.returncode == 0, rec_res.stdout + rec_res.stderr
        j_rec = json.loads(checkout_journal.read_text(encoding="utf-8"))
        assert j_rec["phase"] == "rolled_back"
        assert _git("rev-parse", "HEAD", cwd=checkout) == orig_head
        assert not stash_bp_dir.exists()
        assert not list(hub_pi_dir.glob(".tm-upgrade-restore-*"))
        assert_tree_intact()
        assert fp_lib.collect_entry_identity(preexisting_nm) == orig_entries
    finally:
        npm_path.write_text(orig_npm, encoding="utf-8")
        force_web_fail.unlink(missing_ok=True)
        exclude_file.write_text(exclude_orig, encoding="utf-8")
        shutil.rmtree(checkout / "hub", ignore_errors=True)


@pytest.mark.parametrize("cross_device", [False, True], ids=["same_fs", "cross_device"])
def test_bridge_target_helper_exec_bit_mismatch_preserves_and_restores_original(
    upgrade_env: dict, cross_device: bool
) -> None:
    """A byte-identical candidate differing only in executable mode must not match the stashed original or delete it."""
    checkout = upgrade_env["checkout"]
    bin_dir = upgrade_env["bin_dir"]
    tmp_path = upgrade_env["tmp_path"]
    env = upgrade_env["env"]
    upgrade = str(checkout / "deploy/local/upgrade.sh")

    _create_hub_layout_tags(checkout, bin_dir, env)
    orig_head = _git("rev-parse", "HEAD", cwd=checkout)

    exclude_file = checkout / ".git/info/exclude"
    exclude_orig = exclude_file.read_text(encoding="utf-8")
    exclude_file.write_text(exclude_orig + "\nhub/\n", encoding="utf-8")

    hub_pi_dir = checkout / "hub/backend/src/trading_max/synthesis/_pi"
    preexisting_nm = hub_pi_dir / "node_modules"
    runner_bytes = "#!/bin/sh\necho runner-exec-bit\n"
    keep_bytes = "keep-exec-bit-check\n"

    def seed_original() -> None:
        shutil.rmtree(preexisting_nm, ignore_errors=True)
        (preexisting_nm / "bin").mkdir(parents=True, exist_ok=True)
        (preexisting_nm / "z-package").mkdir(parents=True, exist_ok=True)
        preexisting_nm.chmod(0o755)
        (preexisting_nm / "bin").chmod(0o755)
        (preexisting_nm / "z-package").chmod(0o755)
        runner = preexisting_nm / "bin/runner"
        runner.write_text(runner_bytes, encoding="utf-8")
        runner.chmod(0o755)
        keep = preexisting_nm / "z-package/keep.txt"
        keep.write_text(keep_bytes, encoding="utf-8")
        keep.chmod(0o644)

    npm_path = bin_dir / "npm"
    orig_npm = npm_path.read_text(encoding="utf-8")
    force_web_fail = tmp_path / "PERM_FORCE_WEB_FAIL"
    oauth_target = (
        "    pkg = CHECKOUT / prefix_rel / 'node_modules/@earendil-works/pi-ai/package.json'\n"
        "    pkg.parent.mkdir(parents=True, exist_ok=True)\n"
        "    pkg.write_text(json.dumps({'version': 'synthetic'}), encoding='utf-8')\n"
        "    raise SystemExit(0)\n"
    )
    assert oauth_target in orig_npm
    oauth_replacement = (
        "    if prefix_rel.startswith('hub/'):\n"
        "        nm = CHECKOUT / prefix_rel / 'node_modules'\n"
        "        (nm / 'bin').mkdir(parents=True, exist_ok=True)\n"
        "        (nm / 'z-package').mkdir(parents=True, exist_ok=True)\n"
        "        nm.chmod(0o755)\n"
        "        (nm / 'bin').chmod(0o755)\n"
        "        (nm / 'z-package').chmod(0o755)\n"
        f"        (nm / 'bin/runner').write_text({runner_bytes!r}, encoding='utf-8')\n"
        "        (nm / 'bin/runner').chmod(0o644)\n"
        f"        (nm / 'z-package/keep.txt').write_text({keep_bytes!r}, encoding='utf-8')\n"
        "        (nm / 'z-package/keep.txt').chmod(0o644)\n"
        "        raise SystemExit(0)\n" + oauth_target
    )
    patched_npm = orig_npm.replace(oauth_target, oauth_replacement, 1).replace(
        "if 'build' in args:\n",
        "if 'build' in args:\n"
        f"    if Path({str(force_web_fail)!r}).exists():\n"
        f"        Path({str(force_web_fail)!r}).unlink()\n"
        "        print('forced web build failure for exec bit mismatch check', file=sys.stderr)\n"
        "        raise SystemExit(1)\n",
        1,
    )
    assert patched_npm != orig_npm

    site_dir = tmp_path / "perm-helper-site"
    site_dir.mkdir()
    (site_dir / "sitecustomize.py").write_text(
        "import errno, importlib.util, os, shutil, sys\n"
        "from pathlib import Path\n"
        "for _sp in sys.path:\n"
        "    _cand = Path(_sp) / 'sitecustomize.py'\n"
        "    if _cand.is_file() and _cand.resolve() != Path(__file__).resolve():\n"
        "        _spec = importlib.util.spec_from_file_location('_venv_sitecustomize', _cand)\n"
        "        if _spec and _spec.loader:\n"
        "            _mod = importlib.util.module_from_spec(_spec)\n"
        "            _spec.loader.exec_module(_mod)\n"
        "        break\n"
        "_real_rmtree = shutil.rmtree\n"
        "_real_rename = os.rename\n"
        "_real_replace = os.replace\n"
        "def _hooked_rmtree(path, *args, **kwargs):\n"
        "    p = Path(str(path))\n"
        "    if (\n"
        "        os.environ.get('TM_PERM_EXIT_BEFORE_MOVE') == '1'\n"
        "        and p.name == 'node_modules'\n"
        "        and p.parent.name == '_pi'\n"
        "    ):\n"
        "        os._exit(97)\n"
        "    return _real_rmtree(path, *args, **kwargs)\n"
        "def _hooked_rename(src, dst, *args, **kwargs):\n"
        "    sp = Path(str(src))\n"
        "    dp = Path(str(dst))\n"
        "    if (\n"
        "        os.environ.get('TM_PERM_FORCE_EXDEV') == '1'\n"
        "        and sp.name == 'node_modules'\n"
        "        and sp.parent.name.startswith('upgrade-target-pi-')\n"
        "        and dp.name == 'node_modules'\n"
        "    ):\n"
        "        log_p = os.environ.get('TM_PERM_EXDEV_LOG', '')\n"
        "        if log_p:\n"
        "            Path(log_p).write_text('exdev\\n', encoding='utf-8')\n"
        "        raise OSError(errno.EXDEV, 'Injected cross-device link')\n"
        "    return _real_rename(src, dst, *args, **kwargs)\n"
        "def _hooked_replace(src, dst, *args, **kwargs):\n"
        "    dp = Path(str(dst))\n"
        "    if (\n"
        "        os.environ.get('TM_PERM_EXIT_BEFORE_RESTORED_OK') == '1'\n"
        "        and dp.name == 'restored.ok'\n"
        "        and dp.parent.name.startswith('upgrade-target-pi-')\n"
        "    ):\n"
        "        os._exit(95)\n"
        "    return _real_replace(src, dst, *args, **kwargs)\n"
        "shutil.rmtree = _hooked_rmtree\n"
        "os.rename = _hooked_rename\n"
        "os.replace = _hooked_replace\n",
        encoding="utf-8",
    )

    checkout_journal = checkout / ".git/trading-max-upgrade-journal.json"
    exdev_log = tmp_path / "perm-exdev.log"
    try:
        npm_path.write_text(patched_npm, encoding="utf-8")

        seed_original()
        force_web_fail.write_text("1", encoding="utf-8")
        res_break = subprocess.run(
            ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.22"],
            cwd=checkout,
            env={
                **_prepend_pythonpath(env, site_dir),
                "TM_PERM_EXIT_BEFORE_MOVE": "1",
            },
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
        assert res_break.returncode != 0
        j_broken = json.loads(checkout_journal.read_text(encoding="utf-8"))
        assert j_broken["phase"] == "rollback_failed", res_break.stdout + res_break.stderr
        assert j_broken["target_pi_nm_restoring"] is True
        stash_dir = Path(j_broken["target_pi_nm_stash_dir"])
        stashed_runner = stash_dir / "node_modules/bin/runner"
        dst_runner = preexisting_nm / "bin/runner"
        assert stashed_runner.is_file()
        assert dst_runner.is_file()
        assert stashed_runner.read_bytes() == dst_runner.read_bytes()
        assert stat.S_IMODE(os.lstat(stashed_runner).st_mode) == 0o755
        assert stat.S_IMODE(os.lstat(dst_runner).st_mode) == 0o644

        rec_env = dict(env)
        if cross_device:
            rec_env = {
                **_prepend_pythonpath(env, site_dir),
                "TM_PERM_FORCE_EXDEV": "1",
                "TM_PERM_EXDEV_LOG": str(exdev_log),
            }
        rec_res = subprocess.run(
            ["/bin/bash", upgrade, "--recover"],
            cwd=checkout,
            env=rec_env,
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
        assert rec_res.returncode == 0, rec_res.stdout + rec_res.stderr
        if cross_device:
            assert exdev_log.is_file(), rec_res.stdout + rec_res.stderr
        j_ok = json.loads(checkout_journal.read_text(encoding="utf-8"))
        assert j_ok["phase"] == "rolled_back"
        assert _git("rev-parse", "HEAD", cwd=checkout) == orig_head
        assert not stash_dir.exists()
        assert not list(hub_pi_dir.glob(".tm-upgrade-restore-*"))
        assert dst_runner.read_text(encoding="utf-8") == runner_bytes
        assert stat.S_IMODE(os.lstat(dst_runner).st_mode) == 0o755
        assert (preexisting_nm / "z-package/keep.txt").read_text(encoding="utf-8") == keep_bytes
        assert stat.S_IMODE(os.lstat(preexisting_nm / "z-package/keep.txt").st_mode) == 0o644

        seed_original()
        force_web_fail.write_text("1", encoding="utf-8")
        bp_env = {
            **_prepend_pythonpath(env, site_dir),
            "TM_PERM_EXIT_BEFORE_RESTORED_OK": "1",
        }
        if cross_device:
            bp_env["TM_PERM_FORCE_EXDEV"] = "1"
            bp_env["TM_PERM_EXDEV_LOG"] = str(tmp_path / "perm-exdev-post-move.log")
        res_post = subprocess.run(
            ["/bin/bash", upgrade, "--trust-local-tag", "v1.97.22"],
            cwd=checkout,
            env=bp_env,
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
        assert res_post.returncode != 0
        j_post = json.loads(checkout_journal.read_text(encoding="utf-8"))
        assert j_post["phase"] == "rollback_failed"
        assert j_post["target_pi_nm_restoring"] is True
        stash_post = Path(j_post["target_pi_nm_stash_dir"])
        assert not (stash_post / "node_modules").exists()
        assert not (stash_post / "restored.ok").exists()

        dst_runner.chmod(0o644)
        rec_wrong_mode = subprocess.run(
            ["/bin/bash", upgrade, "--recover"],
            cwd=checkout,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
        assert rec_wrong_mode.returncode != 0
        assert not (stash_post / "restored.ok").exists()

        dst_runner.chmod(0o755)
        rec_restored_mode = subprocess.run(
            ["/bin/bash", upgrade, "--recover"],
            cwd=checkout,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
        assert rec_restored_mode.returncode == 0, (
            rec_restored_mode.stdout + rec_restored_mode.stderr
        )
        assert json.loads(checkout_journal.read_text(encoding="utf-8"))["phase"] == "rolled_back"
        assert not stash_post.exists()
    finally:
        npm_path.write_text(orig_npm, encoding="utf-8")
        force_web_fail.unlink(missing_ok=True)
        exclude_file.write_text(exclude_orig, encoding="utf-8")
        shutil.rmtree(checkout / "hub", ignore_errors=True)


def test_bridge_worker_main_exits_cleanly_on_back_to_back_sigterm(upgrade_env: dict) -> None:
    """worker_main must not self-deadlock when receiving rapid back-to-back SIGTERM signals."""
    checkout = upgrade_env["checkout"]
    state_root = upgrade_env["state_root"]
    env = upgrade_env["env"]

    interpreters = [checkout / ".venv/bin/python"]
    brew_py312 = Path("/opt/homebrew/bin/python3.12")
    brew_venv: Path | None = None
    if sys.platform == "darwin" and brew_py312.is_file() and os.access(brew_py312, os.X_OK):
        brew_venv = upgrade_env["tmp_path"] / "brew-sigterm-venv"
        subprocess.run([str(brew_py312), "-m", "venv", str(brew_venv)], check=True, timeout=30)
        brew_sp = brew_venv / "lib/python3.12/site-packages"
        brew_sp.mkdir(parents=True, exist_ok=True)
        (brew_sp / "tm_paths.pth").write_text(
            f"{checkout / 'backend' / 'src'}\n{checkout}\n{_host_site_packages()}\n",
            encoding="utf-8",
        )
        interpreters.append(brew_venv / "bin/python")

    worker_env = {
        **env,
        "TRADING_MAX_STATE_ROOT": str(state_root),
    }
    try:
        for interp in interpreters:
            for _ in range(3):
                proc = subprocess.Popen(
                    [str(interp), "-m", "services.api.trading_max_api.worker_main"],
                    cwd=checkout,
                    env=worker_env,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
                try:
                    db_path = state_root / "trading_max.db"
                    hb_deadline = time.monotonic() + 20.0
                    started = False
                    while time.monotonic() < hb_deadline:
                        assert proc.poll() is None, "worker_main exited before heartbeat"
                        if db_path.is_file():
                            with closing(sqlite3.connect(db_path)) as conn:
                                rows = conn.execute(
                                    "SELECT status FROM worker_heartbeats WHERE pid = ? AND status IN ('idle', 'running')",
                                    (proc.pid,),
                                ).fetchall()
                                if rows:
                                    started = True
                                    break
                        time.sleep(0.05)
                    assert started, "worker_main did not record a live heartbeat"
                    for _ in range(4):
                        with suppress(ProcessLookupError):
                            os.kill(proc.pid, signal.SIGTERM)
                    rc = proc.wait(timeout=10.0)
                    assert rc in {0, -signal.SIGTERM}, f"worker_main exited with {rc} for {interp}"
                    with closing(sqlite3.connect(db_path)) as conn:
                        final_rows = conn.execute(
                            "SELECT status FROM worker_heartbeats WHERE pid = ?",
                            (proc.pid,),
                        ).fetchall()
                    assert final_rows and all(row[0] == "stopped" for row in final_rows), (
                        f"worker_main did not unregister cleanly for {interp}: {final_rows}"
                    )
                finally:
                    if proc.poll() is None:
                        _stop_pid_tree(proc.pid)
    finally:
        if brew_venv is not None:
            shutil.rmtree(brew_venv, ignore_errors=True)


def test_synthetic_checkout_git_isolation_ignores_host_env_and_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sentinel_repo = tmp_path / "sentinel-outer"
    sentinel_repo.mkdir()
    _git("init", "--template=", "-b", "main", cwd=sentinel_repo)
    _configure_isolated_repo(sentinel_repo)
    _git("config", "user.name", "Sentinel Owner", cwd=sentinel_repo)
    _git("config", "user.email", "sentinel@example.invalid", cwd=sentinel_repo)
    (sentinel_repo / "sentinel.txt").write_text("sentinel-committed\n", encoding="utf-8")
    _git("add", "sentinel.txt", cwd=sentinel_repo)
    _git("commit", "-m", "sentinel initial commit", cwd=sentinel_repo)
    (sentinel_repo / "staged.txt").write_text("sentinel-staged\n", encoding="utf-8")
    _git("add", "staged.txt", cwd=sentinel_repo)
    (sentinel_repo / "sentinel.txt").write_text("sentinel-modified\n", encoding="utf-8")
    (sentinel_repo / "untracked.txt").write_text("sentinel-untracked\n", encoding="utf-8")

    def _worktree_snapshot(repo: Path) -> dict[str, bytes]:
        return {
            path.relative_to(repo).as_posix(): path.read_bytes()
            for path in sorted(repo.rglob("*"))
            if path.is_file() and ".git" not in path.parts
        }

    sentinel_head = _git("rev-parse", "HEAD", cwd=sentinel_repo)
    sentinel_config = (sentinel_repo / ".git" / "config").read_bytes()
    sentinel_index = (sentinel_repo / ".git" / "index").read_bytes()
    sentinel_stage = _git("ls-files", "--stage", cwd=sentinel_repo)
    sentinel_status = _git("status", "--porcelain=v1", cwd=sentinel_repo)
    sentinel_worktree = _worktree_snapshot(sentinel_repo)

    hostile_home = tmp_path / "hostile-home"
    hostile_xdg = hostile_home / ".config" / "git"
    hostile_xdg.mkdir(parents=True)
    (hostile_home / ".gitconfig").write_text(
        "[commit]\n"
        "\tgpgsign = true\n"
        "[tag]\n"
        "\tgpgsign = true\n"
        "[core]\n"
        "\tfsmonitor = true\n"
        "\thooksPath = /nonexistent/hooks\n"
        "[gc]\n"
        "\tauto = 1\n"
        "[maintenance]\n"
        "\tauto = true\n",
        encoding="utf-8",
    )
    (hostile_xdg / "ignore").write_text("VERSION\n*.py\n", encoding="utf-8")

    monkeypatch.setenv("HOME", str(hostile_home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(hostile_home / ".config"))
    monkeypatch.setenv("GIT_DIR", str(sentinel_repo / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(sentinel_repo))
    monkeypatch.setenv("GIT_INDEX_FILE", str(sentinel_repo / ".git" / "index"))
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "commit.gpgsign")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "true")

    checkout = _create_synthetic_checkout(tmp_path)
    assert _git("rev-parse", "--show-toplevel", cwd=checkout) == str(checkout.resolve())
    assert _git("rev-parse", "refs/tags/v1.97.20^{commit}", cwd=checkout)
    assert (checkout / ".git" / "info" / "exclude").is_file()
    assert (checkout / ".git" / "info" / "exclude").read_text(encoding="utf-8") == ""
    assert not list((checkout / ".git" / "hooks").glob("*"))
    assert not list(checkout.rglob("__pycache__"))

    assert _git("rev-parse", "HEAD", cwd=sentinel_repo) == sentinel_head
    assert _git("config", "--local", "user.name", cwd=sentinel_repo) == "Sentinel Owner"
    assert _git("config", "--local", "user.email", cwd=sentinel_repo) == "sentinel@example.invalid"
    assert (sentinel_repo / ".git" / "config").read_bytes() == sentinel_config
    assert (sentinel_repo / ".git" / "index").read_bytes() == sentinel_index
    assert _git("ls-files", "--stage", cwd=sentinel_repo) == sentinel_stage
    assert _git("status", "--porcelain=v1", cwd=sentinel_repo) == sentinel_status
    assert _worktree_snapshot(sentinel_repo) == sentinel_worktree

    locked_index = tmp_path / "locked.index"
    locked_index.with_name("locked.index.lock").write_text("locked\n", encoding="utf-8")
    monkeypatch.setenv("GIT_INDEX_FILE", str(locked_index))
    (checkout / "probe.txt").write_text("isolated\n", encoding="utf-8")
    _git("add", "probe.txt", cwd=checkout)
    _git("commit", "-m", "isolated probe commit", cwd=checkout)
    assert not locked_index.exists()
