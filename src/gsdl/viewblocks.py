"""View-space math + view-block GSDL text (vision extension V1/V2).

Pure stdlib: camera projection, pixel->direction rays, "who is in frame",
hit->subject mapping, and the text builders for view / pick / mask / skyline
blocks. Anything that needs Pillow (drawing, reference images) lives in
mcp_server/viewkit.py - this module stays testable inside the gsdl suite.

Camera model (UE editor viewport):
    yaw/pitch in UE degrees (wire convention: raw UE yaw), fov = HORIZONTAL.
    basis: F = forward, R = right (= yaw+90 in the XY plane), U = F x R.
GSDL text always converts yaw/azimuths to compass bearings (N=+Y, E=+X).
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Tuple

from .clustering import Organization, Subject, snake_name
from .encoder import _Block, emit_value, fdict, fnum, fvec
from .geom2d import douglas_peucker
from .precision import Q, Rank
from .vocab import bearing_to_compass, dir_to_bearing, yaw_to_bearing

Vec3 = Tuple[float, float, float]


# ------------------------------------------------------------------- camera

@dataclass
class Camera:
    pos: Vec3            # meters, world
    yaw: float           # UE degrees (raw wire convention)
    pitch: float         # degrees, + up
    fov_h: float         # horizontal fov, degrees
    width: int
    height: int

    @classmethod
    def from_wire(cls, cam: Dict) -> "Camera":
        p = cam.get("pos") or [0, 0, 0]
        return cls(pos=(float(p[0]), float(p[1]), float(p[2])),
                   yaw=float(cam.get("yaw", 0.0)),
                   pitch=float(cam.get("pitch", 0.0)),
                   fov_h=float(cam.get("fov_h", 90.0)),
                   width=int(cam.get("width", 1280)),
                   height=int(cam.get("height", 720)))

    @property
    def bearing(self) -> float:
        return yaw_to_bearing(self.yaw)

    def basis(self) -> Tuple[Vec3, Vec3, Vec3]:
        cy, sy = math.cos(math.radians(self.yaw)), math.sin(math.radians(self.yaw))
        cp, sp = math.cos(math.radians(self.pitch)), math.sin(math.radians(self.pitch))
        f = (cy * cp, sy * cp, sp)
        r = (-sy, cy, 0.0)
        u = (f[1] * r[2] - f[2] * r[1],
             f[2] * r[0] - f[0] * r[2],
             f[0] * r[1] - f[1] * r[0])  # F x R
        return f, r, u

    def _tans(self) -> Tuple[float, float]:
        th = math.tan(math.radians(self.fov_h) / 2.0)
        tv = th * (self.height / max(self.width, 1))
        return th, tv

    def world_to_screen(self, p: Sequence[float]) -> Optional[Tuple[float, float, float]]:
        """World point -> (px, py, forward_depth_m); None when behind camera."""
        f, r, u = self.basis()
        d = (p[0] - self.pos[0], p[1] - self.pos[1], p[2] - self.pos[2])
        xf = d[0] * f[0] + d[1] * f[1] + d[2] * f[2]
        if xf <= 0.05:
            return None
        yr = d[0] * r[0] + d[1] * r[1] + d[2] * r[2]
        zu = d[0] * u[0] + d[1] * u[1] + d[2] * u[2]
        th, tv = self._tans()
        px = (0.5 + 0.5 * (yr / (xf * th))) * self.width
        py = (0.5 - 0.5 * (zu / (xf * tv))) * self.height
        return (px, py, xf)

    def screen_to_dir(self, px: float, py: float) -> Vec3:
        """Pixel -> unit world direction (for wire `rays`)."""
        f, r, u = self.basis()
        th, tv = self._tans()
        nx = (px / max(self.width, 1) - 0.5) * 2.0 * th
        ny = (0.5 - py / max(self.height, 1)) * 2.0 * tv
        d = (f[0] + r[0] * nx + u[0] * ny,
             f[1] + r[1] * nx + u[1] * ny,
             f[2] + r[2] * nx + u[2] * ny)
        n = math.sqrt(d[0] * d[0] + d[1] * d[1] + d[2] * d[2]) or 1.0
        return (d[0] / n, d[1] / n, d[2] / n)


# --------------------------------------------------------- subjects in frame

@dataclass
class SeenSubject:
    name: str
    x0: float
    y0: float
    x1: float
    y1: float
    dist: float          # m, camera to subject reference point
    cov: float           # 0..1 fraction of the frame (clipped screen box)
    direction: str       # 8-way compass from the camera

    @property
    def cx(self) -> float:
        return (self.x0 + self.x1) / 2.0

    @property
    def cy(self) -> float:
        return (self.y0 + self.y1) / 2.0


def _subject_aabb(s: Subject) -> Tuple[Vec3, Vec3]:
    lx, ly, lz = s.located_at
    bx, by, bz = s.bound_size
    center = (lx, ly, lz + bz / 2.0)
    half = (bx / 2.0, by / 2.0, bz / 2.0)
    return center, half


def project_subject(cam: Camera, s: Subject) -> Optional[SeenSubject]:
    """Screen box of the subject's AABB; None when fully behind/off-frame."""
    center, half = _subject_aabb(s)
    xs: List[float] = []
    ys: List[float] = []
    any_in_front = False
    for i in range(8):
        corner = (center[0] + (half[0] if i & 1 else -half[0]),
                  center[1] + (half[1] if i & 2 else -half[1]),
                  center[2] + (half[2] if i & 4 else -half[2]))
        pr = cam.world_to_screen(corner)
        if pr is None:
            continue
        any_in_front = True
        xs.append(pr[0])
        ys.append(pr[1])
    if not any_in_front or not xs:
        return None
    x0, x1 = max(0.0, min(xs)), min(float(cam.width), max(xs))
    y0, y1 = max(0.0, min(ys)), min(float(cam.height), max(ys))
    if x1 - x0 <= 1.0 or y1 - y0 <= 1.0:
        return None
    dx = center[0] - cam.pos[0]
    dy = center[1] - cam.pos[1]
    dz = center[2] - cam.pos[2]
    dist = math.sqrt(dx * dx + dy * dy + dz * dz)
    cov = ((x1 - x0) * (y1 - y0)) / float(cam.width * cam.height)
    direction = bearing_to_compass(dir_to_bearing(dx, dy))
    return SeenSubject(s.name, x0, y0, x1, y1, dist, cov, direction)


