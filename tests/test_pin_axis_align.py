"""Pin -> rotation-axis alignment (procedures/pin_axis_align.py + the live job behind the /vbl panel), simulation only. Run: python -I tests/test_pin_axis_align.py
 1. from several misalignments of samE.x / samE.z the routine converges (|a|, |b| < 2 um by its own measurement) AND the simulator's hidden truth agrees (< 2 um), in few frames, and
    leaves omega at 0; a pin that leaves the field of view early (reach < 90 deg) is handled by the bisection and more passes.
 2. apply=False moves only omega (x, z unchanged) and proposes; no pin in view -> refused with a reason, nothing moved; a read-only instrument stops at the first move (ReadOnlyError, no crash).
 3. should_stop ends the run cleanly; progress events carry start / measure / move / pass / done.
 4. the GUI job (blade/vbl_api): start -> poll -> converged result, a second start while running is refused, events are polled incrementally, stop works."""
import os, sys, tempfile, time
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ["BLADE_RUNS"] = tempfile.mkdtemp()
from blade.instrument.sim import SimInstrument
from blade.instrument.base import Instrument
from blade.procedures.pin_axis_align import align_pin_axis
from blade import vbl_api


def ok(m):
    print("PASS", m)


def sim(dx=0.0, dz=0.0, seed=0, scenario="ready_for_pin"):
    inst = SimInstrument(seed=seed, scenario=scenario)
    inst.set("samE.x", inst.ctl("samE.x") + dx)
    inst.set("samE.z", inst.ctl("samE.z") + dz)
    return inst


def truth_um(inst):
    s = inst.world.pin_state(0.0)
    return s["a"] * 1e3, s["b"] * 1e3


# ---- 1. convergence, checked against the hidden truth
for dx, dz, seed in [(0.05, -0.05, 0), (-0.15, 0.10, 1), (0.0, 0.35, 0), (0.0, -0.6, 2)]:
    inst = sim(dx, dz, seed)
    r = align_pin_axis(inst)
    a, b = truth_um(inst)
    assert r["converged"] and abs(a) < 2 and abs(b) < 2, (dx, dz, r["summary"], a, b)
    bc = r["beam_centering"]            # then the axis goes onto the beam measured with the pin out of view; the pin is back where it was (a, b still < 2 um, checked above)
    assert bc["ok"] and abs(bc["axis_minus_beam_um"]) < 2 and all(abs(v) < 3 for v in bc["verify_um_from_beam"].values()) and abs(inst.ctl("samE.aerox") - 0.1) > 1e-4, bc
    assert r["frames"] < 60 and abs(inst.ctl("samE.ry")) < 1e-6, (r["frames"], inst.ctl("samE.ry"))
    assert r["passes"][-1]["reach_minus_deg"] == 90 and r["passes"][-1]["reach_plus_deg"] == 90, r["passes"][-1]
    if abs(dz) > 0.3:
        assert r["passes"][0]["reach_minus_deg"] < 90 or r["passes"][0]["reach_plus_deg"] < 90, "expected a limited first reach"
    print("   dx %+.2f dz %+.2f: %d pass(es), %d frames, truth a %+.2f b %+.2f um" % (dx, dz, len(r["passes"]), r["frames"], a, b))
# the user's first GUI run: samE.z about -1 mm (pin ~1 mm off the axis): the pin leaves the view within ~20 deg, so pass 1 has a limited reach, then the reach grows to 90
for z in (-1.03, 0.9, -8.5):
    inst = sim(0.0, 0.0, 1)
    inst.set("samE.x", -0.34); inst.set("samE.z", z)
    r = align_pin_axis(inst)
    a, b = truth_um(inst)
    assert r["converged"] and abs(a) < 2 and abs(b) < 2 and r["passes"][0]["reach_minus_deg"] < 30 and r["frames"] < 60, (z, r["summary"])
    assert r["passes"][-1]["reach_plus_deg"] == 90, r["passes"][-1]
ok("converges from several misalignments (also when the pin leaves the view early); hidden truth < 2 um; omega back at 0")

# ---- 2. proposal-only, refusal, read-only
inst = sim(-0.15, 0.10, 1)
x0, z0 = inst.ctl("samE.x"), inst.ctl("samE.z")
r = align_pin_axis(inst, apply=False)
assert r["ok"] and not r["converged"] and inst.ctl("samE.x") == x0 and inst.ctl("samE.z") == z0 and not r["moves"], r
assert r["passes"][0]["x_mm"] is not None and r["passes"][0]["z_mm"] is not None
r = align_pin_axis(sim(scenario="startup"))
assert not r["converged"] and r["reason"] and r["frames"] == 1 and not r["moves"], r


class RO(SimInstrument):
    def set(self, name, value):
        return Instrument.set(self, name, value)


r = align_pin_axis(RO(seed=0, scenario="ready_for_pin"))
assert not r["converged"] and r.get("error") == "ReadOnlyError", r
ok("apply=False proposes without moving x/z; no pin -> refused; a read-only instrument stops at the first move")

# ---- 3. stop + events
ev = []
inst = sim(-0.15, 0.10, 1)
r = align_pin_axis(inst, progress=ev.append, should_stop=lambda: sum(e["kind"] == "measure" for e in ev) >= 3)
assert r["stopped"] and not r["converged"], r
ev = []
align_pin_axis(sim(0.05, -0.05), progress=ev.append)
kinds = {e["kind"] for e in ev}
assert kinds >= {"start", "measure", "move", "pass", "done"} and ev[0]["kind"] == "start" and ev[-1]["kind"] == "done", kinds
ok("stop ends the run cleanly; events: " + ", ".join(sorted(kinds)))

# ---- 4. the GUI job
vbl_api.reset({"scenario": "ready_for_pin", "seed": 1})
vbl_api.apply_set({"name": "samE.x", "value": -0.245})
vbl_api.apply_set({"name": "samE.z", "value": 0.06})
s = vbl_api.pin_align_start({"camera": "gh1", "pace_s": 0})
assert s["started"], s
again = vbl_api.pin_align_start({"camera": "gh1", "pace_s": 0})
assert not again["started"], again
seen, n, t0 = 0, 0, time.time()
while time.time() - t0 < 120:
    st = vbl_api.pin_align_status(n)
    n = st["n"]
    seen += len(st["events"])
    if not st["running"]:
        break
    time.sleep(0.3)
st = vbl_api.pin_align_status(0)
assert not st["running"] and st["result"]["converged"] and seen == st["n"] and st["n"] == len(st["events"]) > 10, st["result"] and st["result"]["summary"]
ok("GUI job: started, second start refused, events polled incrementally (%d), converged: %s" % (seen, st["result"]["summary"][:70]))
vbl_api.apply_set({"name": "samE.z", "value": 0.2})                      # a long job can be stopped
vbl_api.pin_align_start({"camera": "gh1", "pace_s": 0.3})
time.sleep(1.0)
assert vbl_api.pin_align_stop()["stopping"]
t0 = time.time()
while vbl_api.pin_align_status(0)["running"] and time.time() - t0 < 30:
    time.sleep(0.2)
st = vbl_api.pin_align_status(0)
assert not st["running"] and st["result"]["stopped"], st["result"]
ok("GUI job stops on request")
print("ALL OK")
