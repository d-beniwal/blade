"""Pin tools on the REAL code path (EpicsInstrument over fake motors; camera
frames rendered from the simulator world).  No hardware is touched."""
import os, sys, tempfile
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE)); sys.path.insert(0, HERE)
os.environ["BLADE_HOME"] = tempfile.mkdtemp(); os.environ["BLADE_DEVICES"] = tempfile.mkdtemp()
os.environ["BLADE_RUNS"] = tempfile.mkdtemp(); os.environ["BLADE_TRACK_S"] = "0"
import pin_real_harness as P
from blade import registry
registry.load_modules()

def run(scn, tool, **kw):
    inst, sim, motors = P.build(scn)
    r = registry.invoke(tool, camera="gh1", **kw)
    return inst, sim, motors, r

# geometry: reads only
inst, sim, motors, r = run("ready_for_pin", "vbl_pin_geometry")
assert not any(getattr(m, "n_moves", 0) for m in motors.values()), "geometry moved something"
print("geometry ok")

# find pin from several starts (parked ones need the aero X centre)
for scn, kw in [("ready_for_pin", {}), ("startup", {"aerox_centre": 0.1})]:
    inst, sim, motors, r = run(scn, "vbl_find_pin", **kw)
    assert r.get("found"), (scn, r)
    print("find", scn, "ok")

# centre pin and axis alignment from a found state
inst, sim, motors, r = run("ready_for_pin", "vbl_centre_pin")
assert r.get("converged", True), r
inst, sim, motors, r = run("ready_for_pin", "vbl_align_pin_axis")
assert r.get("converged", True), r
print("centre / align ok")
print("PASS")
