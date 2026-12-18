"""The BLADE home folder: `~/.blade` (override with $BLADE_HOME) - everything BLADE itself produces while it runs, kept apart from the repository and from the knowledge tree.

    ~/.blade/
      README.md                      this layout (written once)
      home.json                      {"schema": 1, "created": ...}
      beamlines/<beamline>/          one container per beamline (twin id, e.g. 1-ID): switching beamline never mixes data
        devices/                       device syncs: snapshots/devices_<UTC>.json (one per sync, never overwritten), active.json (pin), access.json (green tick / red cross)
        history/                       device readback history: devices.json (id -> small integer), last.json (latest value), log/<YYYY-MM-DD>.jsonl[.gz] (CHANGES only)
        checkpoints/                   index.jsonl (one small line per checkpoint) + objects/<xx>/<hash>.json (device states, stored once, shared by identical checkpoints)
        audit/                         commands.jsonl (every real motor command and every refusal)
Rules: nothing here is ever required for SIMULATION; files are append-only or written atomically; nothing is rewritten unless it changed; old history days are gzip-compressed."""
from __future__ import annotations
import json, os
from datetime import datetime, timezone
from pathlib import Path

README = __doc__


def home():
    return Path(os.environ.get("BLADE_HOME") or (Path.home() / ".blade")).expanduser()


def beamline_dir(beamline, sub=None):
    d = home() / "beamlines" / str(beamline)
    return d / sub if sub else d


def ensure():
    """Create ~/.blade with its README and marker (idempotent, cheap). Returns the home Path."""
    h = home()
    try:
        h.mkdir(parents=True, exist_ok=True)
        if not (h / "home.json").exists():
            (h / "home.json").write_text(json.dumps({"schema": 1, "created": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}) + "\n")
        if not (h / "README.md").exists():
            (h / "README.md").write_text(README.replace("`~/.blade` (override with $BLADE_HOME)", "~/.blade (override with $BLADE_HOME)") + "\n")
    except OSError:
        pass                                           # a read-only home must never stop BLADE from running (writers raise on their own)
    return h


def atomic_write(path: Path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text)
    os.replace(tmp, path)
