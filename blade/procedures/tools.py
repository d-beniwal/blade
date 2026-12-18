"""Procedure tools for the MCP server: the virtual-beamline tools (vbl_*) and the rotation-axis alignment tools (align_*). Both act on the SIMULATOR only.
Virtual-beamline tools for the MCP server (SIMULATION ONLY - nothing here can reach hardware). They let an agent drive the 1-ID twin 'as if at the
beamline': set any control, read ion chambers / mu_t, take tomo-camera frames, run the operator scans, and run the whole start-of-beamtime sequence.
State lives in the shared session (runs/vbl/default.json) that the GUI page /vbl shows live. Read playbooks/virtual_beamline.md first (also the MCP
resource blade://playbook/vbl). Hidden truth is never returned except by vbl_readiness (scoring)."""
import numpy as np
from .. import paths
from ..paths import ROOT
from ..registry import tool, playbook
from ..vbl import store, imaging
from ..vbl.world import control_specs, CAMERAS
from .. import procedures as P
from . import pin_find as PF
from . import pin_fit as PFIT
from . import pin_alignment as C
from . import pin_axis_align as PAA

playbook("vbl", ROOT / "playbooks" / "virtual_beamline.md")


def _w(session):
    from .. import mode
    if mode.is_real():
        raise mode.ModeError("this tool needs the simulator (it reads the virtual beamline's session/truth); it is not available in REAL BEAMLINE mode. "
                             "Tools that work on the real beamline: " + ", ".join(sorted(REAL_TOOLS)))
    return store.require(session)


def _done(w, session, res=None):
    from ..instrument.base import Instrument
    if not isinstance(w, Instrument) or w.name != "epics":        # the real instrument has no session file to save
        store.save(w, session)
    return res


# Tools that run on whichever instrument the mode selects: the simulator's session in SIMULATION, the armed real instrument in REAL BEAMLINE mode.
REAL_TOOLS = ("vbl_find_pin", "vbl_pin_geometry", "vbl_centre_pin", "vbl_align_pin_axis", "vbl_set", "vbl_set_many", "vbl_status", "vbl_scan", "vbl_read_ics", "vbl_get_frame", "vbl_list_controls")


def _real_checkpointed(w, tool_name, args, fn, label=None):
    """Run fn() on the instrument; on the REAL instrument take a checkpoint of the commandable devices before and after (blade/checkpoints.py) and add their ids to a dict result."""
    from ..instrument.base import Instrument
    if not (isinstance(w, Instrument) and w.name == "epics"):
        return fn()
    from .. import checkpoints
    with checkpoints.around(w, tool_name, args, label) as cp:
        res = fn()
    if isinstance(res, dict):
        res = {**res, "checkpoints": {"before": cp["before"], "after": cp["after"], "scan": cp["scan"]}}
    return res


def _inst(session):
    """The instrument of the active mode: simulator world (session) or the armed real instrument."""
    from .. import mode
    return mode.real_instrument() if mode.is_real() else store.require(session)


@tool("vbl", needs_run=False)
def vbl_reset(seed: int = 0, scenario: str = "startup", session: str = "default") -> dict:
    """Start a fresh virtual-beamline session. scenario: 'startup' (everything misaligned: gap, Th2, energy, steering, slits, camera, focus all off; pin lifted out of
    the beam), 'camera_in_beam' (beam on the gh1 camera, flux not yet optimised), 'ready_for_pin' (beam + flux good, pin in view: ready for `blade align`), 'aligned'.
    The seed fixes the hidden truth (and the textures) so a session is reproducible."""
    w = store.reset(seed, scenario, session)
    return {"ok": True, "session": session, "scenario": scenario, "seed": seed, "controls": len(w.s["ctl"]), "cameras": CAMERAS}


@tool("vbl", needs_run=False)
def vbl_status(session: str = "default") -> dict:
    """Operator panel: every control value, HEM readouts (Th1, Z2), all ion-chamber rates (kHz), mu_t (if a foil is in) and the virtual time."""
    w = _inst(session)
    return w.snapshot()


