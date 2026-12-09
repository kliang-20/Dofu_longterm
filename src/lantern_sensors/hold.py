"""
lantern_sensors.hold
--------------------
Held-state sensing with an MPR121 capacitive sensor (Adafruit breakout) on the
Pi's I2C bus. Used only to record whether the participant is holding the
lantern during a session; it never starts or stops anything. Session activation
is the GPIO touch button (lantern_sensors.touch).

State (retained):
  lantern/sensor/hold             {"held": true/false}

Per-reading sample (every poll, for the touch log in lantern_logging):
  lantern/sensor/hold/sample      {"mask": int, "delta": [12 ints], "ts": float}
  mask bit i = pad i is touched; delta = baseline - filtered (bigger = stronger touch)

Debug stream (only when hold.raw_publish_ms > 0):
  lantern/sensor/hold/raw         {"filt": [...], "base": [...], "delta": [...],
                                   "mask": int, "ts": float}

"held" is true while at least `min_electrodes` of the configured `electrodes`
report touched. The logging node records changes while a session is running.

Standalone check on the Pi (prints a live table, publishes nothing):
  python3 -m lantern_sensors.hold --print
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import signal
import time
from typing import List, Optional, Tuple

from smbus2 import SMBus, i2c_msg

from lantern_common.mqtt import mqtt_publish
from lantern_common.config import load

log = logging.getLogger("lantern.hold")

# -----------------------------------------------------------------------------
# Configuration (config.yml, section `hold:`; every key is optional)
# -----------------------------------------------------------------------------
CFG = load("hold")
I2C_BUS: int            = CFG.get("bus", 1)
ADDR: int               = CFG.get("addr", 0x5A)
POLL_MS: int            = CFG.get("poll_ms", 50)
ELECTRODES: List[int]   = list(CFG.get("electrodes", list(range(12))))
MIN_ELECTRODES: int     = CFG.get("min_electrodes", 1)
TOUCH_THR: int          = CFG.get("touch_threshold", 35)
RELEASE_THR: int        = CFG.get("release_threshold", 20)
DEBOUNCE_TOUCH: int     = CFG.get("debounce_touch", 0)    # 0-7 samples
DEBOUNCE_RELEASE: int   = CFG.get("debounce_release", 2)  # 0-7 samples
BASELINE_MODE: str      = CFG.get("baseline_mode", "slow")  # slow | fast | fixed
CL_INIT: int            = CFG.get("cl_init", 0b10)        # 0b10 = Adafruit default
CHARGE_CURRENT_UA: int  = CFG.get("charge_current_ua", 16)  # 1-63 uA
AFE2: int               = CFG.get("afe2", 0x20)  # CDT 0.5us | SFI 4 | ESI 1ms
STUCK_TIMEOUT_S: float  = CFG.get("stuck_timeout_s", 0)   # 0 = never auto-recalibrate
RAW_PUBLISH_MS: int     = CFG.get("raw_publish_ms", 0)    # 0 = no raw stream

# -----------------------------------------------------------------------------
# MPR121 registers (NXP/Freescale MPR121 datasheet, Table 1)
# -----------------------------------------------------------------------------
REG_STATUS   = 0x00   # 0x00-0x01 touch status, 0x01 bit 7 = OVCF
REG_FILT     = 0x04   # 0x04-0x1D filtered data, 10-bit little-endian
REG_BASE     = 0x1E   # 0x1E-0x2A baseline, bits D9..D2
REG_FILTERS  = 0x2B   # 0x2B-0x35 MHDR NHDR NCLR FDLR MHDF NHDF NCLF FDLF NHDT NCLT FDLT
REG_TTH      = 0x41   # touch threshold E0; release threshold is +1, next electrode +2
REG_DEBOUNCE = 0x5B
REG_AFE1     = 0x5C
REG_AFE2     = 0x5D
REG_ECR      = 0x5E
REG_RESET    = 0x80

FILTERS = {
    #         MHDR  NHDR  NCLR  FDLR  MHDF  NHDF  NCLF  FDLF  NHDT  NCLT  FDLT
    "fast":  (0x01, 0x01, 0x0E, 0x00, 0x01, 0x05, 0x01, 0x00, 0x00, 0x00, 0x00),
    # Asymmetric: rising stays quick so a negative delta recovers after a hand
    # leaves; falling is very slow so a lingering hand isn't absorbed.
    # NHDT=0 freezes the baseline while an electrode is touched.
    "slow":  (0x01, 0x01, 0x0E, 0x00, 0x01, 0x01, 0xFF, 0xFF, 0x00, 0x00, 0x00),
}
FILTERS["fixed"] = FILTERS["slow"]   # tracking is locked anyway (CL=01)

SNAPSHOT_LEN = 0x2B   # one read of 0x00..0x2A: all values from the same moment


class MPR121:
    """Minimal MPR121 driver over smbus2."""

    def __init__(self, bus: int, addr: int) -> None:
        self.bus = SMBus(bus)
        self.addr = addr
        self._last_base = [0] * 12
        self._ele_bits = max(ELECTRODES) + 1 if ELECTRODES else 12

    # -- low level ------------------------------------------------------------
    def _w(self, reg: int, val: int) -> None:
        self.bus.write_byte_data(self.addr, reg, val & 0xFF)

    def _r(self, reg: int) -> int:
        return self.bus.read_byte_data(self.addr, reg)

    def _read_block(self, reg: int, n: int) -> bytes:
        # smbus2's read_i2c_block_data is limited to 32 bytes; use a combined
        # write+read transaction so the whole 43-byte snapshot is one read.
        wr = i2c_msg.write(self.addr, [reg])
        rd = i2c_msg.read(self.addr, n)
        self.bus.i2c_rdwr(wr, rd)
        return bytes(rd)

    # -- setup ----------------------------------------------------------------
    def init(self) -> None:
        self._w(REG_RESET, 0x63)               # soft reset (also clears OVCF)
        time.sleep(0.001)
        self._w(REG_ECR, 0x00)                 # stop mode to configure
        if self._r(REG_AFE2) != 0x24:
            raise RuntimeError("MPR121 at 0x%02X did not reset correctly" % self.addr)

        for i in range(12):
            self._w(REG_TTH + 2 * i, TOUCH_THR)
            self._w(REG_TTH + 2 * i + 1, RELEASE_THR)
        for i, val in enumerate(FILTERS.get(BASELINE_MODE, FILTERS["slow"])):
            self._w(REG_FILTERS + i, val)
        self._w(REG_DEBOUNCE, ((DEBOUNCE_RELEASE & 7) << 4) | (DEBOUNCE_TOUCH & 7))
        self._w(REG_AFE1, CHARGE_CURRENT_UA & 0x3F)   # FFI = 6 samples
        self._w(REG_AFE2, AFE2)

        # Run, tracking on, baseline seeded from the first reading.
        self._w(REG_ECR, ((CL_INIT & 3) << 6) | self._ele_bits)
        if BASELINE_MODE == "fixed":
            time.sleep(0.2)                    # nothing should touch it now
            self._w(REG_ECR, 0x00)
            self._w(REG_ECR, (0b01 << 6) | self._ele_bits)   # CL=01: locked

        self._last_base = [0] * 12
        log.info("MPR121 ready at 0x%02X: electrodes=%s mode=%s thr=%d/%d",
                 self.addr, ELECTRODES, BASELINE_MODE, TOUCH_THR, RELEASE_THR)

    def healthy(self) -> bool:
        """False if the chip dropped out of run mode (reset, brownout, OVCF)."""
        status_hi = self._r(REG_STATUS + 1)
        ecr = self._r(REG_ECR)
        if status_hi & 0x80:
            log.warning("MPR121 over-current flag set")
            return False
        if ecr & 0x0F == 0:
            log.warning("MPR121 not in run mode (ECR=0x%02X)", ecr)
            return False
        return True

    # -- reading --------------------------------------------------------------
    def snapshot(self) -> Tuple[int, List[int], List[int]]:
        """Returns (touch_mask, filtered[12], baseline[12])."""
        d = self._read_block(REG_STATUS, SNAPSHOT_LEN)
        mask = (d[0] | (d[1] << 8)) & 0x0FFF
        filt = [d[REG_FILT + 2 * i] | ((d[REG_FILT + 2 * i + 1] & 0x03) << 8)
                for i in range(12)]
        for i in range(12):
            b = d[REG_BASE + i]
            if b:   # a 0 readback was seen during bench testing; keep last good
                self._last_base[i] = b << 2
        return mask, filt, list(self._last_base)

    def close(self) -> None:
        try:
            self._w(REG_ECR, 0x00)
        finally:
            self.bus.close()


# -----------------------------------------------------------------------------
# MQTT helpers
# -----------------------------------------------------------------------------
PRINT_ONLY = False


async def _publish_state(held: bool) -> None:
    if PRINT_ONLY:
        print(">> held" if held else ">> released")
        return
    await mqtt_publish("lantern/sensor/hold", {"held": held}, qos=1, retain=True)


def _print_table(mask: int, filt: List[int], base: List[int]) -> None:
    row = lambda label, vals: print(label + " ".join("%-5s" % v for v in vals))
    row("     ", ["E%d" % i for i in range(12)])
    row("filt ", filt)
    row("base ", base)
    row("dlt  ", [base[i] - filt[i] for i in range(12)])
    row("tch  ", ["X" if mask & (1 << i) else "." for i in range(12)])
    print()


# -----------------------------------------------------------------------------
# Main loop
# -----------------------------------------------------------------------------
async def hold_loop(stop: asyncio.Event) -> None:
    sensor = MPR121(I2C_BUS, ADDR)
    poll = POLL_MS / 1000

    # Retry init until the chip answers (e.g. booted before power settled).
    while not stop.is_set():
        try:
            sensor.init()
            break
        except Exception as e:
            log.error("MPR121 init failed: %s (retrying in 5 s)", e)
            await asyncio.sleep(5)

    held = False
    touch_start: Optional[float] = None
    last_raw = last_health = last_print = 0.0
    errors = 0
    first = True

    while not stop.is_set():
        now = time.monotonic()
        try:
            if now - last_health >= 1.0:
                last_health = now
                if not sensor.healthy():
                    sensor.init()
            mask, filt, base = sensor.snapshot()
            errors = 0
        except Exception as e:
            errors += 1
            log.error("MPR121 read error (%d): %s", errors, e)
            if errors >= 5:
                try:
                    sensor.init()
                    errors = 0
                except Exception as e2:
                    log.error("MPR121 re-init failed: %s", e2)
                await asyncio.sleep(1.0)
            else:
                await asyncio.sleep(poll)
            continue

        count = sum(1 for i in ELECTRODES if mask & (1 << i))
        now_held = count >= MIN_ELECTRODES

        if first:
            first = False
            held = now_held
            touch_start = now if held else None
            await _publish_state(held)
        elif now_held and not held:                       # picked up / grasped
            held, touch_start = True, now
            await _publish_state(True)
        elif held and not now_held:                       # release
            held, touch_start = False, None
            await _publish_state(False)

        if held and touch_start is not None:
            if STUCK_TIMEOUT_S and now - touch_start >= STUCK_TIMEOUT_S:
                # Held far longer than any real session: assume the baseline
                # is stuck and re-seed it from the current reading.
                log.warning("Held %.0f s, recalibrating", now - touch_start)
                sensor.init()
                held, touch_start = False, None
                await _publish_state(False)

        delta = [base[i] - filt[i] for i in range(12)]
        if not PRINT_ONLY:
            # Every reading; the logging node decides what to keep
            # (all of them during a session, only touched ones otherwise).
            await mqtt_publish("lantern/sensor/hold/sample",
                               {"mask": mask, "delta": delta, "ts": time.time()}, qos=0)

        if RAW_PUBLISH_MS and not PRINT_ONLY and now - last_raw >= RAW_PUBLISH_MS / 1000:
            last_raw = now
            await mqtt_publish("lantern/sensor/hold/raw", {
                "filt": filt, "base": base,
                "delta": delta, "mask": mask, "ts": time.time()}, qos=0)

        if PRINT_ONLY and now - last_print >= 0.2:
            last_print = now
            _print_table(mask, filt, base)

        await asyncio.sleep(poll)

    sensor.close()


async def _main() -> None:
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    await hold_loop(stop)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="MPR121 hold detection")
    ap.add_argument("--print", action="store_true",
                    help="print a live table and events instead of publishing MQTT")
    PRINT_ONLY = ap.parse_args().print
    if not logging.getLogger().handlers:
        logging.basicConfig(level=logging.INFO,
                            format="%(asctime)s %(name)s %(levelname)s %(message)s")
    asyncio.run(_main())
