"""Devices: every device of the active beamline grouped by category, the SYNC that reads them, and the local cache of sync snapshots (user request 2026-12-17).

  inventory(twin)            all devices of a beamline from its twin (pv_map.json + cs_registry.json), grouped in categories (sample stages, slits, lenses & CRL, ...)
  sync(read_pv, ...)         read every device through `read_pv` (a GET-only callable: the armed real instrument's gate) and store a NEW snapshot in the cache
  list_snapshots / load / use / active_name / active()   the cache: <knowledge>/<beamline>/devices/snapshots/devices_<UTC>.json, one file per sync, NEVER overwritten or deleted.
                             The LATEST sync is what BLADE uses by default; `use(name)` pins an older one (pointer file active.json), `use(None)` goes back to "latest".
  display(snapshot)          what the page shows: ONLY the current readback value (+ unit) of each device. The metadata stays in the snapshot.
  motor_meta(pv)             one motor's stored metadata (velocity, limits, ...) from the active snapshot, for the rest of BLADE.

What a snapshot stores per device:
  motor     RBV (readback) + the metadata: description, units, display precision, velocity VELO, base velocity VBAS (min), max velocity VMAX, backlash velocity BVEL, acceleration
            ACCL, SOFT limits HLM/LLM (user coordinates), DIAL limits DHLM/DLLM (the controller-side travel limits), the limit-SWITCH states HLS/LLS (1 = on a hard limit),
            resolution MRES, done-moving DMOV, soft-limit violation LVIO, alarm STAT - plus the raw text of every field exactly as read.
  scaler    counts of the channel, count time, the rate (kHz, raw: preamp gain not removed)
  camera    model / manufacturer where the PV is on the read gate's allow-list; otherwise only listed (its prefix) - nothing is guessed
  status    explicit single PVs (the PSS beam-blocking state)
Reads only: `read_pv` is the one gate of blade/instrument/readonly.py (name allow-list, GET only). Nothing in this module can write. Numbers come as the control system's text
(pyepics `as_string`), i.e. formatted with the record's own display precision: a readback shown to 3 digits on the panel is stored to 3 digits.
The cache holds device VALUES of a real beamline: it lives in the (git-ignored, outside the repo) knowledge tree, never in the code tree."""
import json
import os
import threading
import time
from datetime import datetime, timezone
from . import paths, access, history
from .instrument.readonly import validate_pv, ReadOnlyViolation

# ---- categories --------------------------------------------------------------------------------------------------------------------------------------------
CATEGORIES = [("sample", "Sample stages"), ("slits", "Slits"), ("optics", "Lenses & CRL"), ("mono", "Mirrors & monochromator"), ("atten", "Attenuators, filters & foils"),
              ("ion", "Ion chambers & scalers"), ("detectors", "Detectors & cameras"), ("shutters", "Shutters, stops & status"), ("other", "Other motors")]
CAT_LABEL = dict(CATEGORIES)
HUTCH_ORDER = {"SRC": 0, "A": 1, "B": 2, "C": 3, "E": 4}

MOTOR_FIELDS = ["RBV", "DESC", "EGU", "PREC", "VELO", "VBAS", "VMAX", "BVEL", "ACCL", "HLM", "LLM", "DHLM", "DLLM", "HLS", "LLS", "MRES", "DMOV", "LVIO", "STAT"]
NUMERIC = {"RBV", "PREC", "VELO", "VBAS", "VMAX", "BVEL", "ACCL", "HLM", "LLM", "DHLM", "DLLM", "HLS", "LLS", "MRES", "DMOV", "LVIO"}
STATUS_PVS = {"S01ID-PSS:SES:BeamBlockingM": "Beam blocking (PSS)"}

_LOCK = threading.RLock()
_JOB = {"running": False, "done": 0, "total": 0, "phase": "", "error": None, "result": None, "started": None}


def _category(eid, label, kind):
    e, lab = eid.lower(), (label or "").lower()
    if kind in ("scaler",):
        return "ion"
    if "mirror" in lab or e in ("hem", "hrmc1", "hrmc2") or e.startswith("mono"):
        return "mono"
    if e.startswith("slit") or e == "wbslits":
        return "slits"
    if e.startswith("lens") or e in ("alcrl", "crlb"):
        return "optics"
    if e in ("same", "samc", "hl_sms", "fourc") or e.startswith("sam"):
        return "sample"
    if e.startswith(("atten", "foil", "filter", "stack")):
        return "atten"
    if e.startswith(("tomo", "d2", "d3", "hydra", "vff", "radiograph", "saxs")) or kind == "camera":
        return "detectors"
    if e.startswith(("fs", "stop", "shield", "cork")):
        return "shutters"
    return "other"


