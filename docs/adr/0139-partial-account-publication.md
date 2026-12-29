# 0139 · Partial account publication

Publish the working accounts and per-account valuation times, status and error
codes in one manifest. Carry over a failed account's last verified values, never
its new unverified overlays. A first valuation needs a verified broker snapshot.
A first partial sync can be retried without treating a missing account as zero.

Keep the last aligned balance separate from account detail. Do not infer a
combined return or transfer from different observations. If no account advances,
leave the previous publication in place.

Current and cited direct holdings use the same aligned invested balance.
Weights use the total value of all investment accounts including cash, even
when filtering by account. Omit weights when an account is retained or
unavailable, only some accounts have live balances, or position observations
do not match their own account balances. Separate fetch times within a
complete broker snapshot are expected. Selecting an absent account shows
unavailable data. A verified empty account can show zero.
