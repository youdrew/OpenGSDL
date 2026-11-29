"""Vision-extension MCP tools (V1/V2/V3 baseline).

    capture_view      - viewport/pose screenshot -> GSDL view block (+PNG)
    query_view        - point / box / whole-frame readback of a capture
                        (mask-first; absorbed the old view_mask)
    skyline           - silhouette sweep -> [bearing, elev] polyline + who;
                        ref= compares against a reference image (~ baseline)

Design contract shared with the core tools: cooked GSDL text out, `ERROR: ...`
text on failure, precision-honest ranks (engine readbacks measured, projections
and baseline extractors ~/#). Registered onto the server's FastMCP instance by
register(mcp, server) - the server module owns bridge + region cache.
"""

from __future__ import annotations

import math
import os
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from gsdl import viewblocks as vb
from gsdl.encoder import _Block, fdict, fnum
from gsdl.geom2d import normalize_series, resample_1d
from gsdl.viewblocks import Camera, SkylineData

from mcp_server import image_return, nav_grid, viewkit
from mcp_server import vision_capture as _vision_capture
from mcp_server import vision_capture_tool
from mcp_server.bridge import BridgeError
from mcp_server.vision_skyline import _ref_compare

from mcp_server.vision_capture import (
    ANNOTATE_MODES,
    VIEW_MODES,
    _append_tile_note,
    _append_xray_notes,
    _bearing_to_ue_yaw,
    _keep,
    _latest,
    _next_id,
    _skylines,
    _views,
    annotate_mode_of,
    disk_stem,
    raw_capture,
    region_entry_for,
    status_summary,
)

# Compatibility surface for callers/tests that tune the cleanup budget on this
# historical module. The leaf implementation accepts the budget explicitly.
_CAPTURES_BUDGET_BYTES = _vision_capture._CAPTURES_BUDGET_BYTES


def prune_captures(captures_dir: Path) -> None:
    _vision_capture.prune_captures(
        captures_dir, budget_bytes=_CAPTURES_BUDGET_BYTES)


try:
    from mcp.server.fastmcp import Image as MCPImage
except ImportError:  # older mcp package: text-only returns
    MCPImage = None

# ---------------------------------------------------------------- registration