def _hutches(cs):
    return {eid: (e.get("hutch") or "") for eid, e in (cs.get("elements") or {}).items()}


def inventory(twin=None):
    """{'twin', 'devices': [..], 'categories': [{'id','label','devices':[..]}]} - every device the twin describes, in beam order within a category. A device:
    {id, label, kind: motor|scaler|camera|status, element, hutch, category, pv (record or PV), plus kind specific keys}. Motor records shared by several elements appear once."""
    from . import beamline
    twin = twin or beamline.twin()
    base = paths.TWINS_DIR / twin
    pvm = json.loads((base / "pv_map.json").read_text())
    try:
        cs = json.loads((base / "cs_registry.json").read_text())
    except (OSError, ValueError):
        cs = {}
    hut = _hutches(cs)
    devs, seen = [], {}

    def add_motor(rec, label, eid, elabel, also=None):
        if not rec:
            return
        if rec in seen:
            seen[rec].setdefault("also_in", []).append(eid)
            return
        d = {"id": rec, "label": label or rec, "kind": "motor", "element": eid, "element_label": elabel, "hutch": hut.get(eid, ""), "pv": rec,
             "category": _category(eid, elabel, "motor")}
        seen[rec] = d
        devs.append(d)

    # slit blades first (named by axis); their motor records are then not repeated under the element
    slit_el = {eid: e for eid, e in pvm["elements"].items() if _category(eid, e.get("label"), "motor") == "slits"}
    for prefix, s in (cs.get("slits") or {}).items():
        eid = next((i for i, e in slit_el.items() for g in e.get("groups", []) if g.get("type") == "slit"
                    and any((a.get("record") or "").startswith(prefix) for a in (g.get("axes") or {}).values())), None) or ("wbSlits" if prefix.startswith("1ida") else "slit")
        for ax, rec in (s.get("motors") or {}).items():
            add_motor(rec, f"{(pvm['elements'].get(eid) or {}).get('label') or prefix} {ax}", eid, (pvm["elements"].get(eid) or {}).get("label"))
    for eid, e in pvm["elements"].items():
        for g in e.get("groups", []):
            t = g.get("type")
            if t == "motors":
                for m in g.get("motors", []):
                    nm = m.get("log_label") or m.get("name")
                    add_motor(m.get("pv"), f"{e.get('label')} - {nm}" if nm else f"{e.get('label')} {m.get('pv', '').split(':')[-1]}", eid, e.get("label"))
            elif t == "ic_readout" and g.get("scaler"):
                sc = g["scaler"]
                devs.append({"id": f"{eid}:{sc['record']}.S{sc['channel']}", "label": f"{e.get('label')} ({eid})", "kind": "scaler", "element": eid, "element_label": e.get("label"),
                             "hutch": hut.get(eid, ""), "pv": sc["record"], "channel": int(sc["channel"]), "category": "ion"})
            elif t == "camera":
                devs.append({"id": f"{eid}:{g.get('prefix')}", "label": f"{e.get('label')} - {g.get('model') or g.get('driver')}", "kind": "camera", "element": eid, "element_label": e.get("label"),
                             "hutch": hut.get(eid, ""), "pv": g.get("prefix"), "driver": g.get("driver"), "category": "detectors"})
    for hk, groups in (cs.get("aux") or {}).items():                      # auxiliary motors that belong to no element (e.g. the C-hutch IC translation)
        for gname, items in groups.items():
            for it in items or []:
                for m in it.get("motors", []):
                    if m.get("pv") and m["pv"] not in seen:
                        d = {"id": m["pv"], "label": f"{gname} - {m.get('name') or m['pv']}", "kind": "motor", "element": f"aux.{hk}", "element_label": gname, "hutch": hk, "pv": m["pv"], "category": "other"}
                        seen[m["pv"]] = d
                        devs.append(d)
    for pv, label in STATUS_PVS.items():
        devs.append({"id": pv, "label": label, "kind": "status", "element": "pss", "element_label": "PSS", "hutch": "", "pv": pv, "category": "shutters"})
    order = {k: i for i, (k, _) in enumerate(CATEGORIES)}
    for i, d in enumerate(devs):
        d["_i"] = i
    devs.sort(key=lambda d: (order[d["category"]], HUTCH_ORDER.get(d["hutch"], 9), d["_i"]))
    for d in devs:
        d.pop("_i")
    cats = [{"id": k, "label": v, "devices": [d for d in devs if d["category"] == k]} for k, v in CATEGORIES]
    return {"twin": twin, "devices": devs, "categories": [c for c in cats if c["devices"]]}


