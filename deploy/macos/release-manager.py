"""Build beside the active release; retain its complete runtime for rollback.

Invoked by deploy.sh after protected-main validation. Only deployment metadata,
release directories and the existing four service definitions are managed here.
Application-state rollback is deliberately separate from code rollback.
"""

from __future__ import annotations

import argparse
import errno
import fcntl
import hashlib
import importlib.util
import json
import logging
import os
import plistlib
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from urllib.error import URLError
from urllib.request import urlopen

SERVICES = ("api", "web", "worker", "backup")
LOGGER = logging.getLogger(__name__)
LLM_PROVIDERS = ("deepseek", "opencode", "openai", "openai-codex", "anthropic", "google")
DEPLOYMENT_LOCK_TIMEOUT = 30

# Audited per-package allowlists for explicit `npm rebuild` after `npm ci --ignore-scripts`.
# Audited against committed lockfiles on Apple Silicon macOS:
# - apps/web: fsevents@2.3.3 (optional devDep of vite; prebuilt fsevents.node, no install script),
#   unrs-resolver@1.12.2 (eslint devDep; napi-postinstall fallback only, darwin-arm64
#   optionalDependency already present, unused by next build), sharp@0.35.5 (no install script;
#   prebuilt @img/sharp-darwin-arm64 + libvips optionalDependencies), esbuild (absent).
# - backend/src/trading_max/synthesis/_pi: @google/genai@2.21.0 (no-op preinstall echo) and
#   protobufjs@7.6.6 (stderr version-scheme warning postinstall).
WEB_NPM_REBUILD_ALLOWLIST: tuple[str, ...] = ()
SIGNIN_HELPER_NPM_REBUILD_ALLOWLIST: tuple[str, ...] = ()


def rebuild_allowlisted_packages(
    runner,
    cwd: Path,
    allowlist: tuple[str, ...],
    *,
    label: str,
) -> None:
    """Explicitly rebuild only audited npm packages and record the step in logs."""
    if not allowlist:
        LOGGER.info("%s: npm rebuild allowlist is empty; skipped all install scripts", label)
        return
    LOGGER.info("%s: rebuilding allowlisted npm packages: %s", label, ", ".join(allowlist))
    runner("npm", "rebuild", "--foreground-scripts", *allowlist, cwd=cwd)


def install_web_dependencies(runner, web: Path) -> None:
    """Install locked web dependencies without lifecycle scripts, then rebuild allowlist."""
    LOGGER.info("apps/web: running npm ci --ignore-scripts")
    runner("npm", "ci", "--ignore-scripts", "--no-audit", "--no-fund", cwd=web)
    rebuild_allowlisted_packages(runner, web, WEB_NPM_REBUILD_ALLOWLIST, label="apps/web")


@contextmanager
def deployment_lock(service: Path):
    """Ask background maintenance to yield, with a bounded wait before building."""
    request = service / (".deployment-request-" + uuid.uuid4().hex + ".json")
    atomic_write(request, json.dumps({"pid": os.getpid()}).encode())
    try:
        with (service / ".deployment.lock").open("a") as lock:
            deadline = time.monotonic() + DEPLOYMENT_LOCK_TIMEOUT
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise SystemExit("another deployment or maintenance is running") from None
                    time.sleep(0.25)
            yield
    finally:
        request.unlink(missing_ok=True)


def capture_llm_settings(database: Path, destination: Path) -> None:
    """Retain non-secret model configuration so older runtimes can resume it."""
    with sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute("BEGIN")
        integrations = connection.execute(
            "SELECT * FROM integration_settings WHERE provider IN (?,?,?,?,?,?)", LLM_PROVIDERS
        ).fetchall()
        routes = connection.execute("SELECT * FROM llm_route_policy").fetchall()
    atomic_write(
        destination,
        json.dumps(
            {
                "integrations": [dict(row) for row in integrations],
                "routes": [dict(row) for row in routes],
            }
        ).encode(),
    )


