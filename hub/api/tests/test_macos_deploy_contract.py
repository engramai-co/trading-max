from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
DEPLOY_SCRIPT = ROOT / "deploy" / "macos" / "deploy.sh"
PRODUCTION_SMOKE_SCRIPT = ROOT / "deploy" / "macos" / "production-smoke.sh"
GIT = shutil.which("git")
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


def _isolated_git_env(base_env: dict[str, str] | os._Environ[str] | None = None) -> dict[str, str]:
    source = os.environ if base_env is None else base_env
    env = {k: v for k, v in source.items() if not k.startswith("GIT_")}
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
    git_dir = repo / ".git" if (repo / ".git").is_dir() else repo
    info_dir = git_dir / "info"
    info_dir.mkdir(parents=True, exist_ok=True)
    exclude = info_dir / "exclude"
    if not exclude.exists():
        exclude.write_text("", encoding="utf-8")
    for key, value in (
        ("user.email", "ci@example.invalid"),
        ("user.name", "CI"),
        ("gc.auto", "0"),
        ("maintenance.auto", "false"),
        ("core.fsmonitor", "false"),
        ("commit.gpgsign", "false"),
        ("tag.gpgsign", "false"),
        ("core.excludesFile", os.devnull),
        ("core.attributesFile", os.devnull),
    ):
        _git("config", key, value, cwd=repo)


@pytest.fixture
def deployment_checkout(tmp_path: Path) -> tuple[Path, str, str]:
    remote = tmp_path / "remote.git"
    source = tmp_path / "source"
    checkout = tmp_path / "service" / "app"
    remote.mkdir()
    source.mkdir()
    _git("init", "--template=", "--bare", cwd=remote)
    (remote / "info").mkdir(parents=True, exist_ok=True)
    (remote / "info" / "exclude").write_text("", encoding="utf-8")
    _git("init", "--template=", "-b", "main", cwd=source)
    _configure_isolated_repo(source)
    (source / "README.md").write_text("trusted\n", encoding="utf-8")
    _git("add", "README.md", cwd=source)
    _git("commit", "-m", "trusted", cwd=source)
    _git("remote", "add", "origin", str(remote), cwd=source)
    _git("push", "-u", "origin", "main", cwd=source)
    _git("clone", "--branch", "main", str(remote), str(checkout), cwd=tmp_path)
    _configure_isolated_repo(checkout)
    (checkout / "UNREVIEWED.md").write_text("untrusted\n", encoding="utf-8")
    _git("add", "UNREVIEWED.md", cwd=checkout)
    _git("commit", "-m", "untrusted", cwd=checkout)
    untrusted = _git("rev-parse", "HEAD", cwd=checkout)
    (source / "README.md").write_text("trusted\nupdated\n", encoding="utf-8")
    _git("add", "README.md", cwd=source)
    _git("commit", "-m", "trusted update", cwd=source)
    trusted = _git("rev-parse", "HEAD", cwd=source)
    _git("push", "origin", "main", cwd=source)
    return checkout, trusted, untrusted


def _run_deploy_validation(checkout: Path, target: str) -> subprocess.CompletedProcess[str]:
    zsh = shutil.which("zsh")
    if zsh is None:
        pytest.skip("zsh is required to exercise the macOS deploy contract")
    environment = {
        **_isolated_git_env(),
        "TRADING_MAX_APP_ROOT": str(checkout),
        "TRADING_MAX_DEPLOY_VALIDATE_ONLY": "true",
    }
    return subprocess.run(
        [zsh, str(DEPLOY_SCRIPT), target],
        cwd=ROOT,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )


def test_deploy_rejects_non_sha_target(tmp_path: Path) -> None:
    checkout = tmp_path / "app"
    checkout.mkdir()
    result = _run_deploy_validation(checkout, "main")
    assert result.returncode == 64
    assert "full lowercase 40-character commit SHA" in result.stderr


def test_deploy_accepts_only_commits_reachable_from_main(
    deployment_checkout: tuple[Path, str, str],
) -> None:
    checkout, trusted, untrusted = deployment_checkout

    accepted = _run_deploy_validation(checkout, trusted)
    assert accepted.returncode == 0, accepted.stdout + accepted.stderr
    assert "validation-only deployment contract passed" in accepted.stdout

    rejected = _run_deploy_validation(checkout, untrusted)
    assert rejected.returncode == 65
    assert "is not reachable from origin/main" in rejected.stdout


def test_production_smoke_checks_dynamic_web_routes() -> None:
    script = PRODUCTION_SMOKE_SCRIPT.read_text(encoding="utf-8")

    assert 'for route in "/" "/health" "/analytics"' in script
    assert '"/health"' in script
    assert '"/analytics"' in script


