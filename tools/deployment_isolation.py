"""Check the default macOS service boundary from each account."""

import argparse
import grp
import os
import pwd
import stat
import sys
from pathlib import Path


def check_path(path: Path, service_uid: int, private: bool, runner: bool) -> None:
    try:
        metadata = path.lstat()
    except PermissionError:
        if runner:
            return
        raise
    if not stat.S_ISDIR(metadata.st_mode) or metadata.st_uid != service_uid:
        raise ValueError("unexpected directory type or owner")
    if runner:
        modes = (os.W_OK, os.R_OK, os.X_OK) if private else (os.W_OK,)
        if any(os.access(path, mode) for mode in modes):
            raise ValueError("runner has access")
    elif not metadata.st_mode & stat.S_IXUSR or metadata.st_mode & (0o077 if private else 0o022):
        raise ValueError("unsafe directory permissions")


def check_state_canary(home: Path, service_uid: int, runner: bool) -> None:
    state = home / "Library/Application Support/Trading Max"
    canary = state / ".deployment-isolation-canary"
    if not runner:
        check_path(state.parent, service_uid, private=False, runner=False)
        check_path(state, service_uid, private=False, runner=False)
        metadata = canary.lstat()
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != service_uid:
            raise ValueError("unexpected canary type or owner")
    try:
        descriptor = os.open(canary, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except PermissionError:
        if runner:
            return
        raise
    os.close(descriptor)
    if runner:
        raise ValueError("runner can open the state canary")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("role", choices=("service", "runner"))
    parser.add_argument("service_user")
    parser.add_argument("--check-canary", action="store_true")
    args = parser.parse_args(argv)
    runner = args.role == "runner"
    stage = "account"
    try:
        service = pwd.getpwnam(args.service_user)
        service_uid = service.pw_uid
        runner_uid = pwd.getpwnam("tm-runner").pw_uid
        expected = runner_uid if runner else service_uid
        if (
            not service_uid
            or not runner_uid
            or service_uid == runner_uid
            or os.getuid() != expected
            or os.geteuid() != expected
            or os.getgid() != os.getegid()
        ):
            raise ValueError("wrong identity")
        if runner:
            stage = "runner groups"
            if {os.getgid(), *os.getgroups()} & {0, grp.getgrnam("admin").gr_gid}:
                raise ValueError("privileged group")
        home = Path(service.pw_dir)
        for stage, private in (
            (".", False),
            ("Services", False),
            ("Services/trading-max", True),
            ("Library", True),
        ):
            check_path(home / stage, service_uid, private, runner)
        if args.check_canary:
            stage = "state canary"
            check_state_canary(home, service_uid, runner)
    except (KeyError, OSError, ValueError) as exc:
        reason = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
        print(f"Preflight failed at {stage} ({reason}).", file=sys.stderr)
        return 1
    if args.check_canary:
        print(f"{args.role} state canary check passed.")
    print(f"{args.role} identity and default directories checked. Live checks still required.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
