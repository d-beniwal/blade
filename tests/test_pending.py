"""The temporary Pending tab: items, answers, validation, apply handlers (on a COPY of the twin), export/import, the GUI page and endpoints, the read gate for the gap PV.
Run: python -I tests/test_pending.py"""
import json, os, shutil, sys, tempfile, threading, urllib.request, urllib.error
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
tw = Path(tempfile.mkdtemp()); shutil.copytree(ROOT / "beamline_twins" / "1-ID", tw / "1-ID")
os.environ["BLADE_TWINS_DIR"] = str(tw); os.environ["BLADE_HOME"] = tempfile.mkdtemp(); os.environ["BLADE_TRACK_S"] = "0"
os.environ["BLADE_RUNS"] = tempfile.mkdtemp(); os.environ["BLADE_DEVICES"] = tempfile.mkdtemp()
from blade import pending, nav
from blade.instrument import pvmap
from blade.instrument.readonly import validate_pv, ReadOnlyViolation
T = "1-ID"
J = lambda n: json.loads((tw / T / n).read_text())

# 1. the item list is well formed and every item has a handler
its = pending.items(T)
ids = [i["id"] for i in its]
assert len(its) >= 12 and len(set(ids)) == len(ids)
for i in its:
    assert i["apply"]["handler"] in pending.HANDLERS, i["id"]
    keys = [f["key"] for f in i["fields"]]
    assert len(set(keys)) == len(keys) and i["why"] and i["where"], i["id"]
assert pending.state(T)["counts"]["open"] == len(its)
print("PASS %d items, ids unique, every handler exists" % len(its))

# 2. validation
for bad in (("nope", {}), ("und-gap", {"pv_value": "abc", "panel_value": "1"}), ("und-gap", {"pv_value": "1"}), ("scaler-autocount", {"s1_auto": "maybe"})):
    try:
        pending.answer(bad[0], bad[1], T); raise AssertionError(bad)
    except ValueError:
        pass
assert pending.state(T)["counts"]["answered"] == 0
print("PASS bad answers refused (unknown item, non-number, missing required, not yes/no)")

# 3. preamp handler: dry run changes nothing; apply edits pv_map.json and the loader sees it
pending.answer("icB3-preamp", {"record": "1id:A2"}, T)
before = (tw / T / "pv_map.json").read_text()
r = pending.apply(T, dry_run=True)
assert r[0]["status"] == "resolved" and (tw / T / "pv_map.json").read_text() == before and pending.state(T)["counts"]["resolved"] == 0
r = pending.apply(T)
assert r[0]["status"] == "resolved" and "1id:A3 -> 1id:A2" in r[0]["message"]
pvmap._load_ics.cache_clear()
assert pvmap.load_ics(T)["icB3"].preamp == "1id:A2"
assert pending.apply(T) == []                                   # already applied: nothing to do
pending.answer("icB2-preamp", {"record": "bad name!"}, T)
assert pending.apply(T)[0]["status"] == "needs-action"
print("PASS preamp: dry run edits nothing, apply edits pv_map.json (loader sees it), a bad record name is refused")

# 4. channel names: matching names confirm; a swapped pair moves the chambers; a missing name stays open
ics = {k: v for k, v in pvmap.load_ics(T).items() if v.scaler == "1id:S1:scaler1"}
def pre(ic): return "IC%s_%s" % (ic[3:], ic[2])
lines = {v.channel: pre(k) + "_x" for k, v in ics.items()}
pending.answer("scaler1-names", {"names": "\n".join("%d %s" % kv for kv in lines.items())}, T)
r = pending.apply(T, only=["scaler1-names"])[0]
assert r["status"] == "resolved" and not r["changes"], r
a, b = ics["icB1"].channel, ics["icB2"].channel
lines[a], lines[b] = lines[b], lines[a]
pending.answer("scaler1-names", {"names": "\n".join("%d %s" % kv for kv in lines.items())}, T)
r = pending.apply(T, only=["scaler1-names"])[0]
pvmap._load_ics.cache_clear()
now = pvmap.load_ics(T)
assert r["status"] == "resolved" and len(r["changes"]) == 2 and now["icB1"].channel == b and now["icB2"].channel == a, r
lines.pop(now["icB3"].channel)
pending.answer("scaler1-names", {"names": "\n".join("%d %s" % kv for kv in lines.items())}, T)
r = pending.apply(T, only=["scaler1-names"])[0]
assert r["status"] == "needs-action" and "icB3" in r["message"], r
print("PASS scaler channel names: confirmed, moved to the matching channel, unresolved when a name is missing")

