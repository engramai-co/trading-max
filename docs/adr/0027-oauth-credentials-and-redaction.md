# ADR-0027: OS credential security, OAuth two-slot publication, and redaction

## Status

Accepted (draft)

## Context

Hub API and worker processes share OS credential storage (Keychain / `keyring`), OAuth refresh-token rotation for OpenAI Codex, SQLite settings metadata, helper subprocesses, structured logging, and pre-login health endpoints. Bugs in credential fallback, lock ordering, process shutdown, or logging can expose secrets via argv/logs/receipts, strand rotated OAuth refresh tokens, or leak portfolio holdings before login.

## Decision

- Credential reads share a **2 second deadline per slot** across queueing, `keyring` and the macOS `security` fallback. On the production Mac mini (19 December 2026, existence lookups without reading values) a new process's first keyring read took at most about 70 ms and the `security` fallback at most 140 ms, so two seconds leaves over ten times the worst observed latency while bounding a stalled read. A read that waits on a Keychain dialog times out: if timeouts persist, check the host's screen for a Keychain prompt first. Up to four daemon threads per process run native lookups and are shared by every credential, so one stalled lookup can delay others in the same process. A timeout discards the result but cannot cancel an in-flight native call. The CLI receives only the remaining time.
- A locked store (`credential_store_locked`) or timeout (`credential_store_timeout`) stops lookup. Other keyring errors can fall back to the same slot, as can an empty Trading 212 lookup. Only missing entries count as absent. Local workspace status returns HTTP 503 for read failures so Settings can retry without reporting a disconnected account. Raw exceptions and CLI output stay private. `KeyringCredentialStore.put` **never** falls back to `security add-generic-password -w <secret>`, because command-line arguments are visible to other local processes; it raises `CredentialStoreError` instead.
  - [credentials.py](../../hub/api/trading_max_api/credentials.py) (`KeyringCredentialStore.get`, `KeyringCredentialStore.put`)
- Trading 212 reads only `trading212:{profile}` in the installation’s credential service, including on macOS fallback. The default installation still removes shared Trading 212 and DeepSeek slots on disconnect and workspace erase. They are no longer used for authentication.
- **Per-task secret loading:** `Settings.validate` does not require provider API keys at startup. Provider secrets live in the OS credential store and are loaded per task by `provider_runtime.py`. SEC-9 retired the environment fallback. Missing or inaccessible credentials block live analysis without preventing API or worker startup.
  - [config.py](../../hub/api/trading_max_api/config.py) (`Settings.from_env`, `Settings.validate`)
  - [provider_runtime.py](../../hub/api/trading_max_api/provider_runtime.py) (`make_provider_factory.credential_for`)
  - [test_provider_runtime.py](../../hub/api/tests/test_provider_runtime.py)
- **Two-slot atomic OAuth login publication & lock ordering:** During login replacement, `OAuthCredentialVault.save` alternates between two credential slots (`REFERENCE` and `ALTERNATE_REFERENCE`), leaving the currently selected slot intact until SQLite commits durably (`durable=True`) so any inactive slot stays discoverable for post-crash orphan cleanup (`clean_orphans`). Only the SQLite commit publishes a login credential to readers; native credential-store I/O never runs while holding the SQLite connection lock. In `SettingsRepository.save_integration`, the optional `publish` context manager is entered *only after* SQLite admits the writer (`IMMEDIATE` transaction) via `ExitStack`, keeping publication serialized with cancellation through commit without deadlocking on writer admission.
  - [oauth.py](../../hub/api/trading_max_api/oauth.py) (`OAuthCredentialVault.save`, `OAuthCredentialVault.clean_orphans`)
  - [settings.py](../../hub/api/trading_max_api/settings.py) (`SettingsRepository.save_integration`)
  - [test_oauth.py](../../hub/api/tests/test_oauth.py) (`test_replacement_commits_durably_before_retiring_old_credential`, `test_orphan_cleanup_retries_when_the_native_store_keeps_the_item`)
