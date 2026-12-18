"""Put the pin on the rotation axis of the sample stage (user procedure, 2026-11-17). SIMULATOR ONLY in practice: it moves samE.x / samE.z, so on a read-only instrument (the real
beamline) the first move raises ReadOnlyError; `apply=False` measures and PROPOSES instead.

The procedure, exactly as the user described it:

  1. omega = 0: the whole pin must be in view (no centring move: it says nothing about the alignment; a pin only partly in view first follows the recogniser's sideways hint).
  2. Rotate to the most NEGATIVE omega (magnitude below `max_deg`, 90 at most) at which the WHOLE pin is still in the field of view (usable measurement: both top corners inside
     the lit window, both flanks measured) and note how far the pin axis has moved in the image there.  That displacement is the correction needed at that angle.
  3. Same for the most POSITIVE omega.
  4. Apply the correction and repeat from 2, until the pin can be rotated to both -90 and +90 deg with no correction needed (|correction| < `tol_um`, 2 um by default).

Maths (pinregion/axis_align.py): the pin axis at angle w is at image column x(w) = c + a cos w + b sin w, with (a, b) the pin's offset from the rotation axis in the rotating frame (a along
samE.x, b along samE.z) and c the image column of the rotation axis. The displacement measured at an angle w, d(w) = x(w) - x(0) = a (cos w - 1) + b sin w, is the correction that angle asks
for; the two ends together fix both unknowns (a least-squares fit of c, a, b over every usable angle of the pass, so extra bisection points only add accuracy), and the moves that cancel
them are  samE.x: -a,  samE.z: -b  (signs from the profile). Once a = b = 0 the pin axis stays at column c at every omega: that is the convergence test. Then (default, user 2026-11-17) the rotation axis goes onto the BEAM with the base (samE.aerox): the pin axis is now the rotation axis, so the pin is parked out of the lit window with a sideways samE.x
move, the clean beam footprint is measured (no shadow), the pin is put back with the exact reverse move, and aerox moves until the pin-axis column equals the beam centre (re-measured after every move,
verified at -90 / +90). Disable with `centre_axis=False` (the moves are then only proposed).

How far each side goes: bisection between omega = 0 (known good) and the limit (`max_deg`): the first look is at the previous pass's limit (90 on the first), so once the pin is nearly
aligned a pass costs just 3 frames (0, -90, +90). Never beyond +-`max_deg` (profile `limits.max_rot_deg`).

Everything takes an `Instrument`; `progress(event)` (optional) receives every step as a dict (kinds: start, move, measure, pass, done), `should_stop()` (optional) ends the run cleanly at the next
step - this is how the GUI follows and stops it live. Nothing here ever asks the hidden truth of the simulator."""
import time
import numpy as np
from .. import config as cfg
from ..pinregion import measure_frame, fit_axis
from ..analysis.beam import analyze_frame, beam_center
from ._util import accepts_world, working_range, REAL_HALF_RANGE_MM

MIN_MOVE_MM = 0.0002
MIN_REACH_DEG = 0.1             # a pin that leaves the field of view before this angle on either side (>= ~10 mm off the axis) cannot be measured at all: the run stops (nothing is guessed)
B_ONLY_DEG = 15.0               # below this reach only b (samE.z) is corrected, from the slope at the reachable angles; a needs a larger angle. Reach then grows pass by pass
A_FULL_DEG = 30.0               # below this reach the cos term is poorly determined: only a fraction of the x correction is applied (as the retired do_adaptive_align did)


class Stopped(Exception):
    """Raised by the step hook when the caller asked for the run to stop."""