# 5. undulator gap: disagreeing values add nothing; agreeing values add a read-only verified mapping the gate can read
pending.answer("und-gap", {"pv_value": "10.5", "panel_value": "10.0"}, T)
assert pending.apply(T, only=["und-gap"])[0]["status"] == "needs-action" and "und.gap" not in J("control_pv_map.json")["controls"]
pending.answer("und-gap", {"pv_value": "10.012", "panel_value": "10.012"}, T)
r = pending.apply(T, only=["und-gap"])[0]
assert r["status"] == "resolved", r
pvmap._load_controls.cache_clear()
e = pvmap.load_controls(T)["und.gap"]
assert e.usable and e.pv_name == "S01ID:DSID:GapM.VAL" and e.scale == 1.0 and e.offset == 0.0
from blade import devices
assert e.pv not in {d["id"] for d in devices.inventory(T)["devices"] if d["kind"] == "motor"}      # not a motor record: never commandable
from blade.instrument.hardware import GENERIC_EXCLUDED
assert "und.gap".startswith(GENERIC_EXCLUDED)
validate_pv("S01ID:DSID:GapM.VAL")
for bad in ("S01ID:DSID:GapS.VAL", "1ide1:m34.VAL", "S01ID:DSID:GapM.STOP"):
    try:
        validate_pv(bad); raise AssertionError(bad)
    except ReadOnlyViolation:
        pass
print("PASS und.gap: disagreeing values refused; agreeing -> verified read-only mapping; gate reads exactly that PV, no other .VAL")

# 6. motor facts, record_fact
pending.answer("motor-samE.x", {"egu": "mm", "llm": "0", "hlm": "0", "velo": "1"}, T)
r = pending.apply(T, only=["motor-samE.x"])[0]
assert r["status"] == "needs-action" and "soft limits" in r["message"]
pending.answer("motor-samE.x", {"egu": "mm", "llm": "-5", "hlm": "30", "velo": "0.5", "accl": "0.2"}, T)
assert pending.apply(T, only=["motor-samE.x"])[0]["status"] == "resolved"
pending.answer("scaler-autocount", {"s1_auto": "no", "s1_time": "1"}, T)
assert pending.apply(T, only=["scaler-autocount"])[0]["status"] == "needs-action"
pending.answer("hem-axes", {"m1": "Th1", "m8": "Z2"}, T)
assert pending.apply(T, only=["hem-axes"])[0]["status"] == "noted"
n = J("field_notes.json")["notes"]
assert n["hem-axes"]["values"]["m8"] == "Z2" and "motor-samE.x" in n
print("PASS motor facts (unset soft limits flagged), yes/no problems flagged, facts recorded in field_notes.json")

# 7. export / import round trip into a fresh home
doc = pending.export(T)
os.environ["BLADE_HOME"] = tempfile.mkdtemp()
assert pending.state(T)["counts"]["answered"] == 0
r = pending.import_answers(doc, T)
assert r["imported"] == len(doc["answers"]) and not r["refused"] and pending.state(T)["counts"]["answered"] == len(doc["answers"])
print("PASS export/import: %d answers moved to a fresh home, results cleared so apply runs again" % r["imported"])

# 8. GUI: the tab, the page, the endpoints (header-guarded; preview stores nothing)
assert any(t[0] == "pending" for t in nav.TABS)
from blade.gui import H, _Server
srv = _Server(("127.0.0.1", 0), H)
threading.Thread(target=srv.serve_forever, daemon=True).start()
base = "http://127.0.0.1:%d" % srv.server_address[1]
def call(path, body=None, hdr=True):
    h = {"Content-Type": "application/json"}
    if hdr:
        h["X-Blade-Edit"] = "1"
    rq = urllib.request.Request(base + path, data=None if body is None else json.dumps(body).encode(), method="GET" if body is None else "POST", headers=h)
    try:
        x = urllib.request.urlopen(rq); return x.status, x.read()
    except urllib.error.HTTPError as ex:
        return ex.code, ex.read()
st, b = call("/pending")
assert st == 200 and b"Pending checks" in b and b'id="bmode"' in b and b"/pending" in b
st, b = call("/api/pending"); S = json.loads(b)
assert st == 200 and len(S["items"]) == len(its)
assert call("/api/pending/answer", {"id": "und-gap", "values": {"pv_value": "1", "panel_value": "1"}}, hdr=False)[0] == 403
st, b = call("/api/pending/answer", {"id": "und-gap", "values": {"pv_value": "abc", "panel_value": "1"}}); assert st == 400
st, b = call("/api/pending/answer", {"id": "icC5", "values": {"channel": "16", "preamp": "1idc:A5"}}); assert st == 200
st, b = call("/api/pending/preview", {}); P = json.loads(b)
assert st == 200 and any(x["id"] == "icC5" for x in P["results"])
assert not pending._store(T)["results"].get("icC5"), "preview stored a result"
assert call("/api/pending/export")[0] == 200
print("PASS GUI: /pending page + tab, header-guarded endpoints, preview changes nothing")
print("pending OK")
