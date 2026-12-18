"""SIMULATION / REAL BEAMLINE mode - the one switch (user decision 2026-12-17).

  SIMULATION     (default, and what every new process starts in; never persisted)  procedures act on the virtual beamline.
  REAL BEAMLINE  the SAME procedures act on the real instrument (blade/instrument/hardware.py): `set` becomes a real, checked motor move.

Switching to REAL needs, in this order: (1) the exact confirmation text `REAL BEAMLINE` typed by a person, (2) a successful pre-flight of the instrument (every commandable
motor reachable, units right, soft limits readable, its PV mapping VERIFIED in control_pv_map.json) - any blocker keeps the mode at SIMULATION and is reported. Switching back
to SIMULATION (always allowed, no confirmation) disarms and drops the connection. One process, one mode: a process that has run a read-only probe cannot switch (pyepics'
write entry points are disabled there by design) - restart it.
Only five motors can be commanded (the active station's omega, x, y, z, base); see hardware.py."""
import threading

SIMULATION = "SIMULATION"
REAL = "REAL BEAMLINE"
CONFIRM = REAL

_LOCK = threading.RLock()
_S = {"mode": SIMULATION, "inst": None}


class ModeError(RuntimeError):
    pass


def current():
    return _S["mode"]


def is_real():
    return _S["mode"] == REAL


def real_instrument():
    """The armed real instrument; raises ModeError in SIMULATION mode (callers must not fall back to the simulator silently)."""
    with _LOCK:
        if _S["mode"] != REAL or _S["inst"] is None:
            raise ModeError("REAL BEAMLINE mode is not active (mode is SIMULATION)")
        return _S["inst"]


def set_mode(target, confirm="", instrument=None, **kw):
    """target: 'simulation' | 'real'. `instrument` (tests) replaces the connection step. Returns status(); on a refusal raises ModeError and the mode is unchanged."""
    t = str(target).strip().lower().replace("_", " ")
    with _LOCK:
        if t in ("sim", "simulation"):
            inst = _S["inst"]
            if inst is not None:
                inst.release()
            _S.update(mode=SIMULATION, inst=None)
            from . import history
            history.stop_tracker()
            return status()
        if t not in ("real", "real beamline"):
            raise ModeError(f"unknown mode {target!r}: use 'simulation' or 'real'")
        if confirm != CONFIRM:
            raise ModeError(f"switching to {REAL} needs confirm='{CONFIRM}' typed by the person at the beamline; the mode stays {_S['mode']}")
        if _S["mode"] == REAL:
            return status()
        from . import beamline, config as cfg
        bl = beamline.current()
        if not bl.has_real:
            raise ModeError(f"beamline '{bl.label}' ({bl.id}) has no real-beamline description (control_pv_map.json + station motor PVs): REAL mode is not available for it")
        if cfg.PROFILE != bl.id:
            cfg.load(bl.id)                    # a run of another profile may have loaded its own motors/PVs into blade.config: arm only for the ACTIVE beamline's
        from .instrument.hardware import EpicsInstrument
        inst = instrument or EpicsInstrument(**kw)
        pre = inst.preflight()
        if not pre["ready"]:
            inst.release()
            raise ModeError(f"pre-flight failed, staying in SIMULATION: {pre['blockers']}")
        inst.arm()
        _S.update(mode=REAL, inst=inst)
        from . import history
        history.start_tracker(inst)                          # REAL mode keeps track of the device readbacks (changes only; $BLADE_TRACK_S, 0 = off)
        return status()


def status():
    with _LOCK:
        inst = _S["inst"]
        from . import beamline
        b = beamline.current()
        out = {"mode": _S["mode"], "armed": bool(inst and inst.armed), "writable_controls": sorted(inst.writable_controls) if inst else [],
               "beamline": {"id": b.id, "label": b.label, "twin": b.twin, "has_real": b.has_real, "has_simulator": b.has_simulator}}
        if _S["mode"] == SIMULATION:
            out["note"] = f"default; to command the real beamline: set_mode('real', confirm='{CONFIRM}')"
        return out


def preview():
    """Pre-flight WITHOUT switching (reads only: unarmed instrument). Returns the preflight dict, or {'ready': False, 'blockers': [reason]} if the control system is unavailable."""
    from .instrument.hardware import EpicsInstrument
    inst = None
    try:
        inst = EpicsInstrument()
        return inst.preflight()
    except Exception as e:
        return {"ready": False, "controls": {}, "blockers": [f"{type(e).__name__}: {e}"]}
    finally:
        if inst is not None and not is_real():
            inst.release()
