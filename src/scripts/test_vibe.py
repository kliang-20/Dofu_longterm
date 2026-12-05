#!/usr/bin/env python3
"""
test_vibe.py
------------
Standalone test for vibration actuators (PWM via pigpio).
Tests all motor modes: steady, pulse, sweep, soothing without MQTT.

Usage:
    python3 test_vibe.py [--pins 17,27,22,23]

Depends on:
    - pigpio daemon running
    - gpiozero
"""

import argparse
import asyncio
import math
import signal
import sys
import time
from typing import Optional

try:
    import gpiozero.pins.pigpio
    from gpiozero import Device

    Device.pin_factory = gpiozero.pins.pigpio.PiGPIOFactory()
    from gpiozero import PWMOutputDevice, DigitalOutputDevice
except ImportError:
    print("✗ gpiozero or pigpio not found")
    print("Install with: pip install gpiozero pigpio")
    sys.exit(1)

# Configuration
DEFAULT_PWM_PINS = [17, 22, 10]
DEFAULT_EN_PINS = [27, 23, 11]
FREQ = 25000  # 25 kHz

motors = []


class VibeMotor:
    def __init__(self, pwm_pin: int, en_pin: int):
        self.pwm = PWMOutputDevice(pwm_pin, frequency=FREQ, initial_value=0)
        self.en = DigitalOutputDevice(en_pin, initial_value=False)
        self.pwm_pin = pwm_pin
        self.en_pin = en_pin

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

    def __repr__(self):
        return f"VibeMotor(PWM={self.pwm_pin}, EN={self.en_pin})"


async def test_steady():
    """Test steady continuous vibration."""
    print()
    print("Test: Steady Mode")
    print("-" * 70)

    for power in [0.3, 0.5, 0.8, 1.0]:
        print(f"  Power {power:.1%}...")
        for motor in motors:
            motor.set_power(power)
        await asyncio.sleep(1)

    print("  Stopping...")
    for motor in motors:
        motor.off()
    await asyncio.sleep(0.5)


async def test_pulse():
    """Test pulse mode (on/off cycles)."""
    print()
    print("Test: Pulse Mode")
    print("-" * 70)

    configs = [
        (100, 100, 0.8, "100ms on/off @ 80%"),
        (200, 200, 1.0, "200ms on/off @ 100%"),
        (50, 150, 0.6, "50ms on/150ms off @ 60%"),
    ]

    for on_ms, off_ms, power, label in configs:
        print(f"  {label}...")
        for _ in range(5):  # 5 pulses
            for motor in motors:
                motor.set_power(power)
            await asyncio.sleep(on_ms / 1000)
            for motor in motors:
                motor.off()
            await asyncio.sleep(off_ms / 1000)
        await asyncio.sleep(0.3)

    print("  Stopping...")
    for motor in motors:
        motor.off()


async def test_sweep():
    """Test sweep mode (top-to-bottom pulsed activation)."""
    print()
    print("Test: Sweep Mode (Sequential Pulse)")
    print("-" * 70)

    print("  Sweep 1: 450ms on / 50ms off @ 70%...")
    duration = 3.0
    on_ms = 450
    off_ms = 50
    power = 0.7
    start = time.monotonic()

    while time.monotonic() - start < duration:
        for motor in motors:
            motor.set_duty_cycle(power)
            await asyncio.sleep(on_ms / 1000)
            motor.off()
            await asyncio.sleep(off_ms / 1000)
            if time.monotonic() - start >= duration:
                break

    await asyncio.sleep(0.5)

    print("  Sweep 2: 200ms on / 100ms off @ 90%...")
    duration = 3.0
    on_ms = 200
    off_ms = 100
    power = 0.9
    start = time.monotonic()

    while time.monotonic() - start < duration:
        for motor in motors:
            motor.set_duty_cycle(power)
            await asyncio.sleep(on_ms / 1000)
            motor.off()
            await asyncio.sleep(off_ms / 1000)
            if time.monotonic() - start >= duration:
                break

    print("  Stopping...")
    for motor in motors:
        motor.off()


async def test_soothing():
    """Test soothing mode (continuous wave pattern across motors)."""
    print()
    print("Test: Soothing Mode (Wave Pattern)")
    print("-" * 70)

    print("  Soothing wave @ 0.1 Hz (10s period), 0.25–0.55 power range...")

    min_power = 0.25
    max_power = 0.55
    frequency = 0.1  # Hz
    duration = 5.0  # seconds

    # Calculate phase shifts for smooth wave across motors
    phase_step = math.pi / 2
    phases = [i * phase_step for i in range(len(motors))]

    start = time.monotonic()
    while time.monotonic() - start < duration:
        t = time.monotonic() - start
        for motor, phase in zip(motors, phases):
            # Sine wave oscillation
            strength = (math.sin(2 * math.pi * frequency * t - phase) + 1) / 2
            power = min_power + (max_power - min_power) * strength
            motor.set_duty_cycle(power)
        await asyncio.sleep(0.03)

    # Fade out
    print("  Fading out over 0.6s...")
    for step in range(20, -1, -1):
        duty = min_power * step / 20
        for motor in motors:
            motor.set_duty_cycle(duty)
        await asyncio.sleep(0.03)

    for motor in motors:
        motor.off()


