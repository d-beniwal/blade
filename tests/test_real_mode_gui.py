"""REAL BEAMLINE mode in the GUI + Sync & Loop on the real devices - with the FAKE control system of tests/test_real_mode.py (no network, no EPICS).
Run: python -I tests/test_real_mode_gui.py
 1. every page carries the mode switch; /api/mode starts in SIMULATION; the switch endpoints need the local-only header; the real read is refused in SIMULATION
 2. REAL mode (injected fake instrument): /api/loop/read reads the devices, syncs a model, compares, saves a snapshot; /api/loop/propose returns a proposal as data
 3. in REAL mode the VBL page's commanding endpoints are refused (it shows the simulator); switching back restores them
 4. a read-only EpicsReader created while REAL mode is active does not install pyepics' write tripwire; after the switch back it does"""
import json, os, sys, tempfile, threading, types, urllib.request, urllib.error
from dataclasses import replace
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
os.environ["BLADE_RUNS"] = tempfile.mkdtemp(); os.environ["BLADE_DEVICES"] = tempfile.mkdtemp()
os.environ.setdefault("BLADE_HOME", tempfile.mkdtemp()); os.environ.setdefault("BLADE_TRACK_S", "0")
from blade import mode, config as cfg
from blade.gui import H, _Server
from blade.instrument.hardware import EpicsInstrument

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
        return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()
j = lambda b: json.loads(b)

# ---- 1
for pg in ("/vbl", "/loop", "/physics", "/kb", "/twin"):
    st, b = call(pg)
    assert st == 200 and b'id="bmode"' in b and b'blade-mode-js' in b, pg
assert j(call("/api/mode")[1])["mode"] == "SIMULATION"
st, b = call("/api/mode/set", {"mode": "real", "confirm": "REAL BEAMLINE"}, hdr=False)
assert st == 403 and "header" in j(b)["error"], (st, b)
st, b = call("/api/mode/set", {"mode": "real", "confirm": "yes"})
assert st == 400 and "confirm" in j(b)["error"] and mode.current() == "SIMULATION"
st, b = call("/api/loop/read", {})
assert st == 400 and "not active" in j(b)["error"]
print("PASS every page has the mode switch; SIMULATION by default; the switch needs the local header and the typed confirmation; real read refused in SIMULATION")

# ---- 2: a fake real instrument, armed through the mode module (the HTTP route cannot inject one)
import fake_control_system as F               # fake control system (tests/fake_control_system.py)
w, inst = F.build_verified()
mode.set_mode("real", confirm="REAL BEAMLINE", instrument=inst)
assert j(call("/api/mode")[1])["mode"] == "REAL BEAMLINE"
st, b = call("/api/loop/read", {})
R = j(b)
assert st == 200 and R["rows"] and R["saved"].startswith("snapshot_") and "sync" in R and "compare" in R, (st, R if st == 200 else b)
verified = {r["control"] for r in R["rows"] if r["usable"]}
assert verified >= set(inst.writable_controls), verified
assert (Path(os.environ["BLADE_RUNS"]) / "loop" / "snapshots" / R["saved"]).is_file()
assert all(r["model"] is None or isinstance(r["model"], float) for r in R["rows"])
st, b = call("/api/loop/propose", {})
P = j(b)
assert st == 200 and "proposal" in P and P["snapshot"] == R["saved"] and "PROPOSAL ONLY" in P["note"], (st, b[:300])
assert not any(m.moves for m in w.motors.values()), "reading or proposing moved a motor"
print(f"PASS REAL mode: /api/loop/read reads {len(R['rows'])} mapped PVs, syncs + compares + saves a snapshot; /api/loop/propose returns data; no motor moved")

# ---- 3
st, b = call("/api/vbl/set", {"name": "samE.y", "value": 1.0})
assert st == 409 and "SIMULATOR" in j(b)["error"], (st, b)
st, b = call("/api/vbl/pinalign/start", {}, hdr=False)                                # the live pin alignment runs on the REAL stage in REAL mode, but only from a person (edit header)
assert st == 403, (st, b)
st, b = call("/api/vbl/tool", {"name": "vbl_gap_scan", "args": {}})                 # a scan the real beamline cannot do: refused with the reason (page paints the button red)
assert st == 409 and j(b)["unsupported_on_real"] and "undulator" in j(b)["error"], (st, b)
sup = j(call("/api/vbl/support")[1])["tools"]
assert sup["vbl_scan"]["real"] and sup["vbl_find_pin"]["real"] and not sup["vbl_gap_scan"]["real"] and sup["vbl_gap_scan"]["reason"], sup["vbl_gap_scan"]
st, b = call("/api/vbl/tool", {"name": "vbl_read_ics", "args": {}})
assert st == 200 and j(b)["mode"] == "real", (st, b)
assert not any(m.moves for m in w.motors.values())
print("PASS in REAL mode the VBL page's commanding endpoints are refused (409)")

# ---- 4: tripwire hand-over, with a fake pyepics
fake = types.ModuleType("epics")
fake.caput = lambda *a, **k: "orig"
fake.ca = types.SimpleNamespace(put=lambda *a, **k: "orig", put_complete=lambda *a, **k: "orig", sg_put=lambda *a, **k: "orig")
fake.PV = type("PV", (), {"put": lambda self, *a, **k: "orig"})
fake.caget = lambda pv, **k: "1.0"
sys.modules["epics"] = fake
from blade.instrument.readonly import Reader
fake._blade_real_mode = True                       # what EpicsInstrument sets while REAL mode owns pyepics
Reader("pyepics")
assert fake.caput() == "orig", "a read-only reader killed REAL mode's writes"
fake._blade_real_mode = False
Reader("pyepics")
try:
    fake.caput(); raise AssertionError("tripwire not installed after REAL mode ended")
except Exception as e:
    assert "read-only" in str(e)
del sys.modules["epics"]
print("PASS a reader created during REAL mode leaves pyepics' writes alone; afterwards the tripwire is installed again")

# ---- 5: the operator STOP (ribbon button + endpoint): header-guarded, disarms, stops motors; re-arm needs the typed text
mode.set_mode("real", confirm="REAL BEAMLINE", instrument=inst)
assert b'id="bstop"' in call("/vbl")[1] and b"/api/mode/stop" in call("/vbl")[1]
assert call("/api/mode/stop", {}, hdr=False)[0] == 403 and inst.armed
st, b = call("/api/mode/stop", {})
S = j(b)
assert st == 200 and S["stopped"] is True and S["armed"] is False and S["mode"] == "REAL BEAMLINE" and not inst.armed
assert j(call("/api/mode")[1])["armed"] is False
st, b = call("/api/mode/set", {"mode": "real", "confirm": "no"})
assert st >= 400 and not inst.armed
st, b = call("/api/mode/set", {"mode": "real", "confirm": "REAL BEAMLINE"})
assert st == 200 and inst.armed and j(b)["armed"] is True and j(b)["stopped"] is False, (st, b[:200])
print("PASS STOP button/endpoint: needs the header, disarms and keeps REAL mode; re-arming needs the typed confirmation")

mode.set_mode("simulation")
st, b = call("/api/vbl/set", {"name": "samE.y", "value": 1.0})
assert st != 409, "VBL endpoints still blocked after switching back"
print("PASS switched back to SIMULATION: VBL endpoints available again")
print("ALL OK")
