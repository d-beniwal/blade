"""HTTP helpers for the virtual-beamline page (/vbl) of `blade gui`. Simulation, except the pin-alignment job (REAL mode runs it on the real stage): these functions read and change the shared virtual-beamline session
(runs/vbl/default.json) and never touch hardware. Kept apart from gui.py (which is otherwise read-only)."""
import threading
from . import registry
from .vbl import store, imaging
from . import procedures as P
from .vbl.world import control_specs, CAMERAS
from .physics import core as pcore

_LOCK = threading.RLock()


# ---------------------------------------------------------------------------------------------------------------------------------- pin -> rotation-axis alignment (live)
# The routine (procedures/pin_axis_align.py) runs in a background thread on the SHARED simulator session and takes the lock for ONE instrument call at a time (not for the whole run), so
# the page keeps refreshing its live frame / controls while the pin rotates and gets corrected. Every step the routine reports lands in the job's event list that the page polls.
def _locked_sim(session):
    from .instrument.sim import SimInstrument

    class LockedSim(SimInstrument):
        pass

    def wrap(name):
        base = getattr(SimInstrument, name)

        def f(self, *a, **k):
            with _LOCK:
                return base(self, *a, **k)
        f.__name__ = name
        return f
    for n in ("ctl", "set", "frame", "snapshot", "wait", "ic_kHz", "mu_t"):
        setattr(LockedSim, n, wrap(n))
    return LockedSim.session(session)


from . import beamline as _beamline
_JOB = {"id": 0, "running": False, "events": [], "result": None, "stop": False, "args": None, "started": None}
_JOB_LOCK = threading.Lock()
_beamline.busy_check("the pin alignment", lambda: "a pin-alignment job is running (stop it first)" if _JOB["running"] else "")


def _on_beamline_switch():
    """The shared simulator session lives in the active beamline's runs folder; a finished job's events belong to the previous beamline."""
    with _JOB_LOCK:
        _JOB.update(events=[], result=None, args=None)


_beamline.on_switch(_on_beamline_switch)


def pin_align_start(body, session=store.DEFAULT):
    """Start the pin-to-rotation-axis alignment on the simulator in a background thread. body: camera, tol_um (2), apply (true), centre_axis (true: after a, b < tol park the pin out of view, measure the beam, put it back, move aerox so the axis is on the beam), pace_s (0.6: seconds to hold after every
    motion so the live picture can be followed). One job at a time."""
    import time
    from .procedures import pin_axis_align as PA
    with _JOB_LOCK:
        if _JOB["running"]:
            return {"started": False, "reason": "a pin alignment is already running", "id": _JOB["id"]}
        from . import mode as bmode
        real = bmode.is_real()
        if real:
            bmode.real_instrument()                          # raises ModeError if REAL is not active / not armed
        else:
            with _LOCK:
                store.require(session)
        args = {"cam": body.get("camera") or "gh1", "tol_um": float(body.get("tol_um", 2.0)), "apply": bool(body.get("apply", True)), "centre_axis": bool(body.get("centre_axis", True)),
                "pace_s": float(body.get("pace_s", 0.0 if real else 0.6))}
        _JOB.update(real=real, id=_JOB["id"] + 1, running=True, events=[], result=None, stop=False, args=args, started=time.time())
        jid = _JOB["id"]

    def run():
        try:
            prog = lambda e: _JOB["events"].append(e) if _JOB["id"] == jid else None
            stop = lambda: _JOB["stop"] or _JOB["id"] != jid
            if real:                                         # the REAL stage: same single-plan guard + checkpoints as the registry tool; images and readbacks come from the real devices
                from .procedures.tools import _real_checkpointed
                inst = bmode.real_instrument()
                run_ = lambda: PA.align_pin_axis(inst, progress=prog, should_stop=stop, **args)
                with inst.plan("vbl_align_pin_axis"):
                    res = _real_checkpointed(inst, "vbl_align_pin_axis", {"camera": args["cam"], "apply": args["apply"]}, run_, "pin-to-axis alignment") if args["apply"] else run_()
            else:
                inst = _locked_sim(session)
                res = PA.align_pin_axis(inst, progress=prog, should_stop=stop, **args)
        except Exception as e:                              # e.g. no session; the page shows the reason
            res = {"ok": False, "converged": False, "stopped": False, "reason": f"{type(e).__name__}: {e}", "passes": [], "summary": f"{type(e).__name__}: {e}"}
        with _JOB_LOCK:
            if _JOB["id"] == jid:
                _JOB["result"], _JOB["running"] = res, False
    threading.Thread(target=run, daemon=True, name="pin-align").start()
    return {"started": True, "id": jid, "args": args}


