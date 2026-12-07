---
name: delete-comment
description: Remove unnecessary code comments in Trading Max using the comment ratchet and Matt Pocock's four-category rule (Tautology, Excuse, Stale, Decision Record). Use whenever asked to clean up comments, run `/delete-comment`, shrink `tools/comment-baseline.json`, investigate a comment ratchet failure, or turn a code comment into an ADR.
---

# Delete comments

Trading Max forbids non-directive code comments. Keep every cleanup pass focused on **one area of the code** at a time (for example `backend/src/trading_max/reference`, `services/api/trading_max_api/routes`, `apps/web/lib`, or `deploy/`).

## Scope

- **Counted:** comments in Python (`.py`), shell (`.sh`, `.bash`, `.zsh`, plus extensionless scripts with a shell shebang), and JS/TS (`.ts`, `.tsx`, `.mts`, `.cts`, `.js`, `.jsx`, `.mjs`, `.cjs`), including JSX comments (`{/* ... */}`).
- **Excluded bare directives (keep when still required):** shebang (line 1, byte 0), bare PEP 263 encoding, `noqa`, `type: ignore`, `pyright:`, `mypy:`, `pragma: no cover`, `fmt:`, `isort:`, `ruff:`, `pylint:`, `eslint-disable*`/`eslint-enable`, `@ts-expect-error`, `/// <reference ... />`, `prettier-ignore`, `c8`/`istanbul ignore`, bundler magic comments (`webpackChunkName`, `webpackIgnore`, `webpackFetchPriority`, `turbopackIgnore`, `@vite-ignore`, `#__PURE__`), `shellcheck`, and file-header SPDX/licence lines. Only rule codes, rule names, and structured options count as bare; trailing prose explanations (for example `# noqa: S603 - reason`, `# type: ignore[attr-defined] legacy`, `// eslint-disable-next-line rule -- reason`, `// @ts-expect-error reason`) and non-header licence comments are counted. See `DIRECTIVE_RULES` in [check_comments.py](../../../tools/check_comments.py).
- **Out of scope this round:** Python docstrings and SQL comments (reported separately by the checker), plus generated files (`apps/web/lib/api-schema.ts`, `apps/web/next-env.d.ts`, `apps/web/workspace/global-market-geometry.ts`, `contracts/`).
- **Frozen area:** Do not touch `apps/desktop/` unless an explicit task authorizes its removal.

## 1. Run the report for one area

Generate the JSON inventory outside Git (never commit the report):

```bash
uv run python tools/check_comments.py --report /tmp/comments-report.json
```

Or stream to stdout and filter to your chosen area prefix:

```bash
uv run python tools/check_comments.py --report | uv run python -c '
import json, sys
prefix = sys.argv[1]
data = json.load(sys.stdin)
for item in data["comments"]:
    if item["path"].startswith(prefix):
        print("{path}:{line} [{kind}] {text}".format(**item))
' "backend/src/trading_max/reference/"
```

Each entry contains `path`, `line`, `end_line`, `language`, `kind` (`full-line` or `trailing`), and `text`.

## 2. Classify every comment

Open the file around each reported line before deciding. Every counted comment falls into one of four categories:

| Category | Meaning | Action |
|---|---|---|
| **Tautology** | Repeats what the identifier, type, or code already says. | Delete. If the code feels unclear without it, give the variable, helper, or type a clearer name instead. |
| **Stale** | Refers to deleted code, a retired library, or behaviour that no longer matches the implementation. | Delete. If a behavioural rule still matters and lacks coverage, capture it in a test. |
| **Excuse** | Justifies a hack, workaround, temporary compatibility shim, or unfixed defect. | Delete the comment (do not silently hide the hack with prose). If fixing the hack is out of scope for the cleanup pass, record it for filing (Section 4). |
| **Decision Record** | Preserves a non-obvious, durable engineering, domain, or compatibility decision that code and types alone cannot express. | Move the rationale into an ADR under `docs/adr/` (Section 3), then delete the comment. |

### Examples from this repository

- **Tautology** — `backend/src/trading_max/infrastructure/redaction.py:58`:
  ```python
  # SQLite runtime metadata
  "sqlite_version",
  "sqlite_source_id",
  "sqlite_status",
  "sqlite_allowed",
  ```
  and `apps/web/scripts/check-frontend-architecture.mjs:129`:
  ```js
  // Returns the index after a CSS string and its unescaped value.
  function readCssString(source, start) {
  ```
  Both merely paraphrase the keys or function signature. Delete them.

- **Stale** — `apps/web/components/ui/numeric-input.tsx:25-29`:
  ```ts
  /**
   * Normalises clipboard text using the same separator rules as
   * Mantine's NumberInput: when thousandSeparator is unset, a single comma is a decimal
   * separator ("1,234" -> "1.234", "1 234,567" -> "1 234.567").
   */
  ```
  Mantine was removed from `apps/web` and is banned by the frontend architecture check. Delete the comment; keep the separator contract verified in `numeric-input.test.ts`.

