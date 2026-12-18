"""Device history + checkpoints + restore + ~/.blade layout (fake control system, no hardware). Run: python -I tests/test_checkpoints.py"""
import gzip, json, os, sys, tempfile, time
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT)); sys.path.insert(0, str(Path(__file__).resolve().parent))
HOME = Path(tempfile.mkdtemp()); os.environ["BLADE_HOME"] = str(HOME); os.environ["BLADE_TRACK_S"] = "0"; os.environ["BLADE_RUNS"] = tempfile.mkdtemp()
os.environ.pop("BLADE_DEVICES", None)
import numpy as np
from blade import mode, access, registry, history, checkpoints, home, paths
from blade.instrument import pvmap
from blade.instrument.hardware import EpicsInstrument, MoveRefused
import fake_control_system as F

# 1. the layout: everything BLADE produces lives under BLADE_HOME/beamlines/<bl>/{devices,history,checkpoints,audit}
for kind, sub in (("devices", "devices"), ("history", "history"), ("checkpoints", "checkpoints"), ("audit", "audit")):
    assert paths.knowledge_dir(kind, "1-ID") == HOME / "beamlines" / "1-ID" / sub, kind
assert (HOME / "README.md").is_file() and json.loads((HOME / "home.json").read_text())["schema"] == 1
assert home.home() == HOME
print("PASS layout: ~/.blade/beamlines/<bl>/{devices,history,checkpoints,audit} + README + home.json")

# 2. history stores CHANGES only, ids once, tiny lines; compacts old days
t0 = time.time()
assert history.record({"1ide1:m34": 1.0, "1ide1:m35": 2.0}, "m", t=t0, bl="1-ID") == 2
assert history.record({"1ide1:m34": 1.00003, "1ide1:m35": 2.0}, "t", t=t0 + 1, bl="1-ID") == 0, "a change below the tolerance / no change is not stored"
assert history.record({"1ide1:m34": 1.5}, "m", t=t0 + 2, bl="1-ID") == 1
for i in range(200):
    history.record({"1ide1:m34": 1.5, "1ide1:m35": 2.0}, "t", t=t0 + 3 + i, bl="1-ID")           # a motor that sits still costs nothing
d = HOME / "beamlines" / "1-ID" / "history"
day = d / "log" / (time.strftime("%Y-%m-%d", time.gmtime(t0)) + ".jsonl")
lines = day.read_text().splitlines()
assert len(lines) == 3 and json.loads(lines[2])[1:] == [0, 1.5, "m"], lines
assert json.loads((d / "devices.json").read_text())["ids"] == ["1ide1:m34", "1ide1:m35"]
s = history.series("1ide1:m34", bl="1-ID")
assert [x["v"] for x in s] == [1.0, 1.5] and s[1]["src"] == "m"
assert history.state_at(t0 + 1, bl="1-ID") == {"1ide1:m34": 1.0, "1ide1:m35": 2.0}
# an old day is gzip-compressed the next time something is written
old = d / "log" / "2001-01-01.jsonl"; old.write_text("[978307200.0,0,9.0,\"m\"]\n")
history._COMPACTED.clear(); history.record({"1ide1:m34": 7.0}, "m", bl="1-ID")
assert not old.exists() and gzip.open(d / "log" / "2001-01-01.jsonl.gz", "rt").read().startswith("[978307200.0")
assert history.state_at(978307201.0, bl="1-ID") == {"1ide1:m34": 9.0}, "compressed days stay readable"
print("PASS history: changes only, ids stored once, below-tolerance ignored, old days gzip-compressed and still readable")

# 3. a real instrument on the fake control system: scan -> two checkpoints, restore
class W(F.World):
    def read(self, pv):
        icp = pvmap.load_ics()["icB1"]
        if pv == icp.time_pv: return ("ok", "1.0")
        if pv == icp.counts_pv:
            x = self.motors[REC].rbv
            return ("ok", str(5000.0 + 400000.0 * np.exp(-((x - 1.0) / 0.6) ** 2)))
        return super().read(pv)
LENS = "lens1E.x"; REC = pvmap.load_controls()[LENS].pv
w, _ = F.build_verified(allow=False)
w2 = W(); w2.motors = w.motors
w2.motors[REC] = F.FakeMotor(REC, 0.5, "mm", lo=-5.0, hi=5.0)
inst = EpicsInstrument(reader=w2, motor_factory=w2.factory, audit_path=Path(tempfile.mkdtemp()) / "cmd.jsonl", settle_frames=2)
station = sorted(rec for _, rec in inst.writable_controls.values() if _ != "gen")
access.set_many(station + [REC], True)
mode.set_mode("real", confirm="REAL BEAMLINE", instrument=inst)
registry.load_modules()
scan = registry.TOOLS["vbl_scan"].fn
r = scan(LENS, -1.0, 3.0, n=9, dwell_s=0.0)
cps = checkpoints.list_all("1-ID")
assert len(cps) == 2 and {c["kind"] for c in cps} == {"before-scan", "after-scan"} and r["checkpoints"]["before"] != r["checkpoints"]["after"]
assert cps[0]["scan"] == cps[1]["scan"] == r["checkpoints"]["scan"]
e_b, st_b = checkpoints.get(r["checkpoints"]["before"], "1-ID"); e_a, st_a = checkpoints.get(r["checkpoints"]["after"], "1-ID")
assert st_b[LENS] == 0.5 and st_a[LENS] == 3.0 and e_b["n"] == len(st_b) and len(st_b) + len(e_b.get("unreadable", [])) == len(inst.writable_controls)
print("PASS a real scan takes a checkpoint before and after (shared scan id)")