def restore_llm_settings(database: Path, source: Path) -> None:
    """Restore only model metadata; keep account records, jobs and Keychain intact."""
    if not source.exists():
        return  # Recovery records from older deployers have no model snapshot.
    saved = json.loads(source.read_text())
    with sqlite3.connect(f"{database.as_uri()}?mode=rw", uri=True) as connection:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute(
            "DELETE FROM integration_settings WHERE provider IN (?,?,?,?,?,?)", LLM_PROVIDERS
        )
        connection.execute("DELETE FROM llm_route_policy")
        for table, rows in (
            ("integration_settings", saved["integrations"]),
            ("llm_route_policy", saved["routes"]),
        ):
            columns = {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}
            for row in rows:
                if not row or not set(row).issubset(columns):
                    raise RuntimeError("saved model configuration is incompatible")
                names = ",".join('"' + name.replace('"', '""') + '"' for name in row)
                placeholders = ",".join("?" for _ in row)
                connection.execute(
                    # Table is fixed; identifiers are checked against SQLite's schema above.
                    f"INSERT INTO {table} ({names}) VALUES ({placeholders})",  # noqa: S608
                    tuple(row.values()),
                )


def node_source(active: Path, explicit: str | None = None) -> str | None:
    """Keep unattended upgrades on the already verified runtime, not host PATH."""
    if explicit:
        return explicit
    retained = active / ".node-runtime/node"
    return str(retained) if retained.is_file() else None


