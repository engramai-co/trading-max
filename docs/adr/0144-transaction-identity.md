# ADR-0144 · Reconcile broker events across overlapping exports

Accepted. Supersedes [ADR-0136](0136-cfd-cash-occurrences.md).

The Trading 212 merger, position check, ledger and CFD importer share
`domain/transaction_identity.py`. Match opaque broker IDs first. Different IDs
remain separate. Identified Invest and ISA rows may receive new display labels.
For the same CFD ID, compare shared economic fields and allow revised descriptions
and newly populated optional fields.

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
order changes realised drawdown. Replay and writes validate registered originals
by digest and count, including the old unique count for v3. Ignore unregistered
files left by interrupted uploads. Settings reads the current manifest summary
until the next import. The CFD stage derives status from the replayed ledger.
