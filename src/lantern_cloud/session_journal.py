"""
Session journal — a local, append-only record of meditation sessions.

MeditationSession appends a `start` line when a session begins and an `end` line
when it finishes, is cancelled, or fails. The cloud heartbeat reads new lines
and uploads them to Firestore as robots/{dev}/sessions/{doc_id}.

Why a file instead of MQTT: it survives restarts and Wi-Fi outages, keeps
start/end in order, and the brain never waits on the network.

File: <logging.data_dir>/session_journal.jsonl   (one JSON object per line)

Each `end` line repeats the fields Firestore rules validate (type, study_date,
schema_version, ...), so an end record is valid on its own.
"""
from __future__ import annotations

import json
import logging
import os
from datetime import datetime
from pathlib import Path
from typing import Optional

from lantern_common.version import software_version

log = logging.getLogger("lantern.session_journal")

# 2: `escalation` (always 0) replaced by `base_inflation`; `sw_version` is the git commit
#    recorded when the session starts.
SCHEMA_VERSION = 2
FILENAME = "session_journal.jsonl"


def journal_path() -> Path:
    try:
        from lantern_common.config import load
        data_dir = (load("logging") or {}).get("data_dir", "~/lantern/data")
    except Exception:
        data_dir = "~/lantern/data"
    return Path(os.path.expanduser(data_dir)) / FILENAME


def study_date(ts: datetime) -> str:
    """Calendar date in the robot's local time — matches how the orchestrator
    counts 'macro done today' (deployment_state.json session_times)."""
    return ts.date().isoformat()


def doc_id_for(started: datetime, kind: str) -> str:
    """e.g. 2026-11-20T15-02-11-347_macro (sortable; milliseconds keep IDs unique)."""
    return f"{started.strftime('%Y-%m-%dT%H-%M-%S')}-{started.microsecond // 1000:03d}_{kind}"


def append(record: dict, path: Optional[Path] = None) -> None:
    """Append one record and fsync. Never raises: a journal problem must not break a session."""
    try:
        p = path or journal_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(record, separators=(",", ":")) + "\n"
        with open(p, "a", encoding="utf-8") as f:
            f.write(line)
            f.flush()
            os.fsync(f.fileno())
    except Exception:
        log.exception("Could not write session journal record: %s", record.get("event"))


def read_from(offset: int, path: Optional[Path] = None) -> tuple[list[dict], int]:
    """Return (records, new_offset) for complete lines after byte `offset`.
    A partially written last line is left for the next read."""
    p = path or journal_path()
    try:
        size = p.stat().st_size
    except FileNotFoundError:
        return [], 0
    if offset > size:          # file was replaced/truncated: start over
        offset = 0
    records = []
    with open(p, "rb") as f:
        f.seek(offset)
        data = f.read()
    end = data.rfind(b"\n")
    if end < 0:
        return [], offset
    for raw in data[: end + 1].splitlines():
        if not raw.strip():
            continue
        try:
            records.append(json.loads(raw))
        except json.JSONDecodeError:
            log.warning("Skipping corrupt journal line: %r", raw[:120])
    return records, offset + end + 1


def open_sessions(path: Optional[Path] = None) -> dict[str, dict]:
    """Sessions with a start but no end, keyed by doc_id."""
    records, _ = read_from(0, path)
    open_: dict[str, dict] = {}
    for r in records:
        if r.get("event") == "start":
            open_[r["doc_id"]] = r
        elif r.get("event") == "end":
            open_.pop(r.get("doc_id"), None)
    return open_


def reconcile_open(reason: str = "interrupted", path: Optional[Path] = None) -> int:
    """Close sessions left open by a crash, restart or power loss.
    Call once when the orchestrator starts (no session can be running then)."""
    try:
        now = datetime.now().astimezone()
        n = 0
        for doc_id, start in open_sessions(path).items():
            # The real end time is unknown (it died mid-session), so duration_s stays None
            # and ended_at is when we noticed.
            append(end_record(start, now, status="aborted", end_reason=reason), path)
            log.warning("Session %s had no end record; marked %s", doc_id, reason)
            n += 1
        return n
    except Exception:
        log.exception("Session journal reconcile failed")
        return 0


def start_record(*, doc_id: str, session_id: str, kind: str, trigger: str,
                 base_inflation: Optional[int], guide_id: str, started: datetime) -> dict:
    return {
        "event": "start", "schema_version": SCHEMA_VERSION,
        "sw_version": software_version(),
        "doc_id": doc_id, "session_id": session_id, "type": kind,
        "trigger": trigger, "base_inflation": base_inflation, "guide_id": guide_id,
        "started_at": started.isoformat(timespec="seconds"),
        "study_date": study_date(started),
    }


def end_record(start: dict, ended: datetime, *, status: str, end_reason: str,
               duration_s: Optional[float] = None, cancel_cause: Optional[str] = None,
               bg_music: Optional[str] = None) -> dict:
    return {
        "event": "end", "schema_version": start.get("schema_version", SCHEMA_VERSION),
        "sw_version": start.get("sw_version"),
        "doc_id": start["doc_id"], "session_id": start.get("session_id"),
        "type": start["type"], "study_date": start["study_date"],
        "started_at": start.get("started_at"),
        "ended_at": ended.isoformat(timespec="seconds"),
        "status": status, "end_reason": end_reason,
        "duration_s": duration_s, "cancel_cause": cancel_cause, "bg_music": bg_music,
    }