def test_cold_dashboard_has_its_own_deadline_and_failure_is_fatal() -> None:
    script = PRODUCTION_SMOKE_SCRIPT.read_text().split('health="$(fetch_json')[0]
    calls = """
curl() {
    echo "$*" >&2
    case "$*" in
        */v1/dashboard) return 28 ;;
    esac
}
fetch_json "$API_BASE/ready"
"""
    dashboard = next(
        line
        for line in PRODUCTION_SMOKE_SCRIPT.read_text().splitlines()
        if line.startswith('fetch_json "$API_BASE/v1/dashboard"')
    )
    result = subprocess.run(
        [
            shutil.which("zsh") or "/bin/bash",
            "-c",
            script + calls + dashboard + "\necho unexpected",
        ],
        capture_output=True,
        text=True,
        env={"PATH": os.defpath},
        check=False,
    )
    assert result.returncode == 28
    assert "--max-time 15 http://127.0.0.1:8421/ready" in result.stderr
    assert "--max-time 30 http://127.0.0.1:8421/v1/dashboard" in result.stderr
    assert "Smoke failed on /v1/dashboard" in result.stderr
    assert "unexpected" not in result.stdout


def _brotli_compress(node: str, payload: bytes) -> bytes:
    completed = subprocess.run(
        [
            node,
            "-e",
            "const z = require('node:zlib'); "
            "const chunks = []; "
            "process.stdin.on('data', (c) => chunks.push(c)); "
            "process.stdin.on('end', () => process.stdout.write(z.brotliCompressSync(Buffer.concat(chunks))));",
        ],
        input=payload,
        capture_output=True,
        check=True,
        timeout=15,
    )
    return completed.stdout


_DEFAULT = object()


