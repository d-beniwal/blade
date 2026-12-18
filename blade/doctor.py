"""`blade doctor`: the go / no-go check to run on the beamline workstation BEFORE switching to REAL BEAMLINE. Touches NO network and moves nothing: it only looks at this machine and
at BLADE's own files (imports, EPICS environment, ~/.blade, the active beamline's mapping, the access list, the commandable controls).
Exit status 0 = nothing to fix (warnings may remain), 1 = at least one FAIL."""
from __future__ import annotations
import os


def run():
    rows = []
    add = lambda lvl, what, detail="": rows.append((lvl, what, detail))

    for mod, need, why in (("numpy", True, "images and fits"), ("epics", True, "pyepics: reads, motor moves"), ("pvapy", True, "camera frames (PVA)"), ("mcp", False, "only for `blade mcp`")):
        try:
            m = __import__(mod)
            add("PASS", f"import {mod}", getattr(m, "__version__", ""))
        except Exception as e:
            add("FAIL" if need else "WARN", f"import {mod}", f"{type(e).__name__}: {e} ({why})")

    ca = {k: os.environ.get(k) for k in ("EPICS_CA_ADDR_LIST", "EPICS_CA_AUTO_ADDR_LIST", "EPICS_PVA_ADDR_LIST", "EPICS_PVA_AUTO_ADDR_LIST")}
    if not any(ca.values()):
        add("WARN", "EPICS network environment", "none of EPICS_CA_ADDR_LIST / EPICS_CA_AUTO_ADDR_LIST / EPICS_PVA_ADDR_LIST is set: fine on the beamline workstation if it works with caget, else set them as the staff do")
    else:
        add("PASS", "EPICS network environment", ", ".join(f"{k}={v}" for k, v in ca.items() if v))

    from . import home, config as cfg, beamline, access, paths
    h = home.ensure()
    try:
        t = h / ".write_test"
        t.write_text("x"); t.unlink()
        add("PASS", "BLADE home writable", str(h))
    except OSError as e:
        add("FAIL", "BLADE home writable", f"{h}: {e} (no move is made without an audit record)")
    bl = beamline.current()
    add("PASS" if bl.has_real else "FAIL", f"beamline {bl.id}", "REAL mode available" if bl.has_real else "no real-beamline description")
    if bl.has_real:
        if cfg.PROFILE != bl.id:
            cfg.load(bl.id)
        from .instrument import pvmap
        maps = pvmap.load_controls()
        ok = sum(1 for e in maps.values() if e.usable)
        add("PASS" if ok else "FAIL", "verified control <-> PV mappings", f"{ok} usable of {len(maps)}")
        from .instrument.hardware import EpicsInstrument, ROLES, MAX_MOVE_MM
        add("PASS", "per-command travel limit (linear axes)", f"{MAX_MOVE_MM:g} mm ($BLADE_MAX_MOVE_MM); soft limits, units and step chunks are checked on every move")
        stat = {cfg.MOTOR_NAMES[r]: cfg.MOTOR_PVS[r] for r in ROLES if r in cfg.MOTOR_PVS and r in cfg.MOTOR_NAMES}
        st = access.state()
        if not st["ok"]:
            add("FAIL", "access list", st["error"])
        else:
            ticked = {n: access.is_allowed(rec) for n, rec in stat.items()}
            add("PASS" if any(ticked.values()) else "WARN", "access list (green ticks)", f"{st['n_allowed']} device(s) ticked; station motors: " + ", ".join(f"{n} {'YES' if v else 'no'}" for n, v in ticked.items())
                + ("" if any(ticked.values()) else "  -> nothing can move until you tick devices on the Devices page"))
        tr = os.environ.get("BLADE_TRACK_S", "20")
        add("PASS", "device history tracker", f"every {tr} s while REAL ({'off' if tr == '0' else 'on'}), writes only changes")
    add("INFO", "not checked here", "network reachability of the motors/scalers/cameras: the pre-flight in the mode dialog (read-only) does that")
    return rows


def main():
    rows = run()
    w = max(len(r[1]) for r in rows)
    for lvl, what, d in rows:
        print(f"{lvl:5} {what:<{w}}  {d}")
    bad = sum(1 for r in rows if r[0] == "FAIL")
    print(("\nFAILED: fix the lines marked FAIL before switching to REAL BEAMLINE." if bad else "\nOK: nothing blocks REAL BEAMLINE mode on this machine (read the WARN lines)."))
    return 1 if bad else 0
