# ADR-0130: Use one intent tool surface for MaxAI

## Status

Accepted

## Context

The intent catalog improved tool selection and kept the request prefix fixed
across page changes. On the 42 development questions, the same model raised
`pass^3` from 0.905 to 0.976 and reduced safety failures from 13 to zero.

## Decision

Expose the ten intent tools and the deferred manual loader in every chat.
Reading-card chats also expose `read_selected_card` and enforce the card's
operation allowlist and selected object. Apply verified defaults after choosing
a view. Retain the per-operation timeouts, caching, and listing and artifact
checks introduced in [ADR-0116](0116-maxai-tool-menus-bindings-caching-and-errors.md).

## Consequences

The executed operation still becomes the receipt's `evidence_kind` for facts,
links, and Suite A. Old conversation records retain their stored operation names.
Suite A uses the validated arguments and can attribute retries and timeouts
to the operation by call ID. Its sealed rubrics and quotas retain their existing
identities. Recorded preparation calls are translated only when constructing
scripted model replies. Toolbench exercises the same validation and dispatch
as chat, without a model.

For follow-ups the model sees earlier slotted reads as operation, arguments,
status and snapshot only. The conversation retains the original evidence.
New slots start above previously issued IDs, so repeating a prior reference
cannot accidentally resolve to a value for another account or period.
Follow-up daily returns and benchmark comparisons require an explicit benchmark
so the page cannot override a previous choice. One-day TWR uses the last two
published daily endpoints. With only one endpoint the return is unavailable.

In ordinary chat, follow-up timing and habit reads require a review horizon.
A habit read also names the habit or explicitly requests all habits with
`null`. This keeps the review page's previous filters and selected trade from
changing the question when switching accounts. Card bindings stay fixed.

Only the incoming follow-up asks for a fresh read; it carries unchanged filters
from the prior read, treats earlier tool outputs as non-evidence, and reads only
the switched selection unless the user asks for a comparison. After this turn's
data read returns, the turn context notes that page defaults may be stale and
tells the model to answer from this turn's results without re-reading earlier
selections or probing other filters. The verified page context remains available
throughout.
