#!/usr/bin/env python3
"""
provision_robot.py — give one robot its own Firebase login.

Run ON THE ROBOT (as the robot's normal user, e.g. lantern-mindfulness-3):

    python3 ~/lantern/firebase/provision_robot.py \
        --project-id YOUR_PROJECT_ID --api-key YOUR_WEB_API_KEY

It creates the Firebase Auth user  <device_id>@lantern.robot  with a random
password and writes ~/lantern/firebase.json (chmod 600). The device_id is the
Linux username, which is what every lantern log already uses as "dev".

If the account already exists (re-imaged SD card), pass --password with the
password from the robot's old firebase.json, or delete the user in the
Firebase console (Authentication → Users) and run this again.
"""
import argparse
import getpass
import json
import os
import secrets
import sys
import urllib.error
import urllib.request
from pathlib import Path

DOMAIN = "lantern.robot"


def post(url, body):
    req = urllib.request.Request(url, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        msg = json.loads(e.read() or b"{}").get("error", {}).get("message", str(e))
        raise RuntimeError(msg) from None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--project-id", required=True)
    ap.add_argument("--api-key", required=True, help="Web API key (Project settings → General)")
    ap.add_argument("--device-id", default=getpass.getuser())
    ap.add_argument("--password", help="reuse an existing account's password")
    ap.add_argument("--out", default="~/lantern/firebase.json")
    a = ap.parse_args()

    email = f"{a.device_id}@{DOMAIN}"
    out = Path(os.path.expanduser(a.out))
    base = "https://identitytoolkit.googleapis.com/v1/accounts"

    if a.password:
        password = a.password
        post(f"{base}:signInWithPassword?key={a.api_key}",
             {"email": email, "password": password, "returnSecureToken": True})
        print(f"✔ Signed in as existing user {email}")
    else:
        password = secrets.token_urlsafe(24)
        try:
            post(f"{base}:signUp?key={a.api_key}",
                 {"email": email, "password": password, "returnSecureToken": True})
            print(f"✔ Created Firebase user {email}")
        except RuntimeError as e:
            if "EMAIL_EXISTS" in str(e):
                sys.exit(f"✖ {email} already exists. Re-run with --password <old password>, "
                         "or delete the user in the Firebase console first.")
            if "OPERATION_NOT_ALLOWED" in str(e) or "ADMIN_ONLY_OPERATION" in str(e):
                sys.exit("✖ Sign-up is disabled. Enable Email/Password sign-in and "
                         "'Enable create (sign-up)' in Authentication → Settings → "
                         "User actions while provisioning.")
            sys.exit(f"✖ Sign-up failed: {e}")

    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"project_id": a.project_id, "api_key": a.api_key,
                               "email": email, "password": password}, indent=2))
    os.chmod(out, 0o600)
    print(f"✔ Wrote {out}")
    print("Next: test it with\n  cd ~/lantern && PYTHONPATH=src venv/bin/python -m lantern_cloud.heartbeat --test")


if __name__ == "__main__":
    main()
