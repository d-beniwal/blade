"""`EpicsInstrument`: the REAL beamline as a WRITABLE `Instrument` - used only in REAL BEAMLINE mode (blade/mode.py). User decision 2026-12-17 (supersedes the read-only phase of
2026-11-15). Together with blade/mode.py this is the ONLY code in BLADE that commands the control system.

Where the connection logic comes from: the first BLADE iteration (`balign/epics_backend.py`, commits 7ce01fb..d3372d0; hardware-tested 2026-10-28) - kept the same way:
  * a motor is a pyepics `epics.Motor(<record>)`; a move is `m.move(target, wait=True, ignore_limits=False, timeout=MOVE_TIMEOUT_S)`;
  * before the first move: the record's units (.EGU) must read back as mm (omega: deg), the target must lie inside the record's soft limits (.LLM/.HLM);
  * every move is a chunk of at most MAX_STEP_PIN_MM (samE.x/y/z) / MAX_STEP_BASE_MM (aero X base) in the record's own units (the old CLI's `move_split`);
  * after every chunk: wait for DMOV == 1, then check that RBV is where it was told to go (tolerance as before), else raise - nothing is retried silently;
  * rotation is limited to +-MAX_ROT_DEG; fail early at connect time if a motor is unreachable;
  * images: the PVA NTNDArray stream of the camera that is ALREADY acquiring (the IOC is never touched); after a move, frames are discarded until `settle_frames` NEW
    unique ids have arrived, so the frame returned was exposed after the stage stopped.
What changed from the old backend (the logic above is unchanged):
  * BLADE's procedures speak SIMULATOR control names and absolute values (`inst.set("samE.y", 25.5)`); the real value comes through the verified control_pv_map.json entry
    (sim = scale*raw + offset, so raw = (sim - offset)/scale). An unverified mapping means NO move (user rule: no guessed assignments).
  * only the five motors of the active station (profile `stations.<hutch>.motors`: omega, x, y, z, base) can be commanded - exactly the set hardware-tested in October. Slits,
    undulator, mono, filters, ... are not writable here: `set` refuses them. Adding one is a deliberate, separate step (profile + a test).
  * writes need ARMING (blade.mode.set_mode('real', confirm=...)); an unarmed instrument is as read-only as `EpicsReader`.
  * every command (and refusal) is appended to ~/.blade/beamlines/<beamline>/audit/commands.jsonl.
Reads still go through blade/instrument/readonly.py (name allow-list, GET only)."""
import json
import math
import os
import threading
from contextlib import contextmanager
import time
import numpy as np
from datetime import datetime, timezone
from .. import config as cfg
from .. import paths
from .. import access
from .base import ReadOnlyError
from .epics import EpicsReader, _GetOnlyChannel, validate_name, Unmapped
from .readonly import Reader, attach_thread
try:
    import fcntl                                   # cross-process locks (GUI + MCP server can both command the beamline); absent on Windows
except ImportError:
    fcntl = None

ROLES = ("omega", "x", "y", "z", "base")
GENERIC_STEP = {"mm": 0.5, "deg": 0.25}     # chunk size for mapped motors other than the station's five (one set() is split into steps of at most this)
# controls that are never commandable through the generic path even if they were mapped: undulator / mono / foils / attenuators / shutters / cameras need their own reviewed drivers
GENERIC_EXCLUDED = ("und.", "hem.", "foil", "atten", "fs", "shutter", "ring.", "steer.", "gh1.", "pg1.", "pg5.", "retiga2.")
MAX_MOVE_MM = float(os.environ.get("BLADE_MAX_MOVE_MM", "10"))   # one linear move command may not travel farther than this (a typo, a wrong frame, or a simulator prior far from the real position is refused, not executed)
MAX_RUN_S = float(os.environ.get("BLADE_MAX_RUN_S", "30"))     # a motor is never commanded to run continuously for longer than this (hard watchdog; segments are planned shorter)
REST_S = float(os.environ.get("BLADE_REST_S", "10"))           # rest between two runs of one motor once MAX_RUN_S of motion has accumulated
RUN_MARGIN = 1.25                                              # predicted time (distance / VELO + ACCL + backlash) is multiplied by this when a move is split
MAX_CHUNKS = 200                      # one set() never turns into more chunks than this (a typo like 250 instead of 2.5 mm is refused, not executed)
PVA_REQUEST = "field(value,dimension,uniqueId,attribute,codec,uncompressedSize)"