@tool("vbl", needs_run=False)
def vbl_list_controls(prefix: str = "") -> dict:
    """List settable controls with limits, units and a description (optionally only names starting with `prefix`, e.g. 'slitEus', 'und', 'hem', 'tomoE', 'samE')."""
    from .. import mode
    sp = control_specs()
    real = mode.real_instrument().writable_controls if mode.is_real() else None
    return {k: {"lo": v[0], "hi": v[1], "unit": v[2], "doc": v[3], **({"real_commandable": k in real} if real is not None else {})} for k, v in sp.items() if k.startswith(prefix)}


@tool("vbl", needs_run=False, moves=True)
def vbl_set(control: str, value: float | str, session: str = "default") -> dict:
    """Move one control. SIMULATION mode (default): the simulator. REAL BEAMLINE mode: the real motor (the station's samE.ry/x/y/z/aerox plus every mapped motor control - tomo stages, lenses, samE.rx/rz - and only if ticked on the Devices page; checked and split into small steps, see vbl_list_controls real_commandable). Returns the readback. Refused outside the limits. Undulator gap has hysteresis (open to ~9.5 mm first, approach from large gap);
    slit sizes/centres have 1 um resolution; the virtual clock advances (mono thermal state relaxes)."""
    w = _inst(session)
    rb = w.set(control, value)
    return _done(w, session, {"control": control, "readback": rb, "mode": "real" if w.name == "epics" else "simulation", **({"time_s": w.s["t_s"]} if hasattr(w, "s") else {})})


@tool("vbl", needs_run=False, moves=True)
def vbl_set_many(values: dict, session: str = "default") -> dict:
    """Set several controls at once: {name: value, ...}."""
    w = _inst(session)
    out = {k: w.set(k, v) for k, v in values.items()}
    return _done(w, session, {"readback": out})


@tool("vbl", needs_run=False)
def vbl_read_ics(session: str = "default") -> dict:
    """Ion-chamber rates in kHz (dark floor ~1 kHz, scaler clips at 1000) and mu_t of the calibration foil if it is in. REAL BEAMLINE mode: reads the real scalers (raw rate, preamp gain not removed; no mu_t)."""
    from .. import mode
    if mode.is_real():
        w = mode.real_instrument()
        out = {}
        for ic in w.ics:
            try:
                out[ic] = round(w.ic_kHz(ic), 3)
            except (ConnectionError, ValueError, KeyError):         # one dead channel must not hide the others
                out[ic] = None
        return {"ic_kHz": out, "mu_t": None, "mode": "real", "note": "raw scaler rates (None = not readable); mu_t needs the foil edge and is simulator-only"}
    w = _w(session)
    return _done(w, session, {"ic_kHz": {ic: round(w.ic_kHz(ic), 3) for ic in w.sim["ic"]["ids"]}, "mu_t": w.mu_t(), "time_s": w.s["t_s"]})


@tool("vbl", needs_run=False)
def vbl_get_frame(camera: str = "gh1", exposure: float | None = None, bin: int = 1, save: bool = True, session: str = "default") -> dict:
    """Acquire a tomo-camera frame (gh1, pg1 [hutch E], pg5 [C], retiga2 [B]) and analyse it: beam present, footprint box, hotspot, edge widths (10-90 %, px), saturation.
    Saves a PNG (auto-scaled) under runs/vbl/frames/ and returns its path; the GUI /vbl shows the live view too. Use bin=2/4 for a faster, coarser frame.
    REAL BEAMLINE mode: one frame of the real camera stream (exposure is not touched)."""
    from .. import mode
    if mode.is_real():
        w = mode.real_instrument()
        img = w.frame(camera, exposure=exposure, bin_=bin)
        p_um = w.cams[camera]["pixel_um"] * bin
        out = {"camera": camera, "shape": list(img.shape), "pixel_um": p_um, "analysis": P.analyze_frame(img, p_um), "mode": "real"}
        if save:
            import time as _t
            d = paths.runs_dir() / "vbl" / "frames"
            d.mkdir(parents=True, exist_ok=True)
            f = d / f"real_{camera}_{int(_t.time())}.png"
            f.write_bytes(imaging.png_gray8(imaging.to_u8(img)))
            out["png"] = str(f)
        return out
    w = _w(session)
    img = imaging.render(w, camera, exposure=exposure, bin_=bin)
    p_um = w.cams[camera]["pixel_um"] * bin
    out = {"camera": camera, "shape": list(img.shape), "pixel_um": p_um, "analysis": P.analyze_frame(img, p_um)}
    if save:
        d = paths.runs_dir() / "vbl" / "frames"
        d.mkdir(parents=True, exist_ok=True)
        f = d / f"{camera}_{int(w.s['t_s'])}_{w.s['n_acq']}.png"
        f.write_bytes(imaging.png_gray8(imaging.to_u8(img)))
        out["png"] = str(f)
    return _done(w, session, out)


