"""
lantern_sensors.imu
-------------------
Reads MPU6050 via I2C, publishes:
  - lantern/sensor/imu : {"ax":..., "ay":..., "az":..., "gx":..., "gy":..., "gz":..., "ts":...}
"""

import asyncio, logging, signal, time, struct
from smbus2 import SMBus
from lantern_common.mqtt import mqtt_publish
from lantern_common.config import load

log = logging.getLogger("lantern.imu")

CFG = load("imu")
ADDR = CFG.get("addr", 0x68)
POLL_MS = CFG.get("poll_ms", 50)
log.info("Config: addr=0x%02x, poll_ms=%d", ADDR, POLL_MS)

PWR_MGMT_1 = 0x6B
ACCEL_XOUT_H = 0x3B
GYRO_XOUT_H = 0x43

bus = SMBus(1)

def write_register(reg, val):
    bus.write_byte_data(ADDR, reg, val)

def read_vector(reg_base):
    data = bus.read_i2c_block_data(ADDR, reg_base, 6)
    x = struct.unpack('>h', bytes(data[0:2]))[0]
    y = struct.unpack('>h', bytes(data[2:4]))[0]
    z = struct.unpack('>h', bytes(data[4:6]))[0]
    return x, y, z

async def imu_loop():
    try:
        write_register(PWR_MGMT_1, 0x00)
        await asyncio.sleep(0.1)
        log.info("IMU initialized at 0x%02x, polling every %dms", ADDR, POLL_MS)
    except Exception as e:
        log.error("Failed to initialize IMU: %s", e)
        return

    while True:
        try:
            ts = time.time()
            mono_ts = time.monotonic()
            ax, ay, az = read_vector(ACCEL_XOUT_H)
            gx, gy, gz = read_vector(GYRO_XOUT_H)

            await mqtt_publish("lantern/sensor/imu",
                               {"ax": ax, "ay": ay, "az": az,
                                "gx": gx, "gy": gy, "gz": gz,
                                "ts": ts, "mono_ts": mono_ts},
                               qos=0)
        except Exception as e:
            log.error("IMU read/publish error: %s", e)

        await asyncio.sleep(POLL_MS / 1000)

async def main():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s"
    )
    log.info("Starting IMU sensor")
    stop = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        asyncio.get_event_loop().add_signal_handler(sig, stop.set)
    task = asyncio.create_task(imu_loop())
    await stop.wait()
    task.cancel()
    log.info("IMU sensor stopped")

if __name__ == "__main__":
    asyncio.run(main())

