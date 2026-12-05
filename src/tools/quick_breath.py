#!/usr/bin/env python
"""
quick_breath.py - Standalone breathing exercise launcher & calibrator
---------------------------------------------------------
Runs a quick breathing exercise. Can also calibrate breathing timing
based on user input.

Usage:
    python -m tools.quick_breath --mode deep          # Standard 3 deep breaths
    python -m tools.quick_breath --calibrate          # Run calibration wizard
    python -m tools.quick_breath --mode normal        # 1 minute normal breaths

The script:
1. Launches required actuator nodes
2. (Optional) Runs calibration loop to time your breathing
3. Runs the breathing exercise
4. Cleanly exits
"""

import asyncio
import argparse
import logging
import os
import signal
import sys
import time
import re
from pathlib import Path

# Setup paths for imports
VENV = Path.home() / "lantern/venv/bin/python"
SRC = Path.home() / "lantern/src"
CONFIG_PATH = Path.home() / "lantern/config.yml"
os.environ["PYTHONPATH"] = str(SRC)
sys.path.insert(0, str(SRC))

from lantern_common.mqtt import mqtt_publish
from lantern_common.config import load

log = logging.getLogger("lantern.quick_breath")

# Actuator nodes required for breathing exercises
NODES = [
    ("servo", "lantern_actuators.servo"),
    ("speaker", "lantern_actuators.speaker"),
    ("vibe", "lantern_actuators.vibe"),
]

COLORS = ["32", "33", "35", "36", "31", "34", "37"]  # ANSI colour codes per node

# Default Deep Breath Ratios (based on total 13000ms cycle)
# Used to scale the custom duration back to specific phases
DEEP_RATIOS = {
    "inhale": 2000 / 6000,
    "in_pause": 1000 / 6000,
    "exhale": 2000 / 6000,
    "out_pause": 1000 / 6000
}

NORMAL_RATIOS = {
    "inhale": 2000 / 5700,
    "in_pause": 1300 / 5700,
    "exhale": 2550 / 5700,
    "out_pause": 850 / 5700
    }

async def ainput(prompt: str = ""):
    """Async wrapper for input to prevent blocking the event loop."""
    return await asyncio.get_event_loop().run_in_executor(None, input, prompt)

def update_config_file(deep_params, normal_params):
    """Updates the breathing.deep section of config.yml directly."""
    if not CONFIG_PATH.exists():
        log.error(f"Config file not found at {CONFIG_PATH}")
        return

    print(f"\033[33m[Config] Updating {CONFIG_PATH}...\033[0m")
    
    with open(CONFIG_PATH, 'r') as f:
        content = f.read()

    # Helper to replace value within the deep block
    # We look for the breathing block, then the deep block, then the specific keys
    # This regex looks for the specific indentation pattern typical in the yaml
    
    def replace_val(section, key, val, text):
        # Regex: Look for section header (e.g. 'deep:'), consume lines until finding key
        # capture the value, and replace it.
        # This regex ensures we are modifying the key INSIDE the specific section indentation.
        pattern = r"(" + section + r":\s*\n(?:\s+.*\n)*?\s+" + key + r":\s*)(\d+)"
        return re.sub(pattern, r"\g<1>" + str(int(val)), text, count=1)

    new_content = content
    
    # Update Deep
    for key, val in deep_params.items():
        # Map logical keys to config keys
        k_map = {"inhale": "inhale_ms", "exhale": "exhale_ms", 
                 "in_pause": "in_pause_ms", "out_pause": "out_pause_ms"}
        new_content = replace_val("deep", k_map[key], val, new_content)

    # Update Normal
    for key, val in normal_params.items():
        k_map = {"inhale": "inhale_ms", "exhale": "exhale_ms", 
                 "in_pause": "in_pause_ms", "out_pause": "out_pause_ms"}
        new_content = replace_val("normal", k_map[key], val, new_content)

    with open(CONFIG_PATH, 'w') as f:
        f.write(new_content)
    
    print(f"\033[32m[Config] Successfully saved new parameters.\033[0m")

