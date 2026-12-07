## Change

User-visible or operational outcome.

## Why

Issue/RFC link and alternatives considered.

## Verification

- [ ] Release scope matches `CONTRIBUTING.md` (`VERSION` advanced once for product changes; unchanged for docs, metadata, CI and tests)
- [ ] All Python, npm, lockfile and OpenAPI version surfaces match `VERSION`
- [ ] Releases (`VERSION` advanced) have a dated `CHANGELOG.md` entry; an approved same-version `hotfix:no-release` change has categorized `Unreleased` notes (ordinary docs, metadata, CI and test changes need neither)
- [ ] Backend tests and Ruff pass where applicable
- [ ] Frontend lint, types, architecture, tests and build pass where applicable
- [ ] OpenAPI and generated frontend API types updated where applicable
- [ ] Migration, backup, privacy and rollback impact considered
- [ ] Documentation updated for changed behaviour
- [ ] No real portfolio data, credentials, logs, screenshots or generated artifacts included

## Compatibility

API, database, configuration, deployment or user-data impact.
