import json
import re
import subprocess
from pathlib import Path

import yaml

from tools import stage_macos_runtime


def test_arm64_loads_distinguish_library_ids_from_dependencies():
    checker = Path(__file__).resolve().parents[3] / "tools/check_macos_loads.awk"

    def inspect(commands: str):
        return subprocess.run(
            ["/usr/bin/awk", "-v", "file=module.so", "-f", str(checker)],
            input=commands,
            capture_output=True,
            text=True,
            check=False,
        )

    identity = "cmd LC_ID_DYLIB\n  name bazel-out/lib_module.so (offset 24)\n"
    system = "cmd LC_LOAD_DYLIB\n  name /usr/lib/libSystem.B.dylib (offset 24)\n"
    relative = "cmd LC_LOAD_WEAK_DYLIB\n  name @loader_path/lib.dylib (offset 24)\n"
    assert inspect(identity + system + relative).returncode == 0
    for kind in ("LOAD", "LOAD_WEAK", "REEXPORT", "LOAD_UPWARD", "LAZY_LOAD"):
        external = f"cmd LC_{kind}_DYLIB\n  name /opt/local/lib.dylib (offset 24)\n"
        result = inspect(external + system)
        assert result.returncode != 0 and "module.so /opt/local/lib.dylib" in result.stdout
    assert inspect(identity + "cmd LC_LOAD_DYLIB\n").returncode != 0
    assert inspect("").returncode != 0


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
    mac = jobs["macos-isolation"]
    assert mac["runs-on"] == "macos-15" and "needs" not in mac
    assert mac.get("permissions", workflow["permissions"]) == {"contents": "read"}
    assert mac["steps"][0] == jobs["build"]["steps"][0]
    assert [step["uses"].split("@")[0] for step in mac["steps"] if "uses" in step] == [
        "actions/checkout",
        "astral-sh/setup-uv",
    ]
    for job, service, runner in ((isolation, "12001", "12002"), (mac, "_www", "daemon")):
        assert re.findall(r"probe (\w+) (\w+)", job["steps"][-1]["run"]) == [
            (service, "install"),
            (runner, "runner"),
            (service, "switch"),
            (runner, "runner"),
            (service, "rollback"),
            (runner, "runner"),
            (service, "verify"),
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
