"""Pure wire-response to GSDL text cooking for navigation tools."""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from gsdl import viewblocks as vb
from gsdl.encoder import _Block, fdict, fnum
from gsdl.vocab import yaw_to_bearing
from mcp_server.nav_camera import FRAGMENT_MIN_M, VERIFY_MIN_VISIBLE
from mcp_server.nav_grid import grid_note, grid_of, parse_tile, tile_tag
from mcp_server.nav_scope import _name_list, radius_futility_lines

def _fbbox(bb: List[float]) -> str:
    return f"[{fnum(bb[0])}..{fnum(bb[2])}, {fnum(bb[1])}..{fnum(bb[3])}]m"


def _fdims(dims: List[float]) -> str:
    return "[" + "×".join(fnum(v) for v in dims) + "]m"


def _fvec_m(xyz: List[float]) -> str:
    return "[" + ", ".join(fnum(v) for v in xyz) + "]m"
# ------------------------------------------------------------------ cook: scan

def cook_scan_text(data: Dict[str, Any], sid: str, origin: str,
                   cov: Optional[Dict[str, Any]] = None,
                   world: str = "", detail_tiles: int = 8) -> str:
    """`cov` = the coverage snapshot built from this same wire dict (see
    coverage_from_scan). It carries the COMPLETE standard-tile roster of one
    world, which the wire's nearest-128 window cannot: R12-01 F02 read the
    truncated window as the whole world and answered "24 standard tiles" for a
    world that has 64. So the roster block is world-scoped and states its own
    truncation; `detail_tiles` caps the per-tile bbox rows (the roster above
    them already names every tile, and stream_tiles takes names)."""
    b = _Block(None)
    total = int(data.get("total_instances", 0))
    b.add(sid, "total", str(total), "loaded instances only")
    b.add(sid, "grid",
          fdict({"cell": f"{fnum(data.get('cell', 0))}m",
                 "occupied": str(data.get("occupied_cells", 0))}))

    for cell in data.get("cells") or []:
        bb = cell.get("bbox") or [0, 0, 0, 0]
        top = cell.get("top") or {}
        val = {"bbox": _fbbox(bb), "n": str(cell.get("n", 0))}
        if top:
            val["top"] = fdict({k: str(v) for k, v in top.items()})
        b.add(sid, "dense_at", fdict(val))

    body = b.render()

    tiles = data.get("tiles") or []
    if data.get("world_composition"):
        w = world or (cov or {}).get("world") or ""
        std = list((cov or {}).get("std") or [])
        std_loaded = list((cov or {}).get("std_loaded") or [])
        std_unloaded = list((cov or {}).get("std_unloaded") or [])
        # Grid indices, not full names: `0_3, 1_0, ...` says the same thing as
        # 64 `Heightmap_x2_y2_0_3` rows for a fraction of the context, and the
        # footnote right below spells out how to rebuild a full name.
        def _ij(names: List[str]) -> str:
            out = []
            for n in names:
                p = parse_tile(n)
                out.append(f"{p[1]}_{p[2]}" if p else n)
            return ", ".join(out)

        tb = _Block(f"sublevels of {w}" if w else "World Composition sublevels")
        if w and std:
            tb.add(sid, "sublevels",
                   fdict({"world": w, "standard": str(len(std)),
                          "loaded": str(len(std_loaded)),
                          "unloaded": str(len(std_unloaded))}))
            if std_loaded:
                tb.add(sid, "loaded", _ij(std_loaded))
            if std_unloaded:
                tb.add(sid, "unloaded", _ij(std_unloaded))
        else:
            tb.add(sid, "sublevels",
                   fdict({"total": str(data.get("tiles_total", 0)),
                          "loaded": str(data.get("tiles_loaded", 0))}))

        # nearest-first bbox rows, for fly_to / stream_tiles(center=...). Scoped
        # to the world in question so a range-limited query never gets another
        # world's `_dixia`/`_yincang` levels mixed into its answer.
        shown = [t for t in tiles
                 if not w or (parse_tile(str(t.get("name") or "")) or ("",))[0] == w]
        for t in shown[:max(0, int(detail_tiles))]:
            val = {"loaded": "true" if t.get("loaded") else "false"}
            if t.get("bbox"):
                val["bbox"] = _fbbox(t["bbox"])
            if t.get("dist") is not None:
                val["dist"] = f"{fnum(t['dist'])}m"
            if t.get("streaming_dist") is not None:
                val["streams_at"] = f"{fnum(t['streaming_dist'])}m"
            tb.add(sid, "tile", f"{t.get('name', '?')} " + fdict(val))
        body.append("")
        body.extend(tb.render())

        if w and std:
            eg = (std_unloaded or std)[0]
            body.append(f"  # a tile name is {w}_<i>_<j> (the indices listed above), "
                        f'e.g. stream_tiles(tile_names=["{eg}"]) loads one')
            # R12-07 改动 1：这里是 C01 看门狗的犯罪现场 —— 模型拿上面那些 bbox
            # 判「[-1180, 405] 属于哪一块」，而 bbox 是关卡**内容**的包围盒
            # （C++ TileWorldBounds = Info.Bounds.ShiftBy(AbsolutePosition)），
            # 被越界 actor 撑爆且互相交叠，它在这上面兜圈到被杀。
            # 触发判据：真的打印了 tile bbox 行 + 这个世界的解析网格已验证。
            if grid_of(w) and any(t.get("bbox") for t in shown[:max(0, int(detail_tiles))]):
                body.append("  # ⚠ the `bbox` above is that sublevel's CONTENT extent, not "
                            "its grid cell - one out-of-place actor stretches it for "
                            "kilometres and neighbouring bboxes OVERLAP. Do NOT use bbox "
                            "to decide which tile a coordinate belongs to.")
                body.extend(grid_note(tagged=1, world=w))
            if len(shown) > max(0, int(detail_tiles)):
                body.append(f"  # bbox rows: showing the {min(len(shown), max(0, int(detail_tiles)))} "
                            f"nearest of {len(shown)} {w} tiles in this scan "
                            "(raise max_tiles) - the loaded/unloaded roster above is complete")
            if (cov or {}).get("roster_from_disk"):
                body.append(f"  # the {len(std)} standard tiles come from this world's level "
                            "folder, so that count is COMPLETE; `_dixia`/`_yincang`/`_teshu` "
                            "specials live elsewhere and are NOT standard tiles")
            else:
                body.append("  # roster read from this scan's tile window, which the server "
                            "TRUNCATES - the standard-tile count may be short; pass "
                            f'world="{w}" or raise max_tiles')
            unseen = int((cov or {}).get("loaded_unseen") or 0)
            if unseen:
                body.append(f"  # caveat: {unseen} loaded sublevel(s) project-wide fell outside "
                            "this scan's nearest-128 tile window, so at most that many of the "
                            "`unloaded` entries above could actually be loaded")
            specials = list((cov or {}).get("special_loaded") or [])
            if specials:
                body.append(f"  # also loaded, not standard tiles: {_name_list(specials, 6)}")
            body.append(f"  # project-wide there are {data.get('tiles_total', 0)} streaming "
                        f"sublevels across ALL worlds ({data.get('tiles_loaded', 0)} loaded); "
                        f'the counts above are scoped to {w} - pass world="Heightmap_x1_y3" '
                        "to scope elsewhere")
        elif int(data.get("tiles_total", 0)) > len(tiles):
            body.append(f"  # tile list TRUNCATED: showing {len(tiles)} of "
                        f"{data.get('tiles_total', 0)} sublevels (nearest first) - "
                        'pass world="Heightmap_x2_y2" to scope the roster to one world')
        if int(data.get("tiles_total", 0)) > int(data.get("tiles_loaded", 0)):
            body.append("  # unloaded tiles contribute 0 to dense_at and are invisible to "
                        "describe_region / find_by_class / semantic_search until "
                        "stream_tiles(tile_names=[...]) streams them in")
    elif tiles:
        tb = _Block("streaming sublevels")
        for t in tiles:
            tb.add(sid, "tile",
                   f"{t.get('name', '?')} " + fdict({"loaded": "true" if t.get("loaded") else "false"}))
        body.append("")
        body.extend(tb.render())

    if total == 0:
        body.append("  # nothing loaded anywhere - open a level, or fly_to an unloaded tile above")

    return vb.view_shell(sid, origin, body, source="scan", kind="scan")