@tool("vbl", needs_run=False)
def vbl_describe_view(camera: str = "gh1", session: str = "default") -> dict:
    """Twin introspection (not a measurement): which aperture defines each side of the footprint on this camera, its edge blur in pixels and the beam size/position;
    explains why an edge is sharp (a slit near the camera) or blurry (a slit far upstream, e.g. the WB slits)."""
    w = _w(session)
    _, info = imaging.render(w, camera, bin_=4, return_info=True)
    return {k: info[k] for k in info if k in ("camera", "state", "h", "v", "edges_h", "edges_v", "blur_sigma_px", "focus_error_mm")}


@tool("vbl", needs_run=False, moves=True)
def vbl_scan(control: str, start: float, stop: float, n: int = 21, detector: str = "icB1", dwell_s: float = 1.0, session: str = "default") -> dict:
    """Generic 1-D scan: step `control` from start to stop in n points and read `detector` = an IC name (icB1, ...), 'mu_t', or 'cam_sum:<camera>' (summed counts, binned).
    Returns the curve and a Gaussian-fit peak; the control is left at the END value (use vbl_set to move it to the peak, e.g. approach a gap from the open side).
    REAL BEAMLINE mode: the scan drives the REAL motor and reads the REAL scalers / camera. It is vetted BEFORE the first move (the device must be ticked on the Devices page, mapped,
    in its soft limits, units right) and refused as a whole otherwise; only mapped motor-record controls can be scanned (see get_mode / vbl_status), not und.gap, hem.*, slits,
    foils or shutters. `dwell_s` (real mode only) waits after each move so the scaler completes a fresh count; mu_t is simulator-only. Result has `before` (readback before the scan) and `checkpoints` {before, after}: the device state is saved before and after (blade/checkpoints.py), restore with checkpoint_restore."""
    from .. import mode
    if mode.is_real():
        w = mode.real_instrument()
        if detector == "mu_t":
            raise mode.ModeError("detector 'mu_t' is simulator-only; use an ion chamber (icB1, ...) or cam_sum:<camera> on the real beamline")
        if detector.startswith("cam_sum:"):
            if detector.split(":")[1] not in w.cams:
                raise ValueError(f"unknown camera in detector {detector!r}")
        elif detector not in w.ics:
            raise ValueError(f"unknown detector {detector!r}: use one of {sorted(w.ics)} or cam_sum:<camera>")
        if not (2 <= int(n) <= 500):
            raise ValueError("n must be between 2 and 500 on the real beamline")
        xs = np.linspace(start, stop, int(n))
        plan = w.plan_scan(control, xs)              # every point vetted, nothing has moved yet
        dwell = float(dwell_s)
        if not detector.startswith("cam_sum:"):      # a count that was already running when the stage stopped is contaminated: wait for a full fresh one (>= 2 count times, read from the scaler)
            try:
                dwell = max(dwell, 2.2 * w.read_float(w.ics[detector].time_pv))
            except Exception:
                pass
        before = w.ctl(control)
        ys = []
        from .. import checkpoints
        with checkpoints.around(w, "vbl_scan", {"control": control, "start": start, "stop": stop, "n": int(n), "detector": detector}, f"scan of {control}") as cp:
            for x in xs:
                w.set(control, float(x))
                w.wait(dwell)
                ys.append(float(w.frame(detector.split(":")[1], bin_=4).astype(np.float64).sum()) if detector.startswith("cam_sum:") else w.ic_kHz(detector))
        pk, fwhm = P._fit_peak(xs, ys)
        return {"control": control, "x": xs.tolist(), "y": [round(float(v), 4) for v in ys], "peak": pk, "fwhm": fwhm, "detector": detector, "mode": "real",
                "before": before, "left_at": float(xs[-1]), "dwell_s_used": dwell, "record": plan["record"], "checkpoints": {"before": cp["before"], "after": cp["after"], "scan": cp["scan"]}}
    w = _w(session)
    xs = np.linspace(start, stop, n)
    ys = []
    for x in xs:
        w.set(control, float(x))
        if detector == "mu_t":
            ys.append(w.mu_t())
        elif detector.startswith("cam_sum:"):
            ys.append(float(imaging.render(w, detector.split(":")[1], bin_=4).astype(np.float64).sum()))
        else:
            ys.append(w.ic_kHz(detector))
    pk, fwhm = P._fit_peak(xs, ys)
    return _done(w, session, {"control": control, "x": xs.tolist(), "y": [round(float(v), 4) for v in ys], "peak": pk, "fwhm": fwhm, "detector": detector})


