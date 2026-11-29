"""Mock UE editor for offline demos: answers nm_request.json like the
NeuroMap plugin would, using the office fixture (or a --fixture of choice).

Usage (from Plugins/NeuroMap/Python):
    python tools/mock_ue_responder.py [--project-dir <dir>] [--once] [--fixture <json>]

Then point the MCP server at the same project dir (NEUROMAP_PROJECT_DIR) and
call describe_region - the whole chain runs without an editor.
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import math
import os
import struct
import sys
import time
import zlib
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEFAULT_FIXTURE = HERE.parent / "tests" / "fixtures" / "office_probe.json"

MOCK_CAMERA = {"pos": [3.0, -2.0, 1.7], "yaw": 90.0, "pitch": -10.0,
               "fov_h": 90.0, "width": 640, "height": 360}


def _project_root(start: Path = HERE) -> Path:
    """Resolve the owning UE project without assuming a plugin depth."""
    configured = os.environ.get("NEUROMAP_PROJECT_DIR")
    if configured:
        return Path(configured)
    here = Path(start).resolve()
    for candidate in [here, *here.parents]:
        if any(candidate.glob("*.uproject")):
            return candidate
    raise SystemExit(
        "NeuroMap mock: cannot locate a *.uproject above {}; "
        "pass --project-dir or set NEUROMAP_PROJECT_DIR.".format(here))


def _write_png(path: Path, w: int, h: int, rgb=(90, 120, 90)) -> None:
    """Minimal valid solid-color PNG, stdlib only (mock stays dependency-free)."""
    def chunk(tag: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))
    row = b"\x00" + bytes(rgb) * w
    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    png = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
           + chunk(b"IDAT", zlib.compress(row * h)) + chunk(b"IEND", b""))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(png)


def _write_mask_png(path: Path, w: int, h: int, rows: list) -> None:
    """The mock twin of the C++ id-colour mask: black background (= no proxy,
    sky/void), each row's `box` filled with its `color`. Later rows paint over
    earlier ones, matching the px-sorted wire order closely enough for tests.
    Stdlib only."""
    def chunk(tag: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))
    grid = [bytearray(3 * w) for _ in range(h)]
    for r in rows:
        cs = str(r.get("color") or "")
        box = r.get("box") or [0, 0, -1, -1]
        if len(cs) != 7 or not cs.startswith("#"):
            continue
        rgb = bytes((int(cs[1:3], 16), int(cs[3:5], 16), int(cs[5:7], 16)))
        x0 = max(0, min(int(box[0]), w - 1))
        y0 = max(0, min(int(box[1]), h - 1))
        x1 = max(0, min(int(box[2]), w - 1))
        y1 = max(0, min(int(box[3]), h - 1))
        seg = rgb * (x1 - x0 + 1)
        for y in range(y0, y1 + 1):
            grid[y][3 * x0:3 * (x1 + 1)] = seg
    body = b"".join(b"\x00" + bytes(line) for line in grid)
    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    png = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
           + chunk(b"IDAT", zlib.compress(body)) + chunk(b"IEND", b""))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(png)


def _mock_ray_hit(origin, d, max_dist: float) -> dict:
    """Analytic mock scene: ground plane z=0 + one box x[5..7] y[-1..1] z[0..2]
    (asset SM_MockBox). Enough to exercise pick/mask/skyline offline."""
    best_t, who = None, None
    if d[2] < -1e-9:                                   # ground plane z=0
        t = -origin[2] / d[2]
        if 0.1 <= t <= max_dist:
            best_t, who = t, ("terrain", "Landscape")
    lo, hi = 0.0, max_dist                             # slab test for the box
    box = ((5.0, 7.0), (-1.0, 1.0), (0.0, 2.0))
    ok = True
    for ax in range(3):
        o, dd = origin[ax], d[ax]
        a0, a1 = box[ax]
        if abs(dd) < 1e-12:
            if not (a0 <= o <= a1):
                ok = False
                break
        else:
            t0, t1 = (a0 - o) / dd, (a1 - o) / dd
            if t0 > t1:
                t0, t1 = t1, t0
            lo, hi = max(lo, t0), min(hi, t1)
            if lo > hi:
                ok = False
                break
    if ok and lo >= 0.1 and (best_t is None or lo < best_t):
        best_t, who = lo, ("SM_MockBox", "StaticMesh")
    if best_t is None:
        return {"hit": False}
    p = [round(origin[i] + d[i] * best_t, 2) for i in range(3)]
    return {"hit": True, "pos": p, "dist": round(best_t, 2),
            "actor": who[0], "short": who[0], "class": who[1]}


def _answer_view_op(request: dict, exchange: Path) -> dict:
    query = request.get("query") or {}
    op = query.get("op")
    base = {"schema_version": 1, "status": "ok", "op": op,
            "request_id": request.get("request_id", ""),
            "region_id": request.get("region_id", "")}
    if op == "capture":
        vm = str(query.get("view_mode") or "lit").lower()
        if vm not in ("lit", "unlit", "wireframe"):
            base.update({"status": "error",
                         "error": "capture: view_mode must be one of "
                                  f"[lit, unlit, wireframe]; got '{vm}'"})
            return base
        name = query.get("image_name") or "view"
        w = int(query.get("width", 640))
        h = int(query.get("height", w * 9 // 16))
        img = exchange / "captures" / f"{name}.png"
        _write_png(img, max(w, 8), max(h, 8))
        cam = dict(MOCK_CAMERA)
        cam["width"], cam["height"] = w, h
        if query.get("pose"):
            p = query["pose"]
            cam.update({"pos": p[0:3], "yaw": p[3], "pitch": p[4]})
        # `source` mirrors FNeuroMapView: a pose routes through a transient
        # scene capture, otherwise the active viewport is read back. It is a
        # contract field callers branch on (only the viewport path draws the
        # editor selection outline), so the mock must not flatten it.
        base.update({"image_path": str(img), "camera": cam,
                     "source": "scene_capture" if query.get("pose") else "viewport"})
        if query.get("canonical") or vm != "lit":   # non-lit implies canonical
            base["canonical"] = True
        if vm != "lit":
            base["view_mode"] = vm
            if query.get("pose"):
                base["view_mode_note"] = ("scene-capture path honors show-flag "
                                          "overrides only (best-effort)")
        # deixis pointer: echo the mock selection like the live wire does
        sel_tokens: list = []
        for wsel in _mock_selection:
            if wsel.get("label"):
                sel_tokens.append(wsel["label"])
            if wsel.get("name") and wsel["name"] != wsel.get("label"):
                sel_tokens.append(wsel["name"])
        if sel_tokens:
            base["selected"] = sel_tokens[:16]
            base["selected_count"] = len(_mock_selection)
        # hit-proxy mask: capture v1.3's per-pixel actor identity channel.
        # Tests inject the whole dict via _mock_hitmask (like _mock_selection);
        # the mock only stamps the id-mask PNG next to the capture. A test that
        # leaves it unset gets NO hitmask field = the pre-v1.3 editor, which
        # keeps the projection-only (~) code path honest and covered.
        if query.get("hitmask") and _mock_hitmask is not None:
            hm = json.loads(json.dumps(_mock_hitmask))  # deep copy per answer
            mask_img = exchange / "captures" / f"{name}_hitmask.png"
            _write_mask_png(mask_img, max(w, 8), max(h, 8),
                            hm.get("actors") or [])
            hm.setdefault("image", str(mask_img))
            base["hitmask"] = hm
        if query.get("xray"):
            # analytic xray: SM_MockBox (x5..7 y-1..1 z0..2) occludes a target
            # on its far side. A target east of the box -> box is hidden; an
            # explicit target with no blocker -> nothing hidden.
            target = query.get("xray_target")
            if not target:
                base.update({"xray": True, "xray_note": "no reveal target"})
            else:
                cam_pos = cam["pos"]
                d = [target[k] - cam_pos[k] for k in range(3)]
                seg = math.sqrt(sum(v * v for v in d)) or 1.0
                hit = _mock_ray_hit(cam_pos, [v / seg for v in d], seg)
                hidden = ([hit["short"]] if hit.get("hit")
                          and hit.get("short") == "SM_MockBox" else [])
                base.update({"xray": True, "xray_target": "point",
                             "xray_hidden": hidden, "xray_hidden_count": len(hidden)})
        return base
    if op == "rays":
        max_dist = float(query.get("max_dist", 2000))
        dirs = query.get("dirs") or []
        origins = query.get("origins")
        if origins:
            # batch contract (NeuroMapView.cpp): same dirs from every origin,
            # distances only - null = miss, rows aligned with dirs
            results = []
            for o in origins:
                dists = []
                for d in dirs:
                    h = _mock_ray_hit(o, d, max_dist)
                    dists.append(h.get("dist") if h.get("hit") else None)
                results.append({"origin": [round(float(v), 2) for v in o[:3]],
                                "dists": dists})
            base.update({"n": len(origins) * len(dirs), "results": results})
            return base
        origin = query.get("origin") or [0, 0, 2]
        hits = [_mock_ray_hit(origin, d, max_dist) for d in dirs]
        base.update({"n": len(hits), "hits": hits})
        return base
    if op == "skyline":
        origin = query.get("origin") or [0.0, 0.0, 2.0]
        cols = int(query.get("columns", 120))
        az0 = float(query.get("az_start", 0.0))
        span = float(query.get("az_span", 360.0))
        columns = []
        for i in range(cols):
            az = (az0 + span * (i + 0.5) / cols) % 360.0
            # synthetic hill centered at UE az=90 (bearing N=0)
            elev = 4.0 + 9.0 * math.exp(-((((az - 90 + 180) % 360) - 180) ** 2) / 500.0)
            columns.append({"az": round(az, 1), "elev": round(elev, 1),
                            "dist": 500.0, "who": "terrain"})
        base.update({"origin": origin, "az_start": az0, "az_span": span,
                     "pitch_min": float(query.get("pitch_min", -20)),
                     "pitch_max": float(query.get("pitch_max", 45)),
                     "columns": columns})
        return base
    if op == "scan":
        cell = float(query.get("cell", 100.0))
        base.update({
            "camera_pos": [3.0, -2.0, 1.7],
            "cell": cell, "total_instances": 47, "occupied_cells": 3,
            "cells": [
                {"bbox": [0.0, -100.0, 100.0, 0.0], "center": [50.0, -50.0],
                 "n": 40, "top": {"SM_MockBox": 38, "SM_MockChair": 2}},
                {"bbox": [-100.0, 0.0, 0.0, 100.0], "center": [-50.0, 50.0],
                 "n": 7, "top": {"SM_MockRock": 7}},
            ],
            "world_composition": True, "tiles_total": 3, "tiles_loaded": 1,
            "tiles": [
                {"name": "MockTile_x0_y0", "bbox": [-200.0, -200.0, 200.0, 200.0],
                 "loaded": True, "dist": 0.0, "streaming_dist": 500.0},
                {"name": "MockTile_x1_y0", "bbox": [200.0, -200.0, 600.0, 200.0],
                 "loaded": False, "dist": 197.0, "streaming_dist": 500.0},
                {"name": "MockTile_x0_y1", "bbox": [-200.0, 200.0, 200.0, 600.0],
                 "loaded": False, "dist": 202.0, "streaming_dist": 500.0},
            ],
            "scan_ms": 1.2})
        return base
    if op == "fly_to":
        coord = query.get("coord") or [0.0, 0.0, 2.0]
        load_radius = float(query.get("load_radius", 0.0) or 0.0)
        tile_names = query.get("tile_names") or []
        base.update({
            "camera": {"pos": coord, "yaw": float(query.get("yaw", 0.0)),
                       "pitch": float(query.get("pitch", -15.0))},
            "world_composition": True,
        })
        if tile_names:
            # by-name path (stream_tiles tile_names=...): exact/prefix match
            # against the mock tile set - x1_y0 is loadable, x0_y0 is already
            # loaded (counts as already_loaded), x0_y1 is a second candidate.
            mock_tiles = ["MockTile_x0_y0", "MockTile_x1_y0", "MockTile_x0_y1"]
            matched = [t for t in mock_tiles
                       if any(t == w or t.startswith(w) for w in tile_names)]
            loaded = [t for t in matched if t != "MockTile_x0_y0"]
            base.update({"tiles_in_radius": len(matched),
                         "tiles_already_loaded": len(matched) - len(loaded),
                         "tiles_loaded_now": len(loaded), "tiles_skipped": 0,
                         "loaded": loaded})
        elif load_radius > 0.0:
            # tile-load path (the stream_tiles tool): one new tile streams in
            base.update({"tiles_in_radius": 2, "tiles_already_loaded": 1,
                         "tiles_loaded_now": 1, "tiles_skipped": 0,
                         "loaded": ["MockTile_x1_y0"]})
        else:
            # camera-only (the fly_to tool): no tile loading at all
            base.update({"tiles_in_radius": 0, "tiles_already_loaded": 0,
                         "tiles_loaded_now": 0, "tiles_skipped": 0,
                         "loaded": []})
        base["fly_ms"] = 42.0
        return base
    if op == "nb_endpoint":
        # mock NeuroBrowser as a local server (the real op resolves local/cloud)
        base.update({"base_url": "http://127.0.0.1:8765", "api_key": "",
                     "mode": "local"})
        return base
    if op == "find":
        return _answer_find(query, base)
    if op == "actor_meta":
        return _answer_actor_meta(query, base)
    if op == "select":
        return _answer_select(query, base)
    if op == "los_ring":
        return _answer_los_ring(query, base)
    base.update({"status": "error", "error": f"mock: unknown op {op!r}"})
    return base


# A tiny synthetic asset catalog so the find / actor_meta ops exercise the whole
# chain offline. Coordinates in meters (wire units); tags mimic a project that
# labelled its foliage with biome/season.
_MOCK_WORLD = [
    {"name": "SM_MockBox", "class": "StaticMesh", "at": [6.0, 0.0, 1.0],
     "actor": "SM_MockBox_2", "label": "MockBox", "bound": [2.0, 2.0, 2.0]},
    {"name": "bell_tower01", "class": "StaticMesh", "at": [210.0, 30.0, 0.0],
     "actor": "bell_tower01_7", "label": "Pagoda_Bell", "bound": [8.0, 8.0, 22.0]},
    {"name": "pagoda_small", "class": "StaticMesh", "at": [-120.0, 400.0, 0.0],
     "actor": "pagoda_small_1", "label": "pagoda_small_1", "bound": [4.0, 4.0, 9.0]},
    {"name": "tree_maple04", "class": "Foliage", "at": [12.0, -8.0, 0.0],
     "actor": "InstancedFoliageActor_0", "label": "InstancedFoliageActor",
     "bound": [40.0, 40.0, 8.0], "ism_instances": 42},
    # two SM_Vault instances (far from origin so radius tests ignore them; the
    # name sorts after SM_MockBox so inventory-order tests are unperturbed).
    # The FAR one's label == the asset short name (the exact-label hijack); the
    # NEAR one's label differs. select(at=near) must return the near one - the
    # pin-bug regression fixture.
    {"name": "SM_Vault", "class": "StaticMesh", "at": [400.0, 400.0, 0.0],
     "actor": "SM_Vault_A", "label": "SM_Vault", "bound": [1.0, 1.0, 1.0]},
    {"name": "SM_Vault", "class": "StaticMesh", "at": [410.0, 400.0, 0.0],
     "actor": "SM_Vault_B", "label": "SM_Vault2", "bound": [1.0, 1.0, 1.0]},
]

_mock_selection: list = []  # module state so select/get_selection round-trip offline
_mock_hitmask = None        # tests assign a full wire `hitmask` dict (see capture)
_MOCK_CATALOG = {
    "tree_maple04": {
        "class": "Foliage", "count": 42, "lod_count": 4, "bound": [1.2, 1.2, 3.4],
        "materials": ["MI_Tree_Maple"],
        "color": {"rgb": [0.6, 0.12, 0.1], "hex": "#991F1A", "param": "BaseColor"},
        "level": {"name": "Panjin_x2_y3", "count": 42, "streaming_dist": 3000.0},
        "tags": ["biome:forest", "season:autumn"]},
    "bell_tower01": {
        "class": "StaticMesh", "count": 2, "lod_count": 3, "bound": [8.0, 8.0, 22.0],
        "materials": ["M_Pagoda"], "color": None,
        "level": {"name": "Panjin_x1_y1", "count": 2}, "tags": []},
}


def _wrap(pat: str) -> str:
    p = str(pat).lower()
    return p if any(c in p for c in "*?[") else f"*{p}*"


def _answer_find(query: dict, base: dict) -> dict:
    pat = _wrap(query.get("class", ""))
    radius = query.get("radius")
    anchor = (query.get("anchor") or [0.0, 0.0])[:2]
    ax, ay = float(anchor[0]), float(anchor[1])
    hits, by_asset = [], {}
    for w in _MOCK_WORLD:
        # haystack mirrors C++ find: short + class label + unique actor name
        # (empty for ISM/foliage instances, which are not actors)
        act = "" if w.get("ism_instances") else str(w.get("actor") or "")
        if not fnmatch.fnmatch(f"{w['name']} {w['class']} {act}".lower(), pat):
            continue
        dist = round(math.hypot(w["at"][0] - ax, w["at"][1] - ay), 1)
        if radius is not None and dist > float(radius):
            continue
        hit = {"name": w["name"], "class": w["class"], "at": w["at"], "dist": dist}
        if w.get("actor") and not w.get("ism_instances"):
            hit["actor"] = w["actor"]   # unique owning-actor name (not for ISM)
        hits.append(hit)
        by_asset[w["name"]] = by_asset.get(w["name"], 0) + 1
    hits.sort(key=lambda h: h["dist"])
    limit = int(query.get("limit", 60))
    base.update({
        "class": query.get("class", ""), "from_camera": bool(query.get("from_camera")),
        "anchor": [ax, ay], "total_matched": len(hits),
        "returned": min(limit, len(hits)), "by_asset": by_asset,
        "hits": hits[:limit], "find_ms": 2.0})
    if radius is not None:
        base["radius"] = float(radius)
    return base


def _answer_actor_meta(query: dict, base: dict) -> dict:
    pat = _wrap(query.get("name", ""))
    assets, levels, tags, instances = [], {}, set(), 0
    for short, meta in _MOCK_CATALOG.items():
        if not fnmatch.fnmatch(short.lower(), pat):
            continue
        a = {"asset": short, "asset_path": f"/Game/Meshes/{short}.{short}",
             "class": meta["class"], "count": meta["count"],
             "lod_count": meta["lod_count"], "bound": meta["bound"],
             "materials": meta["materials"]}
        if meta.get("color"):
            a["color"] = meta["color"]
        assets.append(a)
        instances += meta["count"]
        lv = meta["level"]
        L = levels.setdefault(lv["name"], {"name": lv["name"], "count": 0})
        L["count"] += lv["count"]
        if "streaming_dist" in lv:
            L["streaming_dist"] = lv["streaming_dist"]
        tags.update(meta["tags"])
    biome = season = None
    for t in tags:
        k, _, v = t.partition(":")
        if k.lower() == "biome" and not biome:
            biome = v
        elif k.lower() == "season" and not season:
            season = v
    base.update({
        "name": query.get("name", ""), "match_instances": instances,
        "asset_count": len(assets), "assets": assets,
        "levels": list(levels.values()), "tags": sorted(tags), "meta_ms": 1.5})
    if biome:
        base["biome"] = biome
    if season:
        base["season"] = season
    return base


def _mock_actor_record(w: dict) -> dict:
    rec = {"actor": w["actor"], "label": w["label"], "asset": w["name"],
           "asset_path": f"/Game/Meshes/{w['name']}", "class": w["class"],
           "level": "MockTile_x0_y0", "at": list(w["at"]),
           "bound": list(w["bound"]),
           "bound_center": [w["at"][0], w["at"][1],
                            w["at"][2] + w["bound"][2] * 0.5]}
    if w.get("ism_instances"):
        rec["ism_instances"] = w["ism_instances"]
    return rec


def _answer_select(query: dict, base: dict) -> dict:
    """Mirrors FNeuroMapSelect::Select: exact actor name > exact label >
    asset-short wildcard nearest to `at`; apply=True mutates the module-level
    mock selection so get_selection round-trips offline."""
    global _mock_selection
    if "names" not in query:
        base.update({"mode": "current",
                     "actors": [_mock_actor_record(w) for w in _mock_selection],
                     "selection_total": len(_mock_selection), "select_ms": 0.5})
        return base
    apply = query.get("apply", True)
    limit = int(query.get("limit", 1))
    at = query.get("at")
    chosen, not_found = [], []
    for raw in query.get("names") or []:
        token = str(raw).strip()
        if not token:
            continue
        low = token.lower()
        pat = _wrap(token)
        exact = [w for w in _MOCK_WORLD if w["actor"].lower() == low]
        if exact:
            picks = exact[:1]                    # unique actor name wins (at ignored)
        elif at:
            # `at` authoritative: merge label + asset matches, nearest to at
            merged = [w for w in _MOCK_WORLD
                      if w["label"].lower() == low or fnmatch.fnmatch(w["name"].lower(), pat)]
            merged.sort(key=lambda w: math.dist(w["at"], at))
            picks = merged[:limit]
        else:
            byl = [w for w in _MOCK_WORLD if w["label"].lower() == low]
            picks = (byl or [w for w in _MOCK_WORLD
                             if fnmatch.fnmatch(w["name"].lower(), pat)])[:limit]
        if picks:
            for w in picks:
                if w not in chosen:
                    chosen.append(w)
        else:
            not_found.append(token)
    if apply:
        if not query.get("append"):
            _mock_selection = []
        for w in chosen:
            if w not in _mock_selection:
                _mock_selection.append(w)
    base.update({"mode": "applied" if apply else "resolved",
                 "append": bool(query.get("append")),
                 "actors": [_mock_actor_record(w) for w in chosen],
                 "selection_total": len(_mock_selection if apply else chosen),
                 "select_ms": 0.7})
    if not_found:
        base["not_found"] = not_found
    return base


def _answer_los_ring(query: dict, base: dict) -> dict:
    """Segment tests against the same analytic scene as _mock_ray_hit (ground
    plane z=0 + SM_MockBox slab), honouring `ignore` - enough to exercise the
    focus_on_asset ring offline: candidates behind the box read blocked.
    Mirrors los_ring v1.1: `samples`>1 with a usable `bound` traces the bound
    centre + 8 corners (0.9 shrink) per candidate and reports `clear_frac`;
    otherwise the classic single centre ray."""
    target = [float(v) for v in (query.get("target") or [0.0, 0.0, 1.0])]
    ignore = {str(s).lower() for s in (query.get("ignore") or [])}
    bound = [float(v) for v in (query.get("bound") or [])[:3]]
    pts = [list(target)]
    if float(query.get("samples", 1) or 1) > 1 and len(bound) == 3 and any(bound):
        hx, hy, hz = (bound[0] * 0.5 * 0.9, bound[1] * 0.5 * 0.9,
                      bound[2] * 0.5 * 0.9)
        for sx in (-1, 1):
            for sy in (-1, 1):
                for sz in (-1, 1):
                    pts.append([target[0] + sx * hx, target[1] + sy * hy,
                                target[2] + sz * hz])
    results, clear_count = [], 0
    for i, cand in enumerate(query.get("candidates") or []):
        c = [float(v) for v in cand]
        seg = math.dist(target, c)
        entry = {"i": i, "dist": round(seg, 2)}
        rays_clear, votes = 0, {}
        center_clear_dist = seg
        for s, pt in enumerate(pts):
            d0 = math.dist(pt, c)
            hit = {"hit": False}
            if d0 > 1e-6:
                d = [(c[k] - pt[k]) / d0 for k in range(3)]
                hit = _mock_ray_hit(pt, d, d0)
                if hit.get("hit") and hit.get("actor", "").lower() in ignore:
                    hit = {"hit": False}
            if not hit.get("hit"):
                rays_clear += 1
                continue
            key = (hit.get("short", "?"), hit.get("actor", "?"))
            votes[key] = votes.get(key, 0) + 1
            if s == 0:
                center_clear_dist = float(hit["dist"])
        all_clear = rays_clear == len(pts)
        entry.update({"clear": all_clear,
                      "clear_dist": round(center_clear_dist, 2)})
        if len(pts) > 1:
            entry.update({"clear_frac": round(rays_clear / len(pts), 2),
                          "rays": len(pts)})
        if all_clear:
            clear_count += 1
        else:
            top = max(votes.items(), key=lambda kv: kv[1])[0]
            entry.update({"blocker": top[0], "blocker_actor": top[1]})
        results.append(entry)
    base.update({"target": target, "candidates": len(results),
                 "clear_count": clear_count, "samples": len(pts),
                 "results": results, "los_ms": 0.9})
    return base


def answer(request: dict, fixture: dict, exchange: Path = None) -> dict:
    query = request.get("query") or {}
    if query.get("op") in ("capture", "rays", "skyline", "scan", "fly_to",
                           "find", "actor_meta", "select", "los_ring",
                           "nb_endpoint"):
        return _answer_view_op(request, exchange or Path("."))
    response = json.loads(json.dumps(fixture))  # deep copy
    response["request_id"] = request.get("request_id", "")
    response["region_id"] = request.get("region_id", "R1")
    if query.get("from_camera"):
        response["viewpoint"] = {"pos": [3.0, -2.0, 1.7], "yaw": 90.0, "pitch": -10.0}
    return response


def serve(exchange: Path, fixture: dict, once: bool) -> None:
    exchange.mkdir(parents=True, exist_ok=True)
    req_path = exchange / "nm_request.json"
    resp_path = exchange / "nm_response.json"
    print(f"[mock-ue] watching {exchange} (ctrl-c to stop)")
    while True:
        if req_path.exists():
            try:
                request = json.loads(req_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                time.sleep(0.05)
                continue
            req_path.unlink(missing_ok=True)
            response = answer(request, fixture, exchange)
            tmp = resp_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(response, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, resp_path)
            print(f"[mock-ue] answered request {response['request_id'][:8]} "
                  f"region={response['region_id']}")
            if once:
                return
        time.sleep(0.1)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--project-dir", default=None,
                    help="project root (default: this plugin's project)")
    ap.add_argument("--fixture", default=str(DEFAULT_FIXTURE))
    ap.add_argument("--once", action="store_true")
    args = ap.parse_args()

    project = Path(args.project_dir) if args.project_dir else _project_root()
    fixture = json.loads(Path(args.fixture).read_text(encoding="utf-8"))
    try:
        serve(project / "Saved" / "NeuroMap", fixture, args.once)
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
