#!/usr/bin/env python
"""
participant_setup.py - Deployment configuration wizard
-------------------------------------------------------
Walks through every config.yml setting that changes per participant:
deployment date, meditation reminder time, sleep schedule, guide voice,
and background music. Saves everything in one write at the end.

Usage:
    python -m tools.participant_setup
"""

import asyncio
import logging
import os
import re
import signal
import sys
from datetime import date
from pathlib import Path

VENV = Path.home() / "lantern/venv/bin/python"
SRC = Path.home() / "lantern/src"
CONFIG_PATH = Path.home() / "lantern/config.yml"
STATE_PATH = Path.home() / "lantern/data/deployment_state.json"
MUSIC_DIR = SRC / "lantern_actuators" / "music"

os.environ["PYTHONPATH"] = str(SRC)
sys.path.insert(0, str(SRC))

from lantern_common.mqtt import mqtt_publish
from lantern_common.config import load

log = logging.getLogger("lantern.participant_setup")

_BG_EXCLUDE = {"zen_gong.wav", "reminder.wav"}
BG_PREVIEW_S = 15


# ──────────────────────────── helpers ────────────────────────────

async def ainput(prompt: str = "") -> str:
    return await asyncio.get_event_loop().run_in_executor(None, input, prompt)


def _header(title: str, subtitle: str = ""):
    print(f"\n\033[36m{'='*60}\033[0m")
    print(f"\033[36m  {title}\033[0m")
    if subtitle:
        print(f"\033[36m  {subtitle}\033[0m")
    print(f"\033[36m{'='*60}\033[0m\n")


async def launch(name: str, module: str, color: str):
    proc = await asyncio.create_subprocess_exec(
        str(VENV), "-m", module,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    print(f"\033[{color}m▶ {name} started (pid {proc.pid})\033[0m")
    try:
        while True:
            line = await proc.stdout.readline()
            if not line:
                break
            sys.stdout.write(f"\033[{color}m[{name}] {line.decode()}\033[0m")
    except asyncio.CancelledError:
        proc.terminate()
        try:
            await asyncio.wait_for(proc.wait(), timeout=1.0)
        except asyncio.TimeoutError:
            proc.kill()
        raise
    finally:
        if proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=1.0)
            except asyncio.TimeoutError:
                proc.kill()
        print(f"\033[{color}m✖ {name} exited\033[0m")


async def play(file: str, loop: bool = False):
    msg: dict = {"cmd": "play", "file": file}
    if loop:
        msg["loop"] = True
    await mqtt_publish("lantern/cmd/speaker", msg, qos=1)


async def stop_audio():
    await mqtt_publish("lantern/cmd/speaker", {"cmd": "stop"}, qos=1)


# ──────────────────────────── discovery ────────────────────────────

def discover_guides() -> list[dict]:
    guidance_dir = MUSIC_DIR / "guidance"
    guides = []
    if guidance_dir.exists():
        for d in sorted(guidance_dir.iterdir()):
            if d.is_dir() and (d / "welcome.wav").exists():
                guides.append({"id": d.name, "file": f"guidance/{d.name}/welcome.wav"})
    return guides


def discover_bg_tracks() -> list[str]:
    tracks = []
    if MUSIC_DIR.exists():
        for f in sorted(MUSIC_DIR.iterdir()):
            if f.is_file() and f.suffix == ".wav" and f.name not in _BG_EXCLUDE:
                tracks.append(f.stem)
    return tracks


def _welcome_duration(guide_id: str) -> float:
    try:
        cfg = load()
        overrides = cfg.get("guidance", {}).get("audio_durations", {}).get(guide_id, {})
        return float(overrides.get("welcome.wav", 13.6))
    except Exception:
        return 15.0


# ──────────────────────────── text questions ────────────────────────────

async def ask_deployment_date() -> str:
    today = date.today().isoformat()
    if STATE_PATH.exists():
        print(
            f"\033[33m[Note] deployment_state.json already exists.\n"
            f"       Changes to deployment_start in config.yml are ignored while\n"
            f"       that file is present. Edit it directly if needed.\033[0m\n"
        )
    raw = (await ainput(f"Deployment start date [{today}] > ")).strip()
    if not raw:
        return today
    # Validate YYYY-MM-DD
    try:
        date.fromisoformat(raw)
        return raw
    except ValueError:
        print(f"Invalid date '{raw}', using today ({today}).")
        return today


