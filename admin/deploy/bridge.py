"""Install or update only the signed-in user's loopback diagnostic relay."""

import ipaddress
import os
import plistlib
import sys
from pathlib import Path

ips = [str(ipaddress.ip_address(ip)) for ip in sys.argv[1:]]
if not ips:
    raise ValueError("supply the probe tailnet addresses")
label = "co.engramai.trading-max.diagnostic-bridge"
destination = Path.home() / "Library/LaunchAgents" / f"{label}.plist"
root = Path(__file__).resolve().parents[1]
entry_point = root / "trading_max_admin/bridge.py"
if not entry_point.is_file():
    raise ValueError("unpacked release required")
spec = {
    "Label": label,
    "ProgramArguments": [sys.executable, "-EBs", "-m", "trading_max_admin.bridge"],
    "WorkingDirectory": str(root),
    "EnvironmentVariables": {"PROBE_IPS": ",".join(ips)},
    "KeepAlive": True,
    "RunAtLoad": True,
    "ThrottleInterval": 10,
}
os.umask(0o077)
destination.with_suffix(".new").write_bytes(plistlib.dumps(spec))
destination.with_suffix(".new").replace(destination)
