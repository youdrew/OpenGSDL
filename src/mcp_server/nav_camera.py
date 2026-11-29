"""Pure camera framing and LOS-candidate math for NeuroMap navigation."""

from __future__ import annotations

import math
from typing import Any, Dict, List, Optional, Tuple

from gsdl.encoder import fnum

FRAGMENT_MIN_M = 0.25  # bound min dim below this -> likely a shard/fragment/part,
                       # not a filmable whole asset (statue-search loop R2: a 0.11m
                       # Statue fingertip won the "smallest sculpture" slot)
PULL_MARGIN_M = 0.3    # a pulled-in camera stops this short of the blocking geometry
RING_MIN_CLEAR_M = 0.8 # pulled-in cameras closer to the target than this are useless
LOS_SAMPLES = 9        # centre + 8 bound corners (los_ring v1.1 multi-sample scoring)
VERIFY_MIN_VISIBLE = 0.02  # mask-measured frame share a landed pose must reach
VERIFY_WIDTH = 640     # verification probe shots stay small and fast
VERIFY_POSES_MAX = 2   # at most this many mask-verified poses per focus call
VERIFY_ALTS = 3        # ranked alternate poses kept for the verify retry loop
FLY_WARN_FRAC = 0.5    # manual fly_to warns when under half the sight-lines are clear
def _bearing_to_ue_yaw(bearing: float) -> float:
    return (90.0 - bearing) % 360.0


def look_at_to_yaw_pitch(coord: List[float], look_at: List[float]) -> Tuple[float, float]:
    """Camera at `coord` aiming at `look_at` -> (UE yaw, pitch) in degrees.

    UE yaw 0 = +X and grows toward +Y (matches viewblocks.Camera.basis, where
    forward = (cos yaw, sin yaw, sin pitch)); pitch is + up. Pure so fly_to's
    look_at can be pinned by the test suite without the editor. Degenerate
    (target == camera in XY and Z) keeps yaw and levels the pitch."""
    dx = float(look_at[0]) - float(coord[0])
    dy = float(look_at[1]) - float(coord[1])
    dz = float(look_at[2]) - float(coord[2])
    dh = math.hypot(dx, dy)
    yaw = math.degrees(math.atan2(dy, dx)) % 360.0 if dh > 1e-6 else 0.0
    pitch = math.degrees(math.atan2(dz, dh)) if (dh > 1e-6 or abs(dz) > 1e-6) else 0.0
    return yaw, max(-89.0, min(89.0, pitch))


def framing_distance(bound: List[float], fov_deg: float = 60.0,
                     margin: float = 1.3) -> float:
    """Horizontal camera-to-target distance that fits a `bound` [a,b,c] m
    object in a `fov_deg` view with `margin` slack, floored so the camera
    never starts inside the object. Pure (pinned by the frame_camera tests)."""
    a, b, c = float(bound[0]), float(bound[1]), float(bound[2])
    maxdim = max(a, b, c, 0.1)
    fov = max(1.0, min(float(fov_deg), 170.0))
    d = (maxdim * 0.5) / math.tan(math.radians(fov) * 0.5) * float(margin)
    return max(d, maxdim * 0.5 + 1.0)


def frame_camera(target: List[float], bound: List[float],
                 fov_deg: float = 60.0, view: str = "iso",
                 margin: float = 1.3) -> List[float]:
    """Camera world position that frames `target` (whose mesh measures `bound`
    [a,b,c] metres) so the whole object fits in view; the caller aims the
    camera back at `target` via look_at_to_yaw_pitch. `view` picks the azimuth:
      iso   - 3/4 oblique from +X/+Y, lifted (default; shows 3 faces)
      front - level, offset +Y (camera north of target, looking -Y)
      side  - level, offset +X (camera east of target, looking -X)
      top   - overhead, looking straight down
    The horizontal camera-to-target distance is held at the framing distance
    `d` for every view (iso lifts z on top of that), so framing is predictable
    and testable. `d = maxdim/2 / tan(fov/2) * margin`, floored so the camera
    never ends up inside the object. Pure so the test suite can pin it."""
    d = framing_distance(bound, fov_deg, margin)
    tx, ty, tz = float(target[0]), float(target[1]), float(target[2])
    v = (view or "iso").lower()
    if v == "top":
        return [tx, ty, tz + d]
    if v == "front":
        return [tx, ty + d, tz]
    if v == "side":
        return [tx + d, ty, tz]
    s = d / math.sqrt(2.0)                   # iso: +X/+Y oblique, horizontal dist == d
    return [tx + s, ty + s, tz + d * 0.6]