# ---- the sync ------------------------------------------------------------------------------------------------------------------------------------------------
def _num(txt):
    try:
        return float(txt)
    except (TypeError, ValueError):
        return None


def _read_motor(read_pv, rec):
    st, txt = read_pv(f"{rec}.RBV")
    raw = {"RBV": txt if st == "ok" else None}
    if st != "ok":                                           # unreachable: do not spend a timeout on every other field
        return {"status": st, "values": {"RBV": None}, "meta": {}, "raw": raw, "detail": txt}
    vals, miss = {"RBV": _num(txt)}, []
    for f in MOTOR_FIELDS[1:]:
        s, t = read_pv(f"{rec}.{f}")
        raw[f] = t if s == "ok" else None
        if s != "ok":
            miss.append(f)
        vals[f] = _num(t) if (s == "ok" and f in NUMERIC) else (t if s == "ok" else None)
    meta = {"description": vals["DESC"], "units": vals["EGU"], "precision": vals["PREC"],
            "velocity": vals["VELO"], "velocity_min": vals["VBAS"], "velocity_max": vals["VMAX"], "velocity_backlash": vals["BVEL"], "acceleration_s": vals["ACCL"],
            "soft_limits": {"low": vals["LLM"], "high": vals["HLM"], "note": "user coordinates (.LLM/.HLM)"},
            "dial_limits": {"low": vals["DLLM"], "high": vals["DHLM"], "note": "controller-side travel limits (.DLLM/.DHLM)"},
            "limit_switches": {"low": vals["LLS"], "high": vals["HLS"], "note": "1 = the axis sits on that hard limit switch"},
            "resolution": vals["MRES"], "done_moving": vals["DMOV"], "soft_limit_violation": vals["LVIO"], "alarm": vals["STAT"]}
    out = {"status": "ok" if not miss else "partial", "values": {"RBV": vals["RBV"]}, "meta": meta, "raw": raw}
    if miss:
        out["missing_fields"] = miss
    return out


def _read_scaler(read_pv, rec, ch):
    s1, c = read_pv(f"{rec}.S{ch}")
    s2, t = read_pv(f"{rec}.T")
    if s1 != "ok" or s2 != "ok":
        return {"status": s1 if s1 != "ok" else s2, "values": {"counts": None}, "meta": {}, "raw": {f"S{ch}": c if s1 == "ok" else None, "T": t if s2 == "ok" else None}}
    cn, tn = _num(c), _num(t)
    rate = cn / tn / 1e3 if (cn is not None and tn and tn > 0) else None
    return {"status": "ok", "values": {"counts": cn, "rate_kHz": rate}, "meta": {"count_time_s": tn, "channel": ch, "record": rec,
            "note": "rate is raw kHz: the preamp gain is not removed (gain = rate^-0.955, physics/fits/flux.md)"}, "raw": {f"S{ch}": c, "T": t}}


def _read_camera(read_pv, prefix):
    meta, raw, any_ok, listed = {}, {}, False, True
    for key, suffix in (("model", "cam1:Model_RBV"), ("manufacturer", "cam1:Manufacturer_RBV")):
        try:
            pv = validate_pv(prefix + suffix)
        except ReadOnlyViolation:
            continue                                         # not on the allow-list: listed only, never read
        listed = False
        s, t = read_pv(pv)
        raw[suffix] = t if s == "ok" else None
        if s == "ok":
            meta[key] = t
            any_ok = True
    if listed:
        return {"status": "listed", "values": {}, "meta": {"prefix": prefix, "note": "listed only: its identity PVs are not on the read allow-list"}, "raw": {}}
    return {"status": "ok" if any_ok else "no_response", "values": {"model": meta.get("model")}, "meta": {"prefix": prefix, **meta}, "raw": raw}


