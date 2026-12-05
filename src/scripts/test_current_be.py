#!/usr/bin/env python3
"""
test_current_be.py
------------------
Same as test_current.py but writes the calibration register using
write_i2c_block_data([high, low]) instead of write_word_data.

Run both scripts and compare the stored calibration register value
and the current/shunt cross-check to determine which byte order is correct.

    python3 test_current.py       # uses write_word_data  (LE on the wire)
    python3 test_current_be.py    # uses write_i2c_block_data  (explicit BE)
"""

import time
from smbus2 import SMBus

ADDR        = 0x40
CALIB_REG   = 0x05
CURRENT_REG = 0x04
SHUNT_REG   = 0x01
BUS_V_REG   = 0x02

CALIB = 0x5E10
SCALE = 0.0001

bus = SMBus(1)


def _swap(raw: int) -> int:
    return ((raw << 8) & 0xFF00) | (raw >> 8)


def _signed(raw: int) -> int:
    return raw - 65536 if raw > 32767 else raw


def calibrate():
    """Write calibration using explicit big-endian byte order."""
    bus.write_i2c_block_data(ADDR, CALIB_REG, [CALIB >> 8, CALIB & 0xFF])


def read_calibration_reg() -> int:
    return _swap(bus.read_word_data(ADDR, CALIB_REG))


def read_shunt_uv() -> float:
    return _signed(_swap(bus.read_word_data(ADDR, SHUNT_REG))) * 10.0


def read_current() -> tuple[float, int]:
    raw = _signed(_swap(bus.read_word_data(ADDR, CURRENT_REG)))
    return raw * SCALE, raw


def read_bus_voltage() -> float:
    raw = _swap(bus.read_word_data(ADDR, BUS_V_REG))
    return (raw >> 3) * 0.004


def audit():
    print("=" * 62)
    print("  Calibration Audit  [BE version: write_i2c_block_data]")
    print("=" * 62)

    calibrate()
    stored = read_calibration_reg()
    match = stored == CALIB

    print(f"  Intended CALIB : 0x{CALIB:04X}")
    print(f"  Stored in reg  : 0x{stored:04X}  {'OK' if match else 'MISMATCH'}")

    print()
    if stored > 0:
        implied_r_ohm = 0.04096 / (SCALE * stored)
        print(f"  Implied R_shunt : {implied_r_ohm * 1000:.2f} mΩ  (from stored Cal={stored})")

        shunt_uv = read_shunt_uv()
        amps_reg, _ = read_current()
        amps_shunt = (shunt_uv * 1e-6) / implied_r_ohm

        print(f"  Shunt voltage   : {shunt_uv:.1f} µV")
        print(f"  Current (reg)   : {amps_reg * 1000:.3f} mA")
        print(f"  Current (shunt) : {amps_shunt * 1000:.3f} mA  (shunt / R, no cal)")
        delta_pct = abs(amps_reg - amps_shunt) / max(abs(amps_shunt), 1e-9) * 100
        if abs(amps_shunt) < 0.0005:
            print("  (load too small for cross-check — apply a known load and re-run)")
        elif delta_pct < 5:
            print(f"  Cross-check     : OK ({delta_pct:.1f}% delta)")
        else:
            print(f"  Cross-check     : FAIL ({delta_pct:.1f}% delta — scale is wrong)")
    else:
        print("  Calibration register is 0 — current register will always read 0.")

    print("=" * 62)
    print()


if __name__ == "__main__":
    print()
    try:
        audit()

        print("Streaming live readings (Ctrl+C to stop)...")
        print("-" * 62)
        print(f"{'Time (s)':<10} {'Current (mA)':<16} {'Shunt (µV)':<14} {'Bus (V)':<10} {'Raw'}")
        print("-" * 62)

        start = time.time()
        count = 0
        while True:
            elapsed = time.time() - start
            amps, raw = read_current()
            shunt_uv = read_shunt_uv()
            volts = read_bus_voltage()
            count += 1
            raw_str = f"0x{raw:04X}" if raw >= 0 else f"-0x{(-raw):04X}"
            print(f"{elapsed:>9.2f}  {amps*1000:>13.3f}  {shunt_uv:>12.1f}  {volts:>8.3f}  {raw_str}")
            time.sleep(0.5)

    except KeyboardInterrupt:
        print()
        print("-" * 62)
        print(f"Stopped after {count} samples.")
    except Exception as e:
        print(f"Error: {e}")
        raise
    finally:
        bus.close()
