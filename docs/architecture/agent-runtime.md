# Assistant runtime and model transport

## Model transport (`trading_max.llm`)

All live inference runs in Python via **`pydantic-ai-slim[anthropic,google,openai]==2.77.0`** (`httpx2==2.16.0`, `anthropic==2.8.0`): OpenAI Responses, ChatGPT Codex Responses, Anthropic Messages, Gemini streaming GenerateContent and Chat Completions (`deepseek`, `opencode`, `openrouter`, `ollama`, `lmstudio`).

- **OpenAI defaults (`hub/backend/src/trading_max/llm_defaults.py`):** quick/default **`gpt-6-luna`**, complex **`gpt-6.2-sol`** (with **`gpt-6.2-astra`** also offered). Legacy prior-generation OpenAI selections in SQLite are normalised at read time without rewriting rows until an explicit save.
- **Provider roles (`llm_routing.py`):** `openai`, `openai-codex`, `anthropic`, `google` support active workloads; `openrouter`, `ollama`, `lmstudio` are assistant-only; `deepseek` and `opencode` are marked `legacy=True` (omitted from `provider_routes()`).
- **Network, retry & privacy rules (`llm/model.py`):** pinned HTTPS origins for remote providers; local endpoints require `http(s)://127.0.0.1:<port>` or `http(s)://localhost:<port>` with optional key. `follow_redirects=False`, `trust_env=False`, no instrumentation, `store=false`, stripped `openai-organization`/`openai-project` and Codex `session-id`/`thread-id`/`x-client-request-id` headers. Up to 3 attempts / 10 s backoff while opening an SSE stream (never replays an open stream; connection tests use 1 attempt).
- **SDK reasoning quirks:** `gpt-6-luna` clamps assistant `minimal` → `low` (keeping `none`); `gpt-6.2-sol`/`gpt-6.2-astra` clamp both `none` and `minimal` → `low` on assistant runs, and on synthesis force `effort: "low"`, drop `temperature` (`openai`) and set `openai_send_reasoning_ids = True` for encrypted reasoning replay. `anthropic==2.8.0` default header `2026-10-21` drops `temperature` on thinking calls and uses `thinking.display: "summarized"`. `gemini-2.5-flash` uses `thinkingBudget: 128` (`flash-lite` uses `0`; assistant `minimal` `512`).
- **ChatGPT OAuth device-code login (`hub/backend/src/trading_max/synthesis/_pi`):** retains **`@earendil-works/pi-ai==0.86.1`** (installed via `npm run oauth:install`, Node `≥22.19.0`, tested via `npm run test:llm`; `node_modules` excluded from Python wheels) solely for device-code login across headless/remote servers. Stores `{type, access, refresh, accountId, expires}` alternating between **`openai-codex:default`** and **`openai-codex:alternate`** Keychain slots until SQLite commits `credential_ref`, serialised by `.openai-oauth.lock` (no refresh retry on inference 401).

## MaxAI assistant runtime (`hub/api/trading_max_api/agent/`)

Shipped in `v1.50.0`. Read-only conversational assistant and page-role readings built on Pydantic AI `Agent`, `FunctionToolset`, `VercelAIAdapter` (AI SDK 7) and `ConversationStore` (`read_record`, `read_records`, `write_record`, `delete_record`, `read_entry`).

