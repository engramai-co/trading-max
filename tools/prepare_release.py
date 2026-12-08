"""Decide whether a main commit requires a release and create its annotated tag."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

try:
    from tools.release_contract import (
        ReleaseContractError,
        extract_release_notes,
        find_changelog_release,
        parse_semver,
        validate_initial_version,
        validate_project_versions,
        validate_version_increment,
    )
except ModuleNotFoundError:
    from release_contract import (
        ReleaseContractError,
        extract_release_notes,
        find_changelog_release,
        parse_semver,
        validate_initial_version,
        validate_project_versions,
        validate_version_increment,
    )

COMMIT_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
SEMVER_TAG_RE = re.compile(r"^v(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")
TAGGER_NAME = "engram-bot"
TAGGER_EMAIL = "engram-bot@users.noreply.github.com"


@dataclass(frozen=True)
class PrepareDecision:
    should_publish: bool
    action: str
    tag: str
    sha: str
    reason: str


@dataclass(frozen=True)
class GitHubReleaseState:
    published_tags: frozenset[str]
    target_state: str


def _git_executable() -> str:
    git = shutil.which("git")
    if git is None:
        raise RuntimeError("git executable is required")
    return git


def _gh_executable() -> str:
    gh = shutil.which("gh")
    if gh is None:
        raise RuntimeError("gh executable is required")
    return gh


def run_git(
    repo_root: Path, *arguments: str, check: bool = True
) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(  # noqa: S603
        [_git_executable(), *arguments],
        cwd=repo_root,
        check=False,
        capture_output=True,
        text=True,
    )
    if check and result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        raise RuntimeError(f"git {' '.join(arguments)} failed: {detail}")
    return result


def is_ancestor(repo_root: Path, ancestor: str, descendant: str) -> bool:
    result = run_git(repo_root, "merge-base", "--is-ancestor", ancestor, descendant, check=False)
    if result.returncode == 0:
        return True
    if result.returncode == 1:
        return False
    detail = (result.stderr or result.stdout).strip()
    raise RuntimeError(f"git merge-base --is-ancestor failed: {detail}")


def resolve_tag_commit(repo_root: Path, tag: str) -> str | None:
    result = run_git(
        repo_root,
        "rev-parse",
        "--verify",
        "--quiet",
        f"refs/tags/{tag}^{{commit}}",
        check=False,
    )
    if result.returncode != 0:
        return None
    resolved = result.stdout.strip()
    return resolved or None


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
    if REPO_RE.fullmatch(repo) is None:
        raise ReleaseContractError(f"invalid GitHub repository identifier: {repo!r}")
    result = subprocess.run(  # noqa: S603
        [
            _gh_executable(),
            "api",
            "--paginate",
            "--slurp",
            f"repos/{repo}/releases?per_page=100",
        ],
        cwd=cwd,
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        raise RuntimeError(f"failed to list GitHub releases for {repo}: {detail}")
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


def inspect_github_release_state(repo: str, tag: str, *, cwd: Path) -> GitHubReleaseState:
    entries = list_releases(repo, cwd=cwd)
    published: set[str] = set()
    matching: list[dict[str, object]] = []
    for entry in entries:
        tag_name = entry.get("tag_name")
        if not isinstance(tag_name, str) or not tag_name:
            continue
        is_draft = bool(entry.get("draft", False))
        is_prerelease = bool(entry.get("prerelease", False))
        if not is_draft and not is_prerelease:
            published.add(tag_name)
        if tag_name == tag:
            matching.append(entry)

    if not matching:
        target_state = "missing"
    elif any(
        not bool(entry.get("draft", False)) and bool(entry.get("prerelease", False))
        for entry in matching
    ):
        target_state = "prerelease_conflict"
    elif len(matching) > 1:
        target_state = "ambiguous_conflict"
    elif bool(matching[0].get("draft", False)):
        target_state = "draft"
    else:
        target_state = "published"
    return GitHubReleaseState(published_tags=frozenset(published), target_state=target_state)


def list_published_release_tags(repo: str, *, cwd: Path) -> set[str]:
    return set(inspect_github_release_state(repo, "", cwd=cwd).published_tags)


def _tag_lines(repo_root: Path, *arguments: str) -> list[str]:
    output = run_git(repo_root, *arguments).stdout
    return [line.strip() for line in output.splitlines() if line.strip()]


def _has_parent_commit(repo_root: Path, commit: str) -> bool:
    result = run_git(repo_root, "rev-parse", "--verify", "--quiet", f"{commit}^", check=False)
    return result.returncode == 0


def _last_version_modifying_commit(repo_root: Path, commit: str) -> str | None:
    result = run_git(
        repo_root,
        "log",
        "-n",
        "1",
        "--first-parent",
        "-m",
        "--format=%H",
        commit,
        "--",
        "VERSION",
    )
    resolved = result.stdout.strip()
    return resolved or None


def _read_commit_file(repo_root: Path, rev: str, relative_path: str) -> str | None:
    result = run_git(repo_root, "show", f"{rev}:{relative_path}", check=False)
    if result.returncode != 0:
        return None
    return result.stdout


def _commit_introduced_version(
    repo_root: Path,
    head_sha: str,
    version: str,
) -> tuple[bool, str | None]:
    last_touch = _last_version_modifying_commit(repo_root, head_sha)
    if last_touch != head_sha:
        return False, last_touch
    if not _has_parent_commit(repo_root, head_sha):
        return True, last_touch
    parent_version = _read_commit_file(repo_root, f"{head_sha}^1", "VERSION")
    if parent_version is None:
        return True, last_touch
    return parent_version.strip() != version, last_touch


def _create_and_push_annotated_tag(
    repo_root: Path,
    *,
    tag: str,
    commit: str,
    notes: str,
) -> None:
    with tempfile.TemporaryDirectory() as directory:
        notes_path = Path(directory) / "release-notes.md"
        notes_path.write_text(notes, encoding="utf-8")
        run_git(
            repo_root,
            "-c",
            f"user.name={TAGGER_NAME}",
            "-c",
            f"user.email={TAGGER_EMAIL}",
            "-c",
            "tag.gpgSign=false",
            "tag",
            "-a",
            tag,
            commit,
            "-F",
            str(notes_path),
        )
    run_git(repo_root, "push", "origin", f"refs/tags/{tag}")


def prepare_release(
    *,
    repo_root: Path,
    repo: str,
    expected_commit: str | None = None,
) -> PrepareDecision:
    run_git(repo_root, "fetch", "--force", "--tags", "origin")
    run_git(repo_root, "fetch", "origin", "main", "--no-tags")

    head_sha = run_git(repo_root, "rev-parse", "HEAD").stdout.strip()
    if expected_commit is not None:
        if COMMIT_SHA_RE.fullmatch(expected_commit) is None:
            raise ReleaseContractError(
                f"commit SHA must be a 40-character lowercase hex value: {expected_commit!r}"
            )
        if head_sha != expected_commit:
            raise ReleaseContractError(
                f"checked out commit {head_sha} does not match expected commit {expected_commit}"
            )
    if not is_ancestor(repo_root, head_sha, "origin/main"):
        raise ReleaseContractError(f"commit {head_sha} is not reachable from origin/main")

    version = (repo_root / "VERSION").read_text(encoding="utf-8").strip()
    version_tuple = parse_semver(version)
    tag = f"v{version}"

    release_state = inspect_github_release_state(repo, tag, cwd=repo_root)
    highest_published = highest_semver_tag(release_state.published_tags)
    all_git_tags = _tag_lines(repo_root, "tag", "-l", "v*")
    highest_git = highest_semver_tag(all_git_tags)

    def _reject_target_release_conflicts() -> None:
        if release_state.target_state == "prerelease_conflict":
            raise ReleaseContractError(
                f"{tag} already exists as a published prerelease; refusing to overwrite or resume"
            )
        if release_state.target_state == "ambiguous_conflict":
            raise ReleaseContractError(
                f"multiple GitHub releases exist for {tag}; refusing to proceed"
            )

    tagged_commit = resolve_tag_commit(repo_root, tag)
    if tagged_commit is not None:
        if tagged_commit == head_sha:
            _reject_target_release_conflicts()
            if release_state.target_state == "published":
                validate_project_versions(version, root=repo_root)
                changelog_text = (repo_root / "CHANGELOG.md").read_text(encoding="utf-8")
                find_changelog_release(changelog_text, version)
                return PrepareDecision(
                    should_publish=True,
                    action="verify",
                    tag=tag,
                    sha=head_sha,
                    reason=(
                        f"{tag} is already tagged and published at {head_sha}; "
                        f"running read-only release verification"
                    ),
                )
            if highest_published is not None and version_tuple <= highest_published[0]:
                raise ReleaseContractError(
                    f"VERSION {version} must be greater than highest published release "
                    f"{highest_published[1]}"
                )
            validate_project_versions(version, root=repo_root)
            changelog_text = (repo_root / "CHANGELOG.md").read_text(encoding="utf-8")
            find_changelog_release(changelog_text, version)
            return PrepareDecision(
                should_publish=True,
                action="resume",
                tag=tag,
                sha=head_sha,
                reason=f"{tag} already tags {head_sha} without a published GitHub release",
            )
        if is_ancestor(repo_root, tagged_commit, head_sha):
            merged_tags = _tag_lines(repo_root, "tag", "--merged", head_sha, "-l", "v*")
            highest_ancestor = highest_semver_tag(merged_tags)
            if highest_ancestor is not None and highest_ancestor[0] > version_tuple:
                raise ReleaseContractError(
                    f"VERSION {version} is older than ancestor release tag {highest_ancestor[1]}"
                )
            return PrepareDecision(
                should_publish=False,
                action="skip",
                tag=tag,
                sha=head_sha,
                reason=f"{tag} already covers version {version} at ancestor {tagged_commit}",
            )
        raise ReleaseContractError(
            f"{tag} points to unrelated commit {tagged_commit} "
            f"(expected {head_sha} or its ancestor)"
        )

    introduced_at_head, version_commit = _commit_introduced_version(repo_root, head_sha, version)
    if not introduced_at_head:
        merged_tags = _tag_lines(repo_root, "tag", "--merged", head_sha, "-l", "v*")
        highest_ancestor = highest_semver_tag(merged_tags)
        if highest_ancestor is not None and highest_ancestor[0] > version_tuple:
            raise ReleaseContractError(
                f"VERSION {version} is older than ancestor release tag {highest_ancestor[1]}"
            )
        introducer_text = version_commit or "an earlier commit"
        return PrepareDecision(
            should_publish=False,
            action="skip",
            tag=tag,
            sha=head_sha,
            reason=(
                f"VERSION {version} was last modified by {introducer_text}, not {head_sha}; "
                f"skipping tag creation so the introducing run or manual release workflow can "
                f"handle {tag}"
            ),
        )

    _reject_target_release_conflicts()
    if highest_published is not None and version_tuple <= highest_published[0]:
        raise ReleaseContractError(
            f"VERSION {version} must be greater than highest published release "
            f"{highest_published[1]}"
        )
    if highest_git is not None and version_tuple <= highest_git[0]:
        raise ReleaseContractError(
            f"VERSION {version} must be greater than highest existing release tag {highest_git[1]}"
        )

    previous: tuple[tuple[int, int, int], str] | None = None
    if _has_parent_commit(repo_root, head_sha):
        parent_tags = _tag_lines(repo_root, "tag", "--merged", f"{head_sha}^", "-l", "v*")
        previous = highest_semver_tag(parent_tags)

    if previous is not None:
        validate_version_increment(previous[1].removeprefix("v"), version)
    else:
        highest_known = highest_published or highest_git
        if highest_published is not None and highest_git is not None:
            highest_known = (
                highest_published if highest_published[0] >= highest_git[0] else highest_git
            )
        if highest_known is not None:
            validate_version_increment(highest_known[1].removeprefix("v"), version)
        else:
            validate_initial_version(version)

    validate_project_versions(version, root=repo_root)
    changelog_text = (repo_root / "CHANGELOG.md").read_text(encoding="utf-8")
    find_changelog_release(changelog_text, version)
    release_notes = extract_release_notes(changelog_text, version)
    _create_and_push_annotated_tag(repo_root, tag=tag, commit=head_sha, notes=release_notes)
    return PrepareDecision(
        should_publish=True,
        action="tag",
        tag=tag,
        sha=head_sha,
        reason=f"created and pushed annotated tag {tag} at {head_sha}",
    )


def _write_github_output(path: Path, decision: PrepareDecision) -> None:
    should_publish = "true" if decision.should_publish else "false"
    with path.open("a", encoding="utf-8") as stream:
        stream.write(f"should_publish={should_publish}\n")
        stream.write(f"action={decision.action}\n")
        stream.write(f"tag={decision.tag}\n")
        stream.write(f"sha={decision.sha}\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--commit")
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", ""))
    parser.add_argument("--github-output", type=Path)
    parser.add_argument("--cwd", type=Path, default=Path.cwd())
    arguments = parser.parse_args(argv)
    try:
        decision = prepare_release(
            repo_root=arguments.cwd.resolve(),
            repo=arguments.repo,
            expected_commit=arguments.commit,
        )
    except (OSError, RuntimeError, ValueError, ReleaseContractError) as error:
        print(f"release preparation failed: {error}")
        return 1
    if arguments.github_output is not None:
        _write_github_output(arguments.github_output, decision)
    print(f"release preparation ({decision.action}): {decision.reason}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
