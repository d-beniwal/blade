"""TEMPORARY 'Pending' checks: things to look at on the real beamline whose answers settle open questions in BLADE's records.

  beamline_twins/<bl>/pending_items.json   the questions (tracked in git; no values): what to check, where to look, the form fields, and how an answer is applied
  ~/.blade/beamlines/<bl>/pending/answers.json   what the person typed in the /pending page (+ the result of each apply); stays on that machine; export/import moves it
  beamline_twins/<bl>/field_notes.json     facts that were recorded (written by `apply`), tracked

Flow: the person fills the form on the beamline (GUI tab Pending, or `blade pending answer`), exports the answers if the work is done elsewhere; then `blade pending apply [--dry-run]`
(run by the maintainer / the agent) validates each answer, edits the records through a small fixed set of HANDLERS, and marks the item resolved / needs-action / noted. Nothing here
touches the beamline, the access list or the real-mode gate; the handlers only edit twin JSON files in the repo (shown as a diff before commit). Remove the tab (nav.TABS) when empty."""
from __future__ import annotations
import json, os, re, threading
from datetime import datetime, timezone
from pathlib import Path
from . import home, paths

_LOCK = threading.RLock()
_NAME = re.compile(r"^[A-Za-z0-9_:\-]+$")


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _twin(twin=None):
    if twin:
        return twin
    from . import beamline
    return beamline.twin()


def items_file(twin=None):
    return paths.TWINS_DIR / _twin(twin) / "pending_items.json"


def notes_file(twin=None):
    return paths.TWINS_DIR / _twin(twin) / "field_notes.json"


def answers_file(twin=None):
    d = home.beamline_dir(_twin(twin), "pending")
    d.mkdir(parents=True, exist_ok=True)
    return d / "answers.json"


def _wjson(f, doc):
    tmp = f.with_name(f.name + ".tmp")
    tmp.write_text(json.dumps(doc, indent=1, ensure_ascii=False) + "\n")
    os.replace(tmp, f)


def items(twin=None):
    try:
        return json.loads(items_file(twin).read_text())["items"]
    except FileNotFoundError:
        return []


def _store(twin=None):
    f = answers_file(twin)
    try:
        d = json.loads(f.read_text())
        if isinstance(d.get("answers"), dict) and isinstance(d.get("results"), dict):
            return d
    except (FileNotFoundError, ValueError):
        pass
    return {"schema": 1, "answers": {}, "results": {}}


def _clean(item, values):
    """Typed, bounded values for the item's fields; unknown keys dropped; raises ValueError naming the field."""
    out = {}
    for fd in item["fields"]:
        k, t = fd["key"], fd.get("type", "text")
        raw = values.get(k)
        if raw is None or str(raw).strip() == "":
            if fd.get("required"):
                raise ValueError(f"'{fd['label']}' is required")
            continue
        s = str(raw).strip()
        if len(s) > 4000:
            raise ValueError(f"'{fd['label']}' is too long")
        if t == "number":
            try:
                v = float(s)
            except ValueError:
                raise ValueError(f"'{fd['label']}' must be a number") from None
            if v != v or v in (float("inf"), float("-inf")):
                raise ValueError(f"'{fd['label']}' must be finite")
            out[k] = v
        elif t in ("choice", "yesno"):
            opts = fd.get("options") or (["yes", "no"] if t == "yesno" else [])
            if opts and s not in opts and not fd.get("free"):
                raise ValueError(f"'{fd['label']}' must be one of {opts}")
            out[k] = s
        else:
            out[k] = s
    return out


def answer(item_id, values, twin=None, by="gui"):
    """Store the person's values for an item (replaces earlier ones and clears its result so `apply` runs again)."""
    it = next((i for i in items(twin) if i["id"] == item_id), None)
    if it is None:
        raise ValueError(f"unknown pending item {item_id!r}")
    vals = _clean(it, values or {})
    with _LOCK:
        st = _store(twin)
        st["answers"][item_id] = {"values": vals, "utc": _now(), "by": by}
        st["results"].pop(item_id, None)
        _wjson(answers_file(twin), st)
    return {"id": item_id, "values": vals}


