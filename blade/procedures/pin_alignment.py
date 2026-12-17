"""Rotation-axis (pin) alignment procedure, consolidated into the main procedure library (formerly `blade align`, retired 2026-11-15).

Goal: put the pin on the rotation axis (a, b -> 0) and the axis on the beam centre (c -> beam centre), model x(w) = c + a cos w + b sin w (see
pinregion/axis_align.py and playbooks/procedures.md). The image analysis is blade/pinregion (pin workflow v2, playbooks/pin_workflow_v2.md); this module is the decision logic (find-pin,
fast steps, +-step, sweep, calibration; the standard pin -> rotation-axis routine is procedures/pin_axis_align.py, `do_adaptive_align` was retired 2026-12-17) and runs on a `PinStage` view of any `Instrument` - the simulator today; the real beamline only when commanding it is allowed
again (it is NOT: a read-only instrument raises ReadOnlyError at the first move). Every function takes a `run` (blade/session.py: event log, frames, state)."""
import numpy as np
from .. import config as cfg
from ..pinregion import axis_align, measure_frame, fit_axis, overlay_jpeg


def _clean(m):
    return {k: v for k, v in m.items() if not k.startswith("_")}


class PinStage:
    """The few things the pin alignment needs from an Instrument, by ROLE (omega, x, y, z, base -> control names from the profile's station motors):
    omega/positions/moves in mm or deg, and one frame of the chosen camera. Same method names the old backends had, so the do_* functions are unchanged."""

    def __init__(self, inst, camera=None, state=None):
        self.inst = inst
        self.s = state if state is not None else {}
        self.s["camera"] = camera or self.s.get("camera") or cfg.DEFAULT_CAMERA or "gh1"
        self.s.setdefault("n_acq", 0)
        self.name = inst.name

    @property
    def camera(self):
        return self.s["camera"]

    def _ctl(self, role):
        return cfg.MOTOR_NAMES[role]

    def get_state(self):
        return self.s

    def get_omega(self):
        return float(self.inst.ctl(self._ctl("omega")))

    def positions(self):
        return {"omega": self.get_omega(), **{r: float(self.inst.ctl(self._ctl(r))) for r in ("x", "y", "z", "base")}}

    def move_omega(self, deg):
        self.inst.set(self._ctl("omega"), float(deg))

    def move(self, motor, mm):
        if motor not in ("x", "y", "z", "base"):
            raise ValueError(f"unknown motor {motor}")
        name = self._ctl(motor)
        self.inst.set(name, float(self.inst.ctl(name) + mm))

    def acquire(self):
        self.s["n_acq"] += 1
        return self.inst.frame(self.camera)


# ---- primitives -----------------------------------------------------------------------------------------------------
def goto_omega(run, deg):
    if abs(deg) > cfg.MAX_ROT_DEG + 1e-9:
        raise ValueError(f"omega {deg:+.1f} deg refused: beam alignment never rotates beyond +-{cfg.MAX_ROT_DEG:g} deg")
    before = run.inst.get_omega()
    run.inst.move_omega(deg)
    run.save()
    run.log("omega", f"omega {before:+.2f} -> {deg:+.2f} deg", {"from": before, "to": deg})


def _update_prior(run, m):
    """Learn the pin's top width / half-angle (from frames where both flanks were trusted; used to rescue one-sided frames) and the lit
    footprint (from clean frames; used when the pin hides part of it)."""
    b = m["beam"]
    if m["view"]["state"] == "in_view" and b.get("method") == "pin-excluded":
        hb = run.state.setdefault("beam_hist", [])
        hb.append({k: b[k] for k in ("cx", "cy", "width", "height", "box")})
        del hb[:-20]
        if len(hb) >= 2:
            run.state["beam_prior"] = {k: ([int(np.median([e["box"][i] for e in hb])) for i in range(4)] if k == "box" else float(np.median([e[k] for e in hb])))
                                       for k in ("cx", "cy", "width", "height", "box")}
    if m.get("quality") != "both_flanks":
        return
    h = run.state.setdefault("pin_prior_hist", {"w": [], "ang": []})
    h["w"] = (h["w"] + [m["top_width"]])[-30:]
    h["ang"] = (h["ang"] + [m["half_angle_deg"]])[-30:]
    if len(h["w"]) >= 2:
        run.state["pin_prior"] = {"top_width": float(np.median(h["w"])), "half_angle_deg": float(np.median(h["ang"]))}


