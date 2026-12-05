#!/usr/bin/env python3
"""End-to-end check from a real robot: login -> session writes -> rules really block what they should.

Run ON THE ROBOT, in the lantern venv:
    ~/lantern/venv/bin/python session_smoke_test.py            # uses ~/lantern/firebase.json
    ~/lantern/venv/bin/python session_smoke_test.py --creds /path/to/firebase.json

Writes ONE test document: robots/<dev>/sessions/TEST-<time>_macro (field test=true).
Robots can't delete, so remove it afterwards in the Firebase console.
Needs only `requests`.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date, datetime, timezone
from pathlib import Path

import requests

AUTH_URL = "https://identitytoolkit.googleapis.com/v1/accounts:signInWithPassword"
FS = "https://firestore.googleapis.com/v1/projects/{project}/databases/(default)/documents"


# ---------------------------------------------------------------- credentials
def pick(d: dict, *names):
    for n in names:
        if d.get(n):
            return d[n]
    return None


def load_creds(path: Path) -> dict:
    raw = json.loads(path.read_text())
    flat = {**raw, **raw.get("firebase", {}), **raw.get("config", {})}  # tolerate nesting
    creds = {
        "api_key": pick(flat, "apiKey", "api_key", "web_api_key"),
        "project": pick(flat, "projectId", "project_id", "project"),
        "email": pick(flat, "email", "user", "username"),
        "password": pick(flat, "password", "pass"),
    }
    missing = [k for k, v in creds.items() if not v]
    if missing:
        sys.exit(f"Couldn't find {missing} in {path}. Keys present: {sorted(flat)}.\n"
                 "Tell me the key names (not the values) and I'll adjust the script.")
    return creds


def sign_in(c: dict) -> str:
    r = requests.post(AUTH_URL, params={"key": c["api_key"]}, timeout=15,
                      json={"email": c["email"], "password": c["password"], "returnSecureToken": True})
    if r.status_code != 200:
        sys.exit(f"Login failed ({r.status_code}): {r.json().get('error', {}).get('message', r.text)}")
    return r.json()["idToken"]


# ---------------------------------------------------------------- Firestore REST
def to_value(v):
    if isinstance(v, bool):
        return {"booleanValue": v}
    if isinstance(v, int):
        return {"integerValue": str(v)}
    if isinstance(v, float):
        return {"doubleValue": v}
    if isinstance(v, datetime):
        return {"timestampValue": v.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")}
    if isinstance(v, dict):
        return {"mapValue": {"fields": {k: to_value(x) for k, x in v.items()}}}
    if v is None:
        return {"nullValue": None}
    return {"stringValue": str(v)}


class Client:
    def __init__(self, project: str, token: str):
        self.base = FS.format(project=project)
        self.h = {"Authorization": f"Bearer {token}"}

    def set(self, path, data, merge=False):
        params = [("updateMask.fieldPaths", k) for k in data] if merge else None
        return requests.patch(f"{self.base}/{path}", headers=self.h, params=params, timeout=15,
                              json={"fields": {k: to_value(v) for k, v in data.items()}})

    def get(self, path):
        return requests.get(f"{self.base}/{path}", headers=self.h, timeout=15)

    def delete(self, path):
        return requests.delete(f"{self.base}/{path}", headers=self.h, timeout=15)


# ---------------------------------------------------------------- checks
results = []

def check(name, resp, want_ok: bool):
    ok = (resp.status_code == 200) == want_ok
    results.append(ok)
    detail = "" if ok else f"  (HTTP {resp.status_code}: {resp.text[:200]})"
    print(f"{'PASS' if ok else 'FAIL'}  {'allowed' if want_ok else 'blocked'} as expected: {name}{detail}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--creds", default=str(Path.home() / "lantern" / "firebase.json"))
    args = ap.parse_args()

    c = load_creds(Path(args.creds))
    dev = c["email"].split("@")[0]
    print(f"Robot: {dev}   Project: {c['project']}")
    db = Client(c["project"], sign_in(c))
    print("PASS  logged in")

    now = datetime.now(timezone.utc)
    sid = f"TEST-{now.strftime('%Y-%m-%dT%H-%M-%S')}_macro"
    path = f"robots/{dev}/sessions/{sid}"
    start = {"schema_version": 1, "type": "macro", "status": "in_progress", "trigger": "hold",
             "study_date": date.today().isoformat(), "started_at": now, "test": True}

    check("create own session (start)", db.set(path, start), True)
    check("merge end into own session",
          db.set(path, {"status": "completed", "end_reason": "finished",
                        "ended_at": datetime.now(timezone.utc), "duration_s": 5}, merge=True), True)
    check("retry the start (outbox)", db.set(path, {"status": "completed"}, merge=True), True)
    check("invalid status", db.set(path, {"status": "done"}, merge=True), False)
    other = "lantern-not-me" if dev != "lantern-not-me" else "lantern-other"
    check("write another robot's session", db.set(f"robots/{other}/sessions/{sid}", start), False)
    check("read sessions (researchers only)", db.get(path), False)
    check("delete a session", db.delete(path), False)
    check("read survey data (phone arm)", db.get("survey_responses/P001"), False)

    print(f"\n{sum(results)}/{len(results)} passed")
    print(f"Check it in the console: Firestore > robots > {dev} > sessions > {sid}  "
          "(status should be 'completed'), then delete that test document.")
    sys.exit(0 if all(results) else 1)


if __name__ == "__main__":
    main()
