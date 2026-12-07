# Trading Max Admin instructions

This directory contains the standalone operations dashboard, probes, and weekly
reporting package (`trading-max-admin`) deployed independently on the OVH VPS.

## Isolation boundaries

- **Independent lockfile and environment:** `admin/pyproject.toml` and
  `admin/uv.lock` are managed separately from the repository root. Never add
  `admin/` to the root `uv` workspace or install it into the Hub's `.venv`.
- **Independent deployment and release cycle:** `admin/` deploys to the OVH
  VPS and does not track the root `VERSION` file or trigger Hub/Web releases.
- **HTTP contract only:** read Hub data exclusively through the Hub's
  documented HTTP API contract ([`contracts/openapi.json`](../contracts/openapi.json)).
  Never read Hub SQLite databases, runtime directories, or private internal
  state directly.
- **No Hub imports:** never import `trading_max` or `trading_max_api` anywhere
  under `admin/src/`. This boundary is enforced by AST scanning in
  [`admin/tests/test_isolation.py`](tests/test_isolation.py) and by isolated CI
  runs without Hub source code.

## Local checks

```bash
uv lock --check --project admin
uv sync --locked --project admin
uv run --no-sync --project admin ruff check admin
uv run --no-sync --project admin ruff format --check admin
uv run --no-sync --project admin pytest admin/tests
```

Follow the repository-wide rules in [`AGENTS.md`](../AGENTS.md), including zero
code comments and low-entropy synthetic fixtures (`synthetic-secret`).
