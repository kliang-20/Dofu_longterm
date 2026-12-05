#!/usr/bin/env python
# Run:  python dw_launch.py

import asyncio, os, signal, sys
from pathlib import Path

VENV = Path.home() / "lantern/venv/bin/python"
SRC  = Path.home() / "lantern/src"
os.environ["PYTHONPATH"] = str(SRC)

NODES = [
    # Actuators
    ("servo",  "lantern_actuators.servo"),
    ("vibe",   "lantern_actuators.vibe"),
    ("speaker", "lantern_actuators.speaker"),
    
    # Sensors
    ("touch",  "lantern_sensors.touch"),
    ("current", "lantern_sensors.current"),
    ("hold", "lantern_sensors.hold"),
    ("imu",    "lantern_sensors.imu"),
    ("loudness", "lantern_sensors.loudness"),
    ("radar", "lantern_sensors.radar"),
    
    # Brain (DW lightweight orchestrator)
    ("brain",  "lantern_brain.dw_orchestrator"),
    
    # Logging
    ("logging", "lantern_logging.supervisor"),
]

COLORS = ["31","32","33","34","35","36","37"]  # ANSI colour codes per node

async def launch(name, module, color):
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
    finally:
        await proc.wait()
        print(f"\033[{color}m✖ {name} exited\033[0m")

async def main():
    tasks = [launch(n, m, COLORS[i % len(COLORS)])
             for i, (n, m) in enumerate(NODES)]
    # Handle Ctrl‑C
    for s in (signal.SIGINT, signal.SIGTERM):
        asyncio.get_event_loop().add_signal_handler(s, lambda: [t.cancel() for t in tasks])
    await asyncio.gather(*tasks, return_exceptions=True)

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except asyncio.CancelledError:
        pass
