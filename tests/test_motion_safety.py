"""Motion safety of every plan that can move real motors (fake control system): soft limits mandatory, one plan at a time (threads and processes), one command per motor at a time,
no run longer than MAX_RUN_S (long moves are split, with REST_S of rest between runs), a watchdog stops a motor that does not finish. Run: python -I tests/test_motion_safety.py"""
import json, os, sys, tempfile, threading, time
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT)); sys.path.insert(0, str(Path(__file__).resolve().parent))
os.environ["BLADE_DEVICES"] = tempfile.mkdtemp(); os.environ["BLADE_RUNS"] = tempfile.mkdtemp()
os.environ.setdefault("BLADE_HOME", tempfile.mkdtemp()); os.environ.setdefault("BLADE_TRACK_S", "0")
import numpy as np
from blade import mode, access, registry, checkpoints
from blade.instrument import pvmap, hardware as H
from blade.instrument.hardware import EpicsInstrument, MoveRefused, MoveFailed
import fake_control_system as F

LENS = "lens1E.x"
REC = pvmap.load_controls()[LENS].pv


class TimedMotor(F.FakeMotor):
    """A move takes dist/velo seconds; records every run (start, end) and refuses overlapping runs."""
    def __init__(self, *a, dmov=1, **k):
        super().__init__(*a, **k)
        self.runs, self.inflight, self.max_inflight, self.dmov, self._mx = [], 0, 0, dmov, threading.Lock()
    def get(self, f):
        return self.dmov if f == "DMOV" else super().get(f)
    def move(self, target, wait=True, ignore_limits=False, timeout=60):
        with self._mx:
            self.inflight += 1; self.max_inflight = max(self.max_inflight, self.inflight)
        t0 = time.monotonic()
        try:
            time.sleep(abs(target - self.rbv) / self.velo + 0.1)
            self.rbv = target
            self.moves.append(target)
        finally:
            self.runs.append((t0, time.monotonic()))
            with self._mx:
                self.inflight -= 1


w = F.World()
_, base = F.build_verified(allow=True)
for r, (role, rec) in base.writable_controls.items():
    if role != "gen":
        w.motors[rec] = F.FakeMotor(rec, 0.0, "deg" if role == "omega" else "mm")
M = w.motors[REC] = TimedMotor(REC, 0.0, "mm", lo=-30.0, hi=30.0, velo=20.0)
_uid = [0]
def _grab(cam):
    _uid[0] += 1
    return _uid[0], np.ones((8, 8))
def mk():
    i = EpicsInstrument(reader=w, motor_factory=w.factory, audit_path=Path(tempfile.mkdtemp()) / "cmd.jsonl", settle_frames=2)
    i._grab_fn = _grab
    return i
inst, inst2 = mk(), mk()
access.set_many([REC], True)
mode.set_mode("real", confirm="REAL BEAMLINE", instrument=inst)
inst2.arm()
registry.load_modules()

# 1. soft limits are mandatory: none defined -> refused; outside -> refused; nothing moves
M.lo = M.hi = 0.0
try:
    inst.set(LENS, 1.0); raise AssertionError("moved a motor without soft limits")
except MoveRefused as e:
    assert "no soft limits" in str(e), e
M.lo, M.hi = -30.0, 30.0
for v in (31.0, -31.0):
    try:
        inst.set(LENS, v); raise AssertionError("moved outside the soft limits")
    except MoveRefused:
        pass
assert M.moves == []
M.lo, M.hi = -1.0, 1.0                                   # the record is tighter than the simulator's range: the record wins
try:
    inst.set(LENS, 2.0); raise AssertionError
except MoveRefused as e:
    assert "soft limits" in str(e)
M.lo, M.hi = -30.0, 30.0
print("PASS soft limits: undefined or exceeded -> refused before anything moves")

# 2. velocity unknown / zero -> refused (run time cannot be bounded)
M.velo = 0.0
try:
    inst.set(LENS, 1.0); raise AssertionError("moved with VELO = 0")
except MoveRefused as e:
    assert "VELO" in str(e)
M.velo = 20.0
print("PASS VELO = 0: refused (run time cannot be bounded)")

