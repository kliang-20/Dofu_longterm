#!/usr/bin/env bash
# deploy_wifi.sh — test the participant's Wi-Fi from the robot, then come back to the
# deployer hotspot to report. Works even if their router isolates clients (laptop can't
# reach the robot on their network), because you read the result over the hotspot.
#
# Run ON THE ROBOT, over SSH, while it is connected to the deployer hotspot:
#
#   sudo ./deploy_wifi.sh participant "Participant SSID"   # save Wi-Fi, test it, return to hotspot
#   STAY=1 sudo ./deploy_wifi.sh participant "SSID"       # same, but stay on their Wi-Fi after success
#   sudo ./deploy_wifi.sh status                           # current network, IP, signal, last log lines
#   sudo ./deploy_wifi.sh forget                           # end of study: delete participant Wi-Fi
#
# Assumes Raspberry Pi OS Bookworm (NetworkManager) and that the hotspot profile from
# bench setup Phase E exists. Override names with env vars if yours differ:
#   MAINT_CON=deployer-laptop PART_CON=participant-wifi IFACE=wlan0
# Hidden participant SSID: HIDDEN=1 sudo ./deploy_wifi.sh participant "SSID"
set -euo pipefail

MAINT_CON="${MAINT_CON:-deployer-laptop}"   # hotspot profile name ([CON_NAME] in Phase E)
PART_CON="${PART_CON:-participant-wifi}"
IFACE="${IFACE:-wlan0}"
MAINT_PRIO=20        # higher = preferred whenever NM chooses a network (boot / reconnect)
PART_PRIO=10
CHECK_TIMEOUT="${CHECK_TIMEOUT:-90}"         # seconds to get online before rolling back
CHECK_URL="${CHECK_URL:-https://firestore.googleapis.com/}"
STATE_DIR=/var/lib/lantern
LOG="$STATE_DIR/wifi_deploy.log"

log() { mkdir -p "$STATE_DIR"; echo "$(date -Is) $*" | tee -a "$LOG" >&2; }

# On success, send the lantern's on-demand "deploy" check-in from the participant's
# network, so the dashboard confirms the whole cloud path. Runs as the robot's user.
send_deploy_checkin() {
  local u="${LANTERN_USER:-}" home py
  if [[ -z "$u" || "$u" == root ]]; then log "deploy check-in skipped (run this script with sudo from the robot's user)"; return 0; fi
  home=$(getent passwd "$u" | cut -d: -f6)
  py="$home/lantern/venv/bin/python"
  if [[ ! -x "$py" ]]; then log "deploy check-in skipped ($py not found)"; return 0; fi
  # shellcheck disable=SC2024  # root (this script) writes its own log on purpose
  if sudo -u "$u" -H env PYTHONPATH="$home/lantern/src" timeout 60 "$py" -m lantern_cloud.heartbeat --deploy >>"$LOG" 2>&1; then
    log "deploy check-in delivered to Firebase"
  else
    log "deploy check-in FAILED (details above in this log); Wi-Fi itself is fine"
  fi
}
die() { echo "ERROR: $*" >&2; exit 1; }

need_root() { [[ $EUID -eq 0 ]] || die "run with sudo"; }

con_exists() { nmcli -t -f NAME con show | grep -Fxq "$1"; }

wlan_ip() { ip -4 -o addr show "$IFACE" 2>/dev/null | awk '{print $4}' | cut -d/ -f1 | head -1; }

online() {
  # Any HTTP response from Firestore (even 404) means DNS + routing + TLS work.
  local code
  code=$(curl -s -o /dev/null -m 5 -w '%{http_code}' "$CHECK_URL" || true)
  [[ -n "$code" && "$code" != "000" ]]
}

