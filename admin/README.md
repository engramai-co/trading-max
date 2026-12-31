# Trading Max Admin

Admin 0.2.0 runs on Python 3.12 without Node, Hub imports or runtime dependencies.
A two-minute systemd timer updates SQLite. A read-only web process serves a
Chinese dashboard. The first item explains the likely impact and the next check.
Loss of visibility takes precedence over old reports. Confirmed outages come
before degraded sources. Among comparable problems, account and service
failures and price alerts come before research data. Expand a row to see its
diagnostic key and timestamps in Taipei time. The trend shows the last 24 hours
or seven Taipei dates including today. Bars count incident starts. Expand for
recoveries and probe gaps per interval. Stripes mark incomplete checks, not
service downtime. During partial checks the dashboard separates older alerts
from issues confirmed in this round and shows each pending alert's last confirmation.

The dashboard and weekly email count budget refusals, failed turns and
unrecovered tool failures as single events. Only a successful retry counts
as a MaxAI recovery. Refusals are deduplicated per budget period. The probe
removes superseded restart IDs and replays retained Hub history once on upgrade.
An interrupted replay keeps the old cursor and retries from the beginning.

During upgrades the dashboard can still show incidents from an older database.
It omits stale price counts until the probe creates their table.

The dashboard lists the eight most recent sensitive Settings changes in 30
days. The weekly email counts each change type in the previous London week.
Older Hubs omit `settingsChanges` on `/admin/v1/issues`, shown as unknown.
Deploy admin first so the probe can read changes before advancing its cursor.
See [ADR-0159](../docs/adr/0159-settings-changes.md).

Performance history retains 30 days of optional admin state aggregates.
Hourly API p95 uses the upper edge of each latency bucket. Streams measure
response start. Compare p95 for API responses, time in the Worker queue and
Worker runtime separately. A higher bucket triggers an alert with at least
20 API or 3 Worker samples per group in each week. Daily spending shows
unsettled request counts separately when available. Settled costs flag
increases of at least 25% and $1 per provider/model only when both weeks
cover all seven UTC dates. Empty dates in a successful eight-day ledger
read count as zero. Partial weeks show a subtotal and the number of covered
dates. Missing history stays unknown.
The digest uses London weeks for latency and corresponding
Monday–Sunday UTC dates for spending. It lists 5xx counts and observed request
totals for each affected API group, even when latency is unchanged. Any 5xx
rules out a quiet-week summary. See [ADR-0151](../docs/adr/0151-performance.md).