class _Run:
    """The state of one run: the instrument, the hooks and the record the procedure returns."""

    def __init__(self, inst, cam, progress, should_stop, pace_s):
        self.inst, self.cam, self.progress, self.should_stop, self.pace_s = inst, cam, progress, should_stop, float(pace_s)
        self.pixel_um = float(inst.cams[cam]["pixel_um"])
        self.frames, self.moves, self.points = 0, [], []
        self.prior = None                       # {"top_width": px, "half_angle_deg": deg} learned in this run (rescue / identity check, as the other pin procedures)
        self.names = {r: cfg.MOTOR_NAMES[r] for r in ("omega", "x", "z", "base")}
        self.pass_no = 0

    # -- hooks ------------------------------------------------------------------------------------------------------------------
    def emit(self, kind, **kw):
        if self.progress:
            self.progress({"kind": kind, "pass": self.pass_no, "t": time.time(), **kw})

    def check(self):
        if self.should_stop and self.should_stop():
            raise Stopped()

    def pause(self):
        if self.pace_s > 0:
            time.sleep(self.pace_s)

    # -- instrument access --------------------------------------------------------------------------------------------------------
    def omega(self):
        return float(self.inst.ctl(self.names["omega"]))

    def pos(self, role):
        return float(self.inst.ctl(self.names[role]))

    def goto_omega(self, deg):
        self.check()
        if abs(deg) > cfg.MAX_ROT_DEG + 1e-9:
            raise ValueError(f"omega {deg:+.1f} deg refused: never beyond +-{cfg.MAX_ROT_DEG:g} deg")
        before = self.omega()
        if abs(before - deg) > 1e-6:
            self.inst.set(self.names["omega"], float(deg))
            self.emit("move", motor="omega", before=before, after=float(deg), why="rotate")
            self.pause()

    def move(self, role, mm, why):
        """Relative move of x / z / base in chunks that respect the per-step limit; recorded."""
        lim = cfg.MAX_STEP_BASE_MM if role == "base" else cfg.MAX_STEP_PIN_MM
        n = max(1, int(np.ceil(abs(mm) / lim)))
        before = self.pos(role)
        for _ in range(n):
            self.check()
            self.inst.set(self.names[role], float(self.inst.ctl(self.names[role]) + mm / n))
        after = self.pos(role)
        self.moves.append({"motor": role, "name": self.names[role], "mm": float(mm), "before": before, "after": after, "why": why})
        self.emit("move", motor=role, name=self.names[role], before=before, after=after, mm=float(mm), why=why)
        self.pause()

    def measure(self, omega=None, tag=""):
        """Rotate (optionally) and measure the pin in one full-resolution frame. Returns the `measure_frame` dict plus `col_um` helpers."""
        if omega is not None:
            self.goto_omega(omega)
        self.check()
        img = self.inst.frame(self.cam, bin_=1).astype(float)
        self.frames += 1
        w = self.omega()
        m = measure_frame(img, w, self.prior, None, pixel_um=self.pixel_um)
        for k in [k for k in m if k.startswith("_")]:
            m.pop(k)
        if m.get("quality") == "both_flanks" and m.get("top_width"):      # learn the pin's top width / half angle from good frames only
            h = self.__dict__.setdefault("_hist", {"w": [], "ang": []})
            h["w"] = (h["w"] + [m["top_width"]])[-20:]
            h["ang"] = (h["ang"] + [m["half_angle_deg"]])[-20:]
            if len(h["w"]) >= 2:
                self.prior = {"top_width": float(np.median(h["w"])), "half_angle_deg": float(np.median(h["ang"]))}
        b = m["beam"]
        self.emit("measure", tag=tag, omega=w, usable=bool(m["pin_col"] is not None), pin_col=m["pin_col"], window_cx=b["cx"] if b["width"] > 0 else None,
                  state=m["view"]["state"], reasons=m["reasons"][:2], frame_px=list(img.shape[::-1]), pixel_um=self.pixel_um)
        return m


def _centre_col(m):
    b = m["beam"]
    return float(b["cx"]) if b["width"] > 0 else None


def _x_mm_for(a_px, pixel_um):
    """samE.x move (mm) that cancels a pin offset a (image px): a changes by IMAGE_COL_PER_X px-mm per mm of x (profile, hardware-confirmed sign)."""
    return -float(a_px) * pixel_um * 1e-3 / cfg.IMAGE_COL_PER_X


def _z_mm_for(b_px, pixel_um):
    return -cfg.ROT_SIGN * float(b_px) * pixel_um * 1e-3


