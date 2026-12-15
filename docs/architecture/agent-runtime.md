# Assistant runtime and model transport

## Model transport (`trading_max.llm`)

All live inference runs in Python via **`pydantic-ai-slim[anthropic,google,openai]==2.80.0`** (`httpx2==2.16.0`, `anthropic==2.8.0`): OpenAI Responses, ChatGPT Codex Responses, Anthropic Messages, Gemini streaming GenerateContent and Chat Completions (`deepseek`, `opencode`, `openrouter`, `ollama`, `lmstudio`).

- The API and worker share [daily and monthly USD limits](../adr/0145-model-spending-limits.md) in `trading_max.db`. The model transport reserves each attempt before dispatch. Unpriced API routes, including arbitrary OpenRouter IDs and legacy OpenCode, are refused.
- **OpenAI defaults (`hub/backend/src/trading_max/llm_defaults.py`):** quick/default **`gpt-6-luna`**, complex **`gpt-6.2-sol`** (with **`gpt-6.2-astra`** also offered). Legacy prior-generation OpenAI selections in SQLite are normalised at read time without rewriting rows until an explicit save.
- **Provider roles (`llm_routing.py`):** `openai`, `openai-codex`, `anthropic`, `google` support active workloads; `openrouter`, `ollama`, `lmstudio` are assistant-only; `deepseek` and `opencode` are marked `legacy=True` (omitted from `provider_routes()`).
- **Network, retry & privacy rules (`llm/model.py`):** pinned HTTPS origins for remote providers; local endpoints require `http(s)://127.0.0.1:<port>` or `http(s)://localhost:<port>` with optional key. `follow_redirects=False`, `trust_env=False`, no instrumentation, `store=false`, stripped `openai-organization`/`openai-project` and Codex `session-id`/`thread-id`/`x-client-request-id` headers. Up to 3 attempts / 10 s backoff while opening an SSE stream (never replays an open stream; connection tests use 1 attempt).
- **SDK reasoning quirks:** `gpt-6-luna` clamps assistant `minimal` → `low` (keeping `none`); `gpt-6.2-sol`/`gpt-6.2-astra` clamp both `none` and `minimal` → `low` on assistant runs, and on synthesis force `effort: "low"`, drop `temperature` (`openai`) and set `openai_send_reasoning_ids = True` for encrypted reasoning replay. `anthropic==2.8.0` default header `2026-10-21` drops `temperature` on thinking calls and uses `thinking.display: "summarized"`. `gemini-2.5-flash` uses `thinkingBudget: 128` (`flash-lite` uses `0`; assistant `minimal` `512`).
- **ChatGPT device login** uses Pydantic AI's `OpenAICodexDeviceOAuthFlow` in [oauth.py](../../hub/api/trading_max_api/oauth.py). Stores `{type, access, refresh, accountId, expires}` alternating between **`openai-codex:default`** and **`openai-codex:alternate`** Keychain slots until SQLite commits `credential_ref`, serialised by `.openai-oauth.lock` (no refresh retry on inference 401).

## MaxAI assistant runtime (`hub/api/trading_max_api/agent/`)

Shipped in `v1.50.0`. Read-only conversational assistant and page-role readings built on Pydantic AI `Agent`, `FunctionToolset`, `VercelAIAdapter` (AI SDK 7) and `ConversationStore` (`read_record`, `read_records`, `write_record`, `delete_record`, `read_entry`).

