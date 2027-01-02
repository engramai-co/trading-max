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
npm --prefix apps/web ci --ignore-scripts --no-audit --no-fund
uv run pytest hub/api/tests hub/backend/tests
npm --prefix apps/web run build
```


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

Documentation, screenshots, repository metadata, CI tooling, test-only changes and independent `admin/` or `apps/ios/` deliverables keep `VERSION` unchanged (`tools/release_scope.py` classifies non-product paths, keeps runtime Next.js route files under `apps/web/app/` and MaxAI `SKILL.md` manuals under `hub/api/trading_max_api/agent/skills/` as product changes, and treats unknown paths as product changes). Exceptions:

- `hotfix:no-release` label: urgent regression fix keeping version surfaces unchanged, adding categorized notes under `Unreleased`.
- `release:documentation` label: maintainer-selected substantial `README.md` or `docs/` milestone with zero product changes, one `PATCH` increment, aligned version surfaces and dated `CHANGELOG.md` notes (cannot combine with `hotfix:no-release`).

The [component workflow](.github/workflows/component-packages.yml) checks
`admin-vX.Y.Z` against the admin project, lock and package versions and
`ios-vX.Y.Z` against [`MARKETING_VERSION`](apps/ios/Reader.xcconfig). A matching
tag push uploads `trading-max-<tag>.tar.gz` as a workflow artifact after checks
pass. This workflow creates no tags, GitHub Releases or deployments.

Run `gh workflow run component-packages.yml --ref main` to check both committed
versions without uploading artifacts. Each tag push runs the same checks for
its component. Admin tests run from the unpacked archive. The iOS job checks
generated models against OpenAPI, tests the reader against a synthetic Hub
and builds the unpacked project unsigned for the simulator and the iOS device
SDK (Release). Only the source archive is uploaded on a matching tag.

`CI required` gates both merging and tagging. [ADR-0154](docs/adr/0154-ci-required.md) lists the checks for each scope. Apply `ci:full` to require all suites. Only that label and the existing release and API policy labels restart PR checks.

On pushes to `main` in `engramai-co/trading-max`, [CI](.github/workflows/ci.yml) verifies eligible PR results against the tested merge tree, base, workflow and runner environment. Missing proof or high-risk changes require full checks. For listed analytics changes, only the independent Linux upgrade shards can use PR results. After the gate passes, CI runs `tools/prepare_release.py` and calls `.github/workflows/publish-release.yml` in the same run.

- **Normal release path:** Only the `main` commit that introduced the current `VERSION` may create and push the annotated `vMAJOR.MINOR.PATCH` tag from `CHANGELOG.md`; follow-up pushes where the tag is a strict ancestor skip quickly, while a rerun at the exact tagged commit enters `.github/workflows/publish-release.yml` in read-only `verify` mode if already published (zero writes; succeeds only when the release remains formally published with all three assets intact, failing if withdrawn to draft, turned into a prerelease, deleted, or modified). `.github/workflows/publish-release.yml` uses the repository-level job concurrency group `publish-release` (`cancel-in-progress: false`, `queue: max`) so multiple versions serialize without cancelling pending runs. With uv/npm caches and SBOM workflow artifact upload disabled, it installs dependencies, runs `apps/web` `npm run build` (without tests) for SBOM parity, builds the source archive, checksum and local SPDX SBOM, exits with zero writes when a published release already matches all three assets, and otherwise (in `publish` mode) re-checks the highest published SemVer inside the concurrency group, creates or resumes a draft (clearing `starter` placeholders by asset ID), uploads and verifies all three assets, and publishes only as the final step. Do not create release tags by hand.
- **Recovering a failed publication:** If checks passed on `main` and publication failed, rerun only the failed jobs on the same `CI` run with `gh run rerun <run-id> --failed`. Reruns never overwrite an already-published release: an intact published release exits cleanly with no writes, a missing/mismatched published release or published prerelease fails, and a draft release resumes uploading (cleaning up any `starter` placeholders by asset ID) and verifying before publishing.
- **Manual slow fallback (post-CI-6b tags only):** To re-run full validation and publish an existing tag on `engramai-co/trading-max`, use `.github/workflows/release.yml` **only** for tags that include the updated `release.yml` (the first product version released after the CI-6b pull request merges to `main`, and later). **Do not** use the slow fallback for earlier tags: GitHub loads `release.yml` from `--ref`, and pre-CI-6b tags run the legacy workflow without the `main` CI gate, shared publish lock, or no-overwrite protection. Before dispatching, locate the CI-6b merge commit on `origin/main` (the commit that added `.github/workflows/publish-release.yml`, or via the merged CI-6b PR on `main`) and verify the tag contains it:

```bash
ci_6b_commit="$(git log origin/main --first-parent -m --diff-filter=A --format=%H -- .github/workflows/publish-release.yml | tail -n 1)"
git merge-base --is-ancestor "$ci_6b_commit" vX.Y.Z
```

Proceed only when `git merge-base --is-ancestor <CI-6b merge commit> vX.Y.Z` exits `0`:

```bash
gh workflow run release.yml --ref vX.Y.Z -f tag=vX.Y.Z
```

`release.yml` only runs on `engramai-co/trading-max` (never forks), requires `github.ref` to match `refs/tags/vX.Y.Z` so build provenance attests the tagged commit, verifies that all required `ci.yml` `push` jobs on `main` already succeeded for that commit, runs full backend and web validation, and then calls `.github/workflows/publish-release.yml` (`mode: publish`) through the same repository-level `publish-release` concurrency queue.

## Checks

```bash
uv sync --all-packages --group dev --frozen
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

