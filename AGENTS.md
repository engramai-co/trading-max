# Trading Max agent instructions

## Onboarding and local installation

Users run Trading Max from source with the supported CLI and `deploy/local`
scripts (including optional macOS per-user login services) and open it in a
browser or as an installed web app (PWA). Follow
[local installation](docs/installation/local-installation.md) and
[deploy/local/README.md](deploy/local/README.md); the older v1.8.0 source/agent
workflow is [archived](docs/archive/onboarding/README.md) (do not activate its
skill).

For archived Tauri desktop release and native QA notes, see
[docs/archive/desktop-tauri.md](docs/archive/desktop-tauri.md).

When maintaining an existing local source installation, inspect checkout
revision, process ownership, ports and the selected external state root before
making changes. Preserve existing state and credentials, reuse an already
queued first refresh, and distinguish `doctor` configuration checks from actual
runtime readiness.

Keep account credentials in the operating-system credential manager and have
users enter them in Settings. Never request secrets in chat, files, command
flags, screenshots or logs. Local services stay on loopback. Background/login
services and new network exposure need explicit task authorization. Existing
session authorization carries forward.

Preserve Trading 212 ingestion and Yahoo-compatible research. Alpaca and model
connections are optional. Accept real local enrollment only after a successful
refresh, JSON readiness reports `ready`, the worker is healthy and the user
confirms broker totals in **Settings → Accounts & data**. Existing-server
clients must not reconfigure the server.

## Design principles

Aim for the finish of the Linear website or Apple Notes: a single clear purpose,
a simple architecture, restrained design and a refined implementation.

Avoid unnecessary secondary labels and descriptions. Let the layout do the explaining.
Remove slogan-style copy, helper text and secondary labels. If a screen needs
them to be understood, redesign the layout until the screen is self-evident.

Every design and technical decision must improve the user experience (UX), the
developer experience (DX) and the agent experience (AX) together, and must not
break any existing feature.

## Development changes

- Keep runtime state, credentials, logs, broker exports, snapshots, generated
  research, and cached logos outside Git.
- Use synthetic fixtures in tests. Keep synthetic credentials low-entropy
  (`synthetic-secret`): CI runs gitleaks over every commit in a pull request,
  and random-looking values such as `synthetic-secret-7f3a` fail it.
- Preserve the typed snapshot boundary and the independent research-lens API.
- Route handlers return plain bodies. Next.js 16.4.5 and later drops a
  handler's own `Content-Encoding` and compresses the response once itself, so
  a handler that also compresses reaches browsers encoded twice.
- After a deployment or a web-framework upgrade, load a data page in a real
  browser or request it with `Accept-Encoding: br, gzip`. Plain HTTP checks
  without that header can pass while browsers receive unreadable compressed
  bytes and show a data error.
- Run the checks documented in `CONTRIBUTING.md` before publishing changes.

### Browser support

Safari and iOS Safari 16.4 and later are supported.
Chrome and Firefox support covers the current and previous major versions.
New code may use Baseline widely available features that
Safari 16.4 supports. Anything newer needs feature detection with a working
fallback or a polyfill through one shared helper, with no new dependency for
a single feature. Check emitted bundles against that floor.

Before editing HTML, CSS or client-side JavaScript, follow the installed Modern
Web Guidance skill's search invocation and retrieve the matching guides.
Apply the Safari 16.4 fallbacks. Reserve `legacy-scan` for a requested
codebase-wide modernization.

### Frontend migration pitfalls

- Keep Preflight in the base layer and authored surface rules below component
  utilities. Use `:where()` for shared defaults whose callers set their own
  styles. When moving a rule, check which declarations win after the move.
- Preserve the low-specificity native-control defaults that account for
  Preflight. Check native date fields, heading sizes and inline icon alignment
  when changing the reset or moving a component.
- Handle reduced motion in each component. Keep the loading feedback that
  signals active work, including the first-sync progress indicator.
