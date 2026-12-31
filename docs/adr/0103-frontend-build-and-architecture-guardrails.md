# ADR-0103: Frontend build chunking, architecture, and bundle guardrails

## Status

Accepted

## Context

`apps/web` enforces repository boundaries at build and test time: Overview is the cold-start landing entry, retired UI packages (`@mantine/*`, `@radix-ui/*`, `radix-ui`, `cmdk`) must stay out of source and initial route bundles, `lib/portfolio/` must remain runtime-shared between the BFF and browser, authored CSS follows a strict spacing ratchet and line formatting rule, and `braces` pins an upstream denial-of-service fix consumed by `@next/eslint-plugin-next`.

## Decision

1. **Turbopack cold-entry chunking** (`apps/web/next.config.ts`; checked by `apps/web/e2e/bundle-loading.spec.ts`, `apps/web/scripts/check-initial-bundle.test.mjs`):
   - Set `experimental.turbopackChunking.minChunkSize = 100_000` so optional async chat and chart features do not split Overview's shared cold-entry dependencies into excessive tiny chunks.

2. **Static architecture and Tailwind `px`-spacing ratchet** (`apps/web/scripts/check-frontend-architecture.mjs`; tested in `apps/web/scripts/check-frontend-architecture.test.mjs`, `apps/web/lib/spacing.test.ts`):
   - Exclude `test-results` and `playwright-report` from source scans because Playwright traces contain captured CSS/JS artifacts rather than authored application code.
   - Flag dynamic module specifiers of the form `forbiddenScope + <expr> + "/..."` because an empty substitution joins the scope to its subpath (for example `"@mantine" + suffix + "/core"`).
   - Enforce one CSS declaration per line in authored stylesheets so Git diffs and automated edits remain precise.
   - Reject direct runtime dependencies on `workspace/` in production code under `lib/` and `components/ui/`, including re-exports, `import()` and `require()`. Reject dynamic targets that cannot be resolved statically. Only `components/ui/text-link.tsx` imports `@/workspace/link` for build-aware navigation. Dashboard and history query hooks live beside the workspace API client.
   - Follow runtime imports and re-exports from `apps/web/lib/portfolio/` through shared helpers, including nested `import()` and `require()`. Ignore type-only references and look through TypeScript assertions on runtime imports and calls. Reject unresolved targets, external packages, paths outside `lib/`, network calls such as `fetch` (including `bind`, `call` and `apply`) inside shared modules, and `"use client"`/`"use server"` directives.
   - Measure hard-coded `px` spacing in Tailwind v4 utilities by mapping `--spacing*` tokens via `var(--token)` inside `@theme reference inline` (so only authored literal offsets count), ignoring `px` lengths inside `var(...)` and `env(...)` (including fallbacks) while still counting fixed `px` offsets inside `calc(...)`, compiling each candidate in an isolated Tailwind compiler instance, counting multi-declaration utilities such as `space-y-[...]` only once, and scanning string literals and template chunks (counting interpolations only when they themselves contain a complete literal utility).

3. **Initial module coverage and route budgets** (`apps/web/scripts/check-initial-bundle.mjs`; tested in `apps/web/scripts/check-initial-bundle.test.mjs`):
   - Because `next analyze export` uses analyzer-internal chunk names that differ from production chunk filenames, read only the route list from `.next/diagnostics/route-bundle-stats.json` to verify coverage and join initial groups (`bootstrap`, `render_dependent`) to module membership strictly within the analyzer NDJSON stream.
   - Inspect both `output` (`modules`) and `part` (`source_path`) records so modules folded into another module by Turbopack cannot bypass forbidden-package checks.
   - Exempt generated `static/chunks/turbopack-` bootstrap chunks from module-list coverage because Turbopack emits them directly without a module list.
   - Read each trusted local client manifest in a fresh Node VM context and select the route’s entry CSS. Next.js can construct these references in JavaScript using shared tables.
   - Measure each route's first-load JS and entry CSS separately using the production manifests and gzip level 9. Reject missing measurements, unbudgeted routes and increases over either 5 KiB or 2% in either asset. Review new routes in [bundle-budget.json](../../apps/web/scripts/bundle-budget.json). Temporary exceptions require `route`, `asset` (`js` or `css`), `maxBytes`, `reason` and an exclusive UTC `until` date (`YYYY-MM-DD`).
   - Keep the [1.68.1 measurements](../../apps/web/scripts/bundle-load-baseline.json) for comparison. The forward budget starts at 1.101.0. Overview JS rose from 371,639 to 431,893 gzip bytes (+60,254). Entry CSS fell from 74,913 to 68,897 bytes on every route.

4. **Consumer DoS regression and cross-platform launcher tests** (`apps/web/scripts/check-lint-globs.test.mjs`, `apps/web/lib/web-entry.test.ts`):
   - Exercise `@next/eslint-plugin-next/utils/get-root-dirs.js` directly alongside the pinned `braces` fix, running the deep-brace recursive input test in a killable child Node process with a timeout so a regression cannot hang or exhaust the parent test runner.
   - Gate the `deploy/macos/run-web.sh` test with `existsSync("/bin/zsh")` because Linux CI lacks `/bin/zsh`; cross-platform policy and Tailscale status parsing tests still execute on Linux.

## Consequences

- Keeps Overview initial loading compact, blocks accidental re-introduction of banned UI dependencies even across Turbopack folding or dynamic import concatenation, and preserves framework-free portability of `lib/portfolio/`.
- Static spacing analysis requires no runtime browser render and avoids false positives from design tokens or `env()`/`var()` fallbacks.
- Changes to Turbopack analyzer NDJSON record shapes after a Next.js upgrade must be checked against `check-initial-bundle.mjs`.
