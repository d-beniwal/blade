"""REAL BEAMLINE manual controls for the Virtual Beamline page (user 2026-12-18): the page's control panels drive the real devices and show real readbacks.

* `listing()`  - every mapped control with its real record, whether BLADE can command it, the green tick (access list) and its latest real value (simulator units).
* `refresh()`  - read the RBV of every commandable motor now (GET only) and feed the live overlay, so the Devices page follows without a full sync.
* `move()`     - one move through the ONE real write path (EpicsInstrument.set: tick, mapping, soft limits, 10 mm travel limit, plan lock, 30 s run / 10 s rest), then read the
                 motor back and push the new value to the Devices page (live overlay) and the device history.
Nothing here writes a PV itself."""
from __future__ import annotations
from concurrent.futures import ThreadPoolExecutor
from . import mode, devices, access, history


def _allowed(rec, twin):
    try:
        return bool(access.is_allowed(rec, twin))
    except Exception:
        return False                                          # unreadable access list = deny (fail closed)


def _why(name, inst, e):
    if e is None:
        return "no PV mapping: this control only exists in the simulator"
    if not e.usable:
        return f"mapping not usable ({e.why_unusable()})"
    if name not in inst.writable_controls:
        return "not a commandable motor-record device (read-only here: undulator, mono, foil, shutter, ...)"
    return ""


def listing():
    inst = mode.real_instrument()
    lv = devices.live(inst.twin)
    out = {}
    for name, e in inst.map.items():
        why = _why(name, inst, e)
        raw = lv.get(e.pv)
        out[name] = {"record": e.pv, "commandable": not why, "why": why, "allowed": _allowed(e.pv, inst.twin),
                     "value": (e.to_sim(raw) if (raw is not None and e.usable) else None)}
    return {"armed": inst.armed, "beamline": inst.twin, "controls": out}


def _read(inst, recs):
    def one(rec):
        try:
            st, v = inst.read_pv(rec + ".RBV")
            return rec, (float(v) if st == "ok" else None)
        except Exception:
            return rec, None
    with ThreadPoolExecutor(max_workers=8, thread_name_prefix="blade-rc") as ex:
        got = dict(ex.map(one, recs))
    got = {k: v for k, v in got.items() if v is not None}
    devices.note_live(got, inst.twin)
    try:
        history.record(got, "t", bl=inst.twin)
    except Exception:
        pass
    return got


def refresh():
    inst = mode.real_instrument()
    recs = sorted({rec for _, rec in inst.writable_controls.values()})
    got = _read(inst, recs)
    return {"read": len(got), "of": len(recs), **listing()}


def move(name, value):
    inst = mode.real_instrument()
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise ValueError("value must be a number")
    e = inst.map.get(name)
    why = _why(name, inst, e)
    if why:
        raise ValueError(f"{name}: {why}")
    try:
        rb = inst.set(name, float(value))
    finally:                                                    # a refused / failed / stopped move may still have moved it part-way: always read it back
        try:
            _read(inst, [e.pv])
        except Exception:
            pass
    return {"control": name, "record": e.pv, "readback": rb, "devices_page": "updated"}
