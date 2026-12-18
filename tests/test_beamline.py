"""ACTIVE BEAMLINE (blade/beamline.py): one global selection that compartmentalises profile, twin, PV maps, simulator, per-beamline folders, runs and the real motors.
A second, TEST beamline (profile `bl2`, twin `TEST-2`: a copy of 1-ID with different PV names) is built in a temp dir so switching can be exercised; only `s1id` is shipped selectable.
No hardware, no network. Run: python -I tests/test_beamline.py"""
import json, os, shutil, subprocess, sys, tempfile, threading, urllib.request, urllib.error
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT)); sys.path.insert(0, str(ROOT / "tests"))

tmp = Path(tempfile.mkdtemp())
(tmp / "profiles" / "bl2").mkdir(parents=True)
(tmp / "twins").mkdir()
os.symlink(ROOT / "beamline_twins" / "1-ID", tmp / "twins" / "1-ID")
os.symlink(ROOT / "beamline_twins" / "tools", tmp / "twins" / "tools")
shutil.copytree(ROOT / "beamline_twins" / "1-ID", tmp / "twins" / "TEST-2", ignore=shutil.ignore_patterns("physics", "sources", "hutches", "assemblies"))
def renamed(text):
    return text.replace("1ide1:m", "t2e1:m").replace("1ide:m9", "t2e:m9")
for f in ("control_pv_map.json",):
    p = tmp / "twins" / "TEST-2" / f; p.write_text(renamed(p.read_text()))
prof = json.loads(renamed((ROOT / "profiles" / "s1id" / "default_config.json").read_text()))
prof.update(beamline="Test beamline 2", twin="TEST-2", selectable=True)
(tmp / "profiles" / "bl2" / "default_config.json").write_text(json.dumps(prof))
env = dict(BLADE_PROFILES_DIR=str(tmp / "profiles"), BLADE_TWINS_DIR=str(tmp / "twins"), BLADE_STATE_FILE=str(tmp / "state.json"), BLADE_KNOWLEDGE=str(tmp / "knowledge"))
os.environ.update(env)
os.environ.setdefault("BLADE_HOME", tempfile.mkdtemp()); os.environ.setdefault("BLADE_TRACK_S", "0")
os.environ.pop("BLADE_RUNS", None); os.environ.pop("BLADE_PROFILE", None); os.environ.pop("BLADE_KB", None); os.environ.pop("KB_ROOT", None)

from blade import beamline, config as cfg, paths, mode
from blade.instrument import pvmap
from blade.vbl import store, world as W
import fake_control_system as F


def ok(m):
    print("PASS", m)

# ---- 1. what is offered; capabilities
assert [b.id for b in beamline.available()] == ["bl2", "s1id"] or [b.id for b in beamline.available()] == ["s1id", "bl2"]     # sorted by label: "APS 1-ID", "Test beamline 2"
assert "demo" not in [b.id for b in beamline.available()] and "demo" in cfg.profiles()
assert beamline.current_id() == "s1id" and beamline.twin() == "1-ID" and cfg.PROFILE == "s1id"
b1 = beamline.info("s1id")
assert b1.has_twin and b1.has_simulator and b1.has_real and b1.stations == ["E"] and "gh1" in b1.cameras
assert not beamline.info("demo").has_twin and not beamline.info("demo").selectable
ok("only selectable profiles are offered (demo hidden but loadable); capabilities reported; default beamline is s1id / twin 1-ID")

# ---- 2. per-beamline folders: runs + virtual-beamline session
rd1 = paths.runs_dir()
assert rd1 == tmp / "knowledge" / "1-ID" / "runs", rd1
store.reset(0, "startup"); assert store.exists()
st = beamline.set_current("bl2")
assert st["current"]["id"] == "bl2" and cfg.PROFILE == "bl2" and beamline.twin() == "TEST-2" and paths.runs_dir() == tmp / "knowledge" / "TEST-2" / "runs"
assert not store.exists(), "the 1-ID virtual-beamline session leaked into the other beamline"
store.reset(1, "startup"); assert store.exists() and (tmp / "knowledge" / "TEST-2" / "runs" / "vbl").is_dir()
from blade import kb_api
assert kb_api.kb_dir() == tmp / "knowledge" / "TEST-2" / "kb"
beamline.set_current("s1id")
assert store.exists() and paths.runs_dir() == rd1 and kb_api.kb_dir() == tmp / "knowledge" / "1-ID" / "kb"
ok("runs, vbl sessions and the knowledge-base folder are separate per beamline and follow the selection")

