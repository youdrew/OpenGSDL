"""Terrain morphology: ridge / valley lines, peaks and saddles from the probe
height grid (GSDL vision extension V0 - "form from above").

Pure stdlib on the existing 96x96-ish grid; no new probe work needed. The
extracted features are *classifications* of a measured height field, so every
emitted statement lands in the `#` rank (one-way valve) while the coordinates
inside come from grid samples (resolution = one cell, honestly coarse).

Pipeline:
    smooth (3x3 mean, hole-aware)  ->  cross-section prominence test
    ->  greedy 8-neighbour linking  ->  Douglas-Peucker simplification
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple

from .geom2d import douglas_peucker, polyline_length
from .model import Terrain

MIN_RELIEF = 1.5          # m: flatter grids get no form features at all
MIN_LINE_CELLS = 6        # candidates shorter than this never become a line
MAX_RIDGES = 3
MAX_VALLEYS = 2
MAX_PEAKS = 3
MAX_SADDLES = 2

# cross-section directions: (dr, dc) pairs; ridge direction is the perpendicular
_DIRS = ((0, 1), (1, 0), (1, 1), (1, -1))


@dataclass
class FormLine:
    kind: str                                  # "ridge" | "valley"
    points: List[Tuple[float, float, float]]   # world meters, simplified
    length: float                              # m, along the simplified line
    bearing: Tuple[str, str] = ("N", "S")      # endpoint-to-endpoint, both readings


@dataclass
class FormPoint:
    kind: str                                  # "peak" | "saddle"
    x: float
    y: float
    z: float
    prominence: float                          # m vs 8-neighbour ring


@dataclass
class TerrainForm:
    lines: List[FormLine] = field(default_factory=list)
    points: List[FormPoint] = field(default_factory=list)
    relief: float = 0.0

    @property
    def ridges(self) -> List[FormLine]:
        return [l for l in self.lines if l.kind == "ridge"]

    @property
    def valleys(self) -> List[FormLine]:
        return [l for l in self.lines if l.kind == "valley"]


# ------------------------------------------------------------------ smoothing

def _smooth(h: List[List[Optional[float]]], passes: int = 2) -> List[List[Optional[float]]]:
    rows, cols = len(h), len(h[0]) if h else 0
    cur = h
    for _ in range(passes):
        nxt: List[List[Optional[float]]] = [[None] * cols for _ in range(rows)]
        for r in range(rows):
            for c in range(cols):
                if cur[r][c] is None:
                    continue
                acc, n = 0.0, 0
                for dr in (-1, 0, 1):
                    for dc in (-1, 0, 1):
                        rr, cc = r + dr, c + dc
                        if 0 <= rr < rows and 0 <= cc < cols and cur[rr][cc] is not None:
                            acc += cur[rr][cc]
                            n += 1
                nxt[r][c] = acc / n
        cur = nxt
    return cur


# ------------------------------------------------------- candidates + linking

def _prominence(h, r, c, sign: float) -> Tuple[float, int]:
    """Best cross-section prominence at (r,c): how far above (ridge, sign=+1)
    or below (valley, sign=-1) the two opposite neighbours the cell sits.
    Returns (prominence_m, direction_index) - direction is the CROSS direction."""
    rows, cols = len(h), len(h[0])
    v = h[r][c]
    best, best_d = 0.0, -1
    for di, (dr, dc) in enumerate(_DIRS):
        r1, c1, r2, c2 = r + dr, c + dc, r - dr, c - dc
        if not (0 <= r1 < rows and 0 <= c1 < cols and 0 <= r2 < rows and 0 <= c2 < cols):
            continue
        a, b = h[r1][c1], h[r2][c2]
        if a is None or b is None:
            continue
        # sign=+1 (ridge): stand above both neighbours; sign=-1 (valley): below
        p = (v - max(a, b)) if sign > 0 else (min(a, b) - v)
        if p > best:
            best, best_d = p, di
    return best, best_d


def _link(cands: Dict[Tuple[int, int], float]) -> List[List[Tuple[int, int]]]:
    """Greedy path growth over candidate cells (8-neighbourhood), strongest
    seed first, extending both ways toward the strongest unvisited neighbour."""
    unused = dict(cands)
    lines: List[List[Tuple[int, int]]] = []
    order = sorted(unused, key=lambda k: -unused[k])

    def neighbours(cell: Tuple[int, int]) -> List[Tuple[int, int]]:
        r, c = cell
        out = []
        for dr in (-1, 0, 1):
            for dc in (-1, 0, 1):
                if dr == 0 and dc == 0:
                    continue
                k = (r + dr, c + dc)
                if k in unused:
                    out.append(k)
        return sorted(out, key=lambda k: -unused[k])

    for seed in order:
        if seed not in unused:
            continue
        path = [seed]
        del unused[seed]
        for _direction in (0, 1):                 # grow tail, then head
            while True:
                nb = neighbours(path[-1])
                if not nb:
                    break
                nxt = nb[0]
                path.append(nxt)
                del unused[nxt]
            path.reverse()
        if len(path) >= MIN_LINE_CELLS:
            lines.append(path)
    return lines


# ----------------------------------------------------------------- extraction

def extract_form(terrain: Terrain) -> TerrainForm:
    """Extract ridge/valley polylines + peak/saddle points from a Terrain grid.
    Returns an empty TerrainForm when the grid is absent, sparse, or flat."""
    out = TerrainForm()
    if not terrain or not terrain.present or terrain.nrows < 8 or terrain.ncols < 8:
        return out
    if terrain.valid_fraction < 0.5:
        return out

    h = _smooth(terrain.heights)
    vals = [v for row in h for v in row if v is not None]
    if not vals:
        return out
    relief = max(vals) - min(vals)
    out.relief = relief
    if relief < MIN_RELIEF:
        return out

    rows, cols = terrain.nrows, terrain.ncols
    prom_eps = max(0.15, relief * 0.02)

    def world(r: int, c: int) -> Tuple[float, float, float]:
        x = terrain.origin[0] + c * terrain.cell
        y = terrain.origin[1] + r * terrain.cell
        z = h[r][c] if h[r][c] is not None else 0.0
        return (round(x, 1), round(y, 1), round(z, 1))

    # -- lines ---------------------------------------------------------------
    for kind, sign, cap in (("ridge", +1.0, MAX_RIDGES), ("valley", -1.0, MAX_VALLEYS)):
        cands: Dict[Tuple[int, int], float] = {}
        for r in range(1, rows - 1):
            for c in range(1, cols - 1):
                if h[r][c] is None:
                    continue
                p, d = _prominence(h, r, c, sign)
                if d >= 0 and p >= prom_eps:
                    cands[(r, c)] = p
        paths = _link(cands)
        scored = []
        for path in paths:
            pts = [world(r, c) for r, c in path]
            simplified = douglas_peucker(pts, tolerance=1.5 * terrain.cell)
            length = polyline_length(simplified)
            if length < 4 * terrain.cell:
                continue
            strength = length * (sum(cands[p] for p in path) / len(path))
            scored.append((strength, simplified, length))
        scored.sort(key=lambda t: -t[0])
        for _s, pts, length in scored[:cap]:
            b = _bearing_pair(pts)
            out.lines.append(FormLine(kind=kind, points=list(pts), length=round(length, 1),
                                      bearing=b))

    # -- points ---------------------------------------------------------------
    peaks: List[FormPoint] = []
    saddles: List[FormPoint] = []
    for r in range(1, rows - 1):
        for c in range(1, cols - 1):
            v = h[r][c]
            if v is None:
                continue
            ring = []
            ok = True
            for dr, dc in ((-1, -1), (-1, 0), (-1, 1), (0, 1),
                           (1, 1), (1, 0), (1, -1), (0, -1)):
                n = h[r + dr][c + dc]
                if n is None:
                    ok = False
                    break
                ring.append(n)
            if not ok:
                continue
            if v - max(ring) >= prom_eps:
                x, y, z = world(r, c)
                peaks.append(FormPoint("peak", x, y, z, round(v - max(ring), 2)))
            else:
                # saddle: the ring's sign pattern vs the centre alternates
                # high/low at least 4 times (two ridges crossing two valleys)
                signs = [1 if n > v else -1 for n in ring]
                flips = sum(1 for a, b in zip(signs, signs[1:] + signs[:1]) if a != b)
                spread = max(ring) - min(ring)
                if flips >= 4 and spread >= 2 * prom_eps:
                    x, y, z = world(r, c)
                    saddles.append(FormPoint("saddle", x, y, z, round(spread, 2)))

    peaks.sort(key=lambda p: -p.prominence)
    saddles.sort(key=lambda p: -p.prominence)
    out.points.extend(_spaced(peaks, 4.0 * terrain.cell)[:MAX_PEAKS])
    out.points.extend(_spaced(saddles, 6.0 * terrain.cell)[:MAX_SADDLES])
    return out


def _spaced(points: List[FormPoint], min_gap: float) -> List[FormPoint]:
    """Keep strongest points, dropping any that crowd an already-kept one."""
    kept: List[FormPoint] = []
    for p in points:
        if all(math.hypot(p.x - q.x, p.y - q.y) >= min_gap for q in kept):
            kept.append(p)
    return kept


def _bearing_pair(pts: Sequence[Tuple[float, float, float]]) -> Tuple[str, str]:
    from .vocab import bearing_to_compass, dir_to_bearing
    if len(pts) < 2:
        return ("N", "S")
    dx = pts[-1][0] - pts[0][0]
    dy = pts[-1][1] - pts[0][1]
    b = dir_to_bearing(dx, dy)
    return (bearing_to_compass(b), bearing_to_compass((b + 180.0) % 360.0))
