"""
lantern_sensors.loundness
----------------------------
Streams loudness (dBFS) from an I²S mic via ALSA `arecord` and publishes to MQTT.

Publishes:
  lantern/sensor/loundness : {"db": <mono dBFS>, "l": <left dBFS>, "r": <right dBFS>, "ts": <unix_ms>}

Config (via lantern_common.config.load("loundness")):
  device      : ALSA device string (default: "hw:0,0")
  format      : ALSA sample format (default: "S32_LE")
  channels    : 1 or 2 (default: 2)
  rate        : sample rate in Hz (default: 48000)
  chunk_frames: frames per read (default: 2048)
  publish_hz  : max publish rate (default: 15)
  topic       : MQTT topic (default: "lantern/sensor/loundness")
  offset_db   : additive calibration in dB (default: 0.0)

Depends on:
  - arecord (ALSA utils)
  - lantern_common.mqtt.mqtt_publish
  - lantern_common.config.load
"""

import asyncio, json, math, signal, sys, time
from array import array
from lantern_common.mqtt import mqtt_publish
from lantern_common.config import load

CFG = load("loudness")
DEVICE        = CFG.get("device", "hw:1,0")
FORMAT        = CFG.get("format", "S32_LE")
CHANNELS      = int(CFG.get("channels", 2))
RATE          = int(CFG.get("rate", 48000))
CHUNK_FRAMES  = int(CFG.get("chunk_frames", 2048))
PUBLISH_HZ    = float(CFG.get("publish_hz", 15))
TOPIC         = CFG.get("topic", "lantern/sensor/loudness")
OFFSET_DB     = float(CFG.get("offset_db", 65.0))

BYTES_PER_SAMPLE = 4 if FORMAT.endswith("32_LE") else 2
BYTES_PER_FRAME  = BYTES_PER_SAMPLE * CHANNELS
FULL_SCALE = 2147483648.0 if BYTES_PER_SAMPLE == 4 else 32768.0

_stop_event: asyncio.Event | None = None
_proc: asyncio.subprocess.Process | None = None


def _dbfs(samples: array) -> float:
    if not samples:
        return float("-inf")
    acc = 0
    for s in samples:
        acc += s * s
    rms = math.sqrt(acc / len(samples))
    return 20.0 * math.log10(rms / FULL_SCALE) if rms > 0 else float("-inf")


async def _launch_arecord() -> asyncio.subprocess.Process:
    cmd = [
        "arecord",
        "-D", DEVICE,
        "-f", FORMAT,
        "-c", str(CHANNELS),
        "-r", str(RATE),
        "-q",
    ]
    return await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE)


async def loudness_loop():
    global _proc
    _proc = await _launch_arecord()
    assert _proc.stdout is not None

    last_pub = 0.0
    min_period = 1.0 / PUBLISH_HZ if PUBLISH_HZ > 0 else 0.0

    # Read exact byte counts to keep framing aligned
    read_n = CHUNK_FRAMES * BYTES_PER_FRAME

    # Pre-allocate arrays for speed
    sample_type = 'i' if BYTES_PER_SAMPLE == 4 else 'h'

    while not _stop_event.is_set():
        try:
            buf = await _proc.stdout.readexactly(read_n)
        except asyncio.IncompleteReadError as e:
            if e.partial:
                buf = e.partial
            else:
                break
        if not buf:
            break

        s = array(sample_type)
        s.frombytes(buf)
        if sys.byteorder != 'little':
            s.byteswap()

        if CHANNELS == 1:
            l = s
            r = s
        else:
            l = s[0::CHANNELS]
            r = s[1::CHANNELS]

        l_db = _dbfs(l)
        r_db = _dbfs(r)

        # Mono loudness as energy sum of L+R
        if CHANNELS == 1:
            mono_db = l_db
        else:
            # Combine RMS values correctly (sqrt of sum of squares)
            l_lin = 10 ** (l_db / 20) if l_db != float('-inf') else 0.0
            r_lin = 10 ** (r_db / 20) if r_db != float('-inf') else 0.0
            mono_lin = math.sqrt(l_lin * l_lin + r_lin * r_lin)
            mono_db = 20 * math.log10(mono_lin) if mono_lin > 0 else float('-inf')

        # Apply optional calibration
        l_db += OFFSET_DB if l_db != float('-inf') else 0.0
        r_db += OFFSET_DB if r_db != float('-inf') else 0.0
        mono_db += OFFSET_DB if mono_db != float('-inf') else 0.0

        now = time.time()
        if now - last_pub >= min_period:
            last_pub = now
            payload = {
                "db": round(mono_db, 1) if mono_db != float('-inf') else -999.9,
                "l":  round(l_db, 1)    if l_db   != float('-inf') else -999.9,
                "r":  round(r_db, 1)    if r_db   != float('-inf') else -999.9,
                "ts": int(now * 1000),
            }
            await mqtt_publish(TOPIC, payload)

    # Drain & close
    try:
        if _proc and _proc.returncode is None:
            _proc.terminate()
            await _proc.wait()
    except Exception:
        pass


async def stop():
    if _stop_event and not _stop_event.is_set():
        _stop_event.set()


async def main():
    global _stop_event
    _stop_event = asyncio.Event()

    loop = asyncio.get_event_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _stop_event.set)
        except NotImplementedError:
            # signal handlers may not be supported (e.g., Windows)
            pass

    task = asyncio.create_task(loudness_loop())

    # Exit if loudness_loop dies unexpectedly so launch.py can see the crash
    done, _ = await asyncio.wait(
        [task, asyncio.create_task(_stop_event.wait())],
        return_when=asyncio.FIRST_COMPLETED,
    )
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    await stop()


if __name__ == "__main__":
    asyncio.run(main())