class BreathingExercise:
    """
    Standalone breathing exercise runner.
    """
    
    def __init__(self, mode: str = "deep", duration_s: int = 60):
        self.mode = mode
        self.duration_s = duration_s
        self._cancelled = asyncio.Event()
        self._load_config()
    
    def _load_config(self):
        """Load breathing configuration from config.yml."""
        breaths = load("breathing") or {}
        deep = breaths.get("deep", {})
        normal = breaths.get("normal", {})
        
        # Deep breath parameters
        self.deep_inhale_ms = int(deep.get("inhale_ms", 4000))
        self.deep_exhale_ms = int(deep.get("exhale_ms", 4000))
        self.deep_pause_in_ms = int(deep.get("in_pause_ms", 2000))
        self.deep_pause_out_ms = int(deep.get("out_pause_ms", 2000))
        self.deep_angle = int(deep.get("angle", 100))
        
        # Normal breath parameters
        self.norm_inhale_ms = int(normal.get("inhale_ms", 2500))
        self.norm_exhale_ms = int(normal.get("exhale_ms", 5000))
        self.norm_pause_in_ms = int(normal.get("in_pause_ms", 1250))
        self.norm_pause_out_ms = int(normal.get("out_pause_ms", 2500))
        self.norm_angle = int(normal.get("angle", 80))

    def set_deep_params(self, params):
        """Manually override deep breath parameters from a dictionary."""
        self.deep_inhale_ms = int(params["inhale"])
        self.deep_exhale_ms = int(params["exhale"])
        self.deep_pause_in_ms = int(params["in_pause"])
        self.deep_pause_out_ms = int(params["out_pause"])
    
    def set_normal_params(self, params):
        """Manually override normal breath parameters from a dictionary."""
        # FIX: Updated to accept a single dictionary argument
        # FIX: Corrected variable names to match __init__ (norm_ vs normal_)
        self.norm_inhale_ms = int(params["inhale"])
        self.norm_exhale_ms = int(params["exhale"])
        self.norm_pause_in_ms = int(params["in_pause"])
        self.norm_pause_out_ms = int(params["out_pause"])

    def cancel(self):
        """Signal cancellation of the exercise."""
        self._cancelled.set()
    
    async def _send_servo(self, angle: int, dur_ms: int):
        """Move servo to angle over dur_ms milliseconds."""
        await mqtt_publish("lantern/cmd/servo", {"pos": angle, "t": dur_ms}, qos=1)
    
    async def _play_gong(self):
        """Play zen gong sound."""
        await mqtt_publish("lantern/cmd/speaker", {"cmd": "play", "file": "zen_gong.wav"}, qos=1)
    
    async def _start_bg_music(self, filename: str = "relax.wav"):
        """Start background music loop."""
        await mqtt_publish("lantern/cmd/speaker", {"cmd": "play", "file": filename, "loop": True}, qos=1)
    
    async def _stop_audio(self):
        """Stop all audio playback."""
        await mqtt_publish("lantern/cmd/speaker", {"cmd": "stop"}, qos=1)
    
    async def _vibe_off(self):
        """Turn off vibration motors."""
        await mqtt_publish("lantern/cmd/vibe", {"mode": "off"}, qos=1)
    
    async def _deep_breath(self, breath_num: int = 1, total: int = 3):
        """Execute one deep breath cycle."""
        log.info(f"Deep breath {breath_num}/{total}")
        
        # Inhale
        await self._send_servo(self.deep_angle, self.deep_inhale_ms)
        await asyncio.sleep(self.deep_inhale_ms / 1000)
        
        # Pause after inhale
        await asyncio.sleep(self.deep_pause_in_ms / 1000)
        
        # Exhale
        await self._send_servo(0, self.deep_exhale_ms)
        await asyncio.sleep(self.deep_exhale_ms / 1000)
        
        # Pause after exhale
        await asyncio.sleep(self.deep_pause_out_ms / 1000)
    
    async def _normal_breath(self, breath_num: int = 1):
        """Execute one normal breath cycle."""
        log.info(f"Normal breath {breath_num}")
        
        # Inhale
        await self._send_servo(self.norm_angle, self.norm_inhale_ms)
        await asyncio.sleep(self.norm_inhale_ms / 1000)
        
        # Pause after inhale
        await asyncio.sleep(self.norm_pause_in_ms / 1000)
        
        # Exhale
        await self._send_servo(0, self.norm_exhale_ms)
        await asyncio.sleep(self.norm_exhale_ms / 1000)
        
        # Pause after exhale
        await asyncio.sleep(self.norm_pause_out_ms / 1000)
    
    async def run_deep_breaths(self, count: int = 3):
        """Run deep breathing exercise: gong, 3 breaths, gong."""
        log.info(f"Starting {count} deep breaths exercise")
        
        # Opening gong and move to start position
        await asyncio.gather(
            self._play_gong(),
            self._send_servo(0, 3000),
        )
        await asyncio.sleep(4)  # Let gong ring
        
        # Execute deep breaths
        for i in range(count):
            if self._cancelled.is_set():
                log.info("Exercise cancelled")
                return
            await self._deep_breath(i + 1, count)
        
        # Closing gong
        await self._play_gong()
        await asyncio.sleep(4)  # Let gong ring
        
        log.info("Deep breaths exercise complete")
    
    async def run_normal_breaths(self, duration_s: int = 60):
        """Run normal breathing exercise with background music."""
        log.info(f"Starting {duration_s}s normal breathing exercise with relax audio")
        
        # Opening gong and move to start position
        await asyncio.gather(
            self._play_gong(),
            self._send_servo(0, 3000),
        )
        await asyncio.sleep(4)  # Let gong ring
        
        # Start background music
        await self._start_bg_music("relax.wav")
        
        # Breathe for the specified duration
        start_time = time.monotonic()
        breath_count = 0
        
        while time.monotonic() - start_time < duration_s:
            if self._cancelled.is_set():
                log.info("Exercise cancelled")
                break
            breath_count += 1
            await self._normal_breath(breath_count)
        
        # Stop background music
        await self._stop_audio()
        await asyncio.sleep(0.5)
        
        # Closing gong
        await self._play_gong()
        await asyncio.sleep(4)  # Let gong ring
        
        elapsed = time.monotonic() - start_time
        log.info(f"Normal breathing exercise complete: {breath_count} breaths in {elapsed:.1f}s")
    
    async def run(self):
        """Execute the breathing exercise based on configured mode."""
        try:
            if self.mode == "deep":
                await self.run_deep_breaths(count=3)
            elif self.mode == "normal":
                await self.run_normal_breaths(duration_s=self.duration_s)
            else:
                log.error(f"Unknown mode: {self.mode}")
        finally:
            # Ensure clean state on exit
            await self._cleanup()
    
    async def _cleanup(self):
        """Clean up actuator states."""
        log.info("Cleaning up actuator states")
        await self._stop_audio()
        await self._vibe_off()
        await self._send_servo(0, 1000)  # Return to neutral


