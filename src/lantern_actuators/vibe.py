"""
lantern_actuators.vibe
----------------------
MQTT command topic  lantern/cmd/vibe  (QoS 1):
    {"mode":"steady","power":0.8}              # run continuously all motors
    {"mode":"pulse","on_ms":100,"off_ms":100,"power":1.0,"repeats":20}
    {"mode":"sweep","on_ms":450,"off_ms":50,"power":0.7,"duration":10}   # stage1: non-continuous top-to-bottom sweep
    {"mode":"soothing","min_power":0.25,"max_power":0.55,"frequency":0.1,"duration":10}  # stage4: continuous soothing wave
    {"mode":"off"}                             # stop & release

Publishes retained state on lantern/state/vibe:
    {"mode":"steady","power":0.8}

Multiple commands cancel the previous motion.
"""

import asyncio, signal, json, time, math
import gpiozero.pins.pigpio
from gpiozero import Device
Device.pin_factory = gpiozero.pins.pigpio.PiGPIOFactory()

from gpiozero import PWMOutputDevice, DigitalOutputDevice
from lantern_common.mqtt import mqtt_subscribe, mqtt_publish
from lantern_common.config import load

CFG = load("vibe")
MOTOR_PINS = CFG["motors"]
FREQ = CFG.get("freq", 25000)  # 25 kHz like in sample code

class VibeMotor:
    def __init__(self, pwm_pin, en_pin):
        self.pwm = PWMOutputDevice(pwm_pin, frequency=FREQ, initial_value=0)
        self.en  = DigitalOutputDevice(en_pin, initial_value=False)

    def set_duty_cycle(self, duty: float):
        """Set motor duty cycle (0.0 to 1.0) with enable control."""
        duty = max(0.0, min(1.0, duty))
        if duty > 0:
            self.en.off()
            self.pwm.value = duty
        else:
            self.pwm.value = 0
            self.en.off()

    def set_power(self, power: float):
        """Alias for backwards compatibility."""
        self.set_duty_cycle(power)

    def off(self):
        self.pwm.value = 0
        self.en.off()

MOTORS = [VibeMotor(m["pwm"], m["en"]) for m in MOTOR_PINS]
_current_task: asyncio.Task | None = None

async def _set_mode(mode: str, **kwargs):
    global _current_task
    if _current_task and not _current_task.done():
        _current_task.cancel()
        await asyncio.sleep(0)          # yield to actually cancel

    if mode == "off":
        for m in MOTORS: m.off()
        await mqtt_publish("lantern/state/vibe",
                           {"mode": "off"}, qos=1, retain=True)
        return

    if mode == "steady":
        power = float(kwargs.get("power", CFG.get("default_power", 0.8)))
        for m in MOTORS: m.set_power(power)
        await mqtt_publish("lantern/state/vibe",
                           {"mode":"steady","power":round(power,2)},
                           qos=1, retain=True)
        return

    if mode == "pulse":
        on_ms  = int(kwargs.get("on_ms", 100))
        off_ms = int(kwargs.get("off_ms", 100))
        power  = float(kwargs.get("power", 1.0))
        repeats = int(kwargs.get("repeats", 0))  # 0 = infinite

        async def pulse_loop():
            i = 0
            while repeats == 0 or i < repeats:
                for m in MOTORS: m.set_power(power)
                await asyncio.sleep(on_ms / 1000)
                for m in MOTORS: m.off()
                await asyncio.sleep(off_ms / 1000)
                i += 1
        _current_task = asyncio.create_task(pulse_loop())
        await mqtt_publish("lantern/state/vibe",
                           {"mode":"pulse","power":round(power,2)},
                           qos=1, retain=True)
        return

    if mode == "sweep":
        on_ms = int(kwargs.get("on_ms", 450))
        off_ms = int(kwargs.get("off_ms", 50))
        power = float(kwargs.get("power", 0.7))
        duration = float(kwargs.get("duration", 10))

        async def sweep_loop():
            """Top-to-bottom pulsed sweep - exactly like stage1_vibrations"""
            start = time.monotonic()
            while time.monotonic() - start < duration:
                for motor in MOTORS:
                    motor.set_duty_cycle(power)
                    await asyncio.sleep(on_ms / 1000)
                    motor.off()
                    await asyncio.sleep(off_ms / 1000)
                    if time.monotonic() - start >= duration:
                        break

        _current_task = asyncio.create_task(sweep_loop())
        await mqtt_publish("lantern/state/vibe",
                           {"mode":"sweep","on_ms":on_ms,"off_ms":off_ms,"power":round(power,2),"duration":duration},
                           qos=1, retain=True)
        return

    if mode == "soothing":
        min_power = float(kwargs.get("min_power", 0.25))
        max_power = float(kwargs.get("max_power", 0.55))
        frequency = float(kwargs.get("frequency", 0.1))  # 0.1 Hz → one full wave every 10 s
        duration = float(kwargs.get("duration", 10))
        
        async def soothing_loop():
            """Continuous soothing wave-like vibrations - exactly like stage4_continuous_vibes"""
            phase_step = math.pi / 2    # 90° per motor
            phases = [i * phase_step for i in range(len(MOTORS))]

            start = time.monotonic()
            while time.monotonic() - start < duration:
                t = time.monotonic() - start
                for motor, phase in zip(MOTORS, phases):
                    strength = (math.sin(2 * math.pi * frequency * t - phase) + 1) / 2  # 0-1
                    power = min_power + (max_power - min_power) * strength
                    motor.set_duty_cycle(power)
                await asyncio.sleep(0.03)

            # Gentle 0.6 s fade-out
            for step in range(20, -1, -1):
                duty = min_power * step / 20
                for m in MOTORS:
                    m.set_duty_cycle(duty)
                await asyncio.sleep(0.03)

            for m in MOTORS:
                m.off()

        _current_task = asyncio.create_task(soothing_loop())
        await mqtt_publish("lantern/state/vibe",
                           {"mode":"soothing","min_power":min_power,"max_power":max_power,"frequency":frequency,"duration":duration},
                           qos=1, retain=True)
        return

async def vibe_loop():
    # default to off
    for m in MOTORS: m.off()
    await mqtt_publish("lantern/state/vibe", {"mode":"off"}, qos=1, retain=True)

    async for _, cmd in mqtt_subscribe("lantern/cmd/vibe"):
        if not isinstance(cmd, dict) or "mode" not in cmd:
            continue
        try:
            mode = cmd.pop("mode")
            kwargs = {k: v for k, v in cmd.items() if k != "mode"}
            await _set_mode(mode, **kwargs)
        except Exception as e:
            print("Vibe error:", e)

async def main():
    stop = asyncio.Event()
    for s in (signal.SIGINT, signal.SIGTERM):
        asyncio.get_event_loop().add_signal_handler(s, stop.set)
    task = asyncio.create_task(vibe_loop())
    await stop.wait()
    task.cancel()
    for m in MOTORS: m.off()

if __name__ == "__main__":
    asyncio.run(main())