@tool("vbl", needs_run=False)
def vbl_gap_scan(centre: float, half_range: float = 0.2, n: int = 40, ic: str = "icB1", apply: bool = True, session: str = "default") -> dict:
    """undscangap: scan the gap high -> low about `centre` against an IC at the current mono energy and (apply=True) set the fitted peak (approached from the open side)."""
    w = _w(session)
    return _done(w, session, P.gap_scan(w, centre, half_range, n, ic, apply))


@tool("vbl", needs_run=False)
def vbl_nominal_gap(apply: bool = False, session: str = "default") -> dict:
    """Starting gap for the best harmonic at the current HEM energy (from the fitted ~21.9 mm period; accurate to ~0.05 mm: follow with a gap scan). apply=True also sets und.gap to it."""
    w = _w(session)
    return _done(w, session, P.nominal_gap(w, apply=apply))


@tool("vbl", needs_run=False)
def vbl_select_edge(element: str = "Re", session: str = "default") -> dict:
    """Set the HEM energy to the tabulated K-edge energy of this foil element (Re 71.676, Au 80.725, ... keV): the energy to work at before E scan / gap scan."""
    w = _w(session)
    return _done(w, session, P.select_edge(w, element))


@tool("vbl", needs_run=False)
def vbl_th2_scan(half_range: float = 0.004, n: int = 21, ic: str = "icB1", apply: bool = True, session: str = "default") -> dict:
    """Tweak Th2 across +-half_range deg and set the flux maximum (operators tweak by hand in 0.0002 deg steps; re-peak after every gap/energy/slit/steering change)."""
    w = _w(session)
    return _done(w, session, P.th2_scan(w, half_range, n, ic, apply))


@tool("vbl", needs_run=False)
def vbl_edge_scan(element: str = "Re", half_range_keV: float = 0.12, n: int = 49, apply: bool = False, session: str = "default") -> dict:
    """E_scan: foil in, step the HEM energy across the foil K edge, return mu_t(E), the erf fit (dif, b, pos, wid) and the energy where mu_t = b."""
    w = _w(session)
    return _done(w, session, P.edge_scan(w, element, half_range_keV, n, apply))


@tool("vbl", needs_run=False)
def vbl_calibrate_energy(element: str = "Re", session: str = "default") -> dict:
    """Energy calibration as the operators do it: E_scan fit, then the Th1 offset is adjusted until mu_t = b at the HEM readout energy; checked with mu_t."""
    w = _w(session)
    return _done(w, session, P.calibrate_energy(w, element))


@tool("vbl", needs_run=False)
def vbl_find_beam_on_camera(camera: str = "gh1", half_range_mm: float = 3.0, session: str = "default") -> dict:
    """Bring the tomo camera to the beam: raster the stage about x=0 (the logs zero the stage on the hotspot, so the beam is near 0 +-1 mm) until the beam is seen."""
    w = _w(session)
    return _done(w, session, P.find_beam_on_camera(w, camera, half_range_mm))


@tool("vbl", needs_run=False)
def vbl_pin_plan(camera: str = "gh1", session: str = "default") -> dict:
    """READ-ONLY plan to bring the alignment pin into view: expected lit window, ranges to search (priors from the logs: aero X, samE.y), steps, and the frame budget with and
    without the chuck trick. Moves nothing, so it is the form that also applies to the real beamline (where BLADE only proposes)."""
    return PF.plan_pin_search(_w(session), camera)