def visible_subjects(cam: Camera, org: Organization,
                     limit: int = 14, min_cov: float = 0.0005) -> List[SeenSubject]:
    """Projected (NOT occlusion-tested) in-frame subjects, biggest first."""
    seen: List[SeenSubject] = []
    for s in org.subjects:
        pr = project_subject(cam, s)
        if pr is not None and pr.cov >= min_cov:
            seen.append(pr)
    seen.sort(key=lambda v: -v.cov)
    return seen[:limit]


_BASE_SUFFIX = re.compile(r"(_(c\d+|scattered|rest))?(_\d+)?$")


def base_name(subject_name: str) -> str:
    """Cluster suffixes off: shrub_haystack03_c1_2 -> shrub_haystack03."""
    return _BASE_SUFFIX.sub("", subject_name) or subject_name


# --------------------------------------------- selection -> subject matching

_ASSET_PREFIX = re.compile(r"^(sm|bp|sk|skm)_", re.IGNORECASE)
_TRAIL_NUM = re.compile(r"_\d+$")
_FOLD_RX = re.compile(r"[^a-z0-9]+")


def fold_asset_token(token: str) -> "set[str]":
    """Naming-convention-insensitive variants of an actor label / asset short:
    `SM_TreasureChest_A_01_14` folds to {smtreasurechesta0114,
    treasurechesta0114, smtreasurechesta01, treasurechesta01} while the GSDL
    display base `treasure_chest_a01` folds to {treasurechesta01} - a non-empty
    intersection = same asset. The trailing-number-stripped variant is only
    kept when it stays >= 6 chars (stripping `_01` off `SM_Rock_01` must not
    turn it into a match-anything `rock`)."""
    t = (token or "").strip()
    if not t:
        return set()
    out: "set[str]" = set()
    for i, cand in enumerate((t, _TRAIL_NUM.sub("", t))):
        if not cand:
            continue
        folded = _FOLD_RX.sub("", cand.lower())
        stripped = _FOLD_RX.sub("", _ASSET_PREFIX.sub("", cand).lower())
        for f in (folded, stripped):
            if f and (i == 0 or len(f) >= 6):
                out.add(f)
    return out


def match_selected_subjects(selected_tokens: Sequence[str],
                            subject_names: Sequence[str],
                            org: Optional[Organization]) -> List[str]:
    """Editor-selection tokens (actor labels + asset shorts, from the capture
    wire's `selected`) -> the in-frame subject names they refer to. Matches on
    the folded display base AND on the subject's group.short (the NB asset
    key), so `SM_TreasureChest_A_01_14` finds `treasure_chest_a01_c1`. Used to
    give the focused actor annotation priority; a miss returns [] (annotation
    falls back to importance order, never an error)."""
    sel: "set[str]" = set()
    for t in selected_tokens:
        sel |= fold_asset_token(str(t))
    if not sel:
        return []
    out: List[str] = []
    for name in subject_names:
        cands = fold_asset_token(name) | fold_asset_token(base_name(name))
        if org is not None:
            subj = org.by_name.get(name)
            if subj is not None and getattr(subj, "group", None) is not None:
                cands |= fold_asset_token(subj.group.short)
        if cands & sel:
            out.append(name)
    return out


def view_inventory(cam: Camera, org: Organization,
                   primary_limit: int = 14, min_cov: float = 0.00002,
                   secondary_limit: int = 24
                   ) -> Tuple[List[SeenSubject], List[SeenSubject], int]:
    """Everything in frame, split into (primary, secondary, dropped_count).

    primary   - top screen-coverage subjects (what visible_subjects returned)
    secondary - the REST of the in-frame subjects, guaranteeing at least one
                representative per base asset name before filling by coverage.
                This is the fix for "the pagoda is obviously in the picture
                but sees dropped it" (m3 acceptance report, defect #4): a
                distant landmark loses the coverage contest against near
                foliage, so the per-class guarantee carries it.
    dropped   - in-frame subjects that still did not fit secondary_limit.
    """
    seen: List[SeenSubject] = []
    for s in org.subjects:
        pr = project_subject(cam, s)
        if pr is not None and pr.cov >= min_cov:
            seen.append(pr)
    seen.sort(key=lambda v: -v.cov)

    primary = seen[:primary_limit]
    rest = seen[primary_limit:]
    covered = {base_name(v.name) for v in primary}

    reps: List[SeenSubject] = []
    fill: List[SeenSubject] = []
    for v in rest:
        b = base_name(v.name)
        if b not in covered:
            covered.add(b)
            reps.append(v)
        else:
            fill.append(v)
    secondary = reps[:secondary_limit]
    if len(secondary) < secondary_limit:
        secondary.extend(fill[:secondary_limit - len(secondary)])
    secondary.sort(key=lambda v: -v.cov)
    return primary, secondary, len(rest) - len(secondary)


# --------------------------------------------------------- hit-proxy mask join

def mask_assets_of(org: Organization) -> Dict[str, List[Subject]]:
    """Subjects keyed by their asset short name (case-folded) - the join table
    between hitmask rows (row.asset) and the region snapshot."""
    by_asset: Dict[str, List[Subject]] = {}
    for s in org.subjects:
        short = str(getattr(getattr(s, "group", None), "short", "") or "")
        if short:
            by_asset.setdefault(short.lower(), []).append(s)
    return by_asset


