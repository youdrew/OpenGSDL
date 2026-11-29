"""Spatial component clustering for live asset-class search.

Pure functions only: no bridge, server, or conversation state.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

CLUSTER_LINK_K = 3.0
CLUSTER_LINK_MIN_M = 6.0
CLUSTER_LINK_MAX_M = 40.0
CLUSTER_FETCH = 1200
CLUSTER_NN_SAMPLE = 300
CLUSTER_SHOW = 20
CLUSTER_SINGLE_SHOW = 30
CLUSTER_MANY = 60
CLUSTER_ACTORS_MAX = 12
CLUSTER_HINT_MIN_N = 8
CLUSTER_HINT_RATIO = 0.75

# ------------------------------------------------- R12-06 改动 1: 实例 -> 实体
# 全部纯函数（无桥、无会话状态），测试套件可以直接喂 hits 列表。
# 算法选型的理由写在这里，因为报告要能复述判据：
#   * 单链接（single-linkage）+ 并查集：一座码头是「一块板挨一块板」连成的链条，
#     不是一个球形团 —— 质心类算法（k-means / DBSCAN 的 core point）会把长条码头
#     切成两半，而单链接只问「有没有一串 <=link 的跳能走过去」，正好是「连成一片」。
#   * 连接距离由数据自己定：K × 最近邻中位距。板与板间距 ~2m -> link 6~8m；
#     码头之间隔几百米 -> 绝不并。均匀林地最近邻 50m -> link 被上限钳在 40m < 50m
#     -> 每棵树自成一组（该不并的时候真的不并）。这一条是「宁可不并，不可乱并」。
#   * 纯 Python（venv 里没有 numpy），所以用 XY 网格把邻域查询压到 O(n)。

def _pts_of(hits: List[Dict[str, Any]]) -> List[List[float]]:
    out: List[List[float]] = []
    for h in hits or []:
        at = h.get("at") or [0.0, 0.0, 0.0]
        try:
            out.append([float(at[0]), float(at[1]), float(at[2] if len(at) > 2 else 0.0)])
        except (TypeError, ValueError, IndexError):
            out.append([0.0, 0.0, 0.0])
    return out


def _d3(a: List[float], b: List[float]) -> float:
    dx, dy, dz = a[0] - b[0], a[1] - b[1], a[2] - b[2]
    return (dx * dx + dy * dy + dz * dz) ** 0.5


def median_nn_gap(pts: List[List[float]], sample: int = CLUSTER_NN_SAMPLE) -> float:
    """Median nearest-neighbour distance (m) over a sample of `pts`.

    Exact per sampled point (compared against ALL points), sampled only in WHICH
    points get measured - a median over 300 exact readings is a solid scale
    estimate and keeps the cost at O(sample x n) instead of O(n^2). Returns 0.0
    for fewer than 2 points. Pure."""
    n = len(pts)
    if n < 2:
        return 0.0
    step = max(1, n // max(1, int(sample)))
    gaps: List[float] = []
    for i in range(0, n, step):
        best = None
        pi = pts[i]
        for j in range(n):
            if j == i:
                continue
            d = _d3(pi, pts[j])
            if best is None or d < best:
                best = d
                if best == 0.0:
                    break
        if best is not None:
            gaps.append(best)
    if not gaps:
        return 0.0
    gaps.sort()
    mid = len(gaps) // 2
    return gaps[mid] if len(gaps) % 2 else 0.5 * (gaps[mid - 1] + gaps[mid])


def cluster_link_distance(pts: List[List[float]]) -> float:
    """The single-linkage join distance for this hit set, in metres.

    = CLUSTER_LINK_K x median nearest-neighbour gap, clamped to
    [CLUSTER_LINK_MIN_M, CLUSTER_LINK_MAX_M]. Deriving it from the data is what
    makes one threshold work for both a 2 m plank pitch and a 12 m building
    pitch; the clamp is what stops a sparse, evenly-spread asset (forest) from
    collapsing into one blob. Pure."""
    gap = median_nn_gap(pts)
    if gap <= 0.0:
        return CLUSTER_LINK_MIN_M
    return max(CLUSTER_LINK_MIN_M, min(CLUSTER_LINK_MAX_M, CLUSTER_LINK_K * gap))


def _union_find_groups(pts: List[List[float]], link: float) -> List[List[int]]:
    """Single-linkage groups (lists of point indices) at join distance `link`.

    XY grid of cell size `link`: any pair within 3D distance `link` also lies
    within XY distance `link`, so the 3x3 cell neighbourhood is a COMPLETE
    candidate set - the grid is an optimisation, not an approximation. Pure."""
    n = len(pts)
    parent = list(range(n))

    def find(a: int) -> int:
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    cell = max(link, 1e-6)
    grid: Dict[tuple, List[int]] = {}
    for i, p in enumerate(pts):
        grid.setdefault((int(p[0] // cell), int(p[1] // cell)), []).append(i)
    for (cx, cy), members in grid.items():
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                other = grid.get((cx + dx, cy + dy))
                if not other:
                    continue
                for i in members:
                    for j in other:
                        if j <= i:
                            continue
                        if _d3(pts[i], pts[j]) <= link:
                            union(i, j)
    buckets: Dict[int, List[int]] = {}
    for i in range(n):
        buckets.setdefault(find(i), []).append(i)
    return list(buckets.values())


def cluster_hits(hits: List[Dict[str, Any]],
                 link: Optional[float] = None) -> Dict[str, Any]:
    """Group find() hits into spatial ENTITIES.

    Returns {"link": m, "groups": [...], "instances": n, "actors": k} where each
    group carries n / actors / centroid `at` / `span` (bbox dims) / per-asset
    tally / member actor names / nearest distance. Groups are ordered largest
    first, ties by distance - "the big one first" is what a human means by
    "which dock". Pure; safe on an empty list."""
    pts = _pts_of(hits)
    n = len(pts)
    actors_all = {str(h.get("actor") or "") for h in (hits or []) if h.get("actor")}
    if n == 0:
        return {"link": CLUSTER_LINK_MIN_M, "groups": [], "instances": 0,
                "actors": 0}
    lk = float(link) if link is not None else cluster_link_distance(pts)
    out: List[Dict[str, Any]] = []
    for idxs in _union_find_groups(pts, lk):
        xs = [pts[i][0] for i in idxs]
        ys = [pts[i][1] for i in idxs]
        zs = [pts[i][2] for i in idxs]
        tally: Dict[str, int] = {}
        actors: List[str] = []
        seen_actor = set()
        dmin = None
        for i in idxs:
            h = hits[i]
            nm = str(h.get("name") or "?")
            tally[nm] = tally.get(nm, 0) + 1
            a = str(h.get("actor") or "")
            if a and a not in seen_actor:
                seen_actor.add(a)
                actors.append(a)
            try:
                d = float(h.get("dist", 0.0))
            except (TypeError, ValueError):
                d = 0.0
            if dmin is None or d < dmin:
                dmin = d
        out.append({
            "n": len(idxs),
            "actors": len(seen_actor),
            "actor_names": actors,
            "at": [sum(xs) / len(xs), sum(ys) / len(ys), sum(zs) / len(zs)],
            "span": [max(xs) - min(xs), max(ys) - min(ys), max(zs) - min(zs)],
            "assets": tally,
            "dist": dmin or 0.0,
        })
    out.sort(key=lambda g: (-g["n"], g["dist"]))
    return {"link": lk, "groups": out, "instances": n, "actors": len(actors_all)}


def component_shape(hits: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Does this hit set LOOK like parts of a few bigger things? Measured, not
    guessed: cluster the hits we actually have and report the collapse.

    None when the question does not arise (too few hits, or the rows really are
    that many separate objects). Pure - the caller owns the session budget."""
    n = len(hits or [])
    if n < CLUSTER_HINT_MIN_N:
        return None
    res = cluster_hits(hits)
    groups = len(res["groups"])
    if groups >= n * CLUSTER_HINT_RATIO:
        return None                     # 一行一个东西，本来就不该合并
    return {"instances": n, "groups": groups, "actors": res["actors"],
            "link": res["link"]}
