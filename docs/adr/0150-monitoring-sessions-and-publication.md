# ADR-0150 · Use regular OTC sessions and bounded publication grace

Accepted.

Use XNYS for the regular session of recognised OTC Markets venues. The
[FINRA OTC Reporting Facility guide](https://www.finra.org/sites/default/files/2025-07/TRAQS_ORF_User_Guide_v3.1.pdf)
defines 09:30–16:00 Eastern market hours. The published
[FINRA holiday schedule](https://www.finra.org/filing-reporting/orf/orf-holiday-calendar)
agrees with [NYSE closures](https://www.nyse.com/trade/hours-calendars)
for the remaining 2026 holidays and 2027 full-day closures. Recheck this
choice if the schedules diverge. A US region alone supplies no venue.
When all failing quote lines lack session coverage, report partial coverage.

Thin trading and delayed publication can leave gaps between OTC prints.
Accept the latest current-session quote for up to two hours on recognised
US OTC venues, including for price alerts. Keep polling and reporting fetch
failures on the usual schedule. Other venues keep their existing age limits.

Market and technical checks count a held fund once under its published
listing when the symbol identifies one holding identity and its ISIN and
MIC agree. Keep independent watchlist symbols and ambiguous rows intact.

For previously successful data, allow 900 seconds for reconciliation,
performance and scheduled market, technical and fundamental datasets.
Full reconciliation took 688–740 seconds and queued performance finished
761 seconds after the slot. Allow 90 seconds on the separate live queue
after observing a 32-second refresh. Only a queued or running scheduled job
qualifies. Both the scheduled slot and the data deadline bound the delay.
Starting execution does not restart it. Failure removes the allowance.
