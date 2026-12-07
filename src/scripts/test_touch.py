#!/usr/bin/env python3
"""
test_touch.py
-------------
Standalone test for touch sensor (GPIO button).
Watches pin state, detects double-taps and holds without MQTT.

Usage:
    python3 test_touch.py [--pin 25] [--hold-time 1.5] [--double-tap-window 0.4]

Depends on:
    - gpiozero
    - pigpio daemon (optional but recommended for hardware edge filtering)
"""

import argparse
import signal
import sys
import time
from typing import Optional

try:
    import gpiozero.pins.pigpio
    from gpiozero import Device, Button
    HAS_GPIO = True
except ImportError:
    HAS_GPIO = False
    print("✗ gpiozero not found. Install with: pip install gpiozero")
    sys.exit(1)

# Configuration
PIN = 25
HOLD_TIME = 1.5
DOUBLE_TAP_WINDOW = 0.4

# Use pigpio daemon if available (better edge detection)
try:
    Device.pin_factory = gpiozero.pins.pigpio.PiGPIOFactory()
    USING_PIGPIO = True
except Exception:
    USING_PIGPIO = False
    print("⚠ pigpio daemon not available (OK, will use default GPIO)")
    print()

btn = None
_last_press: Optional[float] = None
_stats = {"presses": 0, "releases": 0, "holds": 0, "double_taps": 0}


def _on_press():
    """Called when button pressed."""
    global _last_press
    now = time.monotonic()

    # Double-tap detection
    if _last_press is not None and (now - _last_press) < DOUBLE_TAP_WINDOW:
        _last_press = None
        _stats["double_taps"] += 1
        print(
            f"[{time.time():.2f}] 🔄 DOUBLE-TAP detected! "
            f"(gap: {now - _last_press:.3f}s)"
        )
    else:
        _last_press = now
        _stats["presses"] += 1
        print(f"[{time.time():.2f}] 👆 PRESSED (state: {btn.is_pressed})")


def _on_release():
    """Called when button released."""
    _stats["releases"] += 1
    print(f"[{time.time():.2f}] 👆 RELEASED (state: {btn.is_pressed})")


def _on_hold():
    """Called when button held for HOLD_TIME."""
    _stats["holds"] += 1
    print(f"[{time.time():.2f}] 🖱️  HELD for {HOLD_TIME}s")


def main():
    global btn

    print("=" * 70)
    print("Touch Sensor Test")
    print("=" * 70)
    print(f"GPIO Pin: {PIN} (BCM)")
    print(f"Hold Time: {HOLD_TIME}s")
    print(f"Double-Tap Window: {DOUBLE_TAP_WINDOW}s")
    if USING_PIGPIO:
        print("GPIO Driver: pigpio (hardware edge filtering)")
    else:
        print("GPIO Driver: default (software edge filtering)")
    print()

    try:
        btn = Button(
            PIN,
            pull_up=False,  # Touch sensor outputs HIGH when touched
            bounce_time=0.005,  # 5ms debounce
            hold_time=HOLD_TIME,
            hold_repeat=False,
        )

        btn.when_pressed = _on_press
        btn.when_released = _on_release
        btn.when_held = _on_hold

        print("✓ Touch sensor initialized")
        print(f"Initial state: {'PRESSED' if btn.is_pressed else 'NOT PRESSED'}")
        print()
        print("Listening for touch events (Ctrl+C to stop)...")
        print("-" * 70)

        # Keep running and handle signals
        def signal_handler(sig, frame):
            print()
            print("-" * 70)
            print("Statistics:")
            print(f"  Presses:      {_stats['presses']}")
            print(f"  Releases:     {_stats['releases']}")
            print(f"  Holds:        {_stats['holds']}")
            print(f"  Double-Taps:  {_stats['double_taps']}")
            sys.exit(0)

        signal.signal(signal.SIGINT, signal_handler)

        # Block forever
        signal.pause()

    except Exception as e:
        print(f"✗ Error: {e}")
        sys.exit(1)
    finally:
        if btn:
            btn.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Test touch sensor (GPIO button)")
    parser.add_argument("--pin", type=int, default=PIN, help=f"GPIO pin number (default: {PIN})")
    parser.add_argument("--hold-time", type=float, default=HOLD_TIME, help=f"Hold duration (default: {HOLD_TIME}s)")
    parser.add_argument(
        "--double-tap-window",
        type=float,
        default=DOUBLE_TAP_WINDOW,
        help=f"Max gap for double-tap (default: {DOUBLE_TAP_WINDOW}s)",
    )
    args = parser.parse_args()

    PIN = args.pin
    HOLD_TIME = args.hold_time
    DOUBLE_TAP_WINDOW = args.double_tap_window

    main()
