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

- The model wrapper owns the HTTP client, closes it on the last context exit, and rebuilds the provider with a fresh client on re-entry.
- Pydantic AI maps required tool use to Anthropic `any` and Gemini `ANY`. Where an Anthropic profile forbids forcing, the entity resolver requests `auto` and still requires exactly one web search.

- **`GPT-6.2` reasoning effort and temperature constraint** — [`hub/backend/src/trading_max/llm/completion.py`](../../hub/backend/src/trading_max/llm/completion.py) (`_options`) and [`hub/backend/src/trading_max/llm/model.py`](../../hub/backend/src/trading_max/llm/model.py) (`_make_model`):
  - When `is_gpt_6_2_model` matches for provider `'openai'`, set reasoning effort to `'low'` and omit `temperature` because `GPT-6.2` always reasons and rejects effort `'none'` and custom sampling temperature.
  - Restrict the custom profile enabling `openai_supports_reasoning_effort_none` in `_make_model` to model names starting with `('gpt-5', 'o')` (excluding `'chat'`) so `GPT-6` and `GPT-6.2` inherit Pydantic AI's built-in model profiles.
- **Slashless OpenRouter model aliases** — [`hub/backend/src/trading_max/llm/model.py`](../../hub/backend/src/trading_max/llm/model.py) (`_OpenRouterProvider.model_profile`): Treat model profiles as optional hints by prepending a synthetic `'unlisted/'` prefix only during profile lookup when `model_name` lacks `'/'`, while sending the untouched alias to OpenRouter for gateway resolution.

### Stateless Codex requests and single-use OAuth refresh

- **Complete, independent requests** — [`hub/backend/src/trading_max/llm/model.py`](../../hub/backend/src/trading_max/llm/model.py) (`_CodexModel._prepare_responses_settings`, `_ModelTransport.handle_async_request`): Override `_prepare_responses_settings` to return `model_settings` unchanged, paired with stripping `session-id`, `thread-id`, and `x-client-request-id` headers in `_ModelTransport`, so local conversation IDs are not forwarded for upstream prompt-cache affinity.
- **Fail-fast refresh when stale** — [`hub/backend/src/trading_max/llm/model.py`](../../hub/backend/src/trading_max/llm/model.py) (`_CodexProvider._refresh_if_stale`): When `_is_stale()` is true (access token past `expires_ms`), propagate refresh grant failures before opening the inference request rather than sending prompts with an expired credential.
- **No reactive 401 refresh** — [`hub/backend/src/trading_max/llm/model.py`](../../hub/backend/src/trading_max/llm/model.py) (`_CodexProvider._refresh_for_401`): Match legacy `pi-ai` expiry-only refresh behavior by immediately raising `ProviderError(provider=self.name, code='provider_auth_failed')` on HTTP 401 for an unexpired live credential, without replaying the prompt or spending the single-use refresh token.
- **Account routing and expiry on refresh** — [`_CodexProvider._refresh_grant`](../../hub/backend/src/trading_max/llm/model.py#L387-L406) reads `chatgpt_account_id` from the access JWT's `https://api.openai.com/auth` claim for routing. It uses a positive, finite `expires_in` from the grant response when available. Otherwise, `jwt_expires_at` reads the refreshed access token's `exp` claim. Refresh fails if neither source supplies an expiry. Decoding these claims from the pinned HTTPS grant response does not verify the signature or authenticate the user.
- **Cross-process refresh serialization** — [`hub/backend/src/trading_max/llm/model.py`](../../hub/backend/src/trading_max/llm/model.py) (`_CodexProvider._refresh_locked`): Wrap `super()._refresh_locked()` in `source.refresh_lock()` whenever the credential source provides a cross-process lock so the read, refresh grant, and save transaction runs serially across API and worker processes and re-reads persisted state inside the lock.

### Device login

Superseded by [ADR-0133](0133-python-device-login.md). The original flow ran Pi in an isolated Node process.

## Consequences

- **Tighter authorization and privacy boundaries:** Consent revocation closes the connection-pool TOCTOU window before headers or prompts hit the wire; ambient host `openai-organization`/`openai-project` settings cannot hijack routing or billing; upstream provider diagnostics never leak across the product boundary; local conversation IDs stay internal.
- **Safe single-use OAuth lifecycle:** Bypassing HTTP retries on token refresh, disabling reactive 401 refresh, failing fast on stale refresh errors, and serializing refresh under `source.refresh_lock()` prevent burning rotating refresh tokens or logging users out across concurrent API and worker processes. Mid-stream SSE disconnects and revoked unexpired tokens surface directly as provider errors instead of silent retries, requiring users to re-authenticate or wait for expiry refresh.
- **Model compatibility without local alias maps:** `GPT-6.2` avoids `provider_model_rejected` errors (using default sampling temperature and `'low'` reasoning effort) and tracks upstream Pydantic AI profiles; slashless OpenRouter aliases work with generic profile defaults. Stateless Codex requests trade away upstream sticky-session prompt-cache affinity.
- Verified by [`hub/backend/tests/unit/test_llm_gpt6_adapters.py`](../../hub/backend/tests/unit/test_llm_gpt6_adapters.py), [`hub/backend/tests/unit/test_llm_routing.py`](../../hub/backend/tests/unit/test_llm_routing.py), [`hub/backend/tests/unit/test_llm_transport_parity.py`](../../hub/backend/tests/unit/test_llm_transport_parity.py), [`hub/backend/tests/unit/test_shared_runtime.py`](../../hub/backend/tests/unit/test_shared_runtime.py).
