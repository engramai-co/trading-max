# Contributing

Read [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md) before participating. Open an issue before implementing a material feature, provider integration, schema change or deployment change. Small bug fixes and documentation fixes may go directly to a pull request.

## Governance

Trading Max is an Engram-led open-source project led by Yuhan Wang.

- Documentation, tests and backwards-compatible fixes require one maintainer approval.
- User-facing features and material data-model changes require an issue or RFC covering motivation, alternatives, migration, privacy and test impact.
- Breaking API, configuration, database, deployment, governance or licensing changes require an explicit major-version or policy decision.
- Report vulnerabilities privately under [SECURITY.md](SECURITY.md); do not open public issues.

Maintainers review issues and pull requests on a best-effort basis, targeting a first response within 14 days.

## Development setup

Requirements: Python 3.12, `uv`, Node.js 22 LTS (22.19 or newer) and Git.

```bash
git clone https://github.com/engramai-co/trading-max.git
cd trading-max
uv sync --all-packages --group dev --frozen
npm run oauth:install
npm --prefix apps/web ci --ignore-scripts --no-audit --no-fund
uv run pytest hub/api/tests hub/backend/tests
npm --prefix apps/web run build
```

`npm run oauth:install` installs the ChatGPT device-code login helper (`hub/backend/src/trading_max/synthesis/_pi`). Model inference runs in Python via Pydantic AI. `npm run test:llm` tests the login helper.

Use a separate synthetic state root for manual development; never point tests or dev commands at production state.

The API rename and the move into `hub/` are listed in `.git-blame-ignore-revs`. Run `git config blame.ignoreRevsFile .git-blame-ignore-revs` once so `git blame` shows the commits behind each line; `git log --follow` crosses the move.

## Frontend

The web app uses Tailwind CSS v4 and shadcn/ui (`base-luma` in [`apps/web/components.json`](apps/web/components.json)) on `@base-ui/react`, with `lucide-react` icons. Shared primitives live in `apps/web/components/ui`. Add components from `apps/web` with `npm exec -- shadcn add <component>`, preserve local adaptations and note changes in [`apps/web/components/ui/README.md`](apps/web/components/ui/README.md).

Keep Tailwind utilities with components, use shared viewport variants in `app/shadcn-theme.css`, and reserve global CSS for tokens, fonts, root defaults and drawn graphics. Use `rem` for type, the spacing scale for layout and fixed pixels only for hairlines and chart geometry. The architecture check rejects increases in hard-coded pixel spacing and rejects `@mantine`, `@phosphor-icons` and `@radix-ui` imports. Record reviewed spacing decreases/deletions with `npm --prefix apps/web run check:architecture -- --update-px-baseline`.

