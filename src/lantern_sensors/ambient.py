"""
Ambient Presence Monitor (VAD + RMS + Spectral Flux with Adaptive Floors)
--------------------------------------------------------------------------

Publishes (by default once state changes or at most `publish_hz`):
  topic: lantern/sensor/presence
  payload: {
    "present": bool,            # debounced presence state
    "speech": bool,             # recent VAD
    "speech_s": float,          # smoothed speech score [0..1]
    "rms": float,               # current RMS (linear)
    "dbfs": float,              # current dBFS (calibrated)
    "flux": float,              # current spectral flux (a.u.)
    "floor_rms": float,         # adaptive floor (linear)
    "floor_flux": float,        # adaptive floor (a.u.)
    "fs": 16000,
    "ts": unix_ms
  }

Config (via lantern_common.config.load("presence")):
  device           : ALSA device string (default: "hw:0,0")
  format           : ALSA sample format (default: "S16_LE")
  channels         : must be 1 for VAD (default: 1)
  rate             : sample rate in Hz (default: 16000)
  chunk_frames     : frames per read from arecord (default: 480)  # 30 ms @ 16k
  publish_hz       : max publish rate (default: 10)
  topic            : MQTT topic (default: "lantern/sensor/presence")
  offset_db        : additive calibration in dB (default: 0.0)
  vad_aggressiveness: 0..3 (default: 2)
  on_delay_s       : seconds activity must persist to flip present->True (default: 0.3)
  off_delay_s      : seconds inactivity to flip present->False (default: 5.0)
  rms_margin       : linear margin above floor to mark "loud" (default: 1.5)
  flux_margin      : margin above floor to mark "varied" (default: 200.0)
  ema_alpha        : 0..1 smoothing for floors (default: 0.995)

Notes:
  * Floors adapt **only** while not present to avoid drifting upward during activity.
  * This uses WebRTC VAD (binary) but exposes a smoothed score via a leaky integrator.
  * Spectral flux is computed on 30 ms Hann-windowed frames.
"""

from __future__ import annotations
import asyncio, json, math, signal, sys, time
from array import array
from typing import Optional

try:
    from lantern_common.mqtt import mqtt_publish
    from lantern_common.config import load
except Exception:  # Fallbacks for standalone testing
    async def mqtt_publish(topic: str, payload: dict):
        print(topic, json.dumps(payload))
    def load(name: str):
        return {}

try:
    import webrtcvad
except ImportError:
    webrtcvad = None

import numpy as np

CFG = load("presence")
DEVICE          = CFG.get("device", "plughw:0,0")
FORMAT          = CFG.get("format", "S16_LE")
CHANNELS        = int(CFG.get("channels", 1))
RATE            = int(CFG.get("rate", 16000))
CHUNK_FRAMES    = int(CFG.get("chunk_frames", int(0.03 * 16000)))  # 30 ms
PUBLISH_HZ      = float(CFG.get("publish_hz", 10))
TOPIC           = CFG.get("topic", "lantern/sensor/presence")
OFFSET_DB       = float(CFG.get("offset_db", 0.0))
VAD_AGGR        = int(CFG.get("vad_aggressiveness", 0))  # 0=least strict (more positives), 3=most strict
ON_DELAY_S      = float(CFG.get("on_delay_s", 1.0))  # longer on-delay to avoid flutter
OFF_DELAY_S     = float(CFG.get("off_delay_s", 8.0))
RMS_MARGIN      = float(CFG.get("rms_margin", 1.5))
FLUX_MARGIN     = float(CFG.get("flux_margin", 1200.0))  # absolute add-on around floor
EMA_ALPHA       = float(CFG.get("ema_alpha", 0.995))
FLUX_MULT       = float(CFG.get("flux_mult", 1.4))  # multiplicative margin over floor

BYTES_PER_SAMPLE = 2 if FORMAT.endswith("16_LE") else 4
FULL_SCALE = 32768.0 if BYTES_PER_SAMPLE == 2 else 2147483648.0

if CHANNELS != 1:
    print("[presence] CHANNELS must be 1 for VAD; please set channels: 1 in config.", file=sys.stderr)

_stop_event: Optional[asyncio.Event] = None
_proc: Optional[asyncio.subprocess.Process] = None

# --------------------------- DSP helpers ------------------------------------

_hann_cache: dict[int, np.ndarray] = {}
_prev_mag: Optional[np.ndarray] = None


def _hann(n: int) -> np.ndarray:
    h = _hann_cache.get(n)
    if h is None:
        h = np.hanning(n).astype(np.float32)
        _hann_cache[n] = h
    return h


def _rms_lin(x: np.ndarray) -> float:
    if x.size == 0:
        return 0.0
    return float(np.sqrt(np.mean(x * x)))


def _dbfs_from_rms(rms: float) -> float:
    return (20.0 * math.log10(max(rms, 1e-12) / FULL_SCALE)) + OFFSET_DB


def _spectral_flux(x: np.ndarray) -> float:
    global _prev_mag
    # x is int16 mono frame
    xf = x.astype(np.float32) * _hann(len(x))
    mag = np.abs(np.fft.rfft(xf))
    if _prev_mag is None or _prev_mag.shape != mag.shape:
        _prev_mag = np.zeros_like(mag)
    # Positive changes only
    flux = np.maximum(mag - _prev_mag, 0.0).sum()
    _prev_mag = mag
    return float(flux)


