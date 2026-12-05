"""
lantern_actuators.speaker
-------------------------
Plays audio files via ALSA using dmix for mixing multiple streams.

MQTT commands:
  {"cmd": "play", "file": "zen_gong.wav"}            # one-shot (mixes with loop)
  {"cmd": "play", "file": "relax.wav", "loop": true} # looping background
  {"cmd": "stop"}                                     # stop loop
  {"cmd": "volume", "level": 80}                      # set softvol Master 0-100
"""

from __future__ import annotations

import asyncio, re, signal, subprocess, sys
from pathlib import Path
from typing import Optional

from lantern_common.config import load
from lantern_common.mqtt import mqtt_publish, mqtt_subscribe

CFG       = load("speaker")
DEVICE    = CFG.get("device", "voicehat")
MUSIC_DIR = Path(__file__).parent / "music"
_CONFIG_PATH = Path.home() / "lantern/config.yml"

_loop_proc: Optional[asyncio.subprocess.Process] = None
_loop_file: Optional[str] = None
_looping: bool = False
_one_shot_proc: Optional[asyncio.subprocess.Process] = None
_volume: int = CFG.get("volume", 80)
_volume_applied: bool = False


def _verbose(*a: object) -> None:
    if CFG.get("debug", False):
        print("[speaker]", *a, file=sys.stderr)


def _enable_amp() -> None:
    subprocess.run(["pigs", "w", "26", "1"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)


def _set_volume() -> None:
    subprocess.run(
        ["amixer", "-D", DEVICE, "sset", "Master", f"{_volume}%"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
    )
    _verbose("volume:", _volume)


def _save_volume() -> None:
    if not _CONFIG_PATH.exists():
        return
    text = _CONFIG_PATH.read_text()
    text = re.sub(r"(\bvolume:\s*)\d+", rf"\g<1>{_volume}", text, count=1)
    _CONFIG_PATH.write_text(text)


async def _apply_volume_once() -> None:
    """Apply saved volume level after the PCM opens on first play."""
    global _volume_applied
    if _volume_applied:
        return
    _volume_applied = True
    await asyncio.sleep(0.05)  # let aplay open the PCM so softvol control exists
    _set_volume()


async def _publish_state():
    await mqtt_publish("lantern/state/speaker", {"loop": _loop_file}, retain=True)


async def play_once(path: Path):
    """Play audio once (fire-and-forget, mixes via dmix)."""
    global _one_shot_proc
    _enable_amp()
    _verbose("play:", path.name)
    proc = await asyncio.create_subprocess_exec(
        "aplay", "-D", DEVICE, str(path),
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
    )
    _one_shot_proc = proc
    asyncio.create_task(_apply_volume_once())
    await proc.wait()
    if _one_shot_proc is proc:
        _one_shot_proc = None


async def start_loop(path: Path):
    """Start looping audio."""
    global _loop_proc, _loop_file, _looping
    await stop_loop()
    _enable_amp()
    
    _loop_file = path.name
    _looping = True
    _verbose("loop:", path.name)
    await _publish_state()

    try:
        while _looping:
            asyncio.create_task(_apply_volume_once())
            _loop_proc = await asyncio.create_subprocess_exec(
                "aplay", "-D", DEVICE, str(path),
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
            )
            await _loop_proc.wait()
    finally:
        _loop_proc = None
        _loop_file = None
        _looping = False
        await _publish_state()


async def stop_loop():
    """Stop looping audio."""
    global _loop_proc, _loop_file, _looping
    _looping = False
    if _loop_proc and _loop_proc.returncode is None:
        _loop_proc.terminate()
        try:
            await asyncio.wait_for(_loop_proc.wait(), timeout=1)
        except asyncio.TimeoutError:
            _loop_proc.kill()
    _loop_proc = None
    _loop_file = None


async def stop_all():
    """Stop both the background loop and any in-flight one-shot audio."""
    global _one_shot_proc
    await stop_loop()
    proc = _one_shot_proc
    if proc and proc.returncode is None:
        proc.terminate()
        try:
            await asyncio.wait_for(proc.wait(), timeout=1)
        except asyncio.TimeoutError:
            proc.kill()
    _one_shot_proc = None


async def speaker_loop():
    await _publish_state()

    async for _, msg in mqtt_subscribe("lantern/cmd/speaker"):
        if not isinstance(msg, dict) or "cmd" not in msg:
            continue

        try:
            cmd = msg["cmd"].lower()
            if cmd == "play":
                path = MUSIC_DIR / msg["file"]
                if not path.is_file():
                    raise FileNotFoundError(path)
                if msg.get("loop"):
                    asyncio.create_task(start_loop(path))
                else:
                    asyncio.create_task(play_once(path))
            elif cmd == "stop":
                await stop_all()
                await _publish_state()
            elif cmd == "volume":
                global _volume
                _volume = max(0, min(100, int(msg.get("level", 80))))
                _set_volume()
                _save_volume()
        except Exception as exc:
            _verbose("error:", exc)


async def main():
    stop_event = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        asyncio.get_event_loop().add_signal_handler(sig, stop_event.set)

    task = asyncio.create_task(speaker_loop())
    await stop_event.wait()
    task.cancel()
    await stop_all()


if __name__ == "__main__":
    asyncio.run(main())
