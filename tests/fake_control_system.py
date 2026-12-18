"""Fake control system shared by tests/test_real_mode*.py: FakeMotor/World + build helpers (no EPICS, no network)."""
import json, sys, tempfile
from dataclasses import replace
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from blade import config as cfg
from blade.instrument.hardware import EpicsInstrument


class FakeMotor:
    def __init__(self, rec, rbv, egu="mm", lo=-50.0, hi=50.0, arrive=True, velo=1000.0):
        self.rec, self.rbv, self.egu, self.lo, self.hi, self.arrive, self.velo = rec, rbv, egu, lo, hi, arrive, velo
        self.moves, self.stopped = [], 0
    def get(self, f):
        return {"RBV": self.rbv, "EGU": self.egu, "LLM": self.lo, "HLM": self.hi, "DMOV": 1, "VELO": self.velo, "ACCL": 0.1, "BDST": 0.0, "BVEL": self.velo}[f]
    def move(self, target, wait=True, ignore_limits=False, timeout=60):
        assert wait and not ignore_limits
        self.moves.append(target)
        if self.arrive:
            self.rbv = target
    def stop(self):
        self.stopped += 1


class World:
    def __init__(self):
        self.motors = {}
    def factory(self, rec):
        return self.motors[rec]
    def read(self, pv):
        rec, fld = pv.rsplit(".", 1)
        return ("ok", str(self.motors[rec].rbv)) if fld == "RBV" and rec in self.motors else ("no_response", "")


def build_verified(scale=1.0, offset=0.0, allow=True, **motor_kw):
    w = World()
    names = {cfg.MOTOR_NAMES[r]: (r, cfg.MOTOR_PVS[r]) for r in ("omega", "x", "y", "z", "base")}
    for n, (role, rec) in names.items():
        w.motors[rec] = FakeMotor(rec, 0.0, "deg" if role == "omega" else "mm", **motor_kw)
    inst = EpicsInstrument(reader=w, motor_factory=w.factory, audit_path=Path(tempfile.mkdtemp()) / "cmd.jsonl", settle_frames=2)
    inst.map = {k: (replace(e, status="verified", scale=scale, offset=offset) if k in names else e) for k, e in inst.map.items()}
    if allow:                                           # Devices-page access list: tick the five station motors (needs $BLADE_DEVICES to point at a temp dir)
        from blade import access
        f = access._file(); f.parent.mkdir(parents=True, exist_ok=True)       # written directly: a renamed test twin has no inventory to validate against
        f.write_text(json.dumps({"allowed": {rec: True for _, rec in names.values()}}))
    return w, inst