def _read_status(read_pv, pv):
    s, t = read_pv(pv)
    return {"status": s, "values": {"state": t if s == "ok" else None}, "meta": {}, "raw": {pv: t if s == "ok" else None}}


def read_device(read_pv, d):
    k = d["kind"]
    r = (_read_motor(read_pv, d["pv"]) if k == "motor" else _read_scaler(read_pv, d["pv"], d["channel"]) if k == "scaler"
         else _read_camera(read_pv, d["pv"]) if k == "camera" else _read_status(read_pv, d["pv"]))
    return {**{kk: d[kk] for kk in ("id", "label", "kind", "element", "element_label", "hutch", "pv") if kk in d}, **({"also_in": d["also_in"]} if d.get("also_in") else {}), **r}


def job():
    with _LOCK:
        return {k: v for k, v in _JOB.items() if k != "result"} | {"summary": (_JOB["result"] or {}).get("summary")}


def sync(read_pv, twin=None, source="epics", mode="REAL BEAMLINE", note="", commandable=(), _claimed=False):
    """Read every device of the beamline through `read_pv(pv) -> (status, text)` and write a NEW snapshot into the cache (the old ones stay). One sync at a time.
    Returns {'name', 'utc', 'summary', 'snapshot': <the stored document>}. `commandable`: motor records BLADE's REAL mode can move (marked in the snapshot, for display)."""
    from . import beamline
    twin = twin or beamline.twin()
    inv = inventory(twin)
    with _LOCK:
        if _JOB["running"] and not _claimed:
            raise RuntimeError("a device sync is already running")
        _JOB.update(running=True, done=0, total=len(inv["devices"]), phase="reading", error=None, result=None, started=time.time())
    try:
        reads = {}
        out_cats, counts, comm = [], {"ok": 0, "partial": 0, "no_response": 0, "error": 0, "listed": 0}, set(commandable)

        def one(d):
            r = read_device(read_pv, d)
            with _LOCK:
                _JOB["done"] += 1
            return r
        flat = [d for c in inv["categories"] for d in c["devices"]]
        workers = max(1, int(os.environ.get("BLADE_SYNC_WORKERS", "8")))      # reads only; ~250 devices x ~25 fields would take minutes one by one on a real network
        if workers == 1:
            results = [one(d) for d in flat]
        else:
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="blade-sync") as ex:
                results = list(ex.map(one, flat))
        it = iter(results)
        for c in inv["categories"]:
            rows = []
            for d in c["devices"]:
                r = next(it)
                if d["kind"] == "motor" and d["pv"] in comm:
                    r["commandable"] = True
                counts[r["status"]] = counts.get(r["status"], 0) + 1
                if d["kind"] == "motor" and (r.get("values") or {}).get("RBV") is not None:
                    reads[d["pv"]] = r["values"]["RBV"]
                rows.append(r)
            out_cats.append({"id": c["id"], "label": c["label"], "devices": rows})
        now = datetime.now(timezone.utc)
        doc = {"schema": 1, "beamline": twin, "utc": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "source": source, "mode": mode, "note": note,
               "summary": {"devices": len(inv["devices"]), **counts, "unreachable": counts["no_response"] + counts["error"]}, "categories": out_cats}
        with _LOCK:
            _JOB["phase"] = "saving"
        name = _save(doc, twin)
        doc["name"] = name
        clear_live(twin)                                       # a fresh sync is newer than every live readback
        try:                                                   # the motor readbacks of this sync feed the history (only values that changed are stored)
            history.record(reads, "y", bl=twin)
        except Exception:
            pass
        res = {"name": name, "utc": doc["utc"], "summary": doc["summary"], "snapshot": doc}
        with _LOCK:
            _JOB.update(result=res, phase="done")
        return res
    except Exception as e:
        with _LOCK:
            _JOB["error"] = f"{type(e).__name__}: {e}"
        raise
    finally:
        with _LOCK:
            _JOB["running"] = False