_RING_GENERIC_BOUND = [2.0, 2.0, 2.0]  # ring sizing when the instance has no bound


def ring_candidates(target: List[float], bound: Optional[List[float]],
                    fov_deg: float = 60.0, view: str = "iso",
                    margin: float = 1.3) -> List[Tuple[List[float], Dict[str, Any]]]:
    """Candidate camera positions for the LOS probe ring, BEST FIRST - the
    order encodes preference, and candidates[0] is exactly frame_camera(...)
    so an unblocked probe reproduces the classic framing bit-for-bit.

    Layout: 8 azimuths stepping +/-45 degrees away from the requested view's
    azimuth, all in that view's height style (iso = lifted, front/side =
    level), then 4 fallbacks (0/+90/-90/180) in the OTHER height style. top
    is special-cased (overhead + 4 tilted). Pure so the tests can pin it."""
    b = [float(v) for v in bound] if bound else list(_RING_GENERIC_BOUND)
    d = framing_distance(b, fov_deg, margin)
    tx, ty, tz = float(target[0]), float(target[1]), float(target[2])
    v = (view or "iso").lower()

    def cand(az_deg: float, z: float, style: str, off: float):
        r = math.radians(az_deg)
        pos = [tx + d * math.cos(r), ty + d * math.sin(r), z]
        return (pos, {"az_off": off, "style": style, "d": d})

    if v == "top":
        out = [([tx, ty, tz + d], {"az_off": 0.0, "style": "top", "d": d})]
        for az in (45.0, 135.0, 225.0, 315.0):
            r = math.radians(az)
            out.append(([tx + d * 0.35 * math.cos(r), ty + d * 0.35 * math.sin(r),
                         tz + d * 0.85], {"az_off": az, "style": "tilted", "d": d}))
        return out

    base_az = {"iso": 45.0, "front": 90.0, "side": 0.0}.get(v, 45.0)
    lifted = (v == "iso")
    z_main = tz + d * 0.6 if lifted else tz
    z_alt = tz if lifted else tz + d * 0.6
    style_main = "lifted" if lifted else "level"
    style_alt = "level" if lifted else "lifted"

    out = []
    for off in (0.0, 45.0, -45.0, 90.0, -90.0, 135.0, -135.0, 180.0):
        out.append(cand(base_az + off, z_main, style_main, off))
    for off in (0.0, 90.0, -90.0, 180.0):
        out.append(cand(base_az + off, z_alt, style_alt, off))
    return out


def _frac_of(r: Optional[Dict[str, Any]]) -> Optional[float]:
    """A los_ring result row's clear fraction. v1.1 rows carry `clear_frac`
    (multi-sample); legacy v1 rows read as binary 1.0/0.0. None for no row."""
    if r is None:
        return None
    if "clear_frac" in r:
        try:
            return max(0.0, min(1.0, float(r["clear_frac"])))
        except (TypeError, ValueError):
            return 0.0
    return 1.0 if r.get("clear") else 0.0


