"""Operator STOP / re-arm, full-precision reads, scan dwell and the parallel device sync (fake control system, no hardware). Run: python -I tests/test_real_safety.py"""
import json, os, sys, tempfile, threading, time
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT)); sys.path.insert(0, str(Path(__file__).resolve().parent))
os.environ["BLADE_DEVICES"] = tempfile.mkdtemp(); os.environ["BLADE_RUNS"] = tempfile.mkdtemp()
os.environ.setdefault("BLADE_HOME", tempfile.mkdtemp()); os.environ.setdefault("BLADE_TRACK_S", "0")
import numpy as np
from blade import mode, access, registry, devices
from blade.instrument import pvmap
from blade.instrument.hardware import EpicsInstrument, MoveRefused, NotArmed, MoveFailed
import fake_control_system as F

ICPV = pvmap.load_ics()["icB1"]
LENS = "lens1E.x"
REC = pvmap.load_controls()[LENS].pv


class SlowMotor(F.FakeMotor):
    """A move takes time, so a STOP from another thread can land in the middle of a scan."""
    def move(self, target, wait=True, ignore_limits=False, timeout=60):
        self.moves.append(target)
        time.sleep(0.03)
        if self.stopped == 0 or self.arrive_after_stop:
            self.rbv = target
    arrive_after_stop = False


class W(F.World):
    count_time = 1.0
    def read(self, pv):
        if pv == ICPV.time_pv:
            return ("ok", str(self.count_time))
        if pv == ICPV.counts_pv:
            return ("ok", "50000")
        return super().read(pv)


w = W()
_, base = F.build_verified(allow=True)
for r, (role, rec) in base.writable_controls.items():
    if role != "gen":
        w.motors[rec] = F.FakeMotor(rec, 0.0, "deg" if role == "omega" else "mm")
w.motors[REC] = SlowMotor(REC, 0.0, "mm", lo=-50.0, hi=50.0)
inst = EpicsInstrument(reader=w, motor_factory=w.factory, audit_path=Path(tempfile.mkdtemp()) / "cmd.jsonl", settle_frames=2)
_uid = [0]
def _grab(cam):
    _uid[0] += 1
    return _uid[0], np.ones((8, 8))
inst._grab_fn = _grab
access.set_many([REC], True)
mode.set_mode("real", confirm="REAL BEAMLINE", instrument=inst)
registry.load_modules()
scan = registry.TOOLS["vbl_scan"].fn
real_stop = registry.TOOLS["real_stop"].fn

# 1. STOP in the middle of a scan: the scan aborts, motors are told to stop, nothing moves afterwards
res = {}
def run():
    try:
        scan(LENS, 0.0, 10.0, n=60, dwell_s=0.0)
        res["done"] = True
    except Exception as e:
        res["err"] = e
t = threading.Thread(target=run); t.start()
time.sleep(0.25)
st = real_stop()
t.join(10)
assert not t.is_alive(), "the scan did not end after STOP"
assert "err" in res and isinstance(res["err"], (NotArmed, MoveFailed)), res
n_moves = len(w.motors[REC].moves)
assert 1 <= n_moves < 30, n_moves
assert st["stopped"] is True and st["armed"] is False and mode.status()["stopped"] is True
assert w.motors[REC].stopped >= 1
time.sleep(0.1)
assert len(w.motors[REC].moves) == n_moves, "a move started after STOP"
print("PASS STOP mid-scan: scan aborted after %d of 60 moves, motors told to stop, nothing moved afterwards" % n_moves)

# 2. while stopped, every move is refused with the STOP reason; a wrong confirmation does not re-arm
try:
    inst.set(LENS, 1.0); raise AssertionError("moved while stopped")
except NotArmed as e:
    assert "STOP" in str(e), e
for bad in ("", "real beamline", "yes"):
    try:
        mode.rearm(bad); raise AssertionError("re-armed without the typed confirmation")
    except mode.ModeError:
        pass
try:
    mode.set_mode("real", confirm="nope"); raise AssertionError
except mode.ModeError:
    pass
assert not inst.armed
print("PASS stopped: moves refused with the STOP reason; re-arm needs the exact typed text")

