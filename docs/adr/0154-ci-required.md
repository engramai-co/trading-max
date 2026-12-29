# ADR-0154 · Require one PR check and preserve release timing

Accepted.

Require only `CI required` from GitHub Actions. CI calls the release
contract, including on label changes. The final job always passes every PR
result to alls-green v1.3.0. Only path-excluded jobs may skip. Failure or
cancellation blocks merging.

The `changes` job in [ci.yml](../../.github/workflows/ci.yml) combines matches
across all files. Every PR runs release policy, repository checks, secret
scanning, frontend, admin and dependency audit. Frontend tests also read
Hub and deployment files.

Backend checks and suites run by default. Skip the backend-specific steps,
core, eval, Linux upgrades and backend summary only for changes confined to
`admin/`, `apps/web/` and `docs/`. Backend tests read web package.json,
lib/api-schema.ts, workspace files and architecture, installation and
operations docs, so those paths restore the full backend group.

Deployment, migration, infrastructure and associated tests, root Python
manifest or lock changes and ci.yml select migration and deployment checks.
Main runs all suites with one exception. Both main and PRs reserve the
macOS upgrade for deploy/local, test_local_upgrade.py or ci.yml.
Distribute the same sorted test IDs across four Mac runners and split the
core API suite across the existing core and eval jobs. Every selected shard
must pass. Default manual CI runs every suite. The opt-in `e2e_only` manual
run has its own concurrency group, no release path and no PR gate.

For contracts/openapi.json changes, digest-pinned oasdiff v1.46.0 compares
the PR merge result with its first parent. Clients tolerate new optional
response fields, enum values and anyOf alternatives, so these additions
are informational. Other warnings and errors block merging.
A pull request labelled `api-break-approved` still prints the report but
does not fail. Apply the label only when the owner has recorded the
breaking change as a decision and the pull request body cites it.
