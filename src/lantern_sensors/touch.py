"""
lantern_sensors.touch
---------------------
Watches the GPIO touch button and publishes MQTT state plus simple gesture events
(double-tap & hold). A "hold" starts a meditation session (see lantern_brain.orchestrator).
Whether the lantern is held during a session is a separate sensor: lantern_sensors.hold.

State (retained):
  lantern/sensor/touch            {"touched": true/false}

Gestures (not retained):
  lantern/sensor/touch/gesture    {"gesture": "double_tap" | "hold"}
"""

from __future__ import annotations

import asyncio
import signal
import time
from typing import Awaitable, Any, Optional

import gpiozero.pins.pigpio
from gpiozero import Device, Button

from lantern_common.mqtt import mqtt_publish
from lantern_common.config import load

# Use the pigpio daemon for hardware‑level edge filtering.
Device.pin_factory = gpiozero.pins.pigpio.PiGPIOFactory()

# -----------------------------------------------------------------------------
# Configuration (config.yml, section `touch:`; every key is optional)
# -----------------------------------------------------------------------------
CFG                 = load("touch")
PIN: int            = CFG.get("pin", 25)                   # BCM pin number
BOUNCE: Optional[float] = CFG.get("bounce_time", 0.005)   # s; <=5 ms good, None disables
HOLD_TIME: float    = CFG.get("hold_time", 5.0)           # seconds required for a hold
DOUBLE_TAP_WINDOW: float = CFG.get("double_tap_window", 0.4)  # max gap for double‑tap (s)

btn = Button(
    PIN,
    pull_up=False,  # Touch sensor outputs HIGH when touched, not LOW
    bounce_time=None if BOUNCE in (0, None) else BOUNCE,
    hold_time=HOLD_TIME,
    hold_repeat=False,
)
_last_press: Optional[float] = None  # timestamp of previous press (monotonic)

# -----------------------------------------------------------------------------
# MQTT helpers
# -----------------------------------------------------------------------------
async def _publish_state(touched: bool) -> None:
    await mqtt_publish(
        "lantern/sensor/touch",
        {"touched": touched},
        qos=1,
        retain=True,
    )

async def _publish_gesture(name: str) -> None:
    await mqtt_publish(
        "lantern/sensor/touch/gesture",
        {"gesture": name},
        qos=1,
    )

# -----------------------------------------------------------------------------
# Coroutine‑scheduler that works from GPIOZero threads
# -----------------------------------------------------------------------------
_LOOP: asyncio.AbstractEventLoop  # will be set in _main()

def _schedule(coro: Awaitable[Any]) -> None:  # noqa: D401
    """Run *coro* in the main asyncio loop, thread‑safe."""
    try:
        asyncio.get_running_loop().create_task(coro)  # type: ignore[attr-defined]
    except RuntimeError:  # running in a worker thread
        asyncio.run_coroutine_threadsafe(coro, _LOOP)

# -----------------------------------------------------------------------------
# Gesture & state callbacks (called in GPIOZero worker threads)
# -----------------------------------------------------------------------------

def _on_press() -> None:
    global _last_press
    now = time.monotonic()
    # Double‑tap detection -----------------------------------------------
    if _last_press is not None and (now - _last_press) < DOUBLE_TAP_WINDOW:
        _last_press = None
        _schedule(_publish_gesture("double_tap"))
    else:
        _last_press = now
    # Publish pressed state
    _schedule(_publish_state(True))


def _on_release() -> None:
    _schedule(_publish_state(False))


def _on_hold() -> None:
    _schedule(_publish_gesture("hold"))


btn.when_pressed  = _on_press
btn.when_released = _on_release
btn.when_held     = _on_hold

# -----------------------------------------------------------------------------
# Main entry point
# -----------------------------------------------------------------------------
async def _main() -> None:  # noqa: D401
    global _LOOP
    _LOOP = asyncio.get_running_loop()

    stop = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        _LOOP.add_signal_handler(sig, stop.set)

    # Announce initial state once startup is complete
    await _publish_state(btn.is_pressed)

    await stop.wait()


if __name__ == "__main__":
    asyncio.run(_main())

