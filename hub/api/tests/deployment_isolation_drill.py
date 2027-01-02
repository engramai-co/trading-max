import grp
import json
import os
import runpy
import sys
from pathlib import Path

from tools.deployment_isolation import check_path, check_state_canary


def rehearse(home: Path, phase: str) -> None:
    assert phase in {"install", "switch", "rollback", "verify", "runner"}
    assert os.getuid() == os.geteuid() != 0
    assert os.getgid() == os.getegid() != 0 and 0 not in os.getgroups()
    service = home / "Services/trading-max"
    state = home / "Library/Application Support/Trading Max"
    marker = state / ".deployment-isolation-canary"
    previous = service / "releases/previous"
    app = service / "app"
    runner = phase == "runner"
    if phase == "install":
        home.mkdir()
        service.mkdir(mode=0o700, parents=True)
        (home / "Library").mkdir(mode=0o700)
        state.mkdir(mode=0o700, parents=True)
        marker.touch(mode=0o600, exist_ok=False)
        previous.mkdir(parents=True)
        app.symlink_to(previous)

    uid = home.stat().st_uid
    assert (os.getuid() != uid) == runner, "wrong identity"
    for directory in (home, service.parent, service, home / "Library"):
        assert directory.stat().st_uid == uid
        check_path(directory, uid, directory in (service, home / "Library"), runner)
    check_state_canary(home, uid, runner)
    if runner:
        try:
            app.readlink()
        except PermissionError:
            return
        raise AssertionError("runner can inspect the service pointer")

    if phase != "rollback":
        assert app.resolve(strict=True) == previous
    if phase in {"switch", "rollback"}:
        manager = Path(__file__).resolve().parents[3] / "deploy/macos/release-manager.py"
        deployment = runpy.run_path(str(manager))["Deployment"]
        if phase == "switch":
            deploy = deployment("a" * 40, service, app, state)
            deploy._stage_rollback_link()
            deploy.activate()
            assert app.resolve(strict=True) == deploy.candidate
            deploy.save_record("checking")
        else:
            (record,) = (service / "deployments").glob("*.json")
            (rollback,) = service.glob(".app-*")
            data = json.loads(record.read_text())
            deploy = object.__new__(deployment)
            deploy.app = app
            deploy.previous = Path(data["previous"])
            deploy.active = Path(data["originalActive"])
            deploy.candidate = Path(data["candidate"])
            assert app.resolve(strict=True) == deploy.candidate != previous
            assert rollback.readlink() == deploy.previous == previous
            deploy._restore_pointer(rollback)
            assert app.resolve(strict=True) == previous
        check_state_canary(home, uid, runner=False)
    sys.stdout.write(f"{marker.stat().st_dev}:{marker.stat().st_ino}\n")


if __name__ == "__main__":
    assert os.environ["RUNNER_ENVIRONMENT"] == "github-hosted"
    if sys.platform == "darwin":
        assert grp.getgrnam("admin").gr_gid not in {os.getgid(), *os.getgroups()}
    rehearse(Path.home(), sys.argv[1])