async def launch(name, module, color):
    """Launch a node and stream its output (same pattern as launch.py)."""
    proc = await asyncio.create_subprocess_exec(
        str(VENV), "-m", module,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    print(f"\033[{color}m▶ {name} started (pid {proc.pid})\033[0m")
    try:
        while True:
            line = await proc.stdout.readline()
            if not line:
                break
            sys.stdout.write(f"\033[{color}m[{name}] {line.decode()}\033[0m")
    except asyncio.CancelledError:
        # CRITICAL FIX: Explicitly kill subprocess when task is cancelled
        proc.terminate()
        try:
            # Wait briefly for graceful exit, else kill
            await asyncio.wait_for(proc.wait(), timeout=1.0)
        except asyncio.TimeoutError:
            proc.kill()
        raise  # Re-raise to satisfy asyncio cancellation
    finally:
        if proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=1.0)
            except asyncio.TimeoutError:
                proc.kill()
        print(f"\033[{color}m✖ {name} exited\033[0m")


async def measure_avg_cycle(label: str):
    """Helper to handle the timing logic for 3 breaths."""
    print(f"\n\033[36m--- {label.upper()} BREATHING CALIBRATION ---\033[0m")
    print(f"1. Get comfortable.")
    print(f"2. Hit Enter to START timing.")
    print(f"3. Take 3 full {label.lower()} breaths.")
    print(f"4. Hit Enter to STOP timing.")
    
    await ainput(f"Press [Enter] to START timing {label} breaths > ")
    start_ts = time.time()
    print(f"\n\033[32mTiming... Take 3 {label.lower()} breaths...\033[0m")
    
    await ainput("Press [Enter] when finished with 3rd breath > ")
    end_ts = time.time()
    
    total_ms = (end_ts - start_ts) * 1000
    avg_ms = total_ms / 3
    print(f"Total: {total_ms:.0f}ms | Avg: {avg_ms:.0f}ms")
    return avg_ms