def pin_align_status(since=0):
    """Poll: events after index `since` (start/move/measure/pass/done dicts), running flag, and the final result once done."""
    with _JOB_LOCK:
        ev = list(_JOB["events"])
        return {"id": _JOB["id"], "running": _JOB["running"], "args": _JOB["args"], "n": len(ev), "events": ev[since:], "result": _JOB["result"], "stopping": bool(_JOB["stop"] and _JOB["running"])}


def pin_align_stop():
    with _JOB_LOCK:
        if _JOB["running"]:
            _JOB["stop"] = True
        return {"stopping": bool(_JOB["running"])}


def area_detectors(twin=None):
    """Area detectors the twin knows (beamline.json detector_iocs) that are NOT simulated tomo cameras: listed in the page's camera dropdown but not selectable - the simulator
    has no geometry, pixel size or beam model for them and none is guessed."""
    import json
    from . import paths, beamline
    twin = twin or beamline.twin()
    try:
        twin = json.load(open(paths.TWINS_DIR / twin / "beamline.json"))
    except Exception:
        return []
    out, seen = [], set(CAMERAS)
    for it in twin.get("detector_iocs", {}).get("items", []):
        cam = it.get("camera")
        if not cam or cam in seen or it.get("label") == "Tomo":
            continue
        seen.add(cam)
        out.append({"id": cam, "label": it.get("label") or cam, "prefix": it.get("prefix"), "element": it.get("element"), "note": it.get("note")})
    return out


def state_payload(session=store.DEFAULT, reveal=False):
    with _LOCK:
        w = store.load(session)
        if w is None:
            return {"session": None, "scenarios": ["startup", "camera_in_beam", "ready_for_pin", "aligned"], "cameras": CAMERAS}
        snap = w.snapshot()
        specs = {k: {"lo": v[0], "hi": v[1], "unit": v[2], "doc": v[3]} for k, v in control_specs().items()}
        cams = {c: {"hutch": w.sim["cameras"][c]["hutch"], "stage": w.sim["cameras"][c]["stage"], "pixel_um": w.cams[c]["pixel_um"], "rows": w.sim["cameras"][c]["rows"],
                    "cols": w.sim["cameras"][c]["cols"], "z_m": w.z[w.sim["cameras"][c]["z_key"]]} for c in CAMERAS}
        out = {"session": session, "scenario": w.s["scenario"], "seed": w.s["seed"], "snapshot": snap, "specs": specs, "cameras": cams, "area_detectors": area_detectors(w.twin), "log": w.s["log"][-12:],
               "z_m": w.z, "foils": w.sim["foils"]["elements"] + ["out"],
               "edges_keV": {el: round(float(pcore.edge_keV(el)), 4) for el in w.sim["foils"]["elements"]}, "scenarios": ["startup", "camera_in_beam", "ready_for_pin", "aligned"]}
        if reveal:
            out["truth"] = w.truth_report()
        return out


_REAL_LOCK = threading.Lock()                               # one PVA GET at a time on the shared channel