preflight() {
  systemctl is-active --quiet NetworkManager || die "NetworkManager is not running (is this Bookworm?)"
  con_exists "$MAINT_CON" || die "hotspot profile '$MAINT_CON' not found. Do bench setup Phase E, or set MAINT_CON=<name>.
Saved profiles:
$(nmcli -t -f NAME,TYPE con show)"
  if command -v iw >/dev/null && iw reg get 2>/dev/null | grep -q 'country 00'; then
    echo "WARNING: Wi-Fi country not set (some channels disabled). Fix: sudo raspi-config nonint do_wifi_country US" >&2
  fi
}

# Prints "SIGNAL|FREQ|SECURITY" for the strongest AP with this SSID, or nothing.
scan_for() {
  local ssid="$1"
  # SSID last + no escaping, so SSIDs containing ':' still parse.
  nmcli -t -e no -f SIGNAL,FREQ,SECURITY,SSID dev wifi list ifname "$IFACE" --rescan yes 2>/dev/null \
    | awk -F: -v s="$ssid" '{ name=$4; for(i=5;i<=NF;i++) name=name ":" $i; if (name==s) print $1 "|" $2 "|" $3 }' \
    | sort -t'|' -k1,1nr | head -1
}

cmd_participant() {
  local ssid="${1:-}"; [[ -n "$ssid" ]] || die "usage: sudo $0 participant \"SSID\""
  need_root; preflight

  local keymgmt="wpa-psk" sec="" hit=""
  if [[ "${HIDDEN:-0}" == 1 ]]; then
    echo "HIDDEN=1: skipping scan check, assuming WPA2-Personal."
  else
    echo "Scanning for \"$ssid\" from the robot's current spot..."
    hit=$(scan_for "$ssid")
    if [[ -z "$hit" ]]; then
      echo "Not found. Networks the robot can see:" >&2
      nmcli -f SSID,SIGNAL,FREQ,SECURITY dev wifi list ifname "$IFACE" >&2 || true
      die "\"$ssid\" not visible. Check spelling/case, whether it's 5 GHz-only, or rerun with HIDDEN=1."
    fi
    local signal freq
    IFS='|' read -r signal freq sec <<<"$hit"
    echo "Found: signal ${signal}%  ${freq}  security: ${sec:-open}"
    (( signal < 40 )) && echo "WARNING: weak signal (<40%) at this spot. Consider moving the robot or the router before deploying." >&2
    if [[ "$sec" == *802.1X* ]]; then die "enterprise (802.1X) network — not supported by this script yet"; fi
    if [[ -z "$sec" || "$sec" == "--" ]]; then keymgmt="none"
    elif [[ "$sec" == *WPA3* && "$sec" != *WPA2* && "$sec" != *WPA1* ]]; then keymgmt="sae"; fi
  fi

  local psk=""
  if [[ "$keymgmt" != none ]]; then
    read -rsp "Wi-Fi password for \"$ssid\": " psk; echo
    (( ${#psk} >= 8 && ${#psk} <= 63 )) || die "WPA passwords are 8–63 characters (got ${#psk})"
  fi

  con_exists "$PART_CON" && nmcli con delete "$PART_CON" >/dev/null
  local args=(type wifi ifname "$IFACE" con-name "$PART_CON" ssid "$ssid"
    connection.autoconnect no                       # enabled only after the switch succeeds
    connection.autoconnect-priority "$PART_PRIO"
    connection.autoconnect-retries 0                # keep retrying forever after router outages
    802-11-wireless.powersave 2                     # Pi Wi-Fi power save causes dropouts
    ipv4.method auto ipv6.method auto)
  [[ "${HIDDEN:-0}" == 1 ]] && args+=(802-11-wireless.hidden yes)
  [[ "$keymgmt" != none ]] && args+=(wifi-sec.key-mgmt "$keymgmt" wifi-sec.psk "$psk")
  nmcli con add "${args[@]}" >/dev/null
  unset psk

  # Hotspot stays preferred, so turning it on + rebooting always gets you back in.
  nmcli con modify "$MAINT_CON" connection.autoconnect yes connection.autoconnect-priority "$MAINT_PRIO"

  log "profile '$PART_CON' saved for SSID \"$ssid\" (key-mgmt $keymgmt); starting detached test"
  # Run the switch outside this SSH session so it survives the disconnect.
  systemd-run --quiet --collect --unit="lantern-wifi-switch-$(date +%s)" \
    --setenv=STAY="${STAY:-0}" --setenv=LANTERN_USER="${SUDO_USER:-}" \
    "$(readlink -f "$0")" __switch

  local back=$((CHECK_TIMEOUT * 2 / 60 + 1))
  if [[ "${STAY:-0}" == 1 ]]; then
    cat <<EOF

Switch started (STAY=1). SSH drops in a few seconds. If it fails, the robot returns
to the hotspot within ~$back min; reconnect and run: sudo $0 status
EOF
  else
    cat <<EOF

Test started. SSH drops in a few seconds — keep the hotspot ON and the laptop on it.
Within ~$back min the robot comes back to the hotspot at its usual .1XX address.
Reconnect and run:  sudo $0 status
  SUCCESS -> turn the hotspot off; the robot moves to "$ssid" on its own.
  FAIL    -> the log says why; fix and rerun.
EOF
  fi
}

cmd___switch() {
  sleep 3   # let the SSH session print the instructions above
  log "bringing up '$PART_CON'"
  if nmcli --wait "$CHECK_TIMEOUT" con up "$PART_CON" >>"$LOG" 2>&1; then
    local t=0
    until online; do
      (( t >= CHECK_TIMEOUT )) && break
      sleep 5; t=$((t + 5))
    done
    if online; then
      nmcli con modify "$PART_CON" connection.autoconnect yes
      local sig
      sig=$(nmcli -t -e no -f IN-USE,SIGNAL dev wifi list ifname "$IFACE" --rescan no | awk -F: '$1=="*"{print $2}')
      log "SUCCESS on '$PART_CON': ip=$(wlan_ip) signal=${sig:-?}% firestore reachable"
      send_deploy_checkin
      if [[ "${STAY:-0}" != 1 ]]; then
        log "returning to '$MAINT_CON' to report; turn the hotspot off to hand over"
        nmcli --wait 30 con up "$MAINT_CON" >>"$LOG" 2>&1 \
          || log "hotspot not reachable; staying on '$PART_CON' (fine)"
      fi
      return 0
    fi
    log "FAIL: associated but no internet within ${CHECK_TIMEOUT}s (ip=$(wlan_ip))"
  else
    log "FAIL: could not associate (wrong password? out of range?)"
  fi
  log "rolling back to '$MAINT_CON'"
  nmcli --wait 30 con up "$MAINT_CON" >>"$LOG" 2>&1 \
    || log "hotspot not reachable either; NetworkManager will keep auto-trying both profiles"
}

cmd_status() {
  echo "== Active connection";  nmcli -f NAME,DEVICE,TYPE con show --active
  echo "== $IFACE IPv4";        echo "${IFACE}: $(wlan_ip || true)"
  echo "== Signal";             nmcli -f IN-USE,SSID,SIGNAL,FREQ dev wifi list ifname "$IFACE" --rescan no | awk 'NR==1 || $1=="*"'
  echo "== Profile priorities"; nmcli -f NAME,AUTOCONNECT,AUTOCONNECT-PRIORITY con show | grep -E "NAME|$MAINT_CON|$PART_CON|preconfigured" || true
  echo "== Internet";           online && echo "firestore reachable" || echo "NOT reachable"
  echo "== Last log lines";     tail -8 "$LOG" 2>/dev/null || echo "(no log yet)"
}

cmd_forget() {
  need_root
  if con_exists "$PART_CON"; then
    nmcli con delete "$PART_CON"
    log "participant profile '$PART_CON' deleted (password removed from /etc/NetworkManager/system-connections)"
  else
    echo "No '$PART_CON' profile — nothing to delete."
  fi
}

case "${1:-}" in
  participant) shift; cmd_participant "$@" ;;
  status)      cmd_status ;;
  forget)      cmd_forget ;;
  __switch)    cmd___switch ;;
  *) grep '^#' "$0" | sed 1d; exit 1 ;;
esac
