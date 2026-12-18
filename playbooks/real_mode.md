# REAL BEAMLINE mode - playbook (2026-12-17)

BLADE starts in **SIMULATION** (every process, always). **REAL BEAMLINE** mode makes the same procedures (`vbl_find_pin`, `vbl_pin_geometry`, `vbl_centre_pin`,
`vbl_align_pin_axis`, `vbl_set`, `vbl_set_many`, `vbl_status`; `new_run(backend='epics')`) act on the real instrument. Connection logic = the first iteration's `balign/epics_backend.py`
(`epics.Motor.move(wait=True)`, DMOV wait + readback check, EGU = mm/deg check, soft limits, per-step limits, +-90 deg, PVA frames after the stage stopped), now in
`blade/instrument/hardware.py`; the switch is `blade/mode.py`. Tests: `tests/test_real_mode.py` (fake control system).

## One-time, before the first real move: verify the mapping
Only motors whose entry in `beamline_twins/1-ID/control_pv_map.json` is `"status": "verified"` with numeric `scale` and `offset` can be moved (sim = scale*raw + offset; no guessed
assignments). Needed for the five station motors: `samE.ry` (1ide:m9), `samE.x` (1ide1:m34), `samE.y` (m35), `samE.z` (m36), `samE.aerox` (m101). Compare a live read-back with the simulator's
value (`real_preflight`, `loop_real_snapshot`, `blade.loop.mapcheck`), then fill the entry (scale is +-1 for these mm/deg motors; the offset is the difference of the two zeros) and log it in `verify.json`.
Procedures use ABSOLUTE simulator values (e.g. `find_pin` sweeps samE.y over the simulator's limits): a wrong offset means a wrong place, so verify against the panel.

## Switching
1. Be on the beamline network with the staff's agreement; restart the process if a read-only probe ran in it (pyepics writes are disabled there on purpose).
2. `real_preflight` (reads only): reachable, units, soft limits, mapping verified for each motor -> `ready: true` or a list of blockers.
3. `set_mode('real', confirm='REAL BEAMLINE')` - the confirmation is typed by the person at the beamline (an agent must not fill it in). Fails -> mode stays SIMULATION.
4. Work. Every command and refusal is appended to `~/.blade/beamlines/<beamline>/audit/commands.jsonl`. `real_stop` stops the motors BLADE touched. Camera must already be acquiring (the IOC is never touched).
5. `set_mode('simulation')` disarms and drops the connection.

## What can and cannot move
Only the active station's omega, x, y, z, aero-X base. Slits, undulator, mono, filters, attenuators: `set` refuses (not writable in this mode). Steps: 0.5 mm (x, y, z), 0.3 mm (aero X); a longer
move is split, each chunk checked. Rotation never beyond +-90 deg. A motor that does not arrive within the tolerance: stop, error, nothing retried.

## From the GUI (`blade gui`) - added 2026-12-17
- **Switch:** the ribbon on every page has a SIM / REAL badge. Click -> dialog runs the read-only pre-flight, lists blockers, and enables the switch only after you type `REAL BEAMLINE`
  (the server re-checks; requests need the local-only `X-Blade-Edit` header). A red bar runs across every page while REAL. Switching back needs one click.
- **Sync & Loop (now the lower section of the Devices page, `/devices`; `/loop` still works) in REAL mode:** "Read now & sync model" reads every mapped PV + ion chamber (+ optionally one camera frame) through the armed instrument (GET only), saves a snapshot under
  `runs/loop/snapshots/`, syncs a fresh model simulator to it (verified mappings only; the rest listed as "raw only"), and compares model vs real. "refresh every N s" keeps it current.
  "Propose from this read" runs `tune_energy_flux` on a copy and shows the change list as DATA (gap/energy are not commandable in this mode; a person applies them).
- **Virtual Beamline page (`/vbl`) in REAL mode:** it still draws the SIMULATOR, so its commanding endpoints (set, tools, pin alignment) answer 409. Real control from the GUI (a live real view with the same
  buttons) is the next step; today real moves go through the MCP tools (`vbl_set`, `vbl_find_pin`, `vbl_align_pin_axis`, ...).
- MCP equivalents: `get_mode`, `real_preflight`, `set_mode`, `real_stop`, `loop_real_snapshot` (uses the armed instrument in REAL mode), `loop_propose`.

## One global mode, one global beamline (2026-12-17)
The ribbon's top block is the whole-workflow switch: **MODE** (SIMULATION / REAL BEAMLINE), directly under the BLADE title, then **BEAMLINE** (profile dropdown). Every page's status is inherited from them
(Devices: "cached device sync" -> "LIVE: sync reads the devices"; Virtual Beamline: "simulator" -> "simulator view - controls locked"; Physics/KB/Twin stay "offline reference"; red bar across the page in REAL).
- The beamline can only be changed in SIMULATION and while no job runs; REAL mode is armed for the ACTIVE beamline's five station motors (profile checked again on every command; the audit log has a `beamline` field).
- A beamline without `control_pv_map.json`/station motor PVs cannot enter REAL mode (pre-flight says so).
- **Process boundary:** the GUI server and the MCP server (`blade mcp`) are different processes. Each has its own mode switch (REAL is armed in the process whose user typed the confirmation; the other stays
  SIMULATION until it is switched too - `set_mode` in MCP, the ribbon in the GUI). The active beamline is shared between them through the per-workstation state file (picked up when a process starts or changes it).

## Devices page: sync every device, local snapshot cache (2026-12-17)

`/devices` (ribbon "Devices", formerly "Sync & Loop") lists every device of the active beamline in categories (sample stages, slits, lenses & CRL, mirrors & monochromator,
attenuators/filters/foils, ion chambers & scalers, detectors & cameras, shutters/stops/status, other motors), built from the twin (`pv_map.json`, `cs_registry.json`).
- **Sync devices** (REAL BEAMLINE mode only; MCP `devices_sync`) reads each device through the GET-only gate: motors (readback + description, units, velocity, base/min velocity,
  max velocity, backlash velocity, acceleration, soft limits `.LLM/.HLM`, dial limits `.DLLM/.DHLM`, limit switches `.LLS/.HLS`, resolution, done-moving, alarm), scaler channels
  (counts, count time, raw kHz), camera identities (only PVs on the read allow-list), the PSS beam-blocking state. An unreachable motor costs one read (the rest is skipped).
- Devices are grouped by **hutch, then category**. The table shows **readbacks**; each device's **i** icon (hover or click) shows all its stored metadata; the whole snapshot is behind the `json` link / MCP `devices_get(full=True)`.
- **Cache:** `<knowledge>/<beamline>/devices/snapshots/devices_<UTC>.json`, one file per sync, never overwritten or deleted. BLADE uses the LATEST by default (`devices.active()`,
  `devices.motor_meta(pv)`); "Use this one" / `devices_use(name)` pins an older snapshot, "Follow latest" releases it. Lives in the knowledge tree, not in git.
- Values are the control system's own text (formatted with each record's display precision), as everywhere else in BLADE's read path.
- Arming REAL mode still needs verified motor mappings, and the sync needs REAL mode: first verification therefore uses the panel, not this page.

