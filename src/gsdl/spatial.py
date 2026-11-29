"""Pure spatial reasoning primitives over cached GSDL subjects.

This module is deliberately below both the encoder and the MCP surface.  It
turns the probe's world-space AABBs into reusable pair evidence; callers decide
whether to materialize a sparse relation, render an on-demand comparison, or
run an ad-hoc query.

Important truth boundary: ``sx/sy/sz`` describe world AABBs, not mesh solids.
The RCC-8 label returned here is therefore named an *AABB topology proxy*.  It
is useful for candidate generation and qualitative reasoning, but it must not
be presented as triangle/physics-body ground truth.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import List, Optional, Sequence, Tuple

from .clustering import Organization, Subject
from .vocab import bearing_to_compass, dir_to_bearing, yaw_to_bearing


TOPOLOGY_ABS_TOLERANCE = 0.01   # metres; absorbs float/quantisation noise
TOPOLOGY_REL_TOLERANCE = 0.01   # of the smaller non-zero AABB extent
TOPOLOGY_MAX_TOLERANCE = 0.10   # never turn a large gap into EC
SUPPORT_Z_TOLERANCE = 0.15      # metres; probe bounds are not contact manifolds
SUPPORT_MAX_Z_TOLERANCE = 0.50
SUPPORT_MAX_PENETRATION = 0.05  # contact may overlap slightly; coplanar solids may not
SUPPORT_MIN_OVERLAP = 0.25      # overlap / smaller footprint
SUPPORT_PLANE_TOLERANCE = 0.05
MAX_MATERIALIZED_SUPPORTERS = 8


@dataclass(frozen=True)
class Bounds3:
    """World-space AABB used by the spatial kernel."""

    x0: float
    y0: float
    z0: float
    x1: float
    y1: float
    z1: float

    @classmethod
    def from_subject(cls, subject: Subject) -> "Bounds3":
        if subject.kind == "instance":
            m = subject.instance
            return cls(m.x - m.sx / 2.0, m.y - m.sy / 2.0, m.z_bottom,
                       m.x + m.sx / 2.0, m.y + m.sy / 2.0, m.z_top)
        # A cluster's arithmetic centroid is not generally the midpoint of its
        # envelope (and may lie in empty space), so derive all six faces from
        # member bounds rather than recentering Subject.bound_size.
        return cls(
            min(m.x - m.sx / 2.0 for m in subject.members),
            min(m.y - m.sy / 2.0 for m in subject.members),
            min(m.z_bottom for m in subject.members),
            max(m.x + m.sx / 2.0 for m in subject.members),
            max(m.y + m.sy / 2.0 for m in subject.members),
            max(m.z_top for m in subject.members),
        )

    @property
    def center(self) -> Tuple[float, float, float]:
        return ((self.x0 + self.x1) / 2.0,
                (self.y0 + self.y1) / 2.0,
                (self.z0 + self.z1) / 2.0)

    @property
    def dims(self) -> Tuple[float, float, float]:
        return (max(0.0, self.x1 - self.x0),
                max(0.0, self.y1 - self.y0),
                max(0.0, self.z1 - self.z0))

    @property
    def footprint_area(self) -> float:
        sx, sy, _ = self.dims
        return sx * sy


@dataclass(frozen=True)
class SupportEvidence:
    """Why one subject can be read as vertically supported by another."""

    vertical_gap: float
    overlap_area: float
    smaller_coverage: float
    supported_coverage: float
    supporter_coverage: float


@dataclass(frozen=True)
class PairSpatial:
    """Directional pair profile.  Topology is always A relative to B."""

    a: str
    b: str
    topology: str                 # RCC-8 code over AABBs: DC/EC/PO/EQ/TPP/...
    tolerance: float
    direction: str                # A relative to B, compass-8
    horizontal_distance: float    # centre-to-centre XY
    vertical_offset: float        # centre(A).z - centre(B).z
    center_distance_3d: float
    surface_gap_3d: float         # exact AABB-to-AABB Euclidean gap
    relative_orientation: Optional[str]
    shape_a: str
    shape_b: str
    proxy_note: str


def _axis_gap(a0: float, a1: float, b0: float, b1: float) -> float:
    return max(b0 - a1, a0 - b1, 0.0)


def _axis_overlap(a0: float, a1: float, b0: float, b1: float) -> float:
    return max(0.0, min(a1, b1) - max(a0, b0))


def _topology_tolerance(a: Bounds3, b: Bounds3) -> float:
    extents = [v for v in a.dims + b.dims if v > 1e-9]
    scale = min(extents) if extents else 0.0
    return min(TOPOLOGY_MAX_TOLERANCE,
               max(TOPOLOGY_ABS_TOLERANCE, TOPOLOGY_REL_TOLERANCE * scale))


def _inside(a: Bounds3, b: Bounds3, tol: float) -> bool:
    return (a.x0 >= b.x0 - tol and a.x1 <= b.x1 + tol and
            a.y0 >= b.y0 - tol and a.y1 <= b.y1 + tol and
            a.z0 >= b.z0 - tol and a.z1 <= b.z1 + tol)


def _same_bounds(a: Bounds3, b: Bounds3, tol: float) -> bool:
    return all(abs(x - y) <= tol for x, y in zip(
        (a.x0, a.y0, a.z0, a.x1, a.y1, a.z1),
        (b.x0, b.y0, b.z0, b.x1, b.y1, b.z1),
    ))


def _touches_container_boundary(inner: Bounds3, outer: Bounds3, tol: float) -> bool:
    return any(abs(x - y) <= tol for x, y in zip(
        (inner.x0, inner.y0, inner.z0, inner.x1, inner.y1, inner.z1),
        (outer.x0, outer.y0, outer.z0, outer.x1, outer.y1, outer.z1),
    ))


def _aabb_topology(a: Bounds3, b: Bounds3, tol: float) -> str:
    """Return the RCC-8 code for two closed AABBs (A relative to B)."""
    if _same_bounds(a, b, tol):
        return "EQ"
    if _inside(a, b, tol):
        return "TPP" if _touches_container_boundary(a, b, tol) else "NTPP"
    if _inside(b, a, tol):
        return "TPPi" if _touches_container_boundary(b, a, tol) else "NTPPi"

    overlaps = (
        _axis_overlap(a.x0, a.x1, b.x0, b.x1),
        _axis_overlap(a.y0, a.y1, b.y0, b.y1),
        _axis_overlap(a.z0, a.z1, b.z0, b.z1),
    )
    if all(v > tol for v in overlaps):
        return "PO"

    gaps = (
        _axis_gap(a.x0, a.x1, b.x0, b.x1),
        _axis_gap(a.y0, a.y1, b.y0, b.y1),
        _axis_gap(a.z0, a.z1, b.z0, b.z1),
    )
    return "EC" if math.sqrt(sum(v * v for v in gaps)) <= tol else "DC"


def _angle_delta(a: float, b: float) -> float:
    return abs((a - b + 180.0) % 360.0 - 180.0)


def _relative_orientation(a: Subject, b: Subject) -> Optional[str]:
    if a.kind != "instance" or b.kind != "instance":
        return None
    ax, ay = a.geo_center
    bx, by = b.geo_center
    if math.hypot(bx - ax, by - ay) <= 1e-9:
        return "coincident"
    a_to_b = dir_to_bearing(bx - ax, by - ay)
    b_to_a = (a_to_b + 180.0) % 360.0
    ha = yaw_to_bearing(a.instance.yaw)
    hb = yaw_to_bearing(b.instance.yaw)
    a_faces = _angle_delta(ha, a_to_b) <= 45.0
    b_faces = _angle_delta(hb, b_to_a) <= 45.0
    if a_faces and b_faces:
        return "face_to_face"
    if a_faces:
        return "a_faces_b"
    if b_faces:
        return "b_faces_a"
    heading_delta = _angle_delta(ha, hb)
    if heading_delta <= 22.5:
        return "aligned"
    if heading_delta >= 157.5:
        return "opposed"
    return "oblique"


def shape_profile(subject: Subject) -> str:
    """Coarse AABB aspect class; never claims concavity or symmetry."""
    sx, sy, sz = subject.bound_size
    horizontal_min = max(min(sx, sy), 1e-9)
    horizontal_max = max(sx, sy)
    horizontal_ratio = horizontal_max / horizontal_min
    vertical_ratio = sz / max(horizontal_max, 1e-9)
    all_dims = [max(sx, 1e-9), max(sy, 1e-9), max(sz, 1e-9)]
    if horizontal_ratio >= 3.0:
        label = "elongated"
    elif vertical_ratio >= 2.0:
        label = "tall"
    elif vertical_ratio <= 0.25:
        label = "flat"
    elif max(all_dims) / min(all_dims) <= 1.25:
        label = "compact"
    else:
        label = "block"
    return f"envelope_{label}" if subject.kind == "cluster" else label


def analyze_pair(a: Subject, b: Subject) -> PairSpatial:
    """Build one complete pair profile without materializing graph edges."""
    if a is b or a.name == b.name:
        raise ValueError("spatial pair requires two distinct subjects")
    ba, bb = Bounds3.from_subject(a), Bounds3.from_subject(b)
    tol = _topology_tolerance(ba, bb)
    ac, bc = ba.center, bb.center
    dx, dy, dz = ac[0] - bc[0], ac[1] - bc[1], ac[2] - bc[2]
    horizontal = math.hypot(dx, dy)
    direction = (bearing_to_compass(dir_to_bearing(dx, dy))
                 if horizontal > 1e-9 else "coincident")
    gaps = (
        _axis_gap(ba.x0, ba.x1, bb.x0, bb.x1),
        _axis_gap(ba.y0, ba.y1, bb.y0, bb.y1),
        _axis_gap(ba.z0, ba.z1, bb.z0, bb.z1),
    )
    proxy = "world AABB"
    if a.kind == "cluster" or b.kind == "cluster":
        proxy += "; cluster envelope"
    return PairSpatial(
        a=a.name, b=b.name,
        topology=_aabb_topology(ba, bb, tol), tolerance=tol,
        direction=direction, horizontal_distance=horizontal,
        vertical_offset=dz,
        center_distance_3d=math.sqrt(dx * dx + dy * dy + dz * dz),
        surface_gap_3d=math.sqrt(sum(v * v for v in gaps)),
        relative_orientation=_relative_orientation(a, b),
        shape_a=shape_profile(a), shape_b=shape_profile(b),
        proxy_note=proxy,
    )


def support_evidence(supported: Subject, supporter: Subject) -> Optional[SupportEvidence]:
    """Return vertical-contact evidence, or None when the pair cannot support."""
    if supported is supporter or supported.name == supporter.name:
        return None
    if supported.kind != "instance" or supporter.kind != "instance":
        return None  # aggregate envelopes are not physical contact surfaces
    a, b = Bounds3.from_subject(supported), Bounds3.from_subject(supporter)
    z_tol = min(SUPPORT_MAX_Z_TOLERANCE,
                max(SUPPORT_Z_TOLERANCE, 0.02 * max(a.dims + b.dims)))
    signed_gap = a.z0 - b.z1
    if signed_gap < -SUPPORT_MAX_PENETRATION:
        return None
    vertical_gap = abs(signed_gap)
    if vertical_gap > z_tol:
        return None
    overlap = (_axis_overlap(a.x0, a.x1, b.x0, b.x1) *
               _axis_overlap(a.y0, a.y1, b.y0, b.y1))
    area_a, area_b = a.footprint_area, b.footprint_area
    if area_a <= 1e-9 or area_b <= 1e-9:
        return None
    smaller_coverage = overlap / min(area_a, area_b)
    if smaller_coverage < SUPPORT_MIN_OVERLAP:
        return None
    return SupportEvidence(
        vertical_gap=vertical_gap,
        overlap_area=overlap,
        smaller_coverage=smaller_coverage,
        supported_coverage=overlap / area_a,
        supporter_coverage=overlap / area_b,
    )


def _xy_contains(outer: Bounds3, inner: Bounds3, tol: float = 0.01) -> bool:
    return (outer.x0 <= inner.x0 + tol and outer.x1 >= inner.x1 - tol and
            outer.y0 <= inner.y0 + tol and outer.y1 >= inner.y1 - tol)


def select_supporters(supported: Subject, subjects: Sequence[Subject],
                      limit: int = MAX_MATERIALIZED_SUPPORTERS
                      ) -> List[Tuple[Subject, SupportEvidence]]:
    """Choose a sparse, non-redundant support set for ``supported``.

    The closest contact plane wins.  On that plane, a tighter support removes
    a broader footprint that merely encloses it (monitor on riser, not also on
    desk), while disjoint supports survive (table on four legs).
    """
    candidates: List[Tuple[Subject, SupportEvidence]] = []
    for other in subjects:
        evidence = support_evidence(supported, other)
        if evidence is not None:
            candidates.append((other, evidence))
    if not candidates:
        return []
    min_gap = min(e.vertical_gap for _, e in candidates)
    candidates = [(s, e) for s, e in candidates
                  if e.vertical_gap <= min_gap + SUPPORT_PLANE_TOLERANCE]
    candidates.sort(key=lambda item: (
        Bounds3.from_subject(item[0]).footprint_area,
        item[1].vertical_gap,
        item[0].name,
    ))

    selected: List[Tuple[Subject, SupportEvidence]] = []
    for candidate, evidence in candidates:
        cb = Bounds3.from_subject(candidate)
        if any(_xy_contains(cb, Bounds3.from_subject(tighter))
               for tighter, _ in selected):
            continue
        selected.append((candidate, evidence))
        if len(selected) >= max(1, int(limit)):
            break
    return selected


def neighbor_profiles(org: Organization, name: str,
                      max_gap: Optional[float] = None,
                      limit: int = 12) -> List[PairSpatial]:
    """On-demand 3D neighbourhood; intentionally not a stored dense graph."""
    origin = org.by_name.get(name)
    if origin is None:
        raise ValueError(f"unknown subject {name!r}")
    pairs = [analyze_pair(other, origin) for other in org.subjects
             if other is not origin and other.name != origin.name]
    pairs.sort(key=lambda p: (p.surface_gap_3d, p.center_distance_3d, p.a))
    if max_gap is not None:
        pairs = [p for p in pairs if p.surface_gap_3d <= float(max_gap)]
    return pairs[:max(0, int(limit))]
