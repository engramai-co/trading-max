# ADR-0154 · Require one PR check and preserve release timing

Accepted.

Require only `CI required` from GitHub Actions. On a PR this includes the
release contract and all four offline [critical browser shards](0172-ci-preview.md).
On a main push the same gate precedes tagging. The seven observational
browser shards run independently. Failure, cancellation and unexpected
skips block the gate. A label change starts checks only for
`hotfix:no-release`, `release:documentation`, `api-break-approved` or
`ci:full`. Other labels have a separate concurrency group and check name.

[CI selection](../../tools/ci_scope.py) compares the checkout with the event
base, which must be its first parent. Inspect both sides of renames. Ignore
a coordinated version bump only if the normalized manifests, locks, package
initializer and OpenAPI document are otherwise unchanged. Release policy
still applies. Each tier adds checks to the preceding one.

| Tier | Changes | PR checks |
| --- | --- | --- |
| no-release | Selected Markdown documents | Release contract, repository checks, admin, security scans and critical browser tests |
| fast | Version metadata, styles and brand assets | Frontend |
| regular | Listed UI components or architecture, installation and operations docs | Backend, including core, eval and Linux upgrades |
| full | Any other file, ambiguous diff or `ci:full` | Migration and deployment contracts, API compatibility when applicable |

Money, permissions, migrations, dependencies, deployment and workflow changes
always select full checks. Run the four macOS upgrades for local deployment,
upgrade tests, sharding, GitHub configuration, unrecognized top-level paths
and uncertain baselines. Manual CI and `ci:full` select them too.

Linux runs core API tests and assistant evaluations in pairs of isolated
pytest processes. Linux and macOS run upgrades the same way. For job i of N,
the processes take shards i and i + N out of 2N. The single evaluation step
covers both halves. Either failure fails the job. Before releasing a probe
socket, upgrade tests claim its port by exclusively creating a file in the
pair’s temporary directory. Claims last until both processes finish so the
other process cannot reuse a port during a service restart.

Main preserves all thirteen named jobs for tag recovery. It always reruns
repository and package checks, database compatibility, admin, operations,
secret scanning and dependency audit. Each excluded suite verifies the diff
again in its own checkout. On the full tier, only the three Linux upgrade
shards may use PR evidence, and only for the listed analytics, market data
and presentation changes. The upgrade tests build a private Git history
from the tested tree and a fixed reference tag. Money, API, database and
frontend suites still run on main. Changes to credentials, migrations,
dependencies, deployment, CI or the upgrade tests disable all reuse.

Before any reuse, [verify](../../tools/ci_reuse.py) one merged same-repository
PR for this push. Require its latest `ci.yml` PR run on the exact head to
have passed on attempt one within twelve hours. GitHub records the tested
merge SHA in the local `release-contract.yml` workflow reference. Its parents
must be the previous main tip and PR head, in order. Its tree must equal the
push tree, including the unchanged workflows and locks as tested. Match
the tier, successful gate and individual jobs from that same attempt.

Each reusable frontend, core, eval and Linux upgrade job records its runner
image, architecture and tool versions as a digest in the gate step name.
Upgrade jobs include their reference tag commit. Compare on the main runner
before accepting the result. A different environment reruns that job.
Missing or stale proof selects full checks. Never consume PR artifacts.
Publication always rebuilds and verifies the release assets.

For upgrades, the [pytest runner](../../tools/run_ci_pytest.py) uses CRC32 of
each full node ID, including parameters, to select one of three Linux or
four Mac shards. Use the same seed for both platforms. We replayed test
durations across six Linux and eight Mac processes to reduce the longest
wait in each pair. Keep the seed fixed as cases are added. Core API tests
alternate by sorted ID across the core and eval jobs. Every selected shard must pass. Default manual CI runs every suite.
The opt-in `e2e_only` manual run has its own concurrency group, no release
path and no PR gate.

For contracts/openapi.json changes, digest-pinned oasdiff v1.46.0 compares
the PR merge result with its first parent. Clients tolerate new optional
response fields, enum values and anyOf alternatives, so these additions
are informational. Other warnings and errors block merging.
A pull request labelled `api-break-approved` still prints the report but
does not fail. Apply the label only when the owner has recorded the
breaking change as a decision and the pull request body cites it.