def register(mcp, server) -> None:  # noqa: C901 - one closure per tool
    """server: the mcp_server.server module (bridge, region cache, describe)."""

    def _region_extent(entry: Optional[Dict[str, Any]]) -> Optional[str]:
        if entry is None:
            return None
        reg = entry["snapshot"].region
        if reg.radius:
            return f"r={reg.radius:.0f}m"
        x0, y0, x1, y1 = reg.bbox
        return f"{x1 - x0:.0f}x{y1 - y0:.0f}m"

    def _region_entry_for(cam: Camera, region: Optional[str]) -> Tuple[Optional[str], Optional[Dict[str, Any]], List[str]]:
        return region_entry_for(server, cam, region)

    def _rays(origin: Tuple[float, float, float], dirs: List[Tuple[float, float, float]],
              rid: str, max_dist: float = 5000.0) -> Dict[str, Any]:
        query = {"op": "rays", "origin": list(origin),
                 "dirs": [list(d) for d in dirs], "max_dist": float(max_dist)}
        data = server._bridge.request(query, rid)
        if data.get("status") != "ok":
            raise BridgeError(data.get("error", "rays failed"))
        return data

    # ------------------------------------------------------------ capture_view

    vision_capture_tool.register(
        mcp, server, _region_extent, _region_entry_for, _rays,
        prune_captures)

    @mcp.tool()
    def query_view(x: Optional[float] = None, y: Optional[float] = None,
                   view: Optional[str] = None, box: Optional[List[float]] = None,
                   with_image: bool = False, grid: int = 96,
                   max_dim: int = 768, image_quality: int = 80) -> Any:
        """What is where in a captured view? Answered from the shot's OWN
        hit-proxy mask when it has one (viewport shots do): rendered owners,
        occlusion applied, no collision needed - water sheets and decorative
        meshes resolve instead of reading as nothing. Three modes: x,y -> which
        actor owns that pixel; box=[x0,y0,x1,y1] -> exact content shares inside
        the box; NEITHER -> whole-frame per-subject coverage table with fully
        occluded subjects named ("SAM for free", actor granularity;
        with_image=true attaches the id-colour mask PNG, one colour = one
        actor, auto-compressed to <=max_dim px JPEG). Coords in capture space
        or 0..1 fractions. Views without a mask (pose-path shots, older
        editors) fall back to rays - deproject + line-trace for point/box, a
        `grid` sweep for the whole frame; collision geometry only there, and
        no-collision rays degrade to snapshot AABBs as `overlaps ... ~`."""
        try:
            got = _views.get(view) if view else None
            if got is None:
                latest = _latest(_views)
                if latest is None:
                    return "ERROR: no captured view; call capture_view first."
                view, got = latest
            cam: Camera = got["camera"]

            if box is None and x is None and y is None:
                return _frame_coverage(view, got, bool(with_image), int(grid),
                                       int(max_dim), int(image_quality))

            def px(v: float, span: int) -> float:
                return v * span if 0.0 <= v <= 1.0 else v

            pixels: List[Tuple[int, int]] = []
            if box and len(box) >= 4:
                bx0, by0 = px(float(box[0]), cam.width), px(float(box[1]), cam.height)
                bx1, by1 = px(float(box[2]), cam.width), px(float(box[3]), cam.height)
                n = 6
                for j in range(n):
                    for i in range(n):
                        pixels.append((int(bx0 + (bx1 - bx0) * (i + 0.5) / n),
                                       int(by0 + (by1 - by0) * (j + 0.5) / n)))
                origin_txt = f"query_view(view={view}, box=[{fnum(bx0)},{fnum(by0)},{fnum(bx1)},{fnum(by1)}])"
            else:
                xf = 0.5 if x is None else float(x)
                yf = 0.5 if y is None else float(y)
                pixels.append((int(px(xf, cam.width)), int(px(yf, cam.height))))
                origin_txt = f"query_view(view={view}, x={pixels[0][0]}, y={pixels[0][1]})"

            rid = got.get("region_id")
            entry = server._store.get(rid) if rid else None
            org = entry["org"] if entry else None

            # mask path: the view's own per-pixel truth. Zero bridge traffic -
            # the frame was already measured when it was shot.
            hm = got.get("hitmask")
            mask_img = (hm or {}).get("image")
            if hm and mask_img and Path(str(mask_img)).exists():
                index = vb.mask_colour_index(hm)
                px_total = int(hm.get("px_total") or 0)
                if box and len(box) >= 4:
                    bpx = (int(min(bx0, bx1)), int(min(by0, by1)),
                           int(max(bx0, bx1)), int(max(by0, by1)))
                    got_tally = viewkit.mask_box_tally(str(mask_img), bpx)
                    if got_tally is not None:
                        tally, box_total = got_tally
                        return vb.mask_box_tally_block(
                            view, rid, bpx, tally, box_total, index, org,
                            origin_txt)
                else:
                    rgbs = viewkit.mask_pixel_colors(str(mask_img), pixels)
                    if rgbs is not None:
                        picks = []
                        for p, rgb in zip(pixels, rgbs):
                            kind, row = vb.resolve_mask_colour(rgb, index, p)
                            picks.append((p, kind, row))
                        return vb.mask_pick_block(view, rid, picks, org,
                                                  px_total, cam.pos, origin_txt)
                # Pillow/file unavailable -> fall through to the ray path

            dirs = [cam.screen_to_dir(p[0], p[1]) for p in pixels]
            data = _rays(cam.pos, dirs, view or "V0")
            hits = data.get("hits") or []

            # collision misses -> snapshot-AABB fallback (~), so no-collision
            # decorative meshes are still selectable (m3 report, defect #13)
            fallbacks: List[Optional[Tuple[str, float]]] = []
            for h, d in zip(hits, dirs):
                if h.get("hit") or org is None:
                    fallbacks.append(None)
                else:
                    fallbacks.append(vb.aabb_pick(org, cam.pos, d))

            if box and len(pixels) > 1:
                tally: Dict[str, int] = {}
                aabb_tally: Dict[str, int] = {}
                for h, fb in zip(hits, fallbacks):
                    if h.get("hit"):
                        name, _ = vb.hit_subject_text(org, h)
                        tally.setdefault(name.rsplit(".", 1)[0], 0)
                        tally[name.rsplit(".", 1)[0]] += 1
                    elif fb is not None:
                        aabb_tally[fb[0]] = aabb_tally.get(fb[0], 0) + 1
                    else:
                        tally["nothing"] = tally.get("nothing", 0) + 1
                b = _Block(None)
                share = {k: f"{100.0 * v / len(pixels):.0f}%" for k, v in
                         sorted(tally.items(), key=lambda kv: -kv[1])}
                b.add(f"box[{len(pixels)}rays]", "hits", fdict(share))
                if aabb_tally:
                    ashare = {k: f"{100.0 * v / len(pixels):.0f}%" for k, v in
                              sorted(aabb_tally.items(), key=lambda kv: -kv[1])}
                    b.add(f"box[{len(pixels)}rays]", "overlaps", "~" + fdict(ashare),
                          "AABB fallback for no-collision rays")
                return vb.view_shell(view, origin_txt, b.render(), region_id=rid)

            return vb.build_pick_block(view, rid, list(zip(pixels, hits)), org,
                                       origin_txt, aabb_fallbacks=fallbacks)
        except (BridgeError, ValueError) as e:
            return f"ERROR: {e}"

    # ------------------------------------------------- whole-frame coverage
    # query_view's no-x/y/box mode - the old view_mask tool, folded in R6.

    def _frame_coverage(view: str, got: Dict[str, Any], with_image: bool,
                        grid: int, max_dim: int, image_quality: int) -> Any:
        try:
            cam: Camera = got["camera"]
            rid = got.get("region_id")
            entry = server._store.get(rid) if rid else None
            org = entry["org"] if entry else None

            # mask path: exact per-pixel coverage from the shot's own mask -
            # zero bridge traffic, and the C++ already wrote the id PNG.
            hm = got.get("hitmask")
            if hm and org is not None:
                stats, px_total = vb.mask_subject_stats(hm, org)
                if stats and px_total > 0:
                    shares = {name: st["px"] / float(px_total)
                              for name, st in stats.items()}
                    # Ground is not a clustered subject, so it is absent from
                    # `stats` by construction - without this the coverage table
                    # silently omitted the single biggest thing in most frames
                    # and the remaining shares looked like they summed short.
                    for g in vb.ground_surfaces(hm):
                        shares[g.name] = shares.get(g.name, 0.0) + g.cov
                    shares["sky/void"] = int(hm.get("px_null") or 0) / float(px_total)
                    shares = dict(sorted(shares.items(),
                                         key=lambda kv: -kv[1])[:10])
                    # fully occluded = projects into frame, owns 0 pixels
                    seen, far, _drop = vb.view_inventory(cam, org)
                    occl = [(v.name, 1.0) for v in list(seen) + list(far)
                            if v.name not in stats]
                    mask_path = str(hm.get("image") or "") or None
                    if mask_path and not Path(mask_path).exists():
                        mask_path = None
                    legend: Optional[Dict[str, str]] = None
                    if mask_path:
                        by_asset = vb.mask_assets_of(org)
                        legend = {}
                        for r in (hm.get("actors") or [])[:10]:
                            label = vb.mask_row_label(r, by_asset)
                            legend.setdefault(label, str(r.get("color") or "?"))
                    text = vb.coverage_block(
                        view, shares, (cam.width, cam.height), rid, occl,
                        f"query_view(view={view}, per-pixel)",
                        mask_path if with_image else None,
                        legend if with_image else None, per_pixel=True)
                    if with_image and mask_path:
                        return image_return.result(text, mask_path, int(max_dim),
                                                   int(image_quality), MCPImage)
                    return text

            cols = max(24, min(int(grid), 160))
            rows = max(16, int(round(cols * cam.height / max(cam.width, 1))))
            dirs: List[Tuple[float, float, float]] = []
            for r in range(rows):
                for c in range(cols):
                    dirs.append(cam.screen_to_dir((c + 0.5) * cam.width / cols,
                                                  (r + 0.5) * cam.height / rows))
            data = _rays(cam.pos, dirs, view or "V0", max_dist=20000.0)
            hits = data.get("hits") or []

            labels: List[List[Optional[str]]] = []
            shares: Dict[str, int] = {}
            k = 0
            for r in range(rows):
                row: List[Optional[str]] = []
                for c in range(cols):
                    h = hits[k] if k < len(hits) else {}
                    k += 1
                    if h.get("hit"):
                        name, _ = vb.hit_subject_text(org, h)
                        name = name.rsplit(".", 1)[0]
                    else:
                        name = None
                    row.append(name)
                    key = name or "sky"
                    shares[key] = shares.get(key, 0) + 1
                labels.append(row)
            total = float(rows * cols)
            share_frac = {kk: v / total for kk, v in
                          sorted(shares.items(), key=lambda kv: -kv[1])[:10]}

            # occlusion estimate: projected expectation vs measured mask share
            occl: List[Tuple[str, float]] = []
            if org is not None:
                for s in vb.visible_subjects(cam, org):
                    if s.cov < 0.02:
                        continue
                    actual = share_frac.get(s.name, 0.0)
                    if actual < 0.25 * s.cov:
                        occl.append((s.name, round(1.0 - actual / s.cov, 2)))

            mask_path = None
            legend = None
            if with_image:
                # Stamped stem (see disk_stem), not the bare view id: keeps
                # mask files from colliding across MCP restarts too.
                stem = Path(got["image_path"]).stem
                out = str(Path(got["image_path"]).with_name(f"{stem}_mask.png"))
                legend = viewkit.colorize_mask(labels, out)
                if legend is not None:
                    mask_path = out

            text = vb.coverage_block(view, share_frac, (cols, rows), rid, occl,
                                     f"query_view(view={view}, grid={cols}x{rows})",
                                     mask_path, legend)
            if with_image and mask_path:
                return image_return.result(text, mask_path, int(max_dim),
                                           int(image_quality), MCPImage)
            return text
        except (BridgeError, ValueError) as e:
            return f"ERROR: {e}"

    # ----------------------------------------------------------------- skyline

    @mcp.tool()
    def skyline(view: Optional[str] = None, columns: int = 120,
                az_center: Optional[float] = None, az_span: float = 360.0,
                pitch_min: float = -20.0, pitch_max: float = 45.0,
                max_dist: float = 20000.0, ref: Optional[str] = None) -> str:
        """Silhouette / ridge line as seen from a viewpoint: per-azimuth horizon
        elevation via binary-searched ray sweep (engine ground truth). Returns
        a [bearing, elev]deg polyline + who forms the silhouette. Defaults to
        the full 360; az_center (compass deg) + az_span restrict the sweep.
        Anchors at `view`'s camera, else the live editor camera.
        ref="path.png" additionally compares the sweep against a REFERENCE
        image (concept art, photo): v0 luminance-horizon extraction (~) plus
        shape similarity and where the two silhouettes deviate most."""
        try:
            sid = _next_id("sky", "SKY")
            query: Dict[str, Any] = {
                "op": "skyline", "columns": int(columns),
                "pitch_min": float(pitch_min), "pitch_max": float(pitch_max),
                "max_dist": float(max_dist), "az_span": float(az_span),
            }
            origin_from = "editor camera"
            if view:
                got = _views.get(view)
                if got is None:
                    return (f"ERROR: view {view!r} not cached "
                            f"(views: {', '.join(_views) or 'none'}).")
                cam: Camera = got["camera"]
                query["origin"] = list(cam.pos)
                origin_from = f"camera of {view}"
                if az_center is None and az_span < 360.0:
                    az_center = cam.bearing
            if az_span < 360.0:
                center_b = float(az_center if az_center is not None else 0.0)
                # bearing interval -> UE-yaw sweep start (bearing = 90 - yaw)
                query["az_start"] = _bearing_to_ue_yaw(center_b + az_span / 2.0)

            data = server._bridge.request(query, sid)
            if data.get("status") != "ok":
                return f"ERROR: {data.get('error', 'skyline failed')}"
            sky = vb.skyline_from_wire(data)
            _keep(_skylines, sid, {"sky": sky, "pitch_min": float(pitch_min),
                                   "view": view})
            label = view or sid
            out = vb.build_skyline_block(
                label, sky, float(pitch_min),
                _views.get(view, {}).get("region_id") if view else None,
                f"skyline({origin_from}, {int(columns)} cols, span={fnum(az_span)}°) -> {sid}")
            if ref:
                out += "\n" + _ref_compare(sid, sky, float(pitch_min), ref)
            return out
        except (BridgeError, ValueError) as e:
            return f"ERROR: {e}"
