# ADR-0021: Assistant consent, two-tier routing, streaming runtime, and persistence

## Status

Accepted (draft)

## Context

The assistant pairs a quick tier (bounded selection/restatement) with a complex tier (interactive analysis and background briefs) over a single consented provider connection. Preferences, local endpoints, and credentials can change concurrently while a credential lookup blocks or a streamed response is in flight, and persisted conversation history must survive SDK upgrades without breaking existing databases.

## Decision

The quick and complex tiers keep one default connection. [ADR-0051](0051-assistant-consent-lifecycle.md) extends interactive chat to additional providers with separate consent.

- **Two-tier routing & curated complex-tier floor:** `ProviderSpec.models` orders curated models so `complex_models` slices upward from `complex_model` (the complex-tier floor). When no explicit override is saved, a quick model already at or above that floor stays active for complex runs rather than downgrading. Quick selection and restatement leave `reasoning` at the provider default; saved reasoning effort applies only to `complex` and `background` runs.
  - [llm_routing.py](../../hub/api/trading_max_api/llm_routing.py) (`ProviderSpec.complex_model`)
  - [assistant_settings.py](../../hub/api/trading_max_api/assistant_settings.py) (`resolve_complex_assistant_route`)
  - [provider_runtime.py](../../hub/api/trading_max_api/provider_runtime.py) (`resolve_assistant_connection`)
- **Shared connection fallback & endpoint consent revocation:** Both tiers share one integration and credential set; when only the explicitly selected complex model is tested/available on a freeform provider, `save_assistant_preferences` and `resolve_assistant_connection` (for readiness) keep the consented provider usable and check credentials once. OAuth grants rotate independently of integration metadata at the provider's pinned origin, so `assistant_provider_credentials` skips the API-key `secret_fingerprint` equality check for OAuth. Replacing a local provider's `base_url` revokes consent and disables the assistant even when the model ID stays unchanged. Pre-run refusals map disabled, unconsented, or stale-settings states to HTTP `403` (not user validation `400`/`422`) and unreadable credential stores to HTTP `503`.
  - [app.py](../../hub/api/trading_max_api/app.py) (`_ASSISTANT_REFUSAL_STATUS`)
  - [provider_runtime.py](../../hub/api/trading_max_api/provider_runtime.py) (`assistant_provider_credentials`, `resolve_assistant_connection`)
  - [settings.py](../../hub/api/trading_max_api/settings.py) (`save_assistant_preferences`, `save_integration`)
- **Non-blocking dispatch checks & TOCTOU cancellation:** `SettingsRepository` opens a dedicated read-only autocommit SQLite connection (`_dispatch_reader`, `timeout=0`) so `assistant_dispatch_state` reads one row without blocking behind writers or sharing transactions. `_cancel_assistant_access` is always called under the same writer lock as preference/integration mutations so token invalidation serializes with commits. Because synchronous OS credential lookups can block while another request edits the endpoint, `resolve_assistant_connection` calls `before_request()` both before and after reading credentials.
  - [settings.py](../../hub/api/trading_max_api/settings.py) (`SettingsRepository.__init__`, `_cancel_assistant_access`)
  - [provider_runtime.py](../../hub/api/trading_max_api/provider_runtime.py) (`resolve_assistant_connection`)
- **Tool isolation, wire protocol & streaming lifecycle:**
  - `ToolBindings` distinguishes three states: absent key (caller provides argument), bound `None` (explicit null selection), and bound value. An unreadable watchlist disables chart routing for that run without blocking tools that read immutable snapshot artifacts.
  - `_LENS_FIELDS` exposes pinned publication fields rather than `ResearchLedger.lens_snapshot` (which joins mutable watchlist, holdings, and live alerts); `valuation_evidence` omits the separately updated EPS archive unless given a pinned archive revision.
  - `published_page_sources` uses per-request `lru_cache` memos (spanning cache-version checks) and reads public refresh history (`include_system=False`) so internal queue jobs never enter model context.
  - Chat uses the [intent tools](0130-maxai-intent-tool-surface.md) and turn-local fact slots. The Hub [verifies sentences](0054-assistant-verified-grounding.md) and saves each answer block with its citations before streaming `data-maxai-block`. It records the terminal `data-turn-outcome` separately. Conversation reload groups the saved parts by turn.
  - HTTP query parameter models (`routes/insights.py` `DailyQuery`, etc.) subclass assistant schemas with `strict=False` because query strings encode integers as text, while assistant JSON tool arguments remain strict.
  - The Hub passes `SDK_VERSION = 7` to the UI adapter for streaming and history replay. Browser stream compatibility requires separate tests.
  - `MAX_ACTIVE_RUNS = 2` caps concurrent provider-billed runs (and forbids two simultaneous runs per conversation); `_active` entries expire after the run timeout in case a response is abandoned before streaming starts. `AssistantService._run` enters the model context manually (`__aenter__`) so the model owns its HTTP client until `StreamingResponse` finishes.
  - [agent/deps.py](../../hub/api/trading_max_api/agent/deps.py) (`ToolBindings`, `AssistantDepsFactory.for_run`)
  - [agent/tools.py](../../hub/api/trading_max_api/agent/tools.py) (`_LENS_FIELDS`, `valuation_evidence`, `_short_id`)
  - [agent/page_sources.py](../../hub/api/trading_max_api/agent/page_sources.py) (`published_page_sources`)
  - [agent/runtime.py](../../hub/api/trading_max_api/agent/runtime.py) (`build_assistant_agent`)
  - [agent/service.py](../../hub/api/trading_max_api/agent/service.py) (`SDK_VERSION`, `MAX_ACTIVE_RUNS`, `AssistantService`)
  - [routes/insights.py](../../hub/api/trading_max_api/routes/insights.py) (`DailyQuery`)
- **Conversation persistence & evidence IDs:** `agent/store.py` preserves the v1.97.2 (Pydantic AI 2.68.0) on-disk JSON contract on writes via `_RECORD_EXCLUDE` / `_ENTRY_EXCLUDE`, while reads validate both legacy and newer payloads through the SDK. A skipped tool result is stored as `interrupted` with a marker on the serialized part so older builds can open the conversation. The store restores `skipped` on read. `_db_read_history` raises `KeyError` if a parent chain hits a dangling `parent_id`, matching per-entry `read_entry()` semantics. `_short_id` prepends a prefix to the first 16 hex characters (64 bits) of a SHA-256 digest of canonical JSON (`_digest(value)[:16]`)—a deliberate trade-off that keeps inline citations compact with very low collision probability at conversation scale rather than guaranteeing strict uniqueness.
  - [agent/store.py](../../hub/api/trading_max_api/agent/store.py) (`_RECORD_EXCLUDE`, `SqliteConversationStore._db_read_history`)
  - [agent/tools.py](../../hub/api/trading_max_api/agent/tools.py) (`_digest`, `_short_id`)
  - [test_assistant_tools.py](../../hub/api/tests/test_assistant_tools.py) (`test_envelope_and_evidence_id`)

## Consequences

- Preference and endpoint changes revoke in-flight access immediately without waiting for slow credential stores or serializing reads behind SQLite writers.
- Reordering `ProviderSpec.models` requires keeping the complex tier strictly contiguous from `complex_model` upward.
- Upgrading the browser AI SDK or Pydantic AI wire schema requires explicit compatibility tests against the v1.97.2 store fixtures.
