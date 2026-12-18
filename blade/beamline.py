"""The ACTIVE BEAMLINE: one global selection (like the SIMULATION / REAL mode, blade/mode.py) that compartmentalises BLADE by beamline.

A beamline is a PROFILE (`profiles/<id>/default_config.json`: label, twin id, stations/motors, cameras, limits, PV prefixes, ...) plus its TWIN (`beamline_twins/<twin>/`: element
list, controls, `sim.json`, `control_pv_map.json`, `pv_map.json`). Choosing one here changes, for the whole workflow (GUI pages, MCP tools, procedures, real mode):
  * `blade.config` (cameras, station motors + PVs, geometry signs, limits) - it is re-loaded for the profile;
  * the twin every `twin=None` default resolves to (`twin()`): PV mappings, ion-chamber channels, simulator model + control list, loop/proposal code;
  * the per-beamline folders of the knowledge tree (`paths.knowledge_dir(kind)`: runs, virtual-beamline sessions, loop snapshots, knowledge base, logs, edits, ...);
  * the real-beamline instrument (`EpicsInstrument`: only THIS beamline's station motors can be commanded) and the audit log entries.
Rules:
  * the selection can only change while the mode is SIMULATION (a REAL mode is armed for ONE beamline's motors) and while nothing is running (jobs register a busy check);
  * a profile with `"selectable": false` (e.g. `demo`, the template) is not offered but can still be loaded by name (`new_run(profile='demo')`, tests) without changing this selection;
  * the selection is remembered per workstation (`paths.state_file()`; `$BLADE_PROFILE` overrides at start); the MODE is never remembered;
  * capabilities are reported, not assumed: `has_twin`, `has_simulator` (a `sim.json` exists: the virtual beamline can model it), `has_real` (a `control_pv_map.json` and station motor PVs
    exist: REAL mode is possible). The simulator code (`blade/vbl`) models the 1-ID beam path today; a beamline whose twin has no `sim.json` simply has no simulator pages.
Adding a beamline = adding a profile folder (profiles/README.md) and, for twin/simulator/real features, its `beamline_twins/<id>/`."""
import json
import os
from dataclasses import dataclass, asdict
from . import paths


class BeamlineError(RuntimeError):
    pass


_ACTIVE = None
_HOOKS = []            # callables run after a successful switch (modules with beamline-dependent module state register here)
_BUSY = {}             # name -> callable returning a reason string while that part is busy (a running job), else ""


@dataclass
class Beamline:
    id: str                 # profile name (folder under profiles/)
    label: str
    twin: str               # twin id (folder under beamline_twins/); names the per-beamline knowledge folders
    description: str
    selectable: bool
    has_twin: bool
    has_simulator: bool
    has_real: bool
    stations: list
    default_station: str | None
    cameras: list

    def to_dict(self):
        return asdict(self)


def _config():
    from . import config
    return config


def _profile(pid):
    """Merged profile dict without loading it into blade.config (same merge as config.load)."""
    cfg = _config()
    d = cfg.profile_dir(pid)
    prof = json.loads((d / "default_config.json").read_text())
    if (d / "active_config.json").is_file():
        cfg._merge(prof, json.loads((d / "active_config.json").read_text()))
    return prof


def info(pid):
    """Beamline description of profile `pid` (raises ValueError for an unknown profile)."""
    prof = _profile(pid)
    twin = prof.get("twin") or pid
    tdir = paths.TWINS_DIR / twin
    stations = prof.get("stations") or {}
    motors_ok = any(m.get("pv") for st in stations.values() for m in (st.get("motors") or {}).values())
    return Beamline(id=pid, label=prof.get("beamline") or pid, twin=twin, description=prof.get("description", ""), selectable=bool(prof.get("selectable", True)),
                    has_twin=(tdir / "beamline.json").is_file(), has_simulator=(tdir / "sim.json").is_file(),
                    has_real=(tdir / "control_pv_map.json").is_file() and motors_ok, stations=sorted(stations), default_station=prof.get("default_station"),
                    cameras=sorted(prof.get("cameras") or {}))


def available():
    """The beamlines offered for selection (profiles that are `selectable`), by label."""
    out = []
    for pid in _config().profiles():
        try:
            b = info(pid)
        except (OSError, ValueError, KeyError):
            continue
        if b.selectable:
            out.append(b)
    return sorted(out, key=lambda b: b.label)


def _initial():
    cfg = _config()
    known = set(cfg.profiles())
    for cand in (os.environ.get("BLADE_PROFILE"), paths.read_state().get("beamline"), paths.DEFAULT_PROFILE):
        if cand and cand in known:
            return cand
    return paths.DEFAULT_PROFILE


def current_id():
    global _ACTIVE
    if _ACTIVE is None:
        _ACTIVE = _initial()
    return _ACTIVE


def current():
    return info(current_id())


def twin():
    """Twin id of the active beamline: what every `twin=None` default means."""
    try:
        return info(current_id()).twin
    except Exception:
        return paths.DEFAULT_BEAMLINE


def on_switch(fn):
    """Register `fn()` to run after the active beamline changed (module-level state that depends on the beamline). Idempotent."""
    if fn not in _HOOKS:
        _HOOKS.append(fn)
    return fn


def busy_check(name, fn):
    """Register `fn() -> str` ('' when idle): a non-empty reason blocks switching the beamline (e.g. a running alignment job)."""
    _BUSY[name] = fn


def status():
    cur = current()
    return {"current": cur.to_dict(), "available": [b.to_dict() for b in available()], "profile_loaded": _config().PROFILE}


def set_current(pid, persist=True):
    """Make `pid` the active beamline. Refused unless the mode is SIMULATION and nothing is busy. Returns status()."""
    global _ACTIVE
    from . import mode
    cfg = _config()
    if pid not in cfg.profiles():
        raise BeamlineError(f"unknown beamline profile '{pid}'; available: {[b.id for b in available()]}")
    b = info(pid)
    if not b.selectable:
        raise BeamlineError(f"profile '{pid}' is not selectable (a template); offered: {[x.id for x in available()]}")
    if pid == current_id():
        return status()
    if mode.is_real():
        raise BeamlineError("the mode is REAL BEAMLINE, armed for the current beamline's motors: switch to SIMULATION before changing the beamline")
    for name, chk in list(_BUSY.items()):
        why = chk()
        if why:
            raise BeamlineError(f"cannot switch the beamline while {name} is busy: {why}")
    cfg.load(pid)                                           # may raise: then nothing below has happened
    _ACTIVE = pid
    for h in list(_HOOKS):
        h()
    if persist:
        paths.write_state(beamline=pid)
    return status()