@tool("vbl", needs_run=False, moves=True)
def vbl_find_pin(camera: str = "gh1", aerox_centre: float | None = None, y_from: float | None = None, y_to: float | None = None, session: str = "default") -> dict:
    """Search for the pin (the simulator, or the real stage in REAL BEAMLINE mode - then it MOVES samE.y / samE.aerox): clear-beam reference, raise samE.y until something shadows the window, scan aero X (the middle of the shadowed interval is the pin axis -
    works for tip, shaft or the ~7 mm wide brass chuck), then lower samE.y by at most the pin protrusion until a narrow tip sits inside the window. Needs the beam on the camera.
    REAL BEAMLINE: the search is built around where the stage was left (the simulator's absolute positions are not valid there): aero X centre = the current aero X unless `aerox_centre` is given,
    samE.y from `y_from` (default 8 mm below the current y) to `y_to` (default 22 mm above it), in small moves. Put the stage so the pin is below the beam and within that window; if the window is
    already shadowed at its bottom the search stops and says so. Checkpoints before/after are returned."""
    w = _inst(session)
    return _done(w, session, _real_checkpointed(w, "vbl_find_pin", {"camera": camera, "aerox_centre": aerox_centre, "y_from": y_from, "y_to": y_to}, lambda: PF.find_pin(w, camera, aerox_centre=aerox_centre, y_from=y_from, y_to=y_to), "pin search"))


@tool("vbl", needs_run=False)
def vbl_pin_geometry(camera: str = "gh1", session: str = "default") -> dict:
    """IMAGE ANALYSIS ONLY, moves nothing (the page's "tomo-pin fit" button, run live): take a full-resolution frame and report the pin geometry the recogniser sees - top corners and
    width, both flanks, cone half-angle, pin axis and tilt, per-row edge points, the lit footprint - as fractions of the frame for an overlay, plus numbers (axis offset from the
    footprint centre in um, tip depth below the footprint top). If no pin is recognised the reason is returned; nothing is guessed."""
    w = _inst(session)
    return _done(w, session, PFIT.analyse_pin(w, camera))


@tool("vbl", needs_run=False, moves=True)
def vbl_centre_pin(camera: str = "gh1", apply: bool = True, session: str = "default") -> dict:
    """MOVE (simulated; real in REAL BEAMLINE mode; not what the page's pin-fit button does - that is `vbl_pin_geometry`): take a full-resolution frame, and IF the pin is recognised move aero X and samE.y
    until its axis is on the lit footprint's centre and its tip 20 % below the footprint top (up to 4 looks). If no pin is recognised, or it is only partly visible with unreliable
    edges, nothing moves and the reason is returned (use `vbl_find_pin` to search). apply=False only reports the moves it would make."""
    w = _inst(session)
    return _done(w, session, _real_checkpointed(w, "vbl_centre_pin", {"camera": camera, "apply": apply}, lambda: PFIT.fit_pin_in_view(w, camera, apply=apply), "pin centring") if apply else PFIT.fit_pin_in_view(w, camera, apply=apply))


@tool("vbl", needs_run=False, moves=True)
def vbl_align_pin_axis(camera: str = "gh1", tol_um: float = 2.0, apply: bool = True, centre_axis: bool = True, max_deg: float = 90.0, session: str = "default") -> dict:
    """MOVES the stage (simulated; in REAL BEAMLINE mode the REAL one) (samE.x, samE.z, omega): put the pin onto the rotation axis. The user's procedure: with the whole pin in view at omega = 0 (no centring move), rotate to the most
    negative omega (below max_deg, never beyond 90) at which the WHOLE pin is still in the field of view and note how far its axis moved there (that is the correction for the angle); the same
    on the positive side; apply the correction (samE.x cancels a, samE.z cancels b of x(w) = c + a cos w + b sin w, fitted over every usable angle); repeat until -90 and +90 both need no
    correction (< tol_um, default 2 um). Needs the pin whole in view at omega = 0 (use vbl_find_pin / vbl_centre_pin first; nothing is guessed). apply=False measures and only proposes.
    centre_axis=True (default) then puts the rotation axis onto the BEAM: the pin is moved out of view sideways, the clean beam footprint measured, the pin put back exactly, and samE.aerox moved until the pin axis is on the beam centre (verified at +-90). The page /vbl (panel "Pin -> rotation axis") runs the same routine live.
    Returns converged, per-pass reach/displacements/a,b (um), moves, frames, final state and a one-line summary."""
    w = _inst(session)
    run = lambda: PAA.align_pin_axis(w, camera, tol_um=tol_um, apply=apply, centre_axis=centre_axis, max_deg=max_deg)
    return _done(w, session, _real_checkpointed(w, "vbl_align_pin_axis", {"camera": camera, "apply": apply}, run, "pin-to-axis alignment") if apply else run())


