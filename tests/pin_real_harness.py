"""Closed-loop harness for the pin tools on the REAL code path: EpicsInstrument + fake motor records + fake camera stream, all backed by the simulator world (same numbers both ways,
so this tests the wiring - mapping, units, chunking, locks, frames, checkpoints, tools - not the physics frame). Used by tests/test_pin_real_path.py."""
import os, sys, tempfile, itertools
from pathlib import Path
from dataclasses import replace
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from blade import config as cfg
from blade.instrument.sim import SimInstrument
from blade.instrument.hardware import EpicsInstrument
from blade.vbl import imaging
import json


class WorldMotor:
    def __init__(self, world_inst, name, rec, unit):
        self.w, self.name, self.rec, self.unit = world_inst, name, rec, unit
        lo, hi = world_inst.world.sim and world_inst.controls()[name][:2]
        self.lo, self.hi = lo, hi
        self.moves, self.stopped = [], 0
    def get(self, f):
        return {"RBV": self.w.ctl(self.name), "EGU": self.unit, "LLM": self.lo, "HLM": self.hi, "DMOV": 1, "VELO": 1000.0, "ACCL": 0.1, "BDST": 0.0, "BVEL": 1000.0}[f]
    def move(self, target, wait=True, ignore_limits=False, timeout=60):
        assert wait and not ignore_limits
        self.moves.append(target)
        self.w.set(self.name, target)
    def stop(self):
        self.stopped += 1


class FakeReader:
    def __init__(self, motors):
        self.motors = motors
    def read(self, pv):
        rec, fld = pv.rsplit(".", 1)
        m = self.motors.get(rec)
        return ("ok", repr(float(m.get(fld)))) if m is not None and fld in ("RBV", "LLM", "HLM") else ("no_response", "")


def build(scenario="ready_for_pin", seed=0, tick=True):
    """(real EpicsInstrument armed, world SimInstrument, motors by record)"""
    from blade import mode, access
    sim = SimInstrument(seed=seed, scenario=scenario)
    motors = {}
    probe = EpicsInstrument(reader=FakeReader({}), motor_factory=lambda r: None, audit_path=Path(tempfile.mkdtemp()) / "c.jsonl")
    for name, (role, rec) in probe.writable_controls.items():
        unit = "deg" if role == "omega" else "mm"
        if name in sim.controls():
            motors[rec] = WorldMotor(sim, name, rec, unit)
    inst = EpicsInstrument(reader=FakeReader(motors), motor_factory=lambda r: motors[r], audit_path=Path(tempfile.mkdtemp()) / "cmd.jsonl", settle_frames=2)
    uid = itertools.count(1)
    def grab(cam):
        return next(uid), imaging.render(sim.world, cam, bin_=1)
    inst._grab_fn = grab
    inst.map = {k: (replace(e, status="verified", scale=1.0, offset=0.0) if e.pv in motors else e) for k, e in inst.map.items()}
    if tick:
        f = access._file(); f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps({"allowed": {rec: True for rec in motors}}))
    mode.set_mode("real", confirm="REAL BEAMLINE", instrument=inst)
    return inst, sim, motors