def start(read_pv, **kw):
    """Run `sync` in a background thread (the GUI polls `job()`); refuses to start a second one."""
    with _LOCK:
        if _JOB["running"]:
            raise RuntimeError("a device sync is already running")
        _JOB.update(running=True, done=0, total=0, phase="starting", error=None, result=None, started=time.time())    # claimed here so two clicks cannot both start

    def run():
        try:
            sync(read_pv, _claimed=True, **kw)
        except Exception:
            pass                                             # recorded in _JOB["error"]
    threading.Thread(target=run, daemon=True, name="blade-device-sync").start()


# ---- the local cache -----------------------------------------------------------------------------------------------------------------------------------------
def cache_dir(beamline=None):
    d = paths.knowledge_dir("devices", beamline) / "snapshots"
    return d


# ---- live readbacks: motors BLADE moved (or the tracker saw move) AFTER the shown snapshot --------------------------------------------------------------------------
_LIVE = {}                                                   # beamline -> {motor record: (RBV, unix time)}; memory only (the durable trail is blade/history.py)


def note_live(values, twin=None, t=None):
    """Remember fresh motor readbacks {record: RBV} so the Devices page shows them without a full sync. Memory only; a new sync replaces them."""
    from . import beamline
    twin = twin or beamline.twin()
    t = time.time() if t is None else t
    with _LOCK:
        d = _LIVE.setdefault(twin, {})
        for rec, v in values.items():
            if v is not None:
                d[rec] = (float(v), t)


def live(twin=None):
    """{motor record: RBV} of the live overlay (newest known)."""
    from . import beamline
    twin = twin or beamline.twin()
    with _LOCK:
        return {k: v[0] for k, v in _LIVE.get(twin, {}).items()}


def clear_live(twin=None):
    from . import beamline
    with _LOCK:
        _LIVE.pop(twin or beamline.twin(), None)


def _overlay(cats, twin):
    """Put the live readbacks over the snapshot values (motors only), marking them live."""
    lv = live(twin)
    if not lv:
        return cats
    for c in cats:
        for d in c["devices"]:
            if d.get("kind") == "motor" and d.get("pv") in lv:
                d["value"], d["text"], d["live"] = lv[d["pv"]], f"{lv[d['pv']]:g}", True
    return cats


def _save(doc, twin):
    d = cache_dir(twin)
    d.mkdir(parents=True, exist_ok=True)
    stamp = doc["utc"].replace("-", "").replace(":", "")
    name, n = f"devices_{stamp}.json", 1
    while (d / name).exists():                               # two syncs inside one second: never overwrite an earlier snapshot
        n += 1
        name = f"devices_{stamp}_{n}.json"
    tmp = d / (name + ".tmp")
    tmp.write_text(json.dumps({**doc, "name": name}, indent=1, default=float))
    os.replace(tmp, d / name)
    return name


def _summ(f, d):
    return {"name": f.name, "utc": d.get("utc"), "source": d.get("source"), "mode": d.get("mode"), "summary": d.get("summary"), "note": d.get("note", "")}


def list_snapshots(twin=None):
    """Newest first: [{name, utc, source, mode, summary, note}] of every snapshot ever stored for the beamline."""
    out = []
    for f in sorted(cache_dir(twin).glob("devices_*.json"), reverse=True):
        try:
            out.append(_summ(f, json.loads(f.read_text())))
        except (OSError, ValueError):
            continue
    return out


def _pointer(twin=None):
    return cache_dir(twin).parent / "active.json"


def pinned(twin=None):
    try:
        return json.loads(_pointer(twin).read_text()).get("snapshot")
    except (OSError, ValueError):
        return None


def active_name(twin=None):
    """The snapshot BLADE uses: the one pinned with `use()` if it still exists, else the LATEST sync."""
    p = pinned(twin)
    if p and (cache_dir(twin) / p).is_file():
        return p
    fs = sorted(cache_dir(twin).glob("devices_*.json"))
    return fs[-1].name if fs else None


