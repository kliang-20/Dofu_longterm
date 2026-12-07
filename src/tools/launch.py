#!/usr/bin/env python
# Run:  python lantern_launch.py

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
    
    # Sensors    mosquitto_sub -t "lantern/sensor/radar" -v
    ("touch",  "lantern_sensors.touch"),   # GPIO button: hold gesture starts a session
    ("hold",   "lantern_sensors.hold"),    # MPR121: held state, logged during sessions
    ("radar", "lantern_sensors.radar"),
    
    # Brain
    ("brain",  "lantern_brain.orchestrator"),
    
    # Logging
    ("logging", "lantern_logging.supervisor"),

    # Cloud check-ins (morning + 23:55) — see firebase/README.md
    ("heartbeat", "lantern_cloud.heartbeat"),
]

COLORS = ["31","32","33","34","35","36","37"]  # ANSI colour codes per node

async def setup():
    """Create asoundrc symlink before launching nodes"""
    proc = await asyncio.create_subprocess_exec(
        "ln", "-sf",
        os.path.expanduser("~/lantern/asoundrc.txt"),
        os.path.expanduser("~/.asoundrc"),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    await proc.wait()
    await asyncio.sleep(1)

RESTART_DELAY_S = 5   # seconds to wait before restarting a crashed node
NO_RESTART = {"brain", "logging"}  # nodes whose exit should not be auto-restarted

async def launch(name, module, color):
    while True:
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
            proc.terminate()
            await proc.wait()
            raise
        finally:
            await proc.wait()
            print(f"\033[{color}m✖ {name} exited (code {proc.returncode})\033[0m")

        if name in NO_RESTART:
            break
        print(f"\033[{color}m↻ {name} restarting in {RESTART_DELAY_S}s…\033[0m")
        await asyncio.sleep(RESTART_DELAY_S)

async def main():
    await setup()  # Run setup before launching nodes
    tasks = [asyncio.create_task(launch(n, m, COLORS[i % len(COLORS)]))
             for i, (n, m) in enumerate(NODES)]
    # Handle Ctrl‑C
    loop = asyncio.get_event_loop()
    for s in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(s, lambda: [t.cancel() for t in tasks])
    await asyncio.gather(*tasks, return_exceptions=True)

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except asyncio.CancelledError:
        pass