def _probe_side(run, sgn, first_deg, max_deg, res_deg):
    """Furthest omega of this sign (magnitude <= max_deg) at which the whole pin is measurable. Bisection between 0 (the caller measured it) and `first_deg`; the first look is at
    `first_deg` itself, so a pin that is already well aligned takes ONE frame per side. Returns (points [(omega, col)], reach_deg)."""
    pts, good, bad = [], 0.0, None
    th = min(first_deg, max_deg)
    while True:
        m = run.measure(sgn * th, f"{'-' if sgn < 0 else '+'}{th:.0f}")
        if m["pin_col"] is not None:
            pts.append((m["omega"], float(m["pin_col"])))
            good = th
            if bad is None:
                if th >= max_deg - 1e-9:
                    break                                   # the end of the allowed range is reachable
                th = min(max_deg, th + max(res_deg, 0.5 * (max_deg - th)))   # (only reachable when first_deg < max_deg: try further out)
                continue
        else:
            bad = th if bad is None else min(bad, th)
        nxt = 0.5 * (good + bad)
        if bad - good <= (min(res_deg, max(0.05, 0.3 * good)) if good > 0 else 0.05):      # relative resolution: a pin far off the axis (mm) only stays in view over a degree or less;
            break                                                                              # the reach grows as the corrections shrink b, so tiny angles are enough to start
        th = nxt
    return pts, good


