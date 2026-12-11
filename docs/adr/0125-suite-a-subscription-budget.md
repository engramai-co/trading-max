# ADR-0125: Suite A subscription budgets and read-only Codex credentials

## Status

Accepted

## Context

The Codex subscription endpoint drops the request-level output token limit. Suite A's API billing mode requires that limit so it can reserve the maximum possible spend before sending each request.

## Decision

Suite A accepts `openai-codex` with explicit `--billing subscription`. It reserves a request slot before each call and records provider-reported token usage. The same deadlines, turn token limit, retry suppression, metering requirements and release gate apply. API billing continues to require wire-level output and USD caps.

The evaluator resolves the Hub's selected Codex credential through its existing OAuth vault and opens the settings database read-only. The vault refuses evaluation-triggered refresh before a grant can rotate the Hub's token.

## Consequences

Subscription reports show USD cost as unavailable. The per-turn token guard uses metered usage from completed requests. Renew an expired connection through the Hub before evaluating.