- Keep operational monitoring out of the product UI (web, PWA and future iOS).
  Do not add operational diagnostics, pipeline alerts, data as-of timestamps,
  staleness warnings or offline/disconnected indicators to product views;
  operational status lives exclusively in `admin/`
  ([ADR-0146](docs/adr/0146-decouple-operational-status-from-product-ui.md)).
  Keep empty-state retry actions and domain/accounting disclosures (such as
  market close dates and pending cash-flow cutoffs).
- Preserve iOS text sizing and check enlarged text in the home-screen app.
  The full-screen MaxAI conversation follows the visual viewport and covers
  the dock. Verify that the composer stays usable with the keyboard open in
  portrait and landscape.
- Keep help and MaxAI reading drawers clear of both the dock and the keyboard.
- Keep the WebKit scrollbar fallback for Safari 16.4. Keep WebKit and Firefox
  progress pseudo-elements in separate rules so an unrecognised selector
  cannot discard the other engine's rule.
- Capture reference and candidate screenshots close together from the same
  seeded preview. Match the browser, viewport, locale and appearance before
  interpreting pixel differences.

## Scope and review

Review must not grow a change. In December 2026 a diagnostic step (MX-5a)
went from 4,800 to 8,200 lines over two review rounds, mostly defensive code
for a run log the step did not need; a 440-line rewrite replaced it. AUD-3.9
showed the same pattern.

- Size the change to the question it answers. Name the smallest deliverable
  in the task. A diagnostic ships a diagnostic, not infrastructure.
- Calibrate findings to this product: a single-user, self-hosted Hub. Data
  loss, leaks, changed results, added request latency and broken recovery
  block a merge. Edge cases that need several failures at once, or that a
  reload fixes, are follow-ups.
- Answer a finding by narrowing or deleting before adding a guard. Out-of-scope
  findings go to the TODO, not into the change.
- If a review round makes the diff larger rather than smaller, stop, cut the
  scope and restart from `main` with a smaller design.

## Local worktree cleanup

At the end of each task batch and once per working day during longer runs,
review disk use in agent-created Trading Max worktrees. Check running processes,
pending checks and Git status first. Skip active, reserved, locked or dirty trees.
In idle trees, clear only verified, ignored build outputs and dependencies such
as `apps/web/.next`, `apps/web/node_modules` and uv-managed `.venv` directories.
Remove a worktree only after confirming its changes are merged and it contains
no local work or retained data. Use `git worktree remove` without force.
Preserve branches, audit evidence, runtime data, shared caches and system
snapshots. Recheck free space and report what was cleared and what remains.

## Major version changes

Before moving from `N.x.x` to `(N+1).0.0`, tell the owner the current version,
the proposed version and the impact. Wait for explicit approval of that
version number before changing it or publishing. Approval of a breaking
change or a batch of releases does not cover a major bump. Minor and patch
releases need no extra confirmation under this rule.

## Web release pitfalls

- `CI required` includes all four offline `@critical` Playwright shards on PRs.
  Main pushes and manual CI run the full Linux suite for observation.
  Nightly macOS runs mobile and Mac-specific desktop layouts in independent
  jobs with a 50-minute limit each. Run the full suite before release. Use
  `gh workflow run ci.yml --ref <branch> -f e2e_only=true` and
  `gh workflow run browser-nightly.yml --ref <branch> -f layouts_only=true`
  on the same commit for Linux and Mac coverage. Run release E2E on GitHub only.
- Require only `CI required` for PRs. It also gates tagging on main.
  [ADR-0154](docs/adr/0154-ci-required.md) covers scope selection and verification
  of same-tree PR results. Use `ci:full` to request all checks.
