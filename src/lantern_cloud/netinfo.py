"""Network snapshot for lantern heartbeat pings (Raspberry Pi OS Bookworm / NetworkManager).

Drop into lantern/src/lantern_cloud/netinfo.py and add to each ping payload:

    from lantern_cloud.netinfo import get_network_info
    payload["net"] = get_network_info()

Reports the NetworkManager *profile name* ("participant-wifi" / "deployer-laptop"),
not the SSID: home SSIDs are often a family name or street address, and the
profile name tells you everything you need for maintenance.

Run standalone to check:  python -m lantern_cloud.netinfo
"""
from __future__ import annotations

import json
import re
import socket
import subprocess


def _run(cmd: list[str], timeout: float = 5.0) -> str:
    try:
        return subprocess.run(cmd, capture_output=True, text=True,
                              timeout=timeout, check=True).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def get_network_info(iface: str = "wlan0") -> dict:
    """Best-effort snapshot; every field may be None. Never raises."""
    info = {
        "hostname": socket.gethostname(),
        "connection": None,   # NM profile name currently active on iface
        "ip": None,           # local IPv4 on iface
        "signal_pct": None,   # NM signal quality 0-100
        "rssi_dbm": None,     # raw RSSI from iw, if available
        "freq_mhz": None,
    }

    # -t terse, -e no: no escaping. Lines look like "GENERAL.CONNECTION:participant-wifi"
    out = _run(["nmcli", "-t", "-e", "no", "-f", "GENERAL.CONNECTION,IP4.ADDRESS",
                "device", "show", iface])
    for line in out.splitlines():
        key, _, val = line.partition(":")
        if key == "GENERAL.CONNECTION" and val and val != "--":
            info["connection"] = val
        elif key.startswith("IP4.ADDRESS") and val and info["ip"] is None:
            info["ip"] = val.split("/", 1)[0]

    out = _run(["nmcli", "-t", "-e", "no", "-f", "IN-USE,SIGNAL,FREQ",
                "device", "wifi", "list", "ifname", iface, "--rescan", "no"])
    for line in out.splitlines():
        parts = line.split(":")
        if len(parts) >= 3 and parts[0] == "*":
            if parts[1].isdigit():
                info["signal_pct"] = int(parts[1])
            m = re.match(r"(\d+)", parts[2])
            if m:
                info["freq_mhz"] = int(m.group(1))
            break

    m = re.search(r"signal:\s*(-?\d+)\s*dBm", _run(["iw", "dev", iface, "link"]))
    if m:
        info["rssi_dbm"] = int(m.group(1))

    return info


if __name__ == "__main__":
    print(json.dumps(get_network_info(), indent=2))
