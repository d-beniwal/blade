"""CHECKPOINTS: the state of every device BLADE can command, saved before and after every real scan (and on demand) so the devices can be put back.

Per beamline, in `~/.blade/beamlines/<bl>/checkpoints/`:
    objects/<xx>/<hash>.json   the device state {control: value} (canonical JSON, values to 6 decimals), named by its content hash and written ONCE:
                               identical states (e.g. 'after scan N' and 'before scan N+1') share one file
    index.jsonl                one small line per checkpoint {id, utc, label, kind, tool, args, scan, state, n, ...}; append-only
A checkpoint holds the readback of each commandable control, in the control's own (simulator = user) coordinate. Nothing is deleted automatically (a state is ~1 KB).

`restore` is a real move: it plans first (every change goes through the instrument's `vet`: REAL mode armed, device ticked on the Devices page, mapping, soft limits, units),
refuses the whole restore if any change is refused, takes a 'before-restore' checkpoint, and only then moves, device by device."""
from __future__ import annotations
import hashlib, json, os, secrets
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from . import paths, home, history

RESTORE_TOL = 1e-3          # a device within this of its saved value is not moved


def _dir(bl=None):
    return Path(paths.knowledge_dir("checkpoints", bl))


def _utc():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def read_state(inst):
    """({control: value}, [controls that could not be read]) for every commandable control of the armed instrument (reads only)."""
    state, bad = {}, []
    for name in sorted(inst.writable_controls):
        try:
            state[name] = round(float(inst.ctl(name)), 6)
        except Exception:
            bad.append(name)
    return state, bad


def _canon(state):
    return json.dumps(state, sort_keys=True, separators=(",", ":"))


def create(inst, label, kind="manual", tool=None, args=None, scan=None):
    """Read the devices and store a checkpoint. Returns its index entry (with 'new_state': whether a new state file was needed)."""
    state, bad = read_state(inst)
    if not state:
        raise RuntimeError("checkpoint refused: no commandable device could be read")
    blob = _canon(state)
    h = hashlib.sha256(blob.encode()).hexdigest()[:16]
    d = _dir(inst.twin)
    obj = d / "objects" / h[:2] / f"{h}.json"
    fresh = not obj.exists()
    if fresh:
        home.atomic_write(obj, blob)
    ent = {"id": "cp_" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S") + "_" + secrets.token_hex(2), "utc": _utc(), "label": str(label)[:200], "kind": kind, "state": h, "n": len(state)}
    if tool:
        ent["tool"] = tool
    if args:
        a = json.dumps(args, default=str, separators=(",", ":"))
        ent["args"] = a if len(a) <= 300 else a[:300] + "..."
    if scan:
        ent["scan"] = scan
    if bad:
        ent["unreadable"] = bad
    d.mkdir(parents=True, exist_ok=True)
    with open(d / "index.jsonl", "a") as f:
        f.write(json.dumps(ent, separators=(",", ":")) + "\n")
    try:                                                          # the values are device readbacks too: let the history see them
        history.record({inst.writable_controls[n][1]: v for n, v in state.items()}, "c", bl=inst.twin)
    except Exception:
        pass
    return {**ent, "new_state": fresh}


def list_all(bl=None, limit=200):
    """Newest first."""
    f = _dir(bl) / "index.jsonl"
    out = []
    try:
        for ln in f.read_text().splitlines():
            try:
                out.append(json.loads(ln))
            except ValueError:
                continue
    except OSError:
        pass
    return out[::-1][:int(limit)]


def get(cid, bl=None):
    """(entry, state) of a checkpoint id."""
    for e in list_all(bl, 10 ** 9):
        if e["id"] == cid:
            try:
                return e, json.loads((_dir(bl) / "objects" / e["state"][:2] / f"{e['state']}.json").read_text())
            except (OSError, ValueError) as ex:
                raise KeyError(f"checkpoint {cid}: its state file is missing or damaged ({ex})")
    raise KeyError(f"unknown checkpoint {cid!r}")


def diff(inst, cid):
    """Per control: saved value, current value, whether a restore would move it. Reads only."""
    e, state = get(cid, inst.twin)
    rows = []
    for name, saved in state.items():
        if name not in inst.writable_controls:
            rows.append({"control": name, "saved": saved, "now": None, "move": False, "why": "not commandable here"})
            continue
        try:
            now = float(inst.ctl(name))
        except Exception as ex:
            rows.append({"control": name, "saved": saved, "now": None, "move": False, "why": f"unreadable: {ex}"})
            continue
        rows.append({"control": name, "saved": saved, "now": round(now, 6), "move": abs(now - saved) > RESTORE_TOL, "why": None})
    return e, rows


def restore(inst, cid, apply=False):
    """Plan (apply=False) or perform (apply=True) the return of the devices to checkpoint `cid`. Raises MoveRefused for the WHOLE restore if any needed move fails a check."""
    from .instrument.hardware import MoveRefused, NotArmed
    e, rows = diff(inst, cid)
    todo = [r for r in rows if r["move"]]
    blockers = []
    for r in todo:
        try:
            with inst.long_moves():                      # a restore is a person-approved return to a saved state: no per-command travel limit
                inst.vet(r["control"], r["saved"])
        except (MoveRefused, NotArmed) as ex:
            blockers.append(f"{r['control']}: {ex}")
    plan = {"checkpoint": e, "moves": [{k: r[k] for k in ("control", "saved", "now")} for r in todo], "unchanged": sum(1 for r in rows if not r["move"] and not r["why"]),
            "skipped": [{"control": r["control"], "why": r["why"]} for r in rows if r["why"]], "blockers": blockers, "applied": False}
    if not apply:
        return plan
    if blockers:
        raise MoveRefused(f"restore of {cid} refused before anything moved: {blockers}")
    if not todo:
        return {**plan, "applied": True, "note": "every device is already at its saved value"}
    with inst.plan("checkpoint_restore"):                  # one plan at a time: a restore never interleaves with a running scan
        before = create(inst, f"before restore of {cid}", "before-restore", tool="checkpoint_restore", args={"from": cid})
        done = []
        err = None
        try:
            for r in todo:
                with inst.long_moves():
                    inst.set(r["control"], r["saved"])
                done.append(r["control"])
        except BaseException as ex:
            err = ex
        after = create(inst, f"after restore of {cid}" + (f" (STOPPED: {type(err).__name__})" if err else ""), "after-restore", tool="checkpoint_restore", args={"from": cid})
        if err:
            raise MoveRefused(f"restore of {cid} stopped after {done}: {err}. Checkpoints: before {before['id']}, after {after['id']}") from err
    return {**plan, "applied": True, "moved": done, "before": before["id"], "after": after["id"]}


@contextmanager
def around(inst, tool, args=None, label=None):
    """Checkpoint before and after a scan (the after one is taken even if the scan fails, and says so). Yields {'scan', 'before', 'after'} ('after' is filled on exit)."""
    scan = "scan_" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S") + "_" + secrets.token_hex(2)
    lab = label or tool
    info = {"scan": scan, "before": create(inst, f"before {lab}", "before-scan", tool, args, scan)["id"], "after": None}
    err = None
    try:
        yield info
    except BaseException as ex:
        err = ex
        raise
    finally:
        try:
            info["after"] = create(inst, f"after {lab}" + (f" (ABORTED: {type(err).__name__})" if err else ""), "after-scan", tool, args, scan)["id"]
        except Exception:
            pass