async def ask_hour(prompt: str, default: int) -> int:
    while True:
        raw = (await ainput(f"{prompt} [{default}] > ")).strip()
        if not raw:
            return default
        if raw.isdigit() and 0 <= int(raw) <= 23:
            return int(raw)
        print("Enter a number between 0 and 23.")


async def ask_nudge_hours() -> list[int]:
    print("Enter the hour(s) the lantern should send a meditation reminder.")
    print("Use 24-hour format. Separate multiple hours with spaces (e.g. 15 20).")
    cfg_hours = load().get("orchestrator", {}).get("nudge_hours", [8])
    default_str = " ".join(str(h) for h in cfg_hours)
    while True:
        raw = (await ainput(f"Reminder hour(s) [{default_str}] > ")).strip()
        if not raw:
            return list(cfg_hours)
        parts = raw.split()
        if all(p.isdigit() and 0 <= int(p) <= 23 for p in parts):
            return [int(p) for p in parts]
        print("Invalid input — enter one or more hours (0-23).")


# ──────────────────────────── audio questions ────────────────────────────

async def ask_volume() -> int:
    _header("SPEAKER VOLUME", "Adjust until the volume feels comfortable.")
    print("Enter a level (0–100) and press Enter — a test sound plays.")
    print("Press Enter with no input to keep the current level.\n")
    current = load("speaker").get("volume", 80)
    while True:
        raw = (await ainput(f"Volume [{current}] > ")).strip()
        if not raw:
            break
        if raw.isdigit() and 0 <= int(raw) <= 100:
            current = int(raw)
            await mqtt_publish("lantern/cmd/speaker", {"cmd": "volume", "level": current}, qos=1)
            await asyncio.sleep(0.3)
            await play("zen_gong.wav")
            await asyncio.sleep(3)
        else:
            print("Enter a number 0–100, or press Enter to confirm.")
    return current


async def select_guide(guides: list[dict]) -> str:
    _header(
        "GUIDE VOICE",
        "Listen to each voice, then choose your preference.",
    )
    for i, g in enumerate(guides, 1):
        print(f"\033[33m▶ [{i}/{len(guides)}] {g['id'].capitalize()}\033[0m")
        await play(g["file"])
        await asyncio.sleep(_welcome_duration(g["id"]) + 1.0)

    print("\n\033[36mAvailable voices:\033[0m")
    for i, g in enumerate(guides, 1):
        print(f"  {i}. {g['id'].capitalize()}")

    while True:
        raw = (await ainput("\nEnter number or name > ")).strip()
        if raw.isdigit():
            idx = int(raw) - 1
            if 0 <= idx < len(guides):
                return guides[idx]["id"]
        else:
            for g in guides:
                if g["id"].lower() == raw.lower():
                    return g["id"]
        print("Not recognised — try again.")


async def select_bg_music(tracks: list[str]) -> list[str]:
    _header(
        "BACKGROUND MUSIC",
        f"Each track plays for {BG_PREVIEW_S}s. Pick one or more\n"
        f"  (the lantern randomly chooses one each session).",
    )
    for i, track in enumerate(tracks, 1):
        print(f"\033[33m▶ [{i}/{len(tracks)}] {track}\033[0m")
        await play(f"{track}.wav", loop=True)
        await asyncio.sleep(BG_PREVIEW_S)
        await stop_audio()
        await asyncio.sleep(1)

    print("\n\033[36mAvailable tracks:\033[0m")
    for i, track in enumerate(tracks, 1):
        print(f"  {i}. {track}")
    print("\nEnter numbers or names, space-separated.")
    print("Example: \033[33m1 3\033[0m  or  \033[33mrelax guitar\033[0m")

    while True:
        parts = (await ainput("\nYour selection > ")).strip().split()
        selected = []
        for p in parts:
            if p.isdigit():
                idx = int(p) - 1
                if 0 <= idx < len(tracks):
                    selected.append(tracks[idx])
            elif p.lower() in tracks:
                selected.append(p.lower())
        seen: set[str] = set()
        selected = [t for t in selected if not (t in seen or seen.add(t))]  # type: ignore[func-returns-value]
        if selected:
            return selected
        print("No valid tracks recognised — try again.")


# ──────────────────────────── config writer ────────────────────────────

