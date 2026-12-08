# ADR-0009: LLM Provider Transports, Codex OAuth Refresh, and Isolated Pi Device Login

## Status

Accepted

## Context

All Trading Max LLM inference runs in native Python via Pydantic AI and pinned `httpx2` transports, while a small Node helper wrapping `@earendil-works/pi-ai` remains solely for ChatGPT OAuth device-code login. Several security, billing, token-rotation, and provider-compatibility constraints govern this boundary:

- HTTP requests admitted into `httpx2`/`httpcore` connection pools can wait for a socket while MaxAI consent or request authorization is revoked.
- `AsyncOpenAI` can inherit ambient `openai-organization` and `openai-project` environment headers.
- Model responses stream over SSE, and rejected responses are closed by `AsyncHTTPX2TenacityTransport` before each retry; leaking raw upstream error bodies crosses the product diagnostic boundary.
- OpenAI Codex OAuth refresh grants are single-use rotating tokens shared across separate Hub API and background worker processes, and Pydantic AI's built-in refresh lock is process-local.
- OpenAI's `GPT-6.2` always reasons and rejects reasoning effort `'none'` and custom `temperature`, while OpenRouter supports saved gateway aliases without a `provider/` prefix.
- Trading Max requires storing all account credentials strictly in the operating-system credential manager, never in unencrypted token files on disk.

## Decision

### HTTP transport authorization, header isolation, retries, and error boundary

- **Pre-wire authorization re-check** — [`hub/backend/src/trading_max/llm/model.py`](../../hub/backend/src/trading_max/llm/model.py) (`_CheckedTransport.handle_async_request`): Run `self.check()` on transport entry and again via an `httpcore` trace hook on `.send_request_headers.started` and `.send_request_body.started` events, restoring any prior trace hook in `finally`.
- **No ambient OpenAI org/project headers** — [`hub/backend/src/trading_max/llm/model.py`](../../hub/backend/src/trading_max/llm/model.py) (`_ModelTransport.handle_async_request`): Unconditionally pop `openai-organization` and `openai-project` headers at the transport boundary so requests use only explicit `ModelConnection` credentials.
- **Open-only retries with OAuth bypass** — [`hub/backend/src/trading_max/llm/model.py`](../../hub/backend/src/trading_max/llm/model.py) (`_ModelTransport.handle_async_request`): Route `openai-codex` OAuth token refresh requests directly through `self._transport`, bypassing `AsyncHTTPX2TenacityTransport`. Restrict tenacity retries solely to opening the initial HTTP response without consuming a successful SSE stream.
- **Sanitized synthetic rejection responses** — [`hub/backend/src/trading_max/llm/model.py`](../../hub/backend/src/trading_max/llm/model.py) (`_ModelTransport.handle_async_request`): Catch exhausted `httpx2.HTTPStatusError` and return a fresh synthetic `httpx2.Response` preserving only the status code, a generic JSON body (`{"error": {"message": "model request rejected"}}`), and `retry-after` / `retry-after-ms` headers.

### Provider-specific model profiles and options

- **`GPT-6.2` reasoning effort and temperature constraint** — [`hub/backend/src/trading_max/llm/completion.py`](../../hub/backend/src/trading_max/llm/completion.py) (`_options`) and [`hub/backend/src/trading_max/llm/model.py`](../../hub/backend/src/trading_max/llm/model.py) (`_make_model`):
  - When `is_gpt_6_2_model` matches for provider `'openai'`, set reasoning effort to `'low'` and omit `temperature` because `GPT-6.2` always reasons and rejects effort `'none'` and custom sampling temperature.
  - Restrict the custom profile enabling `openai_supports_reasoning_effort_none` in `_make_model` to model names starting with `('gpt-5', 'o')` (excluding `'chat'`) so `GPT-6` and `GPT-6.2` inherit Pydantic AI's built-in model profiles.
- **Slashless OpenRouter model aliases** — [`hub/backend/src/trading_max/llm/model.py`](../../hub/backend/src/trading_max/llm/model.py) (`_OpenRouterProvider.model_profile`): Treat model profiles as optional hints by prepending a synthetic `'unlisted/'` prefix only during profile lookup when `model_name` lacks `'/'`, while sending the untouched alias to OpenRouter for gateway resolution.

### Stateless Codex requests and single-use OAuth refresh

