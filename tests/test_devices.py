"""Devices page + device sync + local snapshot cache (no hardware: a fake read callable and the fake control system). Run: python -I tests/test_devices.py
 1. inventory: devices grouped in categories from the twin, each motor record once, slit blades named, scalers/cameras/status present
 2. sync through a GET-gate-checked fake: motor metadata (velocities, soft/dial limits, switches) stored, unreachable motors flagged without spending the other fields
 3. the cache: every sync is a NEW file, the latest is used by default, an older one can be pinned and released, bad names are refused, nothing is deleted
 4. the page shows readbacks only; metadata stays in the snapshot; motor_meta serves the rest of BLADE
 5. GUI + MCP: /devices page, state, sync refused in SIMULATION (409), sync in REAL (fake instrument) with progress, use/latest, raw download, tools"""
import json, os, sys, tempfile, threading, time, urllib.request, urllib.error
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT)); sys.path.insert(0, str(ROOT / "tests"))
os.environ["BLADE_DEVICES"] = tempfile.mkdtemp(); os.environ["BLADE_RUNS"] = tempfile.mkdtemp()
os.environ.setdefault("BLADE_HOME", tempfile.mkdtemp()); os.environ.setdefault("BLADE_TRACK_S", "0")
from blade import devices as D, mode
from blade.instrument.readonly import validate_pv

# ---- 1
inv = D.inventory()
cats = {c["id"]: c for c in inv["categories"]}
assert {"sample", "slits", "optics", "ion", "detectors", "shutters"} <= set(cats), list(cats)
motors = [d for d in inv["devices"] if d["kind"] == "motor"]
assert len(motors) > 100 and len({d["pv"] for d in motors}) == len(motors), "each motor record exactly once"
assert any(d["kind"] == "scaler" for d in inv["devices"]) and any(d["kind"] == "camera" for d in inv["devices"]) and any(d["kind"] == "status" for d in inv["devices"])
assert all(d["category"] == "slits" for d in cats["slits"]["devices"]) and any(d["pv"] == "1ida:m5" for d in cats["slits"]["devices"]), "WB slit blades are in Slits"
assert any(d["pv"] == "1ide1:m34" for d in cats["sample"]["devices"]), "aero stage x is a sample-stage motor"
print(f"PASS inventory: {len(inv['devices'])} devices in {len(inv['categories'])} categories, {len(motors)} motor records once each")

# ---- 2
asked = []
VALUES = {"VELO": "2.5", "VBAS": "0.1", "VMAX": "5", "BVEL": "1", "ACCL": "0.2", "HLM": "28.5", "LLM": "-28.5", "DHLM": "30", "DLLM": "-30", "HLS": "0", "LLS": "0", "MRES": "0.0001",
          "DMOV": "1", "LVIO": "0", "STAT": "NO_ALARM", "EGU": "mm", "PREC": "4", "DESC": "test motor"}
DEAD = {"1ida:m3"}


def fake_read(pv):
    validate_pv(pv)                                       # the real GET gate must accept every name the sync asks for
    asked.append(pv)
    if pv.startswith("1ida:m3."):
        return "no_response", ""
    rec, _, fld = pv.rpartition(".")
    if fld == "RBV":
        return "ok", "12.3456"
    if fld in VALUES:
        return "ok", VALUES[fld]
    if fld.startswith("S"):
        return "ok", "50000"
    if fld == "T":
        return "ok", "0.5"
    if pv.endswith("Model_RBV"):
        return "ok", "GS3-U3"
    if pv.endswith("Manufacturer_RBV"):
        return "ok", "FLIR"
    return "ok", "OPEN"


r1 = D.sync(fake_read, source="fake", mode="TEST", commandable={"1ide1:m34"})
doc = r1["snapshot"]
s = r1["summary"]
assert s["devices"] == len(inv["devices"]) and s["ok"] > 100 and s["unreachable"] >= 1, s
assert not any(p.endswith((".VAL", ".SPMG", ".STOP", ".PROC")) for p in asked), "the sync asks for nothing but gate-allowed reads"
dead = next(d for c in doc["categories"] for d in c["devices"] if d["pv"] == "1ida:m3")
assert dead["status"] == "no_response" and not dead["meta"] and [p for p in asked if p.startswith("1ida:m3.")] == ["1ida:m3.RBV"], "unreachable motor: one read only"
mv = next(d for c in doc["categories"] for d in c["devices"] if d["pv"] == "1ide1:m34")
m = mv["meta"]
assert mv["status"] == "ok" and mv["values"]["RBV"] == 12.3456 and mv["commandable"]
assert (m["velocity"], m["velocity_min"], m["velocity_max"]) == (2.5, 0.1, 5.0) and m["soft_limits"] == {"low": -28.5, "high": 28.5, "note": m["soft_limits"]["note"]}
assert m["dial_limits"]["high"] == 30.0 and m["limit_switches"]["low"] == 0.0 and m["units"] == "mm" and mv["raw"]["VELO"] == "2.5"
sc = next(d for c in doc["categories"] for d in c["devices"] if d["kind"] == "scaler")
assert sc["values"]["counts"] == 50000 and abs(sc["values"]["rate_kHz"] - 100.0) < 1e-9
print("PASS sync: metadata stored (velocity/min/max, soft + dial limits, switches), unreachable motor costs one read, every PV passes the read gate")

