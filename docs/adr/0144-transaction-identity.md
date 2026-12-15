# ADR-0144 · Reconcile broker events across overlapping exports

Accepted. Supersedes [ADR-0136](0136-cfd-cash-occurrences.md).

The Trading 212 merger, position check, ledger and CFD importer share
`domain/transaction_identity.py`. Match opaque broker IDs first. Different IDs
remain separate. Conflicting evidence for one ID stops the import. Identified
Invest and ISA rows may still receive updated broker display labels.

Compare remaining cash rows across files by kind, time, currency and exact
Decimal amounts. Match dividends gross to gross or net to net. A shared ID
can link complementary evidence. Preserve distinct rates, ex-dates and other
known differences. Omitted Info columns and blank cells both lack a description.
Keep the source evidence and fill gaps only on an unambiguous match. A blank
fee supplies no amount. Explicit zero is evidence and conflicts with nonzero.

Each occurrence can use at most one anonymous row per file. Identical rows
therefore contribute the largest observed file count. CFD retains provenance
and warns on identical rows in a file. Distinct possible matches stop publication
with an ambiguity error. Indistinguishable events observed once each in separate
files remain indistinguishable from overlap.

Retain the previous CFD sort order for simultaneous distinct events because
order changes realised drawdown. Check the manifest against retained original
digests and counts before use, including the old unique count for v3. Rebuild
the ledger and status together. Reading them writes nothing. An identical
upload can restore a missing original. No historical publication is migrated.