class NotArmed(ReadOnlyError):
    """The instrument is connected but REAL BEAMLINE mode has not been armed: it may look, it may not move anything."""


class MoveRefused(RuntimeError):
    """A command was refused by a safety check BEFORE anything moved."""


class MoveFailed(RuntimeError):
    """A motor did not arrive (timeout / readback mismatch / unreachable) - the stage is wherever it stopped."""


def _default_motor_factory(record):
    import epics
    return epics.Motor(record)


class EpicsInstrument(EpicsReader):
    name = "epics"
    writable = True

    def __init__(self, twin=None, reader=None, backend="auto", timeout=2.0, motor_factory=None, grab=None, settle_frames=2, audit_path=None):
        tripwire_on = False
        try:
            import epics as _e
            tripwire_on = bool(getattr(_e, "_blade_tripwire", False))
        except ImportError:
            pass
        if tripwire_on and reader is None:
            raise MoveRefused("pyepics' write entry points were disabled in this process by the read-only reader (a read-only probe/snapshot ran earlier). "
                              "Restart the process, then switch to REAL BEAMLINE mode first.")
        super().__init__(twin=twin, reader=reader or Reader(backend, timeout, tripwire=False), backend=backend, timeout=timeout)
        if reader is None:
            try:
                import epics as _e
                _e._blade_real_mode = True                  # tells readonly.Reader not to install its write tripwire while this instrument lives (see release())
            except ImportError:
                pass
        self._factory = motor_factory or _default_motor_factory
        self._grab_fn = grab
        self.settle_frames = int(settle_frames)
        self._armed = False
        self._mlocks = {}                                   # motor record -> RLock: commands to one motor run one at a time
        self._duty = {}                                     # motor record -> [seconds of motion in the current burst, monotonic time the last run ended]
        self._plan_mx = threading.Lock()
        self._plan = {"owner": None, "depth": 0, "label": None, "fd": None}
        self._long = 0                                      # >0 inside long_moves() (a person-approved checkpoint restore)
        self._stopped = False                               # set by stop_all (operator STOP); cleared only by a deliberate arm()
        self._motors = {}
        self._chans = {}
        self._moved = True                                  # a frame taken before the first move still waits for fresh frames
        self._audit = audit_path
        # the commandable set: the active station's five motors, by simulator control name -> (role, record)
        from .. import beamline
        self.profile_id = cfg.PROFILE                        # the beamline profile whose motors this instrument was built from: every command re-checks it
        self.beamline = beamline.current_id()
        self.writable_controls = {cfg.MOTOR_NAMES[r]: (r, cfg.MOTOR_PVS[r]) for r in ROLES if r in cfg.MOTOR_PVS and r in cfg.MOTOR_NAMES}
        self.writable_controls.update(self._generic_controls())

    def _generic_controls(self):
        """Mapped motor-record controls beyond the station's five (user 2026-12-17: scans may use every motor-record device the person ticks): a control qualifies when its mapping is
        verified, its PV record is a MOTOR of this beamline's device inventory, its unit is mm or deg and it is not an undulator / mono / foil / shutter / camera control.
        Qualifying is not permission: every move still needs the green tick on the Devices page (blade/access.py)."""
        try:
            from .. import devices
            motors = {d["id"] for d in devices.inventory(self.twin)["devices"] if d["kind"] == "motor"}
        except Exception:
            return {}
        out = {}
        for name, e in self.map.items():
            unit = str(self._specs[name][2]).strip().lower() if name in self._specs else ""
            if e.usable and e.pv in motors and unit in GENERIC_STEP and not name.startswith(GENERIC_EXCLUDED) and name not in self.writable_controls:
                out[name] = ("gen", e.pv)
        return out

    # -- arming ---------------------------------------------------------------------------------------------------------------
    @property
    def armed(self):
        return self._armed

    def arm(self):
        self._armed = True
        self._stopped = False

    # -- exclusion: one plan at a time (threads AND processes), one command per motor at a time --------------------------------------------------
    def _lockdir(self):
        from .. import home
        d = home.beamline_dir(self.beamline, "locks")
        try:
            d.mkdir(parents=True, exist_ok=True)
        except OSError as ex:
            raise MoveRefused(f"cannot create the lock folder {d}: {ex} (no move without exclusion locks)") from ex
        return d

    def _flock(self, fname, wait_s):
        """Exclusive advisory file lock (blocks other threads and other BLADE processes on this machine). Returns the open file; the caller closes it to release."""
        if fcntl is None:
            return None
        f = open(self._lockdir() / fname, "a+")
        t0 = time.time()
        while True:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return f
            except OSError:
                if not self._armed:
                    f.close()
                    raise NotArmed("disarmed while waiting for a motor lock")
                if time.time() - t0 >= wait_s:
                    f.seek(0)
                    who = f.read().strip()[:200]
                    f.close()
                    raise MoveRefused(f"{fname}: still locked by another BLADE plan/process after {wait_s:g} s ({who or 'owner unknown'}); two commands must never drive one motor at once")
                time.sleep(0.05)

    @contextmanager
    def plan(self, label):
        """ONE PLAN AT A TIME. Every tool/procedure that can move motors runs inside this (the registry wraps all `moves=True` tools; `set` and a checkpoint restore enter it too). Re-entering
        from the same thread is allowed (a plan calls `set`); another thread or another BLADE process that tries to start a plan meanwhile is REFUSED immediately, not queued: two plans
        must never interleave commands on the same motors. STOP is never blocked by this."""
        me = threading.get_ident()
        with self._plan_mx:
            pl = self._plan
            if pl["owner"] not in (None, me):
                self._log(event="refused", why=f"plan '{label}' while '{pl['label']}' is running")
                raise MoveRefused(f"cannot start '{label}': the plan '{pl['label']}' is already moving the beamline (one plan at a time); wait for it to finish or press STOP")
            if pl["owner"] is None:
                fd = self._flock("plan.lock", 0.0)
                if fd is not None:
                    fd.seek(0); fd.truncate(); fd.write(json.dumps({"pid": os.getpid(), "plan": label, "utc": datetime.now(timezone.utc).isoformat(timespec="seconds")})); fd.flush()
                pl.update(owner=me, label=label, fd=fd, depth=0)
            pl["depth"] += 1
        try:
            yield
        finally:
            with self._plan_mx:
                pl["depth"] -= 1
                if pl["depth"] <= 0:
                    if pl["fd"] is not None:
                        pl["fd"].close()
                    pl.update(owner=None, label=None, fd=None, depth=0)

    @contextmanager
    def _motor_exclusive(self, rec):
        """Commands to one motor are strictly sequential: an in-process RLock plus a file lock for other BLADE processes."""
        lock = self._mlocks.setdefault(rec, threading.RLock())
        if not lock.acquire(timeout=max(60.0, 3 * MAX_RUN_S)):
            raise MoveRefused(f"{rec}: another command is still driving this motor")
        fd = None
        try:
            fd = self._flock("motor_" + rec.replace(":", "_").replace("/", "_") + ".lock", max(60.0, 3 * MAX_RUN_S))
            yield
        finally:
            if fd is not None:
                fd.close()
            lock.release()

    def _rest_if_needed(self, rec, est_s, name):
        """Duty cycle: at most MAX_RUN_S of accumulated motion, then REST_S of rest, then again. Called before every run segment; sleeps (interruptibly: STOP wakes it) when the next
        segment would push the current burst past MAX_RUN_S. Gaps of at least REST_S reset the burst."""
        d = self._duty.setdefault(rec, [0.0, None])
        now = time.monotonic()
        if d[1] is not None and now - d[1] >= REST_S:
            d[0] = 0.0
        if d[0] > 0 and d[0] + est_s > MAX_RUN_S:
            wait = REST_S - (now - d[1]) if d[1] is not None else REST_S
            self._log(event="rest", control=name, record=rec, rest_s=round(max(wait, 0), 1), burst_s=round(d[0], 1))
            end = time.monotonic() + max(wait, 0)
            while time.monotonic() < end:
                if not self._armed:
                    raise MoveFailed(f"{name}: stopped during the rest between runs (disarmed / operator STOP)")
                time.sleep(min(0.1, max(end - time.monotonic(), 0)))
            d[0] = 0.0

    @contextmanager
    def long_moves(self):
        """Lift the per-command travel limit (MAX_MOVE_MM) for a restore the person approved after seeing its plan. Everything else (ticks, soft limits, units, chunking) still applies."""
        self._long += 1
        try:
            yield
        finally:
            self._long -= 1

    @property
    def stopped(self):
        return self._stopped

    def stop_all(self, why="operator"):
        """OPERATOR STOP, callable from any thread at any time: disarm FIRST (so no further chunk, scan point or procedure step can start - every move re-checks arming), then ask every
        motor this instrument has touched to stop. A move in flight ends with a readback mismatch, which aborts the running scan/procedure. Re-arming is a separate, typed action."""
        self._armed = False
        self._stopped = True
        self._log(event="operator_stop", why=why)
        self.emergency_stop()

    def disarm(self):
        self._armed = False

    def release(self):
        """Disarm and give pyepics back to the read-only regime: the next EpicsReader in this process installs the write tripwire again (so REAL mode cannot be re-entered without a restart)."""
        self._armed = False
        try:
            import epics as _e
            _e._blade_real_mode = False
        except ImportError:
            pass

    # -- audit ----------------------------------------------------------------------------------------------------------------
    def _log(self, strict=False, **rec):
        rec = {"utc": datetime.now(timezone.utc).isoformat(timespec="milliseconds"), "beamline": getattr(self, "beamline", None), **rec}
        path = self._audit or (paths.knowledge_dir("audit") / "commands.jsonl")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "a") as f:
                f.write(json.dumps(rec, default=float) + "\n")
        except OSError:
            if strict:
                raise MoveRefused(f"cannot write the command log {path}: no move without an audit record")
        return rec

    # -- connection check (the old backend's 'fail early if any PV is unreachable') ------------------------------------------------
    def _motor(self, record):
        m = self._motors.get(record)
        if m is None:
            m = self._motors[record] = self._factory(record)
        return m

    def preflight(self):
        """Read-only check of everything a move needs, per commandable control. Returns {ready, controls: {name: {...}}, blockers: [...]}; moves nothing."""
        attach_thread()
        out, blockers = {}, []
        for name, (role, rec) in self.writable_controls.items():
            e = self.map.get(name)
            rep = {"role": role, "record": rec, "allowed": access.is_allowed(rec), "mapping": None, "reachable": False, "units": None, "limits": None, "problems": []}
            if e is None:
                rep["problems"].append("no entry in control_pv_map.json")
            else:
                rep["mapping"] = e.status
                if e.pv != rec:
                    rep["problems"].append(f"map record {e.pv} != profile motor record {rec}")
                if not e.usable:
                    rep["problems"].append(f"mapping not usable: {e.why_unusable()}")
            if role == "gen":                                # extra (non-station) motors never block arming and are not connected here: vetted at their first move instead
                rep["optional"] = True
                out[name] = rep
                continue
            try:
                m = self._motor(rec)
                rbv = m.get("RBV")
                rep["reachable"] = rbv is not None
                if rbv is None:
                    rep["problems"].append("RBV unreachable")
                rep["units"] = str(m.get("EGU") or "").strip()
                want = self._unit(role, name)
                if not rep["units"].lower().startswith(want):
                    rep["problems"].append(f"units are '{rep['units']}', expected {want}")
                rep["limits"] = [m.get("LLM"), m.get("HLM")]
                try:
                    if not float(rep["limits"][1] or 0) > float(rep["limits"][0] or 0):
                        rep["warnings"] = ["no soft limits (.LLM/.HLM): BLADE will refuse to move this motor until they are set"]
                except (TypeError, ValueError):
                    pass
            except Exception as ex:                          # unreachable IOC etc.
                rep["problems"].append(f"{type(ex).__name__}: {ex}")
            out[name] = rep
            blockers += [f"{name}: {p}" for p in rep["problems"]]
        return {"ready": not blockers and any(not r.get("optional") for r in out.values()), "controls": out, "blockers": blockers}

    # -- the one write path ------------------------------------------------------------------------------------------------------------
    def _step_limit(self, role, unit="mm"):
        if role == "gen":                                    # other mapped motors: a conservative fixed chunk in the record's own unit
            return GENERIC_STEP.get(unit)
        return {"x": cfg.MAX_STEP_PIN_MM, "y": cfg.MAX_STEP_PIN_MM, "z": cfg.MAX_STEP_PIN_MM, "base": cfg.MAX_STEP_BASE_MM}.get(role)

    def _wait_done(self, m, name, target, tol, t0=None):
        """After a run: DMOV must be 1 within MAX_RUN_S (+2 s grace) of its start, else the motor is stopped and the move fails (no run lasts longer than MAX_RUN_S); then RBV must be at the target."""
        t0 = time.monotonic() if t0 is None else t0
        while time.monotonic() - t0 < MAX_RUN_S + 2.0:
            if m.get("DMOV") == 1:
                break
            time.sleep(0.05)
        else:
            try:
                m.stop()
            except Exception:
                pass
            raise MoveFailed(f"{name}: still moving {MAX_RUN_S:g} s after the run started; the motor was stopped (no run may last longer than {MAX_RUN_S:g} s)")
        rbv = m.get("RBV")
        if rbv is None or abs(float(rbv) - target) > tol:
            raise MoveFailed(f"{name}: readback {rbv} != target {target} (tolerance {tol})")

    def _unit(self, role, name):
        """The unit the record must report: station roles are fixed (deg for omega, mm otherwise); a generic control uses its own simulator unit."""
        if role == "gen":
            return str(self._specs[name][2]).strip().lower()
        return "deg" if role == "omega" else "mm"

    def vet(self, name, value):
        """EVERY check a move needs, without moving anything (reads the record's units, soft limits and readback). Returns the plan {record, role, target, here, chunks, ...};
        raises MoveRefused / NotArmed with the reason. `set` calls this, and so does `plan_scan` (a scan is vetted point by point BEFORE its first move)."""
        attach_thread()
        if not self._armed:
            why = "stopped by the operator (STOP); re-arm with the typed confirmation" if self._stopped else "not armed (blade.mode.set_mode('real', confirm=...))"
            self._log(event="refused", control=name, value=value, why=why)
            raise NotArmed(f"refusing to set {name!r}: REAL BEAMLINE mode is {why}")
        from .. import beamline
        if cfg.PROFILE != self.profile_id or beamline.current_id() != self.profile_id:
            self._log(event="refused", control=name, value=value, why="profile changed")
            raise MoveRefused(f"{name}: the loaded profile ({cfg.PROFILE}) or the active beamline ({beamline.current_id()}) is not the one this real instrument was armed for ({self.profile_id}); "
                              "switch to SIMULATION and arm again")
        if name not in self.writable_controls:
            self._log(event="refused", control=name, value=value, why="not a commandable control")
            raise MoveRefused(f"{name!r} cannot be commanded in REAL BEAMLINE mode; commandable controls: {sorted(self.writable_controls)}")
        role, rec = self.writable_controls[name]
        try:                                                 # Devices-page access list: ticked (green) devices only; default deny, fail closed, read at every move
            access.require_move(rec)
        except access.AccessDenied as ex:
            self._log(event="refused", control=name, value=value, why=f"access: {ex}")
            raise MoveRefused(f"{name}: {ex}") from ex
        e = self.map.get(name)
        if e is None or not e.usable or e.pv != rec:
            why = "no mapping" if e is None else (e.why_unusable() or f"map record {e.pv} != motor record {rec}")
            self._log(event="refused", control=name, value=value, why=f"mapping: {why}")
            raise MoveRefused(f"{name}: mapping not verified ({why}); verify it in control_pv_map.json first (no guessed assignments)")
        value = float(value)
        if not math.isfinite(value):
            raise MoveRefused(f"{name}: non-finite target {value}")
        if role == "omega" and abs(value) > cfg.MAX_ROT_DEG + 1e-9:
            self._log(event="refused", control=name, value=value, why="rotation limit")
            raise MoveRefused(f"{name} {value:+.2f} refused: beam alignment never rotates beyond +-{cfg.MAX_ROT_DEG:g} deg")
        if role == "gen":                                    # the simulator's own range for the control is a second fence besides the record's soft limits
            slo, shi = self._specs[name][0], self._specs[name][1]
            if not (slo - 1e-9 <= value <= shi + 1e-9):
                self._log(event="refused", control=name, value=value, why="outside the control's range", range=[slo, shi])
                raise MoveRefused(f"{name}: {value} is outside the control's range [{slo}, {shi}]")
        m = self._motor(rec)
        want = self._unit(role, name)
        egu = str(m.get("EGU") or "").strip().lower()
        if not egu.startswith(want):
            self._log(event="refused", control=name, value=value, why=f"units '{egu}'")
            raise MoveRefused(f"{name}: record units are '{egu}', expected {want} - refusing to move")
        target = (value - e.offset) / e.scale                                        # simulator value -> the record's own (user) coordinate
        lo, hi = float(m.get("LLM") or 0), float(m.get("HLM") or 0)
        if not hi > lo:                                      # no soft limits defined (LLM = HLM = 0): the commanded position could not be bounded
            self._log(event="refused", control=name, value=value, target=target, why="no soft limits", limits=[lo, hi])
            raise MoveRefused(f"{name}: the record {rec} has no soft limits (LLM={lo}, HLM={hi}); BLADE only commands motors whose .LLM/.HLM are set, so every target is provably inside them. Set them on the record first")
        if not (lo <= target <= hi):
            self._log(event="refused", control=name, value=value, target=target, why="soft limits", limits=[lo, hi])
            raise MoveRefused(f"{name}: target {target:.4f} {want} (sim value {value}) is outside the soft limits [{lo}, {hi}]")
        here = self.read_float(e.pv_name)
        if want == "mm" and not self._long and abs(target - here) > MAX_MOVE_MM:
            self._log(event="refused", control=name, value=value, target=target, start=here, why=f"travel {abs(target - here):.2f} mm > {MAX_MOVE_MM:g}")
            raise MoveRefused(f"{name}: this command would travel {abs(target - here):.2f} mm (from {here:.3f} to {target:.3f}); the limit per command is {MAX_MOVE_MM:g} mm "
                              "($BLADE_MAX_MOVE_MM). Move closer in steps (vbl_set) first - a simulator prior or a wrong coordinate frame must not drive the stage across its travel")
        lim = self._step_limit(role, want)
        n = 1 if not lim else max(1, int(math.ceil(abs(target - here) / lim - 1e-12)))
        dist = abs(target - here)
        try:                                                 # run time: split so that no single run is predicted to take longer than ~80 % of MAX_RUN_S
            velo, accl = float(m.get("VELO") or 0), float(m.get("ACCL") or 0)
            bdst, bvel = abs(float(m.get("BDST") or 0)), float(m.get("BVEL") or 0)
        except (TypeError, ValueError) as ex:
            raise MoveRefused(f"{name}: cannot read the motor's speed (.VELO/.ACCL/.BDST): {ex}") from ex
        if not velo > 0:
            self._log(event="refused", control=name, value=value, why="no velocity")
            raise MoveRefused(f"{name}: the record {rec} reports VELO={velo}: its run time cannot be bounded, so it is not commanded")
        fixed = accl + (bdst / bvel if bvel > 0 else (bdst / velo if bdst else 0.0))
        seg_budget = 0.8 * MAX_RUN_S / RUN_MARGIN - fixed
        if seg_budget <= 0:
            raise MoveRefused(f"{name}: acceleration/backlash time ({fixed:.1f} s) leaves no room inside {MAX_RUN_S:g} s per run")
        n = max(n, int(math.ceil(dist / (seg_budget * velo) - 1e-12)))
        est_s = RUN_MARGIN * (dist / n / velo + fixed)       # predicted duration of one run
        if n > MAX_CHUNKS:
            self._log(event="refused", control=name, value=value, target=target, why=f"{n} chunks")
            raise MoveRefused(f"{name}: {abs(target - here):.3f} {want} would take {n} steps of {lim} {want} (limit {MAX_CHUNKS}); check the target")
        return {"control": name, "record": rec, "role": role, "unit": want, "value": value, "target": target, "here": here, "chunks": n, "limits": [lo, hi], "est_run_s": est_s, "est_total_s": n * est_s + max(0, int(n * est_s // MAX_RUN_S)) * REST_S, "_m": m}

    def plan_scan(self, name, values):
        """Vet a whole 1-D scan BEFORE anything moves: every point must pass `vet` (armed, commandable, ticked on the Devices page, verified mapping, units, soft limits, step count).
        Returns {'control','record','points','ok': True}; raises MoveRefused naming the first point that fails. The scan then runs through the ordinary `set`, which checks again."""
        pts = [float(v) for v in values]
        if not pts:
            raise MoveRefused(f"{name}: empty scan")
        first = None
        for v in pts:
            pl = self.vet(name, v)
            first = first or pl
        return {"control": name, "record": first["record"], "unit": first["unit"], "points": len(pts), "range": [min(pts), max(pts)], "ok": True}

    def set(self, name, value):
        ent = self.writable_controls.get(name)
        with self.plan(f"set {name}"):
            if ent is None:                                  # vet() refuses (and logs) an unknown control
                self.vet(name, value)
            with self._motor_exclusive(ent[1]):
                return self._set_locked(name, value)

    def _set_locked(self, name, value):
        plan = self.vet(name, value)                         # re-read under the motor lock: `here`, limits and units are current
        role, rec, m, target, here, n, want = plan["role"], plan["record"], plan["_m"], plan["target"], plan["here"], plan["chunks"], plan["unit"]
        lo, hi = plan["limits"]
        value = plan["value"]
        pts = [here + (target - here) * k / n for k in range(1, n + 1)]
        if any(not (lo - 1e-9 <= q <= hi + 1e-9) for q in pts):              # every commanded position, not just the end point, inside the soft limits
            self._log(event="refused", control=name, value=value, why="a segment leaves the soft limits", limits=[lo, hi])
            raise MoveRefused(f"{name}: a segment of this move would leave the soft limits [{lo}, {hi}]")
        self._log(strict=True, event="command", control=name, record=rec, sim_value=value, target=target, start=here, chunks=n, est_run_s=round(plan["est_run_s"], 1))
        self._moved = True
        for k, step_to in enumerate(pts, 1):
            if not self._armed:                              # STOP / disarm between chunks: the move ends where it is
                self._log(event="failed", control=name, record=rec, chunk=k, of=n, error="disarmed during the move")
                raise MoveFailed(f"{name}: stopped before chunk {k}/{n} (disarmed / operator STOP); the stage is where it stopped")
            tol = cfg.OMEGA_TOL_DEG if role == "omega" else max(0.002, abs(target - here) / n * 0.05)
            self._rest_if_needed(rec, plan["est_run_s"], name)
            t0 = time.monotonic()
            try:
                m.move(step_to, wait=True, ignore_limits=False, timeout=MAX_RUN_S)
                self._wait_done(m, name, step_to, tol, t0)
            except Exception as ex:
                self._duty_end(rec, time.monotonic() - t0)
                self._log(event="failed", control=name, record=rec, chunk=k, of=n, target=step_to, error=f"{type(ex).__name__}: {ex}")
                self.emergency_stop()
                raise (ex if isinstance(ex, MoveFailed) else MoveFailed(f"{name}: {type(ex).__name__}: {ex}")) from ex
            self._duty_end(rec, time.monotonic() - t0)
        rb = self.ctl(name)
        self._log(event="done", control=name, readback=rb)
        try:                                                 # device history: the value this move ended at (stored only if it differs from the last stored one)
            from .. import history
            e = self.map[name]
            history.record({rec: (rb - e.offset) / e.scale}, "m", bl=self.twin)
            from .. import devices
            devices.note_live({rec: (rb - e.offset) / e.scale}, self.twin)
        except Exception:
            pass
        return rb

    def _duty_end(self, rec, dt):
        d = self._duty.setdefault(rec, [0.0, None])
        d[0] += max(dt, 0.0)
        d[1] = time.monotonic()

    def emergency_stop(self):
        """Ask every motor this instrument has touched to stop (the old backend's failure behaviour: stop, then raise). Best effort; never raises."""
        attach_thread()
        for rec, m in list(self._motors.items()):
            try:
                m.stop()
            except Exception:
                pass
        self._log(event="stop_all", records=sorted(self._motors))

    def wait(self, seconds):
        time.sleep(float(seconds))

    # -- images: the camera's existing PVA stream, frames after the stage stopped ------------------------------------------------------------
    def _grab(self, cam):
        if self._grab_fn is not None:
            return self._grab_fn(cam)
        prefix = (cfg.CAMERA_INFO.get(cam) or {}).get("pv_prefix")
        if not prefix:
            raise Unmapped(f"camera {cam}: no pv_prefix in the profile")
        chan = self._chans.get(cam)
        if chan is None:
            chan = self._chans[cam] = _GetOnlyChannel(validate_name(prefix + cfg.CAMERA_PVA_SUFFIX))
        from pvapy.utility.adImageUtility import AdImageUtility
        uid, img, *_ = AdImageUtility.reshapeNtNdArray(chan.get(PVA_REQUEST))
        return int(uid), np.asarray(img)

    def frame(self, cam, exposure=None, bin_=1):
        """One frame exposed after the last move (the old `acquire`): discard until `settle_frames` new ids have arrived. `exposure` is ignored (the camera is not touched);
        `bin_` is applied in software (block mean, like the simulator's coarser render) so procedures sized for binned frames behave the same."""
        uid0, img = self._grab(cam)
        need = uid0 + (self.settle_frames if self._moved else 1)
        t0 = time.time()
        while True:
            uid, img = self._grab(cam)
            if uid >= need and img is not None:
                break
            if time.time() - t0 > 30:
                raise TimeoutError(f"no new frames on camera {cam} (is it acquiring?)")
            time.sleep(0.1)
        self._moved = False
        img = np.asarray(img)
        if bin_ and bin_ > 1:
            H, W = (img.shape[0] // bin_) * bin_, (img.shape[1] // bin_) * bin_
            img = img[:H, :W].reshape(H // bin_, bin_, W // bin_, bin_).mean((1, 3))
        return img