- **In-place refresh rotation, cancellation shield & deferred startup lookup:** Unlike login publication, `_KeychainCodexCredentialSource.save` overwrites the currently selected credential slot **in place** without rotating slots or updating SQLite metadata. `_KeychainCodexCredentialSource.refresh_lock` shields caller cancellation only *after* acquiring `_async_credential_lock`, wrapping the yielded refresh in `anyio.CancelScope(shield=True)` with `anyio.fail_after(25)` (25-second timeout) so ordinary task cancellation does not strand a rotated refresh token before local persistence completes. In `make_provider_factory.build`, startup calls pass `wait=strict` (`False` when `workload is None`) because the manager can be built before lifespan activates; contended OAuth credentials are deferred to strict blocking lookups in the worker. `OAuthLoginManager.start_cleanup` checks `lock_path.is_file()` before spawning orphan cleanup because staging opens the lock file prior to touching the native credential store.
  - [oauth.py](../../hub/api/trading_max_api/oauth.py) (`_KeychainCodexCredentialSource.save`, `_KeychainCodexCredentialSource.refresh_lock`, `OAuthLoginManager.start_cleanup`)
  - [provider_runtime.py](../../hub/api/trading_max_api/provider_runtime.py) (`make_provider_factory.build`)
  - [test_oauth.py](../../hub/api/tests/test_oauth.py) (`test_rotating_refresh_is_serialized_and_persisted_before_inference`)
- **Helper subprocess shutdown, pipe privacy & verification origin:** `OAuthLoginManager.close` gives all helper processes a single shared termination window (at most 2s, reserving 50ms before the shutdown deadline for kill, reap, and thread join). In `_run`, subprocess `stdout` is private and lines must **never** be logged because terminal messages contain raw credentials. Device login strictly pins `verificationUri` to `https://auth.openai.com/codex/device`.
  - [oauth.py](../../hub/api/trading_max_api/oauth.py) (`OAuthLoginManager.close`, `OAuthLoginManager._run`)
- **Logging, health & receipt isolation:** `configure_logging` clears uvicorn logger handlers (`uvicorn`, `uvicorn.error`, `uvicorn.access`, `uvicorn.asgi`) and enables propagation so every record passes through the managed redacting handlers. Pre-login health (`_event_health`) redacts failed news listing symbols to `"Yahoo Finance"` so holdings and watchlists are never disclosed prior to authentication. `_assistant_candidate_digest` uses domain-separated HMAC (`b"assistant\0"`) to bind validation receipts to the assistant settings flow without exposing an offline-testable secret digest.
  - [logging_setup.py](../../hub/api/trading_max_api/logging_setup.py) (`configure_logging`)
  - [routes/system.py](../../hub/api/trading_max_api/routes/system.py) (`_event_health`)
  - [routes/settings.py](../../hub/api/trading_max_api/routes/settings.py) (`_assistant_candidate_digest`)

## Consequences

- **Login publication:** Crash or cancellation mid-login leaves either the previous or the newly committed credential slot intact, with any inactive slot discoverable for orphan cleanup; skipping cleanup when `.openai-oauth.lock` is absent avoids unnecessary Keychain prompts on installations that never used OAuth.
- **Token refresh (not crash-proof):** Once `refresh_lock` holds `_async_credential_lock`, caller cancellation is shielded for up to 25 seconds (`anyio.fail_after(25)`). Because `_KeychainCodexCredentialSource.save` writes in place on the selected slot, a process crash, 25-second timeout, or local store write failure after the provider rotates a refresh token can leave an already-invalidated prior token in Keychain, requiring the user to sign in again.
- Writing secrets fails loudly on broken `keyring` backends instead of silently leaking secrets through process arguments.
- Any new OAuth provider or helper bridge must preserve private stdout handling, pinned verification URLs, and SQLite-after-keychain publication ordering.