@accepts_world
def align_pin_axis(inst, cam=None, tol_um=2.0, max_deg=None, max_passes=12, res_deg=5.0, apply=True, centre_axis=True, progress=None, should_stop=None, pace_s=0.0):
    """Align the pin onto the rotation axis and, by default (`centre_axis=True`), the axis onto the beam (module docstring). Returns a JSON-able dict:
      ok, converged, reason, stopped, passes[ {pass, reach_minus_deg, reach_plus_deg, points[[omega, col_px]], displacement_um{omega: um}, a_px, b_px, c_px, a_um, b_um, rms_px, moves_mm, converged} ],
      final {a_um, b_um, c_px, window_cx_px, axis_minus_window_um, reach_minus_deg, reach_plus_deg}, moves[], frames, positions, proposal (base shift, never applied unless centre_axis)
    `apply=False`: measure (one pass) and return the moves it would make, moving only omega. `tol_um`: the residual correction at which the pass counts as 'no correction needed'."""
    cam = cam or cfg.DEFAULT_CAMERA or "gh1"
    max_deg = float(min(cfg.MAX_ROT_DEG, max_deg if max_deg is not None else cfg.MAX_ROT_DEG))
    run = _Run(inst, cam, progress, should_stop, pace_s)
    pu = run.pixel_um
    tol_px = tol_um / pu
    out = {"ok": False, "converged": False, "stopped": False, "reason": None, "camera": cam, "pixel_um": pu, "tol_um": tol_um, "max_deg": max_deg, "apply": bool(apply), "passes": []}
    run.emit("start", camera=cam, tol_um=tol_um, max_deg=max_deg, pixel_um=pu, apply=bool(apply))
    try:
        # ---- 1. omega = 0: the whole pin in view (no centring move) ---------------------------------------------------------------
        m = run.measure(0.0, "0")
        for _ in range(4):                          # a pin only PARTLY in view with a move hint (a flank at the window edge): follow the hint sideways (samE.x) to bring it in
            hint = (m["view"].get("hint") or {}) if m["pin_col"] is None and m["view"]["state"] == "partial" else {}
            if not (apply and abs(hint.get("x_mm", 0.0)) >= MIN_MOVE_MM):
                break
            run.move("x", float(hint["x_mm"]), "bring the partly visible pin into the field of view (recogniser hint)")
            m = run.measure(0.0, "0")
        if m["pin_col"] is None:
            out["reason"] = (f"the whole pin is not in view at omega = 0 ({m['view']['state']}: {m['view'].get('why') or '; '.join(m['reasons']) or m['message']}); bring it into view first "
                             "(vbl_find_pin / vbl_centre_pin) - nothing is guessed")
            return _finish(run, out)
        # ---- 2-4. both ends, correct, repeat ------------------------------------------------------------------------------------------------
        reach = (max_deg, max_deg)
        prev = None
        for k in range(1, max_passes + 1):
            run.pass_no = k
            x0 = float(m["pin_col"])
            pts = [(0.0, x0)]
            neg, rn = _probe_side(run, -1, reach[0], max_deg, res_deg)
            pos, rp = _probe_side(run, +1, reach[1], max_deg, res_deg)
            pts += neg + pos
            om, col = [p[0] for p in pts], [p[1] for p in pts]
            rec = {"pass": k, "reach_minus_deg": rn, "reach_plus_deg": rp, "points": [[o, c] for o, c in pts],
                   "displacement_um": {f"{o:+.1f}": (c - x0) * pu for o, c in pts if o != 0.0}}
            reach = (max(rn * 3, 2 * res_deg), max(rp * 3, 2 * res_deg))
            lowest = min(rn, rp)
            if lowest < MIN_REACH_DEG:
                rec["reason"] = f"the pin leaves the field of view within {MIN_REACH_DEG:g} deg on the {'negative' if rn < rp else 'positive'} side"
                out["passes"].append(rec)
                out["reason"] = rec["reason"] + ": centre it better or run vbl_find_pin / vbl_centre_pin first; the routine does not guess"
                return _finish(run, out)
            if lowest < B_ONLY_DEG:                                  # b only: d(w) = b sin w from the points reached (the a term is ~ a (1 - cos w), negligible here)
                dd = np.array([c_ - x0 for o_, c_ in pts[1:]]); sn = np.sin(np.radians([o_ for o_, _ in pts[1:]]))
                a, b, c = 0.0, float((dd * sn).sum() / (sn * sn).sum()), None
                fit = {"ok": True, "rms": float(np.sqrt(np.mean((dd - b * sn) ** 2)))}
                frac_a = 0.0
            else:
                fit = fit_axis(om, col)
                if not fit["ok"]:
                    rec["reason"] = fit["reason"]
                    out["passes"].append(rec)
                    out["reason"] = f"pass {k}: {fit['reason']}"
                    return _finish(run, out)
                a, b, c = fit["a"], fit["b"], fit["c"]
                frac_a = 1.0 if lowest >= A_FULL_DEG else max(0.25, lowest / A_FULL_DEG)     # a pin that leaves early determines a poorly
            dx_mm, dz_mm = _x_mm_for(a * frac_a, pu), _z_mm_for(b, pu)
            full_range = rn >= max_deg - 1e-9 and rp >= max_deg - 1e-9
            rec.update(a_px=a if c is not None else None, b_px=b, c_px=c, a_um=a * pu if c is not None else None, b_um=b * pu, b_only=c is None, rms_px=fit["rms"], x_mm=dx_mm, z_mm=dz_mm, a_fraction=frac_a, window_cx_px=_centre_col(m),
                       converged=bool(c is not None and full_range and abs(a) < tol_px and abs(b) < tol_px))
            # a correction that did not shrink what it was meant to cancel = wrong sign or backlash: stop, do not chase it
            if prev and apply and ((prev["z"] and abs(b) > max(3.0, 0.5 * abs(prev["b"]))) or (prev["x"] and prev["reach"] >= 2 * A_FULL_DEG and abs(a) > max(3.0, 0.9 * abs(prev["a"])))):
                rec["reason"] = "a or b did not shrink after the last correction (sign or backlash problem)"
                out["passes"].append(rec)
                out.update(reason=rec["reason"], sign_suspect=True)
                run.emit("pass", **rec)
                return _finish(run, out)
            out["passes"].append(rec)
            run.emit("pass", **rec, c_minus_window_um=None if c is None else (c - _centre_col(m)) * pu)
            if rec["converged"]:
                out["ok"] = out["converged"] = True
                break
            if not apply:
                out["ok"] = True
                out["reason"] = "apply=False: nothing was moved; the corrections of the first pass are in passes[0].x_mm / z_mm"
                break
            applied = {"x": False, "z": False}
            for role, mm in (("z", dz_mm), ("x", dx_mm)):
                if abs(mm) >= MIN_MOVE_MM:
                    run.move(role, mm, f"pass {k}: cancel " + ("b (z)" if role == "z" else "a (x)"))
                    applied[role] = True
            rec["applied"] = dict(applied)
            prev = {"a": a, "b": b, "reach": min(rn, rp), **{r: applied[r] for r in ("x", "z")}}      # `a` is only judged against a pass that reached far enough to measure it
            m = run.measure(0.0, "0")
            if m["pin_col"] is None:
                out["reason"] = f"the pin was lost at omega = 0 after the correction ({m['view']['state']})"
                return _finish(run, out)
        else:
            out["reason"] = f"not converged after {max_passes} passes"
        # ---- the rotation axis onto the BEAM: park the pin out of view, find the beam, put the pin back, move aerox ---------------------------------
        if out["converged"] and centre_axis and apply:
            bc = _centre_axis_on_beam(run, out, tol_px)
            if not bc["ok"]:
                out["converged"] = out["ok"] = False
                out["reason"] = "pin on the rotation axis, but the axis could not be put on the beam: " + (bc.get("reason") or "?")
        else:
            last = out["passes"][-1] if out["passes"] else None
            if last and last.get("c_px") is not None:        # proposal only (no pin-out measurement): relative to the lit window of the frames, which the pin shadow may bias
                cw = _centre_col(m) if _centre_col(m) is not None else last["window_cx_px"]
                shift_px = cw - last["c_px"]
                bm = (shift_px * pu * 1e-3) / cfg.BASE_COL_PER_BASE if cfg.BASE_COL_PER_BASE else None
                out["proposal"] = {"axis_minus_window_um": -shift_px * pu, "base_motor": run.names["base"], "base_move_mm": bm,
                                   "note": "relative to the lit window with the pin in view; run with centre_axis=True to measure the beam with the pin moved out"}
    except Stopped:
        out["stopped"], out["reason"] = True, "stopped by the user"
    except Exception as e:          # ReadOnlyError on the real beamline, out-of-range moves ...
        out["reason"] = f"{type(e).__name__}: {e}"
        out["error"] = type(e).__name__
    return _finish(run, out)


