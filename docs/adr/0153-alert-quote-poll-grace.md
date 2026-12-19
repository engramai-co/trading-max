# ADR-0153 · Allow time to publish alert quotes

Accepted.

The [alert monitor](../../hub/api/trading_max_api/alert_monitor.py) waits
30 seconds after each cycle. A new fetch is eligible one interval after
the previous attempt completed. A deadline at that instant leaves no time
to wake, fetch and publish. On 18 December 2026, 53 of 60 stale episodes
cleared in one 30-second diagnostic round and seven in two. Consecutive
alerts often began 330 or 930 seconds apart for 300 or 900 second polls.

Give held and watchlist [quote freshness](../../hub/api/trading_max_api/freshness.py)
up to 90 seconds past the due time, capped at one poll interval. This covers
the longest observed recovery plus one round of sampling uncertainty.
The deadline stays anchored to the previous success. Explicit failures
still count immediately. Quote validity for triggering alerts is unchanged.