def pin_node_runtime(
    release: Path, source: str | None = None, *, shared: Path | None = None
) -> Path:
    """Retain the supported executable used for both build and service runtime."""
    executable = Path(source or shutil.which("node") or "").resolve()
    if not executable.is_file() or not os.access(executable, os.X_OK):
        raise RuntimeError("Node.js 22 is required; set TRADING_MAX_NODE_BINARY")
    version = subprocess.run(  # noqa: S603 - explicit local executable, no shell
        [str(executable), "--version"], check=True, capture_output=True, text=True
    ).stdout.strip()
    if not re.fullmatch(r"v22\.\d+\.\d+", version):
        raise RuntimeError(f"Node.js 22 is required; found {version}")
    directory = release / ".node-runtime"
    directory.mkdir(mode=0o700)
    retained = directory / "node"
    if shared is None:
        shutil.copy2(executable, retained)
        return retained
    if shared.is_symlink() or shared.parent.is_symlink():
        raise RuntimeError("shared Node runtime directory must not be a symlink")
    shared.mkdir(parents=True, mode=0o700, exist_ok=True)

    def digest(path):
        with path.open("rb") as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest()

    sha = digest(executable)
    blob = shared / sha
    if blob.is_symlink():
        raise RuntimeError("shared Node runtime must not be a symlink")
    if not blob.exists():
        fd, name = tempfile.mkstemp(prefix=".pending-", dir=shared)
        os.close(fd)
        temporary = Path(name)
        try:
            shutil.copyfile(executable, temporary)
            if digest(temporary) != sha:
                raise RuntimeError("Node runtime changed while being copied")
            temporary.chmod(0o555)
            with temporary.open("rb") as stream:
                os.fsync(stream.fileno())
            temporary.replace(blob)
            directory_fd = os.open(shared, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        finally:
            temporary.unlink(missing_ok=True)
    if digest(blob) != sha or blob.stat().st_mode & 0o222 or not os.access(blob, os.X_OK):
        raise RuntimeError("shared Node runtime is corrupt or writable")
    try:
        os.link(blob, retained)
    except OSError as exc:
        if exc.errno not in {errno.EXDEV, errno.EPERM, errno.ENOTSUP}:
            raise
        shutil.copy2(blob, retained)
    return retained


def trim_build_dependencies(release: Path) -> None:
    """Keep a self-contained standalone server; discard only build-time outputs."""
    web = release / "apps/web"
    next_root = web / ".next"
    standalone = next_root / "standalone"
    required = (
        standalone / "server.js",
        standalone / "node_modules/next/package.json",
        standalone / ".next/BUILD_ID",
        standalone / ".next/static",
        standalone / "public",
    )
    if not all(path.exists() for path in required):
        raise RuntimeError("standalone runtime is incomplete; refusing to trim build dependencies")
    for root, directories, names in os.walk(standalone, followlinks=False):
        for name in directories + names:
            path = Path(root) / name
            if path.is_symlink() and not path.resolve().is_relative_to(standalone):
                raise RuntimeError("standalone runtime depends on an external build path")
    for path in [web / "node_modules", *next_root.iterdir()]:
        if path.name in {"standalone", "BUILD_ID"}:
            continue
        if path.is_symlink():
            path.unlink()
        elif path.is_dir():
            shutil.rmtree(path)
        else:
            path.unlink()


def expand_plist_paths(value, service: Path, home: Path):
    """Expand parsed values so XML-special characters in paths stay valid."""
    if isinstance(value, str):
        return value.replace("__TRADING_MAX_HOME__/Services/trading-max", str(service)).replace(
            "__TRADING_MAX_HOME__", str(home)
        )
    if isinstance(value, list):
        return [expand_plist_paths(item, service, home) for item in value]
    if isinstance(value, dict):
        return {key: expand_plist_paths(item, service, home) for key, item in value.items()}
    return value


def atomic_write(path: Path, content: bytes, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".deploy-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        Path(temporary).chmod(mode)
        Path(temporary).replace(path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _load_sqlite_policy(candidate: Path):
    """Load the shared SQLite gate policy from the verified candidate checkout."""
    candidate_path = candidate / "backend/src/trading_max/infrastructure/sqlite_version.py"
    repo_path = (
        Path(__file__).resolve().parents[2]
        / "backend/src/trading_max/infrastructure/sqlite_version.py"
    )
    module_path = candidate_path if candidate_path.is_file() else repo_path
    if not module_path.is_file():
        raise RuntimeError("SQLite version policy module is missing from candidate")
    if not candidate_path.is_file():
        existing = sys.modules.get("trading_max.infrastructure.sqlite_version")
        if existing is not None:
            return existing
    spec = importlib.util.spec_from_file_location(
        "trading_max_candidate_sqlite_version",
        module_path,
    )
    if spec is None or spec.loader is None:
        raise RuntimeError("Could not load SQLite version policy module")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def point_app(app: Path, release: Path) -> None:
    """Replace a symlink, never recursively copy over a running build."""
    if not release.is_dir():
        raise FileNotFoundError(f"retained release is missing: {release}")
    temporary = app.parent / (".app-" + uuid.uuid4().hex)
    try:
        temporary.symlink_to(release, target_is_directory=True)
        temporary.replace(app)
    finally:
        temporary.unlink(missing_ok=True)


class Deployment:
    def __init__(self, target: str, service: Path, app: Path, state: Path):
        self.target, self.service, self.app, self.state = target, service, app, state
        self.environment = {
            **os.environ,
            "TRADING_MAX_SERVICE_ROOT": str(service),
            "TRADING_MAX_APP_ROOT": str(app),
            "TRADING_MAX_STATE_ROOT": str(state),
            "NEXT_TELEMETRY_DISABLED": "1",
        }
        self.environment.pop("VIRTUAL_ENV", None)
        self.environment.pop("PYTHONPATH", None)
        self.uid = os.getuid()
        self.active = app.resolve(strict=True)
        self.releases = service / "releases"
        self.releases.mkdir(parents=True, exist_ok=True)
        self.candidate = Path(tempfile.mkdtemp(prefix=target[:12] + "-", dir=self.releases))
        self.transaction = self.candidate.name
        self.record = service / "deployments" / (self.transaction + ".json")
        self.private = state / "secrets" / "deployment-backups" / self.transaction
        self.env_file = state / "secrets" / "trading_max.env"
        self.agents = Path.home() / "Library" / "LaunchAgents"
        self.previous = (
            self.active if app.is_symlink() else self.releases / ("previous-" + self.transaction)
        )
        self.phase = "preparing"
        self.cutover_started = False
        self.started_services: list[str] = []
        self.backup_manifest: str | None = None
        self.sqlite_runtime: dict[str, object] | None = None
        self.build_info: dict[str, object] | None = None

    def run(
        self,
        *args: str | Path,
        cwd: Path | None = None,
        capture=False,
        check=True,
        live_stderr=False,
    ):
        return subprocess.run(  # noqa: S603 - fixed commands, validated revisions, no shell
            [str(a) for a in args],
            cwd=cwd or self.service,
            env=self.environment,
            check=check,
            text=True,
            stdout=subprocess.PIPE if capture else None,
            stderr=subprocess.PIPE if capture and not live_stderr else None,
        )

    def save_record(self, phase: str) -> None:
        self.phase = phase
        atomic_write(
            self.record,
            (
                json.dumps(
                    {
                        "phase": phase,
                        "target": self.target,
                        "app": str(self.app),
                        "candidate": str(self.candidate),
                        "previous": str(self.previous),
                        "originalActive": str(self.active),
                        "state": str(self.state),
                        "privateBackup": str(self.private),
                        "loadedServices": self.started_services,
                        "backupManifest": getattr(self, "backup_manifest", None),
                        "backupCheckpoint": getattr(self, "backup_checkpoint", None),
                        "backgroundBackup": getattr(self, "background_backup", None),
                        "sqlite": getattr(self, "sqlite_runtime", None),
                        "build": getattr(self, "build_info", None),
                    },
                    indent=2,
                )
                + "\n"
            ).encode(),
        )
        LOGGER.info("%s: %s", phase, self.target)

    def validate_sqlite_runtime(self) -> None:
        """Fail closed before cutover if the candidate interpreter links an affected SQLite."""
        policy = _load_sqlite_policy(self.candidate)
        info = policy.check_python_sqlite(
            self.candidate / ".venv/bin/python",
            runner=self.run,
        )
        self.sqlite_runtime = info.to_dict()
        LOGGER.info("verified candidate SQLite %s (%s)", info.version, info.source_id)

    def build(self) -> None:
        if self.run("git", "status", "--porcelain", cwd=self.active, capture=True).stdout.strip():
            raise RuntimeError("production checkout has local changes")
        self.run("git", "merge-base", "--is-ancestor", self.target, "origin/main", cwd=self.active)
        origin = self.run(
            "git", "remote", "get-url", "origin", cwd=self.active, capture=True
        ).stdout.strip()
        # A standalone clone retains its own object database when the first
        # in-place checkout is moved to the previous-release directory.
        self.run("git", "clone", "--no-hardlinks", "--no-checkout", self.active, self.candidate)
        self.run("git", "remote", "set-url", "origin", origin, cwd=self.candidate)
        self.run("git", "checkout", "--detach", self.target, cwd=self.candidate)
        self._stamp_build_info()
        node = pin_node_runtime(
            self.candidate,
            node_source(self.active, self.environment.get("TRADING_MAX_NODE_BINARY")),
            shared=self.service / "toolchains/node-blobs",
        )
        self.environment["PATH"] = str(node.parent) + os.pathsep + self.environment.get("PATH", "")
        self.run("uv", "sync", "--all-packages", "--no-dev", "--frozen", cwd=self.candidate)
        self.validate_sqlite_runtime()
        LOGGER.info("sign-in helper: running npm run oauth:install (--ignore-scripts)")
        self.run("npm", "run", "oauth:install", cwd=self.candidate)
        rebuild_allowlisted_packages(
            self.run,
            self.candidate / "backend/src/trading_max/synthesis/_pi",
            SIGNIN_HELPER_NPM_REBUILD_ALLOWLIST,
            label="sign-in helper",
        )
        web = self.candidate / "apps" / "web"
        install_web_dependencies(self.run, web)
        self.run("npm", "run", "build", cwd=web)
        self.run(
            self.candidate / ".venv/bin/python",
            "tools/check_version_consistency.py",
            cwd=self.candidate,
        )
        if not (web / ".next/BUILD_ID").is_file():
            raise RuntimeError("candidate build is incomplete")
        if not (self.active / "apps/web/.next/BUILD_ID").is_file():
            raise RuntimeError("previous web build is unavailable for rollback")
        trim_build_dependencies(self.candidate)
        self.run(
            self.candidate / ".venv/bin/python",
            "tools/share_runtime_dependencies.py",
            "--release",
            self.candidate,
            "--pool",
            self.service / "toolchains/package-blobs",
            cwd=self.candidate,
        )

    def _stamp_build_info(self) -> None:
        version_path = self.candidate / "VERSION"
        version = version_path.read_text(encoding="utf-8").strip() if version_path.is_file() else ""
        rev_result = self.run("git", "rev-parse", "HEAD", cwd=self.candidate, capture=True)
        git_commit = (rev_result.stdout or "").strip() or self.target
        build_time = datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
        payload = {
            "version": version or None,
            "git_commit": git_commit or None,
            "build_time": build_time,
        }
        atomic_write(
            self.candidate / ".build-info.json",
            (json.dumps(payload, indent=2) + "\n").encode("utf-8"),
            mode=0o644,
        )
        self.build_info = payload
        if version:
            self.environment["TRADING_MAX_BUILD_VERSION"] = version
        if git_commit:
            self.environment["TRADING_MAX_BUILD_COMMIT"] = git_commit
        self.environment["TRADING_MAX_BUILD_TIME"] = build_time

    def capture_configuration(self) -> None:
        self.private.mkdir(parents=True, mode=0o700)
        if self.env_file.exists():
            atomic_write(self.private / "previous.env", self.env_file.read_bytes())
        for service in SERVICES:
            label = f"com.engram.trading-max-{service}"
            plist = self.agents / (label + ".plist")
            if not plist.is_file():
                raise RuntimeError(f"pre-provisioned service is missing: {label}")
            atomic_write(self.private / plist.name, plist.read_bytes())
            result = self.run(
                "launchctl", "print", f"gui/{self.uid}/{label}", capture=True, check=False
            )
            if result.returncode == 0:
                self.started_services.append(service)
        if not {"api", "web", "worker"}.issubset(self.started_services):
            raise RuntimeError("API, web and worker must already be provisioned and loaded")
        self.save_record("built")

    def stop(self) -> None:
        # Unloading KeepAlive jobs prevents an old worker from restarting in
        # the middle of the pointer change. The backup job also shares state.
        for service in reversed(SERVICES):
            domain = f"gui/{self.uid}/com.engram.trading-max-{service}"
            status = self.run("launchctl", "print", domain, capture=True, check=False)
            if status.returncode == 0:
                pid = re.search(r"\bpid = (\d+)", status.stdout)
                self.run("launchctl", "bootout", domain)
                if pid:
                    for _ in range(30):
                        try:
                            os.kill(int(pid[1]), 0)
                        except ProcessLookupError:
                            break
                        time.sleep(1)
                    else:
                        raise RuntimeError(f"service did not stop: {service}")

    def capture_models(self) -> None:
        capture_llm_settings(self.state / "trading_max.db", self.private / "previous-models.json")

    def backup(self) -> None:
        result = self.run(
            self.candidate / ".venv/bin/python",
            self.candidate / "tools/manage_backups.py",
            "--repository",
            self.service / "backups/repository",
            "checkpoint",
            "--state-root",
            self.state,
            "--label",
            self.transaction,
            capture=True,
            live_stderr=True,
        )
        created = json.loads(result.stdout)
        if not created.get("snapshotRunId"):
            raise RuntimeError("deployment backup has no verified published snapshot")
        self.backup_manifest = created["manifest"]
        self.backup_checkpoint = created["checkpoint"]
        self.background_backup = "queued"

    def queue_backup(self) -> None:
        """Launchd owns the job after health acceptance; deployment never waits."""
        domain = f"gui/{self.uid}/com.engram.trading-max-backup"
        try:
            result = self.run("launchctl", "kickstart", domain, capture=True, check=False)
            self.background_backup = "scheduled" if result.returncode == 0 else "queued-for-retry"
        except OSError:
            self.background_backup = "queued-for-retry"
        if self.background_backup == "queued-for-retry":
            LOGGER.warning("background backup remains queued; launchd retries within 15 minutes")
        self.save_record("healthy")

    def activate(self) -> None:
        if not self.app.is_symlink():
            self.app.rename(self.previous)
        point_app(self.app, self.candidate)

    def configure(self) -> None:
        self.run(
            self.candidate / ".venv/bin/python",
            self.candidate / "deploy/macos/configure-host.py",
            "--preserve-credentials",
        )

    def migrate(self) -> None:
        self.run(self.candidate / "deploy/macos/migrate.sh", cwd=self.candidate)
        self.validate_state(self.candidate)

    def validate_state(self, release: Path) -> None:
        self.run(
            release / ".venv/bin/python",
            "-c",
            "from pathlib import Path; from trading_max.infrastructure import SnapshotStore; "
            "import sys; s=SnapshotStore(Path(sys.argv[1])).latest(); "
            "assert s is not None, 'no valid immutable snapshot'; "
            "print('Validated snapshot '+s.manifest.run_id)",
            self.state,
            cwd=release,
        )

    def start(self, *, restore=False) -> None:
        for service in self.started_services:
            name = f"com.engram.trading-max-{service}.plist"
            if restore:
                contents = (self.private / name).read_bytes()
            else:
                data = expand_plist_paths(
                    plistlib.loads((self.candidate / "deploy/macos" / name).read_bytes()),
                    self.service,
                    Path.home(),
                )
                data["EnvironmentVariables"] = {
                    **data.get("EnvironmentVariables", {}),
                    "TRADING_MAX_SERVICE_ROOT": str(self.service),
                    "TRADING_MAX_STATE_ROOT": str(self.state),
                }
                contents = plistlib.dumps(data)
            destination = self.agents / name
            atomic_write(destination, contents)
            self.run("launchctl", "bootstrap", f"gui/{self.uid}", destination, cwd=self.app)

    def health(self) -> None:
        for url in ("http://127.0.0.1:8421/ready", "http://127.0.0.1:3413/"):
            for _ in range(30):
                try:
                    with urlopen(url, timeout=5) as response:  # noqa: S310 - fixed loopback URLs
                        if response.status == 200:
                            if not url.endswith("/ready"):
                                break
                            payload = json.load(response)
                            if isinstance(payload, dict) and payload.get("status") == "ready":
                                break
                except (OSError, URLError, ValueError):
                    pass
                time.sleep(2)
            else:
                raise RuntimeError(f"readiness failed: {url}")
        worker = self.run(
            "launchctl", "print", f"gui/{self.uid}/com.engram.trading-max-worker", capture=True
        )
        if "state = running" not in worker.stdout:
            raise RuntimeError("worker is not running")

    def smoke(self) -> None:
        self.run(self.app / "deploy/macos/production-smoke.sh", cwd=self.app)

    def rollback(self) -> None:
        self.save_record("rolling-back")
        self.stop()
        # A failed initial rename can leave app unchanged. Never move/delete it
        # just to simulate a rollback that is already at the previous release.
        if self.previous.exists():
            point_app(self.app, self.previous)
        elif self.app.resolve() != self.active:
            raise RuntimeError("previous release is unavailable")
        saved_env = self.private / "previous.env"
        if saved_env.exists():
            atomic_write(self.env_file, saved_env.read_bytes())
        else:
            self.env_file.unlink(missing_ok=True)
        restore_llm_settings(self.state / "trading_max.db", self.private / "previous-models.json")
        self.start(restore=True)
        self.health()
        self.smoke()
        self.save_record("rolled-back")

    def execute(self) -> None:
        try:
            self.save_record("building")
            self.build()
            self.save_record("preflight-backup")
            self.backup()
            self.capture_configuration()
            self.cutover_started = True
            self.save_record("stopping")
            self.stop()
            self.capture_models()
            self.save_record("activating")
            self.activate()
            self.save_record("configuring")
            self.configure()
            self.save_record("migrating")
            self.migrate()
            self.save_record("starting")
            self.start()
            self.save_record("checking")
            self.health()
            self.smoke()
            self.save_record("healthy")
            self.queue_backup()
        except BaseException:
            if self.cutover_started:
                try:
                    self.rollback()
                except BaseException as rollback_error:
                    self.save_record("rollback-failed")
                    raise RuntimeError(
                        f"rollback failed; recovery record: {self.record}"
                    ) from rollback_error
            else:
                self.save_record("failed-before-cutover")
            raise


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="[deploy] %(message)s")
    parser = argparse.ArgumentParser()
    parser.add_argument("target", nargs="?")
    parser.add_argument(
        "--recover", type=Path, help="restore the retained runtime from a deployment record"
    )
    args = parser.parse_args()
    home = Path.home()
    service = Path(
        os.environ.get("TRADING_MAX_SERVICE_ROOT", home / "Services/trading-max")
    ).absolute()
    app = Path(os.environ.get("TRADING_MAX_APP_ROOT", service / "app")).absolute()
    state = Path(
        os.environ.get("TRADING_MAX_STATE_ROOT", home / "Library/Application Support/Trading Max")
    ).absolute()
    if app != service / "app":
        raise SystemExit("app must be the pre-provisioned service-root/app path")
    if bool(args.recover) == bool(args.target):
        parser.error("specify either a protected-main SHA or --recover")
    if args.target and not re.fullmatch(r"[0-9a-f]{40}", args.target):
        parser.error("target must be a full lowercase 40-character commit SHA")
    with deployment_lock(service):

        def interrupted(_signum, _frame):
            raise KeyboardInterrupt("deployment interrupted")

        signal.signal(signal.SIGTERM, interrupted)
        if args.recover:
            record = args.recover.resolve(strict=True)
            if record.parent != (service / "deployments").resolve():
                parser.error("recovery record must belong to this service root")
            data = json.loads(record.read_text())
            if data.get("retiredRuntimePaths"):
                parser.error(
                    "this recovery record was retired by retention; use a retained rollback record"
                )
            if data["phase"] not in {
                "stopping",
                "backing-up",
                "activating",
                "configuring",
                "migrating",
                "starting",
                "checking",
                "healthy",
                "rolling-back",
                "rollback-failed",
            }:
                parser.error("record has no active cutover to recover")
            if Path(data["app"]) != app or Path(data["state"]) != state:
                parser.error("record paths do not match this host")
            deployment = object.__new__(Deployment)
            deployment.target = data["target"]
            deployment.service, deployment.app, deployment.state = service, app, state
            deployment.record = record
            deployment.active = Path(data["originalActive"])
            deployment.candidate = Path(data["candidate"])
            deployment.previous = Path(data["previous"])
            deployment.private = Path(data["privateBackup"])
            if (
                deployment.candidate.parent != service / "releases"
                or deployment.previous.parent != service / "releases"
            ):
                parser.error("retained runtimes must belong to this service")
            if deployment.private.parent != state / "secrets/deployment-backups":
                parser.error("configuration backup must belong to this state root")
            deployment.env_file = state / "secrets/trading_max.env"
            deployment.agents = home / "Library/LaunchAgents"
            deployment.uid = os.getuid()
            deployment.started_services = data["loadedServices"]
            if not set(deployment.started_services).issubset(SERVICES):
                parser.error("record contains unknown services")
            deployment.environment = {
                **os.environ,
                "TRADING_MAX_SERVICE_ROOT": str(service),
                "TRADING_MAX_STATE_ROOT": str(state),
            }
            deployment.rollback()
        else:
            deployment = Deployment(args.target, service, app, state)
            try:
                deployment.execute()
            except RuntimeError as error:
                if type(error).__name__ in {"SqliteGateError", "SqliteProbeError"}:
                    LOGGER.error("%s", error)
                    return 1
                raise
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
