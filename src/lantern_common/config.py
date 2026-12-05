from pathlib import Path
import yaml

_CFG_PATH = Path.home() / "lantern/config.yml"

def load(section: str | None = None) -> dict:
    """Load YAML and optionally return one subsection."""
    with _CFG_PATH.open() as f:
        cfg = yaml.safe_load(f)
    return cfg if section is None else cfg.get(section, {})

# Alias used by meditation_session and logging config
get_config = load
