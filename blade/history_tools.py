"""MCP tools for the device history and the checkpoints (blade/history.py, blade/checkpoints.py). Reads work in any mode; checkpoint_create and
checkpoint_restore need the armed REAL instrument (they read / move the real devices); a restore is a real move and passes every move check (green tick, mapping, limits)."""
from . import history, checkpoints, mode, beamline
from .registry import tool


@tool("loop", needs_run=False)
def device_history(device: str, since_s_ago: float | None = None, limit: int = 200) -> dict:
    """The recorded CHANGES of one motor's readback (device id = its record, e.g. '1ide1:m34'): [{t (unix s), v, src}], oldest first. src: m = a BLADE move, c = checkpoint,
    y = device sync, t = REAL-mode tracker. Only changes are stored, so a motor that did not move has one entry."""
    import time
    bl = beamline.twin()
    return {"device": device, "changes": history.series(device, since=(time.time() - since_s_ago) if since_s_ago else None, limit=limit, bl=bl), "storage": history.stats(bl)}


@tool("loop", needs_run=False)
def checkpoint_list(limit: int = 50) -> dict:
    """Checkpoints of the active beamline, newest first (id, utc, label, kind: before-scan / after-scan / manual / before-restore / after-restore, scan id)."""
    return {"checkpoints": checkpoints.list_all(beamline.twin(), limit)}


@tool("loop", needs_run=False)
def checkpoint_create(label: str = "manual checkpoint") -> dict:
    """REAL BEAMLINE mode: read every commandable device and store its state as a checkpoint (reads only; nothing moves)."""
    return checkpoints.create(mode.real_instrument(), label, "manual")


@tool("loop", needs_run=False)
def checkpoint_show(checkpoint: str) -> dict:
    """What restoring `checkpoint` would change: per control the saved value, the current value and whether it would move. REAL mode (reads the current values)."""
    e, rows = checkpoints.diff(mode.real_instrument(), checkpoint)
    return {"checkpoint": e, "controls": rows}


@tool("loop", needs_run=False, moves=True)
def checkpoint_restore(checkpoint: str, apply: bool = False) -> dict:
    """REAL BEAMLINE mode: put the devices back to a checkpoint. apply=False (default) only PLANS it (moves + blockers). apply=True moves them: every change must pass the normal move
    checks (device ticked on the Devices page, verified mapping, soft limits, units) or the WHOLE restore is refused before anything moves; a 'before-restore' and an 'after-restore'
    checkpoint are taken automatically."""
    return checkpoints.restore(mode.real_instrument(), checkpoint, apply=bool(apply))
