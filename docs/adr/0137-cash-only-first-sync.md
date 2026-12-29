# ADR-0137 · Publish funded GBP accounts before their first purchase

Accepted.

Permit a positive cash balance with explicitly zero investments and no positions.
Only a ledger of cash actions can omit security columns. Replay it without
fetching quotes. Verify the GBP evidence behind amounts, including overlapping
API pages, before treating movements as external contributions. Missing
security identities on trades still fail.

Incremental reads retain conflicting currencies by reference, even when
the latest page repeats just one of them. If a conflict remains, the next
complete sync reads all cash pages and replaces the evidence only for
references it finds again.

Keep cash-only currency observations out of the normal invested account's
source digest. Recheck a changed cash ledger even after multiple unverified
days. Once securities appear, the existing reconstruction and reconciliation
rules apply, including [first-day trades](0007-historical-nav-and-cash-flow-replay.md).
