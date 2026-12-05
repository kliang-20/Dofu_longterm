#!/usr/bin/env python3
"""
test_servo.py
-------------
Standalone test for servo actuator (PWM via pigpio).
Tests smooth interpolated motion without MQTT.

Usage:
    python3 test_servo.py [--pin 12] [--min-us 500] [--max-us 2500]

Depends on:
    - pigpio daemon running
"""

import argparse
import asyncio
import signal
import sys
import time

try:
    import pigpio
except ImportError:
    print("✗ pigpio not found. Install with: pip install pigpio")
    sys.exit(1)

# Configuration
PIN = 12
MIN_US = 500
MAX_US = 2500
TRUE_ZERO_POSITION = 85  # degrees

pi = None


def angle_to_pulse(angle: float) -> int:
    """Convert absolute angle (0–180) to pulse width in microseconds."""
    angle = max(0.0, min(180.0, angle))
    return int(MIN_US + (angle / 180.0) * (MAX_US - MIN_US))


async def move_servo(target_angle: float, duration_ms: int, label: str = ""):
    """Linearly interpolate to target angle (relative) over duration_ms."""
    steps = max(1, int(duration_ms / 50))  # ~20 Hz updates
    start_us = pi.get_servo_pulsewidth(PIN)
    abs_start_angle = 180.0 * (start_us - MIN_US) / (MAX_US - MIN_US)
    rel_start_angle = abs_start_angle - TRUE_ZERO_POSITION

    delta = (target_angle - rel_start_angle) / steps

    print(f"  Moving {label}: {rel_start_angle:.1f}° → {target_angle:.1f}° over {duration_ms}ms")

    for i in range(1, steps + 1):
        rel_angle = rel_start_angle + delta * i
        abs_angle = rel_angle + TRUE_ZERO_POSITION
        abs_angle = max(0.0, min(200.0, abs_angle))  # Clamp
        pi.set_servo_pulsewidth(PIN, angle_to_pulse(abs_angle))
        await asyncio.sleep(duration_ms / steps / 1000)

    print(f"  ✓ Reached {target_angle:.1f}°")


async def test_routine():
    """Run a sequence of servo movements."""
    print()
    print("Starting servo test routine...")
    print("-" * 70)

    # Set to zero
    pi.set_servo_pulsewidth(PIN, angle_to_pulse(TRUE_ZERO_POSITION))
    print(f"✓ Initialized to true zero (85° absolute = 0° relative)")
    await asyncio.sleep(0.5)

    # Smooth sweep sequence
    movements = [
        (20, 1000, "forward swing"),
        (-20, 1000, "backward swing"),
        (0, 500, "return to zero"),
        (45, 1500, "deep forward"),
        (-45, 1500, "deep backward"),
        (0, 800, "back to rest"),
    ]

    for target, duration, label in movements:
        await move_servo(target, duration, label)
        await asyncio.sleep(0.3)

    # Fast pulse test
    print()
    print("  Rapid pulse test:")
    for i in range(5):
        pi.set_servo_pulsewidth(PIN, angle_to_pulse(TRUE_ZERO_POSITION + 15))
        await asyncio.sleep(0.1)
        pi.set_servo_pulsewidth(PIN, angle_to_pulse(TRUE_ZERO_POSITION - 15))
        await asyncio.sleep(0.1)

    # Return to idle
    pi.set_servo_pulsewidth(PIN, angle_to_pulse(TRUE_ZERO_POSITION))
    print()
    print("✓ Test routine complete - servo at rest")


async def interactive_mode():
    """Let user control servo interactively."""
    print()
    print("Interactive mode - enter angle relative to true zero (-85° to +95°)")
    print("  Examples: 0 (rest), 30 (forward), -30 (backward), q (quit)")
    print("-" * 70)

    loop = asyncio.get_event_loop()

    def read_input():
        return input("\nTarget angle: ").strip()

    while True:
        try:
            user_input = await loop.run_in_executor(None, read_input)

            if user_input.lower() == "q":
                break

            try:
                target = float(user_input)
                if -85 <= target <= 95:
                    await move_servo(target, 800, f"user input ({target}°)")
                else:
                    print("  ⚠ Angle must be in range -85° to +95°")
            except ValueError:
                print("  ⚠ Invalid input - enter a number or 'q' to quit")

        except EOFError:
            break

    # Return to idle
    pi.set_servo_pulsewidth(PIN, angle_to_pulse(TRUE_ZERO_POSITION))
    print()
    print("✓ Interactive mode ended")


async def main():
    global pi

    print("=" * 70)
    print("Servo Test")
    print("=" * 70)
    print(f"GPIO Pin: {PIN} (using pigpio)")
    print(f"Pulse Range: {MIN_US}–{MAX_US} µs")
    print(f"True Zero: {TRUE_ZERO_POSITION}° (absolute)")
    print()

    try:
        pi = pigpio.pi()
        if not pi.connected:
            print("✗ pigpiod not running. Start with: sudo pigpiod")
            sys.exit(1)

        print("✓ Connected to pigpiod")
        print()

        # Ask user what mode
        print("Select test mode:")
        print("  1 = Automated routine (default)")
        print("  2 = Interactive control")

        mode = input("Choice [1/2]: ").strip() or "1"

        if mode == "2":
            await interactive_mode()
        else:
            await test_routine()

    except KeyboardInterrupt:
        print()
        print("Test interrupted by user")
    except Exception as e:
        print(f"✗ Error: {e}")
        sys.exit(1)
    finally:
        if pi:
            pi.set_servo_pulsewidth(PIN, 0)  # Idle
            pi.stop()
            print("✓ Servo set to idle and pigpio connection closed")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Test servo actuator")
    parser.add_argument("--pin", type=int, default=PIN, help=f"GPIO pin (default: {PIN})")
    parser.add_argument("--min-us", type=int, default=MIN_US, help=f"Min pulse (default: {MIN_US})")
    parser.add_argument("--max-us", type=int, default=MAX_US, help=f"Max pulse (default: {MAX_US})")
    args = parser.parse_args()

    PIN = args.pin
    MIN_US = args.min_us
    MAX_US = args.max_us

    asyncio.run(main())