# ---- 3
assert D.active_name() == r1["name"] and D.pinned() is None
time.sleep(1.1)
r2 = D.sync(fake_read, source="fake", mode="TEST", note="second")
assert r2["name"] != r1["name"] and D.active_name() == r2["name"], "latest is used by default"
names = [x["name"] for x in D.list_snapshots()]
assert names == [r2["name"], r1["name"]], names
D.use(r1["name"])
assert D.active_name() == r1["name"] and D.pinned() == r1["name"] and D.load()["name"] == r1["name"]
r3 = D.sync(fake_read, source="fake", mode="TEST")
assert D.active_name() == r1["name"], "a pinned snapshot stays in use after a newer sync"
D.use(None)
assert D.active_name() == r3["name"] and len(D.list_snapshots()) == 3
for bad in ("../x.json", "nope.json", "/etc/passwd"):
    try:
        D.use(bad); raise AssertionError("accepted " + bad)
    except ValueError:
        pass
    assert D.load(bad) is None
print("PASS cache: one file per sync, latest in use by default, older ones kept and pinnable, traversal refused")

# ---- 4
tree = D.display(D.load())          # (MCP / default view)
dev0 = tree[0]["devices"][0]
assert set(dev0) <= {"id", "label", "kind", "hutch", "pv", "status", "commandable", "value", "unit", "text"}, "the page gets readbacks only: " + str(sorted(dev0))
assert "VELO" not in json.dumps(tree) and "soft_limits" not in json.dumps(tree)
mm = D.motor_meta("1ide1:m34")
assert mm["soft_limits"]["high"] == 28.5 and mm["readback"] == 12.3456 and mm["snapshot"] == r3["name"]
assert D.motor_meta("nonexistent:m1") is None
D2 = D.display(None)
wm = D.display(D.load(), meta=True)[0]["devices"][0]
assert "meta" in wm and "velocity_max" in next(d for c in D.display(D.load(), meta=True) for d in c["devices"] if d["kind"] == "motor" and d["status"] == "ok")["meta"], "the page gets metadata for the info popup"
assert D2 and all(d["status"] == "not_synced" for d in D2[0]["devices"])
print("PASS display: readbacks only; metadata served by motor_meta from the active snapshot")

# ---- 5
from blade.gui import H, _Server
srv = _Server(("127.0.0.1", 0), H); threading.Thread(target=srv.serve_forever, daemon=True).start()
base = f"http://127.0.0.1:{srv.server_address[1]}"


def call(path, body=None, hdr=True):
    h = {"Content-Type": "application/json"}
    if hdr:
        h["X-Blade-Edit"] = "1"
    req = urllib.request.Request(base + path, data=None if body is None else json.dumps(body).encode(), method="GET" if body is None else "POST", headers=h)
    try:
        r = urllib.request.urlopen(req); return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


for pg in ("/devices", "/loop"):
    st, b = call(pg)
    assert st == 200 and b'id="devcard"' in b and b'id="bmode"' in b and b">Devices<" in b, pg
assert b"Sync &amp; Loop</span>" not in call("/devices")[1].split(b'id="bnav"')[1].split(b"</nav>")[0]
S = json.loads(call("/api/devices/state")[1])
assert S["active"] == r3["name"] and len(S["snapshots"]) == 3 and S["categories"] and S["job"]["running"] is False
S1 = json.loads(call("/api/devices/state?snapshot=" + r1["name"])[1])
assert S1["shown"] == r1["name"] and S1["active"] == r3["name"]
st, b = call("/api/devices/sync", {})
assert st == 409 and "REAL BEAMLINE" in json.loads(b)["error"] and mode.current() == "SIMULATION"
st, b = call("/api/devices/sync", {}, hdr=False)
assert st == 403
import fake_control_system as F
w, inst = F.build_verified()
inst.read_pv = fake_read                               # the armed instrument's GET path, faked
mode.set_mode("real", confirm="REAL BEAMLINE", instrument=inst)
st, b = call("/api/devices/sync", {"note": "gui"})
assert st == 200 and json.loads(b)["started"], (st, b)
for _ in range(100):
    J = json.loads(call("/api/devices/state")[1])["job"]
    if not J["running"]:
        break
    time.sleep(0.1)
assert not J["running"] and not J["error"] and J["summary"]["devices"] == len(inv["devices"]), J
S = json.loads(call("/api/devices/state")[1])
assert len(S["snapshots"]) == 4 and S["active"] == S["snapshots"][0]["name"] and S["snapshots"][0]["note"] == "gui" and S["snapshots"][0]["mode"] == "REAL BEAMLINE"
assert any(d.get("commandable") for c in S["categories"] for d in c["devices"]), "the 5 station motors are marked movable"
assert json.loads(call("/api/devices/use", {"snapshot": r1["name"]})[1])["pinned"] == r1["name"]
assert json.loads(call("/api/devices/state")[1])["active"] == r1["name"]
assert json.loads(call("/api/devices/use", {"snapshot": None})[1])["pinned"] is None
raw = json.loads(call("/api/devices/snapshot?name=" + r1["name"])[1])
assert raw["name"] == r1["name"] and raw["categories"][0]["devices"][0]["meta"] is not None
assert call("/api/devices/snapshot?name=../../x")[0] == 404
mode.set_mode("simulation")
from blade import registry
registry.load_modules()
for t in ("devices_sync", "devices_list_snapshots", "devices_get", "devices_use"):
    assert t in registry.TOOLS, t
L = registry.invoke("devices_list_snapshots")
assert len(L["snapshots"]) == 4 and L["active"] == L["snapshots"][0]["name"]
G = registry.invoke("devices_get", category="slits")
assert [c["id"] for c in G["categories"]] == ["slits"] and "meta" not in json.dumps(G["categories"][0]["devices"][0])
assert "soft_limits" in json.dumps(registry.invoke("devices_get", category="slits", full=True))
try:
    registry.invoke("devices_sync"); raise AssertionError("devices_sync ran in SIMULATION")
except mode.ModeError:
    pass
print("PASS GUI + MCP: /devices page, state, sync refused in SIMULATION and run in REAL with progress, pin/follow latest, raw download, 4 tools")
print("devices OK")
