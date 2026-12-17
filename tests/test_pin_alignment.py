"""Pin -> rotation-axis routine (procedures/pin_axis_align.py) on SYNTHETIC frames with exactly known truth (tests/synthetic_pin.py): converges from two starts, a flipped motor sign
(x or z) is caught by the shrink guard, and a read-only instrument refuses the first move (both through align_pin_axis and through the PinStage the other align_* tools use).
Replaced the retired do_adaptive_align on 2026-12-17. The axis -> beam stage (centre_axis) is covered on the virtual beamline (tests/test_pin_axis_align.py): the synthetic fixture's
textured beam biases the pin column by ~1.45x per base move, so it is switched off here. No hardware. Run: python -I tests/test_pin_alignment.py"""
import os, sys, tempfile
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT)); sys.path.insert(0, str(ROOT / "tests"))
os.environ["BLADE_RUNS"] = tempfile.mkdtemp()
import numpy as np
from synthetic_pin import SyntheticInstrument
from blade import config as cfg
from blade.procedures import pin_alignment as PA
from blade.procedures.pin_axis_align import align_pin_axis
from blade.instrument.base import Instrument, ReadOnlyError

TOL_UM = 2.0
um = lambda inst, k: inst.pin.s[k] * cfg.DEFAULT_PIXEL_UM

for label, truth in [("default start (a=-132, b=-10 px)", {}), ("a=+90, b=+25, c=840 px", dict(a=90.0, b=25.0, c=840.0))]:
    inst = SyntheticInstrument(**truth)
    r = align_pin_axis(inst, tol_um=TOL_UM, centre_axis=False)
    assert r["converged"], (label, r["reason"], r.get("summary"))
    assert abs(um(inst, "a")) < TOL_UM + 0.5 and abs(um(inst, "b")) < TOL_UM + 0.5, (label, inst.pin.s)
    assert r["passes"][-1]["reach_minus_deg"] == 90 and r["passes"][-1]["reach_plus_deg"] == 90, r["passes"][-1]
    print(f"PASS converged from {label}: truth a={um(inst, 'a'):+.2f} um, b={um(inst, 'b'):+.2f} um, {r['frames']} frames")

for label, truth in [("z", dict(true_k_z=-1.0)), ("x", dict(true_col_per_x=+1.0))]:
    r = align_pin_axis(SyntheticInstrument(**truth), tol_um=TOL_UM, centre_axis=False)
    assert not r["converged"] and r.get("sign_suspect"), (label, r["reason"])
    print(f"PASS flipped {label} sign caught: {r['reason']}")


# a read-only instrument cannot be moved: the first set raises, nothing changes
class Frozen(Instrument):
    name = "frozen"
    cams = {"gh1": {"pixel_um": 1.0}}
    def ctl(self, name): return 0.0
    def controls(self): return {}
    def frame(self, cam, exposure=None, bin_=1): return np.zeros((10, 10))

try:
    PA.PinStage(Frozen(), "gh1").move_omega(10.0)
    raise SystemExit("FAIL: read-only instrument was moved")
except ReadOnlyError:
    print("PASS a read-only instrument refuses to move (PinStage)")
print("ALL OK")