def do_measure(run, omega=None, tag="meas"):
    if omega is not None:
        goto_omega(run, omega)
    img = run.inst.acquire()
    m = measure_frame(img, run.inst.get_omega(), run.state.get("pin_prior"), run.state.get("beam_prior"), pixel_um=cfg.PIXEL_UM)
    path, rel = run.next_frame_path(tag)
    overlay_jpeg(img, m, path)
    if cfg.SAVE_RAW:   # raw frame next to the overlay so any detection can be re-run / debugged offline
        np.savez_compressed(run.subdir("raw") / (path.stem + ".npz"), img=img, omega=run.inst.get_omega())
    _update_prior(run, m)
    d = _clean(m)
    if d["pin_col"] is not None:
        msg = f"omega {d['omega']:+.1f}: pin col {d['pin_col']:.2f}" + ("" if d["quality"] == "both_flanks" else f" ({d['quality']})")
    else:
        msg = f"omega {d['omega']:+.1f}: pin NOT usable [{d['view']['state']}] ({d['status']}; {'; '.join(d['reasons']) or d['message']})"
    run.log("measure", msg + f", beam cx {d['beam']['cx']:.1f}", d, rel)
    run.save()
    return d


def _beam_cx(ms):
    good = [m for m in ms if m["beam"]["width"] > 150]
    good = [m for m in good if m["beam"].get("method") == "pin-excluded"] or good   # prefer pin-excluded estimates
    v = [m["beam"]["cx"] for m in good]
    return float(np.median(v)) if v else float("nan")


def do_sweep(run, angles, tag="sweep"):
    ms = [do_measure(run, a, tag) for a in angles]
    ok = [m for m in ms if m["pin_col"] is not None]
    fit = fit_axis([m["omega"] for m in ok], [m["pin_col"] for m in ok])
    beam_cx = _beam_cx(ms)
    res = {"tag": tag, "angles": list(angles), "n_valid": len(ok), "beam_cx": beam_cx, "fit": fit,
           "omegas": [m["omega"] for m in ok], "cols": [m["pin_col"] for m in ok],
           "rejected": {f"{m['omega']:+.0f}": m["reasons"] for m in ms if m["pin_col"] is None}}
    if fit["ok"]:
        res["within_tol"] = {"a": abs(fit["a"]) < cfg.TOL_AB_PX, "b": abs(fit["b"]) < cfg.TOL_AB_PX,
                             "c_on_beam": abs(fit["c"] - beam_cx) < cfg.TOL_C_PX, "c_minus_beam_px": fit["c"] - beam_cx}
        run.state["last_fit"] = {"c": fit["c"], "a": fit["a"], "b": fit["b"], "rms": fit["rms"], "beam_cx": beam_cx,
                                 "stale": False}
        msg = (f"sweep fit: axis c={fit['c']:.2f}, a={fit['a']:+.2f}, b={fit['b']:+.2f} px, rms {fit['rms']:.2f}; "
               f"beam cx {beam_cx:.1f} (c-beam {fit['c'] - beam_cx:+.1f})")
    else:
        msg = f"sweep fit failed: {fit['reason']}"
    run.log("sweep_fit", msg, res)
    run.save()
    return res


def cal_get(run, motor):
    return run.state["calibration"].get(motor)


