# ADR-0089: Settings Credential Isolation and Validation Redaction

## Status

Accepted

## Context

Settings submits broker API keys and validation tokens. Retaining credentials in React Query caches or reflecting rejected server `ctx` fields exposes secrets in devtools, memory dumps, or logs.

## Decision

- Strip rejected user inputs and arbitrary server `ctx` in `validationIssues`, retaining only string `loc`, `type`, and finite numeric bounds ([data.ts](../../apps/web/workspace/data.ts)).
- Keep Alpaca API keys and validation tokens out of React Query's `MutationCache` via closure variables, `gcTime: 0`, and `.reset()` on settle ([settings-market-data.tsx](../../apps/web/workspace/settings-market-data.tsx)).
- Keep `SettingsDraftProvider` strictly in memory under a workspace-keyed parent, never in browser storage ([settings-draft-provider.tsx](../../apps/web/workspace/settings-draft-provider.tsx)).

## Consequences

- Alpaca keys and validation tokens stay out of mutation variables and results. Validation errors omit rejected input and arbitrary server context.
- Concurrency and retry mechanics can evolve separately under [e-settings-optimistic-concurrency.md](0090-settings-optimistic-concurrency.md).
