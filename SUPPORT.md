# Support

Trading Max is a local-first open-source project. Community support is best effort and does not provide investment, tax, legal, brokerage or uptime advice.

## Before opening an issue

1. Read [local installation](docs/installation/local-installation.md) (and [deploy/local/README.md](deploy/local/README.md) for upgrades/rollback), then run `uv run --package trading-max-backend trading-max doctor` against your state root (add `--check-updates` to compare local `HEAD` with canonical `main` via `git ls-remote`; requires network). `doctor` checks source and configuration only; it does not test provider access or running services.
2. In **Settings → Accounts & data**, check first-sync progress or open **Update history** to find the failed stage. Check the [Hub API](docs/installation/local-installation.md#first-sync-and-local-verification) at `/health` and `/ready`. In the `/ready` JSON, verify that `status` is `ready`, `bootstrapError` is null and `worker.healthy` is true. Preserve the last valid snapshot. Do not delete state or retry repeatedly.
3. Search existing issues and reproduce on a supported platform and the latest release.
4. Never paste `secrets/trading_max.env` (it holds internal Bearer write tokens and, on older hosts, any unmigrated provider credentials); inspect only its path, permissions and needed non-sensitive fields. Redact credentials, tokens, balances, account IDs, private hostnames and personal paths from logs and screenshots.

Include the product version, commit SHA, platform, foreground vs service mode and redacted diagnostics. A dirty checkout or source-update warning is separate from a runtime or provider failure.

Use the GitHub bug or feature issue form. For vulnerabilities, follow [SECURITY.md](SECURITY.md) instead of opening a public issue.

## Supported boundary

Single OS user on macOS with browser or installed web app (PWA), web server, API, worker, external state and Keychain on one computer. Linux desktop support depends on a working Secret Service keyring. Windows, headless Linux, public-internet hosting, multi-user auth and trade execution are outside scope.
