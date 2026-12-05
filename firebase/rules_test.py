#!/usr/bin/env python3
"""Test (and optionally deploy) lantern's Firestore rules, all in Python.

Uses the Firebase Rules API "test" method: Google evaluates each test case against
your rules file on their servers. No emulator, no Java, and no data is written.

    pip install google-auth requests
    python rules_test.py --project YOUR_PROJECT_ID --key path/to/service-account.json
    python rules_test.py --project YOUR_PROJECT_ID --key ... --deploy   # deploys only if all pass
    python rules_test.py --project YOUR_PROJECT_ID --live    # test the rules currently LIVE in Firebase

Easiest: run it in Google Cloud Shell (already logged in, Python installed), no --key needed.
Elsewhere without --key it uses your login from `gcloud auth application-default login`.
Get a key: Firebase console > Project settings > Service accounts > Generate new private key.
Keep that key out of git and out of lantern.zip.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import google.auth
from google.auth.transport.requests import AuthorizedSession
from google.oauth2 import service_account

API = "https://firebaserules.googleapis.com/v1"
SCOPES = ["https://www.googleapis.com/auth/cloud-platform"]
DOCS = "/databases/(default)/documents"

# Change to an email that is in your rules' researcher list.
RESEARCHER_EMAIL = "kliang20@jhu.edu"
SID = "2026-11-20T15-02-11_macro"


# ---------------------------------------------------------------- auth contexts
def robot(dev: str) -> dict:
    return {"uid": f"uid-{dev}", "token": {
        "email": f"{dev}@lantern.robot", "email_verified": False,
        "firebase": {"sign_in_provider": "password"}}}

def researcher(email: str = RESEARCHER_EMAIL, verified: bool = True) -> dict:
    return {"uid": "uid-researcher", "token": {
        "email": email, "email_verified": verified,
        "firebase": {"sign_in_provider": "google.com"}}}

ANON = None  # not signed in


# ---------------------------------------------------------------- sample data
START = {"schema_version": 1, "type": "macro", "status": "in_progress",
         "study_date": "2026-11-20", "trigger": "hold"}
END_MERGED = {**START, "status": "completed", "end_reason": "finished", "duration_s": 612}


def session_path(dev: str = "lantern-01") -> str:
    return f"{DOCS}/robots/{dev}/sessions/{SID}"


def case(name, expect, method, auth, path, new=None, existing=None):
    """One rule check. new = request.resource.data, existing = resource.data (stored doc)."""
    req = {"method": method, "path": path}
    if auth is not None:
        req["auth"] = auth
    if new is not None:
        req["resource"] = {"data": new}
    tc = {"expectation": expect, "request": req}
    if existing is not None:
        tc["resource"] = {"data": existing}
    return name, tc


# ---------------------------------------------------------------- the tests
CASES = [
    case("robot creates its own session", "ALLOW", "create", robot("lantern-01"), session_path(), new=START),
    case("robot merges the end into its session", "ALLOW", "update", robot("lantern-01"), session_path(),
         new=END_MERGED, existing=START),
    case("session cancelled (e.g. by sleep time)", "ALLOW", "update", robot("lantern-01"), session_path(),
         new={**START, "status": "aborted", "end_reason": "cancelled"}, existing=START),
    case("session closed after crash/power loss", "ALLOW", "update", robot("lantern-01"), session_path(),
         new={**START, "status": "aborted", "end_reason": "interrupted"}, existing=START),
    case("end record alone (start lost) is still valid", "ALLOW", "create", robot("lantern-01"), session_path(),
         new=END_MERGED),
    case("outbox retry of the start (update with same data)", "ALLOW", "update", robot("lantern-01"),
         session_path(), new=START, existing=START),
    case("robot cannot write another robot's session", "DENY", "create", robot("lantern-02"),
         session_path("lantern-01"), new=START),
    case("not signed in cannot write", "DENY", "create", ANON, session_path(), new=START),
    case("invalid status rejected", "DENY", "create", robot("lantern-01"), session_path(),
         new={**START, "status": "done"}),
    case("invalid end_reason rejected", "DENY", "update", robot("lantern-01"), session_path(),
         new={**END_MERGED, "end_reason": "bored"}, existing=START),
    case("non-ISO study_date rejected", "DENY", "create", robot("lantern-01"), session_path(),
         new={**START, "study_date": "11/20/2026"}),
    case("missing schema_version rejected", "DENY", "create", robot("lantern-01"), session_path(),
         new={k: v for k, v in START.items() if k != "schema_version"}),
    case("robot cannot delete a session", "DENY", "delete", robot("lantern-01"), session_path(), existing=START),
    case("robot cannot read sessions", "DENY", "get", robot("lantern-01"), session_path(), existing=START),
    case("researcher can read sessions", "ALLOW", "get", researcher(), session_path(), existing=START),
    case("researcher cannot write sessions", "DENY", "create", researcher(), session_path(), new=START),
    case("unverified email posing as researcher is denied", "DENY", "get",
         researcher(verified=False), session_path(), existing=START),

    # --- Phone app (survey team): lock in their current behaviour so a lantern deploy can't break it.
    case("[app] anyone can create a survey response", "ALLOW", "create", ANON,
         f"{DOCS}/survey_responses/P001", new={"q1": 3}),
    case("[app] survey responses are not readable by clients", "DENY", "get", ANON,
         f"{DOCS}/survey_responses/P001", existing={"q1": 3}),
    case("[app] anyone can create a survey session", "ALLOW", "create", ANON,
         f"{DOCS}/survey_responses/P001/sessions/2026-11-20", new={"done": True}),
    case("[app] anyone can log an app open", "ALLOW", "create", ANON,
         f"{DOCS}/survey_responses/P001/app_opens/abc", new={"t": 1}),
    case("[app] app opens cannot be updated", "DENY", "update", ANON,
         f"{DOCS}/survey_responses/P001/app_opens/abc", new={"t": 2}, existing={"t": 1}),
    case("[app] robots get no extra access to survey data", "DENY", "get", robot("lantern-01"),
         f"{DOCS}/survey_responses/P001", existing={"q1": 3}),
]


# ---------------------------------------------------------------- API calls
def session_for(key: str | None, project: str) -> AuthorizedSession:
    if key:
        creds = service_account.Credentials.from_service_account_file(key, scopes=SCOPES)
    else:
        # Your own Google login (Cloud Shell, or `gcloud auth application-default login`).
        creds, _ = google.auth.default(scopes=SCOPES)
        # User logins must name a project to bill API quota to; use this one.
        if hasattr(creds, "with_quota_project"):
            creds = creds.with_quota_project(project)
    return AuthorizedSession(creds)


def run_tests(http: AuthorizedSession, project: str, rules: str) -> bool:
    body = {"source": {"files": [{"name": "firestore.rules", "content": rules}]},
            "testSuite": {"testCases": [tc for _, tc in CASES]}}
    r = http.post(f"{API}/projects/{project}:test", json=body, timeout=30)
    if r.status_code != 200:
        sys.exit(f"Rules API error {r.status_code}: {r.text}")
    out = r.json()

    issues = out.get("issues", [])
    for i in issues:
        pos = i.get("sourcePosition", {})
        print(f"{i.get('severity', '?'):8} line {pos.get('line')}:{pos.get('column')}  {i.get('description')}")
    if any(i.get("severity") == "ERROR" for i in issues):
        print("\nRules don't compile — fix the errors above.")
        return False

    results = out.get("testResults", [])
    passed = 0
    for (name, tc), res in zip(CASES, results):
        ok = res.get("state") == "SUCCESS"
        passed += ok
        print(f"{'PASS' if ok else 'FAIL'}  [{tc['expectation']:5}] {name}")
        if not ok:
            for m in res.get("debugMessages", []):
                print(f"        debug: {m}")
            pos = res.get("errorPosition")
            if pos:
                print(f"        error at line {pos.get('line')}:{pos.get('column')}")
    print(f"\n{passed}/{len(CASES)} passed")
    return passed == len(CASES) and len(results) == len(CASES)


def live_rules(http: AuthorizedSession, project: str) -> tuple[str, str, str]:
    """Return (ruleset name, last published time, source) of the live Firestore rules."""
    r = http.get(f"{API}/projects/{project}/releases/cloud.firestore", timeout=30)
    if r.status_code != 200:
        sys.exit(f"Could not read the live release ({r.status_code}): {r.text}")
    rel = r.json()
    rs = http.get(f"{API}/{rel['rulesetName']}", timeout=30)
    rs.raise_for_status()
    files = rs.json().get("source", {}).get("files", [])
    return rel["rulesetName"], rel.get("updateTime", "?"), files[0]["content"] if files else ""


def deploy(http: AuthorizedSession, project: str, rules: str) -> None:
    r = http.post(f"{API}/projects/{project}/rulesets", timeout=30,
                  json={"source": {"files": [{"name": "firestore.rules", "content": rules}]}})
    r.raise_for_status()
    ruleset = r.json()["name"]
    release = f"projects/{project}/releases/cloud.firestore"
    r = http.patch(f"{API}/{release}", timeout=30,
                   json={"release": {"name": release, "rulesetName": ruleset}})
    if r.status_code == 404:  # first deploy on this project
        r = http.post(f"{API}/projects/{project}/releases", timeout=30,
                      json={"name": release, "rulesetName": ruleset})
    r.raise_for_status()
    print(f"Deployed {ruleset} to {release}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--project", required=True, help="Firebase project ID")
    ap.add_argument("--rules", default="firestore.rules", help="rules file (default: firestore.rules)")
    ap.add_argument("--key", help="service account JSON (default: Application Default Credentials)")
    ap.add_argument("--deploy", action="store_true", help="deploy the rules if every test passes")
    ap.add_argument("--live", action="store_true",
                    help="test the rules currently published in Firebase instead of the local file")
    args = ap.parse_args()

    rules = Path(args.rules).read_text()
    http = session_for(args.key, args.project)
    if args.live:
        name, published, live = live_rules(http, args.project)
        same = live.strip() == rules.strip()
        print(f"Live rules: {name}\nPublished:  {published}")
        print(f"Same as local {args.rules}: {'YES' if same else 'NO'}")
        print(f"Has lantern sessions section: {'YES' if 'match /sessions/{sid}' in live else 'NO'}\n")
        ok = run_tests(http, args.project, live)
        if not ok and not same:
            print("\nThe live rules differ from your local file. Deploy it with --deploy.")
        sys.exit(0 if ok else 1)
    ok = run_tests(http, args.project, rules)
    if not ok:
        sys.exit(1)
    if args.deploy:
        deploy(http, args.project, rules)


if __name__ == "__main__":
    main()
