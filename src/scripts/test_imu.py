#!/usr/bin/env python3
"""
test_imu.py
-----------
Standalone test for MPU6050 IMU (I2C).
Reads accelerometer and gyroscope data without MQTT.

Usage:
    python3 test_imu.py
"""

import time
import struct
from smbus2 import SMBus

# MPU6050 constants
ADDR = 0x68           # Default I2C address
PWR_MGMT_1 = 0x6B    # Power management
ACCEL_XOUT_H = 0x3B  # Accel X output (high byte)
GYRO_XOUT_H = 0x43   # Gyro X output (high byte)

bus = SMBus(1)

def write_register(reg, val):
    """Write a single byte to a register."""
    try:
        bus.write_byte_data(ADDR, reg, val)
    except Exception as e:
        print(f"✗ Failed to write register 0x{reg:02x}: {e}")
        raise

def read_vector(reg_base):
    """Read 3-axis vector (6 bytes: x, y, z as signed 16-bit BE)."""
    try:
        data = bus.read_i2c_block_data(ADDR, reg_base, 6)
        x = struct.unpack('>h', bytes(data[0:2]))[0]
        y = struct.unpack('>h', bytes(data[2:4]))[0]
        z = struct.unpack('>h', bytes(data[4:6]))[0]
        return x, y, z
    except Exception as e:
        print(f"✗ Failed to read vector at 0x{reg_base:02x}: {e}")
        return None, None, None

def init_imu():
    """Initialize accelerometer and gyroscope."""
    try:
        write_register(PWR_MGMT_1, 0x00)
        time.sleep(0.1)
        print(f"✓ Initialized MPU6050 at 0x{ADDR:02x}")
    except Exception as e:
        print(f"✗ Failed to initialize IMU: {e}")
        raise

if __name__ == "__main__":
    print("=" * 80)
    print("MPU6050 IMU Test")
    print("=" * 80)
    print(f"I2C Address: 0x{ADDR:02x}")
    print()

    try:
        init_imu()
        print()
        print("Reading IMU data (Ctrl+C to stop)...")
        print("-" * 80)
        print(f"{'Time (s)':<10} {'Accel X':<12} {'Accel Y':<12} {'Accel Z':<12} "
              f"{'Gyro X':<12} {'Gyro Y':<12} {'Gyro Z':<12}")
        print("-" * 80)

        start_time = time.time()
        count = 0
        while True:
            elapsed = time.time() - start_time
            ax, ay, az = read_vector(ACCEL_XOUT_H)
            gx, gy, gz = read_vector(GYRO_XOUT_H)

            if ax is not None:
                count += 1
                print(f"{elapsed:>9.2f} {ax:>11} {ay:>11} {az:>11} "
                      f"{gx:>11} {gy:>11} {gz:>11}")
            else:
                print(f"{elapsed:>9.2f} {'ERROR':>11}")

            time.sleep(0.05)  # 50ms poll interval (matching lantern_sensors.imu)

    except KeyboardInterrupt:
        print()
        print("-" * 80)
        print(f"Test stopped. Read {count} samples.")
    except Exception as e:
        print(f"✗ Unexpected error: {e}")
    finally:
        bus.close()