def _centre_axis_on_beam(run, out, tol_px):
    """Stage 2 (user, 2026-11-17): the pin is on the rotation axis (a, b ~ 0), so the pin axis IS the rotation axis. Put it on the beam: (1) park the pin out of the lit window with a sideways samE.x
    move (the pin only moves relative to the axis), (2) measure the clean beam footprint (no shadow), (3) put the pin back with the exact reverse move, (4) move the base (samE.aerox) until the pin
    axis column equals the beam centre, re-measuring after each move, (5) verify at -90 / +90. Returns the record stored as out['beam_centering']."""
    pu = run.pixel_um
    rec = {"ok": False, "steps": []}
    out["beam_centering"] = rec
    run.pass_no = len(out["passes"]) + 1
    m = run.measure(0.0, "0")
    if m["pin_col"] is None:
        rec["reason"] = f"the pin is not in view at omega = 0 ({m['view']['state']})"
        return rec
    b = m["beam"]
    x_start = run.pos("x")
    lo, hi = working_range(run.inst, run.names["x"])
    col = float(m["pin_col"])
    # (1) park the pin sideways, to the nearer outside of the lit window, with a margin for the pin's width and the dim halo
    margin = 0.25 * b["width"] + 150.0
    left_target, right_target = b["box"][0] - margin, b["box"][1] + margin
    options = sorted([left_target - col, right_target - col], key=abs)
    run.emit("note", text="finding the beam: moving the pin out of the field of view (sideways, samE.x; undone exactly afterwards)")
    parked = None
    for shift_px in options:
        for grow in (1.0, 1.5):
            mm = _x_mm_for(-shift_px * grow, pu)
            if not (lo <= x_start + mm <= hi):
                break
            run.move("x", x_start + mm - run.pos("x"), "park the pin out of the field of view to measure the beam")
            mo = run.measure(0.0, "pin out")
            if not mo["pin_object"]:
                parked = mo
                break
        if parked:
            break
    if not parked:
        run.move("x", x_start - run.pos("x"), "pin could not be moved out of the view: undo")
        rec["reason"] = "could not move the pin out of the field of view within the samE.x range"
        return rec
    # (2) the clean beam footprint (median of two frames)
    cxs = []
    for _ in range(2):
        img = run.inst.frame(run.cam, bin_=1).astype(float)
        run.frames += 1
        an = analyze_frame(img, run.pixel_um)                  # beam centre = Gaussian-fit centre of the column profile (the BLADE default)
        if an.get("beam") and an["box_px"]["width"] >= 150:
            cxs.append(beam_center(an, "gaussian")[0])
            fp = an["box_px"]
    if not cxs:
        run.move("x", x_start - run.pos("x"), "no beam found with the pin out: put the pin back")
        rec["reason"] = "no lit beam footprint found with the pin out of view"
        return rec
    beam_cx = float(np.median(cxs))
    rec.update(beam_cx_px=beam_cx, beam_width_px=fp["width"], x_parked_mm=run.pos("x"))
    run.emit("note", text=f"beam centre with the pin out of view: column {beam_cx:.1f} px")
    # (3) pin back, exactly
    run.move("x", x_start - run.pos("x"), "put the pin back (reverse of the park move)")
    m = run.measure(0.0, "0")
    if m["pin_col"] is None:
        rec["reason"] = f"the pin was not recognised after putting it back ({m['view']['state']})"
        return rec
    # (4) aerox until the pin axis (= rotation axis) is on the beam centre
    prev = None
    for it in range(3):
        d_px = beam_cx - float(m["pin_col"])
        rec["steps"].append({"pin_col_px": float(m["pin_col"]), "axis_minus_beam_um": -d_px * pu})
        if abs(d_px) <= tol_px:
            rec["ok"] = True
            break
        if prev is not None and abs(d_px) > 0.7 * prev:
            rec["reason"] = "the pin axis did not move onto the beam centre after the aerox move (sign or backlash problem)"
            return rec
        if not cfg.BASE_COL_PER_BASE:
            rec["reason"] = "profile has no base_col_per_base: cannot convert the shift into an aerox move"
            return rec
        run.move("base", (d_px * pu * 1e-3) / cfg.BASE_COL_PER_BASE, "put the rotation axis (= pin axis) on the beam centre")
        prev = abs(d_px)
        m = run.measure(0.0, "0")
        if m["pin_col"] is None:
            rec["reason"] = f"the pin was lost after the aerox move ({m['view']['state']})"
            return rec
    else:
        d_px = beam_cx - float(m["pin_col"])
        rec["steps"].append({"pin_col_px": float(m["pin_col"]), "axis_minus_beam_um": -d_px * pu})
        rec["ok"] = abs(d_px) <= tol_px
        rec["reason"] = None if rec["ok"] else "axis not within tolerance of the beam centre after 3 aerox moves"
    rec["axis_minus_beam_um"] = rec["steps"][-1]["axis_minus_beam_um"]
    # (5) the pin must now stay on the beam centre over the whole rotation
    if rec["ok"]:
        v = {}
        for w in (-cfg.MAX_ROT_DEG, cfg.MAX_ROT_DEG):
            mv = run.measure(w, f"{w:+.0f}")
            v[f"{w:+.0f}"] = None if mv["pin_col"] is None else (mv["pin_col"] - beam_cx) * pu
        rec["verify_um_from_beam"] = v
    return rec


