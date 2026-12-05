#!/usr/bin/env python3
"""
test_speaker.py
---------------
Standalone test for speaker/audio actuator (ALSA aplay).
Tests volume control and audio file playback without MQTT.

Usage:
    python3 test_speaker.py [--device plughw:0,0] [--card 0]

Depends on:
    - aplay (ALSA utils)
    - amixer (for volume control)
    - audio files in ./music/ directory
"""

import argparse
import asyncio
import subprocess
import sys
import time
from pathlib import Path

# Configuration
CARD_INDEX = 0
DEVICE = "plughw:0,0"
MIXER_CTL = "Speaker"
MUSIC_DIR = Path(__file__).parent / "music"


def set_volume(percent: int) -> bool:
    """Set system volume via ALSA (0–100 %). Returns True if successful."""
    pct = max(0, min(100, percent))
    result = subprocess.run(
        ["amixer", "-c", str(CARD_INDEX), "sset", MIXER_CTL, f"{pct}%"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    return result.returncode == 0


def get_volume() -> int | None:
    """Get current volume percentage from amixer."""
    try:
        result = subprocess.run(
            ["amixer", "-c", str(CARD_INDEX), "sget", MIXER_CTL],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode == 0:
            # Parse output like: [50%] [50%]
            import re
            match = re.search(r"\[(\d+)%\]", result.stdout)
            if match:
                return int(match.group(1))
    except Exception:
        pass
    return None


async def play_file(wav_path: Path, device: str | None = None) -> bool:
    """Play a WAV file with aplay. Returns True if successful."""
    if device is None:
        device = DEVICE
    if not wav_path.is_file():
        print(f"  ✗ File not found: {wav_path}")
        return False

    print(f"  Playing: {wav_path.name} ({wav_path.stat().st_size / 1024:.1f} KB)")
    cmd = ["aplay", "-D", device, str(wav_path)]

    # Enable amplifier (GPIO 26 high)
    try:
        subprocess.run(["pigs", "w", "26", "1"], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        pass

    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )
        returncode = await proc.wait()
        if returncode == 0:
            print(f"  ✓ Playback complete")
            result = True
        else:
            print(f"  ✗ Playback failed (exit code {returncode})")
            result = False
    except FileNotFoundError:
        print("  ✗ aplay not found. Install with: sudo apt-get install alsa-utils")
        result = False
    except Exception as e:
        print(f"  ✗ Error: {e}")
        result = False
    finally:
        # Disable amplifier (GPIO 26 low)
        try:
            subprocess.run(["pigs", "s", "26", "0"], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception:
            pass
    return result


async def test_volume():
    """Test volume control."""
    print()
    print("Volume Control Test")
    print("-" * 70)

    current = get_volume()
    if current is not None:
        print(f"  Current volume: {current}%")
    else:
        print("  ⚠ Could not read current volume")

    for level in [30, 50, 70, 100, 0, 50]:
        print(f"  Setting volume to {level}%...")
        if set_volume(level):
            actual = get_volume()
            if actual:
                print(f"    ✓ Volume: {actual}%")
            await asyncio.sleep(0.3)
        else:
            print(f"    ⚠ amixer not available (skipping)")
            break

    print()


async def test_playback():
    """Test audio file playback."""
    print()
    print("Audio Playback Test")
    print("-" * 70)

    if not MUSIC_DIR.exists():
        print(f"  ✗ Music directory not found: {MUSIC_DIR}")
        print("  ⚠ Create ./music/ with .wav files to test playback")
        return

    wav_files = list(MUSIC_DIR.glob("*.wav"))
    if not wav_files:
        print(f"  ⚠ No .wav files found in {MUSIC_DIR}")
        print("  Place test .wav files there and try again")
        return

    print(f"  Found {len(wav_files)} audio files:")
    for i, f in enumerate(wav_files[:5], 1):
        print(f"    {i}. {f.name}")
    if len(wav_files) > 5:
        print(f"    ... and {len(wav_files) - 5} more")

    print()
    print("  Playing first 3 files...")
    for wav_file in wav_files[:3]:
        await play_file(wav_file)
        await asyncio.sleep(0.5)

    print()


async def interactive_playback():
    """Let user select files to play."""
    print()
    print("Interactive Playback Mode")
    print("-" * 70)

    if not MUSIC_DIR.exists():
        print(f"✗ Music directory not found: {MUSIC_DIR}")
        return

    wav_files = sorted(MUSIC_DIR.glob("*.wav"))
    if not wav_files:
        print(f"✗ No .wav files in {MUSIC_DIR}")
        return

    print(f"Found {len(wav_files)} audio files:")
    for i, f in enumerate(wav_files, 1):
        size_kb = f.stat().st_size / 1024
        print(f"  {i:2d}. {f.name:<30s} ({size_kb:7.1f} KB)")

    print()
    loop = asyncio.get_event_loop()

    def read_input():
        return input("\nEnter file number to play (or 'q' to quit): ").strip()

    while True:
        try:
            user_input = await loop.run_in_executor(None, read_input)

            if user_input.lower() == "q":
                break

            try:
                idx = int(user_input) - 1
                if 0 <= idx < len(wav_files):
                    await play_file(wav_files[idx])
                else:
                    print("  ⚠ Invalid selection")
            except ValueError:
                print("  ⚠ Enter a number or 'q'")

        except EOFError:
            break

    print()


async def main():
    global CARD_INDEX, DEVICE

    print("=" * 70)
    print("Speaker Test")
    print("=" * 70)
    print(f"ALSA Device: {DEVICE}")
    print(f"Card Index: {CARD_INDEX}")
    print(f"Mixer Control: {MIXER_CTL}")
    print(f"Music Directory: {MUSIC_DIR}")
    print()

    try:
        # Ask user what mode
        print("Select test mode:")
        print("  1 = Volume control test (default)")
        print("  2 = Playback test")
        print("  3 = Interactive playback")

        mode = input("Choice [1/2/3]: ").strip() or "1"

        if mode == "2":
            await test_playback()
        elif mode == "3":
            await interactive_playback()
        else:
            await test_volume()

    except KeyboardInterrupt:
        print()
        print("Test interrupted by user")
    except Exception as e:
        print(f"✗ Error: {e}")
        sys.exit(1)

    print("✓ Speaker test complete")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Test speaker actuator")
    parser.add_argument("--device", default=DEVICE, help=f"ALSA device (default: {DEVICE})")
    parser.add_argument("--card", type=int, default=CARD_INDEX, help=f"Card index (default: {CARD_INDEX})")
    args = parser.parse_args()

    DEVICE = args.device
    CARD_INDEX = args.card

    asyncio.run(main())