- **Complete, independent requests** — [`hub/backend/src/trading_max/llm/model.py`](../../hub/backend/src/trading_max/llm/model.py) (`_CodexModel._prepare_responses_settings`, `_ModelTransport.handle_async_request`): Override `_prepare_responses_settings` to return `model_settings` unchanged, paired with stripping `session-id`, `thread-id`, and `x-client-request-id` headers in `_ModelTransport`, so local conversation IDs are not forwarded for upstream prompt-cache affinity.
- **Fail-fast refresh when stale** — [`hub/backend/src/trading_max/llm/model.py`](../../hub/backend/src/trading_max/llm/model.py) (`_CodexProvider._refresh_if_stale`): When `_is_stale()` is true (access token past `expires_ms`), propagate refresh grant failures before opening the inference request rather than sending prompts with an expired credential.
- **No reactive 401 refresh** — [`hub/backend/src/trading_max/llm/model.py`](../../hub/backend/src/trading_max/llm/model.py) (`_CodexProvider._refresh_for_401`): Match legacy `pi-ai` expiry-only refresh behavior by immediately raising `ProviderError(provider=self.name, code='provider_auth_failed')` on HTTP 401 for an unexpired live credential, without replaying the prompt or spending the single-use refresh token.
- **Routing-only JWT claim extraction** — [`hub/backend/src/trading_max/llm/model.py`](../../hub/backend/src/trading_max/llm/model.py) (`_CodexProvider._refresh_grant`): OpenAI device-flow grant responses carry `chatgpt_account_id` inside the access JWT's `https://api.openai.com/auth` claim instead of a top-level JSON field. Decode claims with `jwt_claims` solely to read `chatgpt_account_id` routing metadata from responses obtained over the pinned HTTPS `_CODEX_GRANT_URL`, explicitly not as a cryptographic signature or authentication check.
- **Cross-process refresh serialization** — [`hub/backend/src/trading_max/llm/model.py`](../../hub/backend/src/trading_max/llm/model.py) (`_CodexProvider._refresh_locked`): Wrap `super()._refresh_locked()` in `source.refresh_lock()` whenever the credential source provides a cross-process lock so the read, refresh grant, and save transaction runs serially across API and worker processes and re-reads persisted state inside the lock.

### Isolated Node `pi-ai` bridge for ChatGPT device-code login

- **Pinned release Node runtime with PATH fallback** — [`hub/backend/src/trading_max/llm/device_login.py`](../../hub/backend/src/trading_max/llm/device_login.py) (`node_executable`): Search ancestor directories of `device_login.py` for `.node-runtime/node` first (deterministic production release runtime), falling back to `shutil.which('node')` or `'node'` in local foreground development.
- **Ephemeral single-request subprocess** — [`hub/backend/src/trading_max/synthesis/_pi/index.mjs`](../../hub/backend/src/trading_max/synthesis/_pi/index.mjs) (`<module>`): Execute `_pi/index.mjs` as a one-request-per-child stdin/stdout process (`4 KB` request cap, `15-minute` timeout) that streams NDJSON progress events before returning the final result, with no network listener, agent loop, or disk state.
- **In-memory polling and pipe-only credential handoff** — [`hub/backend/src/trading_max/synthesis/_pi/oauth.mjs`](../../hub/backend/src/trading_max/synthesis/_pi/oauth.mjs) (`<module>`): Run `@earendil-works/pi-ai` device-code login and polling with an `InMemoryCredentialStore` and an empty `authContext` (no ambient environment or file access, redirects blocked). Credentials cross only the private parent/child stdout pipe so the Python host persists them into the OS credential manager.
- **Shared read-only dependency pool scope** — [`hub/backend/src/trading_max/shared_runtime.py`](../../hub/backend/src/trading_max/shared_runtime.py) (`candidates`): Hard-link `backend/src/trading_max/synthesis/_pi/node_modules` into the shared read-only dependency pool across retained releases solely to deduplicate ChatGPT device-code login dependencies while keeping all inference in Python.

## Consequences

- **Tighter authorization and privacy boundaries:** Consent revocation closes the connection-pool TOCTOU window before headers or prompts hit the wire; ambient host `openai-organization`/`openai-project` settings cannot hijack routing or billing; upstream provider diagnostics never leak across the product boundary; local conversation IDs stay internal.
- **Safe single-use OAuth lifecycle:** Bypassing HTTP retries on token refresh, disabling reactive 401 refresh, failing fast on stale refresh errors, and serializing refresh under `source.refresh_lock()` prevent burning rotating refresh tokens or logging users out across concurrent API and worker processes. Mid-stream SSE disconnects and revoked unexpired tokens surface directly as provider errors instead of silent retries, requiring users to re-authenticate or wait for expiry refresh.
- **Model compatibility without local alias maps:** `GPT-6.2` avoids `provider_model_rejected` errors (using default sampling temperature and `'low'` reasoning effort) and tracks upstream Pydantic AI profiles; slashless OpenRouter aliases work with generic profile defaults. Stateless Codex requests trade away upstream sticky-session prompt-cache affinity.
- **Minimal Node footprint:** Retaining `@earendil-works/pi-ai` inside an ephemeral, diskless, single-request subprocess avoids long-lived Node daemons and unencrypted token files, keeps credentials centralized in the OS keychain, and deduplicates `node_modules` across retained releases without introducing Node into inference.
- Verified by [`hub/backend/tests/unit/test_llm_gpt6_adapters.py`](../../hub/backend/tests/unit/test_llm_gpt6_adapters.py), [`hub/backend/tests/unit/test_llm_routing.py`](../../hub/backend/tests/unit/test_llm_routing.py), [`hub/backend/tests/unit/test_llm_transport_parity.py`](../../hub/backend/tests/unit/test_llm_transport_parity.py), [`hub/backend/tests/unit/test_shared_runtime.py`](../../hub/backend/tests/unit/test_shared_runtime.py).
