"""Shared helper for the procedures: they take an `Instrument` (blade/instrument/base.py); for convenience (tests, notebooks, older callers) a bare
`VirtualBeamline` world is accepted too and wrapped (no copy: the caller's world object is what changes)."""
import functools


def as_instrument(x):
    from ..instrument.base import Instrument
    if isinstance(x, Instrument):
        return x
    from ..vbl.world import VirtualBeamline
    if isinstance(x, VirtualBeamline):
        from ..instrument.sim import SimInstrument
        return SimInstrument(x)
    raise TypeError(f"expected an Instrument (or a VirtualBeamline), got {type(x).__name__}")


def accepts_world(fn):
    @functools.wraps(fn)
    def wrapper(inst, *a, **k):
        return fn(as_instrument(inst), *a, **k)
    return wrapper


REAL_HALF_RANGE_MM = 8.0


def on_real_beamline(inst):
    """True for the real-beamline instrument (so procedures can use bounded windows around the current position instead of simulator-absolute ranges)."""
    return getattr(inst, "name", "") == "epics"


def working_range(inst, name, half=REAL_HALF_RANGE_MM):
    """(lo, hi) a procedure may move `name` within. SIMULATOR: the control's range. REAL BEAMLINE: the simulator's absolute range says nothing about the real user-coordinate frame (the user
    values are re-zeroed each cycle), so it is +-`half` around where the stage is now; the record's own soft limits are enforced on every move anyway."""
    if on_real_beamline(inst):
        c = float(inst.ctl(name))
        return c - half, c + half
    return tuple(inst.spec(name)[:2])
