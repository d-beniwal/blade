"""Device ACCESS list (green tick / red cross): default deny, fail closed, checked before every real move, GUI-only editing. No hardware (fake control system).
Run: python -I tests/test_access.py"""
import json, os, sys, tempfile, threading, urllib.request, urllib.error
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT)); sys.path.insert(0, str(Path(__file__).resolve().parent))
os.environ["BLADE_DEVICES"] = tempfile.mkdtemp(); os.environ["BLADE_RUNS"] = tempfile.mkdtemp()
os.environ.setdefault("BLADE_HOME", tempfile.mkdtemp()); os.environ.setdefault("BLADE_TRACK_S", "0")
from blade import access, devices as D, mode, registry
from blade.instrument.hardware import MoveRefused
import fake_control_system as F

# 1. default deny + the moves are refused with a clear reason, nothing moves, the refusal is logged
w, inst = F.build_verified(allow=False)
mode.set_mode("real", confirm="REAL BEAMLINE", instrument=inst)
name, (role, rec) = next(iter(inst.writable_controls.items()))[0], next(iter(inst.writable_controls.values()))
assert access.state()["n_allowed"] == 0 and not access.is_allowed(rec)
before = list(w.motors[rec].moves)
try:
    inst.set(name, 1.0); raise AssertionError("moved a device that is not allowed")
except MoveRefused as e:
    assert "not allowed" in str(e) and "red cross" in str(e), e
assert w.motors[rec].moves == before
print("PASS default deny: a device nobody ticked is refused and does not move")

# 2. tick -> moves; untick while ARMED -> the very next move is refused (the list is read at every move)
access.set_many([rec], True)
assert access.is_allowed(rec) and abs(inst.set(name, 1.0) - 1.0) < 1e-6
access.set_many([rec], False)
n = len(w.motors[rec].moves)
try:
    inst.set(name, 2.0); raise AssertionError("moved after the cross was set")
except MoveRefused:
    pass
assert len(w.motors[rec].moves) == n
print("PASS tick allows the move; un-ticking while armed refuses the next move")

# 3. fail closed: corrupt / unreadable list denies everything; unknown ids can not be added; ticking one device does not tick another
access.set_many([rec], True)
f = access._file(); f.write_text("{not json")
assert access.state()["ok"] is False and not access.is_allowed(rec)
try:
    inst.set(name, 1.5); raise AssertionError("moved with a corrupt access list")
except MoveRefused as e:
    assert "fail closed" in str(e)
f.write_text(json.dumps({"allowed": ["x"]})); assert not access.is_allowed(rec)
access.set_many([rec], True)                                        # a person re-ticking repairs the list
assert access.is_allowed(rec)
for bad in ([], ["not:a:device"]):
    try:
        access.set_many(bad, True); raise AssertionError("accepted")
    except ValueError:
        pass
try:
    access.set_many([rec], "yes"); raise AssertionError("non-bool accepted")
except ValueError:
    pass
inv = D.inventory()["devices"]
other = next(d["id"] for d in inv if d["id"] != rec)
assert not access.is_allowed(other)
print("PASS corrupt list fails closed; bad ids / values refused; other devices stay red")

# 4. preflight reports it; bulk (group / hutch) ticking sets exactly the ids given
assert inst.preflight()["controls"][name]["allowed"] is True
hutchA = [d["id"] for d in inv if d["hutch"] == "A"]
access.set_many(hutchA, True)
assert all(access.is_allowed(i) for i in hutchA) and not access.is_allowed(other if other not in hutchA else "zzz")
access.set_many(hutchA, False)
assert not any(access.is_allowed(i) for i in hutchA)
print("PASS preflight shows allowed; ticking / crossing a whole hutch sets exactly its devices")

# 5. GUI: state carries the list; editing needs the edit header; no MCP tool can change it
import threading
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
mode.set_mode("simulation")
access.set_many([rec], False)
S = json.loads(call("/api/devices/state")[1])
assert S["access"]["ok"] and S["access"]["allowed"].get(rec) is False
assert call("/api/devices/access", {"ids": [rec], "allowed": True}, hdr=False)[0] == 403 and not access.is_allowed(rec), "edit without the header must not change anything"
st, b = call("/api/devices/access", {"ids": [rec, other], "allowed": True}); r = json.loads(b)
assert st == 200 and r["allowed"][rec] is True and r["allowed"][other] is True and access.is_allowed(rec)
assert call("/api/devices/access", {"ids": ["bogus"], "allowed": True})[0] == 409
page = call("/devices")[1].decode()
assert "Before every real move BLADE checks" in page and "/api/devices/access" in page and 'class="acc' in page
registry.load_modules()
assert "devices_access" in registry.TOOLS and rec in registry.invoke("devices_access")["allowed"]
mut = [n for n in registry.TOOLS if "access" in n and n != "devices_access"]
assert not mut, f"no MCP tool may change the access list: {mut}"
import inspect
assert "set_many" not in inspect.getsource(sys.modules["blade.loop.tools"]), "the MCP tools must not call set_many"
print("PASS GUI: state lists access, edit needs the header, bad ids refused, page explains it; MCP can only READ the list")
print("access OK")
