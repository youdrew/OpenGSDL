"""Negative-space perception: find_opening locates the MOUTH of an enclosed
cavity (a cave stacked from rocks) by measuring where sight-lines escape.

A cave is not an asset - it is the air the rocks failed to occupy, so no
asset search can point at its entrance. This tool measures the void itself:

  1. grid candidate points over the search circle (two heights above the
     local ground estimate),
  2. score every point's ENCLOSURE with one batched `rays` wire call
     (16 spokes + up + down per point): interior = mostly walled around,
     roofed above, floored below, and >= 1 escape direction,
  3. scan from SEVERAL interior stations (the deixis point + alternately the
     best-enclosed pocket cores and farthest-spread points), each firing the
     fine fan (5 pitch bands x 120 azimuths, full attribution) + a +30 ring
     (climb-over windows) + a sparse dome (skylights). Each station's level
     band is a horizontal slice of the cavity's footprint read as a 2D concave
     hull: near hits = the enclosing shell, escape runs = boundary gaps ->
     openings tagged doorway / one-sided flare; the shell's actors name which
     rocks the cavity is BUILT FROM (composed_of / topology),
  4. FUSE the stations: same-side sightings of one mouth merge; two
     anti-parallel sightings whose connecting segment measures clear are one
     interior PASSAGE (a hall<->chamber door is one link, not two mouths).
     Then REFINE each mouth with a 0.25-deg fan from its best station: jamb
     clusters -> width = closest wall-to-wall approach (exact, replaces the
     angular ~), the jamb segment's endpoint coordinates, mid-gap obstacles,
     and a vertical sweep for measured sill/lintel height,
  5. cook GSDL text + a ready fly_to pose that frames the widest mouth from
     outside; degrade honestly when the space reads as open field (no
     enclosure), roofless courtyard (no lid), or sealed void (no escape).

Wire cost: one `probe`, one batched `rays` (grid scoring), one fan per
station, one batched segment check (passage confirmation), one fan per
refined mouth. Escape gate adapts per station: FAR_K x median shell distance,
clamped to FAR_CLAMP - a 6 m burrow and a 30 m cavern both read correctly.
The pure helpers below register() are pinned by tests/test_opening.py.
"""

from __future__ import annotations

import math
from statistics import median
from typing import Any, Callable, Dict, List, Optional, Tuple

from gsdl.encoder import fnum
from gsdl.vocab import bearing_to_compass

from mcp_server.bridge import BridgeError

_counters = {"open": 0}

# ---- measurement geometry --------------------------------------------------
COARSE_AZ = 16             # horizontal spokes per grid point
FINE_AZ = 120              # fine ring resolution (3 deg / column)
FINE_PITCHES = (-20.0, -10.0, 0.0, 10.0, 20.0)  # deg; 0 is the primary band
Z_LEVELS = (1.2, 2.8)      # candidate heights above local ground (m)
GRID_STEP_MIN = 2.0        # m between candidate points (floor)
COARSE_MAX_DIST = 80.0     # m; coarse phase only needs escape yes/no
FINE_MAX_DIST = 200.0      # m; fine phase records far witnesses for `beyond`
MAX_BATCH_RAYS = 30000     # stay under the wire op's 32768 cap with margin

# ---- interior gates ---------------------------------------------------------
ENCLOSED_MIN = 0.55        # walled-spoke fraction to count as "inside something"
WALL_MAX_M = 18.0          # a hit farther than this is scenery, not a wall that
                           # encloses you - keeps a big valley between rock
                           # masses from scoring as a "cave" (tunable per call)
ROOF_MAX_M = 25.0          # an up-hit farther than this is canopy/sky, not a roof
FLOOR_MAX_M = 6.0          # a down-hit farther than this = hovering over a drop
MIN_CLEARANCE_M = 1.0      # nearest wall must be at least this far: a point
                           # wedged between mushroom stems at ankle height is
                           # "enclosed" by furniture, and its gaps cook into
                           # 0.5m fake mouths - a cave interior fits a person
FAR_K = 3.5                # escape gate = FAR_K x median shell distance ...
FAR_CLAMP = (15.0, 60.0)   # ... clamped into this window (m)
MIN_SECTOR_DEG = 6.0       # narrower escape runs are cracks, not mouths
BROAD_SECTOR_DEG = 100.0   # wider reads as an open SIDE; width-in-m saturates
ASYM_RATIO = 2.5           # a "doorway" needs a NEAR wall on BOTH flanks at
                           # comparable range; a lopsided throat ratio past this
                           # (or a missing near flank) is a one-sided opening
                           # that flares out, not a passage of a definite width
WIRE_TIMEOUT_S = 90.0

# ---- multi-station + refinement (v2) ----------------------------------------
STATION_MIN_SEP = 4.0      # m between stations; below this two stations would
                           # mostly re-measure the same air
STATION_MAX = 8
WINDOW_PITCH_HI = 30.0     # extra raised ring: a gap open at +10..+30 deg but
                           # walled at level = a climb-over lip / window, which
                           # the level-only reader structurally misses
DOME_SPEC = ((30.0, 16), (45.0, 12), (60.0, 8), (75.0, 6), (85.0, 4))
FUSE_POS_M = 3.0           # same-side views of one mouth land within this
SAME_DOT = 0.3             # ... and their outward directions roughly agree
PASSAGE_DOT = -0.3         # anti-parallel outwards from two stations = the
                           # "outside" of each is the other's inside - an
                           # interior passage, IF the two throat points connect
PASSAGE_POS_M = 8.0        # max corridor length matched as one passage
REFINE_STEP_DEG = 0.25     # refinement fan resolution (jamb localization)
REFINE_MARGIN_DEG = 4.0    # widen the refine window past the coarse gap edges
VSWEEP = (-40.0, 70.0, 2.5)  # vertical sweep at the mouth bearing: sill/lintel


def _next_id(kind: str, prefix: str) -> str:
    _counters[kind] += 1
    return f"{prefix}{_counters[kind]}"


# ---------------------------------------------------------------- pure: dirs

def bearing_dir(bearing_deg: float, pitch_deg: float = 0.0) -> List[float]:
    """Compass bearing (N=+Y, E=+X) + pitch -> world unit vector."""
    b = math.radians(bearing_deg)
    p = math.radians(pitch_deg)
    return [math.sin(b) * math.cos(p), math.cos(b) * math.cos(p), math.sin(p)]


def ring_dirs(n: int, pitch_deg: float = 0.0) -> List[List[float]]:
    """n dirs at even bearings 0, 360/n, ... (index i -> bearing i*360/n)."""
    return [bearing_dir(360.0 * i / n, pitch_deg) for i in range(n)]


def coarse_dirs() -> List[List[float]]:
    """Per-grid-point spoke set: COARSE_AZ level spokes, then up, then down."""
    return ring_dirs(COARSE_AZ) + [[0.0, 0.0, 1.0], [0.0, 0.0, -1.0]]


def fine_dirs() -> List[List[float]]:
    """FINE_PITCHES rings of FINE_AZ columns each, then up, then down."""
    out: List[List[float]] = []
    for p in FINE_PITCHES:
        out.extend(ring_dirs(FINE_AZ, p))
    out.append([0.0, 0.0, 1.0])
    out.append([0.0, 0.0, -1.0])
    return out