def state(twin=None):
    st = _store(twin)
    rows, counts = [], {"open": 0, "answered": 0, "resolved": 0, "needs-action": 0, "noted": 0}
    for it in items(twin):
        a, r = st["answers"].get(it["id"]), st["results"].get(it["id"])
        s = r["status"] if r else ("answered" if a else "open")
        counts[s] = counts.get(s, 0) + 1
        rows.append({**it, "answer": a, "result": r, "status": s})
    return {"items": rows, "counts": counts, "answers_file": str(answers_file(twin))}


def export(twin=None):
    st = _store(twin)
    return {"schema": 1, "beamline": _twin(twin), "exported": _now(), "answers": st["answers"]}


def import_answers(doc, twin=None):
    if not isinstance(doc, dict) or not isinstance(doc.get("answers"), dict):
        raise ValueError("not an exported answers file")
    n, bad = 0, []
    for k, a in doc["answers"].items():
        try:
            answer(k, (a or {}).get("values") or {}, twin, by="import")
            n += 1
        except ValueError as e:
            bad.append(f"{k}: {e}")
    return {"imported": n, "refused": bad}


# ------------------------------------------------------------------------------------------------------------------------------------- handlers
def _jload(f):
    return json.loads(Path(f).read_text())


def _jsave(f, doc, dry):
    if not dry:
        _wjson(Path(f), doc)


def _h_ic_preamp(it, v, twin, dry):
    """Set the preamp record of an ion chamber in pv_map.json (the chamber's gain read-out)."""
    rec = v.get("record", "")
    if not _NAME.match(rec):
        return {"status": "needs-action", "message": f"'{rec}' is not a record name (letters, digits, _ : - only)"}
    f = paths.TWINS_DIR / _twin(twin) / "pv_map.json"
    d = _jload(f)
    ic = it["apply"]["ic"]
    g = next((g for g in d["elements"][ic]["groups"] if g.get("type") == "ic_readout"), None)
    if g is None:
        return {"status": "needs-action", "message": f"{ic} has no ic_readout group in pv_map.json"}
    old = (g.get("preamp") or {}).get("record")
    if old == rec:
        return {"status": "resolved", "message": f"{ic} preamp is {rec}: already what the twin says; confirmed on the beamline", "changes": []}
    g["preamp"] = {**(g.get("preamp") or {}), "record": rec}
    g["preamp_confirmed"] = f"{_now()[:10]}: read on the beamline (pending item {it['id']}); was {old}"
    _jsave(f, d, dry)
    return {"status": "resolved", "message": f"{ic} preamp record {old} -> {rec}", "changes": [f"{f.name}: elements.{ic} preamp.record {old} -> {rec}"]}


def _parse_names(text):
    out = {}
    for ln in str(text or "").splitlines():
        m = re.match(r"^\s*(?:ch(?:annel)?\s*)?(\d{1,2})\s*[:=\s,]\s*(\S+)", ln, re.I)
        if m:
            out[int(m.group(1))] = m.group(2)
    return out


def _expected_prefix(ic):
    m = re.match(r"^ic([BCE])(\d+)$", ic)
    return f"IC{m.group(2)}_{m.group(1)}" if m else None