# ---------------------------------------------------------------- cook: fly_to

def cook_fly_text(data: Dict[str, Any], fid: str, origin: str,
                  warn: str = "") -> str:
    """Pure cook for fly_to. `warn` is the optional occlusion heads-up (the
    last framed/selected target is mostly blocked from the new pose)."""
    b = _Block(None)
    cam = data.get("camera") or {}
    pos = cam.get("pos") or [0, 0, 0]
    # R12-07 改动 1：G02 拍错块的犯罪现场之一 —— 「我现在站在哪一块地上」此前
    # 只能靠模型拿 bbox 现推（它推成 4_4，实际相机在 2_3）。相机位是本来就要打印
    # 的坐标，贴一个 ~11 字符的 tile 就把这一步变成读数。
    tag = tile_tag(pos)
    b.add(fid, "camera_at",
          f"[{fnum(pos[0])}, {fnum(pos[1])}, {fnum(pos[2])}]m "
          f"@ yaw={fnum(yaw_to_bearing(float(cam.get('yaw', 0.0))))}° "
          f"pitch={fnum(float(cam.get('pitch', 0.0)))}°"
          + (f" {{tile: {tag}}}" if tag else ""),
          "yaw = compass bearing")
    body = b.render()
    # fly_to is camera-only by design. A tile block only appears if a legacy
    # response carried loading data (loaded_now / skipped / in_radius > 0);
    # normal fly_to responses have none, and stream_tiles owns that output.
    loaded_now = int(data.get("tiles_loaded_now", 0))
    skipped = int(data.get("tiles_skipped", 0))
    in_radius = int(data.get("tiles_in_radius", 0))
    if data.get("world_composition") and (loaded_now or skipped or in_radius):
        b.add(fid, "tiles", fdict({
            "in_radius": str(in_radius),
            "already_loaded": str(data.get("tiles_already_loaded", 0)),
            "loaded_now": str(loaded_now),
            "skipped": str(skipped),
        }))
        body = b.render()
        loaded = [str(v) for v in (data.get("loaded") or [])]
        if loaded:
            body.append(f"  # loaded now: {', '.join(loaded)}")
        if skipped > 0:
            body.append("  # some tiles skipped (cap/budget) - use stream_tiles again to continue")
    if warn:
        body.append(f"  # heads-up: {warn}")
    body.append("  # camera-only move - use stream_tiles to load tiles, "
                "then describe_region(from_camera=true, radius=...) or capture_view()")
    body.extend(grid_note(tagged=1 if tag else 0))
    return vb.view_shell(fid, origin, body, source="fly_to")


