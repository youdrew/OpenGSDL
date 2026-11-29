"""Scene model: typed view over the probe response JSON (docs/probe_contract.md).

Everything is already in meters/degrees on the wire; this module only adds
structure, derived accessors, and terrain height lookup. No GSDL semantics.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple


@dataclass
class Instance:
    x: float
    y: float
    z_bottom: float
    yaw: float
    sx: float
    sy: float
    sz: float
    group: "Group" = field(repr=False, default=None)  # back-ref, set by Snapshot

    @property
    def z_top(self) -> float:
        return self.z_bottom + self.sz

    @property
    def max_dim(self) -> float:
        return max(self.sx, self.sy, self.sz)

    @property
    def footprint_area(self) -> float:
        return self.sx * self.sy

    @property
    def volume(self) -> float:
        return self.sx * self.sy * self.sz

    @property
    def xy(self) -> Tuple[float, float]:
        return (self.x, self.y)

    def dist2d(self, other: "Instance") -> float:
        return math.hypot(self.x - other.x, self.y - other.y)


@dataclass
class Group:
    asset: str
    short: str
    cls: str                       # StaticMesh | Foliage | ISM | Blueprint | SkeletalMesh
    mesh_size: Tuple[float, float, float]
    n_total: int                   # true count (pre-subsampling)
    instances: List[Instance] = field(default_factory=list)

    @property
    def sampled(self) -> bool:
        return len(self.instances) < self.n_total


@dataclass
class Terrain:
    present: bool
    origin: Tuple[float, float] = (0.0, 0.0)
    cell: float = 1.0
    ncols: int = 0
    nrows: int = 0
    heights: List[List[Optional[float]]] = field(default_factory=list)
    z_min: Optional[float] = None
    z_max: Optional[float] = None
    valid_fraction: float = 0.0

    def height_at(self, x: float, y: float) -> Optional[float]:
        """Nearest-cell height lookup; None outside grid or on invalid cells."""
        if not self.present or self.ncols == 0 or self.nrows == 0:
            return None
        c = int(round((x - self.origin[0]) / self.cell))
        r = int(round((y - self.origin[1]) / self.cell))
        if r < 0 or r >= self.nrows or c < 0 or c >= self.ncols:
            return None
        return self.heights[r][c]


@dataclass
class Viewpoint:
    pos: Tuple[float, float, float]
    yaw: float
    pitch: float


@dataclass
class RegionInfo:
    bbox: Tuple[float, float, float, float]      # x0, y0, x1, y1
    shape: str = "rect"                          # rect | circle
    anchor: Optional[Tuple[float, float]] = None
    radius: Optional[float] = None
    area_m2: float = 0.0
    zrange: Optional[Tuple[float, float]] = None

    @property
    def width(self) -> float:
        return self.bbox[2] - self.bbox[0]

    @property
    def depth(self) -> float:
        return self.bbox[3] - self.bbox[1]

    @property
    def center(self) -> Tuple[float, float]:
        return ((self.bbox[0] + self.bbox[2]) / 2.0, (self.bbox[1] + self.bbox[3]) / 2.0)


@dataclass
class Snapshot:
    """One probe result. Callables re-derive everything from here, which is
    what makes them idempotent and consistent with the original description."""

    region_id: str
    region: RegionInfo
    groups: List[Group]
    total_instances: int
    truncated: bool
    sample_fraction: float
    terrain: Terrain
    viewpoint: Optional[Viewpoint]
    map_name: str = ""
    compass: str = "N=+X,E=+Y,bearing=UE_yaw"
    probe_utc: str = ""
    z_observed: Optional[Tuple[float, float]] = None
    raw: Dict[str, Any] = field(default_factory=dict, repr=False)

    @property
    def all_instances(self) -> List[Instance]:
        out: List[Instance] = []
        for g in self.groups:
            out.extend(g.instances)
        return out

    @property
    def asset_classes(self) -> List[str]:
        seen: List[str] = []
        for g in self.groups:
            if g.cls not in seen:
                seen.append(g.cls)
        return seen

    def ground_z(self, x: float, y: float) -> float:
        """Best local ground estimate: terrain, else observed floor, else 0."""
        h = self.terrain.height_at(x, y) if self.terrain else None
        if h is not None:
            return h
        if self.z_observed is not None:
            return self.z_observed[0]
        return 0.0

    @property
    def effective_zrange(self) -> Tuple[float, float]:
        if self.region.zrange:
            return self.region.zrange
        zs: List[float] = []
        if self.z_observed:
            zs.extend(self.z_observed)
        if self.terrain and self.terrain.present and self.terrain.z_min is not None:
            zs.extend([self.terrain.z_min, self.terrain.z_max])
        if not zs:
            return (0.0, 0.0)
        return (min(zs), max(zs))


def _tup3(v: Sequence[float]) -> Tuple[float, float, float]:
    return (float(v[0]), float(v[1]), float(v[2]))


def from_probe_json(data: Any) -> Snapshot:
    """Parse an nm_response.json payload (dict or JSON text) into a Snapshot.

    Raises ValueError on error-status responses or malformed payloads.
    """
    if isinstance(data, (str, bytes)):
        data = json.loads(data)
    if not isinstance(data, dict):
        raise ValueError("probe payload must be a JSON object")
    if data.get("status") != "ok":
        raise ValueError(f"probe error: {data.get('error', 'unknown')}")

    r = data.get("region") or {}
    bbox = r.get("bbox") or [0, 0, 0, 0]
    region = RegionInfo(
        bbox=(float(bbox[0]), float(bbox[1]), float(bbox[2]), float(bbox[3])),
        shape=r.get("shape", "rect"),
        anchor=tuple(r["anchor"]) if r.get("anchor") else None,
        radius=r.get("radius"),
        area_m2=float(r.get("area_m2", 0.0)),
        zrange=tuple(r["zrange"]) if r.get("zrange") else None,
    )

    groups: List[Group] = []
    for gd in data.get("groups") or []:
        g = Group(
            asset=gd.get("asset", ""),
            short=gd.get("short", ""),
            cls=gd.get("class", "StaticMesh"),
            mesh_size=_tup3(gd.get("mesh_size", [0, 0, 0])),
            n_total=int(gd.get("n", 0)),
        )
        for row in gd.get("instances") or []:
            inst = Instance(
                x=float(row[0]), y=float(row[1]), z_bottom=float(row[2]),
                yaw=float(row[3]),
                sx=float(row[4]), sy=float(row[5]), sz=float(row[6]),
                group=g,
            )
            g.instances.append(inst)
        groups.append(g)

    td = data.get("terrain") or {}
    terrain = Terrain(present=bool(td.get("present", False)))
    if terrain.present:
        terrain.origin = tuple(td.get("origin", [0.0, 0.0]))
        terrain.cell = float(td.get("cell", 1.0))
        terrain.ncols = int(td.get("ncols", 0))
        terrain.nrows = int(td.get("nrows", 0))
        terrain.heights = [
            [None if h is None else float(h) for h in row]
            for row in td.get("heights") or []
        ]
        terrain.z_min = td.get("z_min")
        terrain.z_max = td.get("z_max")
        terrain.valid_fraction = float(td.get("valid_fraction", 0.0))

    vp = None
    vd = data.get("viewpoint")
    if vd:
        vp = Viewpoint(pos=_tup3(vd.get("pos", [0, 0, 0])),
                       yaw=float(vd.get("yaw", 0.0)),
                       pitch=float(vd.get("pitch", 0.0)))

    world = data.get("world") or {}
    zo = data.get("z_observed")

    return Snapshot(
        region_id=data.get("region_id", "R1"),
        region=region,
        groups=groups,
        total_instances=int(data.get("total_instances", sum(g.n_total for g in groups))),
        truncated=bool(data.get("truncated", False)),
        sample_fraction=float(data.get("sample_fraction", 1.0)),
        terrain=terrain,
        viewpoint=vp,
        map_name=world.get("map", ""),
        compass=world.get("compass", "N=+X,E=+Y,bearing=UE_yaw"),
        probe_utc=data.get("probe_utc", ""),
        z_observed=(float(zo[0]), float(zo[1])) if zo else None,
        raw=data,
    )
