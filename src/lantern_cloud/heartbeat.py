"""
Lantern cloud heartbeat
-----------------------
Sends two check-ins a day from each robot to Firestore:

  morning  — at `morning_time` (default 07:05), reporting system health and
             whether yesterday's macro session was completed
  night    — at `night_time` (default 23:55), reporting whether the participant
             completed the macro (full) session today

Design notes
  * Runs as its own node under tools/launch.py, so network trouble can never
    stall the brain.
  * A check-in is *snapshotted* when it becomes due and put in an outbox on
    disk. The outbox is retried every `retry_s` until it is delivered, so a
    night check-in sent late (Wi-Fi down at 23:55) still reports the 23:55 state.
  * Firestore doc IDs are deterministic ("2026-10-28_night"), so retries never
    create duplicates.
  * If the robot boots after a slot's time, that day's slot is still sent and
    marked `late: true`. Past days are not back-filled; the morning check-in
    carries yesterday's macro result so a missed night check-in is recoverable.
  * Macro completion comes from data/deployment_state.json, which the
    orchestrator only writes when a full session finishes without being
    cancelled.
  * Only uses the standard library + psutil (already a dependency).

  * Meditation sessions: MeditationSession writes start/end lines to a local
    journal (lantern_cloud/session_journal.py); each tick uploads new lines to
    robots/{dev}/sessions/{doc_id} through the same on-disk outbox. Session
    writes stay in order; a failing session write never holds up check-ins.

Run on its own for a one-off test check-in:
    python -m lantern_cloud.heartbeat --test
On-demand "deploy" check-in (deployment day, after joining participant Wi-Fi):
    python -m lantern_cloud.heartbeat --deploy
"""
from __future__ import annotations

import argparse
import getpass
import json
import logging
import os
import random
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Optional

import psutil

from lantern_common.config import load
from lantern_common.version import software_version
from lantern_cloud import session_journal
from lantern_cloud.netinfo import get_network_info

log = logging.getLogger("lantern.cloud")

SW_VERSION = software_version()   # git commit this checkout is on
TICK_S = 30
PRUNE_DAYS = 14

# Nodes started by tools/launch.py that we expect to be running.
EXPECTED_NODES = {
    "servo": "lantern_actuators.servo",
    "vibe": "lantern_actuators.vibe",
    "speaker": "lantern_actuators.speaker",
    "touch": "lantern_sensors.touch",
    "hold": "lantern_sensors.hold",
    "radar": "lantern_sensors.radar",
    "brain": "lantern_brain.orchestrator",
    "logging": "lantern_logging.supervisor",
}


def _expand(p: str) -> Path:
    return Path(os.path.expanduser(p))


# ──────────────────────────── configuration ────────────────────────────

class CloudConfig:
    def __init__(self):
        cfg = load("cloud") or {}
        orch = load("orchestrator") or {}
        logging_cfg = load("logging") or {}

        self.enabled: bool = bool(cfg.get("enabled", True))
        self.credentials = _expand(cfg.get("credentials", "~/lantern/firebase.json"))
        mh, mm = str(cfg.get("morning_time", "07:05")).split(":")
        self.morning_hour, self.morning_minute = int(mh), int(mm)
        hh, mm = str(cfg.get("night_time", "23:55")).split(":")
        self.night_hour, self.night_minute = int(hh), int(mm)
        self.retry_s: int = int(cfg.get("retry_s", 300))
        self.late_grace_min: int = int(cfg.get("late_grace_min", 15))

        self.nudge_hours = list(orch.get("nudge_hours", [15]))

        data_dir = _expand(logging_cfg.get("data_dir", "~/lantern/data"))
        self.data_dir = data_dir
        self.deployment_state = data_dir / "deployment_state.json"
        self.heartbeat_state = data_dir / "heartbeat_state.json"

        mqtt = load("mqtt") or {}
        self.mqtt_host = mqtt.get("host", "localhost")
        self.mqtt_port = int(mqtt.get("port", 1883))

    def slot_times(self, day: date) -> dict[str, datetime]:
        morning = datetime(day.year, day.month, day.day, self.morning_hour, self.morning_minute)
        night = datetime(day.year, day.month, day.day, self.night_hour, self.night_minute)
        return {"morning": morning, "night": night}


# ──────────────────────────── Firestore client ────────────────────────────

