# ADR-0136 · Reconcile cash occurrences across CFD exports

Superseded by [ADR-0144](0144-transaction-identity.md).

A transaction with a broker ID retains its original identity. For transactions
with no ID, compare parsed cash evidence including type, timestamp, currency,
amount and supplementary fields. Decimal precision in the source text is not
identity. Preserve the greatest observed multiplicity across exports and warn
about indistinguishable rows within a file. Independent events appearing once
in separate files with exactly equal evidence cannot be distinguished from
overlap. Other record types keep their existing rules.

On v3 replay, verify original digests, check the former unique event count
and independently compare the expected event multiset before using the new
ledger. Derive status from those same originals until the next successful
import commits the v4 manifest. Reads never rewrite the source or its caches.
