"""
lantern_actuators.servo
-----------------------
Listens to MQTT topic  lantern/cmd/servo  (QoS 1, JSON):
    {"pos": -85–95, "t": <duration‑ms>}  # relative to true zero at 85°

Publishes retained state on lantern/state/servo:
    {"pos": current_angle}  # relative angle

Interpolates motion in ~20 steps/s for smooth breathing.
"""

import asyncio, signal, json, time
import pigpio
from lantern_common.mqtt import mqtt_subscribe, mqtt_publish
from lantern_common.config import load

CFG = load("servo")
PIN = CFG.get("pin", 12)
MIN_US = CFG.get("min_us", 500)
MAX_US = CFG.get("max_us", 2500)
DEFAULT_MS = CFG.get("default_speed", 2000)
TRUE_ZERO_POSITION = CFG.get("true_zero_position", 85)  # degrees

pi = pigpio.pi()  # connect to local pigpiod
if not pi.connected:
    raise RuntimeError("pigpiod not running?")

def angle_to_pulse(angle: float) -> int:
    """Convert absolute angle (0–180) to pulse width in microseconds."""
    angle = max(0.0, min(180.0, angle))
    return int(MIN_US + (angle / 180.0) * (MAX_US - MIN_US))

async def move_servo(target_angle: float, duration_ms: int):
    """Linearly interpolate to target angle (relative) over duration_ms."""
    steps = max(1, int(duration_ms / 50))  # ~20 Hz updates
    start_us = pi.get_servo_pulsewidth(PIN)
    abs_start_angle = 180.0 * (start_us - MIN_US) / (MAX_US - MIN_US)
    rel_start_angle = abs_start_angle - TRUE_ZERO_POSITION

    delta = (target_angle - rel_start_angle) / steps

    for i in range(1, steps + 1):
        rel_angle = rel_start_angle + delta * i
        abs_angle = rel_angle + TRUE_ZERO_POSITION
        abs_angle = max(0.0, min(200.0, abs_angle))  # Clamp
        pi.set_servo_pulsewidth(PIN, angle_to_pulse(abs_angle))
        await asyncio.sleep(duration_ms / steps / 1000)

    await mqtt_publish("lantern/state/servo",
                       {"pos": round(target_angle, 1)},
                       qos=1, retain=True)

async def servo_loop():
    # Set servo to true zero (85°) on startup
    pi.set_servo_pulsewidth(PIN, angle_to_pulse(TRUE_ZERO_POSITION))
    await mqtt_publish("lantern/state/servo", {"pos": 0}, qos=1, retain=True)

    async for topic, msg in mqtt_subscribe("lantern/cmd/servo"):
        if not isinstance(msg, dict) or "pos" not in msg:
            continue
        target = float(msg["pos"])
        dur = int(msg.get("t", DEFAULT_MS))
        asyncio.create_task(move_servo(target, dur))

async def main():
    stop = asyncio.Event()
    for s in (signal.SIGINT, signal.SIGTERM):
        asyncio.get_event_loop().add_signal_handler(s, stop.set)
    task = asyncio.create_task(servo_loop())
    await stop.wait()
    task.cancel()
    # put servo in idle (no pulses) before exit
    pi.set_servo_pulsewidth(PIN, 0)
    pi.stop()

if __name__ == "__main__":
    asyncio.run(main())
