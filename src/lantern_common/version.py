"""
Software version reported in pings and session records: the short git commit
of the checkout this robot is running (e.g. "c5b3f01").

Read once per process, so it reflects the code that process actually loaded;
after `git pull` the service restart picks up the new commit.
"""
from __future__ import annotations

import functools
import subprocess
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]   # src/lantern_common/version.py -> repo root


@functools.lru_cache(maxsize=1)
def software_version() -> str:
    try:
        out = subprocess.run(["git", "-C", str(_REPO), "rev-parse", "--short", "HEAD"],
                             capture_output=True, text=True, timeout=5)
        if out.returncode == 0 and out.stdout.strip():
            return out.stdout.strip()
    except Exception:
        pass
    return "unknown"   # not a git checkout, or git missing