def _moves_from_abc(run, a, b, c, bcx):
    """Moves (mm) that cancel a, b and bring c onto the beam centre. Uses run calibrations if present, else the confirmed constants.
    Entries are None when the needed quantity is unknown (nan)."""
    notes, mv = [], {}
    cx, cz, cb = cal_get(run, "x"), cal_get(run, "z"), cal_get(run, cfg.BASE_MOTOR)
    # pin x: cancel a (image column at omega=0 changes by -a)
    if not np.isfinite(a):
        mv["x"] = None
    elif cx:
        mv["x"] = -a / cx["d_a_per_mm"]
    else:
        mv["x"] = cfg.px_to_mm(-a / cfg.IMAGE_COL_PER_X)
        notes.append("x sign from IMAGE_COL_PER_X (user-confirmed), not calibrated in this run")
    # pin z: cancel b
    if not np.isfinite(b):
        mv["z"] = None
    elif cz:
        mv["z"] = -b / cz["d_b_per_mm"]
    else:
        mv["z"] = -cfg.ROT_SIGN * cfg.px_to_mm(b)
        notes.append("z sign from ROT_SIGN (user-confirmed), not calibrated in this run")
    # base: bring the axis onto the beam centre. NOTE the pin moves above do not change c; the base move shifts c (and the pin with it).
    if not (np.isfinite(c) and np.isfinite(bcx)):
        mv[cfg.BASE_MOTOR] = None
    elif cb:
        mv[cfg.BASE_MOTOR] = (bcx - c) / cb["d_c_per_mm"]
    elif cfg.BASE_COL_PER_BASE is not None:
        mv[cfg.BASE_MOTOR] = (bcx - c) / (cfg.BASE_COL_PER_BASE * 1e3 / cfg.PIXEL_UM)
    else:
        mv[cfg.BASE_MOTOR] = None
        notes.append(f"base motor '{cfg.BASE_MOTOR}' sign/size unknown: run `calibrate --motor {cfg.BASE_MOTOR}` first")
    return mv, notes


def do_propose(run):
    lf = run.state.get("last_fit")
    if not lf:
        return {"ok": False, "reason": "no sweep fit yet; run `sweep` first"}
    a, b, c, bcx = lf["a"], lf["b"], lf["c"], lf["beam_cx"]
    mv, notes = _moves_from_abc(run, a, b, c, bcx)
    res = {"ok": True, "from_fit": {"a": a, "b": b, "c": c, "beam_cx": bcx, "stale": lf.get("stale", False)},
           "proposed_moves_mm": mv, "notes": notes}
    if lf.get("stale"):
        res["notes"].append("fit is STALE (a motor moved since the sweep): re-sweep before trusting this")
    run.log("proposal", "proposed moves (not executed): " + ", ".join(f"{k} {v:+.4f} mm" if v is not None else f"{k} ?" for k, v in mv.items()), res)
    return res


def do_move(run, motor, mm, reason=""):
    lim = cfg.MAX_STEP_BASE_MM if motor == cfg.BASE_MOTOR else cfg.MAX_STEP_PIN_MM
    if motor not in ("x", "y", "z", cfg.BASE_MOTOR):
        return {"ok": False, "reason": f"unknown motor {motor}"}
    if abs(mm) > lim:
        run.log("warning", f"REFUSED move {motor} {mm:+.4f} mm: exceeds the {lim} mm per-step limit", {"motor": motor, "mm": mm})
        return {"ok": False, "reason": f"|{mm}| mm exceeds per-step limit {lim} mm; split the move"}
    before = dict(run.inst.positions())
    run.inst.move(motor, mm)
    after = dict(run.inst.positions())
    if run.state.get("last_fit"):
        run.state["last_fit"]["stale"] = True
    run.save()
    run.log("move", f"MOVE {motor} {mm:+.4f} mm ({reason or 'no reason given'}); {motor}: {before[motor]:+.4f} -> {after[motor]:+.4f}",
            {"motor": motor, "mm": mm, "reason": reason, "before": before, "after": after})
    return {"ok": True, "motor": motor, "mm": mm, "before": before, "after": after}


