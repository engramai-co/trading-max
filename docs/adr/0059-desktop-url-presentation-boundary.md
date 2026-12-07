# ADR-0059: URL-Explicit Desktop Presentation with Zero Native IPC

## Status

Accepted

## Context

The legacy Tauri desktop App loaded web routes inside a WebView and is now frozen pending removal. Implicitly sniffing user agents or exposing native IPC bridges from workspace routes would weaken the web client security boundary (especially for remote HTTPS pages) and complicate retirement.

## Decision

- Opt into desktop presentation solely via explicit URL state (`desktop-routing.ts`), omitting topbar locale and appearance controls handled by the native shell under `desktop` ([desktop-routing.ts](../../apps/web/workspace/desktop-routing.ts), [shell.tsx](../../apps/web/workspace/shell.tsx)).
- Cross zero native IPC, filesystem, or credential bridges from workspace links and routes ([link.tsx](../../apps/web/workspace/link.tsx)).

## Consequences

- Remote pages rendered in any wrapper remain isolated with plain web privileges.
- When `apps/desktop` is removed, this record can be deprecated or superseded cleanly without touching shell accessibility, WebKit, or Settings ADRs.
