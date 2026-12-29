# ADR-0154 · Require one PR check and preserve release timing

Accepted.

Require only `CI required` from GitHub Actions. CI calls the release
contract, including on label changes. The final job always passes every PR
result to alls-green v1.3.0. Only path-excluded jobs may skip. Failure or
cancellation blocks merging.

The `changes` job in [ci.yml](../../.github/workflows/ci.yml) combines matches
across all files. Every PR runs release policy, repository checks, secret
scanning, frontend, admin, dependency audit and all four offline
[`@critical` browser shards](0172-ci-preview.md). Frontend tests also read
Hub and deployment files.

Backend checks and suites run by default. Skip the backend-specific steps,
core, eval, Linux upgrades and backend summary only for changes confined to
`admin/`, `apps/web/` and `docs/`. Restore the backend group for
`admin/pyproject.toml`, `admin/uv.lock`, web `package.json`,
`lib/api-schema.ts`, `workspace/**` and the architecture, installation
and operations docs. The shared [listing price refusal](../../apps/web/tests/fixtures/listing-prices-unavailable.json)
also selects the backend so the Hub and the web price query verify the
same 404 response on a fixture-only PR.

Deployment, migration, infrastructure and associated tests, root Python
manifest or lock changes and ci.yml select migration and deployment checks.
Main runs the backend and operations groups unconditionally. Both main
and PRs reserve the macOS upgrade (60-minute timeout) for `deploy/local/**`,
`hub/api/tests/test_local_upgrade.py` or `.github/workflows/ci.yml`.
For upgrades, the [pytest runner](../../tools/run_ci_pytest.py) uses CRC32 of
each full node ID, including parameters, to select one of three Linux or
four Mac shards. We chose the seed by replaying historical test durations
to reduce the longest shard. Keep it fixed so adding a case leaves others
in place. Core API tests alternate by sorted ID across the core and eval
jobs. Every selected shard must pass. Default manual CI runs every suite.
The opt-in `e2e_only` manual run has its own concurrency group, no release
path and no PR gate.

For contracts/openapi.json changes, digest-pinned oasdiff v1.46.0 compares
the PR merge result with its first parent. Clients tolerate new optional
response fields, enum values and anyOf alternatives, so these additions
are informational. Other warnings and errors block merging.
A pull request labelled `api-break-approved` still prints the report but
does not fail. Apply the label only when the owner has recorded the
breaking change as a decision and the pull request body cites it.