# ----------------------------------------------------------- cook: stream_tiles

def cook_stream_text(data: Dict[str, Any], sid: str, origin: str,
                    by_name: bool = False,
                    cov: Optional[Dict[str, Any]] = None,
                    extra: Optional[List[str]] = None) -> str:
    """`cov` = the coverage snapshot grabbed BEFORE this load invalidated it
    (R12-05 改动 3 uses it for a real tile name in the radius footnote; None is
    fine, the footnote then falls back to scan_density).
    `extra` = R12-09 加载预算的自曝行（cook_budget_lines 的产物），贴在
    「loaded now」之后、逃生通道之前——先说卸了什么，再说下一步怎么走。"""
    b = _Block(None)
    cam = data.get("camera") or {}
    pos = cam.get("pos") or [0, 0, 0]
    b.add(sid, "camera_now",
          f"[{fnum(pos[0])}, {fnum(pos[1])}, {fnum(pos[2])}]m",
          "moved to the load center")
    if data.get("world_composition"):
        b.add(sid, "tiles", fdict({
            "in_radius": str(data.get("tiles_in_radius", 0)),
            "already_loaded": str(data.get("tiles_already_loaded", 0)),
            "loaded_now": str(data.get("tiles_loaded_now", 0)),
            "skipped": str(data.get("tiles_skipped", 0)),
        }))
    body = b.render()
    loaded = [str(v) for v in (data.get("loaded") or [])]
    if loaded:
        body.append(f"  # loaded now: {', '.join(loaded)}")
    if int(data.get("tiles_skipped", 0)) > 0:
        body.append("  # some tiles skipped (cap/budget) - call stream_tiles again to continue")
    if not loaded and int(data.get("tiles_loaded_now", 0)) == 0:
        if by_name:
            body.append("  # nothing new loaded for those tile name(s) - already loaded, "
                        "no match, or the name is off; get exact names from actor_meta's "
                        "in_level or scan_density's tile list")
        else:
            body.append("  # nothing new loaded (already loaded, or no tiles in radius) - "
                        "raise radius, or check tile bboxes with scan_density")
    if extra:
        body.extend(extra)
    if not by_name:
        body.extend(radius_futility_lines(data, cov))
    body.append("  # follow with describe_region(from_camera=true, radius=...) or find_by_class")
    return vb.view_shell(sid, origin, body, source="stream_tiles", kind="stream")


