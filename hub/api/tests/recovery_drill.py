import hashlib
import io
import json
import os
import sys
import tarfile
from contextlib import redirect_stderr, redirect_stdout
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import gettempdir

from fastapi.testclient import TestClient
from trading_max.diagnostics import BackupPolicy

from .conftest import make_research_root
from .test_admin_diagnostics_contract import _issue_admin_headers, _make_app
from .test_upgrade_snapshot_validation import capture_accounts, create_state, restore_accounts


def capture(root):
    state = create_state(root)
    captured, old, history = capture_accounts(root, state, make_research_root(root))
    assert state.root.stat().st_uid == os.getuid()
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w:gz") as archive:
        archive.add(root / "backups", arcname="backups")
    data = stream.getvalue()
    header = [os.getuid(), captured.isoformat(), old, history, hashlib.sha256(data).hexdigest()]
    return json.dumps(header).encode() + b"\n" + data


def restore(root):
    sender, stamp, old, history, digest = json.loads(sys.stdin.buffer.readline())
    assert sender == 12001 and sender != os.getuid()
    data = sys.stdin.buffer.read()
    assert hashlib.sha256(data).hexdigest() == digest
    home = Path.home()
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
        archive.extractall(home, filter="data")
    target = root / "state"
    target.mkdir(mode=0o700)
    restore_accounts(home, target, old, history)
    assert all(path.stat().st_uid == os.getuid() for path in (target, *target.rglob("*")))
    assert target.stat().st_mode & 0o777 == 0o700
    assert (target / "secrets/trading_max.env").stat().st_mode & 0o777 == 0o600
    captured = datetime.fromisoformat(stamp)
    verified = datetime.now(UTC)
    app = _make_app(target)
    _, headers = _issue_admin_headers(app)
    monitor = app.state.diagnostics
    monitor.backup_policy_provider = lambda: BackupPolicy(
        configured=True, last_success_at=verified, verified_capture_at=captured
    )
    with TestClient(app, base_url="http://127.0.0.1:8421") as client:
        for now in (verified, verified + timedelta(minutes=10)):
            monitor.evaluate_once(now=now)
            state = client.get("/admin/v1/state", headers=headers).json()
            assert state["recoveryPointAgeSeconds"] == int((now - captured).total_seconds())
    age = int((verified - captured).total_seconds())
    return (
        f"UID {sender} to {os.getuid()}: private state, old session rejected, "
        f"two totals and nine history rows verified. Recovery age {age}s, then {age + 600}s.\n"
    ).encode()


def main():
    phase = sys.argv[1]
    if (
        os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted"
        or not __debug__
        or os.getuid() != os.geteuid()
        or os.getuid() != {"capture": 12001, "restore": 12002}[phase]
    ):
        raise SystemExit("Unexpected recovery drill identity or disabled assertions")
    os.umask(0o077)
    root = Path(gettempdir()) / "drill"
    assert root / "state" == Path(os.environ["TRADING_MAX_STATE_ROOT"])
    root.mkdir(mode=0o700)
    Path.home().mkdir(mode=0o700, exist_ok=True)
    with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
        try:
            result = capture(root) if phase == "capture" else restore(root)
        except Exception as exc:
            raise SystemExit(f"{phase} failed ({type(exc).__name__})") from None
    sys.stdout.buffer.write(result)


if __name__ == "__main__":
    main()
