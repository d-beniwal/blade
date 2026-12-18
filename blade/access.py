"""Per-beamline device ACCESS list: which devices BLADE is allowed to use (green tick) and which it must leave alone (red cross).

Stored as `<knowledge>/<beamline>/devices/access.json` ({"allowed": {device_id: true|false}, "utc": ...}); the Devices page edits it (GUI only, with the edit
header: there is deliberately NO MCP tool that changes it, so an agent can not tick its own boxes).

Rules (safety): DEFAULT DENY - a device that is not explicitly ticked is a red cross. FAIL CLOSED - a missing, unreadable or malformed file denies everything.
`require_move(record)` is called by the one real write path (blade/instrument/hardware.py) before it touches a motor, and reads the file every time, so
un-ticking a device takes effect on the very next move even while REAL BEAMLINE mode is armed. Reads (the device sync) are not gated: they cannot move anything.
"""
from __future__ import annotations
import json, os, threading
from datetime import datetime, timezone
from . import paths

_LOCK = threading.Lock()


class AccessDenied(Exception):
    """The device is not ticked (green) on the Devices page, so BLADE may not move it."""


def _file(beamline=None):
    return paths.knowledge_dir("devices", beamline) / "access.json"


def load(beamline=None):
    """{device_id: bool} as stored. Missing file -> {} (everything red). Unreadable / malformed -> raises ValueError (callers treat that as 'deny')."""
    f = _file(beamline)
    try:
        txt = f.read_text()
    except FileNotFoundError:
        return {}
    except OSError as e:
        raise ValueError(f"access list unreadable: {e}") from e
    try:
        a = json.loads(txt)["allowed"]
        if not isinstance(a, dict):
            raise TypeError("allowed is not a mapping")
    except (ValueError, KeyError, TypeError) as e:
        raise ValueError(f"access list malformed: {e}") from e
    return {str(k): v is True for k, v in a.items()}


def is_allowed(device_id, beamline=None):
    """True only for an explicit green tick; any problem reading the list means False."""
    try:
        return load(beamline).get(str(device_id), False) is True
    except Exception:
        return False


def require_move(device_id, beamline=None):
    """Raise AccessDenied unless `device_id` (the motor record, e.g. '1ide1:m34') is ticked for the active beamline."""
    try:
        a = load(beamline)
    except ValueError as e:
        raise AccessDenied(f"{device_id}: {e} - every device is treated as NOT allowed (fail closed)") from e
    if a.get(str(device_id), False) is not True:
        raise AccessDenied(f"{device_id} is not allowed (red cross) on the Devices page; tick it there before BLADE may move it")


def state(beamline=None):
    """{'allowed': {id: bool}, 'ok': bool, 'error': str|None, 'n_allowed': int} - what the Devices page shows."""
    try:
        a = load(beamline)
        return {"allowed": a, "ok": True, "error": None, "n_allowed": sum(a.values())}
    except ValueError as e:
        return {"allowed": {}, "ok": False, "error": str(e), "n_allowed": 0}


def set_many(ids, allowed, beamline=None, twin=None):
    """Tick (allowed=True) or cross (False) the given device ids of the beamline. Unknown ids are refused (the list can only name real devices of the twin)."""
    from . import devices
    ids = [str(i) for i in ids]
    if not ids:
        raise ValueError("no devices given")
    if not isinstance(allowed, bool):
        raise ValueError("'allowed' must be true or false")
    known = {d["id"] for d in devices.inventory(twin)["devices"]}
    bad = [i for i in ids if i not in known]
    if bad:
        raise ValueError(f"unknown device id(s): {bad[:5]}")
    with _LOCK:
        try:
            cur = load(beamline)
        except ValueError:                                  # a corrupt list is replaced by an explicit one (everything not named stays red)
            cur = {}
        for i in ids:
            cur[i] = allowed
        cur = {k: v for k, v in cur.items() if v or k in known}          # keep explicit crosses of known devices, drop nothing else silently
        f = _file(beamline)
        f.parent.mkdir(parents=True, exist_ok=True)
        tmp = f.with_name(f.name + ".tmp")
        tmp.write_text(json.dumps({"schema": 1, "utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "allowed": cur}, indent=1, sort_keys=True))
        os.replace(tmp, f)
    return state(beamline)