def _finish(run, out):
    if not out["stopped"] and not out.get("error"):
        try:                                            # leave the stage at omega = 0 (the pin facing the camera as at the start), not at the last probe angle
            run.goto_omega(0.0)
        except Exception:
            pass
    last = out["passes"][-1] if out["passes"] else None
    out["frames"], out["moves"] = run.frames, run.moves
    try:
        out["positions"] = {r: run.pos(r) for r in ("omega", "x", "z", "base")}
    except Exception:
        out["positions"] = None
    if last and last.get("a_um") is not None:
        out["final"] = {"a_um": last["a_um"], "b_um": last["b_um"], "c_px": last["c_px"], "window_cx_px": last["window_cx_px"],
                        "axis_minus_window_um": (last["c_px"] - last["window_cx_px"]) * run.pixel_um, "axis_minus_beam_um": (out.get("beam_centering") or {}).get("axis_minus_beam_um"), "reach_minus_deg": last["reach_minus_deg"], "reach_plus_deg": last["reach_plus_deg"]}
    out["summary"] = _summary(out)
    run.emit("done", ok=out["ok"], converged=out["converged"], stopped=out["stopped"], reason=out["reason"], summary=out["summary"])
    return out


def _summary(o):
    f = o.get("final")
    if o["converged"]:
        return (f"CONVERGED after {len(o['passes'])} pass(es), {o['frames']} frames: pin on the rotation axis within {o['tol_um']:g} um over -{f['reach_minus_deg']:g}..+{f['reach_plus_deg']:g} deg "
                f"(a = {f['a_um']:+.2f}, b = {f['b_um']:+.2f} um)" + (f", axis {f['axis_minus_beam_um']:+.2f} um from the beam centre." if f.get("axis_minus_beam_um") is not None else "."))
    return (o["reason"] or "not converged") + (f" Last pass: a = {f['a_um']:+.1f}, b = {f['b_um']:+.1f} um, reach -{f['reach_minus_deg']:g}/+{f['reach_plus_deg']:g} deg." if f else "")