- Pushes to `main` on `engramai-co/trading-max` run all required checks in
  `.github/workflows/ci.yml`, tag only on the commit that introduced the
  current `VERSION` (`tools/prepare_release.py`), and publish in the same run
  via `.github/workflows/publish-release.yml`; there is no separate Auto
  release workflow. A rerun at the exact tagged commit whose release is already
  published enters `publish-release.yml` in read-only `verify` mode (zero
  writes; succeeds only when the release remains formally published with all
  three assets intact, failing if withdrawn to draft, turned into a prerelease,
  deleted, or modified), while strict-ancestor follow-up pushes skip quickly.
  `publish-release.yml` serializes distinct versions without cancelling pending
  runs via the repository-level job concurrency group `publish-release`
  (`cancel-in-progress: false`, `queue: max`), re-checks the highest published
  SemVer inside that critical section, disables uv/npm caches and SBOM workflow
  artifact upload, builds `apps/web` (`npm run build`, without tests) for SBOM
  parity, creates or resumes a draft (clearing `starter` placeholders by asset
  ID), uploads and verifies all three assets, and flips `--draft=false` only as
  the final step without overwriting an already-published release.
- If publication fails after checks pass, rerun only the failed jobs on that
  `CI` run with `gh run rerun <run-id> --failed`. For full-validation manual
  recovery of an existing tag on `engramai-co/trading-max`, dispatch the slow
  fallback at the tag ref with
  `gh workflow run release.yml --ref vX.Y.Z -f tag=vX.Y.Z` **only** for tags
  that include the updated `release.yml` (the first product version released
  after the CI-6b PR merges to `main`, and later — never use the slow fallback
  for earlier tags, whose `release.yml` lacks the `main` CI gate, shared
  publish lock, and no-overwrite guard). Check ancestry first using the CI-6b
  merge commit (find it with
  `git log origin/main --first-parent -m --diff-filter=A --format=%H -- .github/workflows/publish-release.yml | tail -n 1`,
  or from the merged CI-6b PR on `main`):
  `git merge-base --is-ancestor <CI-6b merge commit> vX.Y.Z` must exit `0`
  before dispatching (it also requires all required `ci.yml` `push` jobs on
  `main` to have succeeded for that commit before validating and calling
  `publish-release.yml`).
- Dispatch the ops deployment only after the GitHub Release for the version
  tag is published with all three assets; an earlier dispatch fails without
  touching production.
- A new worktree needs `uv sync --frozen --all-packages`.

## Trading 212 balances

- The account summary's `totalValue` leaves out uninvested pie cash
  (`cash.inPies`), which the summary still reports. Count pie cash only when
  the total includes it. Treat `reservedForOrders` as part of the total until
  real data shows otherwise.
- The Settings connection test reads a snapshot without the strict balance
  check, so it can pass while the first sync fails.
- A withdrawal leaves broker cash when it is requested, days before its ledger
  row. Date it by the broker's cash, and until the row arrives book the
  shortfall where the cash fell
  ([ADR-0007](docs/adr/0007-historical-nav-and-cash-flow-replay.md)).
- Rebuilding daily values replays the retained broker rows. Keep that check's
  tolerance equal to the snapshot check's; a stricter replay turns a few pence
  of drift into a failure of every account update.

## Pydantic AI skills

Before changing `hub/api/trading_max_api/agent/` or `tools/assistant_eval_*`,
read the matching sections under `~/.codex/skills/` (`github.com/pydantic/skills`
`06d0f39`). Agents that cannot load Codex skills (for example `agy`) must have
these skill file paths written into their task briefs. `uv.lock` pins
`pydantic-ai-slim==2.80.0` and `pydantic-evals==2.80.0`; check any skill
guidance written for newer SDK versions against `2.80.0` before use.

- `building-pydantic-ai-agents`: `SKILL.md` (`Key Practices`, `Common Gotchas`)
  and `references/`: `AGENTS-CORE.md` (agent), `TOOLS-CORE.md` /
  `TOOLS-ADVANCED.md` (tools, toolsets), `CAPABILITIES-AND-HOOKS.md`
  (capabilities), `ON-DEMAND-CAPABILITIES.md` (on-demand loading),
  `TESTING-AND-DEBUGGING.md` (testing).
