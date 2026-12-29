# ADR-0038: Build-info precedence, WAL publication crash recovery, and LLM transport parity

## Status

Accepted

## Context

Three core backend integrity boundaries exhibit intentional behavior that differs from naive defaults:

- Built releases stamp `.build-info.json` / `build-info.json` alongside optional `TRADING_MAX_BUILD_*` environment variables.
- SQLite snapshot publication now writes `jobs.snapshot_run_id` under `PRAGMA synchronous=FULL`, whereas older builds used WAL `synchronous=NORMAL`.
- Network-free tests compare the [locked Python transport](../../uv.lock) with request and response fixtures from the retired Pi 0.86.1 runtime.

## Decision

1. **Build identity.** [The loader](../../hub/backend/src/trading_max/infrastructure/build_info.py) takes the first nonempty JSON object from a readable, regular, non-symlink stamp of at most 64 KiB. It tries `.build-info.json` before `build-info.json` in each candidate root. A selected stamp supplies the whole identity. A missing version falls back to the package version and absent commit or time stays unset. Only when no stamp qualifies does the loader consult `TRADING_MAX_BUILD_*` ([tests](../../hub/backend/tests/unit/test_build_info.py)).
2. **Snapshot recovery.** Keep `PRAGMA synchronous=FULL` during publication. If the snapshot became visible but the queue lost its acknowledgement, the [worker](../../hub/backend/src/trading_max/worker/runner.py) can recover the publication through `find_publication` even without `jobs.snapshot_run_id`. A newer snapshot stays current. If the original publication was pruned and its intent lost, an uncancelled job fails with `snapshot.superseded` ([queue tests](../../hub/backend/tests/integration/test_sqlite_queue.py)).
3. **Intentional divergences from historical Pi 0.86.1 LLM request fixtures ([`hub/backend/tests/unit/test_llm_transport_parity.py`](../../hub/backend/tests/unit/test_llm_transport_parity.py)).**
   - **OpenAI GPT-5.6 cache hints:** Pi 0.86.1 emitted `prompt_cache_options={"mode": "explicit"}` even when `cacheRetention=none`; the Python boundary forbids all prompt-cache hints.
   - **Anthropic sampling.** Ignore the historical `temperature` field and require its absence in the Python request. The test checks the SDK warning about API version `2026-10-21` for non-Fable fixtures.
   - **Anthropic tool deferral placeholder:** Pi 0.86.1 injected a non-callable `__pi_deferred_placeholder__` tool (`defer_loading=True`) with a trailing system `output_config` message on `claude-fable-5`; omitting it preserves observable tool semantics.
   - **Google thinking budget.** For `gemini-2.5-flash`, verify the Python request uses 128 before comparing it with Pi's 0.
   - **Required tool choice.** In `tool_required` cases, expect Google mode `ANY` and Anthropic type `any`. For `claude-fable-5-1`, the test harness changes `required` to `auto` before sending and expects `auto` on the wire.
4. **Equivalent representations.** Compare single text blocks with plain strings for OpenAI, Codex and Anthropic. Require Google's explicit `responseModalities: ["TEXT"]` before removing it for comparison. Normalize aliases for thinking level, thinking budget and function parameter schema. For DeepSeek and OpenCode, a missing function `strict` field defaults to `false`.

## Consequences

- A readable, qualifying stamp prevents stale environment values from overriding the deployed identity.
- Worker publication recovery remains resilient against partial crashes between filesystem pointer fsync and SQLite acknowledgement.
- The parity test still compares the remaining request fields and checks the parsed response against the fixture.