async def run_calibration_flow(exercise: BreathingExercise):
    """Interactive loop to calibrate deep AND normal breathing independently."""
    
    print(f"\033[36m{'='*60}\033[0m")
    print(f"\033[36m CALIBRATION WIZARD \033[0m")
    print(f"\033[36m{'='*60}\033[0m")

    # ---------------------------------------------------------
    # PHASE 1: Deep Breathing Loop
    # ---------------------------------------------------------
    while True:
        # 1. Measure
        deep_avg = await measure_avg_cycle("DEEP")
        deep_params = {k: int(deep_avg * v) for k, v in DEEP_RATIOS.items()}
        
        # 2. Preview Values
        print("\nProposed DEEP Parameters:")
        print(f"  In: {deep_params['inhale']} | Hold: {deep_params['in_pause']} | Out: {deep_params['exhale']} | Hold: {deep_params['out_pause']}")

        # 3. Test Run
        print("\n\033[36mTESTING: Let's try 1 DEEP breath with these settings.\033[0m")
        await ainput("Press [Enter] to start test > ")
        
        # Apply params to memory temporarily
        exercise.set_deep_params(deep_params)
        await exercise.run_deep_breaths(count=3)
        
        # 4. Decide
        print(f"\033[36m{'='*60}\033[0m")
        choice = await ainput("Did that feel right? Save DEEP settings? (y/n/retry) > ")
        
        if choice.lower().startswith('y'):
            # Save ONLY Deep params (pass {} for normal)
            update_config_file(deep_params, {})
            print("Deep calibration saved. Moving to Normal mode...")
            break
        else:
            print("Repeating Deep calibration...")
            continue

    # ---------------------------------------------------------
    # PHASE 2: Normal Breathing Loop
    # ---------------------------------------------------------
    while True:
        # 1. Measure
        norm_avg = await measure_avg_cycle("NORMAL")
        norm_params = {k: int(norm_avg * v) for k, v in NORMAL_RATIOS.items()}
        
        # 2. Preview Values
        print("\nProposed NORMAL Parameters:")
        print(f"  In: {norm_params['inhale']} | Hold: {norm_params['in_pause']} | Out: {norm_params['exhale']} | Hold: {norm_params['out_pause']}")

        # 3. Test Run
        print("\n\033[36mTESTING: Let's try ~20 seconds of NORMAL breathing.\033[0m")
        await ainput("Press [Enter] to start test > ")
        
        # Apply params to memory temporarily
        exercise.set_normal_params(norm_params)
        await exercise.run_normal_breaths(duration_s=25) # 25s is approx 2 full cycles
        
        # 4. Decide
        print(f"\033[36m{'='*60}\033[0m")
        choice = await ainput("Did that feel right? Save NORMAL settings? (y/n/retry) > ")
        
        if choice.lower().startswith('y'):
            # Save ONLY Normal params (pass {} for deep)
            update_config_file({}, norm_params)
            print("Normal calibration saved. Wizard complete.")
            break
        else:
            print("Repeating Normal calibration...")
            continue

async def run_exercise(mode: str, duration_s: int, is_calibration: bool, exercise_done: asyncio.Event, is_preview: bool = False, volume: int | None = None):
    """Run the breathing exercise after actuators are ready."""
    # Give actuators time to initialize
    await asyncio.sleep(2)

    if volume is not None:
        await mqtt_publish("lantern/cmd/speaker", {"cmd": "volume", "level": volume}, qos=1)

    if is_preview:
        from lantern_brain.meditation_session import MeditationSession

        print(f"\033[36m{'='*60}\033[0m")
        print(f"\033[36m  BREATHING COMFORT PREVIEW\033[0m")
        print(f"\033[36m  Full session — ends after first attention reminder (~6 min)\033[0m")
        print(f"\033[36m{'='*60}\033[0m")

        session = MeditationSession(kind="macro", trigger="preview", preview=True)
        await session.run()

        print(f"\n\033[36m{'='*60}\033[0m")
        choice = await ainput("Did the breathing pace feel comfortable? (y/n) > ")

        if not choice.lower().startswith('y'):
            cal_choice = await ainput("Would you like to run the calibration wizard now? (y/n) > ")
            if cal_choice.lower().startswith('y'):
                exercise = BreathingExercise(mode="deep", duration_s=duration_s)
                await run_calibration_flow(exercise)
            else:
                print(f"\033[33mSkipping calibration. You can run it later with --calibrate.\033[0m")
        else:
            print(f"\033[32mBreathing settings confirmed. No calibration needed.\033[0m")

        exercise_done.set()
        return

    exercise = BreathingExercise(mode="deep", duration_s=duration_s)

    if is_calibration:
        await run_calibration_flow(exercise)
    else:
        # Standard run mode
        print(f"\033[36m{'='*50}\033[0m")
        print(f"\033[36m  Starting {mode} breathing exercise\033[0m")
        if mode == "normal":
            print(f"\033[36m  Duration: {duration_s} seconds\033[0m")
        else:
            print(f"\033[36m  3 deep breaths\033[0m")
        print(f"\033[36m  Press Ctrl+C to stop early\033[0m")
        print(f"\033[36m{'='*50}\033[0m")
        
        # Reset mode in case it was initialized as deep for calibration but user wanted normal
        exercise.mode = mode
        try:
            await exercise.run()
            print(f"\033[32m{'='*50}\033[0m")
            print(f"\033[32m  Exercise complete!\033[0m")
            print(f"\033[32m{'='*50}\033[0m")
        except asyncio.CancelledError:
            exercise.cancel()
            await exercise._cleanup()
        
    exercise_done.set()