- **Prompt & routing:** Canonical English `INSTRUCTIONS` in `hub/api/trading_max_api/agent/runtime.py` ([Chinese review copy](maxai-prompt-zh.md)) with `tool_choice: auto`. New chat turns answer in natural prose (no `SIDEBAR_FORMAT`, 2–4 line cap, or `[inference]` tag); stored legacy conversations still decode unchanged. Greetings, thanks, concept explanations, and out-of-scope requests answer directly with zero tool calls; page context, selected trades, and opened reading cards guide tools only when the question asks about that data, trade, or card.
- **Limits & concurrency:** `request_limit=None`, `tool_calls_limit=None`, `total_tokens_limit=400_000` (`assistant_limit_reached` when the per-turn token cap is exceeded), `MAX_OUTPUT_TOKENS=8_192`, `RUN_TIMEOUT_SECONDS=90.0` (`assistant_timeout`, starting from model binding/reading start), `FIRST_EVENT_TIMEOUT_SECONDS=20.0` (`assistant_first_event_timeout` on both chat and model-backed readings). The agent fallback `TOOL_TIMEOUT_SECONDS = 20.0` is overridden explicitly on every tool registered in `build_assistant_toolset()` (`hub/api/trading_max_api/agent/tools.py`; `4`, `5`, `8` or `10` s). `MAX_ACTIVE_RUNS = 2` is shared across **both** chat turns and page-role readings (`409` duplicate active key, `429` busy, `assistant_busy` event on readings).
- **Outbound history trimming (`runtime.py`):** `TrimOlderToolResults` (`before_model_request` capability on `build_assistant_agent`) keeps the latest `RECENT_HISTORY_TURNS = 2` user turns verbatim in outbound model requests while replacing earlier turns' tool returns with a one-line summary (`tool`, key arguments, `status`, `snapshot_id`, and an instruction to re-call the tool for exact figures). Tool call/return pairing, stored SQLite history, and conversation replay remain untouched.
- **Token-triggered outbound compaction (`runtime.py`):** `CompactContext` estimates outbound request tokens (`estimate_request_tokens`) from current instructions, declared tool schemas, and visible message/tool content against the declared `context_window` (`DEFAULT_CONTEXT_WINDOW = 32_768` soft-trigger fallback only when unknown) and per-turn budget (`TURN_SOFT_TOKENS = 340_000`, `TURN_HARD_TOKENS = 400_000`, plus `MAX_OUTPUT_TOKENS = 8_192`, estimating unreported steps locally). Compaction triggers when `E + R >= 0.85W` or `U + E + R >= 340_000`: it keeps system instructions and the latest `RECENT_HISTORY_TURNS = 2` turns verbatim while deterministically projecting earlier turns from untrimmed history into one non-authoritative `[Earlier conversation summary (历史摘录): ...]` message (`<= 2_048` tokens) containing newest-first questions, `turnContext`, brief answer excerpts only for non-tool turns, scope-filtered atomic evidence citations (`tool`, `evidence_id`, `snapshot`, `scope`, `params`) for successful non-empty tool results, plus a server-side `turnContext` line (`snapshotId`, `scope`, page selections) for each kept recent turn, without mutating SQLite or replay. After the single projection, it rejects pre-send only when a known `context_window` (`E + R > W` -> `assistant_context_too_long`) or the `400_000` per-turn budget (`assistant_limit_reached`) is exceeded, and maps provider `ModelContextWindowExceededError` directly to `assistant_context_too_long` ([ADR-0122](../adr/0122-maxai-token-triggered-context-compaction.md)).
- **Dual model tiers (`/v1/settings/assistant`):** stores `route` (quick tier) and `complexRoute` (complex tier), plus `reasoning` (`minimal`/`low`/`medium`/`high`/`xhigh`, applied to `complex`/`background` runs, not `quick` roles). Assistant runs never fall back to env-var API keys; pre-request checks re-run on `.send_request_headers.started` and `.send_request_body.started` with `secret_fingerprint` and `expectedConsentDestination` conflict guards. Saved-model tool probe emits `assistant_tools_unsupported` on failure.
- **Privacy defaults (`0025_assistant_privacy_preferences.sql`):** `background_briefs_enabled` and `share_valuation_assumptions` default on once the user consents. Web proxy streams unbuffered (`Cache-Control: private, no-store, no-transform`, `X-Accel-Buffering: no`).
- **Interface switch (`0032_assistant_visibility.sql`):** `visible` defaults off on new and upgraded installs, is saved through `PUT /v1/settings/assistant` and is mirrored as `assistantVisible` on `GET /v1/profile`. While it is off, the web client shows no MaxAI surface, and background bindings and the brief writer are refused. Chat, readings and drafts stay callable ([ADR-0119](../adr/0119-maxai-interface-switch.md)).
- **HTTP routes** (authoritative contract in [`contracts/openapi.json`](../../contracts/openapi.json); mutating routes require write auth):
  - `POST /v1/assistant/chat?format=prose|references` (`page`/`tz` accepted only as legacy fallbacks when JSON `context` is omitted; payload validated by `ChatContext` in `hub/api/trading_max_api/agent/service.py`)
  - `GET /v1/assistant/status` · `GET`/`DELETE /v1/assistant/conversations` · `GET`/`DELETE /v1/assistant/conversations/{conversation_id}`
  - `POST /v1/assistant/roles/{role_id}/reading` (`context`, optional `snapshotId`, `cached_only`, `latest`)
  - `GET`/`PUT /v1/settings/assistant` · `PUT`/`DELETE /v1/settings/llm/providers/{provider}/assistant` · `POST /v1/settings/llm/providers/{provider}/assistant/test` · `POST /v1/settings/llm/providers/{provider}/assistant/models`
  - `GET /v1/research/{ticker}/citation` · `POST /v1/research/{ticker}/valuation-draft` ([drafting](valuation-model.md#drafting-in-research))
- **Page roles & background briefs:** caches up to `16` versions per object (`"bound:" + id` separation; `selected_money` binds `AttributionContext` in `hub/api/trading_max_api/agent/attribution_role.py`). The `diagnosis` role (`hub/api/trading_max_api/agent/diagnosis_role.py`) generates its bilingual explanation deterministically without calling a model while keeping MaxAI enablement and consent checks (allowing local diagnosis when only the provider is unconfigured). Background writer runs only while MaxAI is enabled, consented, shown in the interface and allowed to write briefs; it enforces `DAILY_BRIEF_LIMIT = 12` per London day and Saturday 02:00 `Europe/London` weekly fold; UI polls every `30` s.
- **Deterministic insights & events:** `/v1/snapshots/{run_id}/insights/*` routes (`MAX_PAGE_ITEMS = 20`, 12-decimal TWR rank precision, `VOO` default benchmark, `RECENT_DAYS = 35`, `RETAIN_MONTHS = 60`, `TOP_COMPANIES = 40`, `HORIZON_DAYS = 20`, 7-day pre-earnings window). `GET /v1/snapshots/{run_id}/events/upcoming` accepts `scope`, `start`/`end` (max `366` days), optional `ticker`, optional `market`, `timezone` (default `Europe/London`), `cursor` and `limit`. `GET /v1/snapshots/{run_id}/events/cited` filters by `CitedKind` (`hub/api/trading_max_api/routes/events.py`). Venue resolution follows [research-workspace.md#listing-venue-resolution](research-workspace.md#listing-venue-resolution).
- **Published research slices (`assistant/research/`):** `TypedPublishSnapshotStage` derives content-addressed per-ticker slices (`assistant/research/tickers/<TICKER>.json`), a compact event projection (`assistant/research/events.json`), and a source-bound index (`assistant/research/index.json`) for held and watchlist securities (`hub/backend/src/trading_max/research/assistant_projection.py`). MaxAI research, earnings, valuation-evidence, and event tools read slices on demand in the tuned profile, fall back to full source artifacts for unlisted tickers or pre-slice snapshots, and fail closed with `artifact_integrity_error` on corruption or source mismatch ([ADR-0121](../adr/0121-assistant-research-slices.md)).

## News and official macro calendars

Yahoo headline metadata retains up to `500` headlines per listing for `365` days. Keyless official macro calendars refresh at most once per `20` hours for a `180`-day horizon (no portfolio data sent; ONS provisional months keep `YYYY-MM` precision):

| Market | Sources |
|---|---|
| US | BEA iCalendar, Census tables, Federal Reserve, BLS via FRED (Central time) |
| UK | ONS ([Open Government Licence v3.0](https://www.nationalarchives.gov.uk/doc/open-government-licence/version/3/)), Bank of England MPC |
| Euro area | European Commission, Eurostat iCalendar (cat. 2, date only; Eurostat disclaims translations), ECB |
| Japan | Statistics Bureau / METI via e-Stat, Cabinet Office GDP, Bank of Japan |
| Hong Kong | C&SD (© Government of the Hong Kong SAR; English press release index; CDN mismatch retries once) |
| South Korea | Ministry of Data and Statistics, Bank of Korea meetings (incl. 2027 schedule) |

## Legacy snapshot synthesis (`trading_max.synthesis`)

Disabled by default (`TRADING_MAX_LLM_ANALYSIS_ENABLED=false`, `FakeProvider` fallback for offline tests/dev). `TypedAnalysisManager` queues SQLite stage `synthesis.llm` (`llm-synthesis-v2`); cache keys hash `(context, analysisId, promptVersion, provider, model)` without `adapter`.

- **`ON_DEMAND_LENSES` exception:** `decision_review` runs on demand whenever a real route is configured, even with `TRADING_MAX_LLM_ANALYSIS_ENABLED=false`; the other 11 lenses require `true`.
- **Prompt versions (`typed_analysis.py`):** 8 lenses at `v5`, `return_attribution` at `v6`, `decision_review` at `v2`, `analyst_consensus` and `financial_statements` at `v1`.
- **Output contracts:** `normalize_response()` caps `evidence ≤ 4` and `counterpoints`/`risks`/`invalidation_conditions`/`next_observations ≤ 3`. `openai` uses strict JSON schema; `_CHAT_COMPLETIONS` providers use `json_object`; Gemini disables tools in JSON mode. Note: legacy synthesis `make_provider_factory` still falls back to `OPENAI_API_KEY`/`OPENCODE_API_KEY`/`DEEPSEEK_API_KEY` env vars when the OS credential store lacks a key. Historical artifacts keep their original `adapter` provenance.

## Evaluation (`tools/evaluate_assistant.py`)

Primary gate is **MaxAI-Bench** (MX-13, `2026-12-06.v2`): 40 bilingual questions (`32` dev + `8` sealed blind), end-to-end through `POST /v1/assistant/chat`, SQLite parity and the TypeScript citation verifier (`repeat=3`, `pass^1`/`pass^3`), replacing regex prose grading with XBRL-OIM `StructuredFact` checks (`references`) and blind human review (`prose`), hard pre-request USD caps (`max_retries=0`; rejects `openai-codex` on paid `--bench` runs) and an optional calibrated 3-class judge. Full documentation: [`tools/assistant_eval_README.md`](../../tools/assistant_eval_README.md).

```bash
# Offline CI gate (zero cost, skips blind split)
uv run python tools/evaluate_assistant.py --offline --repeat 3 --json /tmp/bench-offline.json

# Paid real-model benchmark run
uv run python tools/evaluate_assistant.py --bench --provider openai --model gpt-6-luna --split dev --repeat 3 --max-cost-usd 5.00 --json /tmp/bench.json
```

*(Running `tools/evaluate_assistant.py` without a MaxAI-Bench mode flag falls back to the legacy direct-agent suite in `tools/assistant_eval_cases.py`, which covers only a subset of tools in `build_assistant_toolset()`.)*

## Tool benchmark (`trading_max_api.agent.toolbench`)

Times the slow-path tools (calendar, news, period, research and valuation reads) against a state root without a model, split into `artifact_read`, `calendar` (exchange calendar construction), `event_index` and `other`. Stages come from `trading_max.stage_timing` markers, which do nothing outside a measurement. `cold` clears process caches and opens new stores per call; `warm` reuses the stores and starts a new turn per call. Outcomes are the tools' own status and error category. `--profile legacy` runs the paths kept from before 1.97.28. Tools run in isolation, so worker contention and thread-pool queueing stay outside the numbers; `cold` resets application caches only, so the OS page cache still shapes them. Output names tools, stages, outcomes and error classes only. It opens stores like the Hub, so run it on an APFS clone:

```bash
cp -cR "$STATE_ROOT" /tmp/tm-bench-root
uv run python -m trading_max_api.agent.toolbench --state-root /tmp/tm-bench-root --ticker <held ticker>
```
