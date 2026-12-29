import subprocess
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[3]


def test_nightly_batches_have_independent_budgets_and_offline_builds():
    workflow = yaml.safe_load((ROOT / ".github/workflows/browser-nightly.yml").read_text())
    job = workflow["jobs"]["nightly"]
    assert job["strategy"]["fail-fast"] is False
    batches = job["strategy"]["matrix"]["include"]
    assert sorted((row["project"], row["batch"]) for row in batches) == [
        ("desktop", "@mac-desktop"),
        ("mobile", "1/3"),
        ("mobile", "2/3"),
        ("mobile", "3/3"),
        ("mobile", "@solo"),
    ]
    install, build, tests, repeat = job["steps"][-4:]
    assert "npm --prefix apps/web ci" in install["run"]
    for step in (build, tests, repeat):
        assert (
            "sandbox-exec -f tools/ci_preview.sb bash tools/run_ci_preview.sh nightly"
            in step["run"]
        )
    assert "nightly build" in build["run"]
    assert "matrix.project" in tests["run"] and "matrix.batch" in tests["run"]
    assert "inputs.repeat_mobile" in repeat["if"] and "matrix.batch == '@solo'" in repeat["if"]
    assert "nightly mobile repeat" in repeat["run"]


def test_browser_selection_preserves_first_attempt_gate_and_single_worker_groups(tmp_path):
    script = (ROOT / "tools/run_ci_preview.sh").read_text()
    selection = script[script.index("result=0") :]
    runner = tmp_path / "node_modules/.bin/playwright"
    runner.parent.mkdir(parents=True)
    runner.write_text('#!/bin/bash\necho "$@"\nexit 1\n')
    runner.chmod(0o755)

    def commands(*args):
        run = subprocess.run(
            ["/bin/bash", "-euc", selection, "selection", *args],
            cwd=tmp_path,
            text=True,
            capture_output=True,
        )
        assert run.returncode == 1, run.stderr
        lines = run.stdout.splitlines()
        assert all("--retries=1 --fail-on-flaky-tests" in line for line in lines)
        if args[0] == "nightly":
            assert all("--reporter=list" in line for line in lines)
        return [line[line.index("--project=") :] for line in lines]

    assert commands("nightly", "desktop", "@mac-desktop") == [
        "--project=desktop --workers=1 --grep @mac-desktop"
    ]
    assert commands("nightly", "mobile", "@solo") == ["--project=mobile --workers=1 --grep @solo"]
    assert commands("nightly", "mobile", "repeat") == [
        "--project=mobile --workers=1 --repeat-each=10 --grep shows sectors through index errors sectors.spec.ts",
        "--project=mobile --workers=1 --repeat-each=10 --grep phone handoff keeps touch focus assistant-sidebar.spec.ts",
    ]
    for shard in ("1/3", "2/3", "3/3"):
        assert commands("nightly", "mobile", shard) == [
            f"--project=mobile --shard={shard} --workers=2 --grep-invert @solo"
        ]
    assert commands("mobile", "1", "pull_request") == [
        "--project=mobile --shard=1/2 --workers=4 --grep @critical"
    ]
    assert commands("mobile", "2", "push") == [
        "--project=mobile --workers=1 --grep @solo",
        "--project=mobile --shard=2/3 --workers=4 --grep-invert @solo|@mac-mobile",
    ]