def to_firestore(v: Any) -> dict:
    """Encode a Python value as a Firestore REST `Value`."""
    if v is None:
        return {"nullValue": None}
    if isinstance(v, bool):
        return {"booleanValue": v}
    if isinstance(v, int):
        return {"integerValue": str(v)}
    if isinstance(v, float):
        return {"doubleValue": v}
    if isinstance(v, str):
        return {"stringValue": v}
    if isinstance(v, datetime):
        return {"timestampValue": v.astimezone().isoformat()}
    if isinstance(v, (list, tuple)):
        return {"arrayValue": {"values": [to_firestore(x) for x in v]}}
    if isinstance(v, dict):
        return {"mapValue": {"fields": {str(k): to_firestore(x) for k, x in v.items()}}}
    return {"stringValue": str(v)}


class FirestoreClient:
    """Minimal Firestore REST client authenticated as a Firebase Auth user."""

    def __init__(self, creds_path: Path):
        with open(creds_path) as f:
            c = json.load(f)
        self.project_id: str = c["project_id"]
        self.api_key: str = c["api_key"]
        self.email: str = c["email"]
        self.password: str = c["password"]
        self._token: Optional[str] = None
        self._token_exp = 0.0
        self._db = f"projects/{self.project_id}/databases/(default)/documents"

    @staticmethod
    def _post(url: str, body: dict, token: Optional[str] = None) -> dict:
        req = urllib.request.Request(
            url, data=json.dumps(body).encode(), method="POST",
            headers={"Content-Type": "application/json",
                     **({"Authorization": f"Bearer {token}"} if token else {})},
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")[:500]
            raise RuntimeError(f"HTTP {e.code} from {url.split('?')[0]}: {detail}") from None

    def _id_token(self) -> str:
        if self._token and time.time() < self._token_exp - 120:
            return self._token
        r = self._post(
            "https://identitytoolkit.googleapis.com/v1/accounts:signInWithPassword"
            f"?key={self.api_key}",
            {"email": self.email, "password": self.password, "returnSecureToken": True},
        )
        self._token = r["idToken"]
        self._token_exp = time.time() + int(r.get("expiresIn", 3600))
        return self._token

    def write_ping(self, device_id: str, ping: dict) -> None:
        """Atomically write robots/{dev}/pings/{id} and update robots/{dev} summary."""
        ping_id = f"{ping['local_date']}_{ping['slot']}"
        slot = ping["slot"]
        robot_doc = f"{self._db}/robots/{device_id}"
        summary = {
            "device_id": device_id,
            "last_slot": slot,
            "last_ping": ping,
            f"last_{slot}_date": ping["local_date"],
            "morning_time": ping["config"]["morning_time"],
            "night_time": ping["config"]["night_time"],
        }
        writes = [
            {
                "update": {"name": f"{robot_doc}/pings/{ping_id}",
                           "fields": {k: to_firestore(v) for k, v in ping.items()}},
                "updateTransforms": [{"fieldPath": "received_at",
                                      "setToServerValue": "REQUEST_TIME"}],
            },
            {
                "update": {"name": robot_doc,
                           "fields": {k: to_firestore(v) for k, v in summary.items()}},
                "updateMask": {"fieldPaths": [f"`{k}`" if not k.isidentifier() else k
                                              for k in summary]},
                "updateTransforms": [{"fieldPath": "last_received_at",
                                      "setToServerValue": "REQUEST_TIME"}],
            },
        ]
        self._post(
            f"https://firestore.googleapis.com/v1/{self._db}:commit",
            {"writes": writes}, token=self._id_token(),
        )


    def write_session(self, device_id: str, item: dict) -> None:
        """Merge one journal record into robots/{dev}/sessions/{doc_id}.
        On an end record, also update the robot summary's last_session."""
        robot_doc = f"{self._db}/robots/{device_id}"
        # The outbox is JSON on disk, so timestamps are kept as ISO text until now.
        fields = {k: (_parse_ts(v) if k.endswith("_at") and isinstance(v, str) else v)
                  for k, v in item["fields"].items()}
        writes = [{
            "update": {"name": f"{robot_doc}/sessions/{item['doc_id']}",
                       "fields": {k: to_firestore(v) for k, v in fields.items()}},
            "updateMask": {"fieldPaths": list(fields)},
            "updateTransforms": [{"fieldPath": "received_at", "setToServerValue": "REQUEST_TIME"}],
        }]
        if item.get("event") == "end":
            last = {k: fields.get(k) for k in
                    ("type", "status", "end_reason", "started_at", "ended_at", "duration_s", "study_date")}
            last["doc_id"] = item["doc_id"]
            writes.append({
                "update": {"name": robot_doc, "fields": {"last_session": to_firestore(last)}},
                "updateMask": {"fieldPaths": ["last_session"]},
            })
        self._post(f"https://firestore.googleapis.com/v1/{self._db}:commit",
                   {"writes": writes}, token=self._id_token())


def _parse_ts(v: Optional[str]) -> Optional[datetime]:
    try:
        return datetime.fromisoformat(v) if v else None
    except ValueError:
        return None


def session_item(rec: dict) -> Optional[dict]:
    """Turn a journal record into an outbox item for write_session()."""
    ev = rec.get("event")
    if ev not in ("start", "end") or not rec.get("doc_id"):
        return None
    common = {
        "schema_version": rec.get("schema_version", session_journal.SCHEMA_VERSION),
        "session_id": rec.get("session_id"),
        "type": rec.get("type"),
        "study_date": rec.get("study_date"),
        # Version the session ran on (older journal lines lack it: fall back to ours).
        "sw_version": rec.get("sw_version") or SW_VERSION,
    }
    if ev == "start":
        fields = {**common, "status": "in_progress", "trigger": rec.get("trigger"),
                  "base_inflation": rec.get("base_inflation"), "guide_id": rec.get("guide_id"),
                  "started_at": rec.get("started_at")}
    else:
        fields = {**common, "status": rec.get("status"), "end_reason": rec.get("end_reason"),
                  "started_at": rec.get("started_at"),
                  "ended_at": rec.get("ended_at"),
                  "duration_s": rec.get("duration_s"), "cancel_cause": rec.get("cancel_cause"),
                  "bg_music": rec.get("bg_music")}
    fields = {k: v for k, v in fields.items() if v is not None}
    return {"kind": "session", "event": ev, "doc_id": rec["doc_id"], "fields": fields}


# ──────────────────────────── snapshot builders ────────────────────────────

def _read_json(path: Path) -> dict:
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return {}


def session_summary(cfg: CloudConfig, today: date) -> dict:
    """Macro session completion from the orchestrator's deployment_state.json."""
    st = _read_json(cfg.deployment_state)
    times = []
    for s in st.get("session_times", []):
        try:
            times.append(datetime.fromisoformat(s))
        except ValueError:
            pass
    days_with_session = {t.date() for t in times}
    yesterday = today - timedelta(days=1)

    start = None
    try:
        start = date.fromisoformat(st["deployment_start"])
    except Exception:
        pass

    missed = 0
    if start and today not in days_with_session:
        d = today
        while d > start:
            d -= timedelta(days=1)
            if d in days_with_session:
                break
            missed += 1

    today_times = sorted(t for t in times if t.date() == today)
    return {
        "state_file_ok": bool(st),
        "macro_completed_today": today in days_with_session,
        "macro_count_today": len(today_times),
        "macro_times_today": [t.strftime("%H:%M") for t in today_times],
        "macro_completed_yesterday": yesterday in days_with_session,
        "missed_streak_days": missed,
        "deployment_start": start.isoformat() if start else None,
        "deployment_day": (today - start).days + 1 if start else None,
        "total_macro_sessions": len(times),
    }


def _cmd(args: list[str]) -> Optional[str]:
    try:
        return subprocess.run(args, capture_output=True, text=True, timeout=5).stdout.strip() or None
    except Exception:
        return None


def rtc_summary(rtc_dir: Path = Path("/sys/class/rtc/rtc0")) -> dict:
    """DS3231 battery-backed clock: is it there, and does it agree with system time?

    The RTC is what gives a robot the right date after a reboot without internet.
    A flat coin cell or a dead/missing chip shows up here as present=False, a read
    error, or a large drift, before it silently puts data under the wrong day.
    Readable without root via sysfs; since_epoch is the RTC time in seconds.
    """
    if not rtc_dir.exists():
        return {"present": False, "name": None, "drift_s": None, "error": None}
    name = None
    try:
        name = (rtc_dir / "name").read_text().strip()
        rtc_s = int((rtc_dir / "since_epoch").read_text().strip())
        return {"present": True, "name": name, "drift_s": int(rtc_s - time.time()), "error": None}
    except Exception as e:   # e.g. EINVAL when the chip lost power and its time is invalid
        return {"present": True, "name": name, "drift_s": None, "error": str(e)[:120]}


def system_summary(cfg: CloudConfig) -> dict:
    temp = None
    try:
        temp = round(int(Path("/sys/class/thermal/thermal_zone0/temp").read_text()) / 1000, 1)
    except Exception:
        pass
    try:
        disk_free_mb = shutil.disk_usage(cfg.data_dir).free // (1024 * 1024)
    except Exception:
        disk_free_mb = None
    try:
        with socket.create_connection((cfg.mqtt_host, cfg.mqtt_port), timeout=2):
            mqtt_ok = True
    except OSError:
        mqtt_ok = False

    running = set()
    for p in psutil.process_iter(["cmdline"]):
        cl = p.info.get("cmdline") or []
        if "-m" in cl:
            i = cl.index("-m")
            if i + 1 < len(cl):
                running.add(cl[i + 1])
    nodes = {name: (mod in running) for name, mod in EXPECTED_NODES.items()}

    ntp = _cmd(["timedatectl", "show", "-p", "NTPSynchronized", "--value"])
    return {
        "uptime_h": round((time.time() - psutil.boot_time()) / 3600, 1),
        "cpu_temp_c": temp,
        "cpu_pct": round(psutil.cpu_percent(interval=0.5), 1),
        "mem_pct": round(psutil.virtual_memory().percent, 1),
        "disk_free_mb": disk_free_mb,
        "mqtt_ok": mqtt_ok,
        "ntp_synced": None if ntp is None else ntp == "yes",
        "rtc": rtc_summary(),
        "nodes": nodes,
        "nodes_down": [n for n, ok in nodes.items() if not ok],
        "hostname": socket.gethostname(),
    }


def build_ping(cfg: CloudConfig, device_id: str, slot: str,
               scheduled_for: datetime, now: datetime) -> dict:
    today = scheduled_for.date()
    late = (now - scheduled_for) > timedelta(minutes=cfg.late_grace_min)
    offset = now.astimezone().utcoffset() or timedelta(0)
    return {
        "device_id": device_id,
        "slot": slot,
        "local_date": today.isoformat(),
        "scheduled_for": scheduled_for.isoformat(timespec="minutes"),
        "created_at": now.astimezone().isoformat(timespec="seconds"),
        "late": late,
        "tz": time.strftime("%Z"),
        "utc_offset_min": int(offset.total_seconds() // 60),
        "sw_version": SW_VERSION,
        "session": session_summary(cfg, today),
        "system": system_summary(cfg),
        # NetworkManager profile name (e.g. participant-wifi), local IP, signal.
        # Deliberately not the SSID: home network names often identify the household.
        "net": get_network_info(),
        "config": {
            "morning_time": f"{cfg.morning_hour:02d}:{cfg.morning_minute:02d}",
            "nudge_hours": cfg.nudge_hours,
            "night_time": f"{cfg.night_hour:02d}:{cfg.night_minute:02d}",
        },
    }


# ──────────────────────────── scheduler ────────────────────────────

class Heartbeat:
    def __init__(self, device_id: Optional[str] = None):
        self.device_id = device_id or getpass.getuser()
        self.cfg = CloudConfig()
        self.client: Optional[FirestoreClient] = None
        self.state = self._load_state()
        self._next_flush = 0.0

    # persistent state: {"queued": {ping_id: iso}, "sent": {ping_id: iso}, "outbox": [ping,...]}
    def _load_state(self) -> dict:
        st = _read_json(self.cfg.heartbeat_state)
        # The journal only exists from this version on, so starting at 0 never re-sends old data.
        return {"queued": st.get("queued", {}), "sent": st.get("sent", {}),
                "outbox": st.get("outbox", []), "journal_offset": st.get("journal_offset", 0)}

    def _save_state(self) -> None:
        cutoff = (date.today() - timedelta(days=PRUNE_DAYS)).isoformat()
        for k in ("queued", "sent"):
            self.state[k] = {i: t for i, t in self.state[k].items() if i[:10] >= cutoff}
        path = self.cfg.heartbeat_state
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, indent=1))
        tmp.replace(path)

    def _client(self) -> FirestoreClient:
        if self.client is None:
            self.client = FirestoreClient(self.cfg.credentials)
        return self.client

    def enqueue_due(self, now: datetime) -> list[str]:
        """Snapshot any of today's slots that are due and not yet queued."""
        added = []
        for slot, when in self.cfg.slot_times(now.date()).items():
            ping_id = f"{when.date().isoformat()}_{slot}"
            if now >= when and ping_id not in self.state["queued"]:
                ping = build_ping(self.cfg, self.device_id, slot, when, now)
                self.state["outbox"].append(ping)
                self.state["queued"][ping_id] = now.isoformat(timespec="seconds")
                added.append(ping_id)
                log.info("Queued %s check-in%s (macro today=%s)", ping_id,
                         " [late]" if ping["late"] else "",
                         ping["session"]["macro_completed_today"])
        if added:
            self._save_state()
        return added

    def ingest_journal(self) -> int:
        """Move new session-journal lines into the outbox."""
        records, offset = session_journal.read_from(self.state.get("journal_offset", 0))
        added = 0
        for rec in records:
            item = session_item(rec)
            if item:
                self.state["outbox"].append(item)
                added += 1
                log.info("Queued session %s (%s)", item["doc_id"], item["event"])
        if offset != self.state.get("journal_offset"):
            self.state["journal_offset"] = offset
            self._save_state()
        return added

    def flush(self) -> None:
        if not self.state["outbox"]:
            return
        remaining = []
        sessions_blocked = False   # keep session writes in order (start before end)
        for item in self.state["outbox"]:
            is_session = item.get("kind") == "session"
            label = (f"session {item['doc_id']} ({item['event']})" if is_session
                     else f"{item['local_date']}_{item['slot']}")
            if is_session and sessions_blocked:
                remaining.append(item)
                continue
            try:
                if is_session:
                    self._client().write_session(self.device_id, item)
                else:
                    self._client().write_ping(self.device_id, item)
                    self.state["sent"][label] = datetime.now().isoformat(timespec="seconds")
                log.info("Delivered %s", label)
            except FileNotFoundError:
                log.error("Missing credentials file %s — run firebase/provision_robot.py",
                          self.cfg.credentials)
                remaining.append(item)
                sessions_blocked = sessions_blocked or is_session
            except Exception as e:
                log.warning("Delivery of %s failed (will retry): %s", label, e)
                remaining.append(item)
                sessions_blocked = sessions_blocked or is_session
        self.state["outbox"] = remaining
        self._save_state()

    def tick(self, now: Optional[datetime] = None) -> None:
        now = now or datetime.now()
        self.cfg = CloudConfig()  # pick up participant_setup changes without restart
        self.enqueue_due(now)
        if self.ingest_journal():
            self._next_flush = 0.0  # deliver new session records promptly
        if self.state["outbox"] and time.monotonic() >= self._next_flush:
            self.flush()
            if self.state["outbox"]:
                # jittered retry so 20 robots on one router don't retry in lockstep
                self._next_flush = time.monotonic() + self.cfg.retry_s * random.uniform(0.8, 1.2)

    def run_forever(self) -> None:
        if not self.cfg.enabled:
            log.info("Cloud heartbeat disabled in config.yml (cloud.enabled: false)")
            while True:
                time.sleep(3600)
        log.info("Cloud heartbeat for %s: morning=%s night=%s", self.device_id,
                 *[t.strftime("%H:%M") for t in self.cfg.slot_times(date.today()).values()])
        while True:
            try:
                self.tick()
            except Exception:
                log.exception("Heartbeat tick failed")
            time.sleep(TICK_S)

    def send_test(self, slot: str = "test") -> None:
        """Send one check-in right now, outside the schedule and the outbox
        (safe to run while the service's heartbeat is also running)."""
        now = datetime.now()
        ping = build_ping(self.cfg, self.device_id, slot, now, now)
        print(json.dumps(ping, indent=2))
        self._client().write_ping(self.device_id, ping)
        print(f"\n✔ {slot.capitalize()} check-in delivered as robots/{self.device_id}/pings/"
              f"{ping['local_date']}_{slot}")


def main() -> None:
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    ap.add_argument("--test", action="store_true", help="send one test check-in and exit")
    ap.add_argument("--deploy", action="store_true",
                    help="send a 'deploy' check-in now (deployment day, from participant Wi-Fi)")
    args = ap.parse_args()
    hb = Heartbeat()
    if args.test or args.deploy:
        try:
            hb.send_test("deploy" if args.deploy else "test")
        except Exception as e:
            print(f"✖ Test check-in failed: {e}", file=sys.stderr)
            sys.exit(1)
    else:
        hb.run_forever()


if __name__ == "__main__":
    main()
