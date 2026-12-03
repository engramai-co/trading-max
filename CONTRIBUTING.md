# Contributing

Thank you for improving Trading Max. Read
[CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md) before participating.

Open an issue before implementing a material feature, provider integration,
schema change, or deployment change. Small bug fixes and documentation
corrections may go directly to a pull request.

## Governance and maintainership

Trading Max is an Engram-led open-source project. Yuhan Wang is the current
project lead and release owner, with final responsibility for product scope and
releases while the maintainer team is small.

- Documentation, tests, and backwards-compatible fixes may be approved by one
  maintainer.
- User-facing features and material data-model changes require an issue or RFC
  covering motivation, alternatives, migration, privacy, and test impact.
- Breaking API, configuration, database, deployment, governance, or licensing
  changes require an explicit major-version or policy decision.
- Security fixes may be developed privately and disclosed after a patched
  release is available.

Maintainers protect financial correctness, privacy, recoverability, backwards
compatibility, CI, releases, and security response. Issues are triaged and
community pull requests reviewed on a best-effort basis. Consistent
contributors who demonstrate good judgement in these areas may be invited to
maintain the project.

## Development setup

Requirements:

- Python 3.12 and uv;
- Node.js 22 LTS (22.19 or newer) and npm;
- Git.

```bash
git clone https://github.com/engramai-co/trading-max.git
cd trading-max
uv sync --all-packages --group dev --frozen
npm run oauth:install
npm --prefix apps/web ci --ignore-scripts --no-audit --no-fund
uv run pytest services/api/tests backend/tests
npm --prefix apps/web run build
```

`npm run oauth:install` installs the ChatGPT device-code login helper. Model
inference uses the Python environment. `npm run test:llm` tests login;
the Python suite verifies model requests against synthetic Pi baselines.

Use a separate synthetic state root for manual development. Never point tests
or development commands at a production state directory.

## Frontend

The web app uses Tailwind CSS v4 and shadcn/ui on Base UI. Shared primitives
live in `apps/web/components/ui`. The `base-luma` style is configured in
[`apps/web/components.json`](apps/web/components.json). From `apps/web`, run
`npm exec -- shadcn add <component>` with the version pinned in `package.json`.
When updating a component, review the generated diff and preserve local
adaptations. Record what changed in the
[component source README](apps/web/components/ui/README.md).

Keep Tailwind utilities with the component and define shared primitive styles
once. Use the shared viewport variants in `app/shadcn-theme.css`. Keep global
CSS for tokens, fonts, root defaults and drawn graphics. Use rem for type,
the shared spacing scale for layout, and fixed pixels for geometry such as
hairlines and chart marks. The architecture check rejects increases in
hard-coded pixel spacing and rejects Mantine and Phosphor imports. Use Lucide
for icons.

