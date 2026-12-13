# 0139 · Partial account publication

Publish the working accounts and per-account valuation times, status and error
codes in one manifest. Carry over a failed account's last verified values, never
its new unverified overlays. A first valuation needs a verified broker snapshot.
A first partial sync can be retried without treating a missing account as zero.

Keep the last aligned balance separate from account detail. Do not infer a
combined return or transfer from different observations. If no account advances,
leave the previous publication in place.