# ------------------------------------------------------------- cook: focus_on_asset

def cook_focus_text(gid: str, name: str, target_name: str,
                    target: Optional[List[float]], bound: Optional[List[float]],
                    cam: Optional[List[float]], view: str, fov: float,
                    asset_path: Optional[str], total_hits: int, idx: int,
                    flydata: Optional[Dict[str, Any]], origin: str,
                    no_hit: bool = False, no_hit_hint: str = "",
                    sel: Optional[Dict[str, Any]] = None,
                    probe: Optional[Dict[str, Any]] = None,
                    degrade: str = "", verify: Optional[Dict[str, Any]] = None,
                    probe_skipped: str = "",
                    ameta_note: Optional[List[str]] = None,
                    anom_note: Optional[List[str]] = None) -> str:
    """Pure cook for focus_on_asset. `no_hit=True` renders the 0-match dead-end
    with a next step (the find/actor_meta reverse-probe signpost) instead of a
    camera block. `bound` may be None (skeletal mesh / not loaded) - the camera
    distance is then a guess and the cook says so. `probe` is pick_candidate's
    info dict (LOS ring outcome - deviations / partial views / pull-ins /
    all-blocked are said IN BAND, never silently delivered as a photo of a
    wall); `verify` is the post-landing mask measurement (the final arbiter:
    rays are collision truth, the hit-proxy mask is render truth); `sel` is the
    selected instance record (outline visible in captures); `degrade` is a
    one-line reason when the deixis ops are unavailable (old DLL);
    `probe_skipped` is the occlusion='allow' notice; `ameta_note` is
    actor_meta_hint()'s copyable size one-liner (R12-04 改动 B, usually empty);
    `anom_note` is anomaly_hint()'s copyable find_anomalies call (R12-07 改动 3,
    B 档：本会话已经在逐个 focus 眼看了)."""
    b = _Block(None)
    if no_hit:
        b.add(gid, "focused_on", fdict({"name": name, "hits": "0"}))
        body = b.render()
        body.append(f"  # 0 loaded instance of {name!r} - searched LOADED content only")
        if no_hit_hint:
            body.append(f"  # {no_hit_hint}")
        else:
            body.append("  # scan_density to find where content is, stream_tiles to stream "
                        "the tile in, then focus_on_asset again; or search_subjects for a "
                        "display-name hit")
        return vb.view_shell(gid, origin, body, source="focus_on_asset", kind="focus")

    b.add(gid, "focused_on",
          fdict({"name": target_name, "nth": str(idx), "of": str(total_hits)}))
    if bound:
        b.add(gid, "bound", _fdims(bound))
        mindim = min(float(v) for v in bound)
        if mindim < FRAGMENT_MIN_M:
            b.add(gid, "fragment?", f"~{fnum(mindim)}m min dim",
                  "likely a shard/fragment/part, not a whole asset - verify with "
                  "NeuroBrowser asset_thumbnail before filming")
    # R12-07 改动 1：G02 的主战场。「我把相机架在哪一块地上 / 那个城门在哪一块地上」
    # 是这道题的判分口径本身，此前两处都得靠模型现推 bbox。target 的 tile 才是
    # 「拍的是哪一块」的答案（相机常常站在隔壁块上往这边看），所以两个都贴。
    cam_tag, tgt_tag = tile_tag(cam), tile_tag(target)
    b.add(gid, "camera_at", (_fvec_m(cam) if cam else "?")
          + (f" {{tile: {cam_tag}}}" if cam_tag else ""),
          f"view={view} fov={fnum(fov)}° - aimed at the target")
    if target and tgt_tag:
        b.add(gid, "target_at", _fvec_m(target) + f" {{tile: {tgt_tag}}}",
              "which sublevel the TARGET stands in (the camera may be on a "
              "neighbouring tile looking across)")
    if probe:
        off = float(probe.get("az_off", 0.0) or 0.0)
        rays = int(probe.get("rays", 1) or 1)
        frac0 = probe.get("frac0")
        if probe.get("clear") and not probe.get("deviated"):
            rays_note = f", {rays}/{rays} sight-lines" if rays > 1 else ""
            b.add(gid, "view_probe",
                  f"requested {view} is clear "
                  f"({probe.get('tried', 0)} dirs checked{rays_note})")
        elif probe.get("clear"):
            if frac0 and rays > 1:
                why = (f"requested {view} only "
                       f"{int(round(float(frac0) * rays))}/{rays} sight-lines clear "
                       f"(blocker: {probe.get('blocker0') or 'geometry'}) - "
                       "picked a fully clear direction")
            else:
                why = (f"requested {view} blocked by "
                       f"{probe.get('blocker0') or 'geometry'} - picked a clear direction")
            b.add(gid, "view_probe", f"az {off:+.0f}° from {view} used", why)
        elif probe.get("pulled"):
            b.add(gid, "view_probe",
                  f"camera pulled in to {fnum(probe.get('pull_dist', 0.0))}m",
                  f"{probe.get('blocker') or 'geometry'} sits just behind the camera; "
                  "the shot is closer than the ideal framing")
        elif "picked" in probe:
            n_clear = int(round(float(probe.get("clear_frac", 0.0) or 0.0) * rays))
            b.add(gid, "view_probe",
                  f"az {off:+.0f}° from {view}, best partial view",
                  f"no fully clear direction ({probe.get('tried', 0)} probed) - "
                  f"{n_clear}/{rays} sight-lines clear, rest blocked by "
                  f"{probe.get('blocker') or 'geometry'}")
    if verify and not verify.get("unavailable"):
        share = float(verify.get("share", 0.0) or 0.0)
        n_poses = len(verify.get("poses") or []) or 1
        pose_note = f"; settled on pose {int(verify.get('picked', 0)) + 1}/{n_poses}" \
            if n_poses > 1 else ""
        grade = "" if verify.get("passed") else " - LOW"
        b.add(gid, "visibility", f"{share * 100:.1f}% of frame{grade}",
              "mask-measured after landing (hit-proxy, occlusion applied)"
              + pose_note)
    if sel:
        b.add(gid, "selected", str(sel.get("actor", target_name)),
              "UE selection outline - visible in viewport captures + World Outliner")
        if sel.get("ism_instances"):
            b.add(gid, "selected_note",
                  f"instanced mesh - the whole ISM actor is selected "
                  f"({sel['ism_instances']} instances), single instances aren't actors")
    body = b.render()
    if probe and not probe.get("clear") and not probe.get("pulled") \
            and "picked" not in probe:
        body.append(f"  # WARNING: all {probe.get('tried', 0)} probe directions blocked "
                    f"within {fnum(probe.get('max_clear', 0.0))}m - target likely enclosed "
                    f"(first blocker: {probe.get('blocker0') or '?'}); the shot may show "
                    "the blocker instead. query_view(0.5,0.5) after capture to confirm, "
                    "or try the next instance (nth=+1)")
    if verify:
        if verify.get("unavailable"):
            body.append(f"  # visibility not verified - {verify['unavailable']}")
        elif not verify.get("passed"):
            share = float(verify.get("share", 0.0) or 0.0)
            n_poses = len(verify.get("poses") or []) or 1
            body.append(
                f"  # WARNING: target largely hidden at every verified pose - best "
                f"{share * 100:.1f}% of frame across {n_poses} pose(s) "
                f"(min_visible={float(verify.get('min', VERIFY_MIN_VISIBLE)) * 100:.0f}%). "
                "It may be embedded/enclosed where no unoccluded view EXISTS. Options: "
                "capture_view(xray=true) draws it through geometry; "
                "focus_on_asset(..., occlusion='allow') films the blocked view as-is; "
                "min_visible=0 accepts any sliver")
    if probe_skipped:
        body.append(f"  # {probe_skipped}")
    body.append(f"  # capture_view() to film it now (camera framed on {target_name}); "
                "tweak with fly_to if the framing is off")
    # R12-04 改动 B：这里刚好握着一个真实资产名（而且上面多半已经打印了 bound）——
    # 把「bound 就是尺寸/高度」和一条可照抄的 actor_meta 调用一起给出去。
    # 去重带会话状态，所以由注册点算好递进来，cook 保持纯函数。
    body.extend(ameta_note or [])
    if asset_path:
        from mcp_server.meta_tools import _package_path
        body.append(f"  # preview first: NeuroBrowser asset_thumbnail("
                    f"{_package_path(asset_path)!r})")
    if not bound:
        body.append("  # no bound resolved for the instance (no mesh components) - camera "
                    "distance is a guess; adjust fly_to if too far or too close")
    if degrade:
        body.append(f"  # {degrade}")
    body.extend(anom_note or [])
    body.extend(grid_note(tagged=1 if (cam_tag or tgt_tag) else 0))
    return vb.view_shell(gid, origin, body, source="focus_on_asset", kind="focus")


