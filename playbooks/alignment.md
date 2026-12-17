# BLADE rotation-axis (pin) alignment (for the agent: Claude Code, Codex, ...)

**Status (2026-11-15).** This is the former `blade align` module, consolidated into the procedure library (`blade/procedures/pin_alignment.py`; image analysis `blade/pinregion/`, the one pin workflow: `playbooks/pin_workflow_v2.md`).
The old CLI, the "Alignment Monitor" GUI page and the hardware backend were **retired**: BLADE does not command the real beamline. It runs on the SIMULATOR only (MCP tools `new_run`, `align_*`)
and it is tested on synthetic frames (`tests/test_pin_alignment.py`), the virtual beamline (`tests/test_pin_axis_align.py`) and real frames (`tests/test_pinregion.py`, needs the knowledge tree).
**Standard routine since 2026-12-17: `vbl_align_pin_axis`** (`procedures/pin_axis_align.py`, playbook `playbooks/pin_axis_align.md`, live panel on `/vbl`). The former `align_adaptive` (`do_adaptive_align`) was
**retired**: a head-to-head on 6 vbl starts and the synthetic fixture showed the new routine converges as well, faster, catches a flipped x sign the old one missed, and the old one's only extra
(its built-in pin search) is `vbl_find_pin` called first. The `align_*` tools below remain as manual / diagnostic building blocks on a `new_run`.
What follows is the knowledge worth keeping: the model, what detection tells you, and the procedure the operators/hardware tests validated (2026-10-28/30).

Goal: put the **pin on the rotation axis** (a, b → 0) and the **rotation axis on the beam centre** (c → beam centre). Assumes the beam is already on the tomo detector.
Everything beamline-specific (cameras, pixel sizes, motor names, signs, limits, tolerances) comes from the **profile**; motors are addressed by role: `x`, `y`, `z` (pin), `base` (moves the rotation axis), `omega`.
Equipment-style limits remain in the procedure as sanity checks: per-step move limits (`MAX_STEP_PIN_MM`, `MAX_STEP_BASE_MM`; moves are split), rotation within ±`MAX_ROT_DEG` (90°).

## Tools (MCP; each acts on the run's simulated instrument)
`new_run`, `align_goto_omega`, `align_measure`, `align_sweep`, `align_propose` (moves nothing), `align_fast`, `align_step_pm`, `align_find_pin`, `align_move`, `align_calibrate`,
`run_status`, `add_note`, `finish_run`. On a read-only instrument every move raises `ReadOnlyError`.

## Model (what the numbers mean)
Pin column vs rotation angle: `x(ω) = c + a·cos ω + b·sin ω` (px). `c` = rotation-axis column (fixed by the base; **samE.x/y/z do not change it**),
`a` = pin offset along image-x at ω=0 (cancelled by **samE.x**), `b` = pin offset along the beam (cancelled by **samE.z**). The base motor
(role `base`; `samE.aerox` on 1-ID, sign from the profile) moves `c` (and the pin with it). Tolerances: |a|,|b| < `TOL_AB_PX`, |c − beam centre| < `TOL_C_PX`.
Beam centre = midpoint of the half-maximum footprint (median over the sweep frames).

## Detection (what `measure` tells you)
Every measurement has `view.state`: **in_view** (usable), **partial** (pin seen but cut off / edges unreliable; `view.hint` = the x/y move that centres it, `view.locate` = estimated axis column and top row from the visible part),
**absent** (no dark pin-sized object inside the lit footprint), **other_object** (a dark object is in view but it is not cone-shaped like the pin — e.g. the holder; treated like absent by `find-pin`), **no_beam** (no lit footprint). The *field of view is the lit footprint*, not the sensor.
`pin_col` is only set for **usable** frames (`quality`: `both_flanks`, or `one_sided_left/right` when one flank was the grey bevel wedge at large |ω| and the other
flank + the learned top width were used). Rejected frames carry `reasons`; never use their `pin_col_raw`. The beam centre ignores the pin shadow.
The pin's top width is learned from the first both-flank frames (so measure ω=0 first, or let `step-pm` do it). Raw frames are in `runs/<id>/raw/*.npz`.

## Procedure (no calibration — signs/scales are confirmed constants)
1. Pin whole in view at ω = 0: `vbl_find_pin` (then `vbl_centre_pin` if needed). The routine refuses a start without it (nothing is guessed).
2. `vbl_align_pin_axis` (`apply=False` only proposes). Per pass: bisect for the farthest −ω and +ω with the whole pin in view (first look at the previous reach, so a nearly aligned pin costs 0, −90, +90) ·
   least-squares fit of x(ω)=c+a·cosω+b·sinω over every usable angle · samE.x ← −a, samE.z ← −b (below 15° reach only b; below 30° only part of a) · repeat until ±90 are both reachable and |a|,|b| < `tol_um` (2 µm).
   Stops with a reason if a or b does not shrink after a correction (sign / backlash suspect). Then, by default (`centre_axis=True`), parks the pin sideways, measures the clean beam, restores the pin and moves the base (aerox) until the axis is on the beam centre, verified at ±90.
3. Result JSON: `passes` (reach ±, displacements, a, b in µm, moves), `final`, `beam_centering`, `summary`. If `converged` is false read `reason` and narrate it.
Manual / diagnostic building blocks on a `new_run`: `align_step_pm`, `align_fast`, `align_sweep`, `align_calibrate`, `align_propose`, `align_move`, `align_find_pin`. `align_calibrate` is not part of a normal run.
Narrate with `add_note` before each decision.

## Reference
`tests/test_pin_alignment.py` (synthetic frames with known truth, sign guards), `tests/test_pin_axis_align.py` (virtual beamline, incl. axis -> beam), `tests/test_pinregion.py` (detection; real frames need the knowledge tree).
