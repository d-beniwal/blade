"""blade.analysis.beam: the default beam centre is the Gaussian-fit centre of the horizontal/vertical profiles (sub-pixel), with explicit alternatives."""
import numpy as np
from blade.analysis.beam import analyze_frame, beam_center, beam_offset_px, fit_peak

H, W = 600, 800
yy, xx = np.mgrid[0:H, 0:W].astype(np.float32)
CX, CY = 437.3, 261.8
img = 500 + 20000 * np.exp(-0.5 * (((xx - CX) / 90) ** 2 + ((yy - CY) / 60) ** 2))
img += np.random.default_rng(0).normal(0, 20, img.shape)
an = analyze_frame(img, 1.0)
assert an["beam"] and an["center_method"] == {"x": "gaussian", "y": "gaussian"}
assert abs(an["center_px"]["x"] - CX) < 0.5 and abs(an["center_px"]["y"] - CY) < 0.5, an["center_px"]       # sub-pixel, not a rounded blob pixel
assert abs(an["gauss_fwhm_px"]["x"] - 2.3548 * 90) < 0.1 * 2.3548 * 90 and abs(an["gauss_fwhm_px"]["y"] - 2.3548 * 60) < 0.1 * 2.3548 * 60
assert beam_center(an) == (an["center_px"]["x"], an["center_px"]["y"]) == beam_center(an, "hotspot")           # 'hotspot' = old name of the default
for m in ("blob", "footprint", "centroid"):
    x, y = beam_center(an, m); assert abs(x - CX) < 15 and abs(y - CY) < 15, (m, x, y)
try:
    beam_center(an, "nope"); raise SystemExit("unknown method accepted")
except ValueError:
    pass
dx, dy = beam_offset_px(img); b = an["box_px"]
assert abs(dx - (an["center_px"]["x"] - (b["x0"] + b["x1"]) / 2)) < 1e-9
from blade.analysis.beam import _gauss_centre
assert _gauss_centre(np.linspace(100, 200, 300), 0, 299) is None                                                # no curvature -> None -> caller falls back to the hotspot
assert _gauss_centre(np.exp(-0.5 * ((np.arange(300) - 120.0) / 40) ** 2) + 1e-3, 0, 299)[0] - 120 < 0.5
assert not analyze_frame(np.full((H, W), 1000.0, np.float32), 1.0)["beam"]
x = np.linspace(-5, 5, 81); pk, fw = fit_peak(x, 3 * np.exp(-0.5 * ((x - 1.2) / 0.8) ** 2) + 0.1)
assert abs(pk - 1.2) < 0.01 and abs(fw - 2.3548 * 0.8) < 0.02
print("test_beam OK")