def real_image(camera, bin_=2):
    """REAL BEAMLINE mode: the latest frame of the real camera's PVA stream (ONE read-only GET, no waiting for new frames, camera settings untouched), block-mean binned.
    Returns (float image, pixel_um of an UNBINNED pixel, raw dtype)."""
    import numpy as np
    from . import mode
    inst = mode.real_instrument()
    if camera not in inst.cams:
        raise ValueError(f"camera '{camera}' is not a camera of the real beamline profile ({sorted(inst.cams)})")
    with _REAL_LOCK:
        _uid, raw = inst._grab(camera)
    raw = np.asarray(raw)
    img = raw.astype(np.float64)
    if img.ndim == 3:                                            # colour / multi-plane stream: show the mean of the planes
        img = img.mean(axis=-1 if img.shape[-1] <= 4 else 0)
    b = max(1, int(bin_))
    if b > 1:
        H, W = (img.shape[0] // b) * b, (img.shape[1] // b) * b
        img = img[:H, :W].reshape(H // b, b, W // b, b).mean((1, 3))
    return img, float(inst.cams[camera].get("pixel_um") or 0.0), raw.dtype


def _is_real():
    from . import mode
    return mode.is_real()


def frame_png(camera, bin_=2, exposure=None, auto=True, session=store.DEFAULT):
    if _is_real():
        import numpy as np
        img, _pix, dt = real_image(camera, bin_)
        if auto:
            u8 = imaging.to_u8(img)
        else:                                                   # fixed window: the full range of the camera's data type
            hi = float(np.iinfo(dt).max) if np.issubdtype(dt, np.integer) else max(float(img.max()), 1.0)
            u8 = imaging.to_u8(img, lo=0.0, hi=hi)
        return imaging.png_gray8(u8)
    with _LOCK:
        w = store.require(session)
        img = imaging.render(w, camera, exposure=exposure, bin_=bin_)
        cc = w.sim["cameras"][camera]
        if auto:
            u8 = imaging.to_u8(img)
        else:
            exp = w.ctl(f"{camera}.exposure") if exposure is None else exposure
            u8 = imaging.to_u8(img, lo=cc["bg"], hi=cc["bg"] + 1.2 * cc["full"] * exp / 0.1)
        return imaging.png_gray8(u8)


def _analysis_image(body, session):
    """(float image, pixel_um of an UNBINNED pixel, bin) for projections / profile: the real camera in REAL mode, else the simulator."""
    import numpy as np
    cam = body.get("camera", "gh1")
    b = int(body.get("bin", 2))
    if _is_real():
        from . import mode
        img, _p, _dt = real_image(cam, b)
        return img, float(mode.real_instrument().cams[cam].get("pixel_um") or 0.0), b, cam
    with _LOCK:
        w = store.require(session)
        img = imaging.render(w, cam, bin_=b).astype(np.float64)
        store.save(w, session)
        return img, w.cams[cam]["pixel_um"], b, cam


def apply_set(body, session=store.DEFAULT):
    with _LOCK:
        w = store.require(session)
        rb = w.set(body["name"], body["value"])
        store.save(w, session)
        return {"name": body["name"], "readback": rb}


def reset(body, session=store.DEFAULT):
    pin_align_stop()                                       # a running alignment must not keep driving a session that is being replaced
    with _LOCK:
        store.reset(int(body.get("seed", 0)), body.get("scenario", "startup"), session)
        return {"ok": True}


def run_tool(body):
    """Run a registered vbl_* tool by name with JSON args (the GUI's operator-action buttons)."""
    name = body.get("name", "")
    if not name.startswith("vbl_"):
        raise ValueError("only vbl_* tools can be run from the page")
    with _LOCK:
        return registry.invoke(name, **(body.get("args") or {}))


# ---------------------------------------------------------------------------------------------------------------------------------- line profile + fits
def _gauss(x, a, m, s, c):
    import numpy as np
    return a * np.exp(-0.5 * ((x - m) / s) ** 2) + c


def _scurve(x, a, m, s, c):
    from scipy.special import erf
    return c + a * 0.5 * (1.0 + erf((x - m) / (s * 2 ** 0.5)))


# slit kinds of the tomo-view profile (blade.analysis.fitting, ported from areaDetector ADViewers' LiveFitter slit fit). 'bowed' = plateau curved by k1,k2 (real
# gh1 slit windows have a hot core; the flat/tilted LiveFitter model then gives an edge sigma ~14x too wide), 'flat' = LiveFitter's straight tilt.
SLIT_KINDS = {"slit_pos": "slit_positive_bowed", "slit_neg": "slit_negative_bowed", "slit_pos_flat": "slit_positive", "slit_neg_flat": "slit_negative"}


def _fit_slit(x, y, kind):
    """Slit fit through blade.analysis, returned in the same shape as the legacy gauss/scurve fits plus derived slit values (edges, aperture, edge width)."""
    import numpy as np
    from .analysis import fitting as F
    r = F.fit(x, y, SLIT_KINDS[kind])
    if not r.get("ok"):
        return {"error": r.get("error", "slit fit failed")}
    d = r["derived"]
    return {"kind": kind, "model": r["model"], "params": r["params"], "errors": r["errors"], "r2": r["r2"], "rms": r["rms"], "curve": r["curve"], "derived": d,
            "formula": r["formula"], "aperture": d["aperture"], "edges": [d["left_edge"], d["right_edge"]], "width_10_90": d["edge_width_10_90"], "edge_fwhm": d["edge_fwhm"]}


def _bic(f, n):
    import numpy as np
    return n * np.log(max(f["rms"], 1e-12) ** 2) + len(f["params"]) * np.log(n)


def fit_profile(x, y, kind):
    """Fit a 1-D profile. kind: 'gauss' (peak: a*exp(-(x-m)^2/2s^2)+c), 'scurve' (step/edge: c + a*(1+erf((x-m)/(s*sqrt2)))/2; a<0 = falling edge),
    'slit_pos' / 'slit_neg' (bright window / dark blocker = erf pair with a bowed plateau; params offset, centre, width, height, sigma, k1, k2; also
    'slit_pos_flat' / 'slit_neg_flat' = LiveFitter's straight-tilt version), or 'auto' (best of all of them by BIC). Returns {kind, params{...}, errors,
    curve[], r2} (slit kinds also edges, aperture, width_10_90) or {error}."""
    import numpy as np
    from scipy.optimize import curve_fit
    from scipy.ndimage import uniform_filter1d
    x, y = np.asarray(x, float), np.asarray(y, float)
    if len(x) < 8:
        return {"error": "too few points"}
    if kind in SLIT_KINDS:
        return _fit_slit(x, y, kind)
    if kind == "auto":
        fits = [f for f in (fit_profile(x, y, "gauss"), fit_profile(x, y, "scurve"), fit_profile(x, y, "slit_pos"), fit_profile(x, y, "slit_neg")) if "error" not in f]
        return min(fits, key=lambda f: _bic(f, len(x))) if fits else {"error": "no fit converged"}
    ys = uniform_filter1d(y, max(3, len(y) // 40), mode="nearest")
    span = float(x[-1] - x[0])
    n = max(3, len(y) // 10)
    try:
        if kind == "gauss":
            i = int(np.argmax(ys)); c0 = float(np.percentile(y, 5)); a0 = float(ys[i] - c0)
            half = c0 + a0 / 2
            above = np.nonzero(ys > half)[0]
            s0 = max((x[above[-1]] - x[above[0]]) / 2.355, span / 200) if len(above) > 1 else span / 10
            p, cov = curve_fit(_gauss, x, y, p0=[a0, x[i], s0, c0], maxfev=8000)
            f = _gauss
            names = ["amplitude", "centre", "sigma", "offset"]
        elif kind == "scurve":
            lo, hi = float(np.mean(ys[:n])), float(np.mean(ys[-n:]))
            g = np.abs(np.gradient(ys, x))
            i = int(np.argmax(g))
            p, cov = curve_fit(_scurve, x, y, p0=[hi - lo, x[i], span / 40, lo], maxfev=8000)
            f = _scurve
            names = ["step", "centre", "sigma", "base"]
        else:
            return {"error": "unknown fit kind " + str(kind)}
    except Exception as e:
        return {"error": f"{kind} fit failed: {e}"}
    p = list(map(float, p)); p[2] = abs(p[2])
    err = [float(v) for v in np.sqrt(np.abs(np.diag(cov)))] if np.all(np.isfinite(cov)) else [None] * 4
    fit = f(x, *p)
    ss_res, ss_tot = float(np.sum((y - fit) ** 2)), float(np.sum((y - y.mean()) ** 2)) or 1.0
    out = {"kind": kind, "params": dict(zip(names, p)), "errors": dict(zip(names, err)), "r2": 1 - ss_res / ss_tot, "rms": float(np.sqrt(ss_res / len(y))),
           "fwhm": 2.3548 * p[2], "width_10_90": 2.563 * p[2], "curve": [float(v) for v in fit]}
    return out


def projections(body, session=store.DEFAULT):
    """Row/column intensity sums of the camera image, and optionally of a box. body: camera, bin, optional x0,y0,x1,y1 (box corners as fractions 0..1 of the
    image width/height). Returns cols (sum over rows for every column, length = image width), rows (sum over columns for every row), and, if a box is given,
    box = {c0,c1,r0,r1 (pixel indices, end exclusive), cols (per column inside the box, summed over the box rows), rows (per row, summed over the box columns), total}.
    Sums are of the real rendered counts (not the 8-bit display)."""
    import numpy as np
    img, pix_um, b, cam = _analysis_image(body, session)
    H, W = img.shape
    out = {"camera": cam, "bin": b, "cols_n": W, "rows_n": H, "pixel_um": pix_um, "cols": img.sum(axis=0).tolist(), "rows": img.sum(axis=1).tolist()}
    if all(k in body for k in ("x0", "y0", "x1", "y1")):
        xa, xb = sorted((float(body["x0"]), float(body["x1"])))
        ya, yb = sorted((float(body["y0"]), float(body["y1"])))
        c0 = min(W - 1, max(0, int(np.floor(xa * W)))); c1 = min(W, max(c0 + 1, int(np.ceil(xb * W))))
        r0 = min(H - 1, max(0, int(np.floor(ya * H)))); r1 = min(H, max(r0 + 1, int(np.ceil(yb * H))))
        sub = img[r0:r1, c0:c1]
        out["box"] = {"c0": c0, "c1": c1, "r0": r0, "r1": r1, "cols": sub.sum(axis=0).tolist(), "rows": sub.sum(axis=1).tolist(), "total": float(sub.sum()),
                      "size_um": [float((c1 - c0) * b * pix_um), float((r1 - r0) * b * pix_um)]}
    if body.get("fit") in ("gauss", "auto"):
        def _fit(vals, i0):
            import numpy as np
            v = np.asarray(vals, float); x = i0 + 0.5 + np.arange(len(v))            # x in binned-pixel units (pixel centres)
            f = fit_profile(x, v, "gauss")
            tot = float(v.sum()); cen = float((x * v).sum() / tot) if tot > 0 else None   # centroid of the (background-subtracted) profile
            vb = np.clip(v - np.percentile(v, 5), 0, None); tb = float(vb.sum()); cen_b = float((x * vb).sum() / tb) if tb > 0 else None
            if "error" in f:
                return {"error": f["error"], "centroid_px": None if cen_b is None else cen_b * b}
            q = f["params"]
            return {"centre_px": q["centre"] * b, "centre_err_px": (f["errors"]["centre"] or 0) * b, "fwhm_px": f["fwhm"] * b, "fwhm_um": f["fwhm"] * b * pix_um,
                    "r2": f["r2"], "curve": f["curve"], "centroid_px": cen_b * b if cen_b is not None else None, "centre_x": q["centre"]}
        out["fit"] = {"cols": _fit(out["cols"], 0), "rows": _fit(out["rows"], 0)}
        if "box" in out:
            bx = out["box"]
            out["box"]["fit"] = {"cols": _fit(bx["cols"], bx["c0"]), "rows": _fit(bx["rows"], bx["r0"])}
    return out


def profile(body, session=store.DEFAULT):
    """Profile of the drawn box on the camera image, with an optional fit. body: camera, bin, x0,y0,x1,y1 (box corners as fractions 0..1 of the image width/height),
    direction ('h' = along x, mean over the box rows; 'v' = along y, mean over the box columns; the ImageJ rectangle-profile semantics), fit ('none'|'gauss'|'scurve'|
    'slit_pos'|'slit_neg'|'slit_pos_flat'|'slit_neg_flat'|'auto'). Renders a fresh frame at that bin (real counts, not the 8-bit display). dist_um is the absolute
    position along the frame (um from its left/top edge), so fitted centres/edges are in detector coordinates. A fit also carries marks_frac: where its centre/edges
    lie on the image (fractions), for the overlay."""
    import numpy as np
    from .analysis import profile as IP
    img, pix_um, b, cam = _analysis_image(body, session)
    H, W = img.shape
    d = "v" if body.get("direction", "h") == "v" else "h"
    xa, xb = sorted((float(body["x0"]), float(body["x1"])))
    ya, yb = sorted((float(body["y0"]), float(body["y1"])))
    um_per = pix_um * b
    pr = IP.rect_profile(img, xa * W, ya * H, xb * W, yb * H, "vertical" if d == "v" else "horizontal", um_per, absolute=True)
    roi = pr["roi"]
    dist = np.asarray(pr["x"], float) + 0.5 * um_per                              # pixel centres
    y = np.asarray(pr["y"], float)
    n_along = H if d == "v" else W
    out = {"camera": cam, "bin": b, "direction": d, "n": int(len(y)), "pixel_um": pix_um, "frame_um": n_along * um_per, "dist_um": [float(v) for v in dist],
           "counts": [float(v) for v in y], "box_px": [roi["x0"] * b, roi["y0"] * b, roi["x1"] * b, roi["y1"] * b],
           "box_um": [float((roi["x1"] - roi["x0"]) * um_per), float((roi["y1"] - roi["y0"]) * um_per)],
           "box_frac": [roi["x0"] / W, roi["y0"] / H, roi["x1"] / W, roi["y1"] / H], "rows_averaged": int(roi["y1"] - roi["y0"]) if d == "h" else int(roi["x1"] - roi["x0"])}
    kind = body.get("fit", "none")
    if kind and kind != "none":
        f = fit_profile(dist, y, kind)
        if "error" not in f:
            bx = out["box_frac"]
            cx, cy = 0.5 * (bx[0] + bx[2]), 0.5 * (bx[1] + bx[3])
            at = (lambda pos: [pos / (n_along * um_per), cy]) if d == "h" else (lambda pos: [cx, pos / (n_along * um_per)])
            f["centre_frac"] = at(f["params"]["centre"])
            f["centre_px"] = [f["centre_frac"][0] * W * b, f["centre_frac"][1] * H * b]
            if f.get("edges"):
                f["edges_frac"] = [at(e) for e in f["edges"]]
        out["fit"] = f
    return out