# ---- 3. profile / PV maps / simulator follow
beamline.set_current("bl2")
assert cfg.MOTOR_PVS["x"] == "t2e1:m34" and cfg.MOTOR_PVS["omega"] == "t2e:m9"
assert pvmap.load_controls()["samE.x"].pv == "t2e1:m34" and pvmap.load_controls("1-ID")["samE.x"].pv == "1ide1:m34"
assert W.load_sim()["z_m"] == W.load_sim("1-ID")["z_m"] and W.active_twin() == "TEST-2" and "samE.x" in W.control_specs()
w = W.VirtualBeamline(seed=0, scenario="startup"); assert w.twin == "TEST-2"
from blade.instrument.epics import EpicsReader
r = EpicsReader(reader=type("R", (), {"read": lambda s, pv: ("no_response", "")})())
assert r.twin == "TEST-2" and r.map["samE.y"].pv == "t2e1:m35"
assert W.CAMERAS == ["gh1", "pg1", "pg5", "retiga2"]
ok("config (motors/PVs), PV maps, simulator + control list, instruments and the VBL world all resolve to the active beamline; explicit twin= still works")

# ---- 4. persistence + new process
assert json.loads((tmp / "state.json").read_text())["beamline"] == "bl2"
out = subprocess.run([sys.executable, "-I", "-c", f"import sys;sys.path.insert(0,{str(ROOT)!r});from blade import beamline,config;print(beamline.current_id(),config.PROFILE,beamline.twin())"],
                     capture_output=True, text=True, env={**os.environ}, cwd=str(tmp)).stdout.split()
assert out == ["bl2", "bl2", "TEST-2"], out
out = subprocess.run([sys.executable, "-I", "-c", f"import sys;sys.path.insert(0,{str(ROOT)!r});from blade import beamline;print(beamline.current_id())"],
                     capture_output=True, text=True, env={**os.environ, "BLADE_PROFILE": "s1id"}, cwd=str(tmp)).stdout.split()
assert out == ["s1id"], out
ok("the selection is remembered per workstation (a new process starts on it); $BLADE_PROFILE overrides")

# ---- 5. refusals
for bad in ("nope", "demo"):
    try:
        beamline.set_current(bad); raise AssertionError(bad)
    except beamline.BeamlineError:
        pass
busy = {"why": "a job is running"}
beamline.busy_check("test job", lambda: busy["why"])
try:
    beamline.set_current("s1id"); raise AssertionError("switched while busy")
except beamline.BeamlineError as e:
    assert "busy" in str(e) and beamline.current_id() == "bl2"
busy["why"] = ""
beamline.busy_check("test job", lambda: "")
ok("unknown / template profiles and a busy job refuse the switch; the selection is unchanged")

# ---- 6. REAL mode is armed for ONE beamline: bl2's motors, logged with the beamline, blocks switching, refuses after a profile change
w2, inst = F.build_verified()
assert all(rec.startswith("t2e") for rec in w2.motors), list(w2.motors)
mode.set_mode("real", confirm="REAL BEAMLINE", instrument=inst)
assert mode.status()["beamline"]["id"] == "bl2"
try:
    beamline.set_current("s1id"); raise AssertionError("switched beamline while REAL")
except beamline.BeamlineError as e:
    assert "REAL" in str(e)
inst.set("samE.y", 0.4)
rec = [json.loads(l) for l in open(inst._audit)]
assert rec and all(r["beamline"] == "bl2" for r in rec), rec[:2]
cfg.load("s1id")                                  # e.g. a run of another profile loaded its own motors into blade.config
from blade.instrument.hardware import MoveRefused
try:
    inst.set("samE.y", 0.5); raise AssertionError("moved after the profile changed")
except MoveRefused as e:
    assert "profile" in str(e)
cfg.load("bl2")
inst.set("samE.y", 0.5)                           # back on the armed profile: works again
mode.set_mode("simulation")
beamline.set_current("s1id")
ok("REAL mode is armed for one beamline: its motors, logged with the beamline, no switching while REAL, a profile change blocks every move")

