# BLADE beamline profiles

A profile holds **everything that is specific to one beamline**; the BLADE code contains none of it.
`profiles/<name>/default_config.json` is committed. An optional `profiles/<name>/active_config.json` (git-ignored) is deep-merged on top
for per-workstation overrides (same idea as B-PILOT). Extra profile folders outside the repo can be put on `BLADE_PROFILES_DIR`.

**Stations.** Motors and sign geometry describe one hutch's stage arrangement, so they live under `stations.<hutch>`, not at beamline level. `s1id` currently has only
station `E` (samE stage); another hutch with different motors/geometry is added as a sibling entry (`stations.C = {...}`) without touching `E`. Select with
`--station <S>` on `new-run` (stored in the run), or `BLADE_STATION`; default `default_station`. Cameras stay beamline-level and name their `hutch`.
Limits, tolerances and pin shape are still shared by all stations of a profile; move them under a station if a hutch needs different values.

## The ACTIVE beamline (one global selection, `blade/beamline.py`)
A profile is a **beamline**. BLADE has one *active* beamline at a time, chosen in the BEAMLINE dropdown under the MODE switch in the GUI's left ribbon, with the MCP tools `list_beamlines` /
`set_beamline`, or `BLADE_PROFILE=<name>` at start; the choice is remembered per workstation (`~/.config/blade/state.json`, `$BLADE_STATE_FILE`). It decides, for the whole workflow:
profile + station motors/PVs/cameras/limits (`blade.config`), the twin (`profile.twin` -> `beamline_twins/<twin>/`: PV maps, ion chambers, simulator `sim.json`, control list), every per-beamline
folder of the knowledge tree (`paths.knowledge_dir(kind)` = `<root>/<twin>/<kind>`: runs, virtual-beamline sessions, loop snapshots, knowledge base, logs, edits), the real-beamline instrument
(only THIS profile's station motors are commandable) and the audit-log entries. It can only change while the mode is SIMULATION and no job is running. `new_run(profile=...)` still picks a profile
for ONE run without changing the selection. `blade profiles` lists everything on disk; only profiles with `selectable: true` (default) are offered, `demo` is a template (`selectable: false`).

Capabilities are derived, not declared (`beamline.info(id)`): `has_twin` (twin folder with beamline.json), `has_simulator` (sim.json), `has_real` (control_pv_map.json + station motor PVs: REAL mode
possible). The simulator code (`blade/vbl`) models the 1-ID beam path today; another beamline gets simulator pages only once it has a `sim.json` + a model for it.

| Section | Meaning |
|---|---|
| `beamline`, `description` | labels shown in the GUI (`beamline` = the dropdown label) |
| `selectable` | `true` (default) = offered in the beamline dropdown; `false` = template/internal (loadable by name only) |
| `backends` | `sim` (private simulator per run) and/or `vbl` (the shared virtual-beamline session: needs `twin` and a `beamline_twins/<bl>/sim.json`). Real-beamline commands exist only in REAL BEAMLINE mode (`blade/mode.py`, `blade/instrument/hardware.py`); reads: `blade/instrument/epics.py` |
| `twin` | optional: id of the beamline twin (`beamline_twins/<id>/`) the GUI's twin viewer (`/twin`) shows for this profile; omit if there is none |
| `cameras` | per camera: `pixel_um`, `pv_prefix` (pvAccess `<prefix><camera_pva_suffix>`; `null` = simulator only), `hutch`; optional `spec` (datasheet: `model`, `sensor`, `sensor_pitch_um`, `native_px`, `lens_mag`, `pixel_um_datasheet`, `fov_mm`, `fps_16bit`, `src`, optional `conflict`; shown in the twin info panel; tests/test_camera_specs.py); `default_camera` |
| `stations` | **per hutch/station** (key = hutch, e.g. `E`): `description`, `motors`, `geometry` (below). `default_station` picks one |
| `stations.<S>.motors` | logical roles `omega, x, y, z, base` -> EPICS motor `pv` + display `name` (units must read back as mm) |
| `stations.<S>.geometry` | sign links: image column per +x, rotation sense, image row per +y, axis column per +base (px per mm sign) |
| `limits` | per-move step limits, rotation limit, find-pin search radius, timeouts (equipment protection) |
| `tolerances` | `tol_ab_px`, `tol_c_px`, `beam_frac` |
| `pin` | alignment-pin shape priors used by detection (cone half-angle, contrast, top width) |
| `procedure` | fast-align steps, default sweep angles, whether to save raw frames |

## Adding a beamline
1. `cp -r profiles/demo profiles/<name>`, edit `default_config.json` (label in `beamline`, `"selectable": true`, `twin`, the station(s), cameras with `pv_prefix`).
2. Build its twin and `control_pv_map.json` (`beamline_twins/README.md`); a sign in `geometry` is only a sign - confirm it against the real stage when someone is at the beamline.
3. It now appears in the beamline dropdown; `list_beamlines` shows which capabilities it has. Run on the simulator (needs `sim.json`) or verify the mapping and use REAL mode (needs `control_pv_map.json`).
The pin-alignment procedure assumes the *rotation stage + cone-shaped pin on a tomo camera* arrangement; other arrangements need a new procedure under `blade/procedures/` (see `AGENTS.md`).
