import gzip
import json
import os
import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from trading_max.infrastructure.read_probe import valid_probe

from .test_macos_deploy_contract import _brotli_compress, _valid_empty_overview


@pytest.mark.parametrize(
    ("encoding", "fault"),
    [
        (None, ""),
        ("gzip", ""),
        ("br", ""),
        ("gzip", "double"),
        ("br", "corrupt"),
        ("gzip", "invalid-json"),
        ("gzip, gzip", "stacked"),
        (None, "wrong-view"),
    ],
)
def test_upgrade_checks_browser_overview(tmp_path: Path, encoding: str | None, fault: str):
    check_overview(tmp_path, encoding, fault, candidate=True)


def test_restore_verification_without_device_support(tmp_path: Path):
    check_overview(tmp_path, None, "", candidate=False)


def check_overview(tmp_path: Path, encoding: str | None, fault: str, *, candidate: bool):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is required to check the Web proxy")
    overview = _valid_empty_overview(omit_default_lists=True)
    if fault == "wrong-view":
        overview["view"] = "holdings"
    raw = json.dumps(overview).encode()
    if fault == "invalid-json":
        raw = b"synthetic-private-marker"
    if fault == "double":
        raw = gzip.compress(raw)
    if encoding == "br":
        raw = _brotli_compress(node, raw)
    elif encoding:
        raw = gzip.compress(raw)
    if fault == "corrupt":
        raw = raw[: len(raw) // 2]

    worker = {"pid": os.getpid(), "healthy": True, "version": "1.0.0", "gitCommit": "test"}
    routes = {
        "/ready": {"status": "ready", "worker": worker, "latestRunId": overview["runId"]},
        "/health": {"api": worker, "worker": worker, "web": {"buildId": "test-build"}},
        "/v1/snapshots/latest": {"runId": overview["runId"]},
    }
    accepted = []
    authenticated = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            if self.path == "/api/backend/dashboard/lens/overview?detail=summary":
                accepted.append(
                    (self.headers.get("Accept-Encoding"), self.headers.get("X-Trading-Max-Lens"))
                )
                cookie = self.headers.get("Cookie", "")
                proof = cookie.removeprefix(f"tm-device-{self.server.server_port}=")
                authenticated.append(valid_probe("synthetic-secret", proof))
                if encoding:
                    self.send_header("Content-Encoding", encoding)
                body = raw
            elif self.path == "/":
                body = b"<!doctype html>"
            else:
                if self.path == "/v1/snapshots/latest":
                    proof = self.headers.get("Authorization", "").removeprefix("Bearer ")
                    authenticated.append(valid_probe("synthetic-secret", proof))
                body = json.dumps(routes[self.path]).encode()
            self.end_headers()
            self.wfile.write(body)

    build = tmp_path / "apps/web/.next"
    build.mkdir(parents=True)
    (build / "BUILD_ID").write_text("test-build")
    (tmp_path / ".build-info.json").write_text(json.dumps({"git_commit": "test"}))
    upgrade = Path(__file__).resolve().parents[3] / "deploy/local/upgrade.sh"
    if candidate:
        helper = Path("hub/backend/src/trading_max/infrastructure/read_probe.py")
        (tmp_path / helper).parent.mkdir(parents=True)
        shutil.copyfile(upgrade.parents[2] / helper, tmp_path / helper)
        secrets = tmp_path / "state/secrets"
        secrets.mkdir(parents=True)
        (secrets / "trading_max.env").write_text(
            "TRADING_MAX_API_TOKEN=synthetic-secret\nTRADING_MAX_WEB_SESSIONS=1\n"
        )
    script = upgrade.read_text().rsplit('\nmain "$@"', 1)[0]
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            probe = tmp_path / "probe.sh"
            probe.write_text(
                script
                + f"""
APP_ROOT="$PWD"
STATE_ROOT="$PWD/state"
MODE=foreground
STARTED_FG_PID=$PPID
API_PORT={server.server_port}
WEB_PORT=$API_PORT
verify_services 3 0 1.0.0 test {"candidate" if candidate else ""}
"""
            )
            result = subprocess.run(
                ["/bin/bash", str(probe)],
                cwd=tmp_path,
                env={**os.environ, "TRADING_MAX_NODE_BINARY": node},
                capture_output=True,
                text=True,
                timeout=10,
            )
        finally:
            server.shutdown()
            thread.join(timeout=5)
    assert (result.returncode == 0) == (not fault), result.stdout + result.stderr
    assert accepted == ([("br, gzip", "2")] if candidate else [])
    assert authenticated == ([True, True] if candidate else [False])
    assert "synthetic-secret" not in result.stdout + result.stderr
    assert "deployment-read-v1" not in result.stdout + result.stderr
    assert "synthetic-private-marker" not in result.stdout + result.stderr
