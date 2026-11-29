"""Capture storage, wire normalization, and region-label resolution.

This leaf module owns the bounded in-process capture cache and raw bridge
round-trip. MCP tool registration and cooked view rendering stay elsewhere.
"""

from __future__ import annotations

import os
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from gsdl.viewblocks import Camera
from mcp_server import nav_grid, viewkit
from mcp_server.bridge import BridgeError

_views: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
_skylines: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
_MAX_KEEP = 8
_counters = {"view": 0, "sky": 0}


def _next_id(kind: str, prefix: str) -> str:
    _counters[kind] += 1
    return f"{prefix}{_counters[kind]}"


# View ids restart from 1 with every MCP process (the counters above live in
# process memory), so a bare id as the on-disk name (captures/V1.png) gets
# overwritten by the NEXT session's first shot - and any debug-panel history
# row holding the old path silently re-points at the new pixels. Every capture
# this process writes therefore carries one per-process stamp.
_FILE_STAMP = time.strftime("%Y%m%d-%H%M%S") + f"-{os.getpid()}"

# Stamped names never collide, so captures/ only grows; keep it bounded the
# way debuglog bounds its archives: once the dir exceeds the budget, oldest
# files (mtime) are dropped first.
_CAPTURES_BUDGET_BYTES = 6 * 1024 ** 3  # 6 GB of capture history


def disk_stem(vid: str) -> str:
    """Wire image_name for a view id - unique across MCP restarts (so files
    never overwrite across sessions). The short vid (V1, G1...) stays the
    AI-facing handle; only the file name is long: V1-20260717-191927-4242."""
    return f"{vid}-{_FILE_STAMP}"


def prune_captures(captures_dir: Path,
                   budget_bytes: Optional[int] = None) -> None:
    """Drop oldest capture PNGs (mtime) until the dir fits the budget.
    Best-effort by design: a file that will not unlink (open in a viewer) is
    skipped and retried on a later capture; errors never fail a shot.
    Annotated/mask siblings written after a shot are swept next time."""
    try:
        files = [(p, p.stat()) for p in captures_dir.glob("*.png") if p.is_file()]
    except OSError:
        return
    total = sum(st.st_size for _, st in files)
    budget = (_CAPTURES_BUDGET_BYTES if budget_bytes is None
              else max(0, int(budget_bytes)))
    if total <= budget:
        return
    files.sort(key=lambda e: e[1].st_mtime)  # oldest first
    for p, st in files:
        if total <= budget:
            break
        try:
            p.unlink()
        except OSError:
            continue
        total -= st.st_size


def _append_tile_note(notes: List[str], cam: Any) -> None:
    """R12-07 改动 1：把「这一张是从哪一块标准 sublevel 上拍的」写进 view notes。

    只在相机落在**已验证的**解析网格里才出声（别的世界返回空标签 -> 一个字不加）。
    `out` 也照说 —— 「相机不在那 64 块地上」本身就是 G02 那类题的答案。
    映射来自 nav_grid 叶模块；永不抛异常：一条注记缺失可以，搞坏一次截图不行。"""
    try:
        tag = nav_grid.tile_tag(list(getattr(cam, "pos", []) or []))
        if not tag:
            return
        if tag == "out":
            notes.append("tile: the camera stands OUTSIDE all 64 standard "
                         f"{nav_grid.GRID_WORLD}_<i>_<j> sublevels (computed from the "
                         "world grid, not from tile bboxes)")
            return
        notes.append(f"tile: this shot is taken from {nav_grid.GRID_WORLD}_{tag} - the "
                     "camera's own grid cell, computed from its coordinate. What is "
                     "IN frame can be on a neighbouring tile; check the subject's own "
                     "coordinate for that")
    except (AttributeError, TypeError, ValueError):
        return


def _append_xray_notes(notes: List[str], data: Dict[str, Any]) -> None:
    """Fold the capture op's xray outcome into the view notes so the model can
    reconcile the image with `sees` (which still projects the hidden geometry -
    occlusion is not applied to the snapshot). Honest about the no-target and
    capped cases."""
    if not data.get("xray"):
        return
    if data.get("xray_note"):
        notes.append(f"xray: {data['xray_note']} (shot is a normal capture)")
        return
    hidden = data.get("xray_hidden") or []
    if not hidden:
        notes.append("xray: nothing between the camera and the target - "
                     "normal capture (the view was already clear)")
        return
    shown = ", ".join(hidden[:8])
    more = f" +{len(hidden) - 8}" if len(hidden) > 8 else ""
    capped = " (capped - raise xray_max for more)" if data.get("xray_capped") else ""
    notes.append(
        f"xray: filmed THROUGH {len(hidden)} occluder(s){capped} - hid {shown}{more} "
        f"for this shot only (restored after); they still appear in `sees` below "
        f"(projection ignores occlusion) - ignore them in the image")


def _keep(store: "OrderedDict[str, Dict[str, Any]]", key: str, entry: Dict[str, Any]) -> None:
    store[key] = entry
    store.move_to_end(key)
    while len(store) > _MAX_KEEP:
        store.popitem(last=False)