class LeakyIntegrator:
    def __init__(self, rise=0.5, fall=0.98):
        self.y = 0.0
        self.rise = float(rise)
        self.fall = float(fall)
    def step(self, on: bool) -> float:
        target = 1.0 if on else 0.0
        a = self.rise if on else self.fall
        self.y = a * target + (1 - a) * self.y
        return self.y


# ----------------------------- audio I/O -------------------------------------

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


# --------------------------- main processing ---------------------------------

async def presence_loop():
    global _proc
    vad = None
    if webrtcvad is not None:
        vad = webrtcvad.Vad(VAD_AGGR)
    else:
        print("[presence] webrtcvad not installed; running heuristics-only.", file=sys.stderr)

    _proc = await _launch_arecord()
    assert _proc.stdout is not None

    # State
    noise_floor_rms = 500.0  # in linear PCM units
    noise_floor_flux = 1e3
    present = False
    last_flip = time.time()
    last_pub = 0.0
    min_period = 1.0 / max(PUBLISH_HZ, 0.1)

    speech_integrator = LeakyIntegrator(rise=0.6, fall=0.95)

    # Read loop: read CHUNK_FRAMES frames per read
    frame_bytes = CHUNK_FRAMES * BYTES_PER_SAMPLE * CHANNELS

    while True:
        raw = await _proc.stdout.readexactly(frame_bytes)
        # Convert to mono int16 for processing
        if BYTES_PER_SAMPLE == 2:
            x = np.frombuffer(raw, dtype=np.int16)
        else:
            x32 = np.frombuffer(raw, dtype=np.int32)
            x = (x32 >> 16).astype(np.int16)  # crude downcast preserving MSBs
        if CHANNELS > 1:
            x = x.reshape(-1, CHANNELS)[:, 0]

        # Features
        rms = _rms_lin(x.astype(np.float32))
        db = _dbfs_from_rms(rms)
        flux = _spectral_flux(x)

        # VAD (WebRTC expects bytes @ 8/16/32k, specific frame sizes; we use 30 ms)
        speech = False
        if vad is not None and RATE in (8000, 16000, 32000) and CHUNK_FRAMES in (80, 160, 240, 320, 480, 640, 960):
            # WebRTC VAD requires 16-bit PCM bytes. If the capture is S32_LE, downcast to int16
            # and feed the packed 16-bit mono buffer to VAD.
            pcm16_bytes = None
            if BYTES_PER_SAMPLE == 2:
                pcm16_bytes = raw if CHANNELS == 1 else x.astype(np.int16).tobytes()
            else:
                # x is already int16 mono after downcast above
                pcm16_bytes = x.astype(np.int16).tobytes()
            speech = vad.is_speech(pcm16_bytes, RATE)
        speech_s = speech_integrator.step(speech)

        # Update floors only when not present
        if not present:
            noise_floor_rms = EMA_ALPHA * noise_floor_rms + (1 - EMA_ALPHA) * rms
            noise_floor_flux = EMA_ALPHA * noise_floor_flux + (1 - EMA_ALPHA) * flux

        loud = rms > (noise_floor_rms * RMS_MARGIN)
        varied = flux > (noise_floor_flux + FLUX_MARGIN)
        # Combine cues more conservatively: need speech OR (loud AND varied) OR a very strong single cue
        strong_flux = flux > (noise_floor_flux * max(FLUX_MULT, 1.0))
        varied = (flux > (noise_floor_flux + FLUX_MARGIN)) or strong_flux
        active_inst = bool(speech) or (loud and varied) or (strong_flux and rms > noise_floor_rms * 0.9)
        active = active_inst

        now = time.time()
        # Debounce / hysteresis
        if present:
            if not active and (now - last_flip) > OFF_DELAY_S:
                present = False
                last_flip = now
        else:
            if active and (now - last_flip) > ON_DELAY_S:
                present = True
                last_flip = now

        # Publish
        if (now - last_pub) >= min_period:
            last_pub = now
            payload = {
                "present": bool(present),
                "speech": bool(speech),
                "speech_s": round(float(speech_s), 3),
                "rms": round(float(rms), 3),
                "dbfs": round(float(db), 1),
                "flux": round(float(flux), 1),
                "floor_rms": round(float(noise_floor_rms), 3),
                "floor_flux": round(float(noise_floor_flux), 1),
                "fs": RATE,
                "ts": int(now * 1000),
            }
            await mqtt_publish(TOPIC, payload)


async def stop():
    try:
        if _proc and _proc.returncode is None:
            _proc.terminate()
            await _proc.wait()
    except Exception:
        pass


def _init_signals(loop: asyncio.AbstractEventLoop):
    global _stop_event
    _stop_event = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, _stop_event.set)


async def main():
    loop = asyncio.get_running_loop()
    _init_signals(loop)
    task = asyncio.create_task(presence_loop())

    await _stop_event.wait()
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    await stop()


if __name__ == "__main__":
    asyncio.run(main())

