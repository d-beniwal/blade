"""Device readback HISTORY: how the motors' values change over time, stored as CHANGES only (never as repeated samples).

Per beamline, in `~/.blade/beamlines/<bl>/history/`:
    devices.json      {"ids": [device id, ...]}  - a device id is stored once; log lines refer to it by its position (small integer)
    last.json         {"<idx>": latest value}    - what a change is compared with (rewritten only when something changed)
    log/<UTC day>.jsonl   one line per CHANGE:  [unix_s, idx, value, source]     source: m = BLADE move, c = checkpoint, y = device sync, t = tracker
    log/<older day>.jsonl.gz   days before today are gzip-compressed the first time anything is written
A value is stored only if it differs from the last stored one by more than the tolerance (1e-4 mm/deg by default), so a motor that sits still costs nothing, however often it is read.
Scalers / ion chambers are NOT tracked (their counts change on every read; BLADE's snapshots hold them).
The `Tracker` thread (REAL mode) reads the RBV of every commandable and every ticked motor every few seconds (`$BLADE_TRACK_S`, default 20, 0 = off) and feeds `record`."""
from __future__ import annotations
import gzip, json, math, os, threading, time
from datetime import datetime, timezone
from pathlib import Path
from . import paths, home

TOL = 1e-4
_LOCK = threading.RLock()
_CACHE = {}
_COMPACTED = {}


def _dir(bl=None):
    return Path(paths.knowledge_dir("history", bl))


def _read_json(f, default):
    try:
        return json.loads(Path(f).read_text())
    except (OSError, ValueError):
        return default


def _state(bl=None):
    d = _dir(bl)
    st = _CACHE.get(str(d))
    if st is None:
        ids = _read_json(d / "devices.json", {"ids": []}).get("ids", [])
        last = {int(k): v for k, v in _read_json(d / "last.json", {}).items()}
        st = _CACHE[str(d)] = {"dir": d, "ids": list(ids), "index": {n: i for i, n in enumerate(ids)}, "last": last}
    return st


def _day(t):
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%d")


def _compact(d, today):
    if _COMPACTED.get(str(d)) == today:
        return
    _COMPACTED[str(d)] = today
    for f in sorted((d / "log").glob("*.jsonl")):
        if f.stem < today:
            try:
                with open(f, "rb") as src, gzip.open(f.with_name(f.name + ".gz.tmp"), "wb", 6) as dst:
                    dst.write(src.read())
                os.replace(f.with_name(f.name + ".gz.tmp"), f.with_name(f.name + ".gz"))
                f.unlink()
            except OSError:
                pass


def record(readings, source="t", t=None, bl=None, tol=TOL):
    """Store the readings {device id: value} that CHANGED by more than `tol` since the last stored value. Returns the number of changes written."""
    t = time.time() if t is None else float(t)
    with _LOCK:
        st = _state(bl)
        lines, new_ids = [], False
        for dev, v in readings.items():
            try:
                v = float(f"{float(v):.8g}")
            except (TypeError, ValueError):
                continue
            if not math.isfinite(v):
                continue
            i = st["index"].get(dev)
            if i is None:
                i = len(st["ids"]); st["ids"].append(dev); st["index"][dev] = i; new_ids = True
            last = st["last"].get(i)
            if last is not None and abs(v - last) <= tol:
                continue
            st["last"][i] = v
            lines.append(json.dumps([round(t, 1), i, v, source], separators=(",", ":")))
        if not lines:
            return 0
        d = st["dir"]
        (d / "log").mkdir(parents=True, exist_ok=True)
        with open(d / "log" / (_day(t) + ".jsonl"), "a") as f:
            f.write("\n".join(lines) + "\n")
        home.atomic_write(d / "last.json", json.dumps({str(k): v for k, v in st["last"].items()}, separators=(",", ":")))
        if new_ids:
            home.atomic_write(d / "devices.json", json.dumps({"ids": st["ids"]}, separators=(",", ":")))
        _compact(d, _day(time.time()))
        return len(lines)


def _iter(bl=None):
    st = _state(bl)
    for f in sorted((st["dir"] / "log").glob("*.jsonl*")):
        try:
            op = gzip.open if f.suffix == ".gz" else open
            with op(f, "rt") as fh:
                for ln in fh:
                    try:
                        yield json.loads(ln)
                    except ValueError:
                        continue
        except OSError:
            continue


def series(device, since=None, until=None, limit=500, bl=None):
    """[{'t', 'v', 'src'}, ...] changes of one device, oldest first (the newest `limit`)."""
    st = _state(bl)
    i = st["index"].get(device)
    if i is None:
        return []
    out = [{"t": r[0], "v": r[2], "src": r[3] if len(r) > 3 else ""} for r in _iter(bl) if r[1] == i and (since is None or r[0] >= since) and (until is None or r[0] <= until)]
    return out[-int(limit):]


def state_at(t, bl=None):
    """{device id: value it had at unix time t} (the last stored change at or before t)."""
    st = _state(bl)
    cur = {}
    for r in _iter(bl):
        if r[0] > t:
            break
        cur[r[1]] = r[2]
    return {st["ids"][i]: v for i, v in cur.items() if i < len(st["ids"])}


def latest(bl=None):
    st = _state(bl)
    return {st["ids"][i]: v for i, v in st["last"].items() if i < len(st["ids"])}


def stats(bl=None):
    st = _state(bl)
    n = 0
    t0 = t1 = None
    for r in _iter(bl):
        n += 1
        t0 = r[0] if t0 is None else t0
        t1 = r[0]
    size = sum(f.stat().st_size for f in st["dir"].rglob("*") if f.is_file()) if st["dir"].exists() else 0
    return {"devices": len(st["ids"]), "changes": n, "first": t0, "last": t1, "bytes": size, "dir": str(st["dir"])}


# ---- the tracker: REAL mode only ------------------------------------------------------------------------------------------------------------------------
class Tracker:
    def __init__(self, inst, interval):
        self.inst, self.interval = inst, float(interval)
        self.stop_ev = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True, name="blade-tracker")

    def ids(self):
        from . import access
        recs = {rec for _, rec in self.inst.writable_controls.values()}
        try:
            recs |= {k for k, v in access.load(self.inst.twin).items() if v}
        except Exception:
            pass
        return sorted(recs)

    def tick(self):
        out = {}
        for rec in self.ids():
            try:
                st, v = self.inst.read_pv(rec + ".RBV")
                if st == "ok":
                    out[rec] = float(v)
            except Exception:
                continue
        try:
            from . import devices
            devices.note_live(out, self.inst.twin)           # the Devices page follows the tracker (also moves made by MCP tools / other plans)
        except Exception:
            pass
        return record(out, "t", bl=self.inst.twin)

    def _run(self):
        while not self.stop_ev.is_set():
            try:
                self.tick()
            except Exception:
                pass
            if self.stop_ev.wait(self.interval):
                break


_TRACKER = {"t": None}


def start_tracker(inst, interval=None):
    """Start (or restart) the tracker for an armed real instrument. interval from $BLADE_TRACK_S (default 20 s); 0 disables. Returns the Tracker or None."""
    stop_tracker()
    iv = float(os.environ.get("BLADE_TRACK_S", "20")) if interval is None else float(interval)
    if iv <= 0:
        return None
    tr = Tracker(inst, iv)
    tr.thread.start()
    _TRACKER["t"] = tr
    return tr


def stop_tracker():
    tr = _TRACKER["t"]
    if tr is not None:
        tr.stop_ev.set()
        _TRACKER["t"] = None
