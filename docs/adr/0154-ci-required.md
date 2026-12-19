# ADR-0154 · Require one PR check and run full CI on main

Accepted.

Require only `CI required` from GitHub Actions on main. The CI workflow
always starts for PRs. It calls the release contract, including on label
changes, so a version-policy failure still blocks merging. The final job
runs even after failure. It passes all PR job results to alls-green v1.3.0,
allowing skips only for groups explicitly excluded by the path filter.
Failures, cancellations and missing filter results cannot authorize skips.

The `changes` job in [ci.yml](../../.github/workflows/ci.yml) owns the
mapping. Combine matches across all changed files. Every PR runs release
policy, path detection, secret and artifact scanning, and the repository
steps in `Backend checks` (hygiene, release readiness, documentation,
design tokens and comment ratchet).

| Changed paths | Additional checks |
| --- | --- |
| Hub, tools, deploy, contracts, root pyproject or uv.lock | Remaining backend checks, core, eval, three Linux upgrade shards and backend summary |
| Web, design, contracts or root package.json | Frontend |
| Admin, contracts or root pyproject | Isolated admin |
| Python manifests and locks, package*.json, web audit and lint-glob scripts, audit_advisories.py | Dependency audit |
| Deploy, backend migrations or infrastructure, installer, local start or macOS tests, root pyproject or uv.lock | Migration and deployment contracts |
| deploy/local or test_local_upgrade.py | macOS upgrade |
| Any workflow | Backend, frontend, admin and audit. CI workflow changes also run both macOS jobs |
| contracts/openapi.json | Compare the PR base with the merge result using digest-pinned oasdiff v1.46.0. Warnings and errors block merging |

Pushes to main and manual CI runs bypass filtering and run all validation
suites including the macOS upgrade. PR policy and compatibility comparisons
need a PR base. Publication retains its direct success checks on main.
Manual release recovery also requires a successful macOS upgrade.
