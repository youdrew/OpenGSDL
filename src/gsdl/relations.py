"""Spatial relation extraction (spec 4.1 relation predicates).

All relations are threshold judgments over measured geometry, so they carry
`classified` rank by the one-way valve - which matches their inherent rank
in vocab.py, so they emit bare (no symbol). `facing` is the exception:
inherently a measured angle, the 8-way label we emit is a bucket, so it is
explicitly marked `#`.

Emission policy is deliberately sparse: relations are for cognition, not an
exhaustive adjacency dump (compression >= 5 rule).
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from .clustering import Organization, Subject
from .model import Instance, Snapshot
from .precision import Rank
from .spatial import analyze_pair, select_supporters
from .vocab import bearing_to_compass, dir_to_bearing, yaw_to_bearing

# wall faces under compass N=+Y, E=+X (bbox = x0, y0, x1, y1)
#   wall.N -> y = y1 face, wall.S -> y = y0, wall.E -> x = x1, wall.W -> x = x0
WALL_ATTACH_DIST = 0.35     # m, side-to-face distance
WALL_MIN_ELEVATION = 0.3    # m above local ground to count as "attached", not "standing at"
OF_ANCHOR_REACH = 3.0       # x anchor max_dim
NEAR_GAP_FACTOR = 0.75      # x smaller subject max_dim
SURROUND_MIN_ARC = 240.0    # degrees of angular coverage
FACING_ASYMMETRY = 0.15     # footprint anisotropy needed before "facing" means anything


@dataclass
class Relation:
    subj: str                       # subject name
    pred: str
    obj: str                        # object name / implicit subject ("wall.W")
    modifiers: Dict[str, str] = field(default_factory=dict)
    rank: str = Rank.CLASSIFIED


@dataclass
class RelationSet:
    relations: List[Relation]
    wall_attached: List[Instance]   # feeds stats.vertical_layers
    by_subject: Dict[str, List[Relation]]

    def of_subject(self, name: str) -> List[Relation]:
        return self.by_subject.get(name, [])


def _fmt_dist(d: float) -> str:
    s = f"{d:.1f}" if d >= 0.95 else f"{d:.2f}"
    s = s.rstrip("0").rstrip(".") or "0"
    return s + "m"


def compute_relations(snapshot: Snapshot, org: Organization) -> RelationSet:
    rels: List[Relation] = []
    wall_attached: List[Instance] = []
    x0, y0, x1, y1 = snapshot.region.bbox

    individuals = org.individuals
    clusters = org.clusters
    on_pairs: set = set()
    of_pairs: set = set()

    # ---- on: sparse support graph -------------------------------------------
    # Support is contact evidence, not a size ordering.  Keeping the tightest
    # same-plane footprints preserves "monitor on riser, not also desk", while
    # retaining disjoint supports handles table/roof/bridge on several legs.
    for a in individuals:
        for supporter, evidence in select_supporters(a, individuals):
            rels.append(Relation(a.name, "on", supporter.name, modifiers={
                "gap": _fmt_dist(evidence.vertical_gap),
                "overlap": f"{evidence.smaller_coverage:.0%}",
            }))
            on_pairs.add((a.name, supporter.name))

    # ---- attached_to wall.X + height_at ------------------------------------
    for a in individuals:
        ia = a.instance
        ground = snapshot.ground_z(ia.x, ia.y)
        if ia.z_bottom - ground < WALL_MIN_ELEVATION:
            continue
        if any(r.subj == a.name and r.pred == "on" for r in rels):
            continue  # sitting on furniture, not floating on a wall
        face_dists = {
            "wall.N": y1 - (ia.y + ia.sy / 2),
            "wall.S": (ia.y - ia.sy / 2) - y0,
            "wall.E": x1 - (ia.x + ia.sx / 2),
            "wall.W": (ia.x - ia.sx / 2) - x0,
        }
        wall, d = min(face_dists.items(), key=lambda kv: abs(kv[1]))
        if abs(d) <= WALL_ATTACH_DIST:
            rels.append(Relation(a.name, "attached_to", wall))
            rels.append(Relation(
                a.name, "height_at", f"{ia.z_bottom - ground:.1f}m".replace("-0.0", "0.0"),
                rank=Rank.MEASURED,
            ))
            wall_attached.append(ia)

    # ---- of + offset: membership around an anchor ---------------------------
    targets = org.anchors or individuals[:1]
    if targets:
        for s in org.subjects:
            if s.role == "anchor" or s.dispersed:
                continue  # a scattered field has no meaningful anchor offset
            anchor = min(targets, key=lambda t: s.dist2d(t))
            if anchor is s:
                continue
            d = s.dist2d(anchor)
            reach = max(OF_ANCHOR_REACH * anchor.max_dim, 6.0)
            if d > reach or (s.name, anchor.name) in on_pairs:
                continue
            sx, sy = s.geo_center
            ax, ay = anchor.geo_center
            bearing = dir_to_bearing(sx - ax, sy - ay)
            rels.append(Relation(s.name, "of", anchor.name))
            rels.append(Relation(
                s.name, "offset",
                f"(dir={bearing_to_compass(bearing)}, d={_fmt_dist(d)})",
                rank=Rank.MEASURED,
            ))
            of_pairs.add((s.name, anchor.name))

    # ---- surrounds: cluster wraps an anchor ---------------------------------
    for c in clusters:
        if len(c.members) < 3:
            continue
        for anchor in org.anchors:
            ax, ay = anchor.geo_center
            dists = [math.hypot(m.x - ax, m.y - ay) for m in c.members]
            if _median(dists) > 6.0 * anchor.max_dim:
                continue
            arcs = sorted(math.degrees(math.atan2(m.y - ay, m.x - ax)) % 360.0 for m in c.members)
            gaps = [arcs[i + 1] - arcs[i] for i in range(len(arcs) - 1)]
            gaps.append(360.0 - arcs[-1] + arcs[0])
            if 360.0 - max(gaps) >= SURROUND_MIN_ARC:
                rels.append(Relation(c.name, "surrounds", anchor.name))
                break

    # ---- near: one sparse edge per subject, but using true 3D AABB gap ------
    # Full neighbourhood sets stay on-demand via spatial.neighbor_profiles;
    # default descriptions keep the cognition/compression policy unchanged.
    linked = {(r.subj, r.obj) for r in rels} | {(r.obj, r.subj) for r in rels}
    for a in individuals:
        best_name: Optional[str] = None
        best_gap = float("inf")
        for b in individuals:
            if a is b or (a.name, b.name) in linked:
                continue
            gap = analyze_pair(a, b).surface_gap_3d
            if gap < best_gap:
                best_gap, best_name = gap, b.name
        if best_name is not None:
            # Scale near by footprint, not height: a 30m thin pole should not
            # make everything within 22m "near".  Z still participates in the
            # AABB surface gap above, so stacked floors remain separated.
            aw, ad, _ = a.bound_size
            bw, bd, _ = org.by_name[best_name].bound_size
            near_limit = NEAR_GAP_FACTOR * min(max(aw, ad), max(bw, bd))
        else:
            near_limit = -1.0
        if best_name is not None and best_gap <= near_limit:
            if (best_name, a.name) not in {(r.subj, r.obj) for r in rels if r.pred == "near"}:
                rels.append(Relation(a.name, "near", best_name))
                linked.add((a.name, best_name))

    # ---- facing: individuals oriented relative to their anchor (`of`) -------
    # Anchors and asymmetric subjects already show `@ yaw=` on located_at;
    # facing labels are for functionally-oriented members (sample: the chair).
    # Wall-attached things face wherever the wall points them - skip those.
    of_subjects = {a for a, _ in of_pairs}
    walled = {r.subj for r in rels if r.pred == "attached_to"}
    for a in individuals:
        if a.name not in of_subjects or a.name in walled:
            continue
        rels.append(Relation(
            a.name, "facing",
            f"#{bearing_to_compass(yaw_to_bearing(a.instance.yaw))}",
            rank=Rank.CLASSIFIED,
        ))

    by_subject: Dict[str, List[Relation]] = {}
    for r in rels:
        by_subject.setdefault(r.subj, []).append(r)
    return RelationSet(relations=rels, wall_attached=wall_attached, by_subject=by_subject)


def egocentric_relations(snapshot: Snapshot, org: Organization, max_targets: int = 5) -> List[Relation]:
    """Viewpoint block for D-type (embodied) queries: where things sit
    relative to `me`. Uses offset with a from=me modifier (spec 3.3)."""
    vp = snapshot.viewpoint
    if vp is None:
        return []
    out: List[Relation] = [
        Relation("me", "located_at",
                 f"[{vp.pos[0]:.1f}, {vp.pos[1]:.1f}, {vp.pos[2]:.1f}]m",
                 rank=Rank.MEASURED),
        Relation("me", "facing",
                 f"#{bearing_to_compass(yaw_to_bearing(vp.yaw))}",
                 rank=Rank.CLASSIFIED),
    ]
    ranked = sorted(org.subjects, key=lambda s: s.salience.value, reverse=True)
    for s in ranked[:max_targets]:
        sx, sy = s.geo_center
        d = math.hypot(sx - vp.pos[0], sy - vp.pos[1])
        bearing = dir_to_bearing(sx - vp.pos[0], sy - vp.pos[1])
        out.append(Relation(
            s.name, "offset",
            f"(dir={bearing_to_compass(bearing)}, d={_fmt_dist(d)}, from=me)",
            rank=Rank.MEASURED,
        ))
    return out


def _median(vals: List[float]) -> float:
    vs = sorted(vals)
    if not vs:
        return 0.0
    mid = len(vs) // 2
    return vs[mid] if len(vs) % 2 else (vs[mid - 1] + vs[mid]) / 2.0
