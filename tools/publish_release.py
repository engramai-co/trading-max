"""Stateful GitHub Release publisher with SemVer guard and asset verification."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

try:
    from tools.release_contract import ReleaseContractError, parse_semver
except ModuleNotFoundError:
    from release_contract import ReleaseContractError, parse_semver

COMMIT_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
SEMVER_TAG_RE = re.compile(r"^v(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")
SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
PUBLISH_LOCK_REF = "refs/locks/publish-release"
PUBLISH_LOCK_API_PATH = "locks/publish-release"
ACTIVE_RUN_STATUSES: tuple[str, ...] = ("in_progress", "queued", "waiting")
ACTIVE_JOB_STATUSES = frozenset({"queued", "in_progress", "waiting", "pending", "requested"})
PUBLISH_JOB_NAME = "Publish source release"
PUBLISH_WORKFLOW_FILENAMES = frozenset({"ci.yml", "release.yml"})


@dataclass(frozen=True)
class ReleaseArtifacts:
    bundle: Path
    checksum: Path
    sbom: Path

    def as_mapping(self) -> dict[str, Path]:
        return {
            self.bundle.name: self.bundle,
            self.checksum.name: self.checksum,
            self.sbom.name: self.sbom,
        }

    def ordered_paths(self) -> tuple[Path, Path, Path]:
        return (self.bundle, self.checksum, self.sbom)


@dataclass(frozen=True)
class ReleaseSnapshot:
    state: str
    target_release: dict[str, object] | None
    highest_published: tuple[tuple[int, int, int], str] | None


@dataclass(frozen=True)
class InspectResult:
    should_publish: bool
    state: str
    reason: str


@dataclass(frozen=True)
class ReleaseAsset:
    asset_id: int | None
    name: str
    state: str | None


@dataclass(frozen=True)
class ActivePublishRun:
    run_id: int
    run_attempt: int
    created_at: str
    head_sha: str
    job_name: str
    job_status: str

    def queue_key(self) -> tuple[str, int]:
        return (self.created_at, self.run_id)


@dataclass(frozen=True)
class LockResult:
    acquired: bool
    lock_ref: str
    holder_sha: str
    reason: str


def _positive_int(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if value > 0 else None


def _gh_executable() -> str:
    gh = shutil.which("gh")
    if gh is None:
        raise RuntimeError("gh executable is required")
    return gh


def _run_gh_raw(cwd: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603
        [_gh_executable(), *arguments],
        cwd=cwd,
        check=False,
        capture_output=True,
        text=True,
    )


def _run_gh(cwd: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    result = _run_gh_raw(cwd, *arguments)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        raise RuntimeError(f"gh {' '.join(arguments)} failed: {detail}")
    return result


def validate_repo(repo: str) -> str:
    if REPO_RE.fullmatch(repo) is None:
        raise ReleaseContractError(f"invalid GitHub repository identifier: {repo!r}")
    return repo


def validate_sha(sha: str) -> str:
    if COMMIT_SHA_RE.fullmatch(sha) is None:
        raise ReleaseContractError(
            f"commit SHA must be a 40-character lowercase hex value: {sha!r}"
        )
    return sha


def validate_tag(tag: str) -> tuple[int, int, int]:
    if SEMVER_TAG_RE.fullmatch(tag) is None:
        raise ReleaseContractError(f"release tag must use vMAJOR.MINOR.PATCH: {tag!r}")
    return parse_semver(tag[1:])


def expected_asset_names(tag: str) -> tuple[str, str, str]:
    validate_tag(tag)
    return (
        f"trading-max-{tag}.tar.gz",
        f"trading-max-{tag}.sha256",
        f"trading-max-{tag}.spdx.json",
    )


def highest_semver_tag(tags: Iterable[str]) -> tuple[tuple[int, int, int], str] | None:
    best: tuple[tuple[int, int, int], str] | None = None
    for tag in tags:
        if SEMVER_TAG_RE.fullmatch(tag) is None:
            continue
        candidate = (parse_semver(tag[1:]), tag)
        if best is None or candidate[0] > best[0]:
            best = candidate
    return best


def list_releases(repo: str, *, cwd: Path) -> list[dict[str, object]]:
    validate_repo(repo)
    result = _run_gh(
        cwd,
        "api",
        "--paginate",
        "--slurp",
        f"repos/{repo}/releases?per_page=100",
    )
    raw = result.stdout.strip()
    if not raw:
        return []
    payload = json.loads(raw)
    entries: list[dict[str, object]] = []
    if isinstance(payload, list):
        for item in payload:
            if isinstance(item, list):
                entries.extend(entry for entry in item if isinstance(entry, dict))
            elif isinstance(item, dict):
                entries.append(item)
    elif isinstance(payload, dict):
        entries.append(payload)
    return entries


def classify_releases(releases: list[dict[str, object]], tag: str) -> ReleaseSnapshot:
    validate_tag(tag)
    published_tags: set[str] = set()
    matching: list[dict[str, object]] = []
    for entry in releases:
        tag_name = entry.get("tag_name")
        if not isinstance(tag_name, str) or not tag_name:
            continue
        is_draft = bool(entry.get("draft", False))
        is_prerelease = bool(entry.get("prerelease", False))
        if not is_draft and not is_prerelease:
            published_tags.add(tag_name)
        if tag_name == tag:
            matching.append(entry)

    highest_published = highest_semver_tag(published_tags)
    if not matching:
        return ReleaseSnapshot(
            state="missing",
            target_release=None,
            highest_published=highest_published,
        )
    if any(
        not bool(entry.get("draft", False)) and bool(entry.get("prerelease", False))
        for entry in matching
    ):
        return ReleaseSnapshot(
            state="prerelease_conflict",
            target_release=matching[0],
            highest_published=highest_published,
        )
    if len(matching) > 1:
        return ReleaseSnapshot(
            state="ambiguous_conflict",
            target_release=matching[0],
            highest_published=highest_published,
        )
    entry = matching[0]
    if bool(entry.get("draft", False)):
        return ReleaseSnapshot(
            state="draft",
            target_release=entry,
            highest_published=highest_published,
        )
    return ReleaseSnapshot(
        state="published",
        target_release=entry,
        highest_published=highest_published,
    )


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _validate_local_artifacts(tag: str, artifacts: ReleaseArtifacts) -> None:
    expected_bundle, expected_checksum, expected_sbom = expected_asset_names(tag)
    checks = (
        (artifacts.bundle, expected_bundle),
        (artifacts.checksum, expected_checksum),
        (artifacts.sbom, expected_sbom),
    )
    for path, expected_name in checks:
        if path.name != expected_name:
            raise ReleaseContractError(
                f"expected artifact filename {expected_name!r}, got {path.name!r}"
            )
        if not path.is_file() or path.stat().st_size == 0:
            raise ReleaseContractError(f"release artifact is missing or empty: {path}")

    checksum_lines = [
        line.strip()
        for line in artifacts.checksum.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    if len(checksum_lines) != 1:
        raise ReleaseContractError(
            f"checksum file must contain exactly one entry: {artifacts.checksum}"
        )
    parts = checksum_lines[0].split()
    if len(parts) < 2 or SHA256_HEX_RE.fullmatch(parts[0]) is None:
        raise ReleaseContractError(f"invalid sha256 checksum line: {checksum_lines[0]!r}")
    checksum_target = parts[-1].lstrip("*")
    if checksum_target != expected_bundle:
        raise ReleaseContractError(
            f"checksum target {checksum_target!r} does not match bundle {expected_bundle!r}"
        )
    actual_bundle_digest = _sha256_file(artifacts.bundle)
    if parts[0] != actual_bundle_digest:
        raise ReleaseContractError(
            f"checksum file digest {parts[0]} does not match bundle digest {actual_bundle_digest}"
        )


def _release_assets(release: dict[str, object]) -> list[ReleaseAsset]:
    raw_assets = release.get("assets")
    if not isinstance(raw_assets, list):
        return []
    assets: list[ReleaseAsset] = []
    for asset in raw_assets:
        if not isinstance(asset, dict):
            continue
        name = asset.get("name")
        if not isinstance(name, str) or not name:
            continue
        asset_id = _positive_int(asset.get("id"))
        raw_state = asset.get("state")
        state = raw_state if isinstance(raw_state, str) and raw_state else None
        assets.append(ReleaseAsset(asset_id=asset_id, name=name, state=state))
    return assets


def _release_asset_names(release: dict[str, object]) -> list[str]:
    return [asset.name for asset in _release_assets(release)]


def _check_expected_asset_names(tag: str, release: dict[str, object]) -> None:
    expected = set(expected_asset_names(tag))
    assets = _release_assets(release)
    actual_list = [asset.name for asset in assets]
    if len(actual_list) != len(set(actual_list)):
        raise ReleaseContractError(f"release {tag} contains duplicate asset names: {actual_list}")
    actual = set(actual_list)
    missing = sorted(expected - actual)
    unexpected = sorted(actual - expected)
    if missing or unexpected:
        details: list[str] = []
        if missing:
            details.append(f"missing assets: {', '.join(missing)}")
        if unexpected:
            details.append(f"unexpected assets: {', '.join(unexpected)}")
        raise ReleaseContractError(f"release {tag} asset set mismatch ({'; '.join(details)})")
    incomplete = sorted(
        f"{asset.name} (state={asset.state})"
        for asset in assets
        if asset.state is not None and asset.state != "uploaded"
    )
    if incomplete:
        raise ReleaseContractError(
            f"release {tag} contains incomplete assets: {', '.join(incomplete)}"
        )


def _delete_release_asset_by_id(repo: str, asset_id: int, *, cwd: Path) -> None:
    _run_gh(
        cwd,
        "api",
        "--method",
        "DELETE",
        f"repos/{repo}/releases/assets/{asset_id}",
    )


def _normalize_spdx_document(raw_bytes: bytes) -> dict[str, object] | None:
    try:
        parsed = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(parsed, dict):
        return None
    if not isinstance(parsed.get("spdxVersion"), str) or not isinstance(
        parsed.get("packages"), list
    ):
        return None
    normalized = dict(parsed)
    if isinstance(normalized.get("documentNamespace"), str) and normalized["documentNamespace"]:
        normalized["documentNamespace"] = "<normalized>"
    creation_info = normalized.get("creationInfo")
    if isinstance(creation_info, dict):
        copied_info = dict(creation_info)
        if isinstance(copied_info.get("created"), str) and copied_info["created"]:
            copied_info["created"] = "<normalized>"
        normalized["creationInfo"] = copied_info
    return normalized


def _artifact_matches(
    asset_name: str,
    local_path: Path,
    remote_path: Path,
    *,
    allow_spdx_metadata_drift: bool,
) -> bool:
    if _sha256_file(local_path) == _sha256_file(remote_path):
        return True
    if allow_spdx_metadata_drift and asset_name.endswith(".spdx.json"):
        local_spdx = _normalize_spdx_document(local_path.read_bytes())
        remote_spdx = _normalize_spdx_document(remote_path.read_bytes())
        return local_spdx is not None and remote_spdx is not None and local_spdx == remote_spdx
    return False


def _download_release_asset(
    repo: str,
    tag: str,
    asset_name: str,
    dest_dir: Path,
    *,
    cwd: Path,
) -> Path:
    _run_gh(
        cwd,
        "release",
        "download",
        tag,
        "--repo",
        repo,
        "--dir",
        str(dest_dir),
        "--pattern",
        asset_name,
    )
    downloaded = dest_dir / asset_name
    if not downloaded.is_file():
        raise RuntimeError(
            f"gh release download did not write expected asset {asset_name!r} for {tag}"
        )
    return downloaded


def _verify_release_assets(
    repo: str,
    tag: str,
    release: dict[str, object],
    artifacts: ReleaseArtifacts,
    *,
    cwd: Path,
    allow_spdx_metadata_drift: bool,
) -> None:
    _check_expected_asset_names(tag, release)
    local_by_name = artifacts.as_mapping()
    with tempfile.TemporaryDirectory() as directory:
        download_root = Path(directory)
        for asset_name, local_path in local_by_name.items():
            remote_path = _download_release_asset(
                repo,
                tag,
                asset_name,
                download_root,
                cwd=cwd,
            )
            if not _artifact_matches(
                asset_name,
                local_path,
                remote_path,
                allow_spdx_metadata_drift=allow_spdx_metadata_drift,
            ):
                raise ReleaseContractError(
                    f"release {tag} asset {asset_name} does not match current build artifact"
                )


def _enforce_monotonic_version(
    tag: str,
    highest_published: tuple[tuple[int, int, int], str] | None,
) -> None:
    version_tuple = validate_tag(tag)
    if highest_published is not None and version_tuple <= highest_published[0]:
        raise ReleaseContractError(
            f"release {tag} must be greater than highest published release {highest_published[1]}"
        )


def _reject_conflict_state(tag: str, snapshot: ReleaseSnapshot) -> None:
    if snapshot.state == "prerelease_conflict":
        raise ReleaseContractError(
            f"release {tag} already exists as a published prerelease; refusing to overwrite"
        )
    if snapshot.state == "ambiguous_conflict":
        raise ReleaseContractError(f"multiple GitHub releases exist for {tag}; refusing to proceed")


def precheck_release(*, repo: str, tag: str, cwd: Path) -> ReleaseSnapshot:
    validate_repo(repo)
    validate_tag(tag)
    releases = list_releases(repo, cwd=cwd)
    snapshot = classify_releases(releases, tag)
    _reject_conflict_state(tag, snapshot)
    if snapshot.state == "published":
        if snapshot.target_release is None:
            raise ReleaseContractError(f"missing release payload for published tag {tag}")
        _check_expected_asset_names(tag, snapshot.target_release)
        return snapshot
    _enforce_monotonic_version(tag, snapshot.highest_published)
    return snapshot


def inspect_release(
    *,
    repo: str,
    tag: str,
    artifacts: ReleaseArtifacts,
    cwd: Path,
) -> InspectResult:
    validate_repo(repo)
    validate_tag(tag)
    _validate_local_artifacts(tag, artifacts)
    releases = list_releases(repo, cwd=cwd)
    snapshot = classify_releases(releases, tag)
    _reject_conflict_state(tag, snapshot)
    if snapshot.state == "published":
        if snapshot.target_release is None:
            raise ReleaseContractError(f"missing release payload for published tag {tag}")
        _verify_release_assets(
            repo,
            tag,
            snapshot.target_release,
            artifacts,
            cwd=cwd,
            allow_spdx_metadata_drift=True,
        )
        return InspectResult(
            should_publish=False,
            state="published",
            reason=f"release {tag} is already published with matching assets; skipping writes",
        )
    _enforce_monotonic_version(tag, snapshot.highest_published)
    return InspectResult(
        should_publish=True,
        state=snapshot.state,
        reason=f"release {tag} is {snapshot.state} and eligible for publication",
    )


def publish_release(
    *,
    repo: str,
    tag: str,
    title: str,
    notes_file: Path,
    artifacts: ReleaseArtifacts,
    cwd: Path,
) -> InspectResult:
    validate_repo(repo)
    validate_tag(tag)
    if not title.strip():
        raise ReleaseContractError("release title must not be empty")
    if not notes_file.is_file() or not notes_file.read_text(encoding="utf-8").strip():
        raise ReleaseContractError(f"release notes file is missing or empty: {notes_file}")
    _validate_local_artifacts(tag, artifacts)

    releases = list_releases(repo, cwd=cwd)
    snapshot = classify_releases(releases, tag)
    _reject_conflict_state(tag, snapshot)

    if snapshot.state == "published":
        if snapshot.target_release is None:
            raise ReleaseContractError(f"missing release payload for published tag {tag}")
        _verify_release_assets(
            repo,
            tag,
            snapshot.target_release,
            artifacts,
            cwd=cwd,
            allow_spdx_metadata_drift=True,
        )
        return InspectResult(
            should_publish=False,
            state="published",
            reason=f"release {tag} is already published with matching assets; skipping writes",
        )

    _enforce_monotonic_version(tag, snapshot.highest_published)

    local_by_name = artifacts.as_mapping()
    assets_to_upload: list[Path]

    if snapshot.state == "missing":
        _run_gh(
            cwd,
            "release",
            "create",
            tag,
            "--repo",
            repo,
            "--verify-tag",
            "--draft",
            "--title",
            title,
            "--notes-file",
            str(notes_file),
        )
        assets_to_upload = list(artifacts.ordered_paths())
    else:
        if snapshot.state != "draft" or snapshot.target_release is None:
            raise ReleaseContractError(f"unexpected release state for {tag}: {snapshot.state}")
        _run_gh(
            cwd,
            "release",
            "edit",
            tag,
            "--repo",
            repo,
            "--draft=true",
            "--prerelease=false",
            "--title",
            title,
            "--notes-file",
            str(notes_file),
        )
        existing_assets = _release_assets(snapshot.target_release)
        verified_existing: set[str] = set()
        with tempfile.TemporaryDirectory() as directory:
            download_root = Path(directory)
            for idx, asset in enumerate(existing_assets):
                local_path = local_by_name.get(asset.name)
                if local_path is None:
                    if asset.state == "starter" and asset.asset_id is not None:
                        _delete_release_asset_by_id(repo, asset.asset_id, cwd=cwd)
                    else:
                        _run_gh(
                            cwd,
                            "release",
                            "delete-asset",
                            tag,
                            asset.name,
                            "--repo",
                            repo,
                            "--yes",
                        )
                    continue
                if asset.state == "starter":
                    if asset.asset_id is None:
                        raise ReleaseContractError(
                            f"draft release {tag} starter asset {asset.name!r} is missing an id"
                        )
                    _delete_release_asset_by_id(repo, asset.asset_id, cwd=cwd)
                    continue
                if asset.state is not None and asset.state != "uploaded":
                    raise ReleaseContractError(
                        f"draft release {tag} asset {asset.name!r} has unexpected state "
                        f"{asset.state!r}"
                    )
                asset_download_dir = download_root / str(idx)
                asset_download_dir.mkdir(parents=True, exist_ok=True)
                remote_path = _download_release_asset(
                    repo,
                    tag,
                    asset.name,
                    asset_download_dir,
                    cwd=cwd,
                )
                if _artifact_matches(
                    asset.name,
                    local_path,
                    remote_path,
                    allow_spdx_metadata_drift=False,
                ):
                    verified_existing.add(asset.name)
                else:
                    verified_existing.discard(asset.name)
                    _run_gh(
                        cwd,
                        "release",
                        "delete-asset",
                        tag,
                        asset.name,
                        "--repo",
                        repo,
                        "--yes",
                    )
        assets_to_upload = [
            path for path in artifacts.ordered_paths() if path.name not in verified_existing
        ]

    if assets_to_upload:
        _run_gh(
            cwd,
            "release",
            "upload",
            tag,
            "--repo",
            repo,
            *(str(path) for path in assets_to_upload),
        )

    releases_after = list_releases(repo, cwd=cwd)
    snapshot_after = classify_releases(releases_after, tag)
    _reject_conflict_state(tag, snapshot_after)
    if snapshot_after.state != "draft" or snapshot_after.target_release is None:
        raise ReleaseContractError(
            f"expected draft release for {tag} before final publication, got {snapshot_after.state}"
        )
    _enforce_monotonic_version(tag, snapshot_after.highest_published)
    _verify_release_assets(
        repo,
        tag,
        snapshot_after.target_release,
        artifacts,
        cwd=cwd,
        allow_spdx_metadata_drift=False,
    )

    _run_gh(
        cwd,
        "release",
        "edit",
        tag,
        "--repo",
        repo,
        "--draft=false",
        "--prerelease=false",
    )
    return InspectResult(
        should_publish=True,
        state="published",
        reason=f"published GitHub release {tag} after uploading and verifying all 3 assets",
    )


def _extract_paginated_items(payload: object, key: str) -> list[dict[str, object]]:
    items: list[dict[str, object]] = []
    pages = payload if isinstance(payload, list) else [payload]
    for page in pages:
        if isinstance(page, dict):
            nested = page.get(key)
            if isinstance(nested, list):
                items.extend(entry for entry in nested if isinstance(entry, dict))
            elif key not in page:
                items.append(page)
        elif isinstance(page, list):
            items.extend(entry for entry in page if isinstance(entry, dict))
    return items


def _gh_api_slurp(cwd: Path, endpoint: str) -> object:
    result = _run_gh(cwd, "api", "--paginate", "--slurp", endpoint)
    raw = result.stdout.strip()
    if not raw:
        return []
    return json.loads(raw)


def _is_publish_workflow_run(run: dict[str, object]) -> bool:
    path = run.get("path")
    if not isinstance(path, str) or not path:
        return False
    workflow_name = path.rsplit("/", maxsplit=1)[-1]
    if workflow_name not in PUBLISH_WORKFLOW_FILENAMES:
        return False
    if workflow_name == "ci.yml":
        return run.get("event") == "push" and run.get("head_branch") == "main"
    return run.get("event") == "workflow_dispatch"


def _is_publish_job_name(name: object) -> bool:
    return isinstance(name, str) and (
        name == PUBLISH_JOB_NAME or name.endswith(f"/ {PUBLISH_JOB_NAME}")
    )


def _fetch_run_created_at(repo: str, run_id: int, *, cwd: Path) -> str:
    result = _run_gh(cwd, "api", f"repos/{repo}/actions/runs/{run_id}")
    raw = result.stdout.strip()
    if not raw:
        raise RuntimeError(f"empty GitHub Actions run payload for run {run_id}")
    payload = json.loads(raw)
    if not isinstance(payload, dict):
        raise RuntimeError(f"unexpected GitHub Actions run payload for run {run_id}")
    created_at = payload.get("created_at")
    if not isinstance(created_at, str) or not created_at:
        raise RuntimeError(f"GitHub Actions run {run_id} is missing created_at")
    return created_at


def _list_other_active_publish_runs(
    repo: str,
    *,
    current_run_id: int,
    cwd: Path,
) -> list[ActivePublishRun]:
    candidate_runs: dict[int, dict[str, object]] = {}
    for status in ACTIVE_RUN_STATUSES:
        endpoint = f"repos/{repo}/actions/runs?status={status}&per_page=100"
        payload = _gh_api_slurp(cwd, endpoint)
        for run in _extract_paginated_items(payload, "workflow_runs"):
            run_id = _positive_int(run.get("id"))
            if run_id is None or run_id == current_run_id:
                continue
            if not _is_publish_workflow_run(run):
                continue
            candidate_runs[run_id] = run

    active: list[ActivePublishRun] = []
    for run_id, run in candidate_runs.items():
        run_attempt = _positive_int(run.get("run_attempt")) or 1
        jobs_endpoint = (
            f"repos/{repo}/actions/runs/{run_id}/attempts/{run_attempt}/jobs?per_page=100"
        )
        jobs_payload = _gh_api_slurp(cwd, jobs_endpoint)
        jobs = _extract_paginated_items(jobs_payload, "jobs")
        matching_job = next(
            (
                job
                for job in jobs
                if _is_publish_job_name(job.get("name"))
                and job.get("status") in ACTIVE_JOB_STATUSES
            ),
            None,
        )
        if matching_job is None:
            continue
        created_at = run.get("created_at")
        head_sha = run.get("head_sha")
        active.append(
            ActivePublishRun(
                run_id=run_id,
                run_attempt=run_attempt,
                created_at=created_at if isinstance(created_at, str) else "",
                head_sha=head_sha if isinstance(head_sha, str) else "",
                job_name=str(matching_job.get("name", "")),
                job_status=str(matching_job.get("status", "")),
            )
        )
    active.sort(key=lambda item: item.queue_key())
    return active


def _is_not_found_error(detail: str) -> bool:
    lowered = detail.lower()
    return "404" in lowered or "not found" in lowered or "reference does not exist" in lowered


def _get_lock_ref_sha(repo: str, *, cwd: Path) -> str | None:
    result = _run_gh_raw(cwd, "api", f"repos/{repo}/git/ref/{PUBLISH_LOCK_API_PATH}")
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        if _is_not_found_error(detail):
            return None
        raise RuntimeError(f"failed to inspect publish lock {PUBLISH_LOCK_REF}: {detail}")
    raw = result.stdout.strip()
    if not raw:
        return None
    payload = json.loads(raw)
    if not isinstance(payload, dict):
        raise RuntimeError(f"unexpected lock ref payload for {PUBLISH_LOCK_REF}")
    ref_object = payload.get("object")
    if not isinstance(ref_object, dict):
        raise RuntimeError(f"missing object payload for {PUBLISH_LOCK_REF}")
    holder_sha = ref_object.get("sha")
    if not isinstance(holder_sha, str) or not holder_sha:
        raise RuntimeError(f"missing holder sha for {PUBLISH_LOCK_REF}")
    return holder_sha


def _try_create_lock_ref(repo: str, sha: str, *, cwd: Path) -> bool:
    result = _run_gh_raw(
        cwd,
        "api",
        "--method",
        "POST",
        f"repos/{repo}/git/refs",
        "-f",
        f"ref={PUBLISH_LOCK_REF}",
        "-f",
        f"sha={sha}",
    )
    if result.returncode == 0:
        return True
    detail = (result.stderr or result.stdout).strip()
    if _get_lock_ref_sha(repo, cwd=cwd) is not None:
        return False
    raise RuntimeError(f"failed to create publish lock {PUBLISH_LOCK_REF}: {detail}")


def _delete_lock_ref_if_holder(repo: str, expected_sha: str, *, cwd: Path) -> bool:
    current_sha = _get_lock_ref_sha(repo, cwd=cwd)
    if current_sha is None or current_sha != expected_sha:
        return False
    result = _run_gh_raw(
        cwd,
        "api",
        "--method",
        "DELETE",
        f"repos/{repo}/git/refs/{PUBLISH_LOCK_API_PATH}",
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        if _is_not_found_error(detail):
            return False
        raise RuntimeError(f"failed to delete publish lock {PUBLISH_LOCK_REF}: {detail}")
    return True


def acquire_publish_lock(
    *,
    repo: str,
    tag: str,
    sha: str,
    run_id: int,
    cwd: Path,
    poll_interval_seconds: float = 5.0,
    timeout_seconds: float = 1800.0,
    stale_confirmations: int = 2,
) -> LockResult:
    validate_repo(repo)
    validate_tag(tag)
    validate_sha(sha)
    if _positive_int(run_id) is None:
        raise ReleaseContractError(f"workflow run id must be a positive integer: {run_id!r}")
    if poll_interval_seconds < 0:
        raise ReleaseContractError("poll_interval_seconds must be non-negative")
    if timeout_seconds < 0:
        raise ReleaseContractError("timeout_seconds must be non-negative")
    if stale_confirmations < 1:
        raise ReleaseContractError("stale_confirmations must be at least 1")

    my_created_at = _fetch_run_created_at(repo, run_id, cwd=cwd)
    my_key = (my_created_at, run_id)
    deadline = time.monotonic() + timeout_seconds
    observed_stale_sha: str | None = None
    stale_count = 0

    while True:
        other_active = _list_other_active_publish_runs(
            repo,
            current_run_id=run_id,
            cwd=cwd,
        )
        ahead = [run for run in other_active if run.queue_key() < my_key]
        if ahead:
            observed_stale_sha = None
            stale_count = 0
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                ahead_ids = ", ".join(str(run.run_id) for run in ahead)
                raise RuntimeError(
                    f"timed out waiting for earlier publish runs before {tag}: {ahead_ids}"
                )
            time.sleep(min(poll_interval_seconds, remaining))
            continue

        if _try_create_lock_ref(repo, sha, cwd=cwd):
            return LockResult(
                acquired=True,
                lock_ref=PUBLISH_LOCK_REF,
                holder_sha=sha,
                reason=f"acquired {PUBLISH_LOCK_REF} for {tag} (run {run_id})",
            )

        holder_sha = _get_lock_ref_sha(repo, cwd=cwd)
        if holder_sha is None:
            observed_stale_sha = None
            stale_count = 0
            continue

        holder_active = any(not run.head_sha or run.head_sha == holder_sha for run in other_active)
        if holder_active:
            observed_stale_sha = None
            stale_count = 0
        else:
            if holder_sha == observed_stale_sha:
                stale_count += 1
            else:
                observed_stale_sha = holder_sha
                stale_count = 1
            if stale_count >= stale_confirmations:
                _delete_lock_ref_if_holder(repo, holder_sha, cwd=cwd)
                observed_stale_sha = None
                stale_count = 0
                continue

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RuntimeError(
                f"timed out waiting for publish lock {PUBLISH_LOCK_REF} held by {holder_sha}"
            )
        time.sleep(min(poll_interval_seconds, remaining))


def release_publish_lock(*, repo: str, sha: str, cwd: Path) -> LockResult:
    validate_repo(repo)
    validate_sha(sha)
    current_sha = _get_lock_ref_sha(repo, cwd=cwd)
    if current_sha is None:
        return LockResult(
            acquired=False,
            lock_ref=PUBLISH_LOCK_REF,
            holder_sha="",
            reason=f"{PUBLISH_LOCK_REF} is already released",
        )
    if current_sha != sha:
        return LockResult(
            acquired=False,
            lock_ref=PUBLISH_LOCK_REF,
            holder_sha=current_sha,
            reason=(f"{PUBLISH_LOCK_REF} is held by {current_sha}, not {sha}; leaving untouched"),
        )
    _delete_lock_ref_if_holder(repo, sha, cwd=cwd)
    return LockResult(
        acquired=False,
        lock_ref=PUBLISH_LOCK_REF,
        holder_sha="",
        reason=f"released {PUBLISH_LOCK_REF} for {sha}",
    )


def _write_github_output(path: Path, result: InspectResult) -> None:
    should_publish = "true" if result.should_publish else "false"
    with path.open("a", encoding="utf-8") as stream:
        stream.write(f"should_publish={should_publish}\n")
        stream.write(f"state={result.state}\n")


def _write_lock_github_output(path: Path, result: LockResult) -> None:
    acquired = "true" if result.acquired else "false"
    with path.open("a", encoding="utf-8") as stream:
        stream.write(f"acquired={acquired}\n")
        stream.write(f"lock_ref={result.lock_ref}\n")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command", required=True)

    precheck_parser = subparsers.add_parser("precheck")
    precheck_parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", ""))
    precheck_parser.add_argument("--tag", required=True)
    precheck_parser.add_argument("--cwd", type=Path, default=Path.cwd())

    inspect_parser = subparsers.add_parser("inspect")
    inspect_parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", ""))
    inspect_parser.add_argument("--tag", required=True)
    inspect_parser.add_argument("--bundle", type=Path, required=True)
    inspect_parser.add_argument("--checksum", type=Path, required=True)
    inspect_parser.add_argument("--sbom", type=Path, required=True)
    inspect_parser.add_argument("--github-output", type=Path)
    inspect_parser.add_argument("--cwd", type=Path, default=Path.cwd())

    acquire_lock_parser = subparsers.add_parser("acquire-lock")
    acquire_lock_parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", ""))
    acquire_lock_parser.add_argument("--tag", required=True)
    acquire_lock_parser.add_argument("--sha", required=True)
    acquire_lock_parser.add_argument("--run-id", type=int, required=True)
    acquire_lock_parser.add_argument(
        "--poll-interval-seconds",
        type=float,
        default=float(os.environ.get("PUBLISH_LOCK_POLL_INTERVAL_SECONDS", "5.0")),
    )
    acquire_lock_parser.add_argument(
        "--timeout-seconds",
        type=float,
        default=float(os.environ.get("PUBLISH_LOCK_TIMEOUT_SECONDS", "1800.0")),
    )
    acquire_lock_parser.add_argument(
        "--stale-confirmations",
        type=int,
        default=int(os.environ.get("PUBLISH_LOCK_STALE_CONFIRMATIONS", "2")),
    )
    acquire_lock_parser.add_argument("--github-output", type=Path)
    acquire_lock_parser.add_argument("--cwd", type=Path, default=Path.cwd())

    release_lock_parser = subparsers.add_parser("release-lock")
    release_lock_parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", ""))
    release_lock_parser.add_argument("--sha", required=True)
    release_lock_parser.add_argument("--cwd", type=Path, default=Path.cwd())

    publish_parser = subparsers.add_parser("publish")
    publish_parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", ""))
    publish_parser.add_argument("--tag", required=True)
    publish_parser.add_argument("--title", required=True)
    publish_parser.add_argument("--notes-file", type=Path, required=True)
    publish_parser.add_argument("--bundle", type=Path, required=True)
    publish_parser.add_argument("--checksum", type=Path, required=True)
    publish_parser.add_argument("--sbom", type=Path, required=True)
    publish_parser.add_argument("--cwd", type=Path, default=Path.cwd())

    return parser


def main(argv: list[str] | None = None) -> int:
    arguments = _build_parser().parse_args(argv)
    cwd = arguments.cwd.resolve()
    try:
        if arguments.command == "precheck":
            snapshot = precheck_release(repo=arguments.repo, tag=arguments.tag, cwd=cwd)
            print(f"release precheck ({snapshot.state}): {arguments.tag} is eligible")
            return 0
        if arguments.command == "acquire-lock":
            lock_result = acquire_publish_lock(
                repo=arguments.repo,
                tag=arguments.tag,
                sha=arguments.sha,
                run_id=arguments.run_id,
                cwd=cwd,
                poll_interval_seconds=arguments.poll_interval_seconds,
                timeout_seconds=arguments.timeout_seconds,
                stale_confirmations=arguments.stale_confirmations,
            )
            if arguments.github_output is not None:
                _write_lock_github_output(arguments.github_output, lock_result)
            print(f"release lock: {lock_result.reason}")
            return 0
        if arguments.command == "release-lock":
            lock_result = release_publish_lock(
                repo=arguments.repo,
                sha=arguments.sha,
                cwd=cwd,
            )
            print(f"release lock: {lock_result.reason}")
            return 0
        artifacts = ReleaseArtifacts(
            bundle=arguments.bundle.resolve(),
            checksum=arguments.checksum.resolve(),
            sbom=arguments.sbom.resolve(),
        )
        if arguments.command == "inspect":
            result = inspect_release(
                repo=arguments.repo,
                tag=arguments.tag,
                artifacts=artifacts,
                cwd=cwd,
            )
            if arguments.github_output is not None:
                _write_github_output(arguments.github_output, result)
            print(f"release inspect ({result.state}): {result.reason}")
            return 0
        result = publish_release(
            repo=arguments.repo,
            tag=arguments.tag,
            title=arguments.title,
            notes_file=arguments.notes_file.resolve(),
            artifacts=artifacts,
            cwd=cwd,
        )
        print(f"release publish ({result.state}): {result.reason}")
        return 0
    except (OSError, RuntimeError, ValueError, ReleaseContractError) as error:
        print(f"release publication failed: {error}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
