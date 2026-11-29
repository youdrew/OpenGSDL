"""Small shared 2D/3D geometry helpers (stdlib only).

Used by terrainform (ridge polyline simplification) and viewblocks
(camera projection / skyline resampling). No GSDL semantics here.
"""

from __future__ import annotations

import math
from typing import List, Sequence, Tuple

Pt = Tuple[float, ...]  # (x, y) or (x, y, z); simplification uses x/y only


def _seg_dist2(p: Pt, a: Pt, b: Pt) -> float:
    """Squared distance from p to segment ab, in the XY plane."""
    ax, ay = a[0], a[1]
    bx, by = b[0], b[1]
    px, py = p[0], p[1]
    dx, dy = bx - ax, by - ay
    L2 = dx * dx + dy * dy
    if L2 <= 1e-12:
        ex, ey = px - ax, py - ay
        return ex * ex + ey * ey
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / L2))
    ex, ey = px - (ax + t * dx), py - (ay + t * dy)
    return ex * ex + ey * ey


def douglas_peucker(points: Sequence[Pt], tolerance: float) -> List[Pt]:
    """Classic DP polyline simplification on XY; extra coordinates ride along."""
    n = len(points)
    if n <= 2:
        return list(points)
    tol2 = tolerance * tolerance
    keep = [False] * n
    keep[0] = keep[-1] = True
    stack = [(0, n - 1)]
    while stack:
        i0, i1 = stack.pop()
        if i1 <= i0 + 1:
            continue
        best_d, best_i = -1.0, -1
        for i in range(i0 + 1, i1):
            d = _seg_dist2(points[i], points[i0], points[i1])
            if d > best_d:
                best_d, best_i = d, i
        if best_d > tol2:
            keep[best_i] = True
            stack.append((i0, best_i))
            stack.append((best_i, i1))
    return [p for p, k in zip(points, keep) if k]


def polyline_length(points: Sequence[Pt]) -> float:
    total = 0.0
    for a, b in zip(points, points[1:]):
        total += math.hypot(b[0] - a[0], b[1] - a[1])
    return total


def resample_1d(xs: Sequence[float], ys: Sequence[float], n: int) -> List[float]:
    """Linear-resample a sampled function y(x) onto n evenly spaced x values
    spanning [xs[0], xs[-1]]. xs must be increasing."""
    if not xs or n <= 0:
        return []
    if len(xs) == 1:
        return [ys[0]] * n
    out: List[float] = []
    x0, x1 = xs[0], xs[-1]
    j = 0
    for i in range(n):
        x = x0 + (x1 - x0) * (i / (n - 1) if n > 1 else 0.0)
        while j + 1 < len(xs) - 1 and xs[j + 1] < x:
            j += 1
        a, b = xs[j], xs[j + 1]
        t = 0.0 if b <= a else (x - a) / (b - a)
        out.append(ys[j] * (1 - t) + ys[j + 1] * t)
    return out


def normalize_series(vals: Sequence[float]) -> List[float]:
    """Z-normalize; a flat series comes back as zeros."""
    if not vals:
        return []
    mean = sum(vals) / len(vals)
    var = sum((v - mean) ** 2 for v in vals) / len(vals)
    sd = math.sqrt(var)
    if sd < 1e-9:
        return [0.0] * len(vals)
    return [(v - mean) / sd for v in vals]