@tool("vbl", needs_run=False)
def vbl_pin_mount(session: str = "default") -> dict:
    """The 3-D pin + holder model (static): layer heights, tip height above the stage plate, where the chuck's top edge is below the tip, the chuck radius, materials. All dimensions
    are photo estimates (+-20 %), see sim.json stage_E.pin.mount."""
    M = _w(session).pin_mount()
    return {"tip_height_above_plate_mm": M.tip_height_mm, "layers_mm": M.layers_mm, "chuck_top_below_tip_mm": M.part_tip_offset_mm("chuck", "top"), "chuck_radius_mm": M.chuck_radius_mm(),
            "pin_cone_depth_mm": M.cone_depth_mm, "parts": [{"name": q.name, "material": q.material} for q in M.parts], "dimensions_are": "photo estimates, +-20 %, unverified"}


@tool("vbl", needs_run=False)
def vbl_auto_exposure(camera: str = "gh1", target: float = 0.35, session: str = "default") -> dict:
    """Set the camera exposure so the brightest part of the beam reaches `target` of full scale (lengthen it to find a dim beam, shorten it if the core saturates)."""
    w = _w(session)
    return _done(w, session, P.tune_exposure(w, camera, target))


@tool("vbl", needs_run=False)
def vbl_centre_camera(camera: str = "gh1", on: str = "footprint", session: str = "default") -> dict:
    """Move the tomo stage so the beam 'footprint' (or the 'hotspot') is at the middle of the frame."""
    w = _w(session)
    return _done(w, session, P.centre_camera_on_beam(w, camera, on))


@tool("vbl", needs_run=False)
def vbl_steering_check(camera: str = "gh1", session: str = "default") -> dict:
    """Hotspot vs the centre of the WB-slit image on the tomo, and the steering change (urad) that would remove the difference. Moves nothing: apply with
    vbl_set steer.xp/steer.yp (partly; re-measure). The footprint must be fully inside the frame."""
    return P.steering_check(_w(session), camera)


@tool("vbl", needs_run=False)
def vbl_align_slit(slit: str, camera: str = "gh1", session: str = "default") -> dict:
    """Kohzu slit alignment as in the logs: close the slit stepwise to 0.1 mm, centre its image on the camera's target pixel (frame centre), reopen. Falls back to an ion-chamber
    centre scan when the closed slit is off the beam by more than the footprint. slit: slitB, slitCus, slitCds, slitEus, slitEds."""
    w = _w(session)
    return _done(w, session, P.align_slit(w, slit, camera))


@tool("vbl", needs_run=False)
def vbl_slit_ic_scan(slit: str, axis: str = "h", ic: str = "", half_range: float = 1.0, n: int = 41, size: float = 0.1, apply: bool = False, session: str = "default") -> dict:
    """Scan a slit's centre (axis 'h' or 'v') with the slit closed to `size` against a downstream ion chamber (default: the nearest IC after it); the peak marks the beam."""
    w = _w(session)
    return _done(w, session, P.slit_ic_scan(w, slit, axis, ic or P._ic_after(w, slit), half_range, n, size, apply))


@tool("vbl", needs_run=False)
def vbl_align_fast_shutter(fs: str, ic: str = "", half_range: float = 2.5, n: int = 51, apply: bool = True, session: str = "default") -> dict:
    """Centre a fast shutter ('fsB' or 'fsE', window 3.0 x 1.7 mm) on the beam: scan its blade centre in H and V against the nearest IC downstream (other slits open) and set
    the middle of the IC plateau. A misaligned shutter clips the beam and shows up on the camera as a sharp cut edge."""
    w = _w(session)
    return _done(w, session, P.align_fast_shutter(w, fs, ic or None, half_range, n, apply))