def mask_row_subject(row: Dict, by_asset: Dict[str, List[Subject]]
                     ) -> Optional[Subject]:
    """One hitmask row -> the snapshot subject it belongs to (None when the
    asset short is unknown to the region). Same-asset clusters are split by
    nearest member to row.pos (meters, XY).

    Ground rows never join: terrain is not an actor the region snapshot
    clusters, so it is handled by `ground_surfaces` instead of being silently
    dropped here (it used to be, which is why the biggest thing in frame was
    missing from every view block)."""
    if is_terrain_row(row):
        return None
    cands = by_asset.get(str(row.get("asset") or "").lower())
    if not cands:
        return None
    if len(cands) == 1:
        return cands[0]
    pos = row.get("pos") or (0.0, 0.0, 0.0)
    rx, ry = float(pos[0]), float(pos[1])
    return min(cands, key=lambda s: min(
        (m.x - rx) ** 2 + (m.y - ry) ** 2 for m in s.members))


# ------------------------------------------------------------------- ground
#
# Terrain is the one thing in frame that is NOT a subject: it has no actor
# identity to cluster, no bound, and no single location (one painted surface
# can be both under your feet and on the far ridge). The hit-proxy mask does
# resolve it per pixel -- the C++ reads the painted layer under each pixel and
# emits one row per (proxy, layer) -- so the honest report is a surface tally,
# not a fake subject with a distance.
#
# gsdl owns NO terrain vocabulary: the row's display name is written upstream
# by vector_atlas.terrain_query (which owns terrain_semantics.csv), and this
# module only keys on the STRUCTURAL marker it leaves behind. That keeps the
# layering intact - gsdl never imports vector_atlas.

TERRAIN_ROW_KEY = "terrain_code"
TERRAIN_ASSET_PREFIX = "terrain::"


def is_terrain_row(row: Dict) -> bool:
    """Is this hitmask row painted ground? Structural test only: either the
    translation upstream marked it, or the raw C++ token is still there
    (untranslated - no semantics table available, which must still show)."""
    if not isinstance(row, dict):
        return False
    if TERRAIN_ROW_KEY in row:
        return True
    return str(row.get("asset") or "").startswith(TERRAIN_ASSET_PREFIX)


@dataclass
class GroundSurface:
    name: str            # display word, verbatim from upstream (may be Chinese)
    px: int              # visible pixels, occlusion applied
    cov: float           # 0..1 share of the frame
    x0: float
    y0: float
    x1: float
    y1: float
    codes: List[str]     # raw layer code(s) merged into this surface
    cls: str = ""        # canonical English class, when upstream supplied one
    note: str = ""       # artist's own words, when upstream supplied any


def ground_surfaces(hitmask: Dict, min_cov: float = 0.0) -> List[GroundSurface]:
    """Painted-ground rows of the mask -> merged per-surface tally, biggest
    first.

    Rows are merged BY DISPLAY NAME, not by code: the capture pipeline keeps
    one row per layer code so its pixel accounting stays per-code, but a reader
    does not care that 草地 arrived as three different weight codes - they care
    how much grass is in frame. The raw codes are kept in `codes` so the merge
    is never a dead end."""
    rows = [r for r in (hitmask.get("actors") or []) if is_terrain_row(r)]
    total = float(hitmask.get("px_total") or 0)
    if not rows or total <= 0:
        return []
    acc: Dict[str, GroundSurface] = {}
    for r in rows:
        px = int(r.get("px") or 0)
        if px <= 0:
            continue
        name = str(r.get("asset") or "").strip() or "?"
        box = r.get("box") or (0.0, 0.0, 0.0, 0.0)
        g = acc.get(name)
        if g is None:
            g = acc[name] = GroundSurface(
                name, 0, 0.0, float("inf"), float("inf"), -1.0, -1.0, [],
                str(r.get("terrain_class") or ""), str(r.get("terrain_note") or ""))
        g.px += px
        g.x0 = min(g.x0, float(box[0]))
        g.y0 = min(g.y0, float(box[1]))
        g.x1 = max(g.x1, float(box[2]))
        g.y1 = max(g.y1, float(box[3]))
        code = str(r.get(TERRAIN_ROW_KEY) or "").strip()
        if not code:
            raw = str(r.get("asset") or "")
            if raw.startswith(TERRAIN_ASSET_PREFIX):
                code = raw[len(TERRAIN_ASSET_PREFIX):]
        if code and code not in g.codes:
            g.codes.append(code)
    out = [g for g in acc.values() if g.px > 0]
    for g in out:
        g.cov = min(1.0, g.px / total)
    out = [g for g in out if g.cov >= min_cov]
    out.sort(key=lambda g: -g.cov)
    return out


def _cov_text(cov: float) -> str:
    """Coverage percent that never rounds a real surface to "0.00%".

    A 28-pixel sliver of pebble ground IS in frame; printing 0.00% next to it
    tells the reader it is not, which is the one thing the measured channel
    must never do. Precision grows until the number is non-zero."""
    for places in (1, 2, 3, 4):
        txt = f"{cov * 100:.{places}f}"
        if float(txt) > 0.0:
            return txt + "%"
    return "<0.0001%"


def ground_block(view_id: str, surfaces: Sequence[GroundSurface],
                 limit: int = 8) -> List[str]:
    """The `ground` block: what surfaces the frame is standing on, by measured
    pixel share. Emitted separately from `sees` on purpose - ground routinely
    owns 40-70% of a frame, so folding it into the subject list would push real
    objects out of the top slots while answering a different question."""
    if not surfaces:
        return []
    b = _Block("ground (painted surface under the pixels; per-pixel layer "
               "resolve from the hit-proxy mask, occlusion applied)")
    for g in surfaces[:limit]:
        val = {
            "cov": _cov_text(g.cov),
            "screen": f"[{(g.x0 + g.x1) / 2.0:.0f},{(g.y0 + g.y1) / 2.0:.0f}]",
        }
        if g.cls:
            val["class"] = g.cls
        comment = ("layer " + "+".join(g.codes[:3])) if g.codes else ""
        if g.note:
            comment = (comment + "; " if comment else "") + g.note
        b.add(view_id, "ground",
              f"{g.name} " + emit_value("ground", Q(val, Rank.MEASURED), fdict(val)),
              comment)
    body = b.render()
    if len(surfaces) > limit:
        rest = sum(g.cov for g in surfaces[limit:])
        body.append(f"  # +{len(surfaces) - limit} smaller surfaces "
                    f"({_cov_text(rest)} of frame) folded")
    return body