async def main():
    """Entry point - launches actuators and runs breathing exercise."""
    args = parse_args()
    
    # Configure logging
    log_level = logging.DEBUG if args.verbose else logging.INFO
    logging.basicConfig(
        level=log_level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s"
    )
    
    exercise_done = asyncio.Event()

    # Ensure ALSA voicehat device is available (same symlink launch.py creates)
    asoundrc_proc = await asyncio.create_subprocess_exec(
        "ln", "-sf",
        os.path.expanduser("~/lantern/asoundrc.txt"),
        os.path.expanduser("~/.asoundrc"),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    await asoundrc_proc.wait()

    # Create tasks: actuator nodes + exercise runner
    tasks = [asyncio.create_task(launch(n, m, COLORS[i % len(COLORS)])) for i, (n, m) in enumerate(NODES)]
    
    # Pass calibration/preview flags
    exercise_task = asyncio.create_task(
        run_exercise(args.mode, args.duration, args.calibrate, exercise_done, is_preview=args.preview, volume=args.volume)
    )
    tasks.append(exercise_task)
    
    # Handle Ctrl-C: cancel all tasks
    for s in (signal.SIGINT, signal.SIGTERM):
        asyncio.get_event_loop().add_signal_handler(s, lambda: [t.cancel() for t in tasks])
    
    # Monitor for exercise completion to trigger shutdown
    async def shutdown_when_done():
        await exercise_done.wait()
        await asyncio.sleep(1)  # Brief pause before shutdown
        current_task = asyncio.current_task()
        for t in tasks:
            if t is not current_task:
                t.cancel()
    
    tasks.append(asyncio.create_task(shutdown_when_done()))
    
    await asyncio.gather(*tasks, return_exceptions=True)


def parse_args() -> argparse.Namespace:
    """Parse command line arguments."""
    parser = argparse.ArgumentParser(
        description="Quick breathing exercise launcher",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python -m tools.quick_breath --calibrate
      Run calibration to measure your breathing speed and update config

  python -m tools.quick_breath --mode deep
      Run 3 deep breaths with current settings
  
  python -m tools.quick_breath --mode normal --duration 90
      Run 90 seconds of normal breaths with relax audio
        """
    )
    
    parser.add_argument(
        "--mode", "-m",
        choices=["deep", "normal"],
        default="deep",
        help="Breathing mode: 'deep' for 3 deep breaths, 'normal' for timed normal breaths (default: deep)"
    )
    
    parser.add_argument(
        "--preview", "-p",
        action="store_true",
        help="Run a shortened full session (~6 min) to check breathing comfort, then optionally calibrate"
    )

    parser.add_argument(
        "--calibrate", "-c",
        action="store_true",
        help="Run interactive calibration wizard to update breathing timing"
    )
    
    parser.add_argument(
        "--duration", "-d",
        type=int,
        default=60,
        help="Duration in seconds for normal breathing mode (default: 60)"
    )
    
    parser.add_argument(
        "--verbose", "-v",
        action="store_true",
        help="Enable verbose logging"
    )

    parser.add_argument(
        "--volume",
        type=int,
        default=None,
        metavar="0-100",
        help="Set speaker volume before starting (0-100). Can also be changed live: mosquitto_pub -t lantern/cmd/speaker -m '{\"cmd\":\"volume\",\"level\":70}'"
    )

    return parser.parse_args()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except asyncio.CancelledError:
        pass