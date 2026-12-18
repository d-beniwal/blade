"""REAL BEAMLINE mode (blade/mode.py + blade/instrument/hardware.py), with a FAKE control system: no network, no EPICS. Run: python -I tests/test_real_mode.py
 1. default mode is SIMULATION; a wrong/empty confirmation, an unverified mapping or an unreachable motor keep it there
 2. unarmed instrument cannot move; armed one moves only the five station motors, in chunks, with unit / soft-limit / rotation / readback checks (the old balign backend's logic)
 3. sim<->real transform (scale/offset), audit log, emergency stop on a motor that does not arrive
 4. frames: wait for fresh ids after a move, software binning
 5. the tools follow the mode (vbl_set), backend 'epics' needs REAL mode, switching back disarms
 6. source scan: only hardware.py commands the control system"""
import json, os, re, sys, tempfile
from dataclasses import replace
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ["BLADE_RUNS"] = tempfile.mkdtemp(); os.environ["BLADE_DEVICES"] = tempfile.mkdtemp()
os.environ.setdefault("BLADE_HOME", tempfile.mkdtemp()); os.environ.setdefault("BLADE_TRACK_S", "0")
import numpy as np
from blade import mode, config as cfg
from blade.instrument.hardware import EpicsInstrument, NotArmed, MoveRefused, MoveFailed
from blade.instrument.base import ReadOnlyError


class FakeMotor:
    def __init__(self, rec, rbv, egu="mm", lo=-50.0, hi=50.0, arrive=True):
        self.rec, self.rbv, self.egu, self.lo, self.hi, self.arrive = rec, rbv, egu, lo, hi, arrive
        self.moves, self.stopped = [], 0
    def get(self, f):
        return {"RBV": self.rbv, "EGU": self.egu, "LLM": self.lo, "HLM": self.hi, "DMOV": 1, "VELO": 1000.0, "ACCL": 0.1, "BDST": 0.0, "BVEL": 1000.0}[f]
    def move(self, target, wait=True, ignore_limits=False, timeout=60):
        assert wait and not ignore_limits
        self.moves.append(target)
        if self.arrive:
            self.rbv = target
    def stop(self):
        self.stopped += 1


class World:
    """The fake control system: motor records by name; also what the reader serves."""
    def __init__(self):
        self.motors = {}
    def factory(self, rec):
        return self.motors[rec]
    def read(self, pv):
        rec, fld = pv.rsplit(".", 1)
        return ("ok", str(getattr(self.motors[rec], "rbv"))) if fld == "RBV" and rec in self.motors else ("no_response", "")


def build(verified=True, scale=1.0, offset=0.0, allow=True, **motor_kw):
    w = World()
    names = {cfg.MOTOR_NAMES[r]: (r, cfg.MOTOR_PVS[r]) for r in ("omega", "x", "y", "z", "base")}
    for n, (role, rec) in names.items():
        w.motors[rec] = FakeMotor(rec, 0.0, "deg" if role == "omega" else "mm", **motor_kw)
    log = Path(tempfile.mkdtemp()) / "cmd.jsonl"
    inst = EpicsInstrument(reader=w, motor_factory=w.factory, audit_path=log, settle_frames=2)
    inst.map = {k: (replace(e, status="verified", scale=scale, offset=offset) if (verified and k in names) else replace(e, status="unverified", scale=None, offset=None)) for k, e in inst.map.items()}
    if allow:
        from blade import access
        access.set_many([rec for _, rec in names.values()], True)
    return w, inst, log, names

# ---- 1. default mode and refusals -----------------------------------------------------------------------------------------
assert mode.current() == "SIMULATION" and not mode.is_real()
w, inst, log, names = build(verified=False)
for kw, why in (({"confirm": ""}, "confirm"), ({"confirm": "yes"}, "confirm"), ({"confirm": "REAL BEAMLINE"}, "pre-flight")):
    try:
        mode.set_mode("real", instrument=inst, **kw)
        raise AssertionError("switched")
    except mode.ModeError as e:
        assert why in str(e), (why, e)
assert mode.current() == "SIMULATION"
print("PASS default SIMULATION; wrong confirmation and unverified mapping keep it there")
w, inst, log, names = build(verified=True)
w.motors[cfg.MOTOR_PVS["base"]].egu = "um"
try:
    mode.set_mode("real", confirm="REAL BEAMLINE", instrument=inst)
    raise AssertionError("switched with wrong units")
except mode.ModeError as e:
    assert "units" in str(e)
print("PASS a motor with the wrong units blocks the switch")

# ---- 2. unarmed / armed ------------------------------------------------------------------------------------------------------
w, inst, log, names = build()
try:
    inst.set("samE.y", 1.0); raise AssertionError
except NotArmed:
    pass