def mask_subject_stats(hitmask: Dict, org: Organization
                       ) -> Tuple[Dict[str, Dict[str, float]], int]:
    """Wire `hitmask` (per-ACTOR visible-pixel rows read from the editor's own
    click-selection buffer) -> per-SUBJECT measured screen stats.

    The region snapshot does not store actor names, so the join is by asset
    short name (row.asset == subject.group.short, case-folded) plus nearest
    member by XY (row.pos, meters) to split rows between same-asset clusters.
    Returns ({subject_name: {px, x0, y0, x1, y1, cx, cy}}, px_total)."""
    rows = list(hitmask.get("actors") or [])
    total = int(hitmask.get("px_total") or 0)
    if not rows or total <= 0:
        return {}, total
    by_asset = mask_assets_of(org)
    out: Dict[str, Dict[str, float]] = {}
    for r in rows:
        px = int(r.get("px") or 0)
        subj = mask_row_subject(r, by_asset) if px > 0 else None
        if subj is None:
            continue
        box = r.get("box") or (0.0, 0.0, 0.0, 0.0)
        c = r.get("c") or (0.0, 0.0)
        acc = out.get(subj.name)
        if acc is None:
            acc = out[subj.name] = {"px": 0.0,
                                    "x0": float("inf"), "y0": float("inf"),
                                    "x1": -1.0, "y1": -1.0,
                                    "_sx": 0.0, "_sy": 0.0}
        acc["px"] += px
        acc["x0"] = min(acc["x0"], float(box[0]))
        acc["y0"] = min(acc["y0"], float(box[1]))
        acc["x1"] = max(acc["x1"], float(box[2]))
        acc["y1"] = max(acc["y1"], float(box[3]))
        acc["_sx"] += float(c[0]) * px
        acc["_sy"] += float(c[1]) * px
    for acc in out.values():
        acc["cx"] = acc.pop("_sx") / acc["px"]
        acc["cy"] = acc.pop("_sy") / acc["px"]
    return out, total


def apply_mask(seen: Sequence[SeenSubject], secondary: Sequence[SeenSubject],
               stats: Dict[str, Dict[str, float]], px_total: int,
               primary_limit: int = 14, secondary_limit: int = 24
               ) -> Tuple[List[SeenSubject], List[SeenSubject], int,
                          List[str], "set[str]"]:
    """Overwrite the projected guesses with mask truth. A subject with measured
    pixels gets cov (= px share of the frame, occlusion applied), box (tight
    around its VISIBLE pixels) and centre replaced; a projected subject with NO
    pixels is not actually visible - the mask enumerates every visible actor -
    so it leaves sees entirely and is reported by name instead (this is the
    honest fate of "cov:100%" envelopes whose members sit behind the camera).
    Lists re-rank by the now-measured cov. Returns
    (primary, secondary, dropped, occluded_names, measured_names)."""
    keep: List[SeenSubject] = []
    occluded: List[str] = []
    measured: "set[str]" = set()
    for v in list(seen) + list(secondary):
        st = stats.get(v.name)
        if st is None or px_total <= 0:
            occluded.append(v.name)
            continue
        cov = min(1.0, st["px"] / float(px_total))
        keep.append(SeenSubject(v.name, st["x0"], st["y0"], st["x1"], st["y1"],
                                v.dist, cov, v.direction))
        measured.add(v.name)
    keep.sort(key=lambda v: -v.cov)
    primary = keep[:primary_limit]
    rest = keep[primary_limit:]
    secondary2 = rest[:secondary_limit]
    return (primary, secondary2, len(rest) - len(secondary2),
            occluded, measured)


# --------------------------------------------- mask pixel lookup (pick/mask)

MASK_VOID = (0, 0, 0)        # no hit proxy at this pixel: sky / void
MASK_OTHER = (255, 255, 255)  # a proxy that is not an actor (should be none)


def mask_colour_index(hitmask: Dict) -> Dict[Tuple[int, int, int], List[Dict]]:
    """Row-colour -> rows. The C++ id colour is a name hash (stable, off-black)
    with NO uniqueness guarantee, so a colour CAN map to several rows (rare);
    resolve_mask_colour disambiguates by pixel containment."""
    index: Dict[Tuple[int, int, int], List[Dict]] = {}
    for r in hitmask.get("actors") or []:
        cs = str(r.get("color") or "")
        if len(cs) == 7 and cs.startswith("#"):
            try:
                rgb = (int(cs[1:3], 16), int(cs[3:5], 16), int(cs[5:7], 16))
            except ValueError:
                continue
            index.setdefault(rgb, []).append(r)
    return index


def resolve_mask_colour(rgb: Optional[Tuple[int, int, int]],
                        index: Dict[Tuple[int, int, int], List[Dict]],
                        point: Optional[Tuple[float, float]] = None
                        ) -> Tuple[str, Optional[Dict]]:
    """One sampled mask colour -> ("actor", row) | ("void", None) |
    ("other", None) | ("unknown", None). `point` (capture px) breaks colour
    collisions by box containment; rows arrive px-sorted so the first
    containing row is the dominant one. "unknown" = a colour past the row cap
    (a tiny actor beyond the 1500-row table) - honest, not a guess."""
    if rgb is None:
        return "unknown", None
    if rgb == MASK_VOID:
        return "void", None
    if rgb == MASK_OTHER:
        return "other", None
    rows = index.get(rgb)
    if not rows:
        return "unknown", None
    if len(rows) > 1 and point is not None:
        for r in rows:
            b = r.get("box") or (0, 0, -1, -1)
            if b[0] <= point[0] <= b[2] and b[1] <= point[1] <= b[3]:
                return "actor", r
    return "actor", rows[0]


