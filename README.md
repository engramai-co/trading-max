<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="apps/web/public/brand/trading-max-lockup-dark.svg">
    <img src="apps/web/public/brand/trading-max-lockup.svg" alt="Trading Max" width="460">
  </picture>
</p>

<p align="center">
  Private, read-only portfolio analytics and investment research workspace for Trading 212 (English and Chinese).
</p>

<p align="center">
  <a href="https://github.com/engramai-co/trading-max/releases/latest"><img alt="Latest release" src="https://img.shields.io/github/v/release/engramai-co/trading-max?style=flat-square&color=1768E5&label=release"></a>
  <a href="LICENSE"><img alt="Apache 2.0 licence" src="https://img.shields.io/github/license/engramai-co/trading-max?style=flat-square&color=17191C"></a>
  <img alt="Read-only broker access" src="https://img.shields.io/badge/broker%20access-read--only-2F7D4C?style=flat-square">
</p>

<p align="center">
  <a href="https://tradingmax.engramai.co"><b>Website</b></a> ·
  <a href="#get-started"><b>Install</b></a> ·
  <a href="docs/README.md"><b>Docs</b></a> ·
  <a href="CHANGELOG.md"><b>Changelog</b></a>
</p>

<p align="center">
  <img src="docs/assets/workspace-overview.png" alt="Trading Max overview with account value, a year of net P&amp;L and daily moves across 12 global markets" width="100%">
</p>

## Features

- **Portfolio & returns.** Net P&L and time-weighted returns separated from deposits and withdrawals across Invest and Stocks ISA (combined or individually), with drawdowns, benchmarks and optional historical CFD cash-proxy records.
- **Markets.** Global and regional indices, an MSCI ACWI contribution map and weighted sector boards for 10 markets with breadth, five-session ranks and portfolio exposure.
- **Look-through.** Direct shares combined with issuer-published ETF holdings to expose underlying companies, countries, GICS sectors and overlap.
- **Research.** Stocks, funds and indices in one workspace: financials, price charts with your trades, technicals, estimates, valuation scenarios, options and a research journal.
- **Decision review.** Buys, sells and same-day round trips compared against subsequent closes, plus attribution, unacted moves and cash or weight drift.
- **Optional MaxAI assistant.** Read-only conversational sidebar and cited readings backed by your own model key or ChatGPT sign-in, hidden until you turn it on in Settings. Analytics and research work without any model key.
- **[Connected AI](docs/installation/local-installation.md#connect-an-ai-agent).** Give an MCP client read-only access to portfolio weights, returns and events from a confirmed local workspace. Check the source of a figure, pause sharing or revoke an agent. This optional connection uses Max Connect and excludes balances and share quantities.

<p align="center">
  <img src="docs/assets/markets-sectors.png" alt="Markets global sectors with index cards, a weighted sector map and Information Technology's intraday move, estimated MSCI World contribution and portfolio exposure" width="49%">
  <img src="docs/assets/holdings-exposure.png" alt="Look-through by company as a composition ring, with AMD's value held directly and via funds" width="49%">
</p>
<p align="center">
  <img src="docs/assets/research-technicals.png" alt="AMD price and technicals: a year of daily candles with your buys marked beneath, and its technical score" width="49%">
  <img src="docs/assets/research-valuation.png" alt="Apple selected in the Research list beside five-year bear, base and bull valuations, the quoted price and cash flow assumptions" width="49%">
</p>

<p align="center"><sub>Screenshots show a hypothetical broker portfolio with dated real market and company data.</sub></p>

## Get started

Run Trading Max from source and open it in a browser or install it as a web app (PWA).

Requirements: Git, Python 3.12, [uv](https://docs.astral.sh/uv/) and Node.js 22 LTS (22.19 or newer).

```bash
git clone https://github.com/engramai-co/trading-max.git
cd trading-max
uv run --package trading-max-backend trading-max onboard --non-interactive --skip-service
deploy/local/start.sh
```

Open <http://127.0.0.1:3413> and connect accounts in **Settings → Accounts & data**, then run the first sync and confirm your broker totals. Running `trading-max onboard` without those flags starts the interactive wizard, which prompts for accounts and (on macOS, default **Yes**) installs and starts per-user login services; in that mode skip `deploy/local/start.sh`, open <http://127.0.0.1:3413> and check any already-queued initial refresh in **Settings → Accounts & data** (`/settings?tab=accounts`). To install as a standalone web app, use Safari **File → Add to Dock** on macOS 14+ or **Share → Add to Home Screen** on iPhone.

For macOS login services, provider setup and first-sync verification, see [local installation](docs/installation/local-installation.md). For in-place release upgrades (`deploy/local/upgrade.sh`), rollback and uninstall, see [deploy/local/README.md](deploy/local/README.md).

## Boundaries

- **Read-only.** No order-placement path exists.
- **Local.** Services bind to `127.0.0.1` by default. Credentials stay in the OS credential manager and never reach the browser; account state stays outside the checkout.
- **Disclosed provenance.** Figures retain basis and source; missing data stays visible rather than fabricated.
- **Monitoring.** Operational diagnostics, freshness and issue tracking live exclusively in the separate admin dashboard (`admin/`), not in the product workspace ([ADR-0146](docs/adr/0146-decouple-operational-status-from-product-ui.md)).

Trading 212 supplies account data. Yahoo-compatible market data, SEC filings, HMRC registers and ETF issuers supply research; Alpaca and EODHD are optional. See [PRIVACY.md](PRIVACY.md) and [data conventions](docs/guides/data-and-metrics.md).

## Documentation

| Topic | Link |
|---|---|
| Install and use as a web app (PWA) | [docs/installation/local-installation.md](docs/installation/local-installation.md) |
| Upgrade, roll back or uninstall | [deploy/local/README.md](deploy/local/README.md) |
| Portfolio, research, ETF coverage and metrics | [Portfolio](docs/guides/portfolio.md) · [Research](docs/guides/research.md) · [ETF coverage](docs/guides/etf-coverage.md) · [Data & metrics](docs/guides/data-and-metrics.md) |
| Architecture, API and operations | [docs/README.md](docs/README.md) |
| Support and contributing | [SUPPORT.md](SUPPORT.md) · [CONTRIBUTING.md](CONTRIBUTING.md) |
| Releases | [CHANGELOG.md](CHANGELOG.md) · [GitHub Releases](https://github.com/engramai-co/trading-max/releases) |

## License

Licensed under the [Apache License 2.0](LICENSE). Independent project, not affiliated with or endorsed by Trading 212, Yahoo, Alpaca, EODHD, Bloomberg/OpenFIGI, index providers, ETF issuers or model providers. Not investment advice. See [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) and [TRADEMARKS.md](TRADEMARKS.md).