def cook_select_text(sid: str, data: Dict[str, Any], origin: str,
                     ameta_note: Optional[List[str]] = None) -> str:
    """Pure cook for select_actors / get_selection (op=select responses).
    mode=current reads back the USER's selection (their pointing finger);
    applied/resolved report what we just pointed at. Dead ends carry a next
    step (not_found -> find_by_class; empty selection -> ask the user).
    `ameta_note` is actor_meta_hint()'s copyable size one-liner (R12-04 改动 B):
    R12-03 的 D02 正是在这条路上绕的圈——它拿 select_actors + get_selection 当
    actor_meta 的两步替代品（10,215 字符），而 actor_meta 全题零调用。"""
    mode = str(data.get("mode", "applied"))
    actors = data.get("actors") or []
    b = _Block(None)
    verb = {"current": "selection", "resolved": "resolved"}.get(mode, "selected")
    b.add(sid, verb, fdict({"actors": str(len(actors)),
                            "total": str(int(data.get("selection_total", len(actors))))}))
    tagged_sel = 0
    for rec in actors[:20]:
        info: Dict[str, str] = {}
        if rec.get("label") and rec.get("label") != rec.get("actor"):
            info["label"] = str(rec["label"])
        if rec.get("asset"):
            info["asset"] = str(rec["asset"])
        if rec.get("at"):
            info["at"] = _fvec_m([float(v) for v in rec["at"]])
            # R12-07 改动 1：这里 `level` 是**存盘归属**（权威），`tile` 是**物理
            # 位置**落在哪一格。题库判分口径两者都算，而它们可以不一样（一个越界
            # 摆放的 actor 存在 2_0 里、人却站在 1_2 的地上）——所以两个都打，
            # 并且用不同的键名，别让模型以为它们是同一件事。
            t = tile_tag([float(v) for v in rec["at"]])
            if t:
                info["tile"] = t
                tagged_sel += 1
        if rec.get("bound"):
            info["bound"] = _fdims([float(v) for v in rec["bound"]])
        if rec.get("level"):
            info["level"] = str(rec["level"])
        b.add(str(rec.get("actor", "?")), "actor", fdict(info))
        if rec.get("asset_path"):
            b.add(str(rec.get("actor", "?")), "asset_path", str(rec["asset_path"]))
    body = b.render()
    if len(actors) > 20:
        body.append(f"  # +{len(actors) - 20} more selected actors not listed")
    for rec in actors:
        if rec.get("ism_instances"):
            body.append(f"  # {rec.get('actor')}: instanced mesh - selection covers the "
                        f"whole ISM actor ({rec['ism_instances']} instances)")
    if mode != "current" and actors:
        body.append("  # outline visible in the viewport (and every capture_view shot) "
                    "+ World Outliner highlight; focus_on_asset to also frame the camera")
    nf = data.get("not_found") or []
    if nf:
        misses = ", ".join(repr(str(x)) for x in nf[:5])
        body.append(f"  # not found: {misses} - names must be the actor name, outliner "
                    "label, or asset short name (find_by_class / search_subjects to check)")
    if mode == "current" and not actors:
        body.append("  # nothing is selected in the editor - ask the user to click the "
                    "thing they mean, or select_actors([...]) to point at it yourself")
    if any(rec.get("asset_path") for rec in actors):
        body.append("  # asset_path is the NeuroBrowser library key - hand it straight "
                    "to NB asset_detail / asset_description")
    if actors:
        body.extend(ameta_note or [])
    body.extend(grid_note(tagged=tagged_sel))
    return vb.view_shell(sid, origin, body, source="select", kind="select")