## Device access list (green tick / red cross)

On the Devices page every device, category and hutch has a box: a green tick means BLADE may use / move it, a red cross means it must leave it alone. Ticking a category or hutch sets all
devices inside it (the visible ones, when a filter is active); enabling more than one device asks for confirmation.

- **Default deny, fail closed:** a device nobody ticked is red; a missing-but-empty list means all red; an unreadable or malformed `access.json` denies everything.
- **Checked before every move:** `EpicsInstrument.set` calls `access.require_move(record)` right after the "is this a commandable control" check and before it reads or touches the motor, and
  the list is re-read at every move, so un-ticking takes effect on the next move even while REAL mode is armed. A refusal is written to the command audit log (`why: access: ...`).
- **Only a person changes it:** `POST /api/devices/access` needs the GUI edit header; there is deliberately no MCP tool that edits the list (`devices_access` is read-only), so an agent can not tick its own boxes.
- **Stored per beamline:** `<knowledge>/<beamline>/devices/access.json`. Reads (the device sync) are not gated: they cannot move anything. Preflight reports `allowed` per control but does not block arming.
- Only motors are ever moved; the boxes on scalers / cameras / status devices are recorded but have no effect on commands.


## Scans on the real beamline (REAL BEAMLINE mode)

`vbl_scan`, `vbl_read_ics` and `vbl_get_frame` run on the real devices when the mode is REAL (user 2026-12-17: every motor-record device the person ticks, not only the five station motors).