async def test_all_motors_individually():
    """Test each motor individually."""
    print()
    print("Test: Individual Motor Check")
    print("-" * 70)

    for i, motor in enumerate(motors):
        print(f"  Motor {i + 1} ({motor}): buzzing...")
        motor.set_power(0.7)
        await asyncio.sleep(0.5)
        motor.off()
        await asyncio.sleep(0.2)

    print("  ✓ All motors functional")


async def interactive_mode():
    """Let user control motors interactively."""
    print()
    print("Interactive Control Mode")
    print("-" * 70)
    print("Commands:")
    print("  steady <power>      - all motors at steady power (0.0–1.0)")
    print("  pulse <on> <off> <power> - pulse all motors")
    print("  off                 - stop all motors")
    print("  individual <motor> <power> - control one motor (1–N)")
    print("  wave               - soothing wave for 5s")
    print("  q                  - quit")
    print()

    loop = asyncio.get_event_loop()

    def read_input():
        return input("Command: ").strip().lower()

    while True:
        try:
            cmd_input = await loop.run_in_executor(None, read_input)

            if cmd_input == "q":
                break

            parts = cmd_input.split()
            if not parts:
                continue

            cmd = parts[0]

            if cmd == "steady" and len(parts) > 1:
                try:
                    power = float(parts[1])
                    for motor in motors:
                        motor.set_power(power)
                    print(f"  ✓ All motors @ {power:.1%}")
                except (ValueError, IndexError):
                    print("  Usage: steady <power>")

            elif cmd == "pulse" and len(parts) > 3:
                try:
                    on_ms = int(parts[1])
                    off_ms = int(parts[2])
                    power = float(parts[3])
                    for _ in range(3):
                        for motor in motors:
                            motor.set_power(power)
                        await asyncio.sleep(on_ms / 1000)
                        for motor in motors:
                            motor.off()
                        await asyncio.sleep(off_ms / 1000)
                    print(f"  ✓ Pulsed 3x: {on_ms}ms on/{off_ms}ms off @ {power:.1%}")
                except (ValueError, IndexError):
                    print("  Usage: pulse <on_ms> <off_ms> <power>")

            elif cmd == "off":
                for motor in motors:
                    motor.off()
                print("  ✓ All motors off")

            elif cmd == "individual" and len(parts) > 2:
                try:
                    motor_idx = int(parts[1]) - 1
                    power = float(parts[2])
                    if 0 <= motor_idx < len(motors):
                        motors[motor_idx].set_power(power)
                        print(f"  ✓ Motor {motor_idx + 1} @ {power:.1%}")
                    else:
                        print(f"  ⚠ Motor {motor_idx + 1} not found")
                except (ValueError, IndexError):
                    print("  Usage: individual <motor_num> <power>")

            elif cmd == "wave":
                await test_soothing()

            else:
                print("  ⚠ Unknown command. Try 'steady', 'pulse', 'off', 'individual', 'wave', or 'q'")

        except EOFError:
            break

    # Cleanup
    for motor in motors:
        motor.off()
    print()


async def main():
    global motors

    print("=" * 70)
    print("Vibration Motor Test")
    print("=" * 70)
    print(f"Frequency: {FREQ} Hz")
    print(f"Motors: {len(motors)}")
    for i, motor in enumerate(motors):
        print(f"  {i + 1}. {motor}")
    print()

    try:
        # Ask user what mode
        print("Select test mode:")
        print("  1 = Individual motor check (default)")
        print("  2 = Steady mode")
        print("  3 = Pulse mode")
        print("  4 = Sweep mode")
        print("  5 = Soothing mode")
        print("  6 = All tests in sequence")
        print("  7 = Interactive control")

        mode = input("Choice [1–7]: ").strip() or "1"

        if mode == "2":
            await test_steady()
        elif mode == "3":
            await test_pulse()
        elif mode == "4":
            await test_sweep()
        elif mode == "5":
            await test_soothing()
        elif mode == "6":
            await test_all_motors_individually()
            await test_steady()
            await test_pulse()
            await test_sweep()
            await test_soothing()
        elif mode == "7":
            await interactive_mode()
        else:
            await test_all_motors_individually()

    except KeyboardInterrupt:
        print()
        print("Test interrupted by user")
    except Exception as e:
        print(f"✗ Error: {e}")
        import traceback
        traceback.print_exc()
        sys.exit(1)
    finally:
        for motor in motors:
            motor.off()
        print("✓ All motors released")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Test vibration motors")
    parser.add_argument(
        "--pwm-pins",
        type=lambda s: [int(x) for x in s.split(",")],
        default=DEFAULT_PWM_PINS,
        help=f"PWM pin numbers (default: {','.join(map(str, DEFAULT_PWM_PINS))})",
    )
    parser.add_argument(
        "--en-pins",
        type=lambda s: [int(x) for x in s.split(",")],
        default=DEFAULT_EN_PINS,
        help=f"Enable pin numbers (default: {','.join(map(str, DEFAULT_EN_PINS))})",
    )
    args = parser.parse_args()

    if len(args.pwm_pins) != len(args.en_pins):
        print("✗ Number of PWM pins must equal number of EN pins")
        sys.exit(1)

    # Initialize motors
    for pwm_pin, en_pin in zip(args.pwm_pins, args.en_pins):
        try:
            motors.append(VibeMotor(pwm_pin, en_pin))
        except Exception as e:
            print(f"✗ Failed to initialize motor (PWM={pwm_pin}, EN={en_pin}): {e}")
            sys.exit(1)

    asyncio.run(main())
