# Pin -> rotation axis (`vbl_align_pin_axis`, 2026-11-17)

User procedure, implemented in `blade/procedures/pin_axis_align.py` (Instrument interface + `pinregion.measure_frame` only; simulator, because it moves samE.x / samE.z):

1. omega = 0: the whole pin must be in view. There is no centring move (it carries no information about the alignment); a pin only partly in view first follows the recogniser's sideways hint.
2. Rotate to the most NEGATIVE omega (|omega| < 90, `max_deg`) at which the WHOLE pin is still measurable (usable frame: both top corners in the lit window, both flanks measured). Its axis displacement
   there, x(w) - x(0) = a (cos w - 1) + b sin w, is the correction that angle asks for.
3. Same on the positive side.
4. Apply: a least-squares fit of c, a, b to every usable angle of the pass; samE.x moves by -a, samE.z by -b (signs from the profile). Repeat until the pin reaches -90 and +90 with |a|, |b| < `tol_um` (2 um).
   Done = the pin column no longer moves with omega.

Reach per side = bisection between 0 (good) and the previous reach (90 on the first look), resolution 5 deg: a nearly aligned pin costs 3 frames per pass (0, -90, +90). A pass that reaches 15-30 deg applies only a
fraction of the x correction (a is poorly determined); below 15 deg only b (samE.z) is corrected, from the slope at the reachable angles (a pin ~1 mm off the axis leaves the view within ~20 deg, one ~9 mm off within ~2 deg; the reach then grows pass by pass); below 0.1 deg the run stops (find / centre the pin first). A correction that does not shrink b (or a, after a pass that reached >= 60 deg) stops the run as a
sign / backlash problem. Never beyond +-`limits.max_rot_deg`; per-step move limit from the profile; omega is returned to 0 at the end.

**Then the axis onto the beam (default, `centre_axis=True`, user 2026-11-17):** the pin axis is now the rotation axis. (a) Park the pin out of the lit window with a sideways samE.x move (nearer side, margin = 25 % of the window + 150 px; checked with the recogniser that no pin is left); (b) measure the clean half-maximum beam footprint (median of 2 frames); (c) put the pin back with the exact reverse x move; (d) move the base (samE.aerox) until the pin-axis column = beam centre (< tol, re-measured after each move, at most 3, stops if the shift does not shrink); (e) verify the column at -90 / +90. With `centre_axis=False` (or `apply=False`) only a `proposal` relative to the lit window is returned. Note: 'beam centre' is the footprint midpoint by the 2026-10-27 definition; it differs from the simulator's steering centre by ~6 um (hidden truth), which is by definition, not an error.
`apply=False` measures and proposes (only omega moves). On a read-only instrument (the real beamline) the first move raises ReadOnlyError, reported as `error`. Nothing reads the hidden truth.

Results on the simulator (tests/test_pin_axis_align.py): from misalignments up to 0.6 mm (reach 42 deg on the first pass) it converges in 2-3 passes / 7-31 frames, truth |a|,|b| < 1 um.

GUI: `blade-gui pinalign` (or the button "align pin to axis" next to "tomo-pin fit" on /vbl): the job runs in a background thread (`vbl_api.pin_align_start/status/stop`, routes `/api/vbl/pinalign[/start|/stop]`), taking the
session lock one instrument call at a time, so the live image, controls and log keep updating; the camera shows the measured pin column (red) and the field-of-view centre (green dashed); the panel plots column vs omega
per pass (dashed = fit), lists passes (reach, a, b, moves) and logs every step; Stop ends it cleanly. Starting needs the pin whole in view at omega = 0 (buttons "find pin" / "centre pin" in the operator actions).