- **What can be scanned:** any control with a VERIFIED mapping in `control_pv_map.json` whose PV is a motor record of the beamline's device inventory and whose unit is mm or deg: the station's samE motors, `samE.rx/rz`, the tomo stages and the ten lens stacks (x, y, th, phi). Never commandable here (they need their own reviewed drivers): `und.*`, `hem.*`, foils / attenuators, fast shutters, slit sizes/centres (synApps slit records, not motor records), camera exposure/focus. `vbl_list_controls` flags `real_commandable`.
- **Vetted before the first move:** `EpicsInstrument.plan_scan` runs every point of the scan through `vet()` (armed, commandable, green tick on the Devices page, verified mapping, the control's own range, record units, soft limits, step count). One failing point refuses the whole scan; nothing has moved. `set()` then checks each point again.
- **Moves:** other mapped motors move in chunks of at most 0.5 mm / 0.25 deg (`GENERIC_STEP`); the station motors keep their own step limits. Each move is in `real_commands.jsonl`.
- **Detectors:** a real ion chamber (raw scaler rate; BLADE cannot start a scaler count, so `dwell_s` waits after each move for a fresh count: the scaler must be auto-counting) or `cam_sum:<camera>` (fresh frame after the move). `mu_t` is simulator-only. The scan leaves the control at its END value and reports `before`.
- Scans of `und.gap`, the mono (`hem.*`), slits, foils and shutters (`vbl_gap_scan`, `vbl_th2_scan`, `vbl_edge_scan`, `vbl_slit_ic_scan`, ...) stay simulation-only and say so.

## The BLADE home (`~/.blade`), device history and checkpoints

Everything BLADE produces while it runs lives in `~/.blade` (override: `$BLADE_HOME`), one container per beamline, separate from the repository and the knowledge tree (`blade/home.py` writes a README there):

    ~/.blade/beamlines/<beamline>/devices/      device syncs (snapshots/, active.json) + access.json (green tick / red cross)
                                 /history/      devices.json (id -> small integer), last.json, log/<UTC day>.jsonl[.gz]  - CHANGES only
                                 /checkpoints/  index.jsonl + objects/<xx>/<hash>.json  - device states, stored once
                                 /audit/        commands.jsonl  - every real motor command and refusal

- **History** (`blade/history.py`): a value is stored only when it changed by more than 1e-4 mm/deg since the last stored value; a device id is stored once and log lines use its index (`[unix_s, idx, value, source]`, source m = BLADE move, c = checkpoint, y = sync, t = tracker); days before today are gzip-compressed. In REAL mode a tracker thread reads the RBV of every commandable and every ticked motor every 20 s (`$BLADE_TRACK_S`, 0 = off). Scalers are not tracked. Tools: `device_history`; the Devices `i` popup shows the last changes.
- **Checkpoints** (`blade/checkpoints.py`): the readback of every commandable control, taken automatically BEFORE and AFTER every real scan (`vbl_scan`, `vbl_find_pin`, `vbl_centre_pin`, `vbl_align_pin_axis`; the after one is taken even if the scan fails, and says so) and on demand. A state is a content-hashed object written once, so identical states (e.g. after scan N = before scan N+1) share one file; the index line is ~200 bytes. Nothing is deleted automatically.
- **Restore** (`checkpoint_restore`, or Preview / Restore on the Devices page): a real move. It is planned first; every change must pass the normal move checks (REAL armed, green tick, mapping, soft limits, units) or the whole restore is refused before anything moves; a before-restore and an after-restore checkpoint are taken. Default is a dry run (`apply=False`).
- **/vbl in REAL mode:** the Operator-actions card is live. Buttons for actions that cannot run on the real beamline (undulator, mono, slits, camera settings, simulator-only analysis) are painted RED and show the reason when clicked (`blade/real_support.py`, `GET /api/vbl/support`); the generic device scan and find / centre pin run on the real devices.

## Beamline-day checklist (first real use; written 2026-12-17 after a pre-test review)
BLADE has only ever been run against a FAKE control system. Go in this order and stop at the first surprise.
1. `blade doctor` on the beamline workstation (no network, moves nothing): imports (pyepics, pvapy), EPICS environment, `~/.blade`, verified mappings, access ticks. Fix every FAIL.
2. Start ONE `blade gui` (restart it - an old process runs old code). Do not run a read-only MCP probe (`loop_*` reads) in the same process before REAL: it disables pyepics writes there.
3. Open **Devices**. Tick ONLY what you will move today (the five station motors if you want pin tools; the one stage you will scan). Everything else stays red.
4. Switch the ribbon to REAL BEAMLINE. The dialog runs the read-only pre-flight (motor reachable, units, soft limits). Type the confirmation only if it is green.
5. **Devices -> Sync** once (reads only, ~250 devices, 8 parallel readers; `BLADE_SYNC_WORKERS=1` if the IOCs dislike it). Check the readbacks against the CS-Studio panel: this is the first real check that the mapping is right.
6. Smallest first: `vbl_set` of one ticked stage by 0.1-0.5 mm and back; confirm on the panel that the same motor moved the same amount in the same direction. Then a short `vbl_scan` (5-9 points, small range) of that stage against an ion chamber; the result carries `checkpoints` (before/after) - restore once on purpose to see it work.
7. `vbl_get_frame` / `cam_sum:<camera>` only after the camera is acquiring (BLADE never touches the IOC).
8. `vbl_find_pin`, `vbl_centre_pin`, `vbl_align_pin_axis` LAST and only with a hand on STOP: their search priors are SIMULATOR coordinates (e.g. aero X prior 0.0, park +6 mm, samE.y swept over the simulator's whole range) - the real user-coordinate frame is not reconciled with the simulator's. A command that would travel more than 10 mm (`BLADE_MAX_MOVE_MM`) is refused up front, so a wrong prior stops at its first move instead of crossing the travel; place the stage within 10 mm of where the procedure wants to start.
**STOP**: the red `STOP` button under the mode switch (any page) or the MCP tool `real_stop` disarms BLADE (no further chunk, scan point or procedure step can start) and tells every touched motor to stop; the running scan aborts. REAL mode stays on but DISARMED; click the mode button, type the confirmation again to re-arm (the pre-flight is repeated). Switching to SIMULATION also disarms. The motors' own panel STOP remains the last resort.
Known limits: the scaler is read, not triggered (it must be auto-counting; a scan waits at least 2.2 x the count time per point); mu_t, undulator gap, HEM and slits are simulator-only; no soft limits (LLM = HLM = 0) means only the simulator's range for that control protects it.

## Motion safety rules (every plan that can move real motors; 2026-12-18)
All of this is enforced in the one write path (`EpicsInstrument.set` / `vet`), so every tool, procedure, scan, restore, MCP call and GUI button gets it:
- **One plan at a time.** Every `moves=True` tool (and `set`, and a checkpoint restore) runs inside `inst.plan(...)`: a second plan - another thread, the GUI while the MCP server runs, or another BLADE process on this machine (file lock `~/.blade/beamlines/<bl>/locks/plan.lock`) - is REFUSED at once, not queued. Registry calls are additionally serialised. STOP and `get_mode` never wait.
- **One command per motor at a time.** In-process RLock + file lock per motor record; commands to a motor are strictly sequential.
- **Soft limits are mandatory.** The record's `.LLM/.HLM` must be set (both 0 = refused, preflight warns) and the target AND every intermediate segment end must lie inside them (plus the simulator range for mapped extra motors, the 10 mm per-command travel limit, units, EGU).
- **No run longer than 30 s, 10 s rest.** A move's time is predicted from the record (`VELO`, `ACCL`, backlash `BDST/BVEL`, x1.25 margin); it is split into runs predicted at most 80 % of 30 s (`BLADE_MAX_RUN_S`). Motion is accumulated per motor ACROSS commands: when the next run would push a burst past 30 s, BLADE rests 10 s (`BLADE_REST_S`; interruptible by STOP) and starts a new burst; a gap of 10 s resets it. `VELO` = 0 or unreadable = refused. Hard watchdog: a run still not done (`DMOV` != 1) 30 s (+2 s) after it started is stopped with `.STOP` and the move fails. The plan reports `est_total_s`.
