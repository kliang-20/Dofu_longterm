"""
lantern_sensors.current
-----------------------
Reads INA219 current sensor via I2C.

Publishes:
  lantern/sensor/current : {"a": <amps>, "ts": <timestamp>}
"""

import asyncio, signal, time
from smbus2 import SMBus
from lantern_common.mqtt import mqtt_publish
from lantern_common.config import load

CFG = load("current")
ADDR = CFG.get("addr", 0x40)
POLL_MS = CFG.get("poll_ms", 50)
CALIB = CFG.get("calib", 0x5E10)
SCALE = CFG.get("scale", 0.0001)

CALIB_REG = 0x05
CURRENT_REG = 0x04

bus = SMBus(1)

def calibrate():
    bus.write_word_data(ADDR, CALIB_REG, CALIB)

def read_current():
    raw = bus.read_word_data(ADDR, CURRENT_REG)
    # INA219 uses big-endian
    raw = ((raw << 8) & 0xFF00) + (raw >> 8)
    if raw > 32767:
        raw -= 65536
    return raw * SCALE

async def current_loop():
    calibrate()
    while True:
        amps = read_current()
        ts = time.time()
        await mqtt_publish("lantern/sensor/current", {"a": amps, "ts": ts}, qos=0)
        await asyncio.sleep(POLL_MS / 1000)

async def main():
    stop = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        asyncio.get_event_loop().add_signal_handler(sig, stop.set)
    task = asyncio.create_task(current_loop())
    await stop.wait()
    task.cancel()

if __name__ == "__main__":
    asyncio.run(main())