def mask_row_label(row: Dict, by_asset: Optional[Dict[str, List[Subject]]]
                    ) -> str:
    """Display name for a resolved row: the snapshot subject when the join
    lands, else the snaked asset short (same fallback rule as pick).

    Ground rows are returned VERBATIM. snake_name strips everything outside
    [0-9A-Za-z], so running it over a surface word would turn 草地 into the
    literal string "obj" - and the one table that owns those words promises
    they are shown exactly as an artist typed them."""
    if is_terrain_row(row):
        return str(row.get("asset") or "").strip() or str(row.get("actor") or "?")
    if by_asset:
        subj = mask_row_subject(row, by_asset)
        if subj is not None:
            return subj.name
    return snake_name(str(row.get("asset") or "")) or str(row.get("actor") or "?")


def mask_pick_block(view_id: str, region_id: Optional[str],
                    picks: List[Tuple[Tuple[int, int], str, Optional[Dict]]],
                    org: Optional[Organization], px_total: int,
                    cam_pos: Vec3, origin: str) -> str:
    """query_view's mask path: picks = [((px,py), kind, row)] straight from
    resolve_mask_colour. Identity is MEASURED (the pixel's own hit proxy -
    occlusion applied, no collision needed); dist is to the owning actor's
    location (row.pos), not the surface point under the pixel."""
    by_asset = mask_assets_of(org) if org is not None else None
    b = _Block(None)
    hit_names: List[str] = []
    for (px, py), kind, row in picks:
        subj_txt = f"pixel[{px},{py}]"
        if kind == "void":
            b.add(subj_txt, "hits", "nothing",
                  "no rendered actor at this pixel (sky / void)")
            continue
        if kind in ("other", "unknown") or row is None:
            b.add(subj_txt, "hits", "unresolved",
                  "pixel colour is not in the mask row table (row cap "
                  "truncation?) - re-capture or fall back to query by box")
            continue
        name = mask_row_label(row, by_asset)
        pos = row.get("pos") or [0.0, 0.0, 0.0]
        dist = math.sqrt(sum((float(pos[i]) - float(cam_pos[i])) ** 2
                             for i in range(3)))
        px_n = int(row.get("px") or 0)
        cov = (px_n / float(px_total)) if px_total > 0 else 0.0
        bx = row.get("box") or [0, 0, 0, 0]
        b.add(subj_txt, "hits",
              f"{name} " + fdict({
                  "asset": str(row.get("asset") or "?"),
                  "dist": f"{fnum(dist)}m",
                  "px": str(px_n),
                  "cov": f"{cov * 100:.1f}%" if cov >= 0.001 else f"{cov * 100:.3f}%",
                  "box": f"[{fnum(bx[0])},{fnum(bx[1])},{fnum(bx[2])},{fnum(bx[3])}]"}),
              "per-pixel hit proxy: occlusion applied, works without collision; "
              "dist = to the actor's location")
        key = str(row.get("actor") or "").strip() or str(row.get("asset") or "").strip()
        if key and key not in hit_names:
            hit_names.append(key)
    body = b.render()
    if hit_names:
        shown = ", ".join(repr(k) for k in hit_names[:3])
        body.append(
            f"  # next: select_actors([{shown}]) to highlight it in the viewport/"
            f"Outliner, or focus_on_asset({hit_names[0]!r}) to fly the camera to "
            f"it - closes the 2D->3D loop"
        )
    return view_shell(view_id, origin, body, region_id=region_id)


def mask_box_tally_block(view_id: str, region_id: Optional[str],
                         box_px: Tuple[int, int, int, int],
                         tally: Dict[Tuple[int, int, int], int], box_total: int,
                         index: Dict[Tuple[int, int, int], List[Dict]],
                         org: Optional[Organization], origin: str) -> str:
    """query_view's box mode over the mask: EVERY pixel in the box counted -
    exact per-subject shares (occlusion applied), 'nothing' = sky/void."""
    by_asset = mask_assets_of(org) if org is not None else None
    shares: Dict[str, int] = {}
    unknown = 0
    for rgb, n in tally.items():
        kind, row = resolve_mask_colour(rgb, index)
        if kind == "void":
            shares["nothing"] = shares.get("nothing", 0) + n
        elif kind == "actor" and row is not None:
            name = mask_row_label(row, by_asset)
            shares[name] = shares.get(name, 0) + n
        else:
            unknown += n
    b = _Block(None)
    total = float(box_total or 1)
    top = sorted(shares.items(), key=lambda kv: -kv[1])[:12]
    vals = {k: f"{100.0 * v / total:.0f}%" for k, v in top}
    b.add(f"box[{box_px[0]},{box_px[1]},{box_px[2]},{box_px[3]}]", "contains",
          fdict(vals),
          f"all {box_total} pixels counted (hit-proxy mask, occlusion applied)")
    body = b.render()
    if unknown:
        body.append(f"  # {100.0 * unknown / total:.0f}% of the box maps to "
                    "colours past the mask row cap - unresolved, not guessed")
    if len(shares) > len(top):
        body.append(f"  # +{len(shares) - len(top)} smaller entries folded")
    return view_shell(view_id, origin, body, region_id=region_id)


# ------------------------------------------------------------- aabb fallback

