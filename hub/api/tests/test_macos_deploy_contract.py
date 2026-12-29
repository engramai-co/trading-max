from __future__ import annotations

import os
import shutil
import subprocess
import sys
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


def test_deploy_stages_pinned_protected_smoke(deployment_checkout, tmp_path: Path):
    zsh = shutil.which("zsh")
    if zsh is None:
        pytest.skip("zsh is required to exercise the macOS deploy contract")
    checkout, _, untrusted = deployment_checkout
    source = tmp_path / "source"
    scripts = source / "deploy/macos"
    scripts.mkdir(parents=True)
    (scripts / "release-manager.py").write_text(
        "from pathlib import Path\n"
        "smoke = Path(__file__).with_name('production-smoke.sh').read_text()\n"
        "print(smoke)\n"
        "raise SystemExit(80 if smoke == 'candidate' else 0)\n"
    )
    python = checkout / ".venv/bin/python"
    python.parent.mkdir(parents=True)
    python.symlink_to(sys.executable)
    revisions = []
    for name in ("candidate", "pinned", "newest"):
        (scripts / "production-smoke.sh").write_text(name)
        _git("add", "deploy", cwd=source)
        _git("commit", "-m", name, cwd=source)
        revisions.append(_git("rev-parse", "HEAD", cwd=source))
    _git("push", "origin", "main", cwd=source)
    for ref, status, message in (
        (untrusted, 65, "smoke revision must be reachable"),
        (revisions[0], 80, "candidate"),
        (revisions[1], 0, "pinned"),
        ("", 0, "newest"),
    ):
        result = subprocess.run(
            [zsh, str(DEPLOY_SCRIPT), revisions[0]],
            env={
                **_isolated_git_env(),
                "TRADING_MAX_APP_ROOT": str(checkout),
                "TRADING_MAX_DEPLOY_VALIDATE_ONLY": "false",
                "TRADING_MAX_SMOKE_SHA": ref,
            },
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == status, result.stderr
        assert message in result.stdout


def test_production_smoke_checks_dynamic_web_routes() -> None:
    script = PRODUCTION_SMOKE_SCRIPT.read_text(encoding="utf-8")

    assert 'for route in "/" "/health" "/analytics"' in script
    assert '"/health"' in script
    assert '"/analytics"' in script


def test_scheduled_smoke_finds_the_default_service_state(tmp_path: Path) -> None:
    secrets = tmp_path / "Library/Application Support/Trading Max/secrets"
    secrets.mkdir(parents=True)
    (secrets / "trading_max.env").write_text("TRADING_MAX_API_TOKEN=synthetic-secret\n")
    script = PRODUCTION_SMOKE_SCRIPT.read_text().split("fetch_json() {")[0]
    result = subprocess.run(
        [shutil.which("zsh") or "/bin/bash", "-c", script + '[[ -n "$probe" ]]'],
        cwd=ROOT,
        env={"HOME": str(tmp_path), "PATH": os.defpath},
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0
    assert not result.stdout and not result.stderr


def test_cold_dashboard_has_its_own_deadline_and_failure_is_fatal() -> None:
    script = PRODUCTION_SMOKE_SCRIPT.read_text().split('health="$(fetch_json')[0]
    calls = """
curl() {
    echo "$*" >&2
    case "$*" in
        */v2/dashboard/lens/overview?detail=summary) return 28 ;;
    esac
}
fetch_json "$API_BASE/ready"
"""
    dashboard = next(
        line
        for line in PRODUCTION_SMOKE_SCRIPT.read_text().splitlines()
        if line.lstrip().startswith(
            'fetch_json "$API_BASE/v2/dashboard/lens/overview?detail=summary"'
        )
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
    assert (
        "--max-time 30 http://127.0.0.1:8421/v2/dashboard/lens/overview?detail=summary"
        in result.stderr
    )
    assert "Smoke failed on /v2/dashboard/lens/overview?detail=summary" in result.stderr
    assert "unexpected" not in result.stdout


def _brotli_compress(node: str, payload: bytes) -> bytes:
    return subprocess.run(
        [
            node,
            "-e",
            "const f=require('node:fs'),z=require('node:zlib');process.stdout.write(z.brotliCompressSync(f.readFileSync(0)));",
        ],
        input=payload,
        capture_output=True,
        check=True,
        timeout=15,
    ).stdout


_DEFAULT = object()


def _run_production_smoke(
    *,
    overview_responder,
    probe_root: Path | None = None,
    legacy_checkout: Path | None = None,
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

    version = "v1" if legacy_checkout else "v2"
    api_payloads: dict[str, object] = {
        "/health": {"status": "ok", "latestRunId": "run-synthetic-1"}
        if health_payload is _DEFAULT
        else health_payload,
        "/ready": {"status": "ready"} if ready_payload is _DEFAULT else ready_payload,
        f"/{version}/dashboard/lens/overview?detail=summary": _valid_empty_overview(
            omit_default_lists=True
        )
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

        def _send(
            self, status: int, content_type: str, body: bytes, encoding: str | None = None
        ) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            if encoding is not None:
                self.send_header("Content-Encoding", encoding)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            if probe_root and self.path.startswith(("/v1/", "/v2/", "/api/backend/")):
                from trading_max.infrastructure.read_probe import valid_probe

                if self.path.startswith(("/v1/", "/v2/")):
                    proof = self.headers.get("Authorization", "").removeprefix("Bearer ")
                else:
                    proof = self.headers.get("Cookie", "").removeprefix(
                        f"tm-device-{self.server.server_port}="
                    )
                if not valid_probe("synthetic-secret", proof):
                    self.send_error(401)
                    return
            if self.path in api_payloads:
                raw = json.dumps(api_payloads[self.path]).encode("utf-8")
                self._send(200, "application/json", raw)
                return
            if self.path in web_routes:
                self._send(
                    200, "text/html; charset=utf-8", b"<!doctype html><html><body>ok</body></html>"
                )
                return
            if self.path == "/api/backend/dashboard/lens/overview?detail=summary":
                if self.headers.get("X-Trading-Max-Lens") != "2":
                    self.send_error(400)
                    return
                status, encoding, body = overview_responder(
                    self.headers.get("Accept-Encoding", ""), node, gzip
                )
                self._send(status, "application/json", body, encoding)
                return
            self.send_error(404)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        return subprocess.run(
            [zsh, str(PRODUCTION_SMOKE_SCRIPT)],
            cwd=legacy_checkout or ROOT,
            env={
                "PATH": os.environ.get("PATH", os.defpath),
                **({"TRADING_MAX_STATE_ROOT": str(probe_root)} if probe_root else {}),
                "TRADING_MAX_API_BASE": base,
                "TRADING_MAX_WEB_BASE": base,
                "TRADING_MAX_NODE_BINARY": node,
            },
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


def test_scheduled_smoke_on_a_restored_v1_checkout(tmp_path: Path) -> None:
    import json

    (tmp_path / "contracts").mkdir()
    (tmp_path / "contracts/openapi.json").write_text(
        json.dumps({"paths": {"/v1/dashboard/lens/{view}": {}}})
    )
    raw = json.dumps(_valid_empty_overview()).encode()
    result = _run_production_smoke(
        overview_responder=lambda *_: (200, None, raw), legacy_checkout=tmp_path
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("omit_default_lists", [False, True])
def test_production_smoke_accepts_valid_empty_portfolio_across_gzip_and_br(
    omit_default_lists: bool,
    tmp_path: Path,
) -> None:
    import json

    raw_json = json.dumps(_valid_empty_overview(omit_default_lists=omit_default_lists)).encode()

    def responder(accept: str, node: str, gzip_mod):
        if "br" in accept and "gzip" not in accept:
            return 200, "br", _brotli_compress(node, raw_json)
        return 200, "gzip", gzip_mod.compress(raw_json)

    (tmp_path / "secrets").mkdir()
    (tmp_path / "secrets/trading_max.env").write_text("TRADING_MAX_API_TOKEN='synthetic-secret'\n")
    result = _run_production_smoke(overview_responder=responder, probe_root=tmp_path)
    assert "synthetic-secret" not in result.stdout + result.stderr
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
        "bad_view",
        "null_holdings",
    ],
)
def test_production_smoke_rejects_double_compressed_corrupt_and_null_responses(
    fault_kind: str,
) -> None:
    import json
    from functools import partial

    marker = "synthetic-holding-marker"
    valid = json.dumps(_valid_empty_overview()).encode()

    def responder(accept: str, node: str, gzip_mod):
        gz = gzip_mod.compress
        br = partial(_brotli_compress, node)
        target_accept = (
            "br" if fault_kind.endswith("_br") or fault_kind == "br_over_gzip" else "gzip"
        )
        if accept != target_accept:
            return (200, "br", br(valid)) if accept == "br" else (200, "gzip", gz(valid))
        match fault_kind:
            case "double_gzip":
                return 200, "gzip", gz(gz(valid))
            case "double_br":
                return 200, "br", br(br(valid))
            case "br_over_gzip":
                return 200, "br", br(gz(valid))
            case "stacked_header":
                return 200, "gzip, gzip", gz(valid)
            case "unlabelled_gzip":
                return 200, None, gz(valid)
            case "unlabelled_br":
                return 200, None, br(valid)
            case "corrupt_gzip":
                return 200, "gzip", b"not-valid-gzip"
            case "corrupt_br":
                return 200, "br", b"\xff\xff\xffcorrupt-brotli"
            case "corrupt_json":
                return 200, "gzip", gz(f'{{"holdings":[{{"ticker":"{marker}"}}]broken'.encode())
            case "null_plain":
                return 200, None, b"null"
            case "null_gzip":
                return 200, "gzip", gz(b"null")
            case "null_br":
                return 200, "br", br(b"null")
            case "empty_object":
                return 200, "gzip", gz(b"{}")
            case "bad_view":
                bad = {**_valid_empty_overview(), "view": marker}
                return 200, "gzip", gz(json.dumps(bad).encode())
            case "null_holdings":
                bad = {**_valid_empty_overview(), "accounts": [{"name": marker}], "holdings": None}
                return 200, "gzip", gz(json.dumps(bad).encode())
        raise AssertionError(fault_kind)

    result = _run_production_smoke(overview_responder=responder)
    assert result.returncode != 0, f"{fault_kind} unexpectedly passed:\n{result.stdout}"
    assert marker not in (result.stdout + result.stderr)
    assert "/api/backend/dashboard/lens/overview?detail=summary" in result.stderr
    if fault_kind == "bad_view":
        assert "view" in result.stderr
    if fault_kind == "null_holdings":
        assert "holdings" in result.stderr


def test_production_smoke_rejects_not_ready_and_null_api_payloads() -> None:
    import json

    marker = "synthetic-holding-marker"
    valid = json.dumps(_valid_empty_overview()).encode()

    def ok_overview(accept: str, node: str, gzip_mod):
        return (
            (200, "br", _brotli_compress(node, valid))
            if accept == "br"
            else (200, "gzip", gzip_mod.compress(valid))
        )

    cases = [
        ({"ready_payload": {"status": "not_ready", "detail": marker}}, "/ready", "status"),
        ({"health_payload": None}, "/health", "object"),
        ({"ready_payload": None}, "/ready", "object"),
        (
            {"dashboard_payload": {**_valid_empty_overview(), "view": "other"}},
            "/v2/dashboard/lens/overview?detail=summary",
            "view",
        ),
        (
            {"dashboard_payload": {**_valid_empty_overview(), "holdings": None}},
            "/v2/dashboard/lens/overview?detail=summary",
            "holdings",
        ),
        ({"dashboard_payload": None}, "/v2/dashboard/lens/overview?detail=summary", "object"),
        (
            {
                "dashboard_payload": {
                    "totalValueGbp": 1250.0,
                    "accounts": [{"accountId": "isa", "label": marker}],
                    "holdings": [{"ticker": marker}, {"ticker": f"{marker}-2"}],
                }
            },
            "/v2/dashboard/lens/overview?detail=summary",
            "generatedAt",
        ),
    ]
    for kwargs, route, expected_token in cases:
        result = _run_production_smoke(overview_responder=ok_overview, **kwargs)
        assert result.returncode != 0
        assert marker not in (result.stdout + result.stderr)
        assert route in result.stderr
        assert expected_token in result.stderr


@pytest.mark.skipif(not Path("/bin/zsh").exists(), reason="macOS launcher requires zsh")
@pytest.mark.parametrize("sessions", [False, True])
def test_web_launcher_isolates_discovery_and_server_environments(
    tmp_path: Path, sessions: bool
) -> None:
    app = tmp_path / "app"
    node = app / ".node-runtime/node"
    node.parent.mkdir(parents=True)
    node.symlink_to(sys.executable)
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    (secrets / "trading_max.env").write_text(
        "PORTFOLIO_BACKEND_TOKEN=synthetic-secret\n"
        "export DEEPSEEK_API_KEY=synthetic-secret\n"
        "T212_ISA_ENVIRONMENT=demo\n"
        "TRADING_MAX_ALLOWED_HOSTS=alias.example\n"
        "TRADING_MAX_ENV=production\n"
        f"TRADING_MAX_WEB_SESSIONS={int(sessions)}\n"
    )
    discovery = app / "deploy/macos/resolve-tailnet-hosts.mjs"
    discovery.parent.mkdir(parents=True)
    discovery.write_text(
        "import os\n"
        "assert set(os.environ) <= {'_', 'PATH', 'TRADING_MAX_TAILSCALE_BINARY', 'LC_CTYPE', '__CF_USER_TEXT_ENCODING'}\n"
        "print('host.example')\n"
    )
    server = app / "apps/web/.next/standalone/server.js"
    server.parent.mkdir(parents=True)
    server.write_text(
        "import os\n"
        "assert 'TRADING_MAX_API_TOKEN' not in os.environ\n"
        "if os.environ.get('TRADING_MAX_WEB_SESSIONS') == '1':\n"
        "    assert 'PORTFOLIO_BACKEND_TOKEN' not in os.environ\n"
        "else:\n"
        "    assert os.environ['PORTFOLIO_BACKEND_TOKEN'] == 'synthetic-secret'\n"
        "assert os.environ['TRADING_MAX_TAILNET_HOSTS'] == 'host.example'\n"
        "assert os.environ['TRADING_MAX_ALLOWED_HOSTS'] == 'alias.example'\n"
        "print(*sorted(set(os.environ) - {'_', 'LC_CTYPE', '__CF_USER_TEXT_ENCODING'}))\n"
    )
    result = subprocess.run(
        ["/bin/zsh", "-f", str(DEPLOY_SCRIPT.with_name("run-web.sh"))],
        env={
            "HOME": str(tmp_path),
            "TRADING_MAX_SERVICE_ROOT": str(tmp_path),
            "TRADING_MAX_STATE_ROOT": str(tmp_path),
            "TRADING_MAX_TAILSCALE_BINARY": "/synthetic",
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
        "TRADING_MAX_TAILNET_HOSTS",
    }
