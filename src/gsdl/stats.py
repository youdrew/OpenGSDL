"""Built-in stat functions (spec section 8), precision-rank aware.

Every function returns a precision.Q so rank propagation (5.2) and the
classification valve (5.4) happen at the source, not in the encoder.

Determinism: anything that subsamples uses random.Random(_SEED) so repeated
calls over the same snapshot emit identical GSDL (callables must be
idempotent, spec section 7).
"""

from __future__ import annotations

import math
import random
from typing import Dict, List, Optional, Sequence, Tuple

from .model import Instance, Snapshot, Terrain
from .precision import Q, Rank
from .vocab import bearing_to_compass, dir_to_bearing

_SEED = 20260705
_NN_SAMPLE_CAP = 1500      # cap for O(n)-ish neighbor stats
_HOPKINS_PROBES = 64

# Size classes (documented in docs/GSDL-v0.1.md): by max dimension.
SIZE_EDGES = (1.0, 3.0)    # S < 1 m <= M < 3 m <= L


# ---------------------------------------------------------------- primitives

def quantile(sorted_vals: Sequence[float], q: float) -> float:
    """Linear-interpolated quantile of an ascending list."""
    n = len(sorted_vals)
    if n == 0:
        return 0.0
    if n == 1:
        return float(sorted_vals[0])
    pos = q * (n - 1)
    lo = int(math.floor(pos))
    hi = min(lo + 1, n - 1)
    frac = pos - lo
    return float(sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac)


def _rank_for(sampled: bool) -> str:
    return Rank.ESTIMATED if sampled else Rank.MEASURED


# --------------------------------------------------------------- basic stats

def count(snapshot_or_n) -> Q:
    """Count is always measured: the probe reports true totals even when the
    instance arrays are subsampled (probe contract: group.n)."""
    n = snapshot_or_n.total_instances if isinstance(snapshot_or_n, Snapshot) else int(snapshot_or_n)
    return Q(n, Rank.MEASURED)


def density(n: int, area_m2: float) -> Q:
    if area_m2 <= 0:
        return Q(0.0, Rank.ESTIMATED)
    return Q(n / area_m2, Rank.MEASURED)


def yaw_entropy(instances: Sequence[Instance], sampled: bool = False, bins: int = 8) -> Q:
    """Normalized Shannon entropy of yaw over `bins` compass buckets.
    0.0 = perfectly aligned, 1.0 = uniformly scattered."""
    if len(instances) <= 1:
        return Q(0.0, _rank_for(sampled))
    counts = [0] * bins
    for inst in instances:
        idx = int(round((inst.yaw % 360.0) / (360.0 / bins))) % bins
        counts[idx] += 1
    total = float(len(instances))
    h = 0.0
    for c in counts:
        if c > 0:
            p = c / total
            h -= p * math.log(p)
    return Q(h / math.log(bins), _rank_for(sampled))


# ------------------------------------------------------- neighborhood stats

def _subsample(points: List[Tuple[float, float]], cap: int) -> Tuple[List[Tuple[float, float]], bool]:
    if len(points) <= cap:
        return points, False
    rng = random.Random(_SEED)
    return rng.sample(points, cap), True