- **Excuse** — `services/api/trading_max_api/models.py:1061-1063`:
  ```python
  # Temporary request-only compatibility for V1 clients deployed before
  # analysis identity moved from routes to logical lenses.
  pages: list[AnalysisPage] = Field(default_factory=list)
  ```
  The comment excuses keeping a temporary compatibility field. Delete the comment and list `AnalysisRunRequest.pages` as an Excuse for filing so the shim can be retired deliberately.

- **Decision Record** — `backend/src/trading_max/reference/msci_world_sectors.py:38-39`:
  ```python
  # MSCI discontinued the old industry-group-derived series (106824) in 2023.
  WorldIndustryIndex("60", 132085),
  ```
  and `deploy/local/start.sh:866-868`:
  ```sh
  # Separate process groups let shutdown reach component descendants as well as
  # their immediate parents. This works with the Bash 3.2 shipped by macOS.
  set -m
  ```
  Neither can be guessed from the surrounding code. Capture durable rationale in an ADR (or test invariant where appropriate), then delete the comment.

## 3. Write an ADR for Decision Records

Follow [docs/adr/README.md](../../../docs/adr/README.md):

1. Pick the next sequential four-digit number (`0001-short-kebab-title.md`).
2. Group tightly related comments that document the same decision into one ADR rather than creating one tiny file per line.
3. Use the five sections: `Title`, `Status`, `Context`, `Decision`, `Consequences`. Keep it concise and factual.
4. Add a row for the new ADR to the index in [docs/adr/README.md](../../../docs/adr/README.md).
5. Do not leave a `// See ADR-0001` comment in the code — that would still be counted by the ratchet. Link from the ADR to the relevant code path or test instead.

## 4. Record Excuses for filing

Whenever you delete an **Excuse** comment without fixing the underlying hack in the same change, record it in **both**:

1. The pull request description, under an `## Excuses to file` heading.
2. A short plain checklist at the end of your reply so the maintainer can turn each item into an issue tracker ticket.

Use one line per item:

```markdown
- [ ] `<path>:<line>` (`<symbol>`) — <what the hack/shim is and what clean fix removes it>
```

Example:

```markdown
- [ ] `services/api/trading_max_api/models.py:1063` (`AnalysisRunRequest.pages`) — retire V1 route-based compatibility field once no clients send `pages`.
```

## 5. Verify the area and update the baseline

1. Confirm you did not alter runtime behaviour (except safe renames that replace a tautology) and did not delete required bare tool directives. When a reported comment is a directive with a trailing explanation (such as `# noqa: S603 - reason` or `// eslint-disable-next-line rule -- reason`), keep the bare directive if still needed and delete or move only the explanation.
2. When deleting JSX comments (`{/* ... */}`), remove the empty braces `{}` as well so no empty JSX expression remains.
3. Run the tests and linters for the area you touched:
   - Python (`backend/`): `uv run ruff check backend && uv run ruff format --check backend && uv run pytest backend/tests`
   - API (`services/api/`): `uv run ruff check services/api && uv run ruff format --check services/api && uv run pytest services/api/tests`
   - Web (`apps/web/`): `npm --prefix apps/web run lint && npm --prefix apps/web run typecheck && npm --prefix apps/web run check:architecture && npm --prefix apps/web test`
   - Shell (`deploy/`): `for s in deploy/local/*.sh; do bash -n "$s"; done && for s in deploy/macos/*.sh; do zsh -n "$s"; done` (plus relevant deployment tests)
   - Tools (`tools/`): `uv run ruff check tools && uv run ruff format --check tools`
   - Docs (when adding an ADR): `uv run python tools/check_documentation.py`
4. Update the ratchet baseline so lower counts and zeroed files are locked in (`--update-baseline` only lowers or removes entries and refuses increases or new commented files):
   ```bash
   uv run python tools/check_comments.py --update-baseline
   uv run python tools/check_comments.py --base-ref origin/main
   ```
5. Check `git diff tools/comment-baseline.json` to confirm **every changed entry strictly decreased or was removed** — never accept an increase.
6. Check release scope (`tools/check_release_scope.py` compares committed revisions and requires a full 40-character `--base` SHA; follow [CONTRIBUTING.md](../../../CONTRIBUTING.md#before-submitting-a-change) for versioning when product files change):
   - Committed branch diff against `origin/main`:
     ```bash
     uv run python tools/check_release_scope.py --base "$(git rev-parse origin/main)" --head HEAD
     ```
   - Uncommitted working-tree changes (staged, unstaged, and untracked):
     ```bash
     git status --porcelain=v1 -z | uv run python -c '
     import sys
     from tools.release_scope import is_non_product_path
     entries = [e for e in sys.stdin.buffer.read().decode("utf-8").split("\0") if e]
     paths, i = [], 0
     while i < len(entries):
         status, path = entries[i][:2], entries[i][3:]
         paths.append(path)
         if "R" in status or "C" in status:
             i += 1
             paths.append(entries[i])
         i += 1
     product = sorted({p for p in paths if not is_non_product_path(p)})
     print("product release required" if product else "non-product change; release skipped")
     for p in product:
         print(f"- {p}")
     '
     ```