def grid_points(cx: float, cy: float, radius: float,
                ground_at: Callable[[float, float], float],
                max_rays: int = MAX_BATCH_RAYS) -> List[List[float]]:
    """Candidate origins on a square grid clipped to the circle, at Z_LEVELS
    above the local ground. Step widens until the batch fits max_rays."""
    per_pt = len(coarse_dirs())
    step = max(GRID_STEP_MIN, radius / 9.0)
    while True:
        pts: List[List[float]] = []
        n = int(radius // step)
        for i in range(-n, n + 1):
            for j in range(-n, n + 1):
                x, y = cx + i * step, cy + j * step
                if (x - cx) ** 2 + (y - cy) ** 2 > radius * radius:
                    continue
                g = ground_at(x, y)
                for dz in Z_LEVELS:
                    pts.append([round(x, 2), round(y, 2), round(g + dz, 2)])
        if len(pts) * per_pt <= max_rays or step > radius:
            return pts
        step *= 1.35


# ------------------------------------------------------------- pure: scoring

def far_gate(hit_dists: List[float]) -> float:
    """Adaptive escape threshold: FAR_K x median shell distance, clamped."""
    if not hit_dists:
        return FAR_CLAMP[0]
    return max(FAR_CLAMP[0], min(FAR_CLAMP[1], FAR_K * median(hit_dists)))


def score_point(dists: List[Optional[float]],
                wall_max: float = WALL_MAX_M) -> Dict[str, Any]:
    """Enclosure metrics for one grid point's coarse spokes (aligned with
    coarse_dirs()). All inputs meters; None = the ray escaped max_dist.
    A spoke only counts as WALLED when its hit is nearer than wall_max -
    the escape gate adapts to the room, but "walls" must be close enough
    to actually enclose you (a valley rimmed by cliffs 40m out is scenery)."""
    az = dists[:COARSE_AZ]
    up, down = dists[COARSE_AZ], dists[COARSE_AZ + 1]
    hits = [d for d in az if d is not None]
    gate = far_gate(hits)
    walled = sum(1 for d in hits if d < min(gate, wall_max))
    escapes = COARSE_AZ - walled
    return {
        "enclosure": walled / float(COARSE_AZ),
        "escapes": escapes,
        "gate": gate,
        "roof": up is not None and up <= ROOF_MAX_M,
        "roof_d": up,
        "floor_d": down,
        "clearance": min(hits) if hits else None,
    }


def is_interior(s: Dict[str, Any]) -> bool:
    """Inside a cave = walled + roofed + floored + person-sized room to stand
    + still leaking somewhere."""
    return (bool(s["roof"])
            and s["floor_d"] is not None and s["floor_d"] <= FLOOR_MAX_M
            and s["clearance"] is not None and s["clearance"] >= MIN_CLEARANCE_M
            and s["enclosure"] >= ENCLOSED_MIN
            and s["escapes"] >= 1)


def rank_key(s: Dict[str, Any]) -> Tuple[float, float]:
    """Tie-break among equally-near interior points: most enclosed wins;
    roomier breaks ties (a point jammed against - or inside - a rock has
    near-zero clearance)."""
    return (s["enclosure"], s["clearance"] or 0.0)


def select_interior(interior: List[Tuple[Dict[str, Any], List[float]]],
                    ax: float, ay: float
                    ) -> Tuple[Dict[str, Any], List[float]]:
    """Pick the cavity point the caller MEANT: the interior point nearest the
    anchor. The anchor is the pointing finger (deixis) - in a cave COMPLEX,
    'most enclosed anywhere in the circle' drifts to the tightest side
    pocket, answering a question nobody asked; the chamber being pointed at
    wins even when a broom closet two rooms over is more enclosed.
    rank_key breaks near-ties within half a grid step."""
    def key(t):
        s, p = t
        d = math.hypot(p[0] - ax, p[1] - ay)
        e, c = rank_key(s)
        return (round(d, 0), -e, -c)   # metre-bucketed distance, then quality
    return min(interior, key=key)


# ------------------------------------------------------------- pure: sectors

def escape_runs(dists: List[Optional[float]], gate: float) -> List[Tuple[int, int]]:
    """Wrap-aware contiguous escape runs on one bearing-ordered ring.
    Returns [(start_index, length)]; a fully escaping ring is [(0, n)]."""
    n = len(dists)
    esc = [d is None or d >= gate for d in dists]
    if all(esc):
        return [(0, n)]
    if not any(esc):
        return []
    start_scan = 0
    while esc[start_scan]:          # start the walk inside a wall
        start_scan += 1
    runs: List[Tuple[int, int]] = []
    run_start: Optional[int] = None
    run_len = 0
    for k in range(n):
        i = (start_scan + k) % n
        if esc[i]:
            if run_start is None:
                run_start = i
            run_len += 1
        elif run_start is not None:
            runs.append((run_start, run_len))
            run_start, run_len = None, 0
    if run_start is not None:
        runs.append((run_start, run_len))
    return runs


def analyze_openings(rows_by_band: Dict[float, List[Dict[str, Any]]],
                     origin: List[float],
                     max_openings: int = 3) -> Dict[str, Any]:
    """Turn the fine scan into ranked openings. rows_by_band maps pitch ->
    FINE_AZ wire rows ({hit, dist, short, ...}) in bearing order. Pure."""
    n = FINE_AZ
    step_deg = 360.0 / n
    p0 = rows_by_band[0.0]
    d0 = [r.get("dist") if r.get("hit") else None for r in p0]
    gate = far_gate([d for d in d0 if d is not None])
    runs = [(s, ln) for s, ln in escape_runs(d0, gate)]
    leaks = sum(1 for _, ln in runs if ln * step_deg < MIN_SECTOR_DEG)
    runs = [(s, ln) for s, ln in runs if ln * step_deg >= MIN_SECTOR_DEG]
    runs.sort(key=lambda r: -r[1])

    shell = [d for d in d0 if d is not None and d < gate]
    rim_cap = 2.5 * median(shell) if shell else gate

    # Topology / co-occurrence: the actors the shell is built from. A cave is
    # negative space, but the ROCKS whose sight-blocking makes it are nameable
    # - every column that hits within rim_cap is a piece of the enclosing wall.
    # This is the "which assets compose this cavity" answer that no asset search
    # or escape-sector reading can give; it falls straight out of the footprint.
    ring_actors: List[str] = []
    for i in range(n):
        w = p0[i].get("short")
        if d0[i] is not None and d0[i] <= rim_cap and w and w not in ring_actors:
            ring_actors.append(w)

    openings: List[Dict[str, Any]] = []
    for start, ln in runs[:max_openings]:
        width_deg = ln * step_deg
        bearing = ((start + (ln - 1) / 2.0) * step_deg) % 360.0
        center_i = int(round(start + (ln - 1) / 2.0)) % n

        # The rim is the wall the mouth cuts through, so its distance must be
        # shell-commensurate: a grey edge column (far hit just under the
        # escape gate) is a witness THROUGH the mouth, not the rim - walk a
        # few columns deeper into the wall for a shell-distance hit.
        def _rim_pick(edge_i: int, step_dir: int) -> Tuple[int, float, bool]:
            for k in range(3):
                i = (edge_i + step_dir * k) % n
                d = d0[i]
                if d is not None and d <= rim_cap:
                    return i, d, True    # a real near wall flanks the gap here
            d = d0[edge_i]
            return edge_i, (d if d is not None else gate), False

        prev_i, next_i = (start - 1) % n, (start + ln) % n
        ra_i, ra_d, ra_near = _rim_pick(prev_i, -1)
        rb_i, rb_d, rb_near = _rim_pick(next_i, +1)
        throat = (ra_d + rb_d) / 2.0

        dv = bearing_dir(bearing)
        pos = [round(origin[0] + dv[0] * throat, 2),
               round(origin[1] + dv[1] * throat, 2),
               round(origin[2], 2)]

        esc_pitches = []
        for p, rows in rows_by_band.items():
            r = rows[center_i]
            d = r.get("dist") if r.get("hit") else None
            if d is None or d >= gate:
                esc_pitches.append(p)
        if not esc_pitches:
            esc_pitches = [0.0]
        half_band = (FINE_PITCHES[1] - FINE_PITCHES[0]) / 2.0
        height = throat * (math.tan(math.radians(max(esc_pitches) + half_band))
                           - math.tan(math.radians(min(esc_pitches) - half_band)))

        broad = width_deg >= BROAD_SECTOR_DEG
        width = None if broad else 2.0 * throat * math.tan(math.radians(width_deg / 2.0))

        # Doorway vs one-sided flare (footprint topology): a passage of a
        # definite width has a near wall on BOTH flanks at comparable range;
        # if one flank opens out (no near rim) or the two are wildly staggered,
        # it flares - the width figure is then an angular extent, not a gap.
        asym = bool(ra_d and rb_d and max(ra_d, rb_d) / min(ra_d, rb_d) > ASYM_RATIO)
        if broad:
            kind = "open_side"
        elif ra_near and rb_near and not asym:
            kind = "doorway"
        else:
            kind = "one_sided"

        rim: List[str] = []
        for i in (ra_i, (ra_i - 1) % n, rb_i, (rb_i + 1) % n):
            w = p0[i].get("short")
            if d0[i] is not None and d0[i] <= rim_cap and w and w not in rim:
                rim.append(w)

        beyond: List[Tuple[str, float]] = []
        seen = set()
        for p in FINE_PITCHES:
            rows = rows_by_band[p]
            for k in range(ln):
                r = rows[(start + k) % n]
                d = r.get("dist") if r.get("hit") else None
                w = r.get("short")
                if d is not None and d >= gate and w and w not in seen:
                    seen.add(w)
                    beyond.append((w, d))
        beyond.sort(key=lambda t: t[1])

        def _jxy(i: int, dd: float) -> List[float]:
            b = math.radians(i * step_deg)
            return [round(origin[0] + math.sin(b) * dd, 2),
                    round(origin[1] + math.cos(b) * dd, 2)]

        openings.append({
            "bearing": round(bearing, 1),
            "width_deg": round(width_deg, 1),
            "width_m": None if width is None else round(width, 1),
            "height_m": round(max(height, 0.0), 1),
            "throat": round(throat, 1),
            "pos": pos,
            "bands": sorted(esc_pitches),
            "broad": broad,
            "kind": kind,
            "window": [start, ln],
            "jambs": [_jxy(ra_i, ra_d), _jxy(rb_i, rb_d)],
            "jamb_near": [ra_near, rb_near],
            "rim": rim[:4],
            "beyond": beyond[:3],
        })
    return {"openings": openings, "gate": round(gate, 1), "leaks": leaks,
            "rim_cap": round(rim_cap, 1), "ring_actors": ring_actors}


# -------------------------------------------------- pure: multi-station (v2)

def pick_stations(interior: List[Tuple[Dict[str, Any], List[float]]],
                  ax: float, ay: float, k: int = 5
                  ) -> List[Tuple[Dict[str, Any], List[float]]]:
    """Scan stations: the deixis-selected point first, then alternately the
    best-enclosed remaining pocket core (mouth-finding wants stations INSIDE
    chambers) and the farthest-spread point (coverage of an L-shaped or
    multi-room complex), each >= STATION_MIN_SEP from every chosen one."""
    best = select_interior(interior, ax, ay)
    chosen = [best]

    def sep_ok(p):
        return all(math.hypot(p[0] - c[1][0], p[1] - c[1][1]) >= STATION_MIN_SEP
                   for c in chosen)

    cores = sorted(interior, key=lambda t: rank_key(t[0]), reverse=True)
    want_core = True
    while len(chosen) < max(1, min(k, STATION_MAX)):
        core = next((t for t in cores if t is not best and t not in chosen
                     and sep_ok(t[1])), None)
        rest = [t for t in interior if t is not best and t not in chosen
                and sep_ok(t[1])]
        spread = (max(rest, key=lambda t: min(
            math.hypot(t[1][0] - c[1][0], t[1][1] - c[1][1]) for c in chosen))
            if rest else None)
        cand = (core or spread) if want_core else (spread or core)
        if cand is None:
            break
        chosen.append(cand)
        want_core = not want_core
    return chosen


def station_fan_dirs() -> Tuple[List[List[float]], Dict[str, Tuple[int, int]]]:
    """One station's scan: the standard fine fan (5 pitch bands + up/down,
    same layout analyze_openings expects) + a +30 deg ring (window/lip
    detection) + a sparse dome (skylight detection)."""
    dirs = fine_dirs()
    layout: Dict[str, Tuple[int, int]] = {"fine": (0, len(dirs))}

    def add(name: str, block: List[List[float]]) -> None:
        layout[name] = (len(dirs), len(block))
        dirs.extend(block)

    add("band_hi", ring_dirs(FINE_AZ, WINDOW_PITCH_HI))
    for p, n in DOME_SPEC:
        add(f"dome{p:.0f}", ring_dirs(n, p))
    return dirs, layout


def _ring_escape_windows(rows: List[Dict[str, Any]], gate: float
                         ) -> List[Tuple[int, int, List[str]]]:
    """(start, len, far witnesses) per escape run on one attributed ring."""
    dists = [(r.get("dist") if r.get("hit") else None) for r in rows]
    out = []
    for start, ln in escape_runs(dists, gate):
        wit: List[str] = []
        for i in range(ln):
            r = rows[(start + i) % len(rows)]
            d = r.get("dist") if r.get("hit") else None
            w = r.get("short")
            if d is not None and d >= gate and w and w not in wit:
                wit.append(w)
        out.append((start, ln, wit[:3]))
    return out


def high_gaps(band_rows: Dict[float, List[Dict[str, Any]]],
              level_openings: List[Dict[str, Any]], gate: float
              ) -> List[Dict[str, Any]]:
    """Raised-band escape windows with NO level counterpart = climb-over lips
    / windows: real openings a level-only reader structurally misses. Merges
    overlapping windows across bands; suppresses anything overlapping a level
    opening's column range (those already lift that opening's height)."""
    n = FINE_AZ
    level_cols = set()
    for op in level_openings:
        s, ln = op.get("window", [0, 0])
        for i in range(-1, ln + 1):                    # pad one column
            level_cols.add((s + i) % n)
    found: List[Dict[str, Any]] = []
    for p, rows in sorted(band_rows.items()):
        for start, ln, wit in _ring_escape_windows(rows, gate):
            if ln * (360.0 / n) < MIN_SECTOR_DEG:
                continue
            cols = {(start + i) % n for i in range(ln)}
            if cols & level_cols:
                continue
            hit = next((g for g in found if g["cols"] & cols), None)
            if hit:
                hit["cols"] |= cols
                hit["pitches"].add(p)
                hit["beyond"] = (hit["beyond"] + [w for w in wit
                                                 if w not in hit["beyond"]])[:3]
            else:
                found.append({"cols": set(cols), "pitches": {p},
                              "beyond": list(wit)})
    out = []
    for g in found:
        cols = sorted(g["cols"])
        # contiguous by construction per ring; report the angular range
        b0, b1 = cols[0] * 360.0 / n, cols[-1] * 360.0 / n
        out.append({"az0": round(b0, 1), "az1": round(b1, 1),
                    "span": round(len(cols) * 360.0 / n, 1),
                    "pitches": sorted(g["pitches"]),
                    "beyond": g["beyond"]})
    return out


def dome_read(dome_rows: Dict[float, List[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    """Skylights = dome rays that MISS entirely (true sky). Far HITS are not
    skylights - they are the roof of a larger cavern, reported elsewhere."""
    sky: List[Dict[str, Any]] = []
    for p, rows in sorted(dome_rows.items()):
        n = len(rows)
        if not n:
            continue
        step = 360.0 / n
        miss = [not r.get("hit") for r in rows]
        i = 0
        while i < n:
            if miss[i]:
                j = i
                while j + 1 < n and miss[j + 1]:
                    j += 1
                sky.append({"pitch": p, "az0": round(i * step, 1),
                            "az1": round(j * step, 1),
                            "span": round((j - i + 1) * step, 1)})
                i = j + 1
            else:
                i += 1
    return sky


def fuse_same_side(cands: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Cluster per-station mouth candidates that are the SAME mouth seen from
    the same side: positions within FUSE_POS_M and agreeing outward
    directions. Representative = the closest view (smallest throat)."""
    entries: List[Dict[str, Any]] = []
    used = [False] * len(cands)
    for i, a in enumerate(cands):
        if used[i]:
            continue
        used[i] = True
        group = [a]
        da = bearing_dir(a["bearing"])
        for j in range(i + 1, len(cands)):
            if used[j]:
                continue
            b = cands[j]
            db = bearing_dir(b["bearing"])
            if (math.dist(a["pos"][:2], b["pos"][:2]) < FUSE_POS_M
                    and da[0] * db[0] + da[1] * db[1] > SAME_DOT):
                group.append(b)
                used[j] = True
        rep = min(group, key=lambda m: m["throat"])
        entries.append({"kind": "mouth", "rep": rep,
                        "seen_by": sorted({m["station"] for m in group})})
    return entries


def passage_candidates(entries: List[Dict[str, Any]]) -> List[Tuple[int, int]]:
    """Pairs of fused entries that LOOK like the two ends of one interior
    passage: anti-parallel outward directions, positions within PASSAGE_POS_M.
    Confirmation (the connecting segment is actually clear) is measured by the
    caller with one batched rays call - geometry proposes, rays dispose."""
    out = []
    for i in range(len(entries)):
        for j in range(i + 1, len(entries)):
            a, b = entries[i]["rep"], entries[j]["rep"]
            da, db = bearing_dir(a["bearing"]), bearing_dir(b["bearing"])
            if (da[0] * db[0] + da[1] * db[1] < PASSAGE_DOT
                    and math.dist(a["pos"][:2], b["pos"][:2]) < PASSAGE_POS_M):
                out.append((i, j))
    return out


def fuse_passages(entries: List[Dict[str, Any]],
                  pairs: List[Tuple[int, int]],
                  clear: Dict[Tuple[int, int], bool]) -> List[Dict[str, Any]]:
    """Merge confirmed passage pairs into single 'passage' entries; a pair
    whose connecting segment is blocked stays two separate mouths (two nearby
    mouths of two different cavities are NOT one passage)."""
    absorbed: Dict[int, int] = {}
    out: List[Dict[str, Any]] = []
    for i, j in pairs:
        if clear.get((i, j)) and i not in absorbed and j not in absorbed:
            a, b = entries[i], entries[j]
            pa, pb = a["rep"]["pos"], b["rep"]["pos"]
            mid = [round((pa[0] + pb[0]) / 2, 2), round((pa[1] + pb[1]) / 2, 2),
                   round((pa[2] + pb[2]) / 2, 2)]
            out.append({"kind": "passage", "a": a, "b": b, "pos": mid,
                        "length": round(math.dist(pa[:2], pb[:2]), 1),
                        "seen_by": sorted(set(a["seen_by"]) | set(b["seen_by"]))})
            absorbed[i] = len(out) - 1
            absorbed[j] = len(out) - 1
    for k, e in enumerate(entries):
        if k not in absorbed:
            out.append(e)
    return out


# ---------------------------------------------------- pure: refinement (v2)

def refine_dirs(bearing: float, span_deg: float
                ) -> Tuple[List[List[float]], int, List[float], List[float]]:
    """Dense level fan across the gap window + a vertical sweep at the mouth
    bearing. Returns (dirs, n_az, azs, pitches)."""
    half = span_deg / 2.0 + REFINE_MARGIN_DEG
    n_az = int(round(2.0 * half / REFINE_STEP_DEG)) + 1
    azs = [(bearing - half + REFINE_STEP_DEG * i) % 360.0 for i in range(n_az)]
    dirs = [bearing_dir(a, 0.0) for a in azs]
    lo, hi, st = VSWEEP
    pitches = []
    p = lo
    while p <= hi + 1e-9:
        pitches.append(round(p, 2))
        p += st
    dirs.extend(bearing_dir(bearing, q) for q in pitches)
    return dirs, n_az, azs, pitches


def jamb_width(left_pts: List[Tuple[float, float]],
               right_pts: List[Tuple[float, float]]
               ) -> Optional[Tuple[float, Tuple[float, float], Tuple[float, float]]]:
    """The mouth as a MEASURED segment: the closest approach of the two jamb
    point clouds. Immune to radial stagger (one wall deeper than the other) and
    to angular resolution - this is the number a naive |R-L| or an angular
    estimate can only approximate."""
    if not left_pts or not right_pts:
        return None
    best = None
    for a in left_pts:
        for b in right_pts:
            d = math.hypot(a[0] - b[0], a[1] - b[1])
            if best is None or d < best[0]:
                best = (d, a, b)
    return best


def read_refined(hits: List[Dict[str, Any]], n_az: int, azs: List[float],
                 pitches: List[float], origin: List[float], bearing: float,
                 gate: float, rim_cap: float) -> Optional[Dict[str, Any]]:
    """Turn a refinement fan into measured mouth geometry: jamb clusters ->
    width (closest cross-pair) + mouth segment + midpoint + any mid-gap
    obstacle; vertical sweep -> sill/lintel angles -> measured height."""
    lvl = hits[:n_az]
    dists = [(r.get("dist") if r.get("hit") else None) for r in lvl]
    esc = [d is None or d >= gate for d in dists]
    if not any(esc) or all(esc):
        return None

    # the escape RUN nearest the coarse bearing = the gap being refined
    def _rel(az: float) -> float:
        return ((az - bearing + 180.0) % 360.0) - 180.0
    runs = []
    i = 0
    while i < len(esc):
        if esc[i]:
            j = i
            while j + 1 < len(esc) and esc[j + 1]:
                j += 1
            runs.append((i, j))
            i = j + 1
        else:
            i += 1
    # the refine window is only span+2*margin wide: every escape run in it
    # belongs to THIS gap. The outermost edges define the opening; near hits
    # BETWEEN runs (a mushroom stem splitting the doorway) are obstacles.
    i0, i1 = runs[0][0], runs[-1][1]

    def _pt(k: int) -> Optional[Tuple[float, float]]:
        d = dists[k]
        if d is None or d > rim_cap:
            return None
        b = math.radians(azs[k])
        return (round(origin[0] + math.sin(b) * d, 3),
                round(origin[1] + math.cos(b) * d, 3))

    def _edge(start: int, step: int) -> Optional[Tuple[float, float]]:
        k = start
        hops = 0
        while 0 <= k < len(azs) and hops < int(2.0 / REFINE_STEP_DEG):
            p = _pt(k)
            if p is not None:
                return p
            k += step
            hops += 1
        return None

    # silhouette edges: the last wall points flanking the escape run. These
    # DEFINE the visible slot; their separation projected PERPENDICULAR to
    # the escape direction is the aperture. (A slanted slot self-occludes one
    # jamb face - a naive closest-pair over visible points then measures a
    # diagonal across the corridor, 4.8m for a real 0.8m door.)
    pa = _edge(i0 - 1, -1)
    pb = _edge(i1 + 1, +1)
    if pa is None or pb is None:
        return None
    mid_az = azs[(i0 + i1) // 2]
    ux, uy = math.sin(math.radians(mid_az)), math.cos(math.radians(mid_az))
    vx, vy = pb[0] - pa[0], pb[1] - pa[1]
    rad = vx * ux + vy * uy
    aperture = math.hypot(vx - rad * ux, vy - rad * uy)

    # a pinch deeper in the corridor can be narrower than the aperture: check
    # the closest cross-pair of the full flanking clusters too, take the min
    left = [p for k in range(len(azs)) if _rel(azs[k]) < -0.5
            and (p := _pt(k)) is not None]
    right = [p for k in range(len(azs)) if _rel(azs[k]) > 0.5
             and (p := _pt(k)) is not None]
    mid_block: List[str] = []
    for k in range(i0, i1 + 1):
        if esc[k]:
            continue                       # escape column, nothing standing here
        d = dists[k]
        if d is not None and d <= rim_cap:
            w = lvl[k].get("short")
            if w and w not in mid_block:
                mid_block.append(w)
    jw = jamb_width(left, right)
    width = aperture
    if jw is not None and jw[0] < aperture:
        width, pa, pb = jw
    mid = [round((pa[0] + pb[0]) / 2, 2), round((pa[1] + pb[1]) / 2, 2),
           round(origin[2], 2)]
    throat = (math.hypot(pa[0] - origin[0], pa[1] - origin[1])
              + math.hypot(pb[0] - origin[0], pb[1] - origin[1])) / 2.0

    vs = hits[n_az:n_az + len(pitches)]
    esc = [(r.get("dist") if r.get("hit") else None) for r in vs]
    esc_b = [d is None or d >= gate for d in esc]
    height = None
    sill = lintel = None
    if any(esc_b):
        # the contiguous escape run nearest pitch 0 = the mouth's vertical span
        zero_i = min(range(len(pitches)), key=lambda i: abs(pitches[i]))
        best_run = None
        i = 0
        while i < len(pitches):
            if esc_b[i]:
                j = i
                while j + 1 < len(pitches) and esc_b[j + 1]:
                    j += 1
                d0 = 0 if i <= zero_i <= j else min(abs(i - zero_i), abs(j - zero_i))
                if best_run is None or d0 < best_run[0]:
                    best_run = (d0, i, j)
                i = j + 1
            else:
                i += 1
        _, i0, i1 = best_run
        lo_p, hi_p = pitches[i0], pitches[i1]
        st = VSWEEP[2]
        height = throat * (math.tan(math.radians(hi_p + st / 2))
                           - math.tan(math.radians(lo_p - st / 2)))
        sill, lintel = lo_p, hi_p
    return {"width": round(width, 2), "jambs": [list(pa), list(pb)],
            "pos": mid, "throat": round(throat, 1),
            "height": None if height is None else round(max(height, 0.0), 1),
            "sill_lintel": (sill, lintel), "obstacle": mid_block[:2]}


def fly_pose_for(opening: Dict[str, Any]) -> Tuple[List[float], List[float]]:
    """Camera pose that frames a mouth from OUTSIDE, aimed back at it."""
    depth = opening["beyond"][0][1] if opening["beyond"] else opening["throat"]
    out_d = min(8.0, max(4.0, 0.35 * depth))
    dv = bearing_dir(opening["bearing"])
    pos = opening["pos"]
    cam = [round(pos[0] + dv[0] * out_d, 2),
           round(pos[1] + dv[1] * out_d, 2),
           round(pos[2] + 1.5, 2)]
    return cam, pos


# ---------------------------------------------------------------- pure: cook

def _band_label(pitches: List[float]) -> str:
    tags = []
    if any(p < -1.0 for p in pitches):
        tags.append("low")
    if any(abs(p) <= 1.0 for p in pitches):
        tags.append("level")
    if any(p > 1.0 for p in pitches):
        tags.append("high")
    return "+".join(tags) or "level"


def _fvec(v: List[float]) -> str:
    return "[" + ", ".join(fnum(x) for x in v) + "]m"


def cook_opening_text(oid: str, origin_label: str, cavity: Dict[str, Any],
                      cavity_pos: List[float], analysis: Dict[str, Any],
                      evidence: Dict[str, Any], roof_who: str = "") -> str:
    """Success cook: cavity line, opening lines, rim/beyond, evidence, fly-to."""
    lines = ["@gsql v0.1",
             f"# opening result: {origin_label} -> {oid}",
             f"opening(id={oid}, source=find_opening) {{", ""]
    roof_note = f", roof_over:{fnum(cavity['roof_d'])}m" if cavity.get("roof_d") is not None else ""
    floor_note = f", floor_under:{fnum(cavity['floor_d'])}m" if cavity.get("floor_d") is not None else ""
    clear_note = f", clearance:{fnum(cavity['clearance'])}m" if cavity.get("clearance") is not None else ""
    lines.append(f"  {oid} cavity_at {_fvec(cavity_pos)} "
                 f"{{enclosure:{cavity['enclosure']:.0%}{roof_note}{floor_note}{clear_note}}}."
                 f"   # interior point nearest the anchor (deixis wins)")

    ops = analysis["openings"]
    for k, op in enumerate(ops):
        name = "opening" if k == 0 else f"opening_{k + 1}"
        if op["broad"]:
            w = "open_side"
        elif op.get("kind") == "one_sided":
            w = f"width:~{fnum(op['width_m'])}m(one-sided flare)"
        else:
            w = f"width:~{fnum(op['width_m'])}m"
        lines.append(
            f"  {oid} {name:<9} {_fvec(op['pos'])} "
            f"{{dir:{bearing_to_compass(op['bearing'])}({op['bearing']:.0f}°), {w}, "
            f"height:~{fnum(op['height_m'])}m, throat:{fnum(op['throat'])}m, "
            f"span:{fnum(op['width_deg'])}°, bands:#{_band_label(op['bands'])}}}.")
    if ops:
        rim_parts = []
        beyond_parts = []
        for k, op in enumerate(ops):
            name = "opening" if k == 0 else f"opening_{k + 1}"
            if op["rim"]:
                rim_parts.append(f"{name}:[{', '.join(op['rim'])}]")
            if op["beyond"]:
                beyond_parts.append(
                    f"{name}:[{', '.join(f'{w}@{fnum(d)}m' for w, d in op['beyond'])}]")
        if rim_parts:
            lines.append(f"  {oid} rim       {{{'; '.join(rim_parts)}}}.")
        if beyond_parts:
            lines.append(f"  {oid} beyond    {{{'; '.join(beyond_parts)}}}.")
    ring = analysis.get("ring_actors") or []
    if ring:
        shown = ", ".join(ring[:12])
        more = f", +{len(ring) - 12} more" if len(ring) > 12 else ""
        lines.append(f"  {oid} composed_of {{{len(ring)} shell actors: {shown}{more}}}."
                     "   # rocks whose sight-blocking forms this cavity (topology)")
    ev = ", ".join(f"{k}:{v}" for k, v in evidence.items())
    if roof_who:
        ev += f", roof:{roof_who}@{fnum(cavity['roof_d'])}m"
    lines.append(f"  {oid} evidence  {{{ev}}}.")
    lines.append("  # throat = interior-point-to-mouth distance; width/height are")
    lines.append("  # angular estimates (~) at that distance; bands = which pitch")
    lines.append("  # rings escape (low/level/high)")
    if ops:
        cam, aim = fly_pose_for(ops[0])
        lines.append(f"  # fly_to({[round(v, 2) for v in cam]}, "
                     f"look_at={[round(v, 2) for v in aim]}) frames `opening` from "
                     f"outside; capture_view() then verifies by pixels")
    lines.append("}")
    return "\n".join(lines)


def cook_verdict_text(oid: str, origin_label: str, verdict: str,
                      best: Optional[Dict[str, Any]], best_pos: Optional[List[float]],
                      evidence: Dict[str, Any], hints: List[str]) -> str:
    """Degradation cook: no cave here - say what WAS measured and what to try."""
    lines = ["@gsql v0.1",
             f"# opening result: {origin_label} -> {oid}",
             f"opening(id={oid}, source=find_opening) {{", ""]
    if best is not None and best_pos is not None:
        roof_txt = (f"roof_over:{fnum(best['roof_d'])}m" if best.get("roof_d") is not None
                    else "roof_over:none")
        floor_txt = (f"floor_under:{fnum(best['floor_d'])}m" if best.get("floor_d") is not None
                     else "floor_under:none")
        lines.append(f"  {oid} best_point {_fvec(best_pos)} "
                     f"{{enclosure:{best['enclosure']:.0%}, {roof_txt}, {floor_txt}, "
                     f"escapes:{best['escapes']}/{COARSE_AZ}}}.")
    lines.append(f"  {oid} verdict \"{verdict}\".")
    ev = ", ".join(f"{k}:{v}" for k, v in evidence.items())
    lines.append(f"  {oid} evidence  {{{ev}}}.")
    for h in hints:
        lines.append(f"  # {h}")
    lines.append("}")
    return "\n".join(lines)


def cook_complex_text(oid: str, origin_label: str, cavity: Dict[str, Any],
                      cavity_pos: List[float], fused: List[Dict[str, Any]],
                      windows: List[Dict[str, Any]], skylights: List[Dict[str, Any]],
                      ring_actors: List[str], evidence: Dict[str, Any],
                      roof_who: str = "") -> str:
    """v2 cook: fused multi-station result - measured mouths (jamb segments,
    no ~ when refined), interior passages, climb-over windows, skylights."""
    lines = ["@gsql v0.1",
             f"# opening result: {origin_label} -> {oid}",
             f"opening(id={oid}, source=find_opening) {{", ""]
    roof_note = f", roof_over:{fnum(cavity['roof_d'])}m" if cavity.get("roof_d") is not None else ""
    clear_note = f", clearance:{fnum(cavity['clearance'])}m" if cavity.get("clearance") is not None else ""
    lines.append(f"  {oid} cavity_at {_fvec(cavity_pos)} "
                 f"{{enclosure:{cavity['enclosure']:.0%}{roof_note}{clear_note}}}."
                 f"   # interior point nearest the anchor (deixis wins)")

    mouths = [e for e in fused if e["kind"] == "mouth"]
    passages = [e for e in fused if e["kind"] == "passage"]
    jamb_rows: List[str] = []
    rim_rows: List[str] = []
    beyond_rows: List[str] = []

    for k, e in enumerate(mouths):
        m = e["rep"]
        name = "opening" if k == 0 else f"opening_{k + 1}"
        r = e.get("refined")
        if r:
            w_txt = f"width:{fnum(r['width'])}m"
            h_txt = f"height:~{fnum(r['height'])}m" if r.get("height") is not None else "height:?"
            pos = r["pos"]
            jamb_rows.append(f"{name}:[{r['jambs'][0]}, {r['jambs'][1]}]")
        else:
            if m["broad"]:
                w_txt = "open_side"
            elif m.get("kind") == "one_sided":
                w_txt = f"width:~{fnum(m['width_m'])}m(one-sided flare)"
            else:
                w_txt = f"width:~{fnum(m['width_m'])}m"
            h_txt = f"height:~{fnum(m['height_m'])}m"
            pos = m["pos"]
        obst = ""
        if r and r.get("obstacle"):
            obst = f", obstacle:{'/'.join(r['obstacle'])}"
        lines.append(
            f"  {oid} {name:<9} {_fvec(pos)} "
            f"{{dir:{bearing_to_compass(m['bearing'])}({m['bearing']:.0f}°), {w_txt}, "
            f"{h_txt}, throat:{fnum((r or m)['throat'])}m, span:{fnum(m['width_deg'])}°, "
            f"kind:{m['kind']}, seen_by:{e['seen_by']}{obst}}}.")
        if m.get("rim"):
            rim_rows.append(f"{name}:[{', '.join(m['rim'])}]")
        if m.get("beyond"):
            beyond_rows.append(
                f"{name}:[{', '.join(f'{w}@{fnum(d)}m' for w, d in m['beyond'])}]")

    for k, e in enumerate(passages):
        name = "passage" if k == 0 else f"passage_{k + 1}"
        a, b = e["a"]["rep"], e["b"]["rep"]
        r = e.get("refined")
        w_txt = (f"width:{fnum(r['width'])}m" if r
                 else f"width:~{fnum(min(x for x in (a['width_m'], b['width_m']) if x is not None))}m"
                 if (a.get("width_m") or b.get("width_m")) else "width:?")
        if r:
            jamb_rows.append(f"{name}:[{r['jambs'][0]}, {r['jambs'][1]}]")
        lines.append(
            f"  {oid} {name:<9} {_fvec(e['pos'])} "
            f"{{connects:{a['pos'][:2]}<->{b['pos'][:2]}, length:{fnum(e['length'])}m, "
            f"{w_txt}, dirs:{a['bearing']:.0f}°<->{b['bearing']:.0f}°, "
            f"seen_by:{e['seen_by']}}}.   # interior link, not an exterior mouth")

    for k, w in enumerate(windows):
        name = "window" if k == 0 else f"window_{k + 1}"
        wit = f", beyond:[{', '.join(w['beyond'])}]" if w.get("beyond") else ""
        st = f", st:{w['station']}" if "station" in w else ""
        lines.append(
            f"  {oid} {name:<9} {{az:{w['az0']:.0f}°..{w['az1']:.0f}°, "
            f"span:{fnum(w['span'])}°, bands:+{min(w['pitches']):.0f}..+{max(w['pitches']):.0f}°{wit}{st}}}."
            f"   # open above a low wall only - climbable/visual, no floor-level gap")

    for k, s in enumerate(skylights):
        name = "skylight" if k == 0 else f"skylight_{k + 1}"
        st = f", st:{s['station']}" if "station" in s else ""
        lines.append(
            f"  {oid} {name:<9} {{pitch:{s['pitch']:.0f}°, az:{s['az0']:.0f}°..{s['az1']:.0f}°, "
            f"span:{fnum(s['span'])}°{st}}}.   # dome rays reach open sky (or the "
            f"map edge - verify with capture_view from that station)")

    if jamb_rows:
        lines.append(f"  {oid} jambs     {{{'; '.join(jamb_rows)}}}."
                     "   # measured wall endpoints flanking each gap [x, y]m")
    if rim_rows:
        lines.append(f"  {oid} rim       {{{'; '.join(rim_rows)}}}.")
    if beyond_rows:
        lines.append(f"  {oid} beyond    {{{'; '.join(beyond_rows)}}}.")
    if ring_actors:
        shown = ", ".join(ring_actors[:12])
        more = f", +{len(ring_actors) - 12} more" if len(ring_actors) > 12 else ""
        lines.append(f"  {oid} composed_of {{{len(ring_actors)} shell actors: {shown}{more}}}."
                     "   # rocks whose sight-blocking forms this cavity (topology)")
    ev = ", ".join(f"{k}:{v}" for k, v in evidence.items())
    if roof_who:
        ev += f", roof:{roof_who}@{fnum(cavity['roof_d'])}m"
    lines.append(f"  {oid} evidence  {{{ev}}}.")
    lines.append("  # width without ~ = measured jamb-to-jamb closest approach;")
    lines.append("  # throat = station-to-mouth distance; passage = two mouths whose")
    lines.append("  # connecting segment is clear (one interior link, listed once)")
    if mouths:
        cam, aim = fly_pose_for(mouths[0]["rep"])
        lines.append(f"  # fly_to({[round(v, 2) for v in cam]}, "
                     f"look_at={[round(v, 2) for v in aim]}) frames `opening` from "
                     f"outside; capture_view() then verifies by pixels")
    lines.append("}")
    return "\n".join(lines)


# ------------------------------------------------------------- ground helper

def ground_fn_from_probe(data: Dict[str, Any]) -> Callable[[float, float], float]:
    """Local ground estimate: nearest terrain sample, else the 10th percentile
    of instance bottoms (a cave floor is usually paved with SOMETHING)."""
    zs: List[float] = []
    for g in data.get("groups") or []:
        for row in g.get("instances") or []:
            if len(row) >= 3:
                zs.append(float(row[2]))
    zs.sort()
    fallback = zs[max(0, int(len(zs) * 0.10) - 1)] if zs else 0.0

    t = data.get("terrain") or {}
    heights = t.get("heights") or []
    if not (t.get("present") and heights):
        return lambda x, y: fallback
    ox, oy = float(t["origin"][0]), float(t["origin"][1])
    cell = float(t.get("cell", 1.0)) or 1.0
    nrows, ncols = len(heights), len(heights[0]) if heights else 0

    def ground(x: float, y: float) -> float:
        c = int(round((x - ox) / cell))
        r = int(round((y - oy) / cell))
        if 0 <= r < nrows and 0 <= c < ncols:
            for rr, cc in ((r, c), (r, max(c - 1, 0)), (max(r - 1, 0), c),
                           (min(r + 1, nrows - 1), c), (r, min(c + 1, ncols - 1))):
                v = heights[rr][cc]
                if v is not None:
                    return float(v)
        return fallback

    return ground


# ---------------------------------------------------------------- registration

def register(mcp, server) -> None:
    """server: the mcp_server.server module (bridge access)."""

    @mcp.tool()
    def find_opening(anchor: Optional[List[float]] = None,
                     radius: float = 20.0,
                     max_openings: int = 3,
                     max_wall_dist: float = WALL_MAX_M,
                     stations: int = 5,
                     refine: bool = True) -> str:
        """neuromap: find and MEASURE the openings of an enclosed cavity (a cave
        stacked from rocks) near anchor=[x,y] (meters, world frame; default:
        editor
        camera). A cave is negative space - no asset IS the entrance - so this
        measures where sight-lines escape, from SEVERAL interior stations
        (deixis-anchored + spread, so L-shaped/multi-room complexes hide no
        mouth from a single viewpoint), fuses the per-station readings (two
        anti-parallel views whose connecting segment is clear = one interior
        PASSAGE between chambers, reported once - not two mouths), then
        re-shoots each mouth with a 0.25-degree fan to localize its jambs:
        width = measured closest wall-to-wall approach (exact, no ~), plus the
        jamb segment coordinates, mid-gap obstacles, sill/lintel height, rim
        actors and what lies beyond. Also reports climb-over WINDOWS (gaps
        open only at raised pitch bands over a low wall), SKYLIGHTS (dome rays
        reaching open sky), and composed_of - which rocks the cavity is built
        from. Degrades honestly: open field / roofless courtyard / sealed void
        / cracks-only, each with next steps.
        Needs the editor; wire calls ~= 2 + stations + refined mouths.
        radius 5-60m; max_openings caps reported mouths (widest first);
        max_wall_dist (default 18m) is the cave scale - only geometry nearer
        counts as an enclosing wall; stations (1-8, default 5) is the scan
        coverage - 1 restores the old single-point behavior; refine=False
        skips the jamb pass (faster, widths become ~ estimates again)."""
        try:
            oid = _next_id("open", "O")
            r = max(5.0, min(60.0, float(radius)))
            wall_max = max(4.0, min(60.0, float(max_wall_dist)))
            probe_q: Dict[str, Any] = {"radius": r, "max_instances": 4000,
                                       "include": ["instances", "terrain", "viewpoint"]}
            if anchor and len(anchor) >= 2:
                probe_q["anchor"] = [float(anchor[0]), float(anchor[1])]
                origin_label = (f"find_opening(anchor=[{fnum(anchor[0])}, "
                                f"{fnum(anchor[1])}], r={fnum(r)})")
            else:
                probe_q["from_camera"] = True
                origin_label = f"find_opening(from_camera, r={fnum(r)})"

            data = server._bridge.request(probe_q, oid, timeout=WIRE_TIMEOUT_S)
            if data.get("status") != "ok":
                return f"ERROR: {data.get('error', 'probe failed')}"

            if anchor and len(anchor) >= 2:
                ax, ay = float(anchor[0]), float(anchor[1])
            else:
                vp = (data.get("viewpoint") or {}).get("pos")
                if not vp:
                    return ("ERROR: no anchor given and the probe returned no "
                            "viewpoint - pass anchor=[x,y] explicitly.")
                ax, ay = float(vp[0]), float(vp[1])

            total = int(data.get("total_instances", 0))
            if total < 8:
                return cook_verdict_text(
                    oid, origin_label,
                    f"nothing to enclose here: only {total} instance(s) loaded "
                    f"within r={fnum(r)}m of [{fnum(ax)}, {fnum(ay)}] - no "
                    f"structure, no cave",
                    None, None, {"instances": total},
                    ["scan_density() finds where the loaded content is;",
                     "stream_tiles() loads World Composition tiles if the rocks "
                     "live in an unloaded tile"])

            ground_at = ground_fn_from_probe(data)
            pts = grid_points(ax, ay, r, ground_at)
            cdirs = coarse_dirs()
            batch = server._bridge.request(
                {"op": "rays", "origins": pts, "dirs": cdirs,
                 "max_dist": COARSE_MAX_DIST}, oid, timeout=WIRE_TIMEOUT_S)
            if batch.get("status") != "ok":
                err = str(batch.get("error", "batched rays failed"))
                if "need origin" in err:
                    err += (" - the editor's NeuroMap DLL predates the batched "
                            "rays contract; rebuild it "
                            "(scripts/build.ps1 at the repository root) and retry")
                return f"ERROR: {err}"
            rows = batch.get("results") or []
            if len(rows) != len(pts):
                return (f"ERROR: batched rays returned {len(rows)} rows for "
                        f"{len(pts)} origins - editor plugin DLL may predate "
                        f"the batch contract; rebuild NeuroMap (build.ps1).")

            scores = [score_point(row.get("dists") or [], wall_max) for row in rows]
            interior = [(s, p) for s, p in zip(scores, pts) if is_interior(s)]

            if not interior:
                best_i = max(range(len(scores)),
                             key=lambda i: (scores[i]["enclosure"],
                                            scores[i]["clearance"] or 0.0))
                b, bp = scores[best_i], pts[best_i]
                walled_enough = b["enclosure"] >= ENCLOSED_MIN
                if walled_enough and not b["roof"]:
                    verdict = (f"walled ({b['enclosure']:.0%}) but open sky above - "
                               f"a courtyard / rock ring / roofless ruin, not a cave")
                    hints = ["the walls are real: describe_region(anchor=[{}, {}], "
                             "radius={}) maps them".format(fnum(ax), fnum(ay), fnum(r)),
                             "capture_view(pose=...) from above shows the ring shape"]
                elif walled_enough and b["escapes"] == 0:
                    verdict = ("enclosed on every spoke - a sealed void (or the "
                               "probe point sits inside solid rock); no mouth "
                               "exists at this resolution")
                    hints = ["capture_view(xray=true, xray_target=[{}, {}, {}]) "
                             "sees through the shell".format(*[fnum(v) for v in bp]),
                             "a finer look: find_opening(anchor=[{}, {}], radius={}) "
                             "re-grids tighter".format(fnum(ax), fnum(ay), fnum(max(5.0, r / 2)))]
                else:
                    verdict = (f"no enclosed cavity within r={fnum(r)}m: the best "
                               f"point is only {b['enclosure']:.0%} walled "
                               f"(gate >={ENCLOSED_MIN:.0%}) - open ground or a "
                               f"loose rock field, not a cave")
                    hints = ["find_by_class('cliff') / scan_density() locate dense "
                             "rock clusters to re-anchor on",
                             "if the cave is elsewhere: find_opening(anchor=[x,y]) "
                             "with a better anchor"]
                return cook_verdict_text(
                    oid, origin_label, verdict, b, bp,
                    {"grid": f"{len(pts)}pt", "rays": batch.get("n", 0),
                     "interior": 0}, hints)

            st_list = pick_stations(interior, ax, ay,
                                    k=max(1, min(int(stations), STATION_MAX)))
            best_s, best_p = st_list[0]

            sdirs, layout = station_fan_dirs()
            n_fine = layout["fine"][1]
            cands: List[Dict[str, Any]] = []
            windows_all: List[Dict[str, Any]] = []
            sky_all: List[Dict[str, Any]] = []
            gates: List[float] = []
            rims: List[float] = []
            leaks_total = 0
            fans_rays = 0
            up0: Dict[str, Any] = {}
            ring0: List[str] = []
            for si, (sc, sp) in enumerate(st_list):
                fan = server._bridge.request(
                    {"op": "rays", "origin": sp, "dirs": sdirs,
                     "max_dist": FINE_MAX_DIST}, oid, timeout=WIRE_TIMEOUT_S)
                if fan.get("status") != "ok":
                    return f"ERROR: {fan.get('error', 'station fan failed')}"
                hits = fan.get("hits") or []
                if len(hits) != len(sdirs):
                    return (f"ERROR: station fan returned {len(hits)} rows for "
                            f"{len(sdirs)} dirs.")
                fans_rays += len(hits)
                fine = hits[:n_fine]
                rows_by_band = {p: fine[k * FINE_AZ:(k + 1) * FINE_AZ]
                                for k, p in enumerate(FINE_PITCHES)}
                analysis = analyze_openings(rows_by_band, sp, max_openings=8)
                gates.append(analysis["gate"])
                rims.append(analysis["rim_cap"])
                leaks_total += analysis["leaks"]
                for op in analysis["openings"]:
                    op["station"] = si
                    cands.append(op)
                if si == 0:
                    up0 = fine[len(FINE_PITCHES) * FINE_AZ]
                    ring0 = analysis["ring_actors"]
                s_hi, n_hi = layout["band_hi"]
                hi_rows = {10.0: rows_by_band[10.0], 20.0: rows_by_band[20.0],
                           WINDOW_PITCH_HI: hits[s_hi:s_hi + n_hi]}
                for w in high_gaps(hi_rows, analysis["openings"], analysis["gate"]):
                    w["station"] = si
                    windows_all.append(w)
                dome_rows = {}
                for p, n in DOME_SPEC:
                    s0, cnt = layout[f"dome{p:.0f}"]
                    dome_rows[p] = hits[s0:s0 + cnt]
                for s in dome_read(dome_rows):
                    s["station"] = si
                    sky_all.append(s)

            # a candidate whose throat point lies well outside the questioned
            # circle answers a question nobody asked (a marginal edge station
            # sighting scenery 30m away) - keep the answer anchored
            cands = [c for c in cands
                     if math.hypot(c["pos"][0] - ax, c["pos"][1] - ay) <= r * 1.2]
            entries = fuse_same_side(cands)
            pairs = passage_candidates(entries)
            clear: Dict[Tuple[int, int], bool] = {}
            if pairs:
                # one batched call: origins x dirs is a cartesian product, so
                # row k's dists[k] is exactly "from pair k's A along A->B" -
                # the diagonal carries every segment check (P^2 rays, P small)
                segs = []
                for (i, j) in pairs:
                    pa, pb = entries[i]["rep"]["pos"], entries[j]["rep"]["pos"]
                    d = [pb[0] - pa[0], pb[1] - pa[1], pb[2] - pa[2]]
                    L = math.sqrt(sum(v * v for v in d)) or 1.0
                    segs.append((pa, [v / L for v in d], L))
                bat = server._bridge.request(
                    {"op": "rays", "origins": [s[0] for s in segs],
                     "dirs": [s[1] for s in segs],
                     "max_dist": PASSAGE_POS_M + 2.0}, oid, timeout=WIRE_TIMEOUT_S)
                rows_c = (bat.get("results") or []) if bat.get("status") == "ok" else []
                for k, (i, j) in enumerate(pairs):
                    dk = (rows_c[k].get("dists") or [None] * len(segs))[k] \
                        if k < len(rows_c) else 0.0
                    clear[(i, j)] = dk is None or dk >= segs[k][2] - 0.5
            fused = fuse_passages(entries, pairs, clear)

            mouths = [e for e in fused if e["kind"] == "mouth"]
            passages_l = [e for e in fused if e["kind"] == "passage"]
            # walkable doorways first (a measured passage beats a scenic
            # flare - the 0.8m S door must never be pushed out by three big
            # one-sided flares), crawl-height gaps (a 0.5m slot under roots)
            # last, widest first within each tier
            def _mouth_tier(e):
                m = e["rep"]
                h = m.get("height_m")
                if h is not None and h < 1.2:
                    return 2                       # not person-passable
                return 0 if m["kind"] == "doorway" else 1
            mouths.sort(key=lambda e: (
                _mouth_tier(e),
                -(e["rep"]["width_m"] if e["rep"]["width_m"] is not None else 99.0)))
            mouths = mouths[:max(1, int(max_openings))]

            if not mouths and not passages_l and not windows_all and not sky_all:
                verdict = ("interior point found (enclosure "
                           f"{best_s['enclosure']:.0%}, roofed) but every escape "
                           f"run is under {fnum(MIN_SECTOR_DEG)}° - only cracks, "
                           "no walkable mouth")
                return cook_verdict_text(
                    oid, origin_label, verdict, best_s, best_p,
                    {"grid": f"{len(pts)}pt", "interior": len(interior),
                     "stations": len(st_list), "leaks": leaks_total,
                     "escape_gate": f"{min(gates)}-{max(gates)}m"},
                    ["capture_view(xray=true, xray_target=[{}, {}, {}]) shows the "
                     "inside anyway".format(*[fnum(v) for v in best_p])])

            refined_n = 0
            if refine:
                for e in (mouths + passages_l)[:8]:
                    reps = ([e["rep"]] if e["kind"] == "mouth"
                            else [e["a"]["rep"], e["b"]["rep"]])
                    best_r = None
                    for m in reps:
                        sp = st_list[m["station"]][1]
                        rdirs, n_az, azs, pitches = refine_dirs(m["bearing"],
                                                                m["width_deg"])
                        rr = server._bridge.request(
                            {"op": "rays", "origin": sp, "dirs": rdirs,
                             "max_dist": FINE_MAX_DIST}, oid, timeout=WIRE_TIMEOUT_S)
                        if rr.get("status") != "ok":
                            continue
                        rh = rr.get("hits") or []
                        if len(rh) != len(rdirs):
                            continue
                        fans_rays += len(rh)
                        r = read_refined(rh, n_az, azs, pitches, sp, m["bearing"],
                                         gates[m["station"]], rims[m["station"]])
                        # a passage's honest width is the NARROWEST measured end
                        if r and (best_r is None or r["width"] < best_r["width"]):
                            best_r = r
                    if best_r:
                        e["refined"] = best_r
                        refined_n += 1

            roof_who = (up0.get("short") or "") if up0.get("hit") else ""
            evidence = {
                "grid": f"{len(pts)}pt({len(interior)} interior)",
                "stations": f"{len(st_list)}@{[p for _, p in st_list]}",
                "rays": f"{batch.get('n', 0)}+{fans_rays}",
                "refined": refined_n,
                "escape_gate": (f"{min(gates)}m" if len(set(gates)) == 1
                                else f"{min(gates)}-{max(gates)}m"),
                "leaks": leaks_total,
            }
            return cook_complex_text(oid, origin_label, best_s, best_p,
                                     mouths + passages_l, windows_all[:4],
                                     sky_all[:4], ring0, evidence, roof_who)
        except (BridgeError, ValueError) as e:
            return f"ERROR: {e}"
