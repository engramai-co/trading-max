# ADR-0147: Bind Connected AI to one confirmed workspace

## Status

Accepted

## Context

External agents such as Muse need access to published portfolio facts while
the browser is closed. The Hub must keep its existing loopback listener and
keep broker credentials and account balances local.

## Decision

Connected AI is off by default. After device approval, the Hub maintains an
outbound WebSocket over TLS to the hosted [Max Connect gateway](https://connect.tradingmax.engramai.co/).
The gateway handles agent authorisation and relays requests and replies.
No inbound port is opened. Management requires local loopback access even
for a personal tailnet deployment. Admission under [ADR-0140](0140-device-sessions.md)
alone does not grant remote management of this link.

Bind the link to the resolved state root, state instance ID and credential
service. Local workspaces require confirmed Trading 212 account fingerprints
matching the latest sync. Managed workspaces require explicit confirmation
of a publication and bind broker identities and credential revisions with
an HMAC keyed by the Hub API token. Recheck credentials on restore and the
binding on each call. Keep the machine token in the OS credential manager
and its reference in the single local link row.

Restrict grants to `portfolio.read` and disclosure to `ratios`. Return
selected facts from retained publications and reject private or monetary
facts. Keep at most 4,096 rows in `connected_ai_evidence` so verification
can replay a disclosed fact only for its link and retained publication.

For all-account reads, withhold direct weights, direct exposure and projected
trade weights when the [published balances](0139-partial-account-publication.md)
are retained or an account is retained or unavailable. Report
`account_balances_not_aligned`. Single-account readings and independent facts
such as trade dates remain available.

Install `max-connector` from the [GitHub Release wheel](https://github.com/engramai-co/max-connector/releases/download/python-v0.2.0/max_connector-0.2.0-py3-none-any.whl)
via `tool.uv.sources` with the SHA-256 pinned in `uv.lock`.

## Consequences

Fresh installs depend on release asset availability. Restore runs in the
background so credential prompts cannot block Hub startup. Offline erase
can delete the local token when its reference is readable. Disconnect online
first to revoke the gateway link.
