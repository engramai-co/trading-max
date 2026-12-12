# Trading Max Admin

Admin 0.2.0 runs on Python 3.12 without Node, Hub imports or runtime dependencies.
A two-minute systemd timer updates SQLite. A read-only web process serves a
Chinese dashboard. Both ship from the same pinned repository revision, separate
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

Each service has a 128 MiB memory limit. The writer limits SQLite to 16,384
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

## Rollback

Activation snapshots the previous SQLite database to
`/opt/trading-max-admin/previous.db` before switching releases. Stop the timer,
probe and web service. Restore the snapshot using owner `tm-admin` and mode 0600
if the schema changed. Activate the revision recorded by the `previous` symlink.
On Mac unload the bridge and bootstrap the prior revision using the same
addresses. On the first install disable only the two new 8443 mappings and
units if rollback is necessary. Never reset Serve or revoke unrelated credentials.
