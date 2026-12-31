import re
import tarfile
import tomllib
from pathlib import Path

import pytest
import yaml

from tools.prepare_release import highest_semver_tag, run_git
from tools.release_scope import release_required

ROOT = Path(__file__).resolve().parents[3]


def test_component_tags_do_not_start_hub_releases():
    workflows = ROOT / ".github/workflows"
    ci = yaml.safe_load((workflows / "ci.yml").read_text())
    assert ci[True]["push"] == {"branches": ["main"]}
    assert highest_semver_tag(["ios-v4.0.0", "admin-v5.0.0", "v1.0.0"])[1] == "v1.0.0"
    assert not release_required(["apps/ios/Reader.xcconfig", "admin/pyproject.toml"])
    assert release_required(["apps/ios/HubModels.swift", "contracts/openapi.json"])
    packages = yaml.safe_load((workflows / "component-packages.yml").read_text())
    assert packages[True] == {
        "push": {"tags": ["admin-v*", "ios-v*"]},
        "workflow_dispatch": None,
    }
    assert packages["permissions"] == {"contents": "read"}
    job = packages["jobs"]["package"]
    assert "github.ref == 'refs/heads/main'" in job["if"]
    assert '["admin","ios"]' in job["strategy"]["matrix"]["component"]
    steps = job["steps"]
    actions = [step["uses"] for step in steps if "uses" in step]
    assert all(re.fullmatch(r".+@[a-f0-9]{40}", action) for action in actions)
    assert actions[-1].startswith("actions/upload-artifact@")
    assert steps[-1]["if"] == "github.event_name == 'push'"
    assert (
        steps[-1]["with"]["path"] == "${{ runner.temp }}/trading-max-${{ github.ref_name }}.tar.gz"
    )
    assert steps[0]["with"]["persist-credentials"] is False
    ios = next(step["run"] for step in steps if step.get("if") == "matrix.component == 'ios'")
    unpacked, simulator, device = ios.split("xcodebuild ")
    assert 'cd "$PACKAGE_ROOT/apps/ios"' in unpacked
    assert "'generic/platform=iOS Simulator'" in simulator
    assert "'generic/platform=iOS'" in device and "-configuration Release" in device
    assert all("CODE_SIGNING_ALLOWED=NO build" in build for build in (simulator, device))
    (demo,) = [step for step in steps if "TradingMaxUITests" in step.get("run", "")]
    assert demo["if"] == "github.event_name == 'workflow_dispatch' && matrix.component == 'ios'"
    assert 'cd "$PACKAGE_ROOT/apps/ios"' in demo["run"]
    assert "platform=iOS Simulator,id=" in demo["run"]
    assert "-only-testing:TradingMaxUITests test" in demo["run"]


@pytest.mark.parametrize("component", ["admin", "ios"])
def test_package_only_contains_the_tagged_component(tmp_path, component):
    from tools.package_component import package

    run_git(tmp_path, "init", "-q")
    for name in ("LICENSE", "NOTICE", "admin", "apps/ios"):
        for path in run_git(ROOT, "ls-files", "--", name).stdout.splitlines():
            dest = tmp_path / path
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes((ROOT / path).read_bytes())
    (tmp_path / "VERSION").write_text("9.9.9")
    run_git(tmp_path, "add", ".")
    run_git(
        tmp_path,
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=test@example.test",
        "commit",
        "-qm",
        "Synthetic component sources",
    )
    (tmp_path / "admin/src/private.log").write_text("untracked")
    if component == "admin":
        version = tomllib.loads((tmp_path / "admin/pyproject.toml").read_text())["project"][
            "version"
        ]
        tag = f"admin-v{version}"
        expected = [
            "admin/deploy/activate",
            "admin/src/trading_max_admin/styles.css",
            "admin/uv.lock",
        ]
        prefix = "admin/"
    else:
        version = (
            (tmp_path / "apps/ios/Reader.xcconfig")
            .read_text()
            .splitlines()[0]
            .split("=")[1]
            .strip()
        )
        tag = f"ios-v{version}"
        expected = [
            "apps/ios/HubModels.swift",
            "apps/ios/HubReader.swift",
            "apps/ios/Reader.xcconfig",
            "apps/ios/App/TradingMax.swift",
            "apps/ios/App/UITests/SamplePortfolioTests.swift",
            "apps/ios/TradingMax.xcodeproj/project.pbxproj",
        ]
        prefix = "apps/ios/"
    target = package(tmp_path, tag, tmp_path)
    assert target.name == f"trading-max-{tag}.tar.gz"
    (tmp_path / "apps/ios/Reader.xcconfig").write_text("MARKETING_VERSION = 9.9.9")
    (tmp_path / "admin/pyproject.toml").write_text('[project]\nversion = "9.9.9"')
    preview = tmp_path / "preview"
    preview.mkdir()
    dry_run = package(tmp_path, component, preview, dry_run=True)
    assert dry_run.name == target.name
    assert dry_run.read_bytes() == target.read_bytes()
    with pytest.raises(ValueError):
        package(tmp_path, tag, preview, dry_run=True)
    with tarfile.open(target) as archive:
        names = {m.name.split("/", 1)[1] for m in archive if m.isfile()}
    assert set(expected) <= names
    assert all(name in {"LICENSE", "NOTICE"} or name.startswith(prefix) for name in names)
    assert "admin/src/private.log" not in names
    for bad in (
        component,
        "v1.2.3",
        "ios-v00.1.0",
        "ios-v0.1.0-beta",
        "admin-v1.2.3/evil",
        f"{component}-v0.0.0",
        f"{component}-v9.9.9",
    ):
        with pytest.raises(ValueError):
            package(tmp_path, bad, tmp_path)
