#!/usr/bin/env python3
"""
stress_test.py
--------------
Continuous stress test for the Lantern breathing mechanics.
Runs deep breath cycles indefinitely with gongs every N breaths.

Usage:
    ~/lantern/venv/bin/python src/tools/stress_test.py [--gong-interval 5] [--breath-type deep]

This script launches its own servo and speaker actuators - no need to run launch.py first.
"""

import argparse
import asyncio
import logging
import os
import signal
import sys
from pathlib import Path

VENV = Path.home() / "lantern/venv/bin/python"
SRC = Path.home() / "lantern/src"
os.environ["PYTHONPATH"] = str(SRC)
sys.path.insert(0, str(SRC))

from lantern_common.mqtt import mqtt_publish
from lantern_common.config import load

log = logging.getLogger("lantern.stress_test")

# Actuators needed for stress test
ACTUATORS = [
    ("servo", "lantern_actuators.servo"),
    ("speaker", "lantern_actuators.speaker"),
]


async def launch_actuator(name: str, module: str) -> asyncio.subprocess.Process:
    """Launch an actuator subprocess."""
    proc = await asyncio.create_subprocess_exec(
        str(VENV), "-m", module,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    log.info("Started %s (pid %d)", name, proc.pid)
    return proc


async def stream_output(name: str, proc: asyncio.subprocess.Process):
    """Stream subprocess output to console."""
    try:
        while True:
            line = await proc.stdout.readline()
            if not line:
                break
            sys.stdout.write(f"[{name}] {line.decode()}")
    except asyncio.CancelledError:
        pass


class StressTest:
    """Continuous deep breathing stress test with periodic gongs."""

    def __init__(self, gong_interval: int = 5, breath_type: str = "deep"):
        self.gong_interval = gong_interval
        self.breath_type = breath_type
        self._cancelled = asyncio.Event()
        self._breath_count = 0
        
        # Load breathing config
        cfg = load("breathing")
        breath_cfg = cfg.get(breath_type, cfg.get("deep", {}))
        
        self.inhale_ms = int(breath_cfg.get("inhale_ms", 4000))
        self.exhale_ms = int(breath_cfg.get("exhale_ms", 4000))
        self.pause_in_ms = int(breath_cfg.get("in_pause_ms", 3000))
        self.pause_out_ms = int(breath_cfg.get("out_pause_ms", 2000))
        self.angle = int(breath_cfg.get("angle", 100))

    def cancel(self):
        """Signal cancellation."""
        self._cancelled.set()

    async def _servo(self, angle: int, duration_ms: int):
        """Send servo command."""
        await mqtt_publish("lantern/cmd/servo", {"pos": angle, "t": duration_ms}, qos=1)

    async def _play_gong(self):
        """Play zen gong sound."""
        await mqtt_publish("lantern/cmd/speaker", {"cmd": "play", "file": "zen_gong.wav"}, qos=1)

    async def _breath_cycle(self):
        """Execute one complete breath cycle."""
        # Inhale
        log.info("Inhale (%dms)", self.inhale_ms)
        await self._servo(self.angle, self.inhale_ms)
        await asyncio.sleep(self.inhale_ms / 1000)
        
        # Pause after inhale
        log.debug("Pause in (%dms)", self.pause_in_ms)
        await asyncio.sleep(self.pause_in_ms / 1000)
        
        # Exhale
        log.info("Exhale (%dms)", self.exhale_ms)
        await self._servo(0, self.exhale_ms)
        await asyncio.sleep(self.exhale_ms / 1000)
        
        # Pause after exhale
        log.debug("Pause out (%dms)", self.pause_out_ms)
        await asyncio.sleep(self.pause_out_ms / 1000)

    async def run(self):
        """Run continuous breathing test."""
        log.info("=" * 60)
        log.info("Starting stress test")
        log.info("  Breath type: %s", self.breath_type)
        log.info("  Gong every %d breaths", self.gong_interval)
        log.info("  Inhale: %dms, Exhale: %dms", self.inhale_ms, self.exhale_ms)
        log.info("  Pause in: %dms, Pause out: %dms", self.pause_in_ms, self.pause_out_ms)
        log.info("  Angle: %d", self.angle)
        log.info("  Press Ctrl+C to stop")
        log.info("=" * 60)
        
        # Initial gong
        await self._play_gong()
        await asyncio.sleep(3)
        
        try:
            while not self._cancelled.is_set():
                self._breath_count += 1
                log.info("-" * 40)
                log.info("Breath #%d", self._breath_count)
                
                await self._breath_cycle()
                
                # Play gong every N breaths
                if self._breath_count % self.gong_interval == 0:
                    log.info("*** GONG *** (after %d breaths)", self._breath_count)
                    await self._play_gong()
                    await asyncio.sleep(3)
                
                if self._cancelled.is_set():
                    break
                    
        except asyncio.CancelledError:
            log.info("Stress test cancelled")
        finally:
            # Return servo to rest and play closing gong
            log.info("=" * 60)
            log.info("Stress test complete")
            log.info("  Total breaths: %d", self._breath_count)
            log.info("=" * 60)
            await self._servo(0, 2000)
            await self._play_gong()


async def main():
    parser = argparse.ArgumentParser(description="Lantern breathing stress test")
    parser.add_argument(
        "--gong-interval", "-g",
        type=int,
        default=5,
        help="Play gong every N breaths (default: 5)"
    )
    parser.add_argument(
        "--breath-type", "-t",
        choices=["deep", "normal"],
        default="deep",
        help="Breath type to use (default: deep)"
    )
    args = parser.parse_args()
    
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s"
    )
    
    # Launch actuators
    procs = []
    output_tasks = []
    for name, module in ACTUATORS:
        proc = await launch_actuator(name, module)
        procs.append((name, proc))
        output_tasks.append(asyncio.create_task(stream_output(name, proc)))
    
    # Give actuators time to initialize
    await asyncio.sleep(2)
    
    test = StressTest(gong_interval=args.gong_interval, breath_type=args.breath_type)
    
    # Create main task so we can cancel it
    main_task = asyncio.current_task()
    
    def handle_signal():
        test.cancel()
        main_task.cancel()
    
    # Handle Ctrl+C
    loop = asyncio.get_event_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, handle_signal)
    
    try:
        await test.run()
    except asyncio.CancelledError:
        log.info("Interrupted by user")
    finally:
        # Cleanup actuators
        log.info("Shutting down actuators...")
        for task in output_tasks:
            task.cancel()
        for name, proc in procs:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=2)
            except asyncio.TimeoutError:
                proc.kill()
            log.info("Stopped %s", name)


if __name__ == "__main__":
    asyncio.run(main())