def aabb_pick(org: Organization, origin: Vec3, direction: Vec3,
              max_dist: float = 20000.0,
              min_dist: float = 1.0) -> Optional[Tuple[str, float]]:
    """Nearest subject whose AABB the ray pierces AHEAD of the camera ->
    (name, dist_m), or None when the honest answer is "nothing / sky".

    Fallback for rays that hit NOTHING via collision (decorative meshes -
    water sheets, distant props - often have no collision channel): the region
    snapshot still knows their boxes, so the pick can answer honestly at ~
    rank. AABB != mesh surface; the caller must mark the result estimated.

    Sanity guards (m3 W19 report: "fallback must not call the sky an object").
    A scattered field's envelope AABB is a loose box that mostly bounds empty
    air, and the camera is typically standing INSIDE it - so a ray pointing at
    the sky trivially "pierces" that box at distance ~0 and the fallback used
    to report the sky as that grass field. We now reject:
      - enclosure: the camera origin lies inside the subject's AABB (every ray
        pierces it; that is the camera standing in the box, not seeing it);
      - too-near: the box is not entered at least `min_dist` m ahead of the
        camera (a real decorative mesh you are looking at is metres away - the
        water-sheet case sits ~100 m out and still passes).
    """
    best: Optional[Tuple[str, float]] = None
    for s in org.subjects:
        center, half = _subject_aabb(s)
        # enclosure: origin inside this AABB (small grace) -> not a real pick.
        if all(center[ax] - half[ax] - 0.5 <= origin[ax] <= center[ax] + half[ax] + 0.5
               for ax in range(3)):
            continue
        lo, hi = min_dist, max_dist
        ok = True
        for ax in range(3):
            o, d = origin[ax], direction[ax]
            a0, a1 = center[ax] - half[ax], center[ax] + half[ax]
            if abs(d) < 1e-12:
                if not (a0 <= o <= a1):
                    ok = False
                    break
            else:
                t0, t1 = (a0 - o) / d, (a1 - o) / d
                if t0 > t1:
                    t0, t1 = t1, t0
                lo, hi = max(lo, t0), min(hi, t1)
                if lo > hi:
                    ok = False
                    break
        # lo is the entry distance; require the box to be genuinely ahead.
        if ok and lo >= min_dist and (best is None or lo < best[1]):
            best = (s.name, round(lo, 2))
    return best


# --------------------------------------------------------- hit -> subject map

@dataclass
class HitTarget:
    subject: str
    member: Optional[int]    # 1-based index (matches LoD3 `name.i` lines)
    gap: float               # m between hit and the member position


def map_hit(org: Organization, short: str, bp_short: str,
            pos: Sequence[float]) -> Optional[HitTarget]:
    """Map a wire hit (asset short + world pos) onto a GSDL subject name."""
    if short == "terrain":
        return HitTarget("terrain", None, 0.0)
    keys = {snake_name(k) for k in (short, bp_short) if k}
    keys.discard("")
    if not keys:
        return None
    best: Optional[Tuple[float, Subject, int]] = None
    for s in org.subjects:
        gshort = snake_name(s.group.short) if s.group else ""
        if gshort not in keys:
            continue
        for i, m in enumerate(s.members, start=1):
            d = math.hypot(m.x - pos[0], m.y - pos[1])
            if best is None or d < best[0]:
                best = (d, s, i)
    if best is None:
        return None
    gap, subj, idx = best
    m = subj.members[idx - 1]
    tight = gap <= max(1.0, 0.75 * m.max_dim)
    return HitTarget(subj.name, idx if (tight and subj.kind == "cluster") else None, round(gap, 2))


def hit_subject_text(org: Optional[Organization], hit: Dict) -> Tuple[str, str]:
    """Wire hit dict -> (subject text, comment). Falls back to raw shorts when
    the region snapshot no longer knows the asset."""
    short = hit.get("short", "")
    bp_short = hit.get("bp_short", "")
    cls = hit.get("class", "")
    pos = hit.get("pos") or [0, 0, 0]
    if org is not None:
        t = map_hit(org, short, bp_short, pos)
        if t is not None:
            name = t.subject if t.member is None else f"{t.subject}.{t.member}"
            comment = f"asset={short}, {cls}" if short and short != "terrain" else cls
            return name, comment
    fallback = snake_name(bp_short or short) or (hit.get("actor") or "unknown")
    return fallback, f"unmapped; actor={hit.get('actor', '?')}, {cls}"


# -------------------------------------------------------------- text helpers

def view_shell(view_id: str, origin: str, body_lines: List[str],
               region_id: Optional[str] = None, source: Optional[str] = None,
               kind: str = "view") -> str:
    extra = f", region={region_id}" if region_id else ""
    extra += f", source={source}" if source else ""
    lines = [
        "@gsdl v0.1",
        f"# {kind} result: {origin}",
        f"{kind}(id={view_id}{extra}) {{",
        "",
    ]
    lines.extend(body_lines)
    lines.append("}")
    return "\n".join(lines) + "\n"


def camera_line(b: _Block, view_id: str, cam: Camera) -> None:
    b.add(view_id, "camera_at",
          f"{fvec(cam.pos)} @ yaw={fnum(cam.bearing)}° pitch={fnum(cam.pitch)}° fov={fnum(cam.fov_h)}°",
          "yaw = compass bearing")