def move_split(run, motor, mm, reason=""):
    """do_move, but a move above the per-step limit is split into equal chunks (every chunk still goes through the limit check)."""
    lim = cfg.MAX_STEP_BASE_MM if motor == cfg.BASE_MOTOR else cfg.MAX_STEP_PIN_MM
    n = max(1, int(np.ceil(abs(mm) / lim)))
    for _ in range(n):
        r = do_move(run, motor, mm / n, reason + (f" (1/{n})" if n > 1 else ""))
        if not r["ok"]:
            return r
    return {"ok": True, "motor": motor, "mm": mm}


MIN_MOVE_MM = 0.0005


def do_step_pm(run, theta, apply=False, base=False, force=False):
    """One fast correction step: measure -theta, 0, +theta (monotonic rotation, nearest end first) -> a, b, c -> optionally move.
    b = (x+ - x-)/(2 sin t) -> z.  a = (x0 - mean)/(1 - cos t) (t >= 30) -> x.  c = x0 - a (= mean at 90) -> base motor if `base`."""
    cur = run.inst.get_omega()
    near, far = (-theta, theta) if abs(cur + theta) <= abs(cur - theta) else (theta, -theta)
    # no pin-shape prior yet: measure omega=0 first (full view there), so that a flank lost to the grey bevel wedge at large |omega|
    # can be rescued from the other flank
    order = [0, near, far] if not run.state.get("pin_prior") else [near, 0, far]
    ms = {w: do_measure(run, w, f"pm{theta:g}") for w in order}
    bad = {f"{w:+.0f}": ms[w]["reasons"] or [ms[w]["view"]["state"]] for w in order if ms[w]["pin_col"] is None}
    if bad:
        states = {ms[w]["view"]["state"] for w in order if ms[w]["pin_col"] is None}
        return {"ok": False, "reason": f"pin not usable at {sorted(bad)}", "details": bad, "states": sorted(states),
                "suggest": ("pin absent / another object in view: run `find-pin`" if states & {"absent", "no_beam", "other_object"} else
                            f"try a smaller theta (e.g. {max(10, theta // 2):g}); the pin runs into the lit-area edge at +-{theta:g}")}
    x0, xp, xm = ms[0]["pin_col"], ms[theta]["pin_col"], ms[-theta]["pin_col"]
    a, b = axis_align.estimate_ab(x0, xp, xm, theta)
    c = x0 - a if np.isfinite(a) else float("nan")
    bcx = _beam_cx(list(ms.values()))
    mv, notes = _moves_from_abc(run, a, b, c, bcx)
    res = {"ok": True, "theta": theta, "x0": x0, "x_plus": xp, "x_minus": xm, "a": None if np.isnan(a) else a, "b": b,
           "c": None if np.isnan(c) else c, "beam_cx": bcx, "c_minus_beam_px": None if np.isnan(c) else c - bcx,
           "proposed_moves_mm": mv, "applied": {}, "notes": notes}
    prev = run.state.get("pm_prev")
    if apply and prev and prev.get("z_applied") and abs(b) > max(5.0, 0.5 * abs(prev["b"])) and not force:
        res.update(sign_suspect=True, ok=False, reason=f"|b| did not shrink after the last z move ({prev['b']:+.1f} -> {b:+.1f} px): "
                   "wrong sign or a backlash/timing problem. Nothing moved; re-check, or pass --force")
        run.log("warning", res["reason"], res)
        return res
    if apply:
        for motor in ("z", "x") + ((cfg.BASE_MOTOR,) if base else ()):
            d = mv.get(motor)
            if d is None or abs(d) < MIN_MOVE_MM:
                continue
            r = move_split(run, motor, d, f"step +-{theta:g}: cancel " + {"z": "b", "x": "a", cfg.BASE_MOTOR: "c-beam"}[motor])
            if not r["ok"]:
                res.update(ok=False, reason=r["reason"]); break
            res["applied"][motor] = d
    run.state["pm_prev"] = {"b": b, "z_applied": "z" in res["applied"]}
    ok_ab = abs(b) < cfg.TOL_AB_PX and (np.isnan(a) or abs(a) < cfg.TOL_AB_PX)
    res["converged"] = bool(ok_ab and np.isfinite(c) and abs(c - bcx) < cfg.TOL_C_PX)
    run.state["last_fit"] = {"c": None if np.isnan(c) else c, "a": None if np.isnan(a) else a, "b": b, "rms": 0.0, "beam_cx": bcx,
                             "stale": bool(res["applied"])} if np.isfinite(c) else run.state.get("last_fit")
    run.log("pm_step", f"step +-{theta:g}: a={res['a'] if res['a'] is None else round(res['a'], 2)}, b={b:+.2f}, "
            f"c-beam={res['c_minus_beam_px'] if res['c_minus_beam_px'] is None else round(res['c_minus_beam_px'], 2)} px; "
            f"applied {', '.join(f'{k} {v:+.4f} mm' for k, v in res['applied'].items()) or 'nothing'}", res)
    run.save()
    return res


