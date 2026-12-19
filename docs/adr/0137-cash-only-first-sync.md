# ADR-0137 · Publish funded GBP accounts before their first purchase

Accepted.

Permit a positive cash balance with explicitly zero investments and no positions.
Only a ledger of cash actions can omit security columns. Replay it without
fetching quotes. Verify the GBP evidence behind amounts, including overlapping
API pages, before treating movements as external contributions. Missing
security identities on trades still fail.

Keep cash-only currency observations out of the normal invested account's
source digest. Recheck a changed cash ledger even after multiple unverified
days. Once securities appear, the existing reconstruction and reconciliation
rules apply, including [first-day trades](0007-historical-nav-and-cash-flow-replay.md).
