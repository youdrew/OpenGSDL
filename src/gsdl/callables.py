"""Callable entry points (spec section 7): expand / compare / relation_trace /
breakdown.

Contract: synchronous, idempotent, precision-rank inheriting, and consistent
with the original description - guaranteed by running on the SAME cached
Snapshot/Organization the encoder used, never on a fresh probe. Each function
returns a small but *legal* GSDL document (header + region shell + block) so
the result parses with gsdl.parser and can be spliced by the consumer.

v0.1 keeps them flat: no nested calls (spec section 7).
"""

from __future__ import annotations

import math
from typing import Dict, List, Optional, Sequence, Tuple

from . import stats as st
from .clustering import Organization, Subject, _spatial_components
from .encoder import _Block, emit_value, fdict, fdims, fnum, fvec
from .model import Snapshot
from .precision import Q, Rank
from .relations import RelationSet
from .spatial import analyze_pair, support_evidence
from .vocab import yaw_to_bearing


class CallableError(ValueError):
    """Bad target/argument; message is safe to surface to the calling LLM."""


def _shell(snapshot: Snapshot, origin: str, body_lines: List[str]) -> str:
    x0, y0, x1, y1 = snapshot.region.bbox
    z0, z1 = snapshot.effective_zrange
    lines = [
        "@gsdl v0.1",
        f"# callable result: {origin}",
        f"region(id={snapshot.region_id}, bbox=[{fnum(x0)}..{fnum(x1)}, "
        f"{fnum(y0)}..{fnum(y1)}, {fnum(z0)}..{fnum(z1)}]m) {{",
        "",
    ]
    lines.extend(body_lines)
    lines.append("}")
    return "\n".join(lines) + "\n"


def _subject(org: Organization, name: str) -> Subject:
    s = org.by_name.get(name)
    if s is None:
        known = ", ".join(sorted(org.by_name)) or "(none)"
        raise CallableError(f"unknown subject {name!r}; known subjects: {known}")
    return s


def _sample_members(members: List, k: int, seed: int = 0) -> List:
    """Deterministic evenly-spaced pick of k items from `members` (a list of
    (index, member)); `seed` rotates the start offset so different seeds give
    different-but-reproducible representatives."""
    n = len(members)
    if k >= n:
        return members
    off = (seed % n) if seed else 0
    step = n / float(k)
    picks = sorted({int((i * step + off) % n) for i in range(k)})
    j = 0
    while len(picks) < k and j < n:  # top up if rounding collided
        if j not in picks:
            picks.append(j)
        j += 1
    return [members[p] for p in sorted(picks)[:k]]


# -------------------------------------------------------------------- expand

