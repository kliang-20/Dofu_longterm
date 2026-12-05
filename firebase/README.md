# Lantern fleet check-ins (Firebase)

Each robot sends two check-ins a day to Firestore:

| Slot | When | What it reports |
|---|---|---|
| `morning` | `sleep_end_hour` + 5 min (e.g. 07:05) | system health, yesterday's macro result |
| `night` | 23:55 | system health, **whether the macro session was completed today** (count + times) |

It also uploads a record of **every meditation session** (macro, micro, preview): when it started and ended, how it ended (finished / cancelled / error / interrupted), and what cancelled it.

A dashboard (Firebase Hosting) shows the fleet, flags missed check-ins, nodes that are down, clock/disk/Wi-Fi problems, each robot's last session and network, and a 7-day morning/night/macro strip per robot. Click a robot to see its sessions from the last 7 days.

> **Shared project.** This Firebase project also holds the phone-app arm's data (`survey_responses`). There is **one** rules file for the whole project: `firebase/firestore.rules` contains both sections. Never deploy a rules file that is missing the other team's section.

Everything here fits Firebase's free **Spark** plan — no billing account needed.
(20 robots × 2 check-ins/day ≈ 80 writes/day; the free limit is 20,000/day.)

## How it works

- `src/lantern_cloud/heartbeat.py` runs as a node under `tools/launch.py` (auto-restarted like the sensors).
- When a slot comes due, it **snapshots** the robot's state into an outbox at `data/heartbeat_state.json`, then delivers it. If Wi-Fi is down, it retries every ~5 min; the snapshot still reflects 23:55 even if it arrives at 08:00.
- If the robot was off at a slot's time, it sends that day's check-in when it comes back up, marked `late: true`.
- Macro completion is read from `data/deployment_state.json` (`session_times`), which the orchestrator only writes when a full session finishes without being cancelled.
- **Sessions:** `MeditationSession` appends a start and an end line to `data/session_journal.jsonl` (see `src/lantern_cloud/session_journal.py`). The heartbeat uploads new lines through the same outbox, in order, within ~30 s when online. If the service restarts or the power is cut mid-session, the orchestrator closes that session as `interrupted` at its next start.
- **Network:** each check-in includes `net` — the NetworkManager profile name (`participant-wifi` / `deployer-laptop`), local IP and signal. The Wi-Fi name (SSID) is deliberately not uploaded.
- Each robot signs in to Firebase Auth as `<linux-username>@lantern.robot` (same ID as the `dev` field in your logs). Security rules let a robot write only its own documents; only researcher emails listed in `firestore.rules` can read.

Firestore layout:

```
robots/{device_id}                        ← latest summary (last_ping, last_received_at, last_session, …)
robots/{device_id}/pings/{date}_{slot}    ← one doc per check-in, e.g. 2026-10-28_night
                                             (slots: morning, night, test, deploy)
robots/{device_id}/sessions/{session_id}  ← one doc per meditation session,
                                             e.g. 2026-11-20T15-02-11-347_macro
```

## One-time Firebase setup (on your laptop)

1. **Create a project** at <https://console.firebase.google.com> (Spark plan is fine).
2. **Firestore**: Build → Firestore Database → Create database (production mode, a US region).
3. **Authentication**: Build → Authentication → Get started, then enable
   - **Email/Password** (for the robots)
   - **Google** (for you on the dashboard)
4. **Web app config**: Project settings → General → *Your apps* → add a Web app. Copy `apiKey` and `projectId`.
   - Put them into `firebase/public/index.html` (`firebaseConfig`) and `firebase/.firebaserc`.
5. **Researchers**: edit the email list in `firebase/firestore.rules` (lantern section).
6. **Test + deploy the rules** (Python; easiest in Google Cloud Shell, no key file needed):
   ```bash
   pip install --user google-auth requests
   python3 rules_test.py --project YOUR_PROJECT_ID            # all checks must pass
   python3 rules_test.py --project YOUR_PROJECT_ID --deploy   # deploys only if they do
   ```
   The tests cover both the lantern rules and the phone app's rules, so a lantern deploy can't silently break the other arm.
7. **Deploy the dashboard only** (never `firestore:rules` from here — use step 6):
   ```bash
   npm install -g firebase-tools
   firebase login
   cd lantern/firebase
   firebase deploy --only hosting
   ```
   The dashboard is then at `https://YOUR_PROJECT_ID.web.app`.

## Per-robot setup (on each Pi)

After the normal `setup_lantern.sh` + reboot:

```bash
cd ~/lantern
python3 firebase/provision_robot.py --project-id YOUR_PROJECT_ID --api-key YOUR_WEB_API_KEY
PYTHONPATH=src venv/bin/python -m lantern_cloud.heartbeat --test     # should print ✔
sudo systemctl restart lantern_mindfulness
```

The test check-in shows up on the dashboard as the robot's first row.
Optional end-to-end check of session writes and rules from the robot:
`venv/bin/python firebase/session_smoke_test.py` (writes one `TEST-…` session; delete it in the console afterwards).

On deployment day, `tools/deploy_wifi.sh participant "<SSID>"` sends a `deploy` check-in from the participant's Wi-Fi when the switch succeeds. You can also send one by hand:
`PYTHONPATH=src venv/bin/python -m lantern_cloud.heartbeat --deploy`.
`~/lantern/firebase.json` holds that robot's password — keep it out of `lantern.zip` so robots don't share credentials.

**After all robots are provisioned**, turn off public sign-up:
Authentication → Settings → User actions → uncheck *Enable create (sign-up)*.
(Re-enable it temporarily if you provision a new robot.)

## Config (`config.yml`)

```yaml
cloud:
  enabled: true
  credentials: ~/lantern/firebase.json
  morning_delay_min: 5     # minutes after orchestrator.sleep_end_hour
  night_time: "23:55"
  retry_s: 300
  late_grace_min: 15       # later than this after the slot → late: true
```

The morning time follows `orchestrator.sleep_end_hour`, so changing a participant's wake time with `participant_setup.py` moves the check-in automatically (no restart needed).

## Checking things on a robot

```bash
grep '\[heartbeat\]' ~/lantern/data/logs/service.log | tail
cat ~/lantern/data/heartbeat_state.json      # queued / sent / outbox / journal_offset
tail ~/lantern/data/session_journal.jsonl    # local session records (start/end)
```

## Notes

- Times are the robot's local time. Make sure every Pi's timezone is set (`sudo timedatectl set-timezone America/New_York`) — `setup_lantern.sh` doesn't set it. The check-in includes `tz`, `utc_offset_min` and `ntp_synced` so a wrong clock is visible on the dashboard.
- The dashboard judges "missed" check-ins using your browser's clock, so it assumes you're in the same timezone as the robots.
- Optional later: email/Slack alerts need a scheduled Cloud Function, which requires the Blaze plan (it stays within the free quota at this volume, but needs a card on file).
