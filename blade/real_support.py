"""Which virtual-beamline actions can run on the REAL beamline, and WHY not when they can not (the /vbl page paints the others red and shows the reason on click)."""
from __future__ import annotations

_UND = "it moves the undulator gap (und.gap). The undulator is not a motor record and has no reviewed real driver, so BLADE only does this on the simulator."
_MONO = "it moves the HEM monochromator (hem.energy / th1 / th2 offsets) and/or puts a foil in. The mono is not a motor record and has no reviewed real driver, so BLADE only does this on the simulator."
_SLIT = "it drives slit sizes and centres. Those are synApps slit records (virtual pseudo-axes), not motor records, and driving the blade motors directly would need sign/offset conventions nobody has verified, so BLADE only does this on the simulator."
_CAM = "it changes camera settings (exposure / focus). BLADE only READS frames from the real cameras and never writes camera settings."
_SIM = "it analyses the simulator's own model (twin optics, hidden state), which does not exist for the real beamline."

REASONS = {
    "vbl_gap_scan": _UND, "vbl_nominal_gap": _UND,
    "vbl_th2_scan": _MONO, "vbl_edge_scan": _MONO, "vbl_calibrate_energy": _MONO, "vbl_select_edge": _MONO,
    "vbl_align_slit": _SLIT, "vbl_slit_ic_scan": _SLIT, "vbl_align_fast_shutter": "it moves a fast shutter and scans its slit-like opening, which are not mapped motor records, so BLADE only does this on the simulator.",
    "vbl_auto_exposure": _CAM, "vbl_focus_camera": _CAM,
    "vbl_find_beam_on_camera": "it sets the camera exposure while it rasters the tomo stage, and BLADE never writes camera settings on the real beamline. Use the generic device scan with cam_sum, or vbl_find_pin.",
    "vbl_centre_camera": "it sets the camera exposure and relies on the simulator's footprint model. Not implemented for the real beamline.",
    "vbl_steering_check": _SIM, "vbl_describe_view": _SIM, "vbl_pin_plan": _SIM, "vbl_pin_mount": _SIM,
    "vbl_startup_sequence": "it runs the gap, Th2, energy-calibration and slit steps in a row, which include the undulator, the mono and the slits (none can be driven on the real beamline), so it only runs on the simulator.",
    "vbl_reset": "it resets the simulator's session; there is nothing to reset on the real beamline.",
    "vbl_readiness": "it scores the simulator against its hidden truth; the real beamline has none.",
}
DEFAULT = "it works on the simulator's session and hidden state, which the real beamline does not have."


def supported(name):
    from .procedures.tools import REAL_TOOLS
    return name in REAL_TOOLS


def reason(name):
    if supported(name):
        return None
    return "Not available on the REAL beamline: " + REASONS.get(name, DEFAULT)


def table():
    """{tool: {'real': bool, 'reason': str|None}} for every vbl_* tool."""
    from . import registry
    registry.load_modules()
    return {n: {"real": supported(n), "reason": reason(n)} for n in sorted(registry.TOOLS) if n.startswith("vbl_")}