def _h_ic_channels(it, v, twin, dry):
    """Compare typed scaler channel names with the ion-chamber table (name IC<n>_<hutch>...); move a chamber to the channel whose name matches."""
    names = _parse_names(v.get("names"))
    if not names:
        return {"status": "needs-action", "message": "no 'channel name' lines could be read (write one per line, e.g. '3 IC1_B_HEM')"}
    rec = it["apply"]["scaler"]
    f = paths.TWINS_DIR / _twin(twin) / "pv_map.json"
    d = _jload(f)
    changes, problems, ok = [], [], []
    for ic, e in d["elements"].items():
        g = next((g for g in e.get("groups", []) if g.get("type") == "ic_readout" and (g.get("scaler") or {}).get("record") == rec), None)
        pre = _expected_prefix(ic)
        if g is None or pre is None:
            continue
        cur = int(g["scaler"]["channel"])
        hits = [c for c, n in names.items() if n.upper().startswith(pre.upper() + "_") or n.upper() == pre.upper()]
        if cur in hits and len(hits) == 1:
            ok.append(ic)
        elif len(hits) == 1:
            g["scaler"]["channel"] = hits[0]
            g["readback"]["pv"] = f"{rec}.S{hits[0]}"
            g["readback"]["what"] = f"counts, scaler channel {hits[0]}"
            changes.append(f"{f.name}: {ic} scaler channel {cur} -> {hits[0]} (channel name '{names[hits[0]]}')")
        elif not hits:
            problems.append(f"{ic}: no channel is named {pre}_... (the table says channel {cur}, which is named {names.get(cur, 'not given')!r})")
        else:
            problems.append(f"{ic}: channels {hits} all look like {pre}_...")
    if changes:
        _jsave(f, d, dry)
        if not dry:
            from .instrument import pvmap
            pvmap._load_ics.cache_clear()
    st = "needs-action" if problems else "resolved"
    return {"status": st, "message": f"{len(ok)} chamber(s) confirmed, {len(changes)} moved, {len(problems)} unresolved" + ("".join("; " + p for p in problems)), "changes": changes}


def _h_und_gap(it, v, twin, dry):
    """Map und.gap to the read-only undulator gap PV if the typed PV value agrees with the panel."""
    pv, panel = v.get("pv_value"), v.get("panel_value")
    if pv is None or panel is None:
        return {"status": "needs-action", "message": "both the PV value and the panel value are needed"}
    if abs(pv - panel) > 0.02:
        return {"status": "needs-action", "message": f"PV {pv} mm and panel {panel} mm differ by {abs(pv - panel):.3f} mm (> 0.02): not the same quantity; mapping NOT added"}
    f = paths.TWINS_DIR / _twin(twin) / "control_pv_map.json"
    d = _jload(f)
    if "und.gap" in d["controls"] and d["controls"]["und.gap"].get("status") == "verified":
        return {"status": "resolved", "message": "und.gap is already mapped and verified", "changes": []}
    d["controls"]["und.gap"] = {"pv": "S01ID:DSID:GapM", "field": "VAL", "unit": "mm", "status": "verified", "scale": 1.0, "offset": 0.0,
                                "source": "mpe_bluesky s1ida_motors.py Undulator1IDRO.gap = EpicsSignalRO('S01ID:DSID:GapM.VAL'); file_control_map.json instrument/InsertionDevice/IDGap",
                                "note": f"READ-ONLY measured gap (no setpoint PV known, not a motor record: never commandable). Confirmed on the beamline {_now()[:10]}: PV {pv} mm = panel {panel} mm (pending item {it['id']})."}
    _jsave(f, d, dry)
    return {"status": "resolved", "message": f"und.gap mapped to S01ID:DSID:GapM.VAL (PV {pv} = panel {panel} mm)", "changes": [f"{f.name}: added und.gap (verified, identity, read-only)"]}


def _h_motor_facts(it, v, twin, dry):
    """Check what the record says against what BLADE requires (units, soft limits set, velocity > 0); nothing is edited."""
    ap = it["apply"]
    want = ap["unit"]
    probs = []
    egu = str(v.get("egu", "")).strip().lower()
    if not egu.startswith(want):
        probs.append(f"EGU is '{egu}', BLADE needs '{want}'")
    lo, hi = v.get("llm"), v.get("hlm")
    if lo is None or hi is None or not hi > lo:
        probs.append(f"soft limits LLM={lo}, HLM={hi} are not set: BLADE refuses to move a motor without them - set them on the record (staff)")
    if not (v.get("velo") or 0) > 0:
        probs.append("VELO must be > 0 (BLADE bounds the run time with it)")
    note = f"{ap['control']} ({ap['record']}): EGU {egu or '?'}, limits [{lo}, {hi}], VELO {v.get('velo')}, ACCL {v.get('accl')}"
    _note(it, v, twin, dry)
    if probs:
        return {"status": "needs-action", "message": note + " -> " + "; ".join(probs), "changes": [] if dry else ["field_notes.json: recorded"]}
    return {"status": "resolved", "message": note + " -> fine for BLADE", "changes": [] if dry else ["field_notes.json: recorded"]}


