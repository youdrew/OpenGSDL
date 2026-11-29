"""GSDL v0.1 encoder: Snapshot -> cooked GSDL text (spec sections 3, 6, 9).

Layout follows the normative sample (spec section 9) line by line:
header (5 @lines) -> region block -> themed sub-blocks gated by LoD/channels:

    # -- inventory (L1) --        contains / count
    # -- geometry & role (L2) --  located_at / bound / role / salience / relations
    # -- viewpoint --             embodied `me` block (from_camera queries)
    # -- terrain (L3) --          height range / slope / aspect
    # -- comparisons (L4a) --     larger_than / similar_to
    # -- stats (L4a) --           density / footprint_share / ... cooked stats
    # -- instances (LoD3) --      de-aggregated pose lines
    # -- callable --              valid deep-dive entry points
    # -- summary (LoD0) --        one-line template sentence

Encoder policies that go beyond the letter of the spec (documented in
docs/GSDL-v0.1.md): estimated values always carry `~` and dict-valued
classified stats always carry a trailing `#` (both mirror the normative
sample exactly); asset paths are deferred to LoD3/expand to protect the
compression budget.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Set, Tuple

from . import stats as st
from .clustering import Organization, Subject, organize
from .model import Snapshot
from .precision import Q, Rank
from .relations import RelationSet, compute_relations, egocentric_relations
from .vocab import inherent_rank, yaw_to_bearing

LOD_LEVELS = ("LoD0", "LoD1", "LoD2", "LoD3")
ALL_CHANNELS = ("L1", "L2", "L3", "L4a", "L4b")

COMPRESSION_MIN_RATIO = 5.0     # spec section 2 hard rule
COMPRESSION_MIN_N = 400         # only enforceable for reasonably big scenes


# ------------------------------------------------------------- value format

def fnum(v: float) -> str:
    """1.60 -> '1.6', 0.00 -> '0.0', 0.75 -> '0.75', 12 -> '12.0'."""
    s = f"{float(v):.2f}"
    if s.endswith("0") and not s.endswith(".00"):
        s = s[:-1]
    elif s.endswith(".00"):
        s = s[:-1]  # keep one decimal: '0.0'
    return s


def fvec(xyz: Sequence[float]) -> str:
    return "[" + ", ".join(fnum(v) for v in xyz) + "]m"


def fdims(dims: Sequence[float]) -> str:
    return "[" + "×".join(fnum(v) for v in dims) + "]m"


def frange(a: float, b: float) -> str:
    return f"[{fnum(a)}..{fnum(b)}]m"


def fdict(d: Dict[str, object]) -> str:
    parts = []
    for k, v in d.items():
        if isinstance(v, float):
            parts.append(f"{k}:{v:.2f}".rstrip("0").rstrip("."))
        else:
            parts.append(f"{k}:{v}")
    return "{" + ", ".join(parts) + "}"


def mark_for(pred: str, q: Q) -> str:
    return q.mark(inherent_rank(pred))


def emit_value(pred: str, q: Q, text: str) -> str:
    """Attach the precision symbol: prefix for scalars/labels, trailing for
    dict composites (mirrors the normative sample)."""
    m = mark_for(pred, q)
    if isinstance(q.value, dict):
        # composite judgments always show their # (sample: footprint_share)
        return text + ("#" if q.rank == Rank.CLASSIFIED else m)
    if q.rank == Rank.ESTIMATED:
        m = "~"  # estimated always marked (sample: salience ~0.88)
    out = m + text
    if q.uncertainty is not None and q.rank == Rank.ESTIMATED:
        out += f"(±{fnum(q.uncertainty)})"
    return out


# ------------------------------------------------------------------- blocks

class _Block:
    """A themed block of aligned triple lines."""

    def __init__(self, label: Optional[str]):
        self.label = label
        self.rows: List[Tuple[str, str, str, str]] = []  # subj, pred, obj, comment

    def add(self, subj: str, pred: str, obj: str, comment: str = "") -> None:
        self.rows.append((subj, pred, obj, comment))

    def render(self, indent: str = "  ") -> List[str]:
        if not self.rows:
            return []
        out: List[str] = []
        if self.label:
            out.append(f"{indent}# -- {self.label} --")
        sw = min(max(len(r[0]) for r in self.rows), 14)
        pw = min(max(len(r[1]) for r in self.rows), 16)
        for subj, pred, obj, comment in self.rows:
            line = f"{indent}{subj:<{sw}} {pred:<{pw}} {obj}."
            if comment:
                line += f"   # {comment}"
            out.append(line)
        return out


@dataclass
class EncodeOptions:
    project: str = ""                       # default: map name
    enrichment: List[str] = field(default_factory=list)
    lang: str = "cn"                        # summary language (v0.1: cn)
    max_comparisons: int = 6
    include_callables: bool = True
    enforce_compression: bool = True


# ------------------------------------------------------------------ encoder

def encode(
    snapshot: Snapshot,
    level: str = "LoD2",
    channels: Optional[Sequence[str]] = None,
    org: Optional[Organization] = None,
    relset: Optional[RelationSet] = None,
    opts: Optional[EncodeOptions] = None,
) -> str:
    if level not in LOD_LEVELS:
        raise ValueError(f"level must be one of {LOD_LEVELS}, got {level!r}")
    opts = opts or EncodeOptions()

    chan: Set[str] = set(channels) if channels else set(ALL_CHANNELS)
    chan.add("L1")  # spec O6: L1 mandatory

    org = org or organize(snapshot)
    relset = relset or compute_relations(snapshot, org)

    text = _render(snapshot, level, chan, org, relset, opts)

    # compression valve (spec section 2): instances / tokens >= ~5.
    # An explicit LoD3 request is a drill-down opt-in (same contract as
    # expand(into=instances)) - never degraded, only annotated.
    if opts.enforce_compression and snapshot.total_instances >= COMPRESSION_MIN_N:
        ratio = snapshot.total_instances / max(_tokens(text), 1)
        if level == "LoD3":
            if ratio < COMPRESSION_MIN_RATIO:
                text = _render(snapshot, level, chan, org, relset, opts,
                               note=(f"explicit LoD3: per-instance data kept; "
                                     f"compression ratio ~{ratio:.1f} below the >=5 guideline"))
        else:
            lvl_idx = LOD_LEVELS.index(level)
            while lvl_idx > 1 and snapshot.total_instances / max(_tokens(text), 1) < COMPRESSION_MIN_RATIO:
                lvl_idx -= 1
                text = _render(snapshot, LOD_LEVELS[lvl_idx], chan, org, relset, opts,
                               note=f"lod degraded from {level}: compression ratio guard (>=5)")
    return text


def _tokens(text: str) -> int:
    return max(len(text) // 4, 1)


def _render(
    snapshot: Snapshot,
    level: str,
    chan: Set[str],
    org: Organization,
    relset: RelationSet,
    opts: EncodeOptions,
    note: str = "",
) -> str:
    lod = LOD_LEVELS.index(level)
    rid = snapshot.region_id
    lines: List[str] = []

    # ---- header (5 lines, spec 3.5) ----------------------------------------
    lines.append("@gsdl v0.1")
    lines.append(f"@project: {opts.project or snapshot.map_name or 'unknown'}")
    lines.append(f"@asset_classes: [{', '.join(snapshot.asset_classes) or 'none'}]")
    lines.append(f"@enrichment: [{', '.join(opts.enrichment)}]")
    lines.append("@frame: m")
    lines.append("")
    if note:
        lines.append(f"# {note}")

    # ---- region shell -------------------------------------------------------
    x0, y0, x1, y1 = snapshot.region.bbox
    z0, z1 = snapshot.effective_zrange
    bbox_txt = f"[{fnum(x0)}..{fnum(x1)}, {fnum(y0)}..{fnum(y1)}, {fnum(z0)}..{fnum(z1)}]m"
    extra = ""
    if snapshot.region.shape == "circle" and snapshot.region.anchor:
        ax, ay = snapshot.region.anchor
        extra = f", anchor=[{fnum(ax)}, {fnum(ay)}]m, r={fnum(snapshot.region.radius or 0)}m"
    lines.append(f"region(id={rid}, bbox={bbox_txt}{extra}) {{")

    # cap hit: say so up front, structurally (m3 acceptance report, defect #2).
    # `count` stays exact; per-instance attribute splits ride a sample.
    if snapshot.truncated:
        lines.append(f"  {rid} truncated {{arrays_sampled:~{snapshot.sample_fraction:.0%}}}."
                     f"  # counts exact; per-instance attrs (layer/size) sampled")

    blocks: List[_Block] = []

    # ---- inventory (L1) ------------------------------------------------------
    if lod >= 1 and "L1" in chan:
        b = _Block("inventory (L1)")
        for s in org.subjects:
            b.add(rid, "contains", s.name)
        cq = st.count(snapshot)
        b.add(rid, "count", str(cq.value))
        if snapshot.truncated:
            b.rows[-1] = b.rows[-1][:3] + (
                f"instance arrays sampled at {snapshot.sample_fraction:.0%}; counts stay true",)
        blocks.append(b)

    # ---- geometry & role (L2) ------------------------------------------------
    if lod >= 2 and "L2" in chan:
        b = _Block("geometry & role (L2)")
        for s in org.subjects:
            _emit_subject_geometry(b, s, org, relset)
        blocks.append(b)

    # ---- viewpoint (embodied) ------------------------------------------------
    if lod >= 1 and snapshot.viewpoint is not None:
        b = _Block("viewpoint")
        for r in egocentric_relations(snapshot, org):
            b.add(r.subj, r.pred, r.obj)
        blocks.append(b)

    # ---- terrain (L3) ---------------------------------------------------------
    if lod >= 2 and "L3" in chan and snapshot.terrain and snapshot.terrain.present:
        ts = st.slope_stats(snapshot.terrain)
        if ts:
            b = _Block("terrain (L3)")
            if "height_range" in ts:
                zmin, zmax = ts["height_range"].value
                b.add("terrain", "height", frange(zmin, zmax))
            b.add("terrain", "slope",
                  f"quantile(p50={fnum(ts['p50'].value)}°, p90={fnum(ts['p90'].value)}°)")
            if "facing" in ts:
                b.add("terrain", "facing", f"#{ts['facing'].value}", "downhill aspect")
            _emit_terrain_form(b, snapshot)
            blocks.append(b)

    # ---- comparisons (L4a) -----------------------------------------------------
    if lod >= 2 and "L4a" in chan:
        b = _Block("comparisons (L4a)")
        for subj, pred, obj in _comparisons(org, opts.max_comparisons):
            b.add(subj, pred, obj)
        blocks.append(b)

    # ---- stats (L4a) ------------------------------------------------------------
    if lod >= 1 and "L4a" in chan:
        blocks.append(_stats_block(snapshot, org, relset))

    # ---- de-aggregated instances (LoD3) -----------------------------------------
    if lod >= 3 and "L2" in chan:
        b = _Block("instances (LoD3)")
        for s in org.clusters:
            _emit_cluster_members(b, s)
        if b.rows:
            blocks.append(b)
        ab = _Block("assets (LoD3)")
        for g in snapshot.groups:
            name = _group_subject_name(g, org)
            if name:
                ab.add(name, "instance_of", f'"{g.asset}"')
        if ab.rows:
            blocks.append(ab)

    # ---- callable -----------------------------------------------------------------
    callable_lines = _callable_block(snapshot, org, relset) if (opts.include_callables and lod >= 2) else []

    # ---- summary (always) -----------------------------------------------------------
    summary_block = _Block("summary (LoD0)")
    summary_block.add(rid, "summary", f'"{_summary_sentence(snapshot, org, relset)}"')

    body: List[str] = []
    for blk in blocks:
        rendered = blk.render()
        if rendered:
            body.extend(rendered)
            body.append("")
    body.extend(callable_lines)
    if callable_lines:
        body.append("")
    body.extend(summary_block.render())

    lines.append("")
    lines.extend(body)
    lines.append("}")
    return "\n".join(lines) + "\n"


# ----------------------------------------------------------- geometry lines

def _emit_subject_geometry(b: _Block, s: Subject, org: Organization, relset: RelationSet) -> None:
    name = s.name
    if s.kind == "instance":
        inst = s.instance
        loc = fvec(s.located_at)
        big, small = max(inst.sx, inst.sy), min(inst.sx, inst.sy)
        asym = big > 0 and (big - small) / big >= 0.15
        if asym or s.role == "anchor":
            loc += f" @ yaw={fnum(yaw_to_bearing(inst.yaw))}°"
        b.add(name, "located_at", loc)
        b.add(name, "bound", fdims(s.bound_size))
    else:
        b.add(name, "is_a", "cluster", "dispersed field" if s.dispersed else "")
        cq = Q(s.count, s.count_rank)
        b.add(name, "count", emit_value("count", cq, str(cq.value)))
        b.add(name, "located_at", fvec(s.located_at))
        b.add(name, "bound", fdims(s.bound_size), "envelope")
    if s.role:
        b.add(name, "role", s.role)
    if s.salience.value >= 0.6:
        b.add(name, "salience", emit_value("salience", s.salience, f"{s.salience.value:.2f}"))
    for r in relset.of_subject(name):
        b.add(r.subj, r.pred, r.obj)


def _emit_cluster_members(b: _Block, s: Subject) -> None:
    ref_sx, ref_sy, ref_sz = (s.group.mesh_size if s.group else (0, 0, 0))
    for i, m in enumerate(s.members, start=1):
        pose = f"{fvec((m.x, m.y, m.z_bottom))} @ yaw={fnum(yaw_to_bearing(m.yaw))}°"
        b.add(f"{s.name}.{i}", "pose", pose)
        # per-instance bound only when scale drifts from the group mesh
        if ref_sx > 0 and abs(m.sx / ref_sx - 1.0) > 0.05:
            b.add(f"{s.name}.{i}", "bound", fdims((m.sx, m.sy, m.sz)))


def _group_subject_name(g, org: Organization) -> Optional[str]:
    for s in org.subjects:
        if s.group is g:
            return s.name.rsplit("_c", 1)[0] if s.kind == "cluster" else s.name
    return None


# ------------------------------------------------------------ terrain form

def fpolyline(pts) -> str:
    """[[x, y, z], ...]m - grid-sampled feature line (1 decimal = cell honesty)."""
    inner = ", ".join("[" + ", ".join(fnum(v) for v in p) + "]" for p in pts)
    return f"[{inner}]m"


def _emit_terrain_form(b: _Block, snapshot: Snapshot) -> None:
    """Ridge/valley lines + peaks/saddles (vision extension V0). Feature
    extraction over a measured height field is a classification -> everything
    lands `#` (one-way valve); coordinates stay grid samples."""
    from .terrainform import extract_form
    form = extract_form(snapshot.terrain)
    for line in form.lines:
        pred = "ridge_line" if line.kind == "ridge" else "valley_line"
        b.add("terrain", pred, fpolyline(line.points) + "#",
              f"{line.bearing[0]}↔{line.bearing[1]}, len≈{fnum(line.length)}m")
    for p in form.points:
        pred = "peak_at" if p.kind == "peak" else "saddle_at"
        b.add("terrain", pred, fvec((p.x, p.y, p.z)) + "#",
              f"prominence≈{fnum(p.prominence)}m")


# ------------------------------------------------------------- comparisons

def _comparisons(org: Organization, cap: int) -> List[Tuple[str, str, str]]:
    subs = [s for s in org.subjects if s.kind == "instance"]
    subs.sort(key=lambda s: s.salience.value, reverse=True)
    out: List[Tuple[str, str, str]] = []
    seen: Set[Tuple[str, str]] = set()

    def push(a: str, pred: str, bn: str) -> None:
        if len(out) < cap and (a, bn) not in seen:
            out.append((a, pred, bn))
            seen.add((a, bn))
            seen.add((bn, a))

    # anchors vs the things around them
    for a in org.anchors:
        for b in subs:
            if a is b:
                continue
            if b.volume > 0 and a.volume / b.volume >= 2.0:
                push(a.name, "larger_than", b.name)
    # similar pairs among the rest
    for i, a in enumerate(subs):
        for b in subs[i + 1:]:
            if a.volume <= 0 or b.volume <= 0 or a in org.anchors:
                continue
            r = a.volume / b.volume
            if 0.6 <= r <= 1.6:
                push(a.name, "similar_to", b.name)
    return out[:cap]


# ------------------------------------------------------------------- stats

def _stats_block(snapshot: Snapshot, org: Organization, relset: RelationSet) -> _Block:
    b = _Block("stats (L4a)")
    rid = snapshot.region_id
    area = snapshot.region.area_m2 or 1.0
    insts = snapshot.all_instances
    sampled = snapshot.truncated

    dq = st.density(snapshot.total_instances, area)
    b.add(rid, "density", emit_value("density", dq, f"{dq.value:.2f}"), "count/area, /m²")

    named = {s.name: s.members for s in org.subjects}
    fs = st.footprint_share(named, area)
    if fs.value:
        b.add(rid, "footprint_share", emit_value("footprint_share", fs, fdict(fs.value)))

    vl = st.vertical_layers(snapshot, relset.wall_attached)
    b.add(rid, "vertical_layers", emit_value("vertical_layers", vl, fdict(vl.value)))

    ye = st.yaw_entropy(insts, sampled)
    b.add(rid, "yaw_entropy", emit_value("yaw_entropy", ye, f"{ye.value:.2f}"))

    sd = st.size_dist(insts)
    b.add(rid, "size_dist", emit_value("size_dist", sd, fdict(sd.value)))

    if len(insts) >= 10:
        ev = st.evenness_clark_evans(insts, area)
        b.add(rid, "evenness", emit_value("evenness", ev, f"{ev.value:.2f}"),
              "clark-evans, <1 clustered")
        cl = st.clustering_hopkins(insts, snapshot.region.bbox)
        b.add(rid, "clustering", emit_value("clustering", cl, f"{cl.value:.2f}"),
              "hopkins, >0.5 clustered")
    return b


# ---------------------------------------------------------------- callables

def _callable_block(snapshot: Snapshot, org: Organization, relset: RelationSet) -> List[str]:
    rid = snapshot.region_id
    entries: List[str] = []
    target = org.clusters[0] if org.clusters else (org.subjects[0] if org.subjects else None)
    if target is not None:
        entries.append(f"expand(target={target.name}, into=instances)")
    named = [s for s in org.subjects if s.kind == "instance"]
    if len(named) >= 2:
        entries.append(f"compare(A={named[0].name}, B={named[1].name}, on=size)")
    if relset.relations:
        preds = [r.pred for r in relset.relations if r.pred in ("on", "near", "of")]
        if preds and (org.anchors or named):
            frm = (org.anchors or named)[0].name
            entries.append(f"relation_trace(from={frm}, via={preds[0]}, depth=2)")
    entries.append(f"breakdown(R={rid}, by=asset_class)")
    out = [f"  {rid} callable ["]
    out.extend(f"    {e}" for e in entries)
    out.append("  ]")
    return out


# ------------------------------------------------------------------ summary

def _summary_sentence(snapshot: Snapshot, org: Organization, relset: RelationSet) -> str:
    """Template summary (O12 initial version): anchor + inventory + density +
    layers + alignment, all derivable - no scene-type guessing."""
    parts: List[str] = []
    n = snapshot.total_instances
    k = len(snapshot.groups)

    if snapshot.terrain and snapshot.terrain.present:
        ts = st.slope_stats(snapshot.terrain)
        if ts:
            p50 = ts["p50"].value
            parts.append("陡坡地" if p50 >= 15 else ("坡地" if p50 >= 5 else "平缓地"))
    if org.anchors:
        parts.append("锚=" + ",".join(a.name for a in org.anchors))
    parts.append(f"{n}实例/{k}类")
    if snapshot.region.area_m2 > 0:
        parts.append(f"密度{st.density(n, snapshot.region.area_m2).value:.2g}/m²")

    vl = st.vertical_layers(snapshot, relset.wall_attached).value
    if len(vl) > 1:
        parts.append("+".join(vl.keys()))
    wall_n = sum(1 for r in relset.relations if r.pred == "attached_to")
    if wall_n:
        parts.append(f"墙挂{wall_n}")

    ye = st.yaw_entropy(snapshot.all_instances, snapshot.truncated).value
    parts.append("朝向齐" if ye < 0.25 else ("朝向散" if ye > 0.6 else "朝向中等"))
    return "; ".join(parts) + "."
