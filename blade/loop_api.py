"""Data for the Sync & Loop page (`/loop`): the mapping coverage, saved real-beamline snapshots, the stand-in dry run and - in REAL BEAMLINE mode - the live read of the real
devices (`real_read`: read every mapped PV + ion chamber, sync a model simulator to it, compare) and a proposal from the latest read. Nothing here commands anything: reading
goes through the armed real instrument's GET path, proposals are data, the dry run only changes simulators."""
import json
import threading
from . import config as cfg
from . import paths
from .instrument import pvmap
from . import mode

_READ_LOCK = threading.Lock()


def _dir(sub):
    d = paths.runs_dir() / "loop" / sub
    d.mkdir(parents=True, exist_ok=True)
    return d


def state(twin=None):
    from . import beamline
    twin = twin or beamline.twin()
    ctl = pvmap.load_controls(twin)
    snaps = []
    for f in sorted(_dir("snapshots").glob("snapshot_*.json"))[-10:]:
        try:
            d = json.loads(f.read_text())
            snaps.append({"name": f.name, "utc": d.get("utc"), "source": d.get("source"), "usable": len(d.get("controls", {})), "unmapped": len(d.get("unmapped", {})),
                          "ics": len(d.get("ics_kHz", {}))})
        except Exception:
            continue
    last = _dir("dryrun") / "last.json"
    return {"twin": twin, "read_only": True, "mode": mode.status(),
            "mapping": [{"control": n, "pv": e.pv_name, "unit": e.unit, "status": e.status, "usable": e.usable, "why": e.why_unusable(), "scale": e.scale, "offset": e.offset,
                         "source": e.source, "note": e.note} for n, e in ctl.items()],
            "ics": [{"ic": i, "counts_pv": c.counts_pv, "time_pv": c.time_pv, "preamp": c.preamp} for i, c in pvmap.load_ics(twin).items()],
            "snapshots": snaps, "dry_run": json.loads(last.read_text()) if last.is_file() else None}


def dry_run(body):
    from .loop import demo
    out = demo.dry_run(int(body.get("seed", 21)), int(body.get("model_seed", 0)), int(body.get("iterations", 2)))
    (_dir("dryrun") / "last.json").write_text(json.dumps(out, default=float))
    return out


def real_read(body):
    """REAL BEAMLINE mode only: read the real devices NOW and bring a model simulator up to date with them.
    1. snapshot of every mapped control PV + ion-chamber channel (+ one camera frame if body.camera) through the armed instrument's GET path, saved under runs/loop/snapshots/;
    2. a fresh model SimInstrument is synced to it (only verified mappings; the rest is listed with the reason, never guessed);
    3. model vs real is compared (controls, IC pattern). Returns the table the page shows. One read at a time."""
    from .loop import sync as S
    from .instrument.sim import SimInstrument
    inst = mode.real_instrument()                              # ModeError in SIMULATION mode: the page tells the user to switch
    if not _READ_LOCK.acquire(blocking=False):
        return {"busy": True, "note": "a read is already running"}
    try:
        cam = body.get("camera") or None
        snap = S.take(inst, camera=cam, frame_dir=_dir("frames") if cam else None, bin_=int(body.get("bin", 4)))
        f = S.save(snap, _dir("snapshots") / f"snapshot_{snap.utc.replace(':', '')}.json")
        model = SimInstrument(seed=int(body.get("model_seed", 0)), scenario="startup")
        rep = S.apply(model, snap)
        cmp_ = S.compare(model, snap)
        rows = []
        for name, r in (snap.raw.get("controls") or {}).items():
            rows.append({"control": name, "pv": r["pv"], "status": r["status"], "raw": r["raw"], "sim": r.get("sim"), "mapping": r["mapping_status"], "usable": r["usable_mapping"],
                         "model": (model.ctl(name) if name in snap.controls else None)})
        return {"utc": snap.utc, "saved": f.name, "source": snap.source, "rows": rows, "ics_kHz": snap.ics_kHz, "unmapped": snap.unmapped, "frame": snap.frame,
                "sync": {k: rep[k] for k in ("assigned", "skipped", "not_in_snapshot", "assumptions")}, "compare": cmp_, "n_usable": len(snap.controls)}
    finally:
        _READ_LOCK.release()


def real_propose(body):
    """Proposal from a saved snapshot (default: the newest): sync a fresh simulator, run `procedure` on a COPY, return the control changes as data. Never applied anywhere."""
    from .loop import tools as LT
    snaps = sorted(_dir("snapshots").glob("snapshot_*.json"))
    name = body.get("snapshot") or (snaps[-1].name if snaps else None)
    if not name:
        raise ValueError("no snapshot yet: read the real beamline first")
    return {"snapshot": name, **LT.loop_propose(name, body.get("procedure", "tune_energy_flux"))}
