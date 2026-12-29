# ADR-0151 · Export aggregate latency and settled model usage

Accepted.

The optional performance object on the authenticated admin state read contains
only a random API instance ID, UTC epoch hour, group names, aggregate counts,
histograms and model usage. No account, portfolio value, ticker, route parameter,
request body, error text or job ID crosses this boundary.

Count response starts in the current UTC hour and preceding 47 hours. Exclude
/admin/v1/*, /health, /ready and /v1/browser-events. Match templates in order
under /v1 unless noted.

| Group | Prefixes |
| --- | --- |
| stream | assistant/chat, assistant/roles/, research/{ticker}/valuation-draft |
| holdings | dashboard/etfs |
| overview | dashboard |
| analysis | analysis, artifacts |
| review | snapshots |
| research | research, /v2/research, valuation, watchlist, securities |
| sectors | sectors, indices |
| settings | settings, device-sessions, profile, local-workspace |
| jobs | job, refresh, alerts, imports |
| other | Remaining routes including non-streaming assistant operations |

MaxAI and draft streams measure time to headers, excluding generation after
that point. API rows hold hours ago, requests, 5xx and inclusive upper bins
50, 100, 250, 500, 1000, 2500, 5000, 10000, 30000 ms plus overflow.
Replace per instance, hour and group, summing instances on read. A restart
loses only increments since the last successful probe (normally two minutes).
Do not persist API samples in the Hub.

The weekly digest reports 5xx responses and total requests for each affected
group regardless of the latency sample threshold. A 5xx rules out an all-clear
summary. These counts establish neither downtime nor an incident duration.

Read completed jobs over the same hours by scope/trigger and finish hour.
Count interrupted jobs separately from failures by including them only in
the total. Missing starts supply no timings. Rows begin with hours ago,
total and failed, followed by nonempty bins encoded as count × 10 plus
zero-based index, negated for queue time. This keeps 56 scope/trigger pairs
per hour within the synthetic response budget. Both histograms use 10, 30,
60, 120, 300, 600, 900, 1800 seconds and overflow.

Use the ledger's UTC dates (today and seven preceding days), provider and
model names, settled request counts, input and output tokens and nano USD.
Null input tokens denote unsettled reservations. Subscription logins can
record zero cost. The admin stores the UTC report date with blank provider and
model to distinguish a successful eight-day read from unavailable history.
The admin date marker relies on the Hub withholding the entire performance
object unless both the jobs and ledger reads succeed.

Expand each marker across its eight UTC dates in both seven-day windows.
Count each covered date once, including dates with zero settlements. Show
subtotals and coverage for partial weeks. Compare model costs only when both
windows cover seven dates, so a fully observed zero baseline is valid.

Compare queue and runtime p95 independently. Flag a higher bucket only with
at least three timed jobs in each seven-day window. The optional `unsettled`
map counts only positive-cost reservations by UTC date in the same ledger
snapshot, omitting zero days and all reservation amounts. Limits include
reservations, while displayed spending includes only settlements. Replace
the eight days of counts on each successful read using blank provider and
model key `unsettled`, separate from the coverage marker.