Follow the browser support floor and Modern Web Guidance workflow in [`AGENTS.md`](AGENTS.md#browser-support).

## Web loading benchmark

Opt-in Chromium benchmark against the standalone build using intercepted synthetic data (no live backend needed):

```bash
npm --prefix apps/web ci --ignore-scripts --no-audit --no-fund
(cd apps/web && npx playwright install chromium)
PORTFOLIO_BACKEND_URL=http://127.0.0.1:9 npm --prefix apps/web run build
(cd apps/web && BENCH_LOADING_LABEL=before npx playwright test --config tests/loading/playwright.config.ts)
```

Defaults: 5 serial samples per page, entry mode (direct navigation vs rail navigation) and CDP network profile (unthrottled and Slow 4G: 150 ms latency, 200,000 B/s down, 93,750 B/s up). Override with `BENCH_LOADING_RUNS=1` for a smoke run or `BENCH_LOADING_DELAY_MS` (default `250` ms synthetic upstream delay). Repeat on the comparison revision with `BENCH_LOADING_LABEL=after` and compare `benchmarks/loading/<label>/results.md` (gitignored; times in ms, p90 by nearest rank).

## Versioning and release scope

Product changes require:

1. advancing `VERSION` by one SemVer increment (`PATCH` fix, `MINOR` feature, `MAJOR` breaking change);
2. aligning Python packages, npm packages/locks, `hub/backend/src/trading_max/__init__.py` `__version__` and `contracts/openapi.json` with `VERSION`;
3. adding a dated `CHANGELOG.md` entry for that version.

Documentation, screenshots, repository metadata, CI tooling, test-only changes and independent `admin/` or `apps/ios/` deliverables keep `VERSION` unchanged (`tools/release_scope.py` classifies non-product paths and treats unknown paths as product changes). Exceptions:

- `hotfix:no-release` label: urgent regression fix keeping version surfaces unchanged, adding categorized notes under `Unreleased`.
- `release:documentation` label: maintainer-selected substantial `README.md` or `docs/` milestone with zero product changes, one `PATCH` increment, aligned version surfaces and dated `CHANGELOG.md` notes (cannot combine with `hotfix:no-release`).

On pushes to `main`, `.github/workflows/ci.yml` runs all required checks (including the security scans and macOS migration/deployment contracts), then prepares the release via `tools/prepare_release.py` (creating the annotated `vMAJOR.MINOR.PATCH` tag from `CHANGELOG.md` when `VERSION` advances) and calls `.github/workflows/publish-release.yml` (source archive, checksum, SBOM, attestation and GitHub Release) in the same workflow run. Do not create release tags by hand. If publication fails after checks pass, recover the same run with `gh run rerun <run-id> --failed` (it resumes publication when the tag already points to that commit without a published GitHub Release). `.github/workflows/release.yml` remains available via `workflow_dispatch` as the slow fallback that re-runs full validation before publishing an existing tag.

## Checks

```bash
uv sync --all-packages --group dev --frozen
npm run oauth:install
npm run test:llm
uv run ruff check hub/backend hub/api tools deploy/macos/*.py deploy/local/install-macos-service.py
uv run ruff format --check hub/backend hub/api tools deploy/macos/*.py deploy/local/install-macos-service.py
uv run pytest hub/api/tests hub/backend/tests
npm --prefix apps/web ci --ignore-scripts --no-audit --no-fund
npm --prefix apps/web run check:api-types
npm --prefix apps/web run check:architecture
npm --prefix apps/web run typecheck
npm --prefix apps/web run lint
npm --prefix apps/web test
npm --prefix apps/web run build -- --analyze
npm --prefix apps/web run check:initial-bundle
uv run python tools/generate_openapi.py --check
uv run python tools/check_repository_hygiene.py
uv run python tools/check_release_readiness.py
uv run python tools/check_documentation.py
uv run python tools/check_comments.py
uv run python tools/check_version_consistency.py
uv run python tools/check_changelog_entry.py --expected "$(tr -d '[:space:]' < VERSION)"
```

Before changing `deploy/local`, run `uv run pytest hub/api/tests/test_local_upgrade.py` on macOS (~12 minutes; CI skips LaunchAgent tests on Linux).

Public release maintainers also run:

```bash
uv run python tools/check_release_readiness.py --public
uv run python tools/check_public_history.py
```

### Admin checks

`admin/` maintains its own `pyproject.toml` and `uv.lock` outside the root workspace:

```bash
uv lock --check --project admin
uv sync --locked --project admin
uv run --no-sync --project admin ruff check admin
uv run --no-sync --project admin ruff format --check admin
uv run --no-sync --project admin pytest admin/tests
```

Frontend dependency audit: `npm --prefix apps/web run audit:dependencies`. It temporarily allows dev-only [GHSA-fc5q-39xc-vjpf](https://github.com/advisories/GHSA-fc5q-39xc-vjpf) (`picomatch`, no patched release) until `2026-12-18T00:00:00Z`; production dependencies and all other high/critical advisories still fail. Lint regression tests also verify the pinned [braces depth-limit patch](https://github.com/micromatch/braces/pull/72).

## Pull requests and hygiene

- Use low-entropy synthetic fixtures only (`synthetic-secret`; CI runs gitleaks). Never commit broker exports, snapshots, watchlists, SQLite files, Keychain exports, logs, real-account screenshots, cached logos or LLM outputs.
- Write concise, imperative commit messages scoped to one outcome (e.g. `fix: preserve bootstrap settings on repeat setup`).
- Note compatibility, migration, privacy and rollback impact in the pull request.
- Contributions are distributed under the [Apache License 2.0](LICENSE).

## Retired Tauri desktop App

The Tauri desktop App (`apps/desktop`) was retired on 5 December 2026 and removed from `main`. Public installers, update feeds and manifests were withdrawn, and the final `1.97.16` tree is archived at tag `archive/tauri-final-2026-12` (see [docs/archive/desktop-tauri.md](docs/archive/desktop-tauri.md)).
