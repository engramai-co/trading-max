# ADR-0059: URL-Explicit Desktop Presentation with Zero Native IPC

## Status

Retired — The Tauri desktop App and desktop presentation surface (`desktop-routing.ts`, `/desktop/*` views, `GET /api/desktop`) were removed from `main`; the one-release redirect window has expired. The [route tests](../../apps/web/e2e/routes.spec.ts) expect HTTP 404 without redirects for `/desktop`, retired subroutes and `/api/desktop`.

## Context

The legacy Tauri desktop App previously loaded web routes inside a WebView before removal from `main`. Implicitly sniffing user agents or exposing native IPC bridges from workspace routes would weaken the web client security boundary (especially for remote HTTPS pages) and complicate retirement.

## Decision

- Opted into desktop presentation solely via explicit URL state (`apps/web/workspace/desktop-routing.ts`, removed), omitting topbar locale and appearance controls handled by the native shell under `desktop` ([shell.tsx](../../apps/web/workspace/shell.tsx)).
- [Workspace links](../../apps/web/workspace/link.tsx) and web routes retain ordinary browser privileges with no native IPC, filesystem or credential bridge.

## Consequences

- Remote pages rendered in any wrapper remain isolated with plain web privileges.
- With `apps/desktop` and `desktop-routing.ts` removed from `main`, this record is retired while retaining the zero-native-IPC invariant for web routes.
