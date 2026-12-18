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
4. Work. Every command and refusal is appended to `runs/real_commands.jsonl`. `real_stop` stops the motors BLADE touched. Camera must already be acquiring (the IOC is never touched).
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

