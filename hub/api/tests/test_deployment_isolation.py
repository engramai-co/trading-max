import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from hub.api.tests.deployment_isolation_drill import rehearse
from tools import deployment_isolation as isolation


@pytest.fixture
def home(tmp_path, monkeypatch):
    service = tmp_path / "Service Home"
    for subdir in ("Library", "Services/trading-max"):
        (service / subdir).mkdir(parents=True)
    service.chmod(0o755)
    (service / "Services").chmod(0o755)
    (service / "Library").chmod(0o700)
    (service / "Services/trading-max").chmod(0o700)
    uid = 501
    lstat = Path.lstat

    def synthetic_owner(path):
        return SimpleNamespace(st_mode=lstat(path).st_mode, st_uid=uid)

    monkeypatch.setattr(Path, "lstat", synthetic_owner)
    monkeypatch.setattr(isolation.os, "getuid", lambda: uid)
    monkeypatch.setattr(isolation.os, "geteuid", lambda: uid)
    accounts = {
        "service": SimpleNamespace(pw_uid=uid, pw_dir=str(service)),
        "tm-runner": SimpleNamespace(pw_uid=uid + 1),
    }
    monkeypatch.setattr(isolation.pwd, "getpwnam", accounts.__getitem__)
    monkeypatch.setattr(isolation.grp, "getgrnam", lambda name: SimpleNamespace(gr_gid=80))
    monkeypatch.setattr(isolation.os, "getgroups", lambda: [20])
    monkeypatch.setattr(isolation.os, "getgid", lambda: 20)
    monkeypatch.setattr(isolation.os, "getegid", lambda: 20)
    return service


def test_private_service_layout(home):
    assert isolation.main(["service", "service"]) == 0


@pytest.mark.parametrize(
    ("relative", "mode"), [("Services/trading-max", 0o750), ("Library", 0o755), ("Services", 0o775)]
)
def test_service_rejects_shared_directories(home, capsys, relative, mode):
    (home / relative).chmod(mode)
    assert isolation.main(["service", "service"]) == 1
    assert not capsys.readouterr().out


def test_runner_rejects_service_identity_and_admin_membership(home, monkeypatch):
    assert isolation.main(["runner", "service"]) == 1
    as_runner(monkeypatch)
    monkeypatch.setattr(isolation.os, "getgroups", lambda: [20, 80])
    assert isolation.main(["runner", "service"]) == 1


def as_runner(monkeypatch):
    uid = 502
    monkeypatch.setattr(isolation.os, "getuid", lambda: uid)
    monkeypatch.setattr(isolation.os, "geteuid", lambda: uid)
    monkeypatch.setattr(isolation.os, "access", lambda path, mode: False)


def test_runner_rejects_traversal_or_writable_parent(home, monkeypatch):
    as_runner(monkeypatch)
    assert isolation.main(["runner", "service"]) == 0
    for relative, grant in (
        ("Library", os.R_OK),
        ("Services/trading-max", os.X_OK),
        ("Services", os.W_OK),
    ):
        monkeypatch.setattr(
            isolation.os,
            "access",
            lambda path, mode, r=relative, g=grant: path == home / r and mode == g,
        )
        assert isolation.main(["runner", "service"]) == 1


def test_missing_directory_is_not_proof_of_denial(home, monkeypatch):
    as_runner(monkeypatch)
    (home / "Library").rmdir()
    assert isolation.main(["runner", "service"]) == 1


@pytest.fixture
def canary(home):
    state = home / "Library/Application Support/Trading Max"
    state.mkdir(parents=True)
    state.parent.chmod(0o755)
    state.chmod(0o700)
    return state / ".deployment-isolation-canary"


def test_state_canary_requires_a_readable_service_file_and_denied_runner_open(
    canary, monkeypatch, capsys
):
    service = ["service", "service", "--check-canary"]
    runner = ["runner", "service", "--check-canary"]
    assert isolation.main(service) == 1
    canary.write_text("synthetic state marker")
    assert isolation.main(service) == 0
    assert "state canary" in capsys.readouterr().out
    as_runner(monkeypatch)
    assert isolation.main(runner) == 1
    assert "runner can open" in capsys.readouterr().err
    canary.unlink()
    assert isolation.main(runner) == 1
    canary.touch()

    def denied(path, flags):
        assert path == canary
        assert flags & os.O_NOFOLLOW
        raise PermissionError

    monkeypatch.setattr(isolation.os, "open", denied)
    assert isolation.main(runner) == 0


def test_state_canary_refuses_symlinks(canary):
    canary.symlink_to(canary.parent)
    assert isolation.main(["service", "service", "--check-canary"]) == 1


def test_service_preserves_the_marker_and_pointer_across_cutover(tmp_path, capsys):
    service = tmp_path / "service"
    rehearse(service, "install")
    marker = capsys.readouterr().out.strip()
    assert marker
    with pytest.raises(AssertionError, match="wrong identity"):
        rehearse(service, "runner")
    rehearse(service, "switch")
    assert capsys.readouterr().out.strip() == marker
    root = service / "Services/trading-max"
    app = root / "app"
    previous = root / "releases/previous"
    assert len(list((root / "releases").iterdir())) == 2
    assert app.resolve(strict=True) != previous
    (rollback,) = root.glob(".app-*")
    assert rollback.readlink() == previous
    staged = rollback.lstat()
    rehearse(service, "rollback")
    assert capsys.readouterr().out.strip() == marker
    assert app.readlink() == previous
    assert app.lstat().st_ino == staged.st_ino
    rehearse(service, "verify")
    assert capsys.readouterr().out.strip() == marker