def do_fast_align(run, verify=True, steps=None):
    """The quick routine: +-30 (z, x) -> +-90 (z, x, base) -> verify. ~3 short rotations instead of calibration + many sweeps."""
    out = {"ok": True, "steps": []}
    for th in (steps or cfg.FAST_STEPS_DEG):
        r = do_step_pm(run, th, apply=True, base=th >= 60)
        out["steps"].append({k: r.get(k) for k in ("theta", "a", "b", "c_minus_beam_px", "applied", "ok", "reason", "suggest", "states")})
        if not r["ok"]:
            out.update(ok=False, reason=f"step +-{th:g} failed: {r.get('reason')}", suggest=r.get("suggest"))
            return out
    if verify:
        r = do_step_pm(run, (steps or cfg.FAST_STEPS_DEG)[-1], apply=False)
        out["verify"] = {k: r.get(k) for k in ("theta", "a", "b", "c_minus_beam_px", "converged", "ok", "reason")}
        out["converged"] = bool(r.get("converged"))
    return out


def _spiral(nx, ny):
    """Integer offsets (i, j), |i|<=nx, |j|<=ny (start cell excluded): row j=0 first, then j=+-1, ..."""
    pts = [(i, j) for i in range(-nx, nx + 1) for j in range(-ny, ny + 1) if (i, j) != (0, 0)]
    return sorted(pts, key=lambda p: (abs(p[1]), abs(p[0]), p))   # whole x line first (the pin is a long vertical object), then y rows


