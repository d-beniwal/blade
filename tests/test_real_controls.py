"""REAL-mode manual controls of the Virtual Beamline page + live Devices page (fake motors, no hardware).
Run: python -I tests/test_real_controls.py
 1. SIMULATION: /api/real/* refused; the page ships the REAL control wiring
 2. REAL: /api/real/controls lists mapped controls (commandable, tick, value); refresh reads RBVs and the Devices page shows them as live
 3. /api/real/set moves ONE ticked motor through the gated path, returns the readback, and the Devices page value follows
 4. un-ticked device, read-only control, unmapped control, non-number and missing header are refused and nothing moves
 5. soft-limit / travel-limit refusals come back as 409 with the reason, and the Devices page still shows the true position
 6. a move made outside the page (inst.set, like an MCP tool) also updates the Devices page; a new sync clears the live overlay"""
import json, os, sys, tempfile, threading, urllib.request, urllib.error
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT)); sys.path.insert(0, str(ROOT / "tests"))
os.environ["BLADE_RUNS"] = tempfile.mkdtemp(); os.environ["BLADE_DEVICES"] = tempfile.mkdtemp()
os.environ["BLADE_HOME"] = tempfile.mkdtemp(); os.environ["BLADE_TRACK_S"] = "0"
import pin_real_harness as P
from blade import mode, access, devices
from blade.gui import H, _Server

srv = _Server(("127.0.0.1", 0), H)
threading.Thread(target=srv.serve_forever, daemon=True).start()
base = f"http://127.0.0.1:{srv.server_address[1]}"


def call(path, body=None, hdr=True):
    h = {"Content-Type": "application/json"}
    if hdr:
        h["X-Blade-Edit"] = "1"
    req = urllib.request.Request(base + path, data=None if body is None else json.dumps(body).encode(), method="GET" if body is None else "POST", headers=h)
    try:
        r = urllib.request.urlopen(req)
        return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())

# ---- 1
st, r = call("/api/real/controls"); assert st == 409, (st, r)
st, r = call("/api/real/set", {"name": "samE.y", "value": 1.0}); assert st == 409, (st, r)
html = (ROOT / "blade" / "vbl.html").read_text()
assert "/api/real/set" in html and "data-ctl" in html or "dataset.ctl" in html
print("1 ok")

# ---- 2
inst, sim, motors = P.build("ready_for_pin")
st, r = call("/api/real/controls"); assert st == 200 and r["armed"], r
C = r["controls"]
assert C["samE.y"]["commandable"] and C["samE.y"]["allowed"] and C["samE.y"]["value"] is None
st, r = call("/api/real/refresh", {}); assert st == 200 and r["read"] > 0, r
y0 = r["controls"]["samE.y"]["value"]; rec = r["controls"]["samE.y"]["record"]
assert y0 is not None and abs(y0 - sim.ctl("samE.y")) < 1e-6
st, d = call("/api/devices/state")
row = [x for c in d["categories"] for x in c["devices"] if x["pv"] == rec][0]
assert row.get("live") and abs(row["value"] - y0) < 1e-6, row
print("2 ok", rec, y0)

# ---- 3
tgt = y0 + 0.5
st, r = call("/api/real/set", {"name": "samE.y", "value": tgt}); assert st == 200, r
assert abs(r["readback"] - tgt) < 0.01 and abs(sim.ctl("samE.y") - tgt) < 0.01, r
st, d = call("/api/devices/state")
row = [x for c in d["categories"] for x in c["devices"] if x["pv"] == rec][0]
assert abs(row["value"] - tgt) < 0.01, row
st, r = call("/api/real/controls"); assert abs(r["controls"]["samE.y"]["value"] - tgt) < 0.01
print("3 ok")

# ---- 4
before = sim.ctl("samE.y")
f = access._file(); data = json.loads(f.read_text()); data["allowed"][rec] = False; f.write_text(json.dumps(data))
st, r = call("/api/real/set", {"name": "samE.y", "value": before + 0.2}); assert st == 409 and "tick" in json.dumps(r).lower() or st == 409, r
assert abs(sim.ctl("samE.y") - before) < 1e-9, "moved an un-ticked device"
data["allowed"][rec] = True; f.write_text(json.dumps(data))
st, r = call("/api/real/set", {"name": "hem.energy", "value": 10.0}); assert st == 409, r
st, r = call("/api/real/set", {"name": "nonsense.x", "value": 1.0}); assert st == 409, r
st, r = call("/api/real/set", {"name": "samE.y", "value": "abc"}); assert st == 409, r
st, r = call("/api/real/set", {"name": "samE.y", "value": before + 0.1}, hdr=False); assert st == 403, (st, r)
assert abs(sim.ctl("samE.y") - before) < 1e-9
print("4 ok")

# ---- 5
st, r = call("/api/real/set", {"name": "samE.y", "value": before + 40.0}); assert st == 409, r
assert abs(sim.ctl("samE.y") - before) < 1e-9
st, d = call("/api/devices/state")
row = [x for c in d["categories"] for x in c["devices"] if x["pv"] == rec][0]
assert abs(row["value"] - before) < 0.01
print("5 ok", r["error"][:80])

# ---- 6
inst.set("samE.y", before + 0.3)                            # as an MCP tool would
st, d = call("/api/devices/state")
row = [x for c in d["categories"] for x in c["devices"] if x["pv"] == rec][0]
assert abs(row["value"] - (before + 0.3)) < 0.01 and row.get("live"), row
devices.clear_live()
assert devices.live() == {}
print("6 ok")

# ---- 7: the camera view is the REAL camera stream in REAL mode (one read-only GET per request, no waiting for new frames)
import urllib.request
calls = []
orig = inst._grab_fn
inst._grab_fn = lambda cam: (calls.append(cam), orig(cam))[1]
png = urllib.request.urlopen(base + "/api/vbl/frame?camera=gh1&bin=2&auto=1").read()
assert png[:8] == b"\x89PNG\r\n\x1a\n" and calls == ["gh1"], (png[:8], calls)
st, pr = call("/api/vbl/projections", {"camera": "gh1", "bin": 4}); assert st == 200 and pr["cols_n"] > 10 and calls == ["gh1", "gh1"], (st, str(pr)[:200])
st, pf = call("/api/vbl/profile", {"camera": "gh1", "bin": 4, "x0": .2, "y0": .2, "x1": .6, "y1": .6, "direction": "h"}); assert st == 200 and pf["n"] > 3, str(pf)[:200]
try:
    urllib.request.urlopen(base + "/api/vbl/frame?camera=nope&bin=2")
    raise SystemExit("unknown real camera accepted")
except urllib.error.HTTPError as e:
    assert e.code == 400 and b"not a camera" in e.read()
print("7 ok (real camera frames)")
print("PASS")