def _note(it, v, twin, dry):
    if dry:
        return
    f = notes_file(twin)
    try:
        d = json.loads(f.read_text())
    except (FileNotFoundError, ValueError):
        d = {"schema": 1, "note": "Facts read on the real beamline and typed into BLADE's Pending tab (blade/pending.py); newest value per item id.", "notes": {}}
    d["notes"][it["id"]] = {"title": it["title"], "utc": _now(), "values": v}
    _wjson(f, d)


def _h_record_fact(it, v, twin, dry):
    """Keep the values as a dated fact in field_notes.json (informational: they settle a question for the maintainer, no record is rewritten)."""
    if not v:
        return {"status": "needs-action", "message": "nothing was entered"}
    bad = [k for k, x in v.items() if str(x).strip().lower() in ("no", "n") and it["apply"].get("no_is_problem")]
    _note(it, v, twin, dry)
    if bad:
        return {"status": "needs-action", "message": f"answered 'no' for {bad}: " + it["apply"].get("no_means", "needs a look"), "changes": [] if dry else ["field_notes.json: recorded"]}
    return {"status": "noted", "message": "recorded in field_notes.json", "changes": [] if dry else ["field_notes.json: recorded"]}


HANDLERS = {"ic_preamp": _h_ic_preamp, "ic_channels": _h_ic_channels, "und_gap": _h_und_gap, "motor_facts": _h_motor_facts, "record_fact": _h_record_fact}


def apply(twin=None, dry_run=False, only=None):
    """Apply every answered item that has no result yet (or `only` ids). Returns [{id, status, message, changes}]; dry_run edits nothing and stores nothing."""
    out = []
    with _LOCK:
        st = _store(twin)
        for it in items(twin):
            if only and it["id"] not in only:
                continue
            a = st["answers"].get(it["id"])
            if not a or (it["id"] in st["results"] and not only):
                continue
            h = HANDLERS.get(it["apply"]["handler"])
            if h is None:
                res = {"status": "needs-action", "message": f"no handler {it['apply']['handler']!r}"}
            else:
                try:
                    res = h(it, a["values"], twin, dry_run)
                except Exception as e:                                      # a bad answer must not stop the other items
                    res = {"status": "needs-action", "message": f"{type(e).__name__}: {e}"}
            res.setdefault("changes", [])
            res["utc"] = _now()
            out.append({"id": it["id"], **res})
            if not dry_run:
                st["results"][it["id"]] = res
        if not dry_run:
            _wjson(answers_file(twin), st)
    return out


def main(argv):
    cmd = argv[0] if argv else "list"
    if cmd == "list":
        s = state()
        for r in s["items"]:
            print(f"{r['status']:12} {r['id']:26} {r['title']}")
        print(s["counts"], "answers:", s["answers_file"])
    elif cmd == "apply":
        for r in apply(dry_run="--dry-run" in argv):
            print(f"{r['status']:12} {r['id']:26} {r['message']}")
            for c in r["changes"]:
                print("             ", c)
    elif cmd == "export":
        print(json.dumps(export(), indent=1))
    elif cmd == "import" and len(argv) > 1:
        print(json.dumps(import_answers(json.loads(Path(argv[1]).read_text()))))
    else:
        print("blade pending [list | apply [--dry-run] | export | import FILE]")
        return 2
    return 0