def expand(snapshot: Snapshot, org: Organization, target: str,
           into: str = "instances", sample: Optional[int] = None,
           seed: int = 0) -> str:
    """expand(target=<id>, into=instances|subclusters|stats).
    sample=N (instances only): emit N evenly-spaced representative members of a
    big cluster instead of every one - seeded, so it is reproducible and does
    not flood the context for a 500-instance clump."""
    origin = f"expand(target={target}, into={into})"

    if target == snapshot.region_id:
        subjects = org.clusters or org.subjects
    else:
        subjects = [_subject(org, target)]

    b = _Block(f"expand: {target} -> {into}")

    if into == "instances":
        for s in subjects:
            if s.kind == "instance":
                m = s.instance
                b.add(s.name, "pose",
                      f"{fvec((m.x, m.y, m.z_bottom))} @ yaw={fnum(yaw_to_bearing(m.yaw))}°")
                b.add(s.name, "bound", fdims((m.sx, m.sy, m.sz)))
            else:
                members = list(enumerate(s.members, start=1))
                if sample is not None and 0 < int(sample) < len(members):
                    members = _sample_members(members, int(sample), seed)
                    b.add(s.name, "sampled",
                          f"~{len(members)} of {len(s.members)}",
                          f"evenly-spaced representatives, seed={seed}")
                for i, m in members:
                    b.add(f"{s.name}.{i}", "pose",
                          f"{fvec((m.x, m.y, m.z_bottom))} @ yaw={fnum(yaw_to_bearing(m.yaw))}°")
        if subjects and subjects[0].group is not None:
            b.add(subjects[0].name if len(subjects) == 1 else snapshot.region_id,
                  "instance_of", f'"{subjects[0].group.asset}"')

    elif into == "subclusters":
        for s in subjects:
            if s.kind != "cluster" or len(s.members) < 2:
                raise CallableError(f"{s.name} is not a splittable cluster")
            dims = sorted(m.max_dim for m in s.members)
            link = max(1.0, 1.5 * dims[len(dims) // 2])
            for ci, comp in enumerate(_spatial_components(list(s.members), link), start=1):
                sub = f"{s.name}.s{ci}"
                cx = sum(m.x for m in comp) / len(comp)
                cy = sum(m.y for m in comp) / len(comp)
                # report the medoid member, not the centroid, so the point sits
                # on real geometry (consistent with Subject.located_at)
                med = min(comp, key=lambda m: (m.x - cx) ** 2 + (m.y - cy) ** 2)
                b.add(sub, "is_a", "cluster")
                b.add(sub, "of", s.name)
                b.add(sub, "count", str(len(comp)))
                b.add(sub, "located_at", fvec((med.x, med.y, med.z_bottom)))

    elif into == "stats":
        for s in subjects:
            insts = s.members
            area = snapshot.region.area_m2 or 1.0
            sampled = s.group.sampled if s.group else False
            dq = st.density(s.count, area)
            b.add(s.name, "count", emit_value("count", Q(s.count, s.count_rank), str(s.count)))
            b.add(s.name, "density", emit_value("density", dq, f"{dq.value:.2f}"), "vs region area")
            ye = st.yaw_entropy(insts, sampled)
            b.add(s.name, "yaw_entropy", emit_value("yaw_entropy", ye, f"{ye.value:.2f}"))
            sd = st.size_dist(insts)
            b.add(s.name, "size_dist", emit_value("size_dist", sd, fdict(sd.value)))
            fp = st.footprint(insts)
            b.add(s.name, "footprint", emit_value("footprint", fp, f"{fp.value:.1f}m²"))
    else:
        raise CallableError(f"into must be instances|subclusters|stats, got {into!r}")

    return _shell(snapshot, origin, b.render())


# ------------------------------------------------------------------- compare

_MEASURES = ("size", "count", "density", "salience", "yaw_entropy", "height")
_COMPARE_MODES = _MEASURES + ("spatial",)


def _measure(snapshot: Snapshot, org: Organization, name: str, on: str) -> Q:
    if name == snapshot.region_id:
        area = snapshot.region.area_m2 or 1.0
        insts = snapshot.all_instances
        if on == "density":
            return st.density(snapshot.total_instances, area)
        if on == "count":
            return st.count(snapshot)
        if on == "size":
            return Q(sum(i.volume for i in insts), Rank.MEASURED)
        if on == "yaw_entropy":
            return st.yaw_entropy(insts, snapshot.truncated)
        if on == "height":
            z0, z1 = snapshot.effective_zrange
            return Q(z1 - z0, Rank.MEASURED)
        raise CallableError(f"measure {on!r} not defined for regions")
    s = _subject(org, name)
    if on == "size":
        return Q(s.volume, Rank.MEASURED)
    if on == "count":
        return Q(s.count, s.count_rank)
    if on == "density":
        w, d, _ = s.bound_size
        return Q(s.count / max(w * d, 1e-6), s.count_rank)
    if on == "salience":
        return s.salience
    if on == "yaw_entropy":
        return st.yaw_entropy(s.members, s.group.sampled if s.group else False)
    if on == "height":
        return Q(s.bound_size[2], Rank.MEASURED)
    raise CallableError(f"on must be one of {_MEASURES}, got {on!r}")


_GT = {"size": "larger_than", "count": "larger_than", "height": "larger_than",
       "density": "denser_than", "salience": "larger_than", "yaw_entropy": "larger_than"}
_LT = {"size": "smaller_than", "count": "smaller_than", "height": "smaller_than",
       "density": "sparser_than", "salience": "smaller_than", "yaw_entropy": "smaller_than"}


def compare(snap_a: Snapshot, org_a: Organization, a: str,
            snap_b: Snapshot, org_b: Organization, b: str,
            on: str = "size") -> str:
    """compare(A=<id>, B=<id>, on=<measure|spatial>).

    Scalar measures compare subjects or regions across snapshots. ``spatial``
    profiles two subjects in the same world frame through the internal AABB
    kernel; it intentionally reuses this pair endpoint instead of adding an
    MCP tool per spatial predicate.
    """
    origin = f"compare(A={a}, B={b}, on={on})"
    if on == "spatial":
        if a == snap_a.region_id or b == snap_b.region_id:
            raise CallableError("spatial compare requires two subjects, not regions")
        if snap_a.map_name and snap_b.map_name and snap_a.map_name != snap_b.map_name:
            raise CallableError("spatial compare requires subjects in the same map/frame")
        sa, sb = _subject(org_a, a), _subject(org_b, b)
        pair = analyze_pair(sa, sb)
        blk = _Block(f"spatial: {a} relative to {b}")
        blk.add(a, "aabb_topology", f"{pair.topology} to={b}",
                f"RCC-8 proxy over {pair.proxy_note}; tol={fnum(pair.tolerance)}m")
        blk.add(a, "center_offset",
                f"(dir={pair.direction}, d2={fnum(pair.horizontal_distance)}m, "
                f"dz={fnum(pair.vertical_offset)}m, "
                f"d3={fnum(pair.center_distance_3d)}m, from={b})")
        blk.add(a, "surface_gap", f"{fnum(pair.surface_gap_3d)}m to={b}",
                "AABB surface distance; includes z")
        blk.add(a, "shape_profile", pair.shape_a, "AABB aspect only")
        blk.add(b, "shape_profile", pair.shape_b, "AABB aspect only")
        if pair.relative_orientation is not None:
            blk.add(a, "relative_orientation",
                    f"{pair.relative_orientation} to={b}", "yaw-only")
        ab = support_evidence(sa, sb)
        ba = support_evidence(sb, sa)
        if ab is not None:
            blk.add(a, "on", b,
                    f"gap={fnum(ab.vertical_gap)}m; overlap={ab.smaller_coverage:.0%}")
        if ba is not None:
            blk.add(b, "on", a,
                    f"gap={fnum(ba.vertical_gap)}m; overlap={ba.smaller_coverage:.0%}")
        return _shell(snap_a, origin, blk.render())
    if on not in _MEASURES:
        raise CallableError(f"on must be one of {_COMPARE_MODES}, got {on!r}")
    qa = _measure(snap_a, org_a, a, on)
    qb = _measure(snap_b, org_b, b, on)
    va, vb = float(qa.value), float(qb.value)

    blk = _Block(f"compare: {a} vs {b} on {on}")
    blk.add(a, on, emit_value(on if on != "size" else "footprint", qa, f"{va:.2f}"))
    blk.add(b, on, emit_value(on if on != "size" else "footprint", qb, f"{vb:.2f}"))

    # the verdict is a judgment over measured values -> classified (valve),
    # matching the inherent rank of the compare predicates
    if vb > 0 and 0.8 <= va / vb <= 1.25 or (va == vb):
        blk.add(a, "similar_to", b, f"on {on}")
    elif va > vb:
        pct = (va / vb - 1.0) * 100 if vb > 0 else math.inf
        blk.add(a, _GT[on], f"{b} by=+{pct:.0f}%" if math.isfinite(pct) else b)
    else:
        pct = (vb / va - 1.0) * 100 if va > 0 else math.inf
        blk.add(a, _LT[on], f"{b} by=-{pct:.0f}%" if math.isfinite(pct) else b)

    shell_snap = snap_a
    return _shell(shell_snap, origin, blk.render())


# ------------------------------------------------------------ relation_trace

def relation_trace(snapshot: Snapshot, org: Organization, relset: RelationSet,
                   from_: str, via: str = "any", depth: int = 2) -> str:
    """relation_trace(from=<id>, via=<predicate>, depth=N) - BFS over the
    relation edges the encoder derived (so the trace can never contradict
    the description)."""
    origin = f"relation_trace(from={from_}, via={via}, depth={depth})"
    _subject(org, from_)  # validate
    depth = max(1, min(int(depth), 6))

    edges: Dict[str, List[Tuple[str, str]]] = {}
    for r in relset.relations:
        if r.pred in ("offset", "height_at", "facing"):
            continue
        if via != "any" and r.pred != via:
            continue
        edges.setdefault(r.subj, []).append((r.pred, r.obj))
        edges.setdefault(r.obj, []).append((f"{r.pred}<-", r.subj))

    blk = _Block(f"relation_trace from {from_} via {via}")
    visited = {from_}
    frontier = [from_]
    for _ in range(depth):
        nxt: List[str] = []
        for node in frontier:
            for pred, other in edges.get(node, ()):  # deterministic insert order
                if other in visited:
                    continue
                visited.add(other)
                nxt.append(other)
                if pred.endswith("<-"):
                    blk.add(other, pred[:-2], node)
                else:
                    blk.add(node, pred, other)
        frontier = nxt
        if not frontier:
            break
    if not blk.rows:
        blk.add(from_, "near", "nothing", f"no {via} edges within depth {depth}")
    return _shell(snapshot, origin, blk.render())


# ---------------------------------------------------------------- breakdown

def breakdown(snapshot: Snapshot, org: Organization,
              by: str = "asset_class") -> str:
    """breakdown(R=<region>, by=size_class|asset_class|layer)"""
    origin = f"breakdown(R={snapshot.region_id}, by={by})"
    area = snapshot.region.area_m2 or 1.0
    blk = _Block(f"breakdown by {by}")

    if by == "asset_class":
        per: Dict[str, List] = {}
        for g in snapshot.groups:
            per.setdefault(g.cls, []).extend(g.instances)
        counts = {cls: sum(g.n_total for g in snapshot.groups if g.cls == cls)
                  for cls in per}
        for cls, insts in per.items():
            subj = cls.lower()
            blk.add(subj, "count", str(counts[cls]))
            dq = st.density(counts[cls], area)
            blk.add(subj, "density", emit_value("density", dq, f"{dq.value:.2f}"))
            sd = st.size_dist(insts)
            blk.add(subj, "size_dist", emit_value("size_dist", sd, fdict(sd.value)))
    elif by == "size_class":
        # per-instance aspect: when the probe truncated, these counts come
        # from the sampled arrays - honest ~ and NOT summable to region count
        sampled = snapshot.truncated
        mark = "~" if sampled else ""
        buckets: Dict[str, List] = {"S": [], "M": [], "L": []}
        for inst in snapshot.all_instances:
            buckets[st.size_class(inst).value].append(inst)
        for label, insts in buckets.items():
            if not insts:
                continue
            blk.add(f"size.{label}", "count", f"{mark}{len(insts)}")
            fp = st.footprint(insts)
            blk.add(f"size.{label}", "footprint",
                    emit_value("footprint", fp, f"{fp.value:.1f}m²"))
        if sampled:
            blk.add(snapshot.region_id, "sampled", f"~{snapshot.sample_fraction:.0%}",
                    "per-instance aspect; sums cover the sample, not the region count")
    elif by == "layer":
        sampled = snapshot.truncated
        mark = "~" if sampled else ""
        ground: Dict[str, int] = {"floor": 0, "elevated": 0}
        for inst in snapshot.all_instances:
            key = "floor" if inst.z_bottom - snapshot.ground_z(inst.x, inst.y) <= 0.5 else "elevated"
            ground[key] += 1
        for label, n in ground.items():
            if n:
                blk.add(f"layer.{label}", "count", f"{mark}{n}")
        if sampled:
            blk.add(snapshot.region_id, "sampled", f"~{snapshot.sample_fraction:.0%}",
                    "per-instance aspect; sums cover the sample, not the region count")
    else:
        raise CallableError(f"by must be size_class|asset_class|layer, got {by!r}")

    return _shell(snapshot, origin, blk.render())
