"""Pure skyline-to-reference comparison policy."""

from __future__ import annotations

from pathlib import Path

from gsdl import viewblocks as vb
from gsdl.encoder import _Block, fdict
from gsdl.geom2d import normalize_series, resample_1d
from gsdl.viewblocks import SkylineData
from mcp_server import viewkit

# --------------------------------------------------------- skyline ref compare

def _ref_compare(sid: str, sky: SkylineData, pitch_min: float,
                 ref_path: str) -> str:
    """skyline(ref=...): the scene sweep vs a reference image's skyline
    (concept art, photo - no engine ground truth there). v0 baseline
    extractor: luminance horizon, honestly ranked ~estimated; the ref x-span
    is assumed to map linearly onto the scene sweep's azimuth span."""
    try:
        p = Path(ref_path)
        if not p.is_file():
            return f"ERROR: ref image not found: {ref_path}"
        if not viewkit.PIL_OK:
            return ("ERROR: pillow not installed - "
                    "pip install pillow into Python/.venv to analyze ref images.")
        pts = viewkit.ref_skyline(str(p), columns=96)
        if not pts:
            return f"ERROR: cannot read image: {ref_path}"

        elevs = sky.filled_elevs(pitch_min)
        n = 64
        scene_rs = resample_1d([float(i) for i in range(len(elevs))], elevs, n)
        ref_rs = resample_1d([q[0] for q in pts], [q[1] for q in pts], n)
        a = normalize_series(scene_rs)
        bseries = normalize_series(ref_rs)
        diffs = [x - y for x, y in zip(a, bseries)]
        mad = sum(abs(d) for d in diffs) / n
        similarity = max(0.0, 1.0 - mad / 2.0)

        win = max(4, n // 8)
        worst_i, worst_v = 0, -1.0
        for i in range(0, n - win):
            v = sum(abs(d) for d in diffs[i:i + win]) / win
            if v > worst_v:
                worst_i, worst_v = i, v
        b0 = sky.bearings[min(int(worst_i / n * len(sky.bearings)), len(sky.bearings) - 1)]
        b1 = sky.bearings[min(int((worst_i + win) / n * len(sky.bearings)), len(sky.bearings) - 1)]
        seg_mean = sum(diffs[worst_i:worst_i + win]) / win
        side = "scene_higher" if seg_mean > 0 else "scene_lower"

        blk = _Block(None)
        blk.add(f"{sid}_skyline", "similar_to", f"{p.stem}_ref ~{similarity:.2f}",
                "z-normalized shapes; ref x-span mapped onto scene az-span; "
                "v0 luminance extractor")
        blk.add(f"{sid}_skyline", "deviates",
                fdict({"seg": f"[{b0:.0f}°..{b1:.0f}°]", "side": side,
                       "mag": f"{worst_v:.1f}σ"}) + "#")
        return vb.view_shell("REF", f"skyline(ref={p.name})", blk.render())
    except (ValueError, ZeroDivisionError, OSError) as e:
        return f"ERROR: {e}"
