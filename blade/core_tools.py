"""Core BLADE tools (module-independent): profiles, run lifecycle, notes. Registered through blade.registry."""
import json
from . import config as cfg
from .registry import tool
from .session import Run
from . import paths


@tool("core", needs_run=False)
def list_profiles() -> dict:
    """List beamline profiles with their stations (hutches), cameras and simulator backends. Call first to learn what can be run."""
    out = {}
    for n in cfg.profiles():
        p = json.loads((cfg.profile_dir(n) / "default_config.json").read_text())
        out[n] = {"beamline": p.get("beamline"), "backends": p.get("backends"), "cameras": sorted(p.get("cameras", {})),
                  "stations": sorted(p.get("stations", {})), "default_station": p.get("default_station")}
    from . import beamline
    return {"default": cfg.PROFILE, "active_beamline": beamline.current_id(), "profiles": out}


@tool("core", needs_run=False)
def new_run(profile: str | None = None, station: str | None = None, backend: str = "sim", camera: str | None = None, seed: int = 0) -> dict:
    """Start a new run (becomes the current run): backend='sim' (default) = a private simulator, 'vbl' = the shared virtual-beamline session, 'epics' = the REAL beamline
    (only after set_mode('real', confirm='REAL BEAMLINE') succeeded; refused in SIMULATION mode). `station` is the hutch whose motors/geometry apply (default: the
    profile's default_station); `camera` is a camera name from the profile (e.g. gh1)."""
    run = Run.create(backend, seed, None, camera, profile, station)
    return {"run": run.dir.name, "dir": str(run.dir), "profile": cfg.PROFILE, "station": cfg.STATION, "beamline": cfg.BEAMLINE,
            "backend": backend, "camera": camera, "pixel_um": cfg.PIXEL_UM}


@tool("core")
def run_status(run) -> dict:
    """Current positions, last fit, calibration and status of the run."""
    return {"run": run.dir.name, "profile": cfg.PROFILE, "station": cfg.STATION, "positions": run.inst.positions(),
            "last_fit": run.state["last_fit"], "calibration": run.state["calibration"], "status": run.state["status"],
            "events": run.n_events(), "pixel_um": cfg.PIXEL_UM}


@tool("core", needs_run=False)
def list_runs() -> dict:
    """List run ids (oldest first) and which one is current."""
    rd = paths.runs_dir()
    cur = (rd / "CURRENT").read_text().strip() if (rd / "CURRENT").exists() else None
    return {"beamline": cfg.PROFILE, "current": cur, "runs": sorted(p.name for p in rd.iterdir() if p.is_dir()) if rd.exists() else []}


@tool("core")
def add_note(run, text: str) -> dict:
    """Add a note to the run log (shown live in `blade gui`). Use it to explain what you are doing and why."""
    run.log("note", text, {"agent": True})
    return {"ok": True}


@tool("core")
def finish_run(run, status: str = "ok", summary: str = "") -> dict:
    """Mark the run finished (status e.g. 'ok' or 'failed') with a short summary."""
    run.state["status"] = status
    run.save()
    run.log("run_finished", f"Run finished: {status}. {summary}", {"status": status, "summary": summary})
    return {"ok": True}


@tool("core", needs_run=False)
def get_mode() -> dict:
    """The current mode: 'SIMULATION' (default; every new process starts here) or 'REAL BEAMLINE' (procedures move the real motors), whether the real instrument is armed, and which controls can be commanded."""
    from . import mode
    return mode.status()


@tool("core", needs_run=False)
def real_preflight() -> dict:
    """READ-ONLY check of what REAL BEAMLINE mode needs, without switching: per commandable motor (omega, x, y, z, base of the active station) - reachable, units, soft limits, mapping verified.
    Returns {ready, controls, blockers}. Needs the beamline network + pyepics."""
    from . import mode
    return mode.preview()


@tool("core", needs_run=False, moves=True)
def set_mode(mode: str, confirm: str = "") -> dict:
    """Switch between 'simulation' and 'real'. 'real' makes every move tool command the REAL beamline motors (samE omega/x/y/z/aerox only, with step, soft-limit, unit and readback checks)
    and REQUIRES confirm='REAL BEAMLINE' - a person at the beamline must give it; never fill it in on your own. It runs the pre-flight first and stays in SIMULATION if anything is
    not ready. 'simulation' always works and disarms."""
    from . import mode as _mode
    return _mode.set_mode(mode, confirm)


@tool("core", needs_run=False)
def real_stop() -> dict:
    """EMERGENCY STOP of the real beamline: disarms BLADE's real instrument (no further move, scan point or procedure step can start) and asks every motor BLADE has touched to stop.
    A running scan/procedure aborts. Needs no confirmation and is safe in any mode. Re-arming needs the person's typed confirmation (set_mode 'real' + confirm)."""
    from . import mode
    return mode.emergency_stop("MCP real_stop")


@tool("core", needs_run=False)
def list_beamlines() -> dict:
    """The beamlines BLADE can work on (selectable profiles) with what each supports (twin, simulator, REAL mode), and which one is ACTIVE. The active beamline decides the profile, twin,
    PV maps, simulator, per-beamline folders and (in REAL mode) which motors are commanded."""
    from . import beamline
    return beamline.status()


@tool("core", needs_run=False)
def get_beamline() -> dict:
    """The active beamline and the global mode together (the two global selections)."""
    from . import beamline, mode
    return {"beamline": beamline.current().to_dict(), "mode": mode.current()}


@tool("core", needs_run=False)
def set_beamline(beamline_id: str) -> dict:
    """Make `beamline_id` (a profile id from list_beamlines) the active beamline for everything in this process. Refused while the mode is REAL BEAMLINE (switch to SIMULATION first)
    and while a job runs. The choice is remembered per workstation."""
    from . import beamline
    return beamline.set_current(beamline_id)
