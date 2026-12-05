#!/usr/bin/env python3
"""
test_loudness.py
----------------
Standalone test for loudness sensor (I²S microphone via ALSA).
Streams dBFS levels from arecord without MQTT.

Usage:
    python3 test_loudness.py [--device hw:0,0] [--channels 2] [--rate 48000]

Depends on:
    - arecord (ALSA utils)
    - Python 3.7+
"""

import asyncio
import argparse
import math
import signal
import sys
import time
from array import array

# Configuration
DEVICE = "hw:0,0"
FORMAT = "S32_LE"
CHANNELS = 2
RATE = 48000
CHUNK_FRAMES = 2048
PUBLISH_HZ = 15

BYTES_PER_SAMPLE = 4
BYTES_PER_FRAME = BYTES_PER_SAMPLE * CHANNELS
FULL_SCALE = 2147483648.0

_stop_event = None
_proc = None


def _dbfs(samples: array) -> float:
    """Convert samples to dBFS (decibels relative to full scale)."""
    if not samples:
        return float("-inf")
    # RMS -> dBFS
    acc = 0
    for s in samples:
        acc += s * s
    rms = math.sqrt(acc / len(samples))
    return 20.0 * math.log10(rms / FULL_SCALE) if rms > 0 else float("-inf")


async def _launch_arecord():
    """Start arecord process."""
    cmd = [
        "arecord",
        "-D", DEVICE,
        "-f", FORMAT,
        "-c", str(CHANNELS),
        "-r", str(RATE),
        "-q",
    ]
    return await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL
    )


async def loudness_loop():
    """Main loop: read audio frames, compute dBFS, display."""
    global _proc
    try:
        _proc = await _launch_arecord()
    except FileNotFoundError:
        print("✗ arecord not found. Install with: sudo apt-get install alsa-utils")
        sys.exit(1)

    if _proc.stdout is None:
        print("✗ Failed to open arecord stdout")
        sys.exit(1)

    print(f"✓ Started arecord: {DEVICE} @ {RATE} Hz, {CHANNELS} ch, {FORMAT}")
    print()
    print("Reading loudness data (Ctrl+C to stop)...")
    print("-" * 70)
    print(f"{'Time (s)':<10} {'Mono (dBFS)':<15} {'Left (dBFS)':<15} {'Right (dBFS)':<15}")
    print("-" * 70)

    last_pub = 0.0
    min_period = 1.0 / PUBLISH_HZ if PUBLISH_HZ > 0 else 0.0
    read_n = CHUNK_FRAMES * BYTES_PER_FRAME
    start_time = time.time()
    count = 0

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

        s = array('i')  # signed int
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

        now = time.time()
        elapsed = now - start_time
        if now - last_pub >= min_period:
            last_pub = now
            count += 1
            mono_str = f"{mono_db:.1f}" if mono_db != float('-inf') else "-inf"
            l_str = f"{l_db:.1f}" if l_db != float('-inf') else "-inf"
            r_str = f"{r_db:.1f}" if r_db != float('-inf') else "-inf"
            print(f"{elapsed:>9.2f} {mono_str:>14} {l_str:>14} {r_str:>14}")

    print()
    print("-" * 70)
    print(f"Test stopped. Read {count} samples.")


async def main():
    global _stop_event
    _stop_event = asyncio.Event()

    loop = asyncio.get_event_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _stop_event.set)
        except NotImplementedError:
            # signal handlers may not be supported on some systems
            pass

    task = asyncio.create_task(loudness_loop())
    await _stop_event.wait()
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass

    # Cleanup
    try:
        if _proc and _proc.returncode is None:
            _proc.terminate()
            await _proc.wait()
    except Exception:
        pass


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Test loudness sensor (I²S microphone)")
    parser.add_argument("--device", default=DEVICE, help=f"ALSA device (default: {DEVICE})")
    parser.add_argument("--channels", type=int, default=CHANNELS, help=f"Channels (default: {CHANNELS})")
    parser.add_argument("--rate", type=int, default=RATE, help=f"Sample rate Hz (default: {RATE})")
    args = parser.parse_args()

    DEVICE = args.device
    CHANNELS = args.channels
    RATE = args.rate

    print("=" * 70)
    print("Loudness (I²S Microphone) Test")
    print("=" * 70)
    print(f"Device: {DEVICE}")
    print(f"Sample Rate: {RATE} Hz")
    print(f"Channels: {CHANNELS}")
    print(f"Format: {FORMAT}")
    print(f"Chunk Size: {CHUNK_FRAMES} frames")
    print()

    asyncio.run(main())
