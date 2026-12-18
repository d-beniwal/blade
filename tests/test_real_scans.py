"""Scans on the REAL beamline (fake control system, no hardware): a scan of any mapped motor-record control reads the real scalers / camera, is vetted as a whole BEFORE its first
move (device ticked, mapped, soft limits, units), and refuses everything else. Run: python -I tests/test_real_scans.py"""
import json, os, sys, tempfile
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT)); sys.path.insert(0, str(Path(__file__).resolve().parent))
os.environ["BLADE_DEVICES"] = tempfile.mkdtemp(); os.environ["BLADE_RUNS"] = tempfile.mkdtemp()
os.environ.setdefault("BLADE_HOME", tempfile.mkdtemp()); os.environ.setdefault("BLADE_TRACK_S", "0")
import numpy as np
from dataclasses import replace
from blade import mode, access, registry
from blade.instrument import pvmap
from blade.instrument.hardware import EpicsInstrument, MoveRefused
import fake_control_system as F

ICPV = pvmap.load_ics()["icB1"]
LENS = "lens1E.x"                      # a mapped motor-record control that is NOT one of the station's five motors
REC = pvmap.load_controls()[LENS].pv

class W(F.World):
    def read(self, pv):
        if pv == ICPV.time_pv:
            return ("ok", "1.0")
        if pv == ICPV.counts_pv:                                         # a rate peaked at lens x = 1.0 mm (1000 kHz max would clip, keep it under)
            x = self.motors[REC].rbv
            return ("ok", str(5000.0 + 400000.0 * np.exp(-((x - 1.0) / 0.6) ** 2)))
        return super().read(pv)

w, inst = F.build_verified(allow=True)
w2 = W(); w2.motors = w.motors
w2.motors[REC] = F.FakeMotor(REC, 0.0, "mm", lo=-5.0, hi=5.0)
inst = EpicsInstrument(reader=w2, motor_factory=w2.factory, audit_path=Path(tempfile.mkdtemp()) / "cmd.jsonl", settle_frames=2)
log = inst._audit
_uid = [0]
def _grab(cam):
    _uid[0] += 1
    return _uid[0], np.ones((8, 8))
inst._grab_fn = _grab
assert LENS in inst.writable_controls and inst.writable_controls[LENS] == ("gen", REC)
assert "und.gap" not in inst.writable_controls and not any(k.startswith(("hem.", "foil", "atten", "fs")) for k in inst.writable_controls)
mode.set_mode("real", confirm="REAL BEAMLINE", instrument=inst)
registry.load_modules()
scan = registry.TOOLS["vbl_scan"].fn

def moved():
    return len(w2.motors[REC].moves)

# 1. default deny: the whole scan is refused before anything moves
try:
    scan(LENS, -1.0, 3.0, n=9); raise AssertionError("scanned a device that is not ticked")
except MoveRefused as e:
    assert "not allowed" in str(e), e
assert moved() == 0
print("PASS an un-ticked device: the scan is refused up front, nothing moved")

# 2. ticked: runs, reads the real scaler, finds the peak, reports the starting readback
access.set_many([REC], True)
r = scan(LENS, -1.0, 3.0, n=21, dwell_s=0.0)
assert r["mode"] == "real" and abs(r["peak"] - 1.0) < 0.1 and r["before"] == 0.0 and r["record"] == REC and moved() > 0, r
print("PASS ticked: real scan reads the real scaler, peak %.3f, left at %.1f" % (r["peak"], r["left_at"]))

# 3. a range outside the soft limits is refused as a whole (no partial move), even if the first points are fine
n0 = moved()
try:
    scan(LENS, 0.0, 9.0, n=10, dwell_s=0.0); raise AssertionError("scanned beyond the soft limits")
except MoveRefused as e:
    assert "soft limits" in str(e), e
assert moved() == n0
# the simulator's own range is a second fence
try:
    scan(LENS, 0.0, 50.0, n=5, dwell_s=0.0); raise AssertionError
except MoveRefused:
    pass
assert moved() == n0
print("PASS out-of-limits scan refused before the first move")

# 4. what real scans do not do
for kw, why in ((dict(control="und.gap", start=10.0, stop=10.2), "cannot be commanded"), (dict(control=LENS, start=0, stop=1, detector="mu_t"), "simulator-only")):
    try:
        scan(n=5, dwell_s=0.0, **kw); raise AssertionError(kw)
    except (MoveRefused, mode.ModeError) as e:
        assert why in str(e), e
try:
    scan(LENS, 0, 1, n=5, detector="icZZZ"); raise AssertionError
except ValueError:
    pass
assert moved() == n0
c = scan(LENS, 0.0, 1.0, n=3, detector="cam_sum:gh1", dwell_s=0.0)
assert c["detector"] == "cam_sum:gh1" and len(c["y"]) == 3
print("PASS und.gap / mu_t / unknown detectors refused; cam_sum reads the real camera")

# 5. un-tick between two scans: the next scan is refused; the audit log never shows a command for it
access.set_many([REC], False)
n1 = moved()
try:
    scan(LENS, 0.0, 1.0, n=3, dwell_s=0.0); raise AssertionError
except MoveRefused:
    pass
assert moved() == n1
lines = [json.loads(l) for l in log.read_text().splitlines()]
assert any(l["event"] == "refused" and "access" in str(l.get("why")) for l in lines) and sum(l["event"] == "command" for l in lines) >= 1
print("PASS un-ticking stops the next scan; refusals are in the audit log")

# 6. the other tools: ICs and frames from the real devices; list_controls flags what is commandable
ics = registry.TOOLS["vbl_read_ics"].fn()
assert ics["mode"] == "real" and "icB1" in ics["ic_kHz"]
fr = registry.TOOLS["vbl_get_frame"].fn(camera="gh1", save=False)
assert fr["mode"] == "real"
lc = registry.TOOLS["vbl_list_controls"].fn("lens1E")
assert lc[LENS]["real_commandable"] is True and registry.TOOLS["vbl_list_controls"].fn("und")["und.gap"]["real_commandable"] is False
print("PASS vbl_read_ics / vbl_get_frame use the real devices; vbl_list_controls flags real_commandable")
mode.set_mode("simulation")
print("real scans OK")