# 4. identical states are stored once (the 'after' of one scan is the 'before' of the next)
n_obj = lambda: len(list((HOME / "beamlines" / "1-ID" / "checkpoints" / "objects").rglob("*.json")))
n1 = n_obj()
c1 = checkpoints.create(inst, "same again", "manual"); c2 = checkpoints.create(inst, "and again", "manual")
assert c1["state"] == c2["state"] and n_obj() == n1 + (1 if c1["new_state"] else 0) and not c2["new_state"], "an unchanged state must not create a second file"
r2 = scan(LENS, 3.0, 2.0, n=3, dwell_s=0.0)
assert checkpoints.get(r2["checkpoints"]["before"], "1-ID")[0]["state"] == checkpoints.get(r["checkpoints"]["after"], "1-ID")[0]["state"], "after(N) == before(N+1): same state object"
size = sum(f.stat().st_size for f in (HOME / "beamlines" / "1-ID" / "checkpoints").rglob("*") if f.is_file())
assert size < 40_000, size
print("PASS identical states share one object file; %d checkpoints use %d state files, %d bytes" % (len(checkpoints.list_all("1-ID")), n_obj(), size))

# 5. restore: plan moves nothing; apply refuses the whole restore up front if a device is not ticked; then restores and brackets itself with checkpoints
bid = r["checkpoints"]["before"]                                       # lens1E.x was 0.5 then
plan = checkpoints.restore(inst, bid)
assert [m["control"] for m in plan["moves"]] == [LENS] and plan["applied"] is False and not plan["blockers"]
m = w2.motors[REC]; moves0 = len(m.moves)
access.set_many([REC], False)
plan = checkpoints.restore(inst, bid); assert plan["blockers"] and "not allowed" in plan["blockers"][0]
try:
    checkpoints.restore(inst, bid, apply=True); raise AssertionError("restored a device that is not ticked")
except MoveRefused as e:
    assert "before anything moved" in str(e)
assert len(m.moves) == moves0 and m.rbv == 2.0
access.set_many([REC], True)
res = checkpoints.restore(inst, bid, apply=True)
assert res["applied"] and res["moved"] == [LENS] and abs(m.rbv - 0.5) < 1e-6 and res["before"] != res["after"]
kinds = [c["kind"] for c in checkpoints.list_all("1-ID", 3)]
assert kinds[:2] == ["after-restore", "before-restore"]
assert checkpoints.restore(inst, bid, apply=True)["note"].startswith("every device is already")
print("PASS restore: plan moves nothing; refused as a whole when a device is un-ticked; applied restores the value and is bracketed by two checkpoints")

# 6. the move history saw the scan; MCP tools; GUI
ser = history.series(REC, bl="1-ID")
assert any(x["src"] == "m" for x in ser) and ser[-1]["v"] == 0.5, ser[-3:]
assert registry.TOOLS["checkpoint_list"].fn()["checkpoints"] and registry.TOOLS["device_history"].fn(REC)["changes"]
assert registry.TOOLS["checkpoint_restore"].moves
import threading, urllib.request, urllib.error
from blade.gui import H, _Server
srv = _Server(("127.0.0.1", 0), H); threading.Thread(target=srv.serve_forever, daemon=True).start()
base = f"http://127.0.0.1:{srv.server_address[1]}"
def call(path, body=None, hdr=True):
    h = {"Content-Type": "application/json"}
    if hdr: h["X-Blade-Edit"] = "1"
    req = urllib.request.Request(base + path, data=None if body is None else json.dumps(body).encode(), method="GET" if body is None else "POST", headers=h)
    try:
        x = urllib.request.urlopen(req); return x.status, json.loads(x.read())
    except urllib.error.HTTPError as ex:
        return ex.code, json.loads(ex.read() or b"{}")
st, j = call("/api/checkpoints"); assert st == 200 and j["checkpoints"] and j["history"]["changes"] > 0
assert call("/api/checkpoints/restore", {"id": bid, "apply": True}, hdr=False)[0] == 403
st, j = call("/api/checkpoints/restore", {"id": bid, "apply": False}); assert st == 200 and j["applied"] is False
assert call("/api/checkpoints/restore", {"id": "cp_nope", "apply": False})[0] == 409
st, j = call("/api/devices/history?id=" + REC); assert st == 200 and j["changes"]
mode.set_mode("simulation")
assert call("/api/checkpoints/restore", {"id": bid, "apply": True})[0] == 409, "no restore in SIMULATION"
print("PASS MCP + GUI: list/history/restore endpoints, header required, refused outside REAL mode")

# 7. the tracker records changes by itself
mode.set_mode("real", confirm="REAL BEAMLINE", instrument=inst)
before = history.stats("1-ID")["changes"]
w2.motors[REC].rbv = 4.2
tr = history.Tracker(inst, 60); assert tr.tick() >= 1
assert history.latest("1-ID")[REC] == 4.2 and history.stats("1-ID")["changes"] > before
mode.set_mode("simulation")
print("PASS tracker: an outside change of a motor is recorded")
print("checkpoints OK")
