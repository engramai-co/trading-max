# ADR-0149 · Suspend returns on unsourced negative positions

Accepted.

[ADR-0018](0018-trading212-broker-sync-and-reconciliation.md) lets a rolling
export reconcile live holdings even when it includes only the closing sale of
a prior holding. A zero ending balance cannot establish the opening quantity
or cost.

Replay the consolidated Invest and ISA exports in UTC order by ISIN, falling
back to ticker. Include earlier purchases and split legs. A balance below
−0.0000001 shares at any event, even within one day, leaves the security's
basis unverified from that event. Carry the signed balance through later
purchases. Keep broker valuations and other holdings' costs.

Use the existing unavailable state for affected campaigns and aggregates.
Set daily performance status to `unsourced_negative_position` and withhold
returns until a fresh replay establishes the source. Rebuild prior NAV
versions on refresh. CFD short sales use their own ledger.