# ---- 7. real mode needs a real description
import dataclasses
orig_info = beamline.info
beamline.info = lambda pid: dataclasses.replace(orig_info(pid), has_real=False)
try:
    mode.set_mode("real", confirm="REAL BEAMLINE", instrument=inst); raise AssertionError("armed a beamline without a real description")
except mode.ModeError as e:
    assert "not available" in str(e)
beamline.info = orig_info
ok("a beamline without a real-beamline description cannot enter REAL mode")

# ---- 8. runs + MCP tools
from blade import registry, session
registry.load_modules()
r = registry.invoke("list_beamlines")
assert r["current"]["id"] == "s1id" and {b["id"] for b in r["available"]} == {"s1id", "bl2"}
registry.invoke("set_beamline", beamline_id="bl2")
assert registry.invoke("get_beamline")["beamline"]["id"] == "bl2" and registry.invoke("get_mode")["beamline"]["id"] == "bl2"
run = session.Run.create("sim", 0, None, "gh1")
assert str(run.dir).startswith(str(tmp / "knowledge" / "TEST-2" / "runs")) and run.state["profile"] == "bl2"
registry.invoke("set_beamline", beamline_id="s1id")
ok("MCP tools list/get/set the beamline; a new run belongs to the active beamline (profile stored in the run, folder under its runs)")

# ---- 9. GUI: ribbon first paint, endpoints, guard, REAL blocks
from blade.gui import H, _Server
srv = _Server(("127.0.0.1", 0), H); threading.Thread(target=srv.serve_forever, daemon=True).start()
base = f"http://127.0.0.1:{srv.server_address[1]}"
def call(path, body=None, hdr=True):
    h = {"Content-Type": "application/json"}
    if hdr: h["X-Blade-Edit"] = "1"
    req = urllib.request.Request(base + path, data=None if body is None else json.dumps(body).encode(), method="GET" if body is None else "POST", headers=h)
    try:
        r = urllib.request.urlopen(req); return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()
st, b = call("/vbl")
page = b.decode()
nav_html = page.split('id="bnav"', 1)[1].split("</nav>", 1)[0]
assert nav_html.index('id="bmode"') < nav_html.index('id="bbl"') < nav_html.index('class="pages"'), "order: mode, then beamline, then the pages"
assert nav_html.index('class="mark"') < nav_html.index('id="bmode"')
assert '<option value="s1id" selected>APS 1-ID</option>' in nav_html and '<option value="bl2">Test beamline 2</option>' in nav_html and "SIMULATION" in nav_html
assert 'data-tab-status="loop"' in nav_html and "cached device sync" in nav_html and 'data-section-status="vbl-pill"' in page and 'class="real-only' in page
d = json.loads(call("/api/beamline")[1]); assert d["current"]["id"] == "s1id" and d["mode"] == "SIMULATION" and len(d["available"]) == 2
assert call("/api/beamline/set", {"id": "bl2"}, hdr=False)[0] == 403
st, b = call("/api/beamline/set", {"id": "bl2"}); assert st == 200 and json.loads(b)["current"]["id"] == "bl2"
assert json.loads(call("/api/mode")[1])["beamline"]["id"] == "bl2"
page = call("/loop")[1].decode(); assert '<option value="bl2" selected>Test beamline 2</option>' in page
assert json.loads(call("/api/profiles")[1])["active"] == "bl2"
assert json.loads(call("/api/loop/state")[1])["mapping"][0]["pv"].startswith("t2e")
w3, inst3 = F.build_verified()
mode.set_mode("real", confirm="REAL BEAMLINE", instrument=inst3)
st, b = call("/api/beamline/set", {"id": "s1id"}); assert st == 400 and "REAL" in json.loads(b)["error"]
page = call("/loop")[1].decode(); assert "REAL BEAMLINE" in page.split('id="bmode"', 1)[1][:400] and "disabled" in page.split('id="bblsel"', 1)[1][:200]
assert "LIVE: sync reads the devices" in page
mode.set_mode("simulation")
st, b = call("/api/beamline/set", {"id": "s1id"}); assert st == 200
ok("GUI: mode block, then beamline dropdown, then pages (server-rendered); section chips inherit the mode; /api/beamline/set needs the header, is refused while REAL, and every page/API follows")

beamline.set_current("s1id", persist=False)
print("ALL OK")