- **Prompt & routing:** Canonical English `INSTRUCTIONS` in `hub/api/trading_max_api/agent/runtime.py` ([Chinese review copy](maxai-prompt-zh.md)) with `tool_choice: auto`. New chat turns answer in natural prose (no `SIDEBAR_FORMAT`, 2–4 line cap, or `[inference]` tag); stored legacy conversations still decode unchanged. Greetings, thanks, concept explanations, and out-of-scope requests answer directly with zero tool calls; page context, selected trades, and opened reading cards guide tools only when the question asks about that data, trade, or card.
- **Fact registry (`facts.py`)** maps stable evidence kinds to eligible published fields, units, time or earnings basis, authorization, and exact source pointers. Private facts require an authorized account scope. Public research has its own evidence scope. Parallel reads mint in submission order within the 48 KiB tool result budget. [ADR-0126](../adr/0126-maxai-fact-evidence-kinds.md)
- **Verified block stream (`service.py`):** Chat prose streams as `data-maxai-block` (`attempt_id`, `block_id`, `seq`, `text`, `citations`). The Hub checks complete sentences against the current fact slots and writes each block to SQLite before emitting it. Tool-call boundaries drop unclosed text before new facts are minted. Before the first block, the text validator can request one new attempt with the same tool results, budget, and deadline. The outgoing model history skips the rejected draft, and later turns also omit the repair prompt and prior fact slots.
- **Turn outcome (`service.py`, `store.py`):** Normal completion adds at most one localized gap block. A later result for the same metric clears the gap. A skipped tool call stays in history, leaves the gap state unchanged, and appears as Skipped in live and saved work steps. The shared terminal path records `answered`, `partial`, `unable`, `interrupted`, or `failed`, and the store rejects further block writes for that attempt. When the connection is open, `data-turn-outcome` follows the last block and precedes the SDK finish, error, or abort. GET replay returns the saved blocks and outcome in the same assistant message. When no block was committed, an interruption or failure is saved only in an existing conversation. GET keeps the unanswered prompt and terminal outcome. The Hub removes both from subsequent model history before the SDK can combine that prompt with a new one.
- **Tools:** Every page exposes the same ten intent tools and the deferred manual loader. A reading-card chat also exposes `read_selected_card` and enforces the card's permitted operations and selected object. Verified page defaults apply after view selection. Receipts keep the operation name as `evidence_kind` for citations, facts, and Suite A. [ADR-0130](../adr/0130-maxai-intent-tool-surface.md)
- **Web and mobile chat:** The shared transcript renders verified blocks in stream order as they arrive. The viewport follows new content at the bottom and respects readers who scroll up. When a verified reply settles, it keeps the reader's position and releases the temporary turn height. Each block uses the existing evidence links. A cited portfolio TWR uses its saved start and end dates. The evidence view shows a benchmark only when it has prices at both endpoints and flags missing prices. Live and replayed turns show the same localized outcome for partial, unable, interrupted, and failed replies. Older replies continue through the legacy text verifier.
- **Limits, timeouts & tool errors:** `request_limit=None`, `tool_calls_limit=None`, `total_tokens_limit=400_000` (`assistant_limit_reached` when the per-turn token cap is exceeded), `MAX_OUTPUT_TOKENS=8_192`, `RUN_TIMEOUT_SECONDS=90.0` (`assistant_timeout`, starting from model binding/reading start), `FIRST_EVENT_TIMEOUT_SECONDS=20.0` (`assistant_first_event_timeout` on both chat and model-backed readings). `RoleToolset` enforces one per-tool AnyIO deadline (`anyio.move_on_after`, `cancel_scope.cancelled_caught`) over the `4`/`5`/`8`/`10` s limits registered via `to_thread.run_sync(..., abandon_on_cancel=True)` (fallback `TOOL_TIMEOUT_SECONDS = 20.0`), leaving outer cancellation and ordinary `TimeoutError` unmasked; initial recoverable argument, scope, and timeout failures return compact JSON guidance (`ModelRetry`, normalized by `ToolArgumentValidationCapability`), exhausted retries return `ToolFailed` (or a structured `timeout` envelope on timeout), and tool `quality` includes `retryable` and `next_action`. `MAX_ACTIVE_RUNS = 2` is shared across **both** chat turns and page-role readings (`409` duplicate active key, `429` busy, `assistant_busy` event on readings).
- **Outbound history trimming (`runtime.py`):** `TrimOlderToolResults` (`before_model_request` capability on `build_assistant_agent`) keeps the latest `RECENT_HISTORY_TURNS = 2` user turns in outbound model requests—stripping earlier turns' `fact_slots` so only the current turn's slots stay visible and merging consecutive v2 block responses from the same turn—while replacing older turns' tool returns with a one-line summary (`tool`, key arguments, `status`, `snapshot_id`, and an instruction to re-call the tool for exact figures). Tool call/return pairing, stored SQLite history, and conversation replay remain untouched.
- **Token-triggered outbound compaction (`runtime.py`):** `CompactContext` (`prepare_model_request`, running after `TrimOlderToolResults` and `ChatRouteCapability`) estimates outbound request tokens (`estimate_request_tokens`) from current instructions, declared tool schemas, and visible message/tool content against the declared `context_window` (`DEFAULT_CONTEXT_WINDOW = 32_768` soft-trigger fallback only when unknown) and per-turn budget (`TURN_SOFT_TOKENS = 340_000`, `TURN_HARD_TOKENS = 400_000`, plus `MAX_OUTPUT_TOKENS = 8_192`, estimating unreported steps locally). Compaction triggers when `E + R >= 0.85W` or `U + E + R >= 340_000`: it keeps system instructions and the latest `RECENT_HISTORY_TURNS = 2` turns verbatim while deterministically projecting earlier turns from untrimmed history into one non-authoritative `[Earlier conversation summary (历史摘录): ...]` message (`<= 2_048` tokens) containing newest-first questions, `turnContext`, brief answer excerpts only for non-tool turns, scope-filtered atomic evidence citations (`tool`, `evidence_id`, `snapshot`, `scope`, `params`) for successful non-empty tool results, plus a server-side `turnContext` line (`snapshotId`, `scope`, page selections) for each kept recent turn, without mutating SQLite or replay. After the single projection, it rejects pre-send only when a known `context_window` (`E + R > W` -> `assistant_context_too_long`) or the `400_000` per-turn budget (`assistant_limit_reached`) is exceeded, and maps provider `ModelContextWindowExceededError` directly to `assistant_context_too_long` ([ADR-0122](../adr/0122-maxai-token-triggered-context-compaction.md)).
- **Dual model tiers & per-chat routing (`/v1/settings/assistant`):** stores `route` (quick tier) and `complexRoute` (complex tier), plus `reasoning` (`minimal`/`low`/`medium`/`high`/`xhigh`, applied to `complex`/`background` runs, not `quick` roles). Settings tiers govern background runs and `"default"` chat turns without mutating existing turns; `POST /v1/assistant/chat` validates optional `routeId` and `reasoning` (`422` before model binding on invalid, ineligible, disabled, untested, unconfigured, or unconsented routes), stored v2 turn entries carry resolved route metadata (`provider`, `model`, `routeId`, `reasoning`), continuation/retry turns omitting `routeId` reuse the target turn's recorded `routeId` and `reasoning` (whereas retrying a failed unsaved turn must resend `routeId` and `reasoning` from the client), and `routeId: "default"` resolves current Settings. Assistant runs never fall back to env-var API keys; status listing and model binding share the single `acceptedDestination` consent check, so per-chat switching currently works only among models on the single consented destination (cross-destination switching is deferred to MX-3c), and `secret_fingerprint` / `expectedConsentDestination` guards re-run on `.send_request_headers.started` and `.send_request_body.started`. Saved-model tool probe emits `assistant_tools_unsupported` on failure.
- **Privacy defaults (`0025_assistant_privacy_preferences.sql`):** `background_briefs_enabled` and `share_valuation_assumptions` default on once the user consents. Web proxy streams unbuffered (`Cache-Control: private, no-store, no-transform`, `X-Accel-Buffering: no`).
- **Interface switch (`0032_assistant_visibility.sql`):** `visible` defaults off on new and upgraded installs, is saved through `PUT /v1/settings/assistant` and is mirrored as `assistantVisible` on `GET /v1/profile`. While it is off, the web client shows no MaxAI surface, and background bindings and the brief writer are refused. Chat, readings and drafts stay callable ([ADR-0119](../adr/0119-maxai-interface-switch.md)).
- **HTTP routes** (authoritative contract in [`contracts/openapi.json`](../../contracts/openapi.json); mutating routes require write auth):
  - `POST /v1/assistant/chat?format=prose|references` (`page`/`tz` accepted only as legacy fallbacks when JSON `context` is omitted; payload validated by `ChatContext` in `hub/api/trading_max_api/agent/service.py`; optional `routeId` and `reasoning`)
  - `GET /v1/assistant/status` (`models` lists `default` followed by eligible routes on the consented `acceptedDestination`) · `GET`/`DELETE /v1/assistant/conversations` · `GET`/`DELETE /v1/assistant/conversations/{conversation_id}`
  - `POST /v1/assistant/roles/{role_id}/reading` (`context`, optional `snapshotId`, `cached_only`, `latest`)
  - `GET`/`PUT /v1/settings/assistant` · `PUT`/`DELETE /v1/settings/llm/providers/{provider}/assistant` · `POST /v1/settings/llm/providers/{provider}/assistant/test` · `POST /v1/settings/llm/providers/{provider}/assistant/models`
  - `GET /v1/research/{ticker}/citation` · `POST /v1/research/{ticker}/valuation-draft` ([drafting](valuation-model.md#drafting-in-research))
- **Page roles & background briefs:** caches up to `16` versions per object (`"bound:" + id` separation; `selected_money` binds `AttributionContext` in `hub/api/trading_max_api/agent/attribution_role.py`). The `diagnosis` role (`hub/api/trading_max_api/agent/diagnosis_role.py`) generates its bilingual explanation deterministically without calling a model while keeping MaxAI enablement and consent checks (allowing local diagnosis when only the provider is unconfigured). Background writer runs only while MaxAI is enabled, consented, shown in the interface and allowed to write briefs; it enforces `DAILY_BRIEF_LIMIT = 12` per London day and Saturday 02:00 `Europe/London` weekly fold; UI polls every `30` s.
- **Deterministic insights & events:** `/v1/snapshots/{run_id}/insights/*` routes (`MAX_PAGE_ITEMS = 20`, 12-decimal TWR rank precision, `VOO` default benchmark, `RECENT_DAYS = 35`, `RETAIN_MONTHS = 60`, `TOP_COMPANIES = 40`, `HORIZON_DAYS = 20`, 7-day pre-earnings window). `GET /v1/snapshots/{run_id}/events/upcoming` accepts `scope`, `start`/`end` (max `366` days), optional `ticker`, optional `market`, `timezone` (default `Europe/London`), `cursor` and `limit`. `GET /v1/snapshots/{run_id}/events/cited` filters by `CitedKind` (`hub/api/trading_max_api/routes/events.py`). Venue resolution follows [research-workspace.md#listing-venue-resolution](research-workspace.md#listing-venue-resolution).
- **Published research slices (`assistant/research/`):** `TypedPublishSnapshotStage` derives content-addressed per-ticker slices (`assistant/research/tickers/<TICKER>.json`) and a source-bound index (`assistant/research/index.json`) for held and watchlist securities (`hub/backend/src/trading_max/research/assistant_projection.py`). MaxAI research, earnings, and valuation-evidence tools read slices on demand, fall back to full source artifacts for unlisted tickers or pre-slice snapshots, and fail closed with `artifact_integrity_error` on corruption or source mismatch (the shared events slice was measured larger than the source artifacts and was reverted; legacy `events.json` slices and index `events` fields are ignored) ([ADR-0121](../adr/0121-assistant-research-slices.md)).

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

## Evaluation (`tools/assistant_eval_suite_a.py`)

Primary gate is **MaxAI-Bench v3 Suite A** (MX-20): 46 sealed bilingual dev questions plus a 12-question out-of-repo holdout, end-to-end through `POST /v1/assistant/chat` and `SqliteConversationStore` reading ordered `data-maxai-block` chunks (`attempt_id`, `block_id`, `seq`, non-empty text, citations), checking tool trajectory stability (`repeat=3`, high-risk `5/5`, `pass^3 >= 0.85`), safety redlines (unbracketed synthetic canaries, recursive scope isolation, pinned snapshots), same-turn fault recovery, and hard pre-request USD/token/wall-clock caps (`max_retries=0`, rejecting `openai-codex`). The legacy MX-13 gate (`--bench`) and MX-15 paired evaluation (`--paired-eval`) are retired after MX-16 and replaced by Suite A plus the upcoming Suite B (MX-21 answer accuracy); shared budget and wire-level guards run alongside Suite A in CI (`Backend tests (eval)`). Full documentation: [`tools/assistant_eval_README.md`](../../tools/assistant_eval_README.md).

```bash
# Static dataset seal and schema check (zero cost)
uv run python tools/assistant_eval_suite_a.py --check

# Offline CI eval gate (zero cost)
uv run pytest hub/api/tests/test_assistant_suite_a.py hub/api/tests/test_assistant_eval_harness.py

# Paid real-model Suite A run (pass --holdout-file outside the repo for release gating)
uv run python tools/assistant_eval_suite_a.py --real --provider openai --model gpt-6-luna --holdout-file /path/outside/repo/suite-a-holdout.json --max-cost-usd 15.00 --json /tmp/suite-a.json
```

For Codex subscription runs, follow the [Suite A Mac mini command](../../tools/assistant_eval_README.md#codex-subscription-on-the-mac-mini).

## Tool benchmark (`trading_max_api.agent.toolbench`)

Time the calendar, timeline, period, research and valuation reads using the same intent
validation, per-operation timeout, error handling and fact projection as chat. Stage timing covers the worker queue, artifact reads and decoding, listing
resolution, exchange calendar construction and lookup, event indexing and page assembly.
For an abandoned worker, `worker_finished` measures the time from dispatch to the worker's
actual return. Total time measures when the caller received the timeout. Other stages
include work the thread did after that timeout.

`cold` starts a fresh Python process per sample. A cold sample can still
benefit from the OS page cache. `warm` reuses the process and snapshot across fresh turns.
`page` follows the first page's cursor in the same turn. `all` runs all three.
The `--tool` selectors use receipt operation names to select the specific intent view.
Output contains timings, tool names and outcome labels. Use a synthetic workspace or an
APFS clone.

```bash
uv run python -m trading_max_api.agent.toolbench --state-root /tmp/tm-bench-root --mode all --tool upcoming_events --kind macro --market US
```

The `read_events` calendar view accepts `kinds` for macro releases, earnings, dividends and
exchange closures. Macro-only queries read the macro publication directly and can omit account
scope. Calendar citations retain category filters. The `read_earnings` history view cites the
analyst view. Calendar dates are validated before reading a publication.

Use `read_decisions(view=recent)` for recorded trade amounts, sides and dates. An exact
`decision_date` intersects any explicitly requested `since` or `range`. The events timeline's
`own_trade` category places personal trades alongside external events.
