# Third-party software, APIs, and data sources

This file records the external software and services that Trading Max can use.
It is an attribution and provenance map, not a grant of rights to third-party
data. The [Apache License 2.0](LICENSE) covers Trading Max source code only.

Trading Max does not vendor provider SDK source, broker exports, portfolio
snapshots, market-data responses, model output, issuer documents, or cached
company logos. Python and npm packages are installed from the lockfiles and an
SPDX SBOM is generated for every release.

## Runtime services and data sources

| Source | How Trading Max uses it | Boundary and attribution |
|---|---|---|
| [Trading 212 Public API](https://docs.trading212.com/api) | Read-only Invest and Stocks ISA account summary, positions, transactions, dividends, orders history, and user-requested exports | The user creates their own key and must select read-only permissions. Trading Max independently implements an allowlisted HTTP adapter and never calls order-placement endpoints. Use is subject to the [Trading 212 API Terms](https://www.trading212.com/legal-documentation/API-Terms_EN.pdf). Trading Max is not affiliated with or endorsed by Trading 212. |
| [yfinance](https://github.com/ranaroussi/yfinance) | Python interface for Yahoo Finance-compatible prices, FX, security profiles, financials, estimates, options, calendars, and intraday sector-board prices | `yfinance` is an Apache-2.0 dependency and is not affiliated with Yahoo. Its own documentation says downloaded Yahoo Finance data is intended for personal use and directs users to Yahoo's terms. Trading Max does not redistribute downloaded data. |
| [Alpaca Market Data](https://docs.alpaca.markets/us/docs/about-market-data-api) | Optional IEX quotes and SIP closes for US market views; historical SIP and BOATS bars for account value reconstruction | Disabled by default; uses user-supplied credentials and only read-only market-data GET endpoints. Basic access provides real-time IEX and delayed SIP history. Cached responses stay outside Git and are not redistributed. Trading Max is not affiliated with Alpaca. |
| [EODHD](https://eodhd.com/) | Optional daily index history for TOPIX, Hang Seng TECH, CSI 300 and KOSPI 200 | Disabled by default; uses a user-supplied API key with a 20-request UTC daily cap. Cached responses stay outside Git and are not redistributed. Trading Max is not affiliated with EODHD. |
| [OpenFIGI](https://www.openfigi.com/api/documentation) | Optional identifier mapping and security identity resolution | The API is free and public with lower unauthenticated rate limits. FIGI identifiers are dedicated to the public domain under the [OpenFIGI Terms](https://www.openfigi.com/docs/terms-of-service). OpenFIGI and Bloomberg marks are used only for identification; no endorsement is implied. |
| [SEC EDGAR developer resources](https://www.sec.gov/about/developer-resources) | U.S. issuer name/ticker reference and public filing provenance | Trading Max uses public SEC endpoints with bounded requests and an identifying User-Agent. SEC responses are cached locally and are not committed to source. |
| [iShares](https://www.ishares.com/uk/individual/en/products/340748), [Vanguard](https://www.vanguard.co.uk/uk-fund-directory/product/etf/equity/9679/ftse-all-world-ucits-etf-usd-accumulating), [Invesco](https://www.invesco.com/uk/en/financial-products/etfs/), [HSBC Asset Management](https://www.assetmanagement.hsbc.co.uk/en/individual-investor/funds/ie000kcs7j59), [VanEck](https://www.vaneck.com/), [State Street SPDR](https://www.ssga.com/), [Amundi](https://www.amundietf.com/), [J.P. Morgan Asset Management](https://am.jpmorgan.com/), and [Xtrackers (DWS)](https://etf.dws.com/) | Published ETF holdings, country, and sector look-through for supported funds; iShares index-fund holdings also supply the Sectors constituents and weights | The adapters retrieve issuer-published files or responses for the local user's analysis. Provider documents and downloaded holdings are not included in source distributions. Issuer names and marks remain their owners' property. |
| [HMRC approved offshore reporting funds](https://www.gov.uk/government/publications/approved-offshore-reporting-funds) | Matches ISINs against the GOV.UK ODS register to identify when UK reporting fund status began and ended. | Contains public sector information licensed under the [Open Government Licence v3.0](https://www.nationalarchives.gov.uk/doc/open-government-licence/version/3/). |
| Hosted: [OpenAI](https://openai.com/), [Anthropic](https://www.anthropic.com/), [Google](https://ai.google.dev/), assistant-only [OpenRouter](https://openrouter.ai/) (plus legacy [OpenCode](https://opencode.ai/) and [DeepSeek](https://api-docs.deepseek.com/) compatibility). Local loopback (assistant-only): Ollama, LM Studio | Optional, user-configured assistant and synthesis of bounded portfolio or research context | Disabled unless the local user configures a route (and, for hosted providers, supplies a credential or sign-in; local loopback servers work with or without an API key). Hosted provider handling, retention, and training policies apply to context sent by that user. |
| [Max Connect](https://connect.tradingmax.engramai.co/) | Optional gateway for user-authorised MCP agents, hosted on Cloudflare | [Connected AI](PRIVACY.md#connected-ai) describes the data shared, retention and controls. Each authorised agent's own terms also apply. |
| [Exa](https://exa.ai/) | Optional last-resort public-web entity resolution through a configured model/tool route | Queries are sent only when local, OpenFIGI, and SEC resolution fail. Returned URLs are evidence, not security-identity truth. |
| Parqet logo assets and Google favicon service | Best-effort company marks in the interface | Requests are proxied and bounded by the local server; cached files remain outside Git. Logos are decorative and never block financial data. Standalone cached logo assets are not redistributed; documentation screenshots may show company marks in their product context. |

## Direct open-source dependencies

The complete transitive inventory is the release SBOM. Principal direct
dependencies include:

| Package family | Licence |
|---|---|
| FastAPI, Keyring, TanStack Query, Next.js, React | MIT |
| httpx, Uvicorn | BSD-3-Clause |
| Lucide | ISC, with Feather-derived icons under MIT |
| yfinance, Apache ECharts, [Max Connector](https://github.com/engramai-co/max-connector) | Apache-2.0 |
| NumPy, pandas, Pydantic, pypdf, xlrd and their transitive dependencies | See the exact version metadata and release SBOM |

Their licences apply to those packages, not to broker or market data obtained
through them.

## Adapted open-source UI components

| Source | Upstream revision and licence | Local scope and modifications |
|---|---|---|
| [Vercel AI Elements](https://github.com/vercel/ai-elements) | Commit [`6a8870c5b99e77bcf812ffe0bba6c3fba8fbdb12`](https://github.com/vercel/ai-elements/tree/6a8870c5b99e77bcf812ffe0bba6c3fba8fbdb12); [Apache License 2.0](https://github.com/vercel/ai-elements/blob/6a8870c5b99e77bcf812ffe0bba6c3fba8fbdb12/LICENSE), Copyright 2023 Vercel, Inc. | [`apps/web/components/ai-elements/`](apps/web/components/ai-elements/) (`loader.tsx`, `shimmer.tsx`, `chain-of-thought.tsx`) adapts only `Loader`, `Shimmer`, and `ChainOfThoughtStep`. Unused collapsible wrappers, Radix UI dependencies, and `motion` were removed; components were rewritten locally on `lucide-react`, `base-luma` tokens, and compositor-only CSS transforms in [`apps/web/app/shadcn-theme.css`](apps/web/app/shadcn-theme.css) with `prefers-reduced-motion` and `forced-colors` fallbacks. |

## Reference metadata

The repository includes small, reviewable interoperability datasets under
`hub/backend/src/trading_max/reference/data`. They contain identifier mappings,
historical listing facts, and taxonomy node metadata—not user holdings,
provider downloads, or licensed issuer-level GICS assignments. Each dataset
records provenance and a scope notice in the file itself.

## Trademarks and non-affiliation

Trading 212, Yahoo, Bloomberg, OpenFIGI, GICS, all issuer names, company names,
fund names, and provider names are trademarks or service marks of their
respective owners. Naming an integration describes compatibility only. See
[TRADEMARKS.md](TRADEMARKS.md) for the Trading Max brand policy.

## User responsibility

Users must review the current terms, permissions, rate limits, and
redistribution rules of every provider they enable. A provider being reachable
or free of charge does not make its downloaded data open source. If a provider
does not permit the intended use, leave that integration disabled.

The Global Markets map includes projected SVG geometry from Natural Earth
[1:110m land and admin-0 countries, version 5.1.2](https://github.com/nvkelso/natural-earth-vector/tree/v5.1.2/geojson).
Natural Earth dedicates the data to the [public domain](https://www.naturalearthdata.com/about/terms-of-use/).
The build-time generator is `tools/generate_global_market_map.py`.