def _nearest_neighbor_dists(points: List[Tuple[float, float]]) -> List[float]:
    """Grid-hashed nearest neighbor distances (average O(n) for even spreads)."""
    n = len(points)
    if n < 2:
        return []
    xs = [p[0] for p in points]
    ys = [p[1] for p in points]
    w = max(max(xs) - min(xs), 1e-6)
    h = max(max(ys) - min(ys), 1e-6)
    cell = max(math.sqrt((w * h) / n), 1e-6)
    grid: Dict[Tuple[int, int], List[int]] = {}
    for i, (x, y) in enumerate(points):
        key = (int(x // cell), int(y // cell))
        grid.setdefault(key, []).append(i)

    out: List[float] = []
    for i, (x, y) in enumerate(points):
        cx, cy = int(x // cell), int(y // cell)
        best = float("inf")
        ring = 1
        while True:
            for gx in range(cx - ring, cx + ring + 1):
                for gy in range(cy - ring, cy + ring + 1):
                    for j in grid.get((gx, gy), ()):
                        if j == i:
                            continue
                        d = math.hypot(points[j][0] - x, points[j][1] - y)
                        if d < best:
                            best = d
            # once a hit exists, one extra ring guarantees correctness
            if best < (ring - 1) * cell or ring > 64:
                break
            ring += 1
        if best < float("inf"):
            out.append(best)
    return out


def evenness_clark_evans(instances: Sequence[Instance], area_m2: float) -> Q:
    """Clark-Evans R: observed mean NN distance / expected under CSR.
    R < 1 clustered, R ~ 1 random, R -> 2.15 perfectly even."""
    pts = [(i.x, i.y) for i in instances]
    if len(pts) < 5 or area_m2 <= 0:
        return Q(1.0, Rank.ESTIMATED)
    pts, sampled = _subsample(pts, _NN_SAMPLE_CAP)
    nn = _nearest_neighbor_dists(pts)
    if not nn:
        return Q(1.0, Rank.ESTIMATED)
    observed = sum(nn) / len(nn)
    expected = 0.5 / math.sqrt(len(pts) / area_m2)
    return Q(observed / expected if expected > 0 else 1.0, _rank_for(sampled))


def clustering_hopkins(instances: Sequence[Instance], bbox: Tuple[float, float, float, float]) -> Q:
    """Hopkins statistic: > 0.5 clustered, ~ 0.5 random, < 0.5 regular.
    Uses seeded random probes, so the value is stable per snapshot."""
    pts = [(i.x, i.y) for i in instances]
    if len(pts) < 8:
        return Q(0.5, Rank.ESTIMATED)
    pts_s, sampled = _subsample(pts, _NN_SAMPLE_CAP)
    rng = random.Random(_SEED + 1)
    m = min(_HOPKINS_PROBES, max(8, len(pts_s) // 10))

    def nn_dist(x: float, y: float, exclude_idx: Optional[int] = None) -> float:
        best = float("inf")
        for j, (px, py) in enumerate(pts_s):
            if j == exclude_idx:
                continue
            d = (px - x) ** 2 + (py - y) ** 2
            if d < best:
                best = d
        return math.sqrt(best)

    x0, y0, x1, y1 = bbox
    u = 0.0  # random probe -> data NN
    w = 0.0  # data point -> data NN
    sample_idx = rng.sample(range(len(pts_s)), m)
    for k in range(m):
        rx, ry = rng.uniform(x0, x1), rng.uniform(y0, y1)
        u += nn_dist(rx, ry)
        i = sample_idx[k]
        w += nn_dist(pts_s[i][0], pts_s[i][1], exclude_idx=i)
    if u + w <= 0:
        return Q(0.5, Rank.ESTIMATED)
    # random probes make this an estimate by construction
    return Q(u / (u + w), Rank.ESTIMATED if sampled else Rank.MEASURED)


# ------------------------------------------------------------ classification

def size_class(inst: Instance) -> Q:
    """S/M/L bucket by max dimension - a classification (one-way valve)."""
    d = inst.max_dim
    label = "S" if d < SIZE_EDGES[0] else ("M" if d < SIZE_EDGES[1] else "L")
    return Q(label, Rank.CLASSIFIED)


def size_dist(instances: Sequence[Instance]) -> Q:
    dist = {"S": 0, "M": 0, "L": 0}
    for inst in instances:
        dist[size_class(inst).value] += 1
    return Q({k: v for k, v in dist.items() if v > 0} or {"S": 0}, Rank.CLASSIFIED)


def footprint(instances: Sequence[Instance]) -> Q:
    """Summed footprint area (m^2), measured."""
    return Q(sum(i.footprint_area for i in instances), Rank.MEASURED)


def footprint_share(named: Dict[str, Sequence[Instance]], area_m2: float, top_k: int = 3) -> Q:
    """Share of region area per named subject, top-k + others. The share
    bucketing is a judgment call -> classified (whole-value trailing #)."""
    if area_m2 <= 0:
        return Q({}, Rank.CLASSIFIED)
    shares = {
        name: sum(i.footprint_area for i in insts) / area_m2
        for name, insts in named.items()
    }
    ordered = sorted(shares.items(), key=lambda kv: kv[1], reverse=True)
    out: Dict[str, float] = {}
    others = 0.0
    for i, (name, s) in enumerate(ordered):
        if i < top_k and s >= 0.02:
            out[name] = round(s, 2)
        else:
            others += s
    if others > 0.005:
        out["others"] = round(others, 2)
    return Q(out, Rank.CLASSIFIED)


def vertical_layers(snapshot: Snapshot, wall_attached: Sequence[Instance] = ()) -> Q:
    """{floor, elevated, wall} occupancy counts - heuristic, classified.
    floor: bottom within 0.5 m of local ground; wall: attach relation says so;
    elevated: everything else (on furniture, stacked, flying)."""
    wall_set = set(map(id, wall_attached))
    layers = {"floor": 0, "elevated": 0, "wall": 0}
    for inst in snapshot.all_instances:
        if id(inst) in wall_set:
            layers["wall"] += 1
        elif inst.z_bottom - snapshot.ground_z(inst.x, inst.y) <= 0.5:
            layers["floor"] += 1
        else:
            layers["elevated"] += 1
    return Q({k: v for k, v in layers.items() if v > 0} or {"floor": 0}, Rank.CLASSIFIED)


# ------------------------------------------------------------------ salience

def salience_scores(snapshot: Snapshot) -> Dict[int, Q]:
    """Per-instance salience ~ visual area x rarity, normalized to [0, 1].
    Estimated by construction (spec 5.3). Keyed by id(instance)."""
    insts = snapshot.all_instances
    if not insts:
        return {}
    raw: Dict[int, float] = {}
    for inst in insts:
        # visual proxy: largest face of the object box
        face = max(inst.sx * inst.sy, inst.sx * inst.sz, inst.sy * inst.sz)
        rarity = 1.0 / math.sqrt(max(inst.group.n_total, 1)) if inst.group else 1.0
        raw[id(inst)] = face * rarity
    peak = max(raw.values()) or 1.0
    return {k: Q(v / peak, Rank.ESTIMATED) for k, v in raw.items()}


# ------------------------------------------------------------------- terrain

def slope_stats(terrain: Terrain) -> Optional[Dict[str, Q]]:
    """Slope quantiles (deg) + dominant downhill aspect from the height grid.
    Returns None when the grid is too small/absent."""
    if not terrain.present or terrain.nrows < 2 or terrain.ncols < 2:
        return None
    slopes: List[float] = []
    gx_sum = 0.0
    gy_sum = 0.0
    n_grad = 0
    h = terrain.heights
    cell = terrain.cell
    for r in range(terrain.nrows - 1):
        for c in range(terrain.ncols - 1):
            h00, h10, h01 = h[r][c], h[r][c + 1], h[r + 1][c]
            if h00 is None or h10 is None or h01 is None:
                continue
            gx = (h10 - h00) / cell   # +X (col) gradient
            gy = (h01 - h00) / cell   # +Y (row) gradient
            slopes.append(math.degrees(math.atan(math.hypot(gx, gy))))
            gx_sum += gx
            gy_sum += gy
            n_grad += 1
    if not slopes:
        return None
    slopes.sort()
    out: Dict[str, Q] = {
        "p50": Q(quantile(slopes, 0.50), Rank.MEASURED),
        "p90": Q(quantile(slopes, 0.90), Rank.MEASURED),
    }
    if terrain.z_min is not None and terrain.z_max is not None:
        out["height_range"] = Q((terrain.z_min, terrain.z_max), Rank.MEASURED)
    # dominant downhill direction: -mean gradient, as a compass label (bucketed
    # from measured values -> classified via the one-way valve)
    if n_grad > 0 and math.hypot(gx_sum, gy_sum) / n_grad > math.tan(math.radians(1.0)):
        bearing = dir_to_bearing(-gx_sum, -gy_sum)   # downhill, x=E y=N
        out["facing"] = Q(bearing_to_compass(bearing), Rank.CLASSIFIED)
    return out