- `pydantic-ai-harness` (`references/`): `CONTEXT-MANAGEMENT.md` (compaction)
  and `CONTROL-AND-SAFETY.md` (guardrails) as reference only; we do not depend
  on `pydantic-ai-harness`.
- `pydantic`: `SKILL.md` (`Constraints and field metadata`, `Validators`,
  `Model subclasses, discriminated unions`) for model validation.
- `logfire-evals`: `SKILL.md` (`Step 3`, `Step 4` `Python` and smoke-test
  sections) for `pydantic_evals`; omit Logfire Cloud auth and upload.
- `logfire-instrumentation`: `SKILL.md` (`3. Apply the matching profile` —
  `Other OpenTelemetry languages`, `AI agents and the Agents page` — and
  `4. Preserve behavior and useful identity`) plus `references/coverage-map.md`
  for OpenTelemetry; we export to a self-hosted store, not Logfire Cloud.

## Code comments

- Do not add code comments. Express intent with clear names, types, tests, and
  ADRs under [`docs/adr/`](docs/adr/README.md).
- Every existing comment is a Tautology, Stale, Excuse, or Decision Record:
  delete Tautology and Stale; delete Excuse and file the hack for fixing; move
  Decision Record into an ADR.
- Bare tool directives and file-header licence lines are allowed (shebang, PEP 263
  encoding, `noqa`, `type: ignore`, `pyright:`, `mypy:`, `pragma: no cover`,
  `fmt:`, `isort:`, `ruff:`, `pylint:`, `eslint-disable*`/`eslint-enable`,
  `@ts-expect-error`, `/// <reference`, `prettier-ignore`, `c8`/`istanbul ignore`,
  bundler magic comments, `shellcheck`, and SPDX/licence headers). Trailing
  explanations on directives (such as `# noqa: E501 because ...`,
  `# type: ignore[attr-defined] legacy`, `// eslint-disable-next-line rule -- reason`,
  or `// @ts-expect-error reason`) are counted as comments.
- [`tools/check_comments.py`](tools/check_comments.py) enforces a per-file
  ratchet against [`tools/comment-baseline.json`](tools/comment-baseline.json):
  counts may only go down, new files must have zero, stale baselines fail
  until lowered with `uv run python tools/check_comments.py --update-baseline`
  (which refuses increases and new commented files), and CI also checks the
  baseline directly against the trusted base commit (`tools/comment-baseline.json`
  at the PR target branch head or previous `main` head) via `--base-ref`.
- Use the `/delete-comment` skill
  ([`.agents/skills/delete-comment/SKILL.md`](.agents/skills/delete-comment/SKILL.md))
  to clean up comments one area at a time.

## Repository layout and boundaries

Owner decision Q42 (7 December 2026): keep a single repository for Trading Max;
`trading-max-ops` stays a separate repository.

- **Current:** `hub/backend` and `hub/api` form the Hub, `apps/web` is the web
  client, `contracts/openapi.json` is the API contract, and `admin/` is the
  standalone operations dashboard, probes, and weekly email package.
- **Planned:** `apps/ios` (new iOS code goes here from the start).
- **`admin/` isolation:** independent `pyproject.toml` and `uv.lock`, deployed
  and run separately on the OVH VPS; it may depend only on `contracts/` and must
  never import `trading_max` or Hub internals.
- **Web client boundary:** `apps/web` must not gain new privileged access to the
  Hub and is moving to per-browser device sessions.

## Documentation

- Keep documentation short and true to the code.
- Update the affected docs in the same pull request as the behaviour change.
- Record durable, non-obvious decisions as four-digit ADRs under
  [`docs/adr/`](docs/adr/README.md).
