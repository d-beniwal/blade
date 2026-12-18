"""A run = one BLADE session (a procedure run: pin alignment today, the sim<->real loop next). EVERYTHING produced for it lives in runs/<id>/ (nothing else is written under runs/ except the CURRENT pointer):
  events.jsonl, state.json, live.jpg   - core record (CLI appends events; the GUI tails them)
  frames/   JPEGs shown in the GUI       outputs/  JSON printed by every CLI command (auto-saved, NNN_<cmd>.json)
  raw/      raw .npy frames              figures/  beam/analysis figures (+ json)
  logs/     process logs (live-feed, scripted agent, ...)      report/  reports
Use Run.subdir(name) / Run.save_output(...) rather than building paths by hand."""
import json
import time
from datetime import datetime
from pathlib import Path
from . import paths
from . import config as cfg
from .instrument.base import ReadOnlyError

SIM_BACKENDS = ("sim", "vbl")      # both are the virtual beamline: 'vbl' = the shared session (what the GUI/vbl_* tools show), 'sim' = a private one per run


def check_backend(backend):
    if backend == "epics":
        from . import mode
        if not mode.is_real():
            raise ReadOnlyError("backend 'epics' needs REAL BEAMLINE mode: blade.mode.set_mode('real', confirm='REAL BEAMLINE') (MCP: set_mode) after the pre-flight passes. "
                                "The mode is SIMULATION by default and in every new process.")
        return
    if backend not in SIM_BACKENDS:
        raise ValueError(f"unknown backend '{backend}'; use one of {SIM_BACKENDS} or 'epics' (REAL BEAMLINE mode only)")


def make_stage(backend, rid, state=None, seed=0, camera=None):
    """The `PinStage` (blade/procedures/pin_alignment.py) of a run's instrument: the simulator, or - backend 'epics', REAL BEAMLINE mode only - the armed real instrument."""
    check_backend(backend)
    from .procedures.pin_alignment import PinStage
    if backend == "epics":
        from . import mode
        return PinStage(mode.real_instrument(), camera or (state or {}).get("camera"), state)
    from .instrument.sim import SimInstrument
    session = "default" if backend == "vbl" else f"run-{rid}"
    inst = SimInstrument.session(session, seed=seed, scenario="ready_for_pin")
    return PinStage(inst, camera or (state or {}).get("camera"), state)


class Run:
    def __init__(self, path: Path):
        self.dir = Path(path)
        self.events_path = self.dir / "events.jsonl"
        self.state_path = self.dir / "state.json"
        self.state = json.loads(self.state_path.read_text())
        cfg.load(self.state.get("profile"), self.state.get("station"))   # beamline profile stored in the run (older runs: default profile)
        self.inst = make_stage(self.state["backend"], self.dir.name, self.state["inst"])
        cam = self.state["inst"].get("camera")
        cfg.set_camera(cam if cam in cfg.CAMERA_INFO else None)   # pixel size follows the run's camera

    # -- lifecycle ---------------------------------------------------------------------------------------------------
    @classmethod
    def create(cls, backend="sim", seed=0, truth=None, camera=None, profile=None, station=None):
        cfg.load(profile, station)
        check_backend(backend)              # refuse before anything is created
        if camera and camera not in cfg.CAMERA_INFO:
            raise ValueError(f"unknown camera '{camera}'; choose from {sorted(cfg.CAMERA_INFO)}")
        paths.runs_dir().mkdir(parents=True, exist_ok=True)       # the only place this code creates directories: inside runs/
        base = datetime.now().strftime("%Y%m%d-%H%M%S")
        rid, n = base, 0
        while True:                         # atomic claim; two runs in the same second get -1, -2, ...
            d = paths.runs_dir() / rid
            try:
                d.mkdir()
                break
            except FileExistsError:
                n += 1
                rid = f"{base}-{n}"
        try:
            inst = make_stage(backend, rid, None, seed, camera)
            if truth and backend != "epics":                       # test hook: override entries of the simulator's hidden truth, e.g. {"pin": {"a_mm": -0.05}}
                inst.inst.world.s["truth"].update(truth)
                inst.inst._post()
        except Exception:
            d.rmdir()
            raise
        (d / "frames").mkdir()
        (d / "state.json").write_text(json.dumps({"profile": cfg.PROFILE, "station": cfg.STATION, "backend": backend, "inst": inst.get_state(), "calibration": {},
                                                  "last_fit": None, "n_frames": 0, "status": "running"}))
        (paths.runs_dir() / "CURRENT").write_text(rid)
        run = cls(d)
        run.log("run_started", f"Run {rid} started (profile {cfg.PROFILE}, station {cfg.STATION}, backend: {backend})", {"backend": backend, "profile": cfg.PROFILE, "station": cfg.STATION})
        return run

    @classmethod
    def current(cls, run_id=None):
        rid = run_id or (paths.runs_dir() / "CURRENT").read_text().strip()
        return cls(paths.runs_dir() / rid)

    def save(self):
        self.state["inst"] = self.inst.get_state()
        self.state_path.write_text(json.dumps(self.state))

    # -- events ------------------------------------------------------------------------------------------------------
    def n_events(self):
        return sum(1 for _ in open(self.events_path)) if self.events_path.exists() else 0

    def log(self, kind, msg, data=None, image=None):
        ev = {"i": self.n_events(), "t": datetime.now().isoformat(timespec="milliseconds"), "kind": kind, "msg": msg,
              "data": data or {}, "image": image}
        with open(self.events_path, "a") as f:
            f.write(json.dumps(ev) + "\n")
        return ev

    def subdir(self, name):
        """runs/<id>/<name>/, created on demand. `name` must be a plain folder name (keeps everything inside the run)."""
        if name != Path(name).name or name in ("", ".", ".."):
            raise ValueError(f"bad run subfolder '{name}'")
        d = self.dir / name
        d.mkdir(exist_ok=True)
        return d

    def save_output(self, cmd, obj):
        """Auto-save a CLI command's JSON result as outputs/NNN_<cmd>.json (numbered in call order)."""
        d = self.subdir("outputs")
        n = sum(1 for _ in d.glob("*.json")) + 1
        path = d / f"{n:03d}_{cmd}.json"
        path.write_text(json.dumps(obj, indent=2, default=float))
        return path

    def next_frame_path(self, tag):
        self.state["n_frames"] += 1
        name = f"{self.state['n_frames']:03d}_{tag}.jpg"
        return self.dir / "frames" / name, f"frames/{name}"
