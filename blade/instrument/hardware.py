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

ROLES = ("omega", "x", "y", "z", "base")
GENERIC_STEP = {"mm": 0.5, "deg": 0.25}     # chunk size for mapped motors other than the station's five (one set() is split into steps of at most this)
# controls that are never commandable through the generic path even if they were mapped: undulator / mono / foils / attenuators / shutters / cameras need their own reviewed drivers
GENERIC_EXCLUDED = ("und.", "hem.", "foil", "atten", "fs", "shutter", "ring.", "steer.", "gh1.", "pg1.", "pg5.", "retiga2.")
MAX_MOVE_MM = float(os.environ.get("BLADE_MAX_MOVE_MM", "10"))   # one linear move command may not travel farther than this (a typo, a wrong frame, or a simulator prior far from the real position is refused, not executed)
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

    def _wait_done(self, m, name, target, tol):
        t0 = time.time()
        while time.time() - t0 < cfg.MOVE_TIMEOUT_S:
            if m.get("DMOV") == 1:
                break
            time.sleep(0.05)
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
        if hi > lo and not (lo <= target <= hi):
            self._log(event="refused", control=name, value=value, target=target, why="soft limits", limits=[lo, hi])
            raise MoveRefused(f"{name}: target {target:.4f} {want} (sim value {value}) is outside the soft limits [{lo}, {hi}]")
        here = self.read_float(e.pv_name)
        if want == "mm" and not self._long and abs(target - here) > MAX_MOVE_MM:
            self._log(event="refused", control=name, value=value, target=target, start=here, why=f"travel {abs(target - here):.2f} mm > {MAX_MOVE_MM:g}")
            raise MoveRefused(f"{name}: this command would travel {abs(target - here):.2f} mm (from {here:.3f} to {target:.3f}); the limit per command is {MAX_MOVE_MM:g} mm "
                              "($BLADE_MAX_MOVE_MM). Move closer in steps (vbl_set) first - a simulator prior or a wrong coordinate frame must not drive the stage across its travel")
        lim = self._step_limit(role, want)
        n = 1 if not lim else max(1, int(math.ceil(abs(target - here) / lim - 1e-12)))
        if n > MAX_CHUNKS:
            self._log(event="refused", control=name, value=value, target=target, why=f"{n} chunks")
            raise MoveRefused(f"{name}: {abs(target - here):.3f} {want} would take {n} steps of {lim} {want} (limit {MAX_CHUNKS}); check the target")
        return {"control": name, "record": rec, "role": role, "unit": want, "value": value, "target": target, "here": here, "chunks": n, "limits": [lo, hi], "_m": m}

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
        plan = self.vet(name, value)
        role, rec, m, target, here, n, want = plan["role"], plan["record"], plan["_m"], plan["target"], plan["here"], plan["chunks"], plan["unit"]
        value = plan["value"]
        self._log(strict=True, event="command", control=name, record=rec, sim_value=value, target=target, start=here, chunks=n)
        self._moved = True
        for k in range(1, n + 1):
            if not self._armed:                              # STOP / disarm between chunks: the move ends where it is
                self._log(event="failed", control=name, record=rec, chunk=k, of=n, error="disarmed during the move")
                raise MoveFailed(f"{name}: stopped before chunk {k}/{n} (disarmed / operator STOP); the stage is where it stopped")
            step_to = here + (target - here) * k / n
            tol = cfg.OMEGA_TOL_DEG if role == "omega" else max(0.002, abs(target - here) / n * 0.05)
            try:
                m.move(step_to, wait=True, ignore_limits=False, timeout=cfg.MOVE_TIMEOUT_S)
                self._wait_done(m, name, step_to, tol)
            except Exception as ex:
                self._log(event="failed", control=name, record=rec, chunk=k, of=n, target=step_to, error=f"{type(ex).__name__}: {ex}")
                self.emergency_stop()
                raise (ex if isinstance(ex, MoveFailed) else MoveFailed(f"{name}: {type(ex).__name__}: {ex}")) from ex
        rb = self.ctl(name)
        self._log(event="done", control=name, readback=rb)
        try:                                                 # device history: the value this move ended at (stored only if it differs from the last stored one)
            from .. import history
            e = self.map[name]
            history.record({rec: (rb - e.offset) / e.scale}, "m", bl=self.twin)
        except Exception:
            pass
        return rb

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