# 3. re-arm (typed + preflight) and the instrument works again; the stop is in the audit log
w.motors[REC].arrive_after_stop = True
mode.set_mode("real", confirm="REAL BEAMLINE")
assert inst.armed and mode.status()["stopped"] is False
assert inst.set(LENS, 2.0) == 2.0
ev = [json.loads(l)["event"] for l in open(inst._audit)]
assert "operator_stop" in ev and "stop_all" in ev, ev
print("PASS re-armed with the typed confirmation: moves work again, STOP is in the audit log")

# 4. STOP with nothing armed is harmless
mode.set_mode("simulation")
assert real_stop()["stopped"] is False
mode.set_mode("real", confirm="REAL BEAMLINE", instrument=inst)
print("PASS STOP in SIMULATION: nothing to stop, no error")

# 5. dwell: at least two scaler count times after every move
inst.wait = lambda s: waits.append(s)
waits = []
w.count_time = 2.0
r = scan(LENS, 0.0, 1.0, n=3, dwell_s=0.5)
assert abs(r["dwell_s_used"] - 4.4) < 1e-9 and waits == [4.4] * 3, (r["dwell_s_used"], waits)
w.count_time = 0.1
waits.clear()
r = scan(LENS, 0.0, 1.0, n=2, dwell_s=1.0)
assert r["dwell_s_used"] == 1.0
print("PASS scan dwell: max(dwell_s, 2.2 x scaler count time) = 4.4 s for a 2 s count")

# 6. positions are read at full precision (a reader with read_num), the text reader is the fallback
class P(W):
    def read_num(self, pv):
        rec, fld = pv.rsplit(".", 1)
        return ("ok", self.motors[rec].rbv) if fld == "RBV" and rec in self.motors else ("no_response", "")
    def read(self, pv):
        rec, fld = pv.rsplit(".", 1)
        if fld == "RBV" and rec in self.motors:
            return ("ok", "%.2f" % self.motors[rec].rbv)             # display precision 2
        return super().read(pv)
p = P(); p.motors = w.motors
w.motors[REC].rbv = 1.23456789
i2 = EpicsInstrument(reader=p, motor_factory=p.factory, audit_path=Path(tempfile.mkdtemp()) / "c.jsonl")
assert i2.read_float(REC + ".RBV") == 1.23456789
i3 = EpicsInstrument(reader=w, motor_factory=w.factory, audit_path=Path(tempfile.mkdtemp()) / "c.jsonl")
assert abs(i3.read_float(REC + ".RBV") - 1.23456789) < 1e-9          # no read_num: the text path (the fake returns full text)
print("PASS read_float uses the reader's full-precision path when it has one")

# 6b. per-command travel limit (mm): refused up front; a person-approved checkpoint restore may travel farther
from blade import checkpoints
w.motors[REC].rbv = 0.0
cp = checkpoints.create(inst, "start", "manual")
inst.set(LENS, 8.0); inst.set(LENS, 16.0)
n = len(w.motors[REC].moves)
try:
    inst.set(LENS, 28.0); raise AssertionError("a 12 mm command was executed")
except MoveRefused as e:
    assert "limit per command" in str(e), e
assert len(w.motors[REC].moves) == n
try:
    inst.set(LENS, -9.0); raise AssertionError("a 25 mm command was executed")
except MoveRefused:
    pass
pl = checkpoints.restore(inst, cp["id"], apply=False)
assert not pl["blockers"], pl["blockers"]
checkpoints.restore(inst, cp["id"], apply=True)
assert abs(w.motors[REC].rbv - 0.0) < 1e-6
print("PASS travel limit: a >10 mm command is refused before moving; the approved restore travels 16 mm back")

# 7. the parallel sync gives exactly the same snapshot as the serial one, and every device is read once
mode.set_mode("simulation")
inv = devices.inventory()
seen = []
lock = threading.Lock()
def read_pv(pv):
    with lock:
        seen.append(pv)
    time.sleep(0.0005)
    return ("ok", "1.5")
os.environ["BLADE_SYNC_WORKERS"] = "1"
a = devices.sync(read_pv, source="test", mode="SIMULATION")
n1 = len(seen); seen.clear()
os.environ["BLADE_SYNC_WORKERS"] = "8"
b = devices.sync(read_pv, source="test", mode="SIMULATION")
assert len(seen) == n1
strip = lambda d: json.dumps(d["snapshot"]["categories"], sort_keys=True)
assert strip(a) == strip(b), "parallel sync differs from the serial one"
assert b["summary"]["devices"] == len(inv["devices"])
print("PASS parallel sync (8 workers): same snapshot as serial, %d reads" % n1)
print("ALL OK")