def build_view_block(view_id: str, cam: Camera, image_path: str,
                     annotated_path: Optional[str], seen: List[SeenSubject],
                     region_id: Optional[str], source: str,
                     notes: Sequence[str] = (),
                     secondary: Sequence[SeenSubject] = (),
                     dropped: int = 0,
                     region_extent: Optional[str] = None,
                     origin: Optional[str] = None,
                     focus_names: Sequence[str] = (),
                     annotate_caption: Optional[str] = None,
                     measured_names: Sequence[str] = (),
                     occluded_names: Sequence[str] = (),
                     ground: Sequence[GroundSurface] = ()) -> str:
    b = _Block(None)
    camera_line(b, view_id, cam)
    if image_path:
        b.add(view_id, "image", f'"{image_path}" ({cam.width}x{cam.height})')
    if annotated_path:
        b.add(view_id, "image", f'"{annotated_path}"',
              annotate_caption or "annotated capture")
    body = b.render()

    # measured = the value came from the hit-proxy mask (per-pixel visibility,
    # occlusion applied) -> emitted UNMARKED. Anything else stays a projected
    # AABB guess -> emitted ~ (estimated). One frame can mix both: the mask
    # only misses subjects whose asset naming failed to join.
    measured_set = {str(n) for n in measured_names}

    def _rank(v: SeenSubject) -> Rank:
        return Rank.MEASURED if v.name in measured_set else Rank.ESTIMATED

    def _val(v: SeenSubject) -> Dict[str, str]:
        return {
            "dir": v.direction,
            "dist": f"{v.dist:.1f}m",
            "screen": f"[{v.cx:.0f},{v.cy:.0f}]",
            "cov": f"{v.cov * 100:.1f}%" if v.cov >= 0.001 else f"{v.cov * 100:.2f}%",
        }

    # `focus` answers "where is the thing I pointed at" WITHOUT making the model
    # win the coverage contest first: a small near target legitimately scores
    # cov 24% while background walls saturate, so the pointed-at subject used
    # to sink into sees_far and read as unimportant. Selection is engine truth,
    # so it gets its own block above sees - and carries the screen `box` (the
    # region, not just a centre point) that a downstream crop/zoom needs.
    focus_set = {str(f) for f in focus_names if f}
    if focus_set:
        picks = [v for v in list(seen) + list(secondary) if v.name in focus_set]
        picks.sort(key=lambda v: -v.cov)
        if picks:
            all_measured = all(v.name in measured_set for v in picks)
            fb = _Block("focus (what you pointed at - editor selection, engine truth). "
                        + ("cov/box hug the target's VISIBLE pixels (hit-proxy mask, "
                           "occlusion applied) - the same truth the UE outline draws "
                           "in the image" if all_measured else
                           "In the image its UE outline traces the REAL silhouette; the "
                           "numbers below are still AABB projections (~, looser than the "
                           "outline, occlusion NOT applied)"))
            for v in picks:
                val = _val(v)
                val["box"] = f"[{v.x0:.0f},{v.y0:.0f},{v.x1:.0f},{v.y1:.0f}]"
                fb.add(view_id, "focus",
                       f"{v.name} " + emit_value("focus", Q(val, _rank(v)), fdict(val)))
            body.append("")
            body.extend(fb.render())

    extent = f", extent {region_extent}" if region_extent else ""
    if ground:
        gb = ground_block(view_id, ground)
        if gb:
            body.append("")
            body.extend(gb)
    if seen:
        if measured_set:
            hdr = (f"sees (subjects from {region_id}{extent}; cov/screen/box measured "
                   "from the hit-proxy mask - per-pixel visibility, occlusion applied; "
                   "~ rows fell back to AABB projection)")
        else:
            hdr = f"sees (projected from {region_id}{extent}; occlusion NOT applied)"
        sb = _Block(hdr)
        for v in seen:
            val = _val(v)
            sb.add(view_id, "sees", f"{v.name} " + emit_value("sees", Q(val, _rank(v)), fdict(val)))
        body.append("")
        body.extend(sb.render())
    if secondary:
        fb = _Block("sees_far (smaller screen share, still in frame)" if measured_set
                    else "sees_far (distant / small but in frame; every asset gets one entry)")
        for v in secondary:
            val = _val(v)
            fb.add(view_id, "sees_far",
                   f"{v.name} " + emit_value("sees_far", Q(val, _rank(v)), fdict(val)))
        body.append("")
        body.extend(fb.render())
    if dropped > 0:
        body.append(f"  # +{dropped} more in-frame subjects not listed; "
                    f"query_view(box=...) resolves any screen area exactly")
    if occluded_names:
        sample = ", ".join(list(occluded_names)[:6])
        more = " ..." if len(occluded_names) > 6 else ""
        body.append(f"  # {len(occluded_names)} region subjects project into this frame "
                    "but own 0 visible pixels - occluded, or only their empty envelope "
                    f"was in frame; NOT listed in sees: {sample}{more}")
    for n in notes:
        body.append(f"  # {n}")
    return view_shell(view_id, origin or f"capture_view -> {view_id}", body,
                      region_id=region_id, source=source)


def append_caption(text: str, caption: str, model: str,
                   latency_ms: Optional[int] = None) -> str:
    """在 view 块最后的闭合 } 前插入 caption 字段。

    caption 是本地 VLM sidecar 产出的画面描述 - learned/estimated output，强制带
    ``~`` 精度档和 ``model=`` 来源（GSDL C4/C5 约束：读者知道这是估计值、来自哪个
    模型，不像 ``sees`` 的 ``#`` 那样是 hit-proxy 测量真值）。

    纯字符串操作，不改 ``build_view_block`` 签名 - 调用方（capture_view）在拿到完整
    view 块文本后决定是否追加，sidecar 失败时根本不调本函数（caption 字段缺失 =
    优雅降级，不是空串）。

    失败安全：caption 空 / text 没有闭合 } -> 原样返回（保守，绝不破坏现有块）。
    """
    if not caption:
        return text
    # caption 内的引号/换行会破坏 GSDL 语法 - 折成单引号/空格，保持单行
    safe = caption.replace('"', "'").replace("\n", " ").strip()
    if not safe:
        return text
    line = f'  caption="{safe}" ~   model={model}'
    if latency_ms is not None:
        try:
            line += f' latency_ms={int(latency_ms)}'
        except (TypeError, ValueError):
            pass
    stripped = text.rstrip()
    idx = stripped.rfind("}")
    if idx < 0:
        return text  # 没有 view 闭合 } - 不是 view 块，不动
    return stripped[:idx].rstrip() + "\n" + line + "\n}\n"