def _run_production_smoke(
    *,
    overview_responder,
    ready_payload: object = _DEFAULT,
    health_payload: object = _DEFAULT,
    dashboard_payload: object = _DEFAULT,
) -> subprocess.CompletedProcess[str]:
    import gzip
    import json
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    zsh = shutil.which("zsh")
    node = shutil.which("node")
    if zsh is None or node is None:
        pytest.skip("zsh and node are required to run production-smoke.sh")

    api_payloads: dict[str, object] = {
        "/health": {"status": "ok", "latestRunId": "run-synthetic-1"}
        if health_payload is _DEFAULT
        else health_payload,
        "/ready": {"status": "ready"} if ready_payload is _DEFAULT else ready_payload,
        "/v1/dashboard": {
            "generatedAt": "2026-12-15T00:00:00Z",
            "brokerAsOf": "2026-12-15T00:00:00Z",
            "researchAsOf": "",
            "totalValueGbp": 0.0,
            "accounts": [],
            "holdings": [],
        }
        if dashboard_payload is _DEFAULT
        else dashboard_payload,
        "/v1/research/status": {"runId": "run-synthetic-1", "artifacts": []},
        "/v1/snapshots/latest": {
            "runId": "run-synthetic-1",
            "artifacts": [{"key": "account/broker_snapshot_metrics.json"}],
        },
    }
    web_routes = {"/", "/health", "/analytics", "/research", "/holdings", "/review", "/settings"}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args) -> None:
            pass

        def do_GET(self) -> None:
            if self.path in api_payloads:
                raw = json.dumps(api_payloads[self.path]).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
            if self.path in web_routes:
                raw = b"<!doctype html><html><body>ok</body></html>"
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
            if self.path == "/api/backend/dashboard/lens/overview?detail=summary":
                accept = self.headers.get("Accept-Encoding", "")
                status, encoding, body = overview_responder(accept, node, gzip)
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                if encoding is not None:
                    self.send_header("Content-Encoding", encoding)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_error(404)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{port}"
        env = {
            "PATH": os.environ.get("PATH", os.defpath),
            "TRADING_MAX_API_BASE": base,
            "TRADING_MAX_WEB_BASE": base,
            "TRADING_MAX_NODE_BINARY": node,
        }
        return subprocess.run(
            [zsh, str(PRODUCTION_SMOKE_SCRIPT)],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _valid_empty_overview(*, omit_default_lists: bool = False) -> dict[str, object]:
    payload: dict[str, object] = {
        "view": "overview",
        "runId": "run-empty-1",
        "generatedAt": "2026-12-15T00:00:00Z",
        "brokerAsOf": "2026-12-15T00:00:00Z",
        "researchAsOf": "",
        "totalValueGbp": 0.0,
        "totalCashGbp": 0.0,
        "totalInvestedGbp": 0.0,
        "totalUnrealizedPnlGbp": 0.0,
    }
    if not omit_default_lists:
        payload["accounts"] = []
        payload["holdings"] = []
    return payload


@pytest.mark.parametrize("omit_default_lists", [False, True])
def test_production_smoke_accepts_valid_empty_portfolio_across_gzip_and_br(
    omit_default_lists: bool,
) -> None:
    import json

    raw_json = json.dumps(_valid_empty_overview(omit_default_lists=omit_default_lists)).encode(
        "utf-8"
    )

    def responder(accept: str, node: str, gzip_mod):
        if "br" in accept and "gzip" not in accept:
            return 200, "br", _brotli_compress(node, raw_json)
        return 200, "gzip", gzip_mod.compress(raw_json)

    result = _run_production_smoke(overview_responder=responder)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Trading Max read-only production smoke passed" in result.stdout


@pytest.mark.parametrize(
    "fault_kind",
    [
        "double_gzip",
        "double_br",
        "br_over_gzip",
        "stacked_header",
        "unlabelled_gzip",
        "unlabelled_br",
        "corrupt_gzip",
        "corrupt_br",
        "corrupt_json",
        "null_plain",
        "null_gzip",
        "null_br",
        "empty_object",
        "null_holdings",
    ],
)
def test_production_smoke_rejects_double_compressed_corrupt_and_null_responses(
    fault_kind: str,
) -> None:
    import json

    valid_bytes = json.dumps(_valid_empty_overview()).encode("utf-8")

    def responder(accept: str, node: str, gzip_mod):
        if fault_kind == "double_gzip" and accept == "gzip":
            return 200, "gzip", gzip_mod.compress(gzip_mod.compress(valid_bytes))
        if fault_kind == "double_br" and accept == "br":
            return 200, "br", _brotli_compress(node, _brotli_compress(node, valid_bytes))
        if fault_kind == "br_over_gzip" and accept == "br":
            return 200, "br", _brotli_compress(node, gzip_mod.compress(valid_bytes))
        if fault_kind == "stacked_header" and accept == "gzip":
            return 200, "gzip, gzip", gzip_mod.compress(valid_bytes)
        if fault_kind == "unlabelled_gzip" and accept == "gzip":
            return 200, None, gzip_mod.compress(valid_bytes)
        if fault_kind == "unlabelled_br" and accept == "br":
            return 200, None, _brotli_compress(node, valid_bytes)
        if fault_kind == "corrupt_gzip" and accept == "gzip":
            return 200, "gzip", b"not-valid-gzip"
        if fault_kind == "corrupt_br" and accept == "br":
            return 200, "br", b"\xff\xff\xffcorrupt-brotli"
        if fault_kind == "corrupt_json" and accept == "gzip":
            return 200, "gzip", gzip_mod.compress(b"{broken-json")
        if fault_kind == "null_plain" and accept == "gzip":
            return 200, None, b"null"
        if fault_kind == "null_gzip" and accept == "gzip":
            return 200, "gzip", gzip_mod.compress(b"null")
        if fault_kind == "null_br" and accept == "br":
            return 200, "br", _brotli_compress(node, b"null")
        if fault_kind == "empty_object" and accept == "gzip":
            return 200, "gzip", gzip_mod.compress(b"{}")
        if fault_kind == "null_holdings" and accept == "gzip":
            bad = {**_valid_empty_overview(), "holdings": None}
            return 200, "gzip", gzip_mod.compress(json.dumps(bad).encode("utf-8"))
        if accept == "br":
            return 200, "br", _brotli_compress(node, valid_bytes)
        return 200, "gzip", gzip_mod.compress(valid_bytes)

    result = _run_production_smoke(overview_responder=responder)
    assert result.returncode != 0, f"{fault_kind} unexpectedly passed:\n{result.stdout}"


def test_production_smoke_rejects_not_ready_and_null_api_payloads() -> None:
    import json

    valid_bytes = json.dumps(_valid_empty_overview()).encode("utf-8")

    def ok_overview(accept: str, node: str, gzip_mod):
        if accept == "br":
            return 200, "br", _brotli_compress(node, valid_bytes)
        return 200, "gzip", gzip_mod.compress(valid_bytes)

    not_ready = _run_production_smoke(
        overview_responder=ok_overview,
        ready_payload={"status": "not_ready"},
    )
    assert not_ready.returncode != 0

    null_health = _run_production_smoke(
        overview_responder=ok_overview,
        health_payload=None,
    )
    assert null_health.returncode != 0

    null_ready = _run_production_smoke(
        overview_responder=ok_overview,
        ready_payload=None,
    )
    assert null_ready.returncode != 0

    null_dashboard = _run_production_smoke(
        overview_responder=ok_overview,
        dashboard_payload=None,
    )
    assert null_dashboard.returncode != 0