Consult Modern Web Guidance before changing HTML, CSS or client-side JavaScript.
Follow the workflow and browser support floor in
[`AGENTS.md`](AGENTS.md#browser-support).

## Web loading benchmark

From the root of a clean worktree without local `.env` files, build the web app
and run the opt-in Chromium benchmark:

```bash
npm --prefix apps/web ci --ignore-scripts --no-audit --no-fund
(cd apps/web && npx playwright install chromium)
PORTFOLIO_BACKEND_URL=http://127.0.0.1:9 npm --prefix apps/web run build
(cd apps/web && BENCH_LOADING_LABEL=before npx playwright test --config tests/loading/playwright.config.ts)
```

The runner starts and stops the standalone build on a free loopback port.
Playwright intercepts backend and logo requests, and blocks other origins and
writes. It uses only synthetic data; no broker, backend, or production service
is needed. It runs serially, with five samples per page, entry mode, and network
profile by default. Set `BENCH_LOADING_RUNS=1` for a smoke run or
`BENCH_LOADING_DELAY_MS` to change the synthetic upstream delay (default:
250 ms per backend response). Both profiles use Chromium's DevTools Protocol:
unthrottled adds zero latency and has unlimited throughput; Slow 4G adds 150 ms
of latency with 200,000 bytes/s download and 93,750 bytes/s upload (1.6 Mbps
down, 0.75 Mbps up). The fixture delay is separate from browser throttling.

Direct loads use a new browser context and start at navigation. Rail runs use a
new context, load Overview first, then start at the first rail click. The
Overview rail run starts on Holdings because clicking the active link does not
navigate. Look-through and Returns include a follow-up tab click; Money and
Research use the rail's default view, with Research selecting the sole synthetic
ticker. Chromium reports first contentful paint for direct loads. For rail
runs, where document FCP does not reset, the runner samples the first frame with
destination content. It also samples the toolbar with its skeletons or loaded
content, a populated figure with its data time in view, and readiness of all
primary charts in the default view. Pages without primary charts report a dash.

Build the comparison revision and repeat with `BENCH_LOADING_LABEL=after`.
Keep the machine, Chromium version, and settings the same, and compare matching
rows in the two `benchmarks/loading/<label>/results.md` files. The JSON beside
each table includes individual samples, build ID, and settings. Times are in
milliseconds; p90 uses nearest rank, so with five samples it is the slowest
sample. Results are gitignored. The benchmark does not run with the unit or
default Playwright suites.

## Before submitting a change

Changes to the installed product are releasable changes. Before opening or
updating a product pull request:

1. advance `VERSION` by exactly one SemVer increment;
2. align the Python packages, npm packages and locks, backend `__version__`,
   and generated OpenAPI version with `VERSION`;
3. promote the change into a dated `CHANGELOG.md` section for that version.

Use PATCH for compatible fixes and maintenance, MINOR for compatible features,
and MAJOR for breaking API, configuration, database, or deployment changes.
Documentation, screenshots, repository metadata, CI tooling, and test-only
changes keep the current product version and do not create a release. The
release-scope check classifies those paths explicitly and treats unknown paths
as product changes. Dependency and runtime configuration changes remain product
changes and require a version increment.

For an urgent regression in the currently released version, a maintainer may
apply the `hotfix:no-release` label. That narrowly scoped exception must keep
all version surfaces unchanged and add a categorized entry under `Unreleased`.
It does not create another tag or GitHub Release for the existing version;
ordinary pull requests still require exactly one SemVer increment.

A maintainer may explicitly select `release:documentation` for a substantial
README or documentation milestone. This requires actual changes to `README.md`
or `docs/`, no installed-product changes, exactly one PATCH increment, all
version surfaces aligned, dated release notes, and an unused release tag.
The normal CI and Release checks still run. It cannot be combined with
`hotfix:no-release`; ordinary documentation changes continue without a release.

```bash
uv sync --all-packages --group dev --frozen
npm run oauth:install
npm run test:llm
uv run ruff check backend services/api tools deploy/macos/*.py deploy/local/install-macos-service.py
uv run ruff format --check backend services/api tools deploy/macos/*.py deploy/local/install-macos-service.py
uv run pytest services/api/tests backend/tests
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
uv run python tools/check_version_consistency.py
uv run python tools/check_changelog_entry.py --expected "$(tr -d '[:space:]' < VERSION)"
```

Use the spacing scale and record decreases, deletions, and reviewed renames with `npm --prefix apps/web run check:architecture -- --update-px-baseline`.

Public release maintainers additionally run:

```bash
uv run python tools/check_release_readiness.py --public
uv run python tools/check_public_history.py
```

The frontend dependency audit runs `npm --prefix apps/web run audit:dependencies`.
It temporarily accepts [GHSA-fc5q-39xc-vjpf](https://github.com/advisories/GHSA-fc5q-39xc-vjpf)
for `picomatch` used by lint and test tooling. There is no patched release.
The exception applies only when every reported dependency path leads exclusively
to this advisory and every affected installation on those paths is locked as a
development dependency. Production dependencies and other high or critical
advisories still fail the audit. The exception expires at 00:00 UTC on
18 December 2026. Update the dependency and remove the exception as soon as
picomatch publishes a fix. The lint regression tests also exercise the pinned
[braces depth-limit patch](https://github.com/micromatch/braces/pull/72).

Use synthetic fixtures only. Do not add Trading 212 exports, portfolio
snapshots, watchlists, SQLite files, Keychain exports, logs, generated charts,
real-account screenshots, cached company logos, or LLM outputs. Review the
staged path list before every commit.

Commit messages should be concise, imperative, and scoped to one outcome, for
example `fix: preserve bootstrap settings on repeat setup`.

Pull requests should explain compatibility, migration, privacy, backup, and
rollback implications where relevant. Maintainers aim to provide a first
response within 14 days.

By submitting a contribution, you agree that it may be distributed under the
project's [Apache License 2.0](LICENSE). Use GitHub Issues for public technical
discussion and follow [SECURITY.md](SECURITY.md) for private vulnerability
reports.

After protected `main` CI succeeds, the repository automatically creates an
annotated `vMAJOR.MINOR.PATCH` tag from the matching changelog notes and
dispatches the complete Release workflow. That workflow re-runs backend and
frontend validation, builds the source archive, checksum and SBOM, attests the
public source bundle, and publishes the GitHub Release. Do not create release
tags by hand during the normal contribution flow.


## Desktop App changes

The desktop shell is an Apple Silicon macOS App. Public DMGs additionally
pass the [distribution gate](docs/installation/desktop-updates.md#maintainer-distribution-gate);
ordinary local builds do not inherit a published package's signature or acceptance.
[Its build guide](apps/desktop/README.md) owns packaging, native tests and
supervisor acceptance. Use only synthetic local state; an existing-server
connection must not change that service or expose native capabilities remotely.

For desktop changes, also run Python lint/tests for `apps/desktop/scripts` and
`apps/desktop/tests`, Cargo tests, Clippy and formatting checks, and a packaged
runtime check. Match desktop npm, Cargo and Tauri versions to `VERSION` before
building. Runtime binaries and generated payloads remain ignored by Git.
A local preview build is not a signed public desktop release.

The source Release workflow and a web deployment do not publish or update the
desktop package. Before announcing a desktop release, finish the resumable
`apps/desktop/scripts/release_macos.py` workflow on the signing Mac, including
native acceptance and publication of its verified DMG, JSON manifest and signed
XML appcast to the matching existing release. Verify the published update from
an installed App, then update the README and desktop download guides. These
documentation corrections do not need another version bump or web deployment.