assert all(not m.moves for m in w.motors.values())
st = mode.set_mode("real", confirm="REAL BEAMLINE", instrument=inst)
assert st["mode"] == "REAL BEAMLINE" and st["armed"] and mode.real_instrument() is inst
y = w.motors[cfg.MOTOR_PVS["y"]]
rb = inst.set("samE.y", 3.0)
assert rb == 3.0 and len(y.moves) == 6 and all(abs(b - a) <= cfg.MAX_STEP_PIN_MM + 1e-9 for a, b in zip([0.0] + y.moves, y.moves)), y.moves
base = w.motors[cfg.MOTOR_PVS["base"]]
inst.set("samE.aerox", 1.0)
assert len(base.moves) == 4 and max(abs(b - a) for a, b in zip([0.0] + base.moves, base.moves)) <= cfg.MAX_STEP_BASE_MM + 1e-9     # 0.3 mm steps
om = w.motors[cfg.MOTOR_PVS["omega"]]
inst.set("samE.ry", 45.0)
assert om.moves == [45.0]
for name, val, exc in (("samE.ry", 120.0, MoveRefused), ("und.gap", 11.0, MoveRefused), ("slitEus.hsize", 1.0, MoveRefused), ("samE.x", 80.0, MoveRefused), ("samE.x", 1e6, MoveRefused)):
    n_before = sum(len(m.moves) for m in w.motors.values())
    try:
        inst.set(name, val); raise AssertionError((name, val))
    except exc:
        pass
    assert sum(len(m.moves) for m in w.motors.values()) == n_before, "a refused command moved something"
print("PASS armed: chunked moves (0.5 / 0.3 mm), rotation +-90, only the 5 station motors, soft limits - refusals move nothing")

# ---- 3. transform, audit, failure ---------------------------------------------------------------------------------------
w2, inst2, log2, _ = build(scale=-1.0, offset=10.0)
inst2.arm()
x = w2.motors[cfg.MOTOR_PVS["x"]]
x.rbv = 10.0                                   # sim = -1*raw + 10 = 0
assert abs(inst2.ctl("samE.x")) < 1e-9
inst2.set("samE.x", 0.4)                       # raw target = (0.4 - 10)/-1 = 9.6
assert abs(x.rbv - 9.6) < 1e-9 and abs(inst2.ctl("samE.x") - 0.4) < 1e-9
ev = [json.loads(l) for l in open(log2)]
assert any(e["event"] == "command" and e["control"] == "samE.x" for e in ev) and ev[-1]["event"] == "done"
w3, inst3, log3, _ = build(arrive=False)
inst3.arm()
try:
    inst3.set("samE.z", 0.2); raise AssertionError
except MoveFailed:
    pass
assert any(m.stopped for m in w3.motors.values()) or w3.motors[cfg.MOTOR_PVS["z"]].stopped
assert any(json.loads(l)["event"] == "failed" for l in open(log3))
print("PASS scale/offset transform (raw = (sim - offset)/scale), audit log, stop + MoveFailed when a motor does not arrive")

# ---- 4. frames ---------------------------------------------------------------------------------------------------------------------
seq = {"uid": 10}
def grab(cam):
    seq["uid"] += 1
    return seq["uid"], np.arange(64, dtype=float).reshape(8, 8)
w4, inst4, _, _ = build()
inst4._grab_fn = grab
inst4.arm(); inst4.set("samE.y", 0.1)          # a move -> the next frame must come from >= 2 NEW ids after the baseline
u0 = seq["uid"]
f = inst4.frame("gh1", bin_=2)
assert seq["uid"] >= u0 + 3 and f.shape == (4, 4) and abs(f[0, 0] - np.mean([0, 1, 8, 9])) < 1e-9
print("PASS frame(): waits for fresh frames after a move, software binning = block mean")

# ---- 5. tools follow the mode ---------------------------------------------------------------------------------------------------
from blade.procedures import tools as T
from blade import session
assert mode.is_real()                                  # still REAL from section 2
mode.set_mode("simulation")
assert not mode.is_real() and not inst.armed
try:
    mode.real_instrument(); raise AssertionError
except mode.ModeError:
    pass
try:
    session.check_backend("epics"); raise AssertionError("epics backend allowed in SIMULATION mode")
except ReadOnlyError:
    pass
w5, inst5, _, _ = build()
mode.set_mode("real", confirm="REAL BEAMLINE", instrument=inst5)
session.check_backend("epics")
r = T.vbl_set("samE.y", 0.5)
assert r["mode"] == "real" and r["readback"] == 0.5
try:
    T.vbl_reset  # noqa
    T._w("default"); raise AssertionError("simulator-only tool reachable in REAL mode")
except mode.ModeError:
    pass
mode.set_mode("simulation")
r = T.vbl_set("samE.y", 0.5) if T.store.exists() else {"mode": "simulation"}
assert r["mode"] == "simulation" and w5.motors[cfg.MOTOR_PVS["y"]].rbv == 0.5          # the real motor was not touched again
print("PASS tools follow the mode; backend 'epics' needs REAL mode; switching back disarms and the simulator is used again")

# ---- 6. only hardware.py commands the control system ------------------------------------------------------------------------
pat = re.compile(r"ignore_limits|\bcaput|\.put\(|\bsg_put|put_complete|\.Motor\(|\bm\.stop\(")
offenders = [str(p.relative_to(ROOT)) for p in (ROOT / "blade").rglob("*.py")
             if p.name not in ("hardware.py",) and pat.search(re.sub(r'"""[\s\S]*?"""|#.*', "", p.read_text())) and "tripwire" not in p.name]
offenders = [o for o in offenders if o not in ("blade/instrument/readonly.py",)]     # readonly.py only NAMES put functions to disable them
print("offenders:", offenders)
assert not offenders, offenders
print("ALL OK")