CI runs the four macOS upgrade shards when the local installer, upgrade tests, sharding or GitHub configuration changes, when the scope is uncertain, or on a full manual run. Ubuntu covers cross-platform cases.

Run `gh workflow run source-install.yml --ref main` to check the
[source installation](docs/installation/local-installation.md) on three GitHub-hosted
Macs. Each job uses a fresh home and a null keyring. Timing covers checkout, tool
setup, the full non-interactive install, `doctor` and the foreground server's
Settings page and setup JSON. Expect a healthy worker and `not_ready` before the
first snapshot. Verify login services, browser use, provider sign-in, first sync
and broker totals in person on a Mac.

For a release, verify both workflows on the same candidate commit. These runs cover the seven Linux browser shards and both Mac-specific layout groups without repeating backend checks or macOS upgrades. Neither can publish. A failed or flaky test fails its shard.

```bash
gh workflow run ci.yml --ref <branch> -f e2e_only=true
gh workflow run browser-nightly.yml --ref <branch> -f layouts_only=true
```

Run release E2E only on GitHub. See [browser checks](docs/operations/broker-mock-preview.md#browser-checks-in-ci) for shard selection.

Public release maintainers also run:

```bash
uv run python tools/check_release_readiness.py --public
uv run python tools/check_public_history.py
```

The history check covers the commits reachable from the current checkout, which is what a release publishes. Run it with `--all-refs` before changing repository visibility, so every branch on the remote is checked.

### MaxAI integration tests

`hub/api/tests/maxai_it` runs zero-external-network end-to-end integration tests against the real FastAPI app (reusing `create_app`'s production `AssistantDepsFactory` and single-layer `TurnSnapshotCache`), synthetic snapshots (`tools/assistant_eval_fixture.py`), real write auth and consent, real tools, real SQLite persistence, and blank-line-delimited incremental SSE parsing. In CI, it runs as a separately timed step inside the `backend-tests-core` job (`--label "Backend tests (MaxAI integration)"`).

```bash
uv run pytest hub/api/tests/maxai_it -v --durations=0
```

- **Layer 1 (`FunctionModel` scripts):** build scripts with `ScriptedModel` or helpers (`text_reply`, `tool_then_answer`, `parallel_tools_then_answer`, `retry_after_tool_error`) in [`hub/api/tests/maxai_it/scripted_model.py`](hub/api/tests/maxai_it/scripted_model.py) and run them against `MaxAIHarness(..., scripted_model=script)`. Pass a `Gate` (`asyncio.Event` barrier) into a `TextStep` or continuation helper and wait with `stream.next_matching(...)` to confirm segment 1 reaches the live SSE client before segment 2 is generated.
- **Layer 2 (Pydantic AI local HTTP/SSE stub):** queue `StubTextStream`, `StubToolCallsStream`, `StubHttpError`, or `StubDynamicResponse` on `LocalOpenAIStub` in [`hub/api/tests/maxai_it/openai_stub.py`](hub/api/tests/maxai_it/openai_stub.py) and pass `MaxAIHarness(..., local_stub=stub)`. The Hub routes through `trading_max.llm.model.build_model` (`lmstudio` loopback connection) without bypassing Pydantic AI, capturing every outbound HTTP request on `stub.requests`.
- **Zero-external-network guard boundaries:** the autouse `network_guard` fixture in [`hub/api/tests/maxai_it/conftest.py`](hub/api/tests/maxai_it/conftest.py) blocks and records non-loopback Python calls through `socket` (`getaddrinfo`, `gethostbyname`, `gethostbyname_ex`, `gethostbyaddr`, `create_connection`, `socket.connect`, `socket.connect_ex`, `socket.sendto`, `socket.sendmsg`) and `asyncio.BaseEventLoop` (`getaddrinfo`, `create_connection`, `create_datagram_endpoint`), failing the test at teardown even if application code catches the raised `AssertionError`. This in-process guard cannot intercept native C/libcurl sockets (such as `curl_cffi` / `yfinance` live fetches) or external subprocesses; offline isolation for those paths relies on synthetic fixtures and, when OS-level enforcement is desired on Linux, running the suite in a loopback-only network namespace.
- **Strict `xfail` targets and tracked defects:** upcoming Step 1 / Step 2 protocol contracts live in [`hub/api/tests/maxai_it/test_target_protocol_xfail.py`](hub/api/tests/maxai_it/test_target_protocol_xfail.py) (`raises=TargetProtocolGap`), and confirmed production defects live as `@pytest.mark.xfail(strict=True, raises=KnownProductionDefect)` specs (`MX-16` in [`hub/api/tests/maxai_it/test_layer2_pydantic_ai_stub.py`](hub/api/tests/maxai_it/test_layer2_pydantic_ai_stub.py)) until their respective fixes flip them.

### Admin checks

`admin/` maintains its own `pyproject.toml` and `uv.lock` outside the root workspace:

```bash
uv lock --check --project admin
uv sync --locked --project admin
uv run --no-sync --project admin ruff check admin
uv run --no-sync --project admin ruff format --check admin
uv run --no-sync --project admin pytest admin/tests
```

Frontend dependency audit: `npm --prefix apps/web run audit:dependencies`. The daily Security workflow audits the Hub, admin and web locks and opens one issue per advisory. Only exact development paths with a matching advisory, range and unexpired UTC deadline may be exempted. No exceptions are currently active. Lint regression tests also verify the pinned [braces depth-limit patch](https://github.com/micromatch/braces/pull/72).

## Pull requests and hygiene

- Use low-entropy synthetic fixtures only (`synthetic-secret`; CI runs gitleaks). Never commit broker exports, snapshots, watchlists, SQLite files, Keychain exports, logs, real-account screenshots, cached logos or LLM outputs.
- Write concise, imperative commit messages scoped to one outcome (e.g. `fix: preserve bootstrap settings on repeat setup`).
- Note compatibility, migration, privacy and rollback impact in the pull request.
- Contributions are distributed under the [Apache License 2.0](LICENSE).

## Retired Tauri desktop App

The Tauri desktop App (`apps/desktop`) was retired on 5 December 2026 and removed from `main`. Public installers, update feeds and manifests were withdrawn, and the final `1.97.16` tree is archived at tag `archive/tauri-final-2026-12` (see [docs/archive/desktop-tauri.md](docs/archive/desktop-tauri.md)).