def _latest(store: "OrderedDict[str, Dict[str, Any]]") -> Optional[Tuple[str, Dict[str, Any]]]:
    if not store:
        return None
    k = next(reversed(store))
    return k, store[k]


def _bearing_to_ue_yaw(bearing: float) -> float:
    return (90.0 - bearing) % 360.0


def status_summary() -> Dict[str, Any]:
    return {
        "views": list(_views.keys()),
        "skylines": list(_skylines.keys()),
        "pillow": viewkit.PIL_OK,
    }


VIEW_MODES = ("lit", "unlit", "wireframe")
ANNOTATE_MODES = ("auto", "off", "focus", "layout")


def annotate_mode_of(annotate: Any) -> Optional[str]:
    """capture_view's `annotate` -> canonical mode, or None when unknown.

    Accepts the legacy bool (True = the old "box everything" default -> auto,
    False -> off) so callers written against the v1 signature keep working."""
    if isinstance(annotate, bool):
        return "auto" if annotate else "off"
    m = str(annotate or "").strip().lower()
    return m if m in ANNOTATE_MODES else None


def raw_capture(server, vid: str, width: int = 1280, canonical: bool = False,
                view_mode: str = "lit", pose: Optional[List[float]] = None,
                extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """One op=capture round trip -> the raw wire dict (status pre-checked).
    Shared by capture_view and viewport_gist. `pose` is already in WIRE form
    ([x,y,z,ue_yaw,pitch]); `extra` merges additional query fields (xray...).
    Raises BridgeError on a non-ok answer.
    The PNG lands as captures/<disk_stem(vid)>.png (session-unique, see
    _FILE_STAMP) and each shot sweeps the dir against the 1 GB budget."""
    query: Dict[str, Any] = {"op": "capture", "width": int(width),
                             "image_name": disk_stem(vid)}
    if canonical:
        query["canonical"] = True
    if view_mode and view_mode != "lit":
        query["view_mode"] = view_mode
    if pose:
        query["pose"] = list(pose)
    if extra:
        query.update(extra)
    data = server._bridge.request(query, vid)
    if data.get("status") != "ok":
        raise BridgeError(data.get("error", "capture failed"))
    _name_terrain_rows(data)
    exchange = getattr(server._bridge, "exchange_dir", None)  # absent on fakes
    if exchange:
        prune_captures(Path(exchange) / "captures")
    return data


def _name_terrain_rows(data: Dict[str, Any]) -> None:
    """Give the mask's ground rows their human surface words, once, here.

    The C++ emits ``asset="terrain::<layer-code>"``; the word a person reads
    lives in terrain_semantics.csv, which vector_atlas.terrain_query owns. This
    is the single choke point every shot passes through, so translating here
    means the ground is named identically in the view block, in query_view's
    pick/box/coverage answers, in the mask legend, and in the stored subjects -
    instead of each consumer re-deriving it (or, as before, dropping it).

    Best effort by design: without the table the rows keep their raw
    ``terrain::<code>`` and every consumer still shows them, which is the
    honest failure mode. gsdl keys on the structural marker this leaves, so
    the language layer never has to import the pipeline layer."""
    hm = data.get("hitmask")
    if not isinstance(hm, dict):
        return
    rows = hm.get("actors")
    if not rows:
        return
    try:
        from vector_atlas import capture_artifacts
    except Exception:
        return
    capture_artifacts.name_terrain_rows(rows)


def region_entry_for(server, cam: Camera, region: Optional[str]
                     ) -> Tuple[Optional[str], Optional[Dict[str, Any]], List[str]]:
    """Resolve which cached region should label a view; auto-probe a small
    embodied region when nothing covers the camera. Module-level so
    viewport_gist shares the exact resolution rules with capture_view."""
    notes: List[str] = []
    if region:
        entry = server._store.get(region)
        if entry is None:
            notes.append(f"region {region!r} not cached; labels skipped")
        return region, entry, notes
    # LARGEST cached region whose bbox covers the camera (5 m grace) - a
    # wide region knows the distant landmarks a small embodied one misses
    best_rid, best_entry, best_area = None, None, -1.0
    for rid in server._store:
        entry = server._store[rid]
        x0, y0, x1, y1 = entry["snapshot"].region.bbox
        if x0 - 5 <= cam.pos[0] <= x1 + 5 and y0 - 5 <= cam.pos[1] <= y1 + 5:
            area = max(x1 - x0, 0.0) * max(y1 - y0, 0.0)
            if area > best_area:
                best_rid, best_entry, best_area = rid, entry, area
    if best_entry is not None:
        return best_rid, best_entry, notes
    text = server.describe_region(from_camera=True, radius=30.0, level="LoD0")
    if text.startswith("ERROR"):
        notes.append(f"auto-probe for labels failed: {text[:120]}")
        return None, None, notes
    got = server._latest()
    rid = next(reversed(server._store)) if server._store else None
    notes.append(f"auto-probed {rid} (from_camera, r=30m) for subject labels; "
                 "describe a wider region first to label distant landmarks")
    return rid, got, notes