def save_config(
    deployment_start: str,
    nudge_hours: list[int],
    sleep_start: int,
    sleep_end: int,
    guide_id: str,
    bg_music: list[str],
):
    if not CONFIG_PATH.exists():
        print(f"\033[31m[Config] Not found: {CONFIG_PATH}\033[0m")
        return

    with open(CONFIG_PATH) as f:
        content = f.read()

    def sub(pattern: str, replacement: str) -> str:
        return re.sub(pattern, replacement, content, count=1)

    nudge_yaml = "[" + ", ".join(str(h) for h in nudge_hours) + "]"
    bg_yaml    = "[" + ", ".join(bg_music) + "]"

    content = re.sub(r'(deployment_start:\s*)\S+',        r'\g<1>' + deployment_start, content, count=1)
    content = re.sub(r'(nudge_hours:\s*)\[.*?\]',         r'\g<1>' + nudge_yaml,       content, count=1)
    content = re.sub(r'(sleep_start_hour:\s*)\d+',        r'\g<1>' + str(sleep_start), content, count=1)
    content = re.sub(r'(sleep_end_hour:\s*)\d+',          r'\g<1>' + str(sleep_end),   content, count=1)
    content = re.sub(r'(guide_id:\s*)\S+',                r'\g<1>' + guide_id,         content, count=1)
    content = re.sub(r'(bg_music:\s*)\[.*?\]',            r'\g<1>' + bg_yaml,          content, count=1)

    with open(CONFIG_PATH, "w") as f:
        f.write(content)


# ──────────────────────────── main flow ────────────────────────────

async def run(speaker_ready: asyncio.Event, done: asyncio.Event):
    _header("PARTICIPANT SETUP", "Configure this lantern for a new participant.")

    # ── Text questions (no speaker needed) ──────────────────────────
    print("\033[36m── Deployment ──────────────────────────────────────────\033[0m")
    deployment_start = await ask_deployment_date()

    print("\n\033[36m── Schedule ─────────────────────────────────────────────\033[0m")
    nudge_hours  = await ask_nudge_hours()
    sleep_start  = await ask_hour("Bedtime hour (lantern goes quiet)", default=21)
    sleep_end    = await ask_hour("Wake-up hour (lantern activates)",  default=7)

    # ── Audio questions (wait for speaker) ───────────────────────────
    print("\n\033[36m── Audio — waiting for speaker node…\033[0m")
    await speaker_ready.wait()

    volume = await ask_volume()

    guides = discover_guides()
    tracks = discover_bg_tracks()

    if not guides:
        print("\033[31mNo guide voices found in music/guidance/ — skipping.\033[0m")
        guide_id = load().get("guidance", {}).get("guide_id", "kirsten")
    else:
        guide_id = await select_guide(guides)

    if not tracks:
        print("\033[31mNo background tracks found in music/ — skipping.\033[0m")
        bg_music = load().get("guidance", {}).get("bg_music", ["relax"])
    else:
        bg_music = await select_bg_music(tracks)

    await stop_audio()

    # ── Confirm ───────────────────────────────────────────────────────
    _header("REVIEW")
    print(f"  Deployment start : {deployment_start}")
    print(f"  Reminder hour(s) : {nudge_hours}")
    print(f"  Sleep window     : {sleep_start}:00 – {sleep_end}:00")
    print(f"  Volume           : {volume}")
    print(f"  Guide voice      : {guide_id.capitalize()}")
    print(f"  Background music : {', '.join(bg_music)}")
    print()

    confirm = (await ainput("Save these settings? (y/n) > ")).strip().lower()
    if confirm.startswith("y"):
        save_config(deployment_start, nudge_hours, sleep_start, sleep_end, guide_id, bg_music)
        print(f"\033[32m\n✔ config.yml updated.\033[0m")
    else:
        print("Aborted — config.yml unchanged.")

    done.set()


async def main():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    asoundrc_proc = await asyncio.create_subprocess_exec(
        "ln", "-sf",
        os.path.expanduser("~/lantern/asoundrc.txt"),
        os.path.expanduser("~/.asoundrc"),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    await asoundrc_proc.wait()

    speaker_ready = asyncio.Event()
    done = asyncio.Event()

    async def speaker_node():
        await asyncio.sleep(2)
        speaker_ready.set()
        await launch("speaker", "lantern_actuators.speaker", "33")

    tasks = [
        asyncio.create_task(speaker_node()),
        asyncio.create_task(run(speaker_ready, done)),
    ]

    for s in (signal.SIGINT, signal.SIGTERM):
        asyncio.get_event_loop().add_signal_handler(s, lambda: [t.cancel() for t in tasks])

    async def shutdown_when_done():
        await done.wait()
        await asyncio.sleep(1)
        current = asyncio.current_task()
        for t in tasks:
            if t is not current:
                t.cancel()

    tasks.append(asyncio.create_task(shutdown_when_done()))
    await asyncio.gather(*tasks, return_exceptions=True)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except asyncio.CancelledError:
        pass