def build_pick_block(view_id: str, region_id: Optional[str],
                     picks: List[Tuple[Tuple[int, int], Dict]],
                     org: Optional[Organization], origin: str,
                     aabb_fallbacks: Optional[List[Optional[Tuple[str, float]]]] = None
                     ) -> str:
    """picks: [((px, py), wire_hit_dict), ...]; aabb_fallbacks aligns with
    picks and carries (subject, dist) for rays that missed all collision."""
    b = _Block(None)
    hit_names: List[str] = []
    for i, ((px, py), hit) in enumerate(picks):
        subj_txt = f"pixel[{px},{py}]"
        if not hit.get("hit"):
            fb = aabb_fallbacks[i] if aabb_fallbacks and i < len(aabb_fallbacks) else None
            if fb is not None:
                name, dist = fb
                b.add(subj_txt, "overlaps",
                      f"{name} " + emit_value("overlaps", Q(dist, Rank.ESTIMATED),
                                              fdict({"dist": f"{fnum(dist)}m"})),
                      "AABB fallback: no collision along the ray (decorative mesh?)")
            else:
                b.add(subj_txt, "hits", "nothing", "no collision hit along the ray")
            continue
        name, comment = hit_subject_text(org, hit)
        pos = hit.get("pos") or [0, 0, 0]
        b.add(subj_txt, "hits",
              f"{name} at {fvec(pos)} dist={fnum(hit.get('dist', 0.0))}m", comment)
        # Record a key select_actors can actually match (R33, viewport-
        # awareness 4b): the wire `actor` name is an exact tier-1 hit for
        # op=select; the asset `short` is the tier-3 wildcard fallback. The
        # cooked display name with its ".N" instance suffix matches NOTHING -
        # do not suggest it. Closes the "I can see it but can't make UE
        # highlight it" dead end - one line, one hop, same pattern as R16.
        key = (hit.get("actor") or "").strip() or (hit.get("short") or "").strip()
        if key and key not in hit_names:
            hit_names.append(key)
    body = b.render()
    if hit_names:
        shown = ", ".join(repr(k) for k in hit_names[:3])
        body.append(
            f"  # next: select_actors([{shown}]) to highlight it in the viewport/"
            f"Outliner, or focus_on_asset({hit_names[0]!r}) to fly the camera to "
            f"it - closes the 2D->3D loop"
        )
    return view_shell(view_id, origin, body, region_id=region_id)


def coverage_block(view_id: str, shares: Dict[str, float], grid: Tuple[int, int],
                   region_id: Optional[str], occlusions: List[Tuple[str, float]],
                   origin: str, mask_path: Optional[str] = None,
                   legend: Optional[Dict[str, str]] = None,
                   per_pixel: bool = False) -> str:
    """per_pixel=True = the hit-proxy mask path: shares are exact pixel counts
    (every pixel attributed, occlusion applied) and `occlusions` carries fully
    hidden subjects (0 visible pixels) at MEASURED rank. False = the ray-grid
    fallback: shares sample collision geometry only and occlusion is an
    expected-vs-actual estimate (~)."""
    b = _Block(None)
    vals = {k: f"{v * 100:.1f}%" for k, v in shares.items()}
    b.add(view_id, "coverage", emit_value("coverage", Q(vals, Rank.MEASURED), fdict(vals)),
          "per-pixel hit-proxy mask; occlusion applied, no collision needed"
          if per_pixel else
          f"{grid[0]}x{grid[1]} ray grid; collision geometry only")
    if mask_path:
        b.add(view_id, "image", f'"{mask_path}"',
              "id mask: one colour = one actor" if per_pixel
              else "id mask, colors per legend")
    for name, frac in occlusions:
        if per_pixel:
            b.add(view_id, "occluded",
                  f"{name} " + emit_value("occluded", Q(frac, Rank.MEASURED), f"{frac:.2f}"),
                  "projects into frame, owns 0 visible pixels")
        else:
            b.add(view_id, "occluded",
                  f"{name} " + emit_value("occluded", Q(frac, Rank.ESTIMATED), f"{frac:.2f}"),
                  "expected-vs-actual screen share")
    body = b.render()
    if legend:
        body.append(f"  # legend: {fdict(legend)}")
    return view_shell(view_id, origin, body, region_id=region_id)


# ------------------------------------------------------------------- skyline

@dataclass
class SkylineData:
    bearings: List[float]          # compass deg, sweep order
    elevs: List[Optional[float]]   # deg; None = open sky down to pitch_min
    who: List[Optional[str]]       # raw wire shorts (attribution)
    origin: Vec3 = (0.0, 0.0, 0.0)

    def filled_elevs(self, floor: float) -> List[float]:
        return [floor if e is None else e for e in self.elevs]


def skyline_from_wire(data: Dict) -> SkylineData:
    cols = data.get("columns") or []
    bearings = [yaw_to_bearing(float(c.get("az", 0.0))) for c in cols]
    elevs = [None if c.get("elev") is None else float(c["elev"]) for c in cols]
    who = [c.get("who") for c in cols]
    o = data.get("origin") or [0, 0, 0]
    return SkylineData(bearings, elevs, who, (float(o[0]), float(o[1]), float(o[2])))


def build_skyline_block(view_id: str, sky: SkylineData, pitch_min: float,
                        region_id: Optional[str], origin: str,
                        max_points: int = 24) -> str:
    b = _Block(None)
    # simplified polyline over sweep order: x = column index, y = elev
    pts = [(float(i), e if e is not None else pitch_min, br)
           for i, (e, br) in enumerate(zip(sky.elevs, sky.bearings))]
    simplified = douglas_peucker(pts, tolerance=0.4)
    if len(simplified) > max_points:
        step = len(simplified) / float(max_points)
        simplified = [simplified[int(k * step)] for k in range(max_points)]
    poly = ", ".join(f"[{fnum(p[2])}, {fnum(p[1])}]" for p in simplified)
    b.add(view_id, "skyline", f"[{poly}]deg#",
          "[bearing, elev]; silhouette from ray sweep, collision geometry")

    total = len(sky.elevs) or 1
    shares: Dict[str, int] = {}
    for e, w in zip(sky.elevs, sky.who):
        key = "sky_gap" if e is None else (snake_name(w) if w else "unknown")
        shares[key] = shares.get(key, 0) + 1
    share_txt = {k: f"{100.0 * v / total:.0f}%" for k, v in
                 sorted(shares.items(), key=lambda kv: -kv[1])[:6]}
    b.add(view_id, "skyline_of", fdict(share_txt) + "#", "who forms the silhouette")

    best = max(((e, br) for e, br in zip(sky.elevs, sky.bearings) if e is not None),
               default=None)
    if best is not None:
        b.add(view_id, "skyline_peak", fdict({"dir": bearing_to_compass(best[1]),
                                              "brg": f"{best[1]:.0f}°",
                                              "elev": f"{best[0]:.1f}°"}) + "#")
    return view_shell(view_id, origin, b.render(), region_id=region_id)
