"""Subject organization: which instances speak for themselves (individuals /
anchors) and which get aggregated into clusters. This is the "selection +
aggregation" half of the three rank-reduction moves (requirements sec 5).

Deterministic: same snapshot -> same subject names -> callables stay
consistent with the original description.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from .model import Group, Instance, Snapshot
from .precision import Q, Rank
from .stats import salience_scores

INDIVIDUAL_LIMIT = 12       # region with <= this many instances: everyone is named
SALIENT_INDIVIDUAL = 0.75   # salience floor for extra individuals in big scenes
MAX_INDIVIDUALS = 6         # cap on salience-picked individuals in big scenes
ANCHOR_SALIENCE = 0.8       # spec (requirements sec 9): > 0.8 reads as anchor
MAX_ANCHORS = 3
MAX_CLUSTERS_PER_GROUP = 12  # beyond this, tail clumps merge into <base>_rest

_PREFIXES = ("sm_", "sk_", "bp_", "s_", "ism_", "hism_", "sms_")


def snake_name(raw: str) -> str:
    s = raw.strip()
    s = re.sub(r"[^0-9A-Za-z]+", "_", s)
    # split CamelCase before lowering
    s = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", s)
    s = s.lower().strip("_")
    s = re.sub(r"_+", "_", s)
    for p in _PREFIXES:
        if s.startswith(p):
            s = s[len(p):]
            break
    s = re.sub(r"_(\d+)$", r"\1", s)  # sm_desk_01 -> desk01 (keep digits, drop bar)
    return s or "obj"


@dataclass
class Subject:
    """A named GSDL subject: one instance, or an aggregated cluster."""

    name: str
    kind: str                    # "instance" | "cluster"
    group: Group
    members: List[Instance]
    salience: Q = field(default_factory=lambda: Q(0.0, Rank.ESTIMATED))
    role: Optional[str] = None   # "anchor" for high-salience individuals
    dispersed: bool = False      # scattered field, not a coherent clump

    # --- geometry accessors -------------------------------------------------
    @property
    def instance(self) -> Instance:
        return self.members[0]

    @property
    def centroid(self) -> Tuple[float, float]:
        xs = sum(m.x for m in self.members) / len(self.members)
        ys = sum(m.y for m in self.members) / len(self.members)
        return (xs, ys)

    @property
    def geo_center(self) -> Tuple[float, float]:
        """Aggregate centre for proximity / relations (the arithmetic centroid
        of a cluster). NOT a "go here" point - a dispersed cluster's centroid
        can fall in empty space between members; use `located_at` for that."""
        if self.kind == "instance":
            return (self.instance.x, self.instance.y)
        return self.centroid

    @property
    def representative(self) -> Instance:
        """The real member nearest the centroid. `located_at` reports THIS so a
        stated position always sits on an actual instance - the centroid of a
        far-apart cluster (e.g. a 2-member waterfall spanning 200m) lands
        between the members, and a probe/fly_to there would find nothing."""
        if self.kind == "instance" or len(self.members) == 1:
            return self.instance
        cx, cy = self.centroid
        return min(self.members, key=lambda m: (m.x - cx) ** 2 + (m.y - cy) ** 2)

    @property
    def z_bottom(self) -> float:
        return min(m.z_bottom for m in self.members)

    @property
    def z_top(self) -> float:
        return max(m.z_top for m in self.members)

    @property
    def located_at(self) -> Tuple[float, float, float]:
        """A point that actually sits on the subject: the instance itself, or a
        cluster's representative member (medoid). Pair with `bound` to see the
        cluster's spread. (Was the centroid, which could report empty space for
        a dispersed cluster - v2.2 waterfall bug: reported at had 0 instances.)"""
        m = self.representative
        return (m.x, m.y, m.z_bottom)

    @property
    def bound_size(self) -> Tuple[float, float, float]:
        """Object dims for an instance; envelope AABB dims for a cluster."""
        if self.kind == "instance":
            m = self.instance
            return (m.sx, m.sy, m.sz)
        x0 = min(m.x - m.sx / 2 for m in self.members)
        x1 = max(m.x + m.sx / 2 for m in self.members)
        y0 = min(m.y - m.sy / 2 for m in self.members)
        y1 = max(m.y + m.sy / 2 for m in self.members)
        return (x1 - x0, y1 - y0, self.z_top - self.z_bottom)

    @property
    def max_dim(self) -> float:
        return max(self.bound_size)

    @property
    def footprint_area(self) -> float:
        return sum(m.footprint_area for m in self.members)

    @property
    def volume(self) -> float:
        return sum(m.volume for m in self.members)

    @property
    def yaw(self) -> Optional[float]:
        return self.instance.yaw if self.kind == "instance" else None

    @property
    def count(self) -> int:
        # For clusters carved out of a sampled group, scale back to the true
        # population so `count` stays an honest (if estimated) figure.
        n = len(self.members)
        if self.group is not None and self.group.sampled and self.group.instances:
            n = int(round(n * self.group.n_total / len(self.group.instances)))
        return max(n, len(self.members))

    @property
    def count_rank(self) -> str:
        if self.kind == "instance":
            return Rank.MEASURED
        return Rank.ESTIMATED if (self.group is not None and self.group.sampled) else Rank.MEASURED

    def dist2d(self, other: "Subject") -> float:
        ax, ay = self.geo_center
        bx, by = other.geo_center
        return math.hypot(ax - bx, ay - by)


@dataclass
class Organization:
    subjects: List[Subject]
    by_name: Dict[str, Subject]
    anchors: List[Subject]
    salience_by_id: Dict[int, Q]

    @property
    def individuals(self) -> List[Subject]:
        return [s for s in self.subjects if s.kind == "instance"]

    @property
    def clusters(self) -> List[Subject]:
        return [s for s in self.subjects if s.kind == "cluster"]


# ------------------------------------------------------------------ grouping

def _spatial_components(instances: List[Instance], link_dist: float) -> List[List[Instance]]:
    """Single-linkage connected components on 2D positions via grid hashing."""
    n = len(instances)
    if n == 0:
        return []
    if n == 1:
        return [instances]

    cell = max(link_dist, 1e-3)
    grid: Dict[Tuple[int, int], List[int]] = {}
    for i, inst in enumerate(instances):
        key = (int(inst.x // cell), int(inst.y // cell))
        grid.setdefault(key, []).append(i)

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

    d2 = link_dist * link_dist
    for (gx, gy), idxs in grid.items():
        neighbors: List[int] = []
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                neighbors.extend(grid.get((gx + dx, gy + dy), ()))
        for i in idxs:
            xi, yi = instances[i].x, instances[i].y
            for j in neighbors:
                if j <= i:
                    continue
                dxv = instances[j].x - xi
                dyv = instances[j].y - yi
                if dxv * dxv + dyv * dyv <= d2:
                    union(i, j)

    comps: Dict[int, List[Instance]] = {}
    for i, inst in enumerate(instances):
        comps.setdefault(find(i), []).append(inst)
    # deterministic order: biggest first, then by centroid
    out = sorted(
        comps.values(),
        key=lambda ms: (-len(ms), min(m.x for m in ms), min(m.y for m in ms)),
    )
    return out


def _median(vals: List[float]) -> float:
    if not vals:
        return 0.0
    vs = sorted(vals)
    mid = len(vs) // 2
    return vs[mid] if len(vs) % 2 else (vs[mid - 1] + vs[mid]) / 2.0


# ------------------------------------------------------------------ organize

def organize(snapshot: Snapshot) -> Organization:
    sal = salience_scores(snapshot)
    all_insts = snapshot.all_instances

    individual_ids: set = set()
    if len(all_insts) <= INDIVIDUAL_LIMIT:
        individual_ids = set(map(id, all_insts))
    else:
        ranked = sorted(all_insts, key=lambda i: sal[id(i)].value, reverse=True)
        for inst in ranked[:MAX_INDIVIDUALS]:
            if sal[id(inst)].value >= SALIENT_INDIVIDUAL:
                individual_ids.add(id(inst))
        if not individual_ids and ranked:
            individual_ids.add(id(ranked[0]))  # always name at least one thing

    subjects: List[Subject] = []
    used_names: Dict[str, int] = {}

    def claim(base: str) -> str:
        used_names[base] = used_names.get(base, 0) + 1
        n = used_names[base]
        return base if n == 1 else f"{base}_{n}"

    for group in snapshot.groups:
        base = snake_name(group.short)
        indiv = [m for m in group.instances if id(m) in individual_ids]
        rest = [m for m in group.instances if id(m) not in individual_ids]

        # individuals, most salient first so `desk` beats `desk_2`
        for inst in sorted(indiv, key=lambda i: sal[id(i)].value, reverse=True):
            subjects.append(Subject(
                name=claim(base), kind="instance", group=group,
                members=[inst], salience=sal[id(inst)],
            ))

        if rest:
            # linkage on horizontal footprint only (a 6 m pine is not 6 m wide)
            link = max(2.0, 3.0 * _median([max(m.sx, m.sy) for m in rest]))
            comps = _spatial_components(rest, link)

            # anti-fragmentation: a heap of tiny components is a scattered
            # field, not N clusters - one subject, honest description
            tiny_floor = max(3, int(0.05 * len(rest)))
            kept: List[List[Instance]] = []
            tail: List[Instance] = []
            for comp in comps:
                if len(comp) >= tiny_floor and len(kept) < MAX_CLUSTERS_PER_GROUP:
                    kept.append(comp)
                else:
                    tail.extend(comp)
            if not kept and len(comps) == 1:
                kept, tail = comps, []

            def _mk(members: List[Instance], name: str, dispersed: bool) -> Subject:
                s_best = max((sal[id(m)].value for m in members), default=0.0)
                return Subject(
                    name=name, kind="cluster", group=group, members=members,
                    salience=Q(s_best, Rank.ESTIMATED), dispersed=dispersed,
                )

            for ci, comp in enumerate(kept, start=1):
                subjects.append(_mk(comp, claim(f"{base}_c{ci}"), False))
            if tail:
                # dispersed only when the tail really is fragments; overflow
                # clumps beyond the cap stay "rest" (coherent but unnamed)
                frag = not kept or len(tail) < tiny_floor * 2
                suffix = "scattered" if not kept else ("rest" if not frag else "scattered")
                subjects.append(_mk(tail, claim(f"{base}_{suffix}"), suffix == "scattered"))

    # anchors: top salience individuals over the threshold
    candidates = sorted(
        (s for s in subjects if s.kind == "instance"),
        key=lambda s: s.salience.value, reverse=True,
    )
    anchors: List[Subject] = []
    for s in candidates:
        if s.salience.value >= ANCHOR_SALIENCE and len(anchors) < MAX_ANCHORS:
            s.role = "anchor"
            anchors.append(s)

    return Organization(
        subjects=subjects,
        by_name={s.name: s for s in subjects},
        anchors=anchors,
        salience_by_id=sal,
    )
