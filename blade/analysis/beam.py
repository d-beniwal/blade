"""The ONE place that fits and quantifies the beam (pure image/curve analysis - no instrument access).

Camera frame -> `analyze_frame(img, pixel_um)`: is the beam there, its footprint box, its CENTRE, widths, edge widths, saturation.
Scan curve   -> `fit_peak(x, y)`: Gaussian peak position and FWHM of a noisy scan.
Offsets      -> `beam_center(an, method)`, `beam_offset_px(img)`.

DEFAULT beam centre = centre of the Gaussian fits of the horizontal and vertical profiles (`center_px`, sub-pixel). If a profile cannot be fitted (flat,
no curvature, too small) that axis falls back to the blob hotspot and `center_method` says so per axis. Other estimators stay available and are
reported next to it, never silently substituted: `hotspot_px` (legacy name = rounded `center_px`), `blob_hotspot_px` (smoothed-blob centroid),
`centroid_px` (geometric centre of mass of the thresholded footprint mask - NOT intensity weighted), and the footprint box centre (`box_px`).
Positions are pixels (col, row) of the frame given."""
import numpy as np
from scipy.optimize import curve_fit
from scipy.ndimage import gaussian_filter, gaussian_filter1d
from scipy.special import erf


def _hotspot(a, bg, blk=8):
    """Hotspot (px): centroid of the brightest part of the heavily smoothed image (robust against the +-20 % mottle that moves a plain argmax around)."""
    h, w = (a.shape[0] // blk) * blk, (a.shape[1] // blk) * blk
    b = a[:h, :w].reshape(h // blk, blk, w // blk, blk).mean((1, 3)) - bg
    sm = gaussian_filter(b, 5.0)
    m = sm > 0.85 * sm.max()
    ys, xs = np.nonzero(m)
    wts = sm[m]
    return int((xs * wts).sum() / wts.sum() * blk + blk / 2), int((ys * wts).sum() / wts.sum() * blk + blk / 2)


def _gauss_centre(p, i0, i1):
    """Centre of a Gaussian beam seen through a window [i0, i1] (the footprint): log-parabola fit over the inner 80 % of the window, the way the logs fit
    the hotspot (Gaussian fit). Returns (centre, sigma) in px, or None if the profile shows no curvature (flat/ambiguous)."""
    n = i1 - i0 + 1
    if n < 40:
        return None
    lo, hi = int(i0 + 0.1 * n), int(i1 - 0.1 * n)
    x = np.arange(lo, hi + 1, dtype=float)
    y = p[lo:hi + 1].astype(float)
    if y.max() <= 0 or (y <= 0).any():
        return None
    try:
        c = np.polyfit(x - x.mean(), np.log(y), 2, w=y / y.max())
    except Exception:
        return None
    if c[0] >= -1e-9:
        return None
    mu = -c[1] / (2 * c[0]) + x.mean()
    if not (lo - 0.5 * n <= mu <= hi + 0.5 * n):
        return None
    return float(mu), float(np.sqrt(-1.0 / (2.0 * c[0])))


def analyze_frame(img, pixel_um=1.0):
    """What an operator reads off a tomo frame: is the beam there, where is its footprint, the hotspot, the edge widths and the saturation.
    Positions are in pixels (col, row) of the frame."""
    a = img.astype(np.float32)
    bg = float(np.percentile(a, 20))
    sm = gaussian_filter(a, 6.0)
    peak = float(np.percentile(sm, 99.7))
    noise = float(sm[sm <= np.percentile(sm, 50)].std()) + 1.0
    if peak - bg < max(8.0 * noise, 0.04 * bg):
        return {"beam": False, "background": bg, "max": float(a.max())}
    thr = bg + 0.12 * (peak - bg)
    mask = sm > thr
    ys, xs = np.nonzero(mask)
    x0, x1, y0, y1 = int(xs.min()), int(xs.max()), int(ys.min()), int(ys.max())
    bx_, by_ = _hotspot(a, bg)
    gx = _gauss_centre(sm[y0 + (y1 - y0) // 5: y1 - (y1 - y0) // 5 + 1, :].mean(0) - bg, x0, x1)
    gy = _gauss_centre(sm[:, x0 + (x1 - x0) // 5: x1 - (x1 - x0) // 5 + 1].mean(1) - bg, y0, y1)
    # DEFAULT centre: the Gaussian-fit centre of each profile; per axis fall back to the blob hotspot only if that profile cannot be fitted
    cx, cy = (gx[0] if gx else float(bx_)), (gy[0] if gy else float(by_))
    method = {"x": "gaussian" if gx else "hotspot", "y": "gaussian" if gy else "hotspot"}
    fine = gaussian_filter(a, 1.0)                                  # edge widths from a lightly smoothed frame (the 6 px smoothing above would add to them)
    prof_x = fine[y0 + (y1 - y0) // 4: y1 - (y1 - y0) // 4 + 1, :].mean(0) - bg
    prof_y = fine[:, x0 + (x1 - x0) // 4: x1 - (x1 - x0) // 4 + 1].mean(1) - bg

    def edge_width(p, i_edge, inside_sign):
        """10-90 % width (px) of the edge near index i_edge on profile p (inside_sign=+1: beam on the +index side)."""
        i_edge = min(max(i_edge, 0), len(p) - 1)
        i0 = max(i_edge - 200, 0)
        i1 = min(i_edge + 200, len(p) - 1)
        seg = p[i0:i1 + 1] if inside_sign > 0 else p[i0:i1 + 1][::-1]
        k_edge = (i_edge - i0) if inside_sign > 0 else (i1 - i_edge)              # index of the footprint edge in `seg`
        # the beam is not flat-topped (hot core, mottle): 100 % is the shelf where the edge ramp ends, found by walking inward from the steepest
        # gradient until the rise flattens (< 20 % of its peak), not the global maximum
        sm_ = gaussian_filter1d(seg.astype(float), 10.0)
        gr = np.gradient(sm_)
        lo_k, hi_k = max(k_edge - 60, 0), min(k_edge + 60, len(seg) - 1)
        g = lo_k + int(np.argmax(gr[lo_k:hi_k + 1]))
        j = g
        while j < len(seg) - 6 and np.max(gr[j:j + 6]) > 0.2 * gr[g]:
            j += 1
        top = float(sm_[j])
        lo, hi = 0.1 * top, 0.9 * top
        try:
            a10 = int(np.argmax(seg > lo))
            a90 = int(np.argmax(seg > hi))
            return float(abs(a90 - a10))
        except Exception:
            return float("nan")

    sat = float((a >= 65000).mean())
    return {"beam": True, "background": bg, "max": float(a.max()), "saturated_fraction": sat,
            "box_px": {"x0": x0, "x1": x1, "y0": y0, "y1": y1, "width": x1 - x0 + 1, "height": y1 - y0 + 1},
            "box_mm": {"width": (x1 - x0 + 1) * pixel_um * 1e-3, "height": (y1 - y0 + 1) * pixel_um * 1e-3},
            "center_px": {"x": cx, "y": cy}, "center_method": method,
            "gauss_fwhm_px": {"x": gx[1] * 2.3548 if gx else None, "y": gy[1] * 2.3548 if gy else None},
            "blob_hotspot_px": {"x": int(bx_), "y": int(by_)}, "hotspot_px": {"x": int(round(cx)), "y": int(round(cy))},      # hotspot_px: legacy name of the centre
            "centroid_px": {"x": float(xs.mean()), "y": float(ys.mean())},
            "edge_width_10_90_px": {"left": edge_width(prof_x, x0, +1), "right": edge_width(prof_x, x1, -1), "top": edge_width(prof_y, y0, +1),
                                    "bottom": edge_width(prof_y, y1, -1)},
            "touches_frame": bool(x0 <= 2 or y0 <= 2 or x1 >= a.shape[1] - 3 or y1 >= a.shape[0] - 3),
            "mean_in_beam": float(a[mask].mean()), "pixel_um": pixel_um}


def fit_peak(x, y):
    """Peak position of a noisy scan by a Gaussian fit (falls back to the max)."""
    x, y = np.asarray(x, float), np.asarray(y, float)
    i = int(np.argmax(y))
    try:
        f = lambda t, a, m, s, c: a * np.exp(-0.5 * ((t - m) / s) ** 2) + c
        p, _ = curve_fit(f, x, y, p0=[y.max() - y.min(), x[i], (x.max() - x.min()) / 8.0, y.min()], maxfev=4000)
        if x.min() <= p[1] <= x.max():
            return float(p[1]), float(abs(p[2]) * 2.3548)
    except Exception:
        pass
    return float(x[i]), float("nan")


def beam_center(an, method="gaussian"):
    """(x, y) px of the beam in an `analyze_frame` result. method: 'gaussian' (default; the Gaussian-fit centre, `center_px`), 'blob' (smoothed-blob hotspot),
    'footprint' (middle of the footprint box - the right choice when the frame edge cuts the beam), 'centroid' (mask centre of mass).
    'hotspot' is accepted as the old name of 'gaussian'."""
    if not an.get("beam"):
        raise ValueError("no beam in the frame")
    if method in ("gaussian", "hotspot", "center"):
        c = an["center_px"]
    elif method == "blob":
        c = an["blob_hotspot_px"]
    elif method == "centroid":
        c = an["centroid_px"]
    elif method == "footprint":
        b = an["box_px"]
        c = {"x": (b["x0"] + b["x1"]) / 2.0, "y": (b["y0"] + b["y1"]) / 2.0}
    else:
        raise ValueError(f"unknown beam-centre method {method!r}")
    return float(c["x"]), float(c["y"])


def beam_offset_px(img, method="gaussian"):
    """(dx, dy) in frame px: the beam centre (default Gaussian-fit) minus the centre of its footprint box. Steering moves the beam inside the window the slits cut,
    so this is the steering signature. (0, 0) if there is no beam."""
    an = analyze_frame(img, 1.0)
    if not an.get("beam"):
        return (0.0, 0.0)
    b = an["box_px"]
    x, y = beam_center(an, method)
    return (x - (b["x0"] + b["x1"]) / 2.0, y - (b["y0"] + b["y1"]) / 2.0)
