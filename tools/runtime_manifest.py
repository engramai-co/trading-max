"""Build or compare the identity manifest of a staged macOS runtime."""

import argparse
import json
import sys
import tarfile
from pathlib import Path, PurePosixPath

from tools import publish_release
from tools.verify_release_ci import COMMIT_SHA_RE

REPO = "engramai-co/trading-max"
PLATFORM = "macos-arm64"


def require_file(path: Path) -> None:
    if path.is_symlink() or not path.is_file() or not path.stat().st_size:
        raise ValueError(f"Expected a nonempty regular file: {path.name}")


def check_runtime(runtime: Path, tag: str, commit: str) -> None:
    required = {
        "VERSION",
        ".build-info.json",
        ".node-runtime/node",
        ".venv/bin/python",
        "apps/web/.next/standalone/server.js",
    }
    found = set()
    metadata = {}
    with tarfile.open(runtime, "r|gz") as archive:
        for entry in archive:
            name = PurePosixPath(entry.name)
            if name.is_absolute() or ".." in name.parts:
                raise ValueError("Invalid archive path")
            key = str(name)
            if key not in required:
                continue
            if key in found or not entry.isfile() or entry.size <= 0:
                raise ValueError(f"Invalid or duplicate {key}")
            found.add(key)
            if key in {"VERSION", ".build-info.json"}:
                if entry.size > 65536:
                    raise ValueError(f"Oversized {key}")
                with archive.extractfile(entry) as stream:
                    metadata[key] = stream.read().decode()
    if found != required:
        raise ValueError("Missing runtime files: " + ", ".join(sorted(required - found)))
    if metadata["VERSION"].strip() != tag[1:]:
        raise ValueError("Incorrect VERSION")
    stamp = json.loads(metadata[".build-info.json"])
    if not isinstance(stamp, dict) or (stamp.get("version"), stamp.get("git_commit")) != (
        tag[1:],
        commit,
    ):
        raise ValueError("Build stamp does not match the approved version and commit")


def release_evidence(
    tag: str, release: dict
) -> tuple[int, dict[str, publish_release.ReleaseAsset]]:
    publish_release.validate_tag(tag)
    if (
        release.get("html_url") != f"https://github.com/{REPO}/releases/tag/{tag}"
        or release.get("immutable") is not True
        or release.get("draft") is not False
        or release.get("prerelease") is not False
    ):
        raise ValueError("Expected an immutable published release of the requested tag")
    release_id = publish_release._check_release_identity_and_state(
        tag,
        release,
        expected_release_id=None,
        expected_draft=False,
        expected_prerelease=False,
        phase="runtime preflight",
    )
    assets = publish_release._check_expected_asset_names(tag, release)
    for asset in assets.values():
        if (
            not asset.digest
            or not asset.digest.startswith("sha256:")
            or not publish_release.SHA256_HEX_RE.fullmatch(asset.digest[7:])
        ):
            raise ValueError(f"Missing or invalid release digest for {asset.name}")

    return release_id, assets


def candidate_manifest(
    directory: Path, tag: str, commit: str, release: dict, *, expected: bytes | None = None
) -> bytes:
    if not COMMIT_SHA_RE.fullmatch(commit):
        raise ValueError("Expected a full commit SHA")
    release_id, assets = release_evidence(tag, release)
    stem = f"trading-max-{tag}-{PLATFORM}"
    runtime = directory / f"{stem}.tar.gz"
    sbom = directory / f"{stem}.spdx.json"
    require_file(runtime)
    require_file(sbom)
    manifest = {
        "repository": REPO,
        "tag": tag,
        "commit": commit,
        "platform": PLATFORM,
        "releaseId": release_id,
        "sourceAssets": {name: asset.digest for name, asset in assets.items()},
        "runtime": {p.name: f"sha256:{publish_release._sha256_file(p)}" for p in (runtime, sbom)},
    }
    encoded = (json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n").encode()
    if expected is not None and encoded != expected:
        raise ValueError("Runtime manifest mismatch")
    check_runtime(runtime, tag, commit)
    inventory = publish_release._normalize_spdx_document(sbom.read_bytes())
    if not inventory or not inventory["packages"]:
        raise ValueError("Expected an SPDX runtime inventory with packages")
    return encoded


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--tag", required=True)
    parser.add_argument("--commit", required=True)
    parser.add_argument("--release", type=Path, required=True)
    parser.add_argument("--check", type=Path, help="compare with an independent manifest")
    args = parser.parse_args(argv)
    try:
        for path in (args.release, args.check):
            if path is not None:
                require_file(path)
                if path.resolve().is_relative_to(args.directory.resolve()):
                    raise ValueError("Supply release evidence separately from the candidate")
        release = json.loads(args.release.read_bytes())
        if not isinstance(release, dict):
            raise ValueError("Expected a release object")
        expected = args.check.read_bytes() if args.check else None
        manifest = candidate_manifest(
            args.directory, args.tag, args.commit, release, expected=expected
        )
        if expected is None:
            sys.stdout.buffer.write(manifest)
    except (OSError, ValueError, tarfile.TarError, EOFError) as exc:
        parser.exit(1, f"Runtime manifest failed: {exc}\n")


if __name__ == "__main__":
    main()