def do_find_pin(run, max_steps=60, use_y=True):
    """Bring the pin into the lit footprint. Follows hints when the pin is partly visible; if it is absent, searches x (and y)
    outward from the start in footprint-sized steps within SEARCH_RADIUS_*; returns to the start position if nothing is found."""
    start = dict(run.inst.positions())
    pos = {"x": 0.0, "y": 0.0}                       # offsets from the start (mm), tracked here
    log = []

    def goto(tx, ty, why):
        for motor, tgt in (("x", tx), ("y", ty)):
            d = tgt - pos[motor]
            if abs(d) >= MIN_MOVE_MM:
                r = move_split(run, motor, d, why)
                if not r["ok"]:
                    return r
                pos[motor] = tgt
        return {"ok": True}

    m = do_measure(run, None, "find")
    steps, cells, k = 0, None, 0
    while True:
        v = m["view"]
        log.append({"state": v["state"], "x": pos["x"], "y": pos["y"]})
        if v["state"] == "in_view":
            run.log("find_pin", f"pin in view at offset x {pos['x']:+.3f}, y {pos['y']:+.3f} mm", {"offset_mm": dict(pos)})
            return {"ok": True, "found": True, "offset_mm": dict(pos), "steps": steps, "positions": run.inst.positions()}
        if v["state"] == "no_beam":
            goto(0.0, 0.0, "find-pin: return to start"); return {"ok": False, "found": False, "reason": v["why"], "steps": steps}
        if steps >= max_steps:
            break
        steps += 1
        h = v.get("hint")
        if v["state"] == "partial" and h:
            tx = float(np.clip(pos["x"] + h.get("x_mm", 0.0), -cfg.SEARCH_RADIUS_X_MM, cfg.SEARCH_RADIUS_X_MM))
            ty = float(np.clip(pos["y"] + (h.get("y_mm", 0.0) if use_y else 0.0), -cfg.SEARCH_RADIUS_Y_MM, cfg.SEARCH_RADIUS_Y_MM))
            run.log("note", f"find-pin: pin partly visible ({v['why']}); moving x {tx - pos['x']:+.3f}, y {ty - pos['y']:+.3f} mm to bring it in", {"agent": False})
            if abs(tx - pos["x"]) < MIN_MOVE_MM and abs(ty - pos["y"]) < MIN_MOVE_MM:
                break                                   # hint cannot be followed any further
        else:                                           # absent or no usable hint: search outward
            if cells is None:
                b = m["beam"]
                sx = min(cfg.SEARCH_STEP_FRAC * b["width"] * cfg.PIXEL_UM * 1e-3, cfg.MAX_STEP_PIN_MM)
                sy = min(cfg.SEARCH_STEP_FRAC * b["height"] * cfg.PIXEL_UM * 1e-3, cfg.MAX_STEP_PIN_MM)
                cells = [(i * sx, j * sy) for i, j in _spiral(int(cfg.SEARCH_RADIUS_X_MM / sx), int(cfg.SEARCH_RADIUS_Y_MM / sy) if use_y else 0)]
            if k >= len(cells):
                break
            tx, ty = cells[k]; k += 1
            run.log("note", f"find-pin: no pin in view; searching at offset x {tx:+.3f}, y {ty:+.3f} mm", {"agent": False})
        r = goto(tx, ty, "find-pin")
        if not r["ok"]:
            return {"ok": False, "found": False, "reason": r["reason"], "steps": steps}
        m = do_measure(run, None, "find")
    goto(0.0, 0.0, "find-pin: nothing found, back to start")
    run.log("find_pin", "pin NOT found within the search limits; returned to the start position", {"steps": steps})
    return {"ok": False, "found": False, "reason": "pin not found within the search radius / step budget; returned to start", "steps": steps,
            "searched": len(log)}


def do_calibrate(run, motor, mm, undo=True):
    """Small test move: re-fit before/after to learn how (a, b, c) respond per mm; stores the calibration."""
    run.log("note", f"calibrating {motor} with a {mm:+.4f} mm test move", {"agent": False})
    f0 = do_sweep(run, cfg.DEFAULT_SWEEP_DEG, "cal_before")["fit"]
    r = do_move(run, motor, mm, "calibration test move")
    if not r["ok"]:
        return r
    f1 = do_sweep(run, cfg.DEFAULT_SWEEP_DEG, "cal_after")["fit"]
    if not (f0["ok"] and f1["ok"]):
        return {"ok": False, "reason": "sweeps failed"}
    d = {k: (f1[k] - f0[k]) / mm for k in ("a", "b", "c")}
    cal = {"d_a_per_mm": d["a"], "d_b_per_mm": d["b"], "d_c_per_mm": d["c"], "test_mm": mm}
    expected = 1e3 / cfg.PIXEL_UM
    main = {"x": "d_a_per_mm", "z": "d_b_per_mm", cfg.BASE_MOTOR: "d_c_per_mm"}.get(motor)
    cal["px_per_mm"] = abs(cal[main]) if main else None
    cal["matches_pixel_size"] = (abs(abs(cal[main]) - expected) / expected < 0.15) if main else None
    run.state["calibration"][motor] = cal
    run.save()
    run.log("calibration", f"calibrated {motor}: d(a,b,c)/mm = ({d['a']:+.1f}, {d['b']:+.1f}, {d['c']:+.1f}) px/mm "
            f"(expected |.| = {expected:.0f} for the main term)", cal)
    if undo:
        do_move(run, motor, -mm, "undo calibration test move")
    return {"ok": True, "calibration": cal, "undone": undo}
