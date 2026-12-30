# 0139 · Partial account publication

Publish the working accounts and per-account valuation times, status and error
codes in one manifest. Carry over a failed account's last verified values, never
its new unverified overlays. A first valuation needs a verified broker snapshot.
A first partial sync can be retried without treating a missing account as zero.
Live reads can update only accounts with a published broker baseline. Until
the second account has one, the total follows the sole available account.
If the first successful reads of two accounts come from separate partial
refreshes, keep both account rows and omit combined balances until one
complete observation covers both. A single-account balance cannot stand
in for the pair. Holdings pages must not reconstruct missing totals from rows.

Keep the last aligned balance separate from account detail. Do not infer a
combined return or transfer from different observations. If no account advances,
leave the previous publication in place.

The overview, direct holdings and MaxAI citations use the same aligned balance.
On a partial refresh, retain total value, cash, invested value and, when
available, unrealised P&L from the latest complete observation across live
and reconciled snapshots. Keep its own observation time with the totals so
partial updates and publication order cannot move that time forward.
When live and reconciled reads overlap, use the last fetch time in each
complete set to select one set for all four figures.
Individual accounts still show their own latest figures. Retained totals
cannot confirm local setup.

Direct holding weights use the total value of all investment accounts
including cash, even when filtering by account. The overview chart uses
invested value only. Omit portfolio weights and the chart when an account is
retained or unavailable, only some accounts have live balances, or position
observations do not match their own account balances. Separate fetch times within a
complete broker snapshot are expected. Selecting an absent account shows
unavailable data. A verified empty account can show zero.

The v2 dashboard lens omits unknown weights. The web client opts into v2
and rejects cached v1 query data. For v1 responses that require numeric
weights, replay one complete aligned publication with the same investment
accounts, including its identifiers, balances and holdings. Require matching
account selections and verify each profile’s environment and account ID
against the raw broker artifacts that supplied its balances. Missing proof
disables replay. The legacy look-through lens follows the same run. A pinned
citation can only use its own publication.

Isolate export download failures and live broker errors per account. A partial
live collection advances only the successful observations. Keep the previous
aligned totals, valuation history and attribution until the accounts align.
An earlier NAV failure still applies to the historical series. It cannot
discard a subsequent live observation or replace that collection's errors.

Only a fresh verified broker fetch can satisfy a pending reconciliation.
The observation must predate the job start and the fetch must cover its time.
After partial success, retry checks still bound to that job using the same
backoff as a failed job. A newer verified live observation, or a different
verified artifact at the same instant, replaces the pending request.
