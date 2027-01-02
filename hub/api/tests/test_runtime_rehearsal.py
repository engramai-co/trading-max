import json
import re
from pathlib import Path

import yaml

from tools import stage_macos_runtime


def test_staging_bundles_the_interpreter_and_installed_packages_only(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    base = tmp_path / "managed"
    prefix = tmp_path / "build"
    for name in (
        "VERSION",
        "LICENSE",
        "NOTICE",
        "node",
        "managed/bin/python3.12",
        "managed/lib/libpython3.12.dylib",
        "managed/lib/python3.12/stdlib.py",
        "managed/lib/python3.12/site-packages/pip.py",
        "build/lib/python3.12/site-packages/trading_max_api/__init__.py",
        "build/pyvenv.cfg",
        "apps/web/.next/standalone/server.js",
        "apps/web/.next/cache/build-only",
    ):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(name)
    interpreter = prefix / "bin/python"
    interpreter.parent.mkdir()
    interpreter.symlink_to(base / "bin/python3.12")
    monkeypatch.setattr(stage_macos_runtime.sys, "executable", str(interpreter))
    monkeypatch.setattr(stage_macos_runtime.sys, "base_prefix", str(base))
    monkeypatch.setattr(stage_macos_runtime.sys, "prefix", str(prefix))
    monkeypatch.setattr(stage_macos_runtime.shutil, "which", lambda _: str(tmp_path / "node"))
    root = tmp_path / "runtime"
    stage_macos_runtime.stage(root, "a" * 40)
    assert not (root / ".venv/bin/python").is_symlink()
    assert (root / ".venv/bin/python").read_text() == "managed/bin/python3.12"
    assert (root / ".venv/lib/python3.12/site-packages/trading_max_api/__init__.py").is_file()
    assert (root / "apps/web/.next/standalone/server.js").is_file()
    assert not (root / ".venv/lib/python3.12/site-packages/pip.py").exists()
    assert not (root / ".venv/pyvenv.cfg").exists()
    assert not (root / "apps/web/.next/cache").exists()
    assert json.loads((root / ".build-info.json").read_text())["git_commit"] == "a" * 40


def test_signing_is_opt_in_and_never_runs_candidate_code():
    path = Path(__file__).resolve().parents[3] / ".github/workflows/runtime-rehearsal.yml"
    workflow = yaml.safe_load(path.read_text())
    assert set(workflow[True]) == {"workflow_dispatch"}
    inputs = workflow[True]["workflow_dispatch"]["inputs"]
    assert set(inputs) == {"attest"} and inputs["attest"]["default"] is False
    jobs = workflow["jobs"]
    for job in jobs.values():
        assert "github.ref == 'refs/heads/main'" in job["if"]
        assert "github.ref_protected" in job["if"]
        assert "github.workflow_sha == github.sha" in job["if"]
    for name in ("build", "relocate"):
        assert jobs[name]["runs-on"] == "macos-15"
        assert set(jobs[name]["permissions"].values()) == {"read"}
    isolation = jobs["isolation"]
    assert isolation["runs-on"] == "ubuntu-24.04"
    assert isolation.get("permissions", workflow["permissions"]) == {"contents": "read"}
    assert "needs" not in isolation
    assert [step["uses"].split("@")[0] for step in isolation["steps"] if "uses" in step] == [
        "actions/checkout"
    ]
    assert re.findall(r"probe (1200[12]) (\w+)", isolation["steps"][-1]["run"]) == [
        ("12001", "install"),
        ("12002", "runner"),
        ("12001", "switch"),
        ("12002", "runner"),
        ("12001", "rollback"),
        ("12002", "runner"),
        ("12001", "verify"),
    ]
    signer = jobs["attest"]
    assert signer["needs"] == "relocate" and jobs["relocate"]["needs"] == "build"
    assert "inputs.attest" in signer["if"]
    assert signer["permissions"] == {
        "contents": "read",
        "attestations": "write",
        "id-token": "write",
    }
    actions = [s["uses"].split("@")[0] for s in signer["steps"] if "uses" in s]
    assert actions == ["actions/attest"]