def use(name=None, twin=None):
    """Pin an older snapshot as the one BLADE uses; `None` = follow the latest sync again. Nothing is deleted either way."""
    if name is not None and (name != os.path.basename(name) or not (cache_dir(twin) / name).is_file()):
        raise ValueError(f"no such device snapshot: {name!r} (see list_snapshots)")
    _pointer(twin).parent.mkdir(parents=True, exist_ok=True)
    _pointer(twin).write_text(json.dumps({"snapshot": name, "utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}))
    return {"active": active_name(twin), "pinned": name}


def load(name=None, twin=None):
    """The snapshot document `name` (default: the active one), or None if nothing was synced yet."""
    name = name or active_name(twin)
    if not name or name != os.path.basename(name):
        return None
    f = cache_dir(twin) / name
    return json.loads(f.read_text()) if f.is_file() else None


def active(twin=None):
    return load(None, twin)


def motor_meta(pv, twin=None):
    """Stored metadata of motor record `pv` (e.g. '1ide1:m34') from the ACTIVE snapshot, or None. Includes the snapshot's name and time."""
    doc = active(twin)
    if not doc:
        return None
    for c in doc["categories"]:
        for d in c["devices"]:
            if d["kind"] == "motor" and d["pv"] == pv:
                return {**d["meta"], "readback": d["values"].get("RBV"), "status": d["status"], "snapshot": doc["name"], "utc": doc["utc"]}
    return None


# ---- what the page shows -------------------------------------------------------------------------------------------------------------------------------------
def _show(d):
    v, k = d["values"], d["kind"]
    if k == "motor":
        return {"value": v.get("RBV"), "unit": (d.get("meta") or {}).get("units") or "", "text": d["raw"].get("RBV")}
    if k == "scaler":
        return {"value": v.get("rate_kHz"), "unit": "kHz", "text": None if v.get("counts") is None else f"{v['counts']:.0f} counts"}
    if k == "camera":
        return {"value": None, "unit": "", "text": v.get("model") or ""}
    return {"value": None, "unit": "", "text": v.get("state") or ""}


def display(doc=None, twin=None, meta=False):
    """The device tree for the page. With a snapshot: each device with its current readback (+ its stored metadata when meta=True: the page shows it in the device's info popup;
    MCP `devices_get` leaves it out unless full). Without a snapshot: the inventory, no values."""
    if doc is None:
        return [{"id": c["id"], "label": c["label"], "devices": [{"id": d["id"], "label": d["label"], "kind": d["kind"], "hutch": d["hutch"], "pv": d["pv"], "status": "not_synced",
                 "value": None, "unit": "", "text": ""} for d in c["devices"]]} for c in inventory(twin)["categories"]]
    return [{"id": c["id"], "label": c["label"], "devices": [{"id": d["id"], "label": d["label"], "kind": d["kind"], "hutch": d["hutch"], "pv": d["pv"], "status": d["status"],
             "commandable": bool(d.get("commandable")), **_show(d),
             **({"meta": d.get("meta") or {}, "also_in": d.get("also_in") or [], "missing_fields": d.get("missing_fields") or []} if meta else {})} for d in c["devices"]]} for c in doc["categories"]]


def state(twin=None, snapshot=None):
    from . import beamline
    twin = twin or beamline.twin()
    doc = load(snapshot, twin)
    return {"twin": twin, "snapshots": list_snapshots(twin), "active": active_name(twin), "pinned": pinned(twin), "shown": doc["name"] if doc else None,
            "utc": doc["utc"] if doc else None, "summary": doc["summary"] if doc else None, "categories": _overlay(display(doc, twin, meta=True), twin) if snapshot is None else display(doc, twin, meta=True), "job": job(), "access": access.state()}


def commandable_records(inst=None):
    """Motor records BLADE's REAL mode can move (only for marking them in a snapshot): with an instrument, every control it can command (station motors + mapped motors);
    without, the active profile's five station motors. Being commandable is not permission: that is the green tick (blade/access.py)."""
    if inst is not None:
        return {rec for _, rec in inst.writable_controls.values()}
    from . import config as cfg
    return {cfg.MOTOR_PVS[r] for r in ("omega", "x", "y", "z", "base") if r in cfg.MOTOR_PVS}


def sync_real(background=False, note=""):
    """Sync from the armed REAL instrument (GET-only gate). Raises mode.ModeError in SIMULATION: this page never reads the real beamline unless the global mode says REAL."""
    from . import mode
    inst = mode.real_instrument()
    kw = dict(source=inst.name, mode=mode.current(), note=note, commandable=commandable_records(inst), twin=inst.twin)
    if background:
        start(inst.read_pv, **kw)
        return {"started": True, **job()}
    r = sync(inst.read_pv, **kw)
    return {"name": r["name"], "utc": r["utc"], "summary": r["summary"]}