The disk chart shows sampled free space on the Hub data volume for seven
Taipei dates. Gaps over six minutes break the line. Expand to see observed
daily lows. The separate application breakdown compares the first and last
[complete directory measurements](../docs/operations/storage-maintenance.md#live-disk-readings)
in the period. Repeated timestamps count once. Samples expire after 30 days.

The private disk panel shows the age of the last verified recovery point.
The probe subtracts `recoveryPointAgeSeconds` from the Hub evaluation time.
Missing or disabled backup reports and stale probes show `未知`. The
[Hub provider](../docs/operations/storage-maintenance.md#verified-recovery-points)
must supply a verified capture before an age is available.

All units ship from the same pinned repository revision, separate
from Hub releases. Run the checks in [AGENTS.md](AGENTS.md).

## Installation

Use only a private tailnet. Leave public forwarding disabled. The bridge accepts
only the probe addresses on two diagnostic reads. The Hub authenticates the
read-only bearer. Serve replaces forwarded identity and source headers. Only
loopback listeners may trust these headers. The dashboard also requires HTTP
Basic user `admin` and a separate random password.

1. Copy `src/trading_max_admin` and `deploy` into a fresh revision directory on
   both machines. Use a raw commit ID for the directory name. On macOS run
   `python3.12 deploy/bridge.py <probe-ipv4> <probe-ipv6>`, then bootstrap the
   generated LaunchAgent in the Hub owner's GUI session. Map **only** the
   additional Serve HTTPS port 8443 to `http://127.0.0.1:18421`.
2. On Linux use a locked system account `tm-admin` without a login shell.
   Put the root-owned revision in `/opt/trading-max-admin/releases/<commit>`.
   Give only that account access to `/var/lib/trading-max-admin` (0700).
   Set `HUB_HOST` (Mac tailnet DNS name) and `OWNER_LOGIN` (owner's Serve
   login) in root-only `/etc/trading-max-admin/monitor`.
3. Pipe only the token from [credential issuance](../docs/operations/admin-credentials.md)
   over SSH to `systemd-creds encrypt --name=hub - /etc/credstore.encrypted/tm-hub`.
   Do not replace an existing credential. Pipe a random password separately to
   `systemd-creds encrypt --name=dashboard - /etc/credstore.encrypted/tm-dashboard`.
   Keep raw credentials in memory only. Run `deploy/activate <commit>` as root.
4. Map the separate VPS Serve HTTPS port 8443 to `http://127.0.0.1:18422`.
   Verify the existing sites, unauthenticated rejection, authorized page, and
   two consecutive rounds. The dashboard shows loss of visibility for a failed
   read, mismatched round or data older than six minutes. It retains the last
   confirmed issues. A failed connection cannot distinguish power loss from a
   network outage. A relay response can identify a service failure.

Each service has a 128 MiB memory limit. Each writer limits SQLite to 16,384
pages (64 MiB at 4 KiB) and each output file to 64 MiB. Thirty days of closed
incidents and gaps are kept. The web process cannot write to the state path.

## Optional heartbeat checks

Leave the drop-in absent until the owner configures two hosted Healthchecks.io
checks (two minutes plus four minutes of grace, email only). In a private
terminal pipe each UUID ping URL from a hidden prompt into systemd-creds with
names `hc-hub` and `hc-page` and destinations `/etc/credstore.encrypted/tm-hc-hub`
and `/etc/credstore.encrypted/tm-hc-page`. Install `deploy/healthchecks.conf`
under `/etc/systemd/system/trading-max-probe.service.d/`, then daemon-reload.
The first check reports coherent Hub reads. The second reports successful
readback even when the Hub is down. Only empty POST requests leave the VPS.

## Weekly summary email

Activation enables a persistent Monday 09:00 Europe/London timer. Without
the encrypted credential the service skips delivery. The report covers the
previous London Monday through Sunday. The subject describes the week at
close. HTML and plain text share the same daily counts and private link.
Stale price counts use the last confirmation before the London cutoff.
The dashboard shows the latest count. If the earlier count is unavailable,
the email omits it. Coverage expires six minutes after the earlier of the
probe read and Hub evaluation, even when the probe keeps reading the same round.
Disk figures compare the first and last readings within that London week.
They include the lowest observed free space and the largest directory increase.
In both views, `*` marks counts from incomplete observations and `—` means
unknown. A zero indicates complete observation with no recorded event.
The report counts all new, recovered and unconfirmed events, highlights up to four
open issues and two lost ones, groups the three most common recoveries
and reports monitoring gaps separately. Earlier degraded or unknown
runtime checks remain visible after recovery. A quiet, observed week still
sends 上周未发现异常 from `no-reply@notify.engramai.co`.

1. Set `DASHBOARD_URL` to the dashboard's private Serve address (https, port 8443),
   for example `https://ops.example.test:8443/`, and `REPORT_TO` to one test
   mailbox in root-only
   `/etc/trading-max-admin/monitor`.
2. Create a send-only Resend key restricted to `notify.engramai.co`. In a
   private Bash terminal substitute the VPS SSH alias, then enter the key
   at the hidden prompt. Use a new credential path only on first setup.

   ```bash
   (IFS= read -rs -p 'Resend key: ' key && printf '%s' "$key" | ssh root@vps 'systemd-creds encrypt --name=resend - /etc/credstore.encrypted/tm-resend')
   ```

3. Run `systemctl start trading-max-weekly.service` twice on OVH. Verify one
   delivery in the inbox and none in spam, then change `REPORT_TO` to the
   owner. The test uses that week's delivery. The owner gets the next report.

Resend receives the ISO week as its idempotency key. After success the
`weekly_reports` row blocks repeat sends. On failure check delivery before
one manual retry. A missing receipt write can lead to one duplicate after
Resend's idempotency window. There is no automatic retry.

## Rollback

Before switching back, run `systemctl disable --now trading-max-weekly.timer`
and `systemctl stop trading-max-weekly.service`. Stop the probe timer, probe
and web service. Keep the live `ops.db`. The previous revision ignores the
added table. Restoring `/opt/trading-max-admin/previous.db` would discard
new probe history and delivery records. Use the **previous revision's**
`deploy/activate <commit>` with the commit named by the `previous` symlink.

On Mac unload the bridge and bootstrap the prior revision using the same
addresses. On the first install disable only the two new 8443 mappings and
units if rollback is necessary. Never reset Serve or revoke unrelated credentials.
