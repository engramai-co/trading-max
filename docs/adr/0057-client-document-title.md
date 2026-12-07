# ADR-0057: Client-Owned Localized Document Titles

## Status

Accepted

## Context

Page titles are rendered in the reader's active client locale, which the server does not control. Next.js streamed route metadata can insert or rewrite `<title>` in `document.head` after hydration, clobbering the localized title or hiding an active error/not-found fallback while the persistent shell remains mounted.

## Decision

- Format titles as `{Detail} · {Page} · Trading Max` via `documentTitle` ([document-title.ts](../../apps/web/workspace/document-title.ts#L7-L9)).
- Maintain separate `status` and `page` title stacks in `useDocumentTitle` (`status` takes precedence over `page`) and observe `document.head` with a `MutationObserver` so streamed metadata changes immediately re-apply the active localized client title ([document-title.ts](../../apps/web/workspace/document-title.ts#L11-L40)).

## Consequences

- Browser tabs and history entries consistently display the reader's chosen language and prioritize mounted error/fallback titles over the persistent shell.
- Moving locale resolution fully server-side would supersede this observer.
