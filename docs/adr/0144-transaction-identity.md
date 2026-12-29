# ADR-0144 · Reconcile broker events across overlapping exports

Accepted. Supersedes [ADR-0136](0136-cfd-cash-occurrences.md).

The Trading 212 merger, position check, ledger and CFD importer share
`domain/transaction_identity.py`. Match opaque broker IDs first. Different IDs
remain separate. Identified Invest and ISA rows may receive new display labels.
For the same CFD ID, compare shared economic fields and allow revised descriptions
and newly populated optional fields.

Compare buy and sell fills across files without the ID or instrument name
in the key. When either ID is missing, compare names if both sides have one.
An anonymous fill can match any name observed for the same ID. A consolidated
CSV retains just one name. If an otherwise identical anonymous fill conflicts
with every available name for an ID, stop reconciliation. A previous rename
could otherwise double both sides of a trade while leaving positions unchanged.
Whether the broker adds IDs to earlier fills remains unconfirmed.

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

CFD parser v5 rejects malformed thousands separators. Older parsers removed
every comma, so a previously accepted value could be off by a factor of 100.
Suspend publication until each affected export has an explicit correction.
Accept a replacement only when the same rows and columns preserve every
other cell and only the invalid numeric separators change. Keep the original
bytes and link the superseded manifest entry to the replacement digest.
During a partial correction the summary counts checked events separately
from pending rows. Rebuild the caches only after the final correction.