# 3. duty cycle: no burst of motion above MAX_RUN_S; REST_S between bursts. (scaled down: 1.0 s / 0.4 s)
H.MAX_RUN_S, H.REST_S = 1.0, 0.4
M.velo = 4.0; M.moves.clear(); M.runs.clear()
t0 = time.monotonic()
inst.set(LENS, 6.0)                                      # 6 mm at 4 mm/s = 1.5 s + accel: must be split and rested
runs = list(M.runs)
assert len(runs) >= 2, runs
assert abs(M.rbv - 6.0) < 1e-6
def bursts(runs, rest):
    out, cur = [], [runs[0]]
    for a, b in zip(runs, runs[1:]):
        if b[0] - a[1] >= rest * 0.9:
            out.append(cur); cur = []
        cur.append(b)
    out.append(cur)
    return [sum(e - s for s, e in g) for g in out]
bs = bursts(runs, H.REST_S)
assert len(bs) >= 2 and max(bs) <= H.MAX_RUN_S * 1.1, bs
assert all(e - s <= H.MAX_RUN_S for s, e in runs), runs
ev = [json.loads(l) for l in open(inst._audit)]
assert any(e["event"] == "rest" for e in ev)
print("PASS long move: %d runs, bursts %s s (<= %.1f), rests of %.1f s between them" % (len(runs), [round(b, 2) for b in bs], H.MAX_RUN_S, H.REST_S))

# 3b. separate back-to-back commands count too: the burst continues across commands
time.sleep(H.REST_S + 0.1)
M.runs.clear()
for v in (6.5, 7.0, 7.5, 8.0, 8.5, 9.0, 9.5, 10.0):
    inst.set(LENS, v)
bs = bursts(list(M.runs), H.REST_S)
assert len(bs) >= 2 and max(bs) <= H.MAX_RUN_S * 1.1, bs
print("PASS back-to-back commands to one motor: rest inserted, bursts %s s" % [round(b, 2) for b in bs])

# 4. watchdog: a motor that never reports DMOV = 1 is stopped, the move fails
H.MAX_RUN_S, H.REST_S = 0.3, 0.1
M.dmov = 0; n0 = M.stopped
t0 = time.monotonic()
try:
    inst.set(LENS, 9.0); raise AssertionError("a run that never finished was accepted")
except MoveFailed as e:
    assert "stopped" in str(e) or "still moving" in str(e), e
assert M.stopped > n0 and time.monotonic() - t0 < 5
M.dmov = 1
print("PASS watchdog: a motor still moving MAX_RUN_S after the start is stopped and the move fails")

# 5. one plan at a time: a second plan (thread, or another instrument = another process) is refused while one runs; commands to one motor never overlap
H.MAX_RUN_S, H.REST_S = 30.0, 10.0
M.velo = 20.0; M.max_inflight = 0
res = {}
def long_scan():
    try:
        res["a"] = registry.invoke("vbl_scan", control=LENS, start=0.0, stop=10.0, n=6, detector="cam_sum:gh1", dwell_s=0.0)
    except Exception as e:
        res["a"] = e
th = threading.Thread(target=long_scan); th.start()
time.sleep(0.15)
for who in (inst, inst2):                                # same process / another BLADE instance
    try:
        who.set(LENS, -5.0); raise AssertionError("a second plan moved the motor while a scan was running")
    except MoveRefused as e:
        assert "plan" in str(e) or "locked" in str(e), e
try:
    with inst2.plan("other"):
        pass
    raise AssertionError("second plan accepted")
except MoveRefused:
    pass
th.join(30)
assert isinstance(res["a"], dict) and M.max_inflight == 1, (res, M.max_inflight)
with inst2.plan("now free"):                             # released afterwards
    pass
print("PASS one plan at a time: concurrent commands from another thread / instance are refused; the motor never ran two commands at once")

# 6. two tool calls through the registry from two threads run one after the other
M.max_inflight = 0
out = []
def call(v):
    out.append(registry.invoke("vbl_set", control=LENS, value=v))
ts = [threading.Thread(target=call, args=(v,)) for v in (1.0, 2.0, 3.0)]
[t.start() for t in ts]; [t.join(20) for t in ts]
assert len(out) == 3 and M.max_inflight == 1
print("PASS concurrent tool calls are serialised (never two commands on the motor at once)")

# 7. STOP wakes a rest: the plan ends promptly
H.MAX_RUN_S, H.REST_S = 0.5, 30.0
M.velo = 4.0
r = {}
def go():
    try:
        inst.set(LENS, -6.0)
    except Exception as e:
        r["e"] = e
th = threading.Thread(target=go); th.start()
time.sleep(1.5)
t0 = time.monotonic(); mode.emergency_stop("test"); th.join(5)
assert not th.is_alive() and isinstance(r.get("e"), (MoveFailed, H.NotArmed)) and time.monotonic() - t0 < 3, r
print("PASS STOP during a rest ends the move at once")
print("ALL OK")
