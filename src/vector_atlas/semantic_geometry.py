"""Portable point/shape distance, extracted from the original semantic service."""

from __future__ import annotations

import math

from typing import Sequence

from vector_atlas.semantic_layers import LayerError

def _point_in_poly(x: float, y: float, pts: Sequence[Sequence[float]]) -> bool:
    inside = False
    j = len(pts) - 1
    for i in range(len(pts)):
        xi, yi = pts[i]
        xj, yj = pts[j]
        if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / (yj - yi) + xi:
            inside = not inside
        j = i
    return inside

def _dist_to_poly(x: float, y: float, pts: Sequence[Sequence[float]],
                  closed: bool) -> float:
    """到点/折线/多边形边界的最小距离。单点没有线段，直接算点点距离。"""
    if len(pts) == 1:
        return ((pts[0][0] - x) ** 2 + (pts[0][1] - y) ** 2) ** 0.5
    best = float("inf")
    n = len(pts)
    last = n if closed else n - 1
    for i in range(last):
        x1, y1 = pts[i]
        x2, y2 = pts[(i + 1) % n]
        dx, dy = x2 - x1, y2 - y1
        L2 = dx * dx + dy * dy
        t = 0.0 if L2 == 0 else max(0.0, min(1.0,
                ((x - x1) * dx + (y - y1) * dy) / L2))
        px, py = x1 + t * dx, y1 + t * dy
        best = min(best, (px - x) ** 2 + (py - y) ** 2)
    return best ** 0.5

def geometry_distance(geometry, x, y, z, allow_holes):
    pts, kind = geometry["points"], geometry["type"]
    groups = [pts[i:i + 4] for i in range(0, len(pts), 4)] if kind == "sublevels" else [pts]
    distance = math.inf
    holes = geometry.get("holes", []) if allow_holes and kind == "polygon" else []
    for group in groups:
        if z is not None and not geometry.get("unbounded_z"):
            zr = geometry.get("z_range") or [min(p[2] for p in group), max(p[2] for p in group)]
            if z < zr[0] or z > zr[1]:
                continue
        xy = [p[:2] for p in group]
        try:
            if kind == "point":
                candidate = math.hypot(x - group[0][0], y - group[0][1])
            else:
                candidate = _dist_to_poly(x, y, xy, closed=kind in ("polygon", "sublevels"))
                if kind in ("polygon", "sublevels"):
                    in_outer = _point_in_poly(x, y, xy)
                    in_hole = False
                    for hole in holes:
                        hxy = [p[:2] for p in hole]
                        candidate = min(candidate, _dist_to_poly(x, y, hxy, closed=True))
                        in_hole = in_hole or _point_in_poly(x, y, hxy)
                    if in_outer and not in_hole:
                        candidate = 0
            distance = min(distance, candidate)
        except OverflowError:
            raise LayerError("Coordinates exceed the distance calculation range") from None
    return distance