@tool("vbl", needs_run=False)
def vbl_focus_camera(camera: str = "gh1", half_range_mm: float = 0.4, n: int = 17, session: str = "default") -> dict:
    """Scan the camera objective focus and set the sharpest position (edge-gradient metric)."""
    w = _w(session)
    return _done(w, session, P.focus_camera(w, camera, half_range_mm, n))


@tool("vbl", needs_run=False)
def vbl_lens_scan(lens: str, camera: str = "gh1", half_range_deg: float = 0.05, n: int = 21, session: str = "default") -> dict:
    """Tilt scan of a lens that is in the beam (x near 0): the focused footprint is narrowest at the best tilt; also returns the beamline's predicted tilt (focus_calc)."""
    w = _w(session)
    return _done(w, session, P.lens_scan(w, lens, camera, half_range_deg, n))


@tool("vbl", needs_run=False)
def vbl_startup_sequence(element: str = "Re", camera: str = "gh1", session: str = "default") -> dict:
    """Run the whole start-of-beamtime sequence (energy/flux: gap scan, Th2, foil edge; camera: find, centre, focus; steering; E slits) and return the list of steps.
    Use it as a reference run or to reach a well-aligned state quickly; vbl_readiness then scores it."""
    w = _w(session)
    steps = P.startup_sequence(w, element, camera)
    return _done(w, session, {"steps": [{"step": s["step"]} for s in steps], "time_s": w.s["t_s"]})


@tool("vbl", needs_run=False)
def vbl_readiness(session: str = "default") -> dict:
    """SCORING ONLY (reveals the hidden truth): errors of gap, Th2, energy (mu_t vs b), steering, slit centres, camera, pin/axis versus the truth, with pass flags."""
    return _w(session).truth_report()


# ------------------------------------------------------------------------------------------------------------------------------ rotation-axis (pin) alignment
playbook("alignment", ROOT / "playbooks" / "alignment.md")


@tool("alignment", moves=True)
def align_goto_omega(run, deg: float) -> dict:
    """Rotate the stage to omega=deg (refused beyond the profile's max rotation, normally +-90)."""
    C.goto_omega(run, deg)
    return {"omega": deg}


@tool("alignment", moves=True)
def align_measure(run, omega: float | None = None) -> dict:
    """Acquire one frame (optionally after rotating to `omega`) and measure the pin and beam centre. Returns pin column, view state and quality."""
    return C.do_measure(run, omega)


@tool("alignment", moves=True)
def align_sweep(run, angles: list[float] | None = None) -> dict:
    """Measure at several omega angles (default: the profile's sweep) and fit the pin trajectory: a, b, c and the beam centre, in pixels."""
    from .. import config as cfg
    return C.do_sweep(run, angles or list(cfg.DEFAULT_SWEEP_DEG))


@tool("alignment")
def align_propose(run) -> dict:
    """From the last sweep fit, propose the z, x and base moves (mm) that would align the axis. Moves nothing."""
    return C.do_propose(run)


@tool("alignment", moves=True)
def align_fast(run, verify: bool = True) -> dict:
    """Quick alignment using the profile's fast steps (e.g. 30/90 deg) with an optional verification sweep. Moves motors."""
    return C.do_fast_align(run, verify)


@tool("alignment", moves=True)
def align_step_pm(run, theta: float, apply: bool = False, base: bool = False, force: bool = False) -> dict:
    """Estimate a, b from the pin at 0 and +-theta; with apply=True also move z and x (and the base motor if base=True, sensible for theta>=60)."""
    return C.do_step_pm(run, theta, apply, base, force)


@tool("alignment", moves=True)
def align_find_pin(run, max_steps: int = 60, use_y: bool = True) -> dict:
    """Spiral-search with x (and y) until the pin is found in view. Moves motors within the profile's search radius."""
    return C.do_find_pin(run, max_steps, use_y)


@tool("alignment", moves=True)
def align_move(run, motor: str, mm: float, reason: str = "") -> dict:
    """Move one motor role (x, y, z or base) by `mm`. Refused above the profile's per-step limit; verified against the readback."""
    return C.do_move(run, motor, mm, reason)


@tool("alignment", moves=True)
def align_calibrate(run, motor: str, mm: float, undo: bool = True) -> dict:
    """Measure the image response of a motor to a small move of `mm` (and move it back when undo=True) to check sign and scale."""
    return C.do_calibrate(run, motor, mm, undo)