def pick_candidate(results: Optional[List[Dict[str, Any]]],
                   cands: List[Tuple[List[float], Dict[str, Any]]],
                   target: List[float], min_clear_m: float
                   ) -> Tuple[Optional[List[float]], Dict[str, Any]]:
    """Choose the camera from los_ring `results` (aligned to `cands` by index;
    candidate order encodes preference). Score = the candidate's clear FRACTION
    (multi-sample los_ring v1.1; legacy binary rows read 1.0/0.0): highest
    fraction wins, earlier preference order breaks ties - so a fully visible
    off-angle beats a slit-view of the requested angle, and with binary rows
    this reduces exactly to the old "first fully-clear candidate wins".
    All fractions zero -> the candidate with the deepest centre-ray clear run
    gets the camera PULLED IN along its segment (stopping PULL_MARGIN_M short
    of the blocker) when that still leaves at least `min_clear_m` of standoff;
    else (None, info) - the caller falls back to blind framing and the cook
    says so. info carries ranked `alternates` (pos + frac) for the mask-verify
    retry loop, plus `frac0` (the requested view's own fraction). Pure."""
    by_i: Dict[int, Dict[str, Any]] = {}
    for r in results or []:
        try:
            by_i[int(r.get("i", -1))] = r
        except (TypeError, ValueError):
            continue
    blocker0 = (by_i.get(0) or {}).get("blocker")
    frac0 = _frac_of(by_i.get(0))
    scored: List[Tuple[float, int]] = []          # (frac, idx), frac > 0 only
    best_cd, best_idx = -1.0, -1
    for idx in range(len(cands)):
        r = by_i.get(idx)
        if not r:
            continue
        f = _frac_of(r)
        if f and f > 0.0:
            scored.append((f, idx))
        cd = float(r.get("clear_dist", 0.0) or 0.0)
        if cd > best_cd:
            best_cd, best_idx = cd, idx
    if scored:
        scored.sort(key=lambda t: (-t[0], t[1]))
        f, idx = scored[0]
        pos, meta = cands[idx]
        r = by_i.get(idx) or {}
        alts = [{"i": ai, "frac": af, "pos": list(cands[ai][0]),
                 "az_off": cands[ai][1]["az_off"]}
                for af, ai in scored[1:1 + VERIFY_ALTS]]
        return list(pos), {"clear": f >= 0.999, "clear_frac": f,
                           "rays": int(r.get("rays", 1) or 1),
                           "pulled": False, "tried": len(cands), "picked": idx,
                           "az_off": meta["az_off"], "deviated": idx != 0,
                           "blocker0": blocker0, "frac0": frac0,
                           "blocker": r.get("blocker"), "alternates": alts}
    if best_idx >= 0 and best_cd - PULL_MARGIN_M >= min_clear_m:
        pos, meta = cands[best_idx]
        seg = math.dist(pos, target)
        f = (best_cd - PULL_MARGIN_M) / seg if seg > 1e-6 else 1.0
        cam = [target[k] + (pos[k] - target[k]) * f for k in range(3)]
        return cam, {"clear": False, "pulled": True, "tried": len(cands),
                     "picked": best_idx, "az_off": meta["az_off"],
                     "pull_dist": best_cd - PULL_MARGIN_M,
                     "blocker": (by_i.get(best_idx) or {}).get("blocker"),
                     "deviated": best_idx != 0, "blocker0": blocker0,
                     "frac0": frac0, "alternates": []}
    return None, {"clear": False, "pulled": False, "tried": len(cands),
                  "blocker0": blocker0, "max_clear": max(best_cd, 0.0),
                  "frac0": frac0, "alternates": []}


def mask_target_share(data: Dict[str, Any], actor_name: Optional[str],
                      asset_name: Optional[str]) -> Tuple[Optional[float], bool]:
    """The target's measured share of the frame, read from a capture wire
    dict's hit-proxy mask block -> (share 0..1 or None, mask_present).
    Row join: exact actor GetName first (unique per instance), asset short
    name as the ISM/foliage fallback (largest such row wins - the whole ISM
    actor is one row). Mask present but no row = the target renders zero
    visible pixels (that IS the measurement). Pure."""
    hm = data.get("hitmask") or {}
    rows = hm.get("actors") or []
    try:
        px_total = float(hm.get("px_total") or 0.0)
    except (TypeError, ValueError):
        px_total = 0.0
    if not hm or px_total <= 0.0:
        return None, False
    al = (actor_name or "").strip().lower()
    sl = (asset_name or "").strip().lower()
    best: Optional[float] = None
    for row in rows:
        if al and str(row.get("actor", "")).lower() == al:
            best = float(row.get("px", 0.0) or 0.0)
            break
        if sl and str(row.get("asset", "")).lower() == sl:
            px = float(row.get("px", 0.0) or 0.0)
            best = px if best is None else max(best, px)
    if best is None:
        return 0.0, True
    return best / px_total, True
