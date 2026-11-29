"""Navigation / wayfinding / deixis MCP tools (m3 defects #1 & #3 + Phase A).

    scan_density  - where IS the content? XY density grid over loaded
                    instances + the World Composition tile inventory
    fly_to        - move the editor camera there (camera ONLY - never loads
                    tiles; matches dragging the editor camera by hand)
    stream_tiles  - explicitly LOAD World Composition tiles around a point
                    (the only tile-loading tool), so scan -> stream_tiles ->
                    describe needs no human piloting. R12-09: it now also
                    UNLOADS - a load budget (default 6 tiles) hands the tiles
                    furthest from the working set back to the engine, so the
                    session stops being a one-way ratchet into a dead editor
    focus_on_asset- locate + frame + fly in one call, with an LOS probe ring
                    so the camera lands where the target is actually VISIBLE
                    (treasure-chest loop: 3 blind framings ended inside walls)
    select_actors - point at actors: World Outliner highlight + viewport
                    outline (UE native selection; shows up in captures)
    get_selection - read back what the USER selected (their pointing finger)

Same design contract as the other tools: cooked GSDL text out, `ERROR: ...`
text on failure. Counting is measured; everything scan reports is about
LOADED content only - unloaded tiles appear in the tile list with their
bounds so the consumer LLM knows where to stream tiles in.

The cook_* functions are pure (wire dict -> text) for the test suite;
register(mcp, server) wires them onto the shared FastMCP instance.
"""

from __future__ import annotations

import time
from typing import Any, Dict, List, Optional, Tuple

from gsdl.encoder import fnum
from mcp_server.bridge import BridgeError
from mcp_server import nav_basic_tools, nav_selection_tools
from mcp_server.nav_camera import (
    FLY_WARN_FRAC,
    FRAGMENT_MIN_M,
    LOS_SAMPLES,
    PULL_MARGIN_M,
    RING_MIN_CLEAR_M,
    VERIFY_ALTS,
    VERIFY_MIN_VISIBLE,
    VERIFY_POSES_MAX,
    VERIFY_WIDTH,
    _bearing_to_ue_yaw,
    _frac_of,
    frame_camera,
    framing_distance,
    look_at_to_yaw_pitch,
    mask_target_share,
    pick_candidate,
    ring_candidates,
)
from mcp_server.nav_cooking import (
    _fbbox,
    _fdims,
    _fvec_m,
    cook_fly_text,
    cook_focus_text,
    cook_scan_text,
    cook_select_text,
    cook_stream_text,
)
from mcp_server.nav_grid import (
    GRID_N,
    GRID_NOTE_BUDGET,
    GRID_NOTE_FULL_CAP,
    GRID_TILE_M,
    GRID_WORLD,
    GRID_X0_M,
    GRID_Y0_M,
    grid_note,
    grid_of,
    parse_tile,
    reset_grid_note,
    tile_extent,
    tile_ij,
    tile_name_at,
    tile_tag,
)
from mcp_server.nav_hints import (
    AMETA_HINT_CAP,
    AMETA_HINT_CAP_COLD,
    AMETA_PARTS_BUDGET,
    AMETA_PARTS_FULL_CAP,
    ANOM_HINT_BUDGET,
    ANOM_HINT_FULL_CAP,
    CLUSTER_HINT_BUDGET,
    CLUSTER_HINT_FULL_CAP,
    actor_meta_hint,
    ameta_parts_hint,
    anomaly_hint,
    cluster_hint,
    note_actor_meta_call,
    note_anomaly_intent,
    note_intent,
    reset_actor_meta_hint,
    reset_anomaly_hint,
    reset_cluster_hint,
)
from mcp_server.nav_scope import (
    COVERAGE_NAME_CAP,
    COVERAGE_TTL_S,
    COVERAGE_WINDOW,
    DEFAULT_LOAD_BUDGET,
    RADIUS_BLOAT_MIN,
    UNLOAD_TIMEOUT_S,
    _coverage_cache,
    _name_list,
    _roster_cache,
    _scope_seen,
    cap_radius_load,
    cook_budget_lines,
    coverage,
    coverage_cached,
    coverage_from_scan,
    coverage_lines,
    coverage_lines_for,
    forget_streamed,
    invalidate_coverage,
    note_streamed,
    plan_eviction,
    radius_futility_lines,
    reset_radius_warn,
    reset_scope_dedup,
    reset_streamed,
    streamed_tiles,
    tiles_named_in,
    world_roster,
)

_counters = {"scan": 0, "fly": 0, "stream": 0, "focus": 0, "select": 0}
FLY_TIMEOUT_S = 90.0
FIND_TIMEOUT_S = 60.0

# The adapter remembers the last target it framed/selected so a later manual
# fly can cheaply warn when that target has fallen out of sight.
_last_target: Dict[str, Any] = {}


def _next_id(kind: str, prefix: str) -> str:
    _counters[kind] += 1
    return f"{prefix}{_counters[kind]}"

# -------------------------------------------------------------- anchor picking

def pick_anchor(scan_data: Dict[str, Any], probed_count: int) -> Optional[Dict[str, Any]]:
    """auto_anchor decision: densest scanned cell, if it clearly beats what the
    camera probe already found. Pure so the tests can pin the threshold."""
    cells = scan_data.get("cells") or []
    if not cells:
        return None
    best = max(cells, key=lambda c: c.get("n", 0))
    if int(best.get("n", 0)) > max(4 * probed_count, 100):
        return best
    return None

# ---------------------------------------------------------------- registration

def register(mcp, server) -> None:
    """server: the mcp_server.server module (bridge + region cache)."""

    nav_basic_tools.register(mcp, server, _next_id, _last_target)

    @mcp.tool()
    def stream_tiles(center: Optional[List[float]] = None, radius: float = 500.0,
                     max_tiles: int = 8, budget_s: float = 15.0,
                     tile_names: Optional[List[str]] = None,
                     load_budget: int = DEFAULT_LOAD_BUDGET) -> str:
        """neuromap: explicitly LOAD (stream in) World Composition sublevels/
        tiles so describe_region / find_by_class can see content that lives in
        unloaded tiles. Two ways to pick which tiles:

          by coordinate (default): center=[x,y(,z)] (meters); tiles whose 2D
            bounds fall within `radius` meters of center load the Levels-window
            way (preload -> FlushLevelStreaming -> editor-visible, DontModify).
          by name: tile_names=["Heightmap_x1_y3_7_7", ...] loads those tiles
            directly - use this when actor_meta already told you the target's
            in_level, so you hit the right tile in a 5000-tile world instead
            of blind radius sweeping.

        Capped at `max_tiles` per call and `budget_s` seconds; tiles beyond the
        cap are reported as skipped - call again to continue. tile_names wins
        when both are given (radius is ignored).
        This is the ONLY tool that loads tiles (fly_to is camera-only, so it
        never stalls on a big world). Loading big tiles is genuinely slow
        (tens of seconds); this call waits up to 90s. The camera also moves to
        `center` (or the world origin if only tile_names is given) so you can
        look at what you loaded - the move itself is ~0ms, only the load costs
        time.

        LOAD BUDGET (`load_budget`, default 6): about 6 sublevels is all the
        editor stays responsive with, and loads used to be one-way - a long
        session ratcheted up to 30+ tiles and EVERY tool call got ~2.4x slower.
        So after loading, the tiles FURTHEST from what you just asked for are
        handed back to the engine until at most `load_budget` remain; the
        return body names every tile it gave back. Nothing is lost - they are
        still on disk, and stream_tiles re-loads any of them. Only tiles this
        server streamed in are ever released: a sublevel YOU opened in the
        editor is reported and left alone. `load_budget=0` turns the whole
        mechanism off (nothing is ever unloaded)."""
        try:
            names = [str(t).strip() for t in (tile_names or []) if str(t).strip()]
            sid = _next_id("stream", "St")
            if names:
                c = list(center) if center else [0.0, 0.0, 0.0]
                cz = float(c[2]) if len(c) >= 3 else 0.0
                query: Dict[str, Any] = {
                    "op": "fly_to",        # reuses the compiled tile-load path
                    "coord": [float(c[0]), float(c[1]), cz],
                    "tile_names": names,   # C++ matches by GetShortName (exact/prefix)
                    "max_tiles": int(max_tiles),
                    "budget_s": float(budget_s),
                }
                data = server._bridge.request(query, sid, timeout=FLY_TIMEOUT_S)
                if data.get("status") != "ok":
                    return f"ERROR: {data.get('error', 'stream_tiles failed')}"
                invalidate_coverage()   # what is loaded just changed
                note_streamed([str(v) for v in (data.get("loaded") or [])])
                budget_lines = _enforce_load_budget(
                    sid, keep=names + [str(v) for v in (data.get("loaded") or [])],
                    budget=int(load_budget))
                return cook_stream_text(
                    data, sid,
                    f"stream_tiles(tile_names={names!r}) -> {sid}", by_name=True,
                    extra=budget_lines)
            if not center or len(center) < 2:
                # R12-04 改动 C：R12-03 的 D02 在这里吃了一次空入参拒绝，返回体只有
                # 「给 center= 或 tile_names=」这句话，没有一个真名可抄。R12-02 的
                # D02 恰恰是**逐字照抄**了返回体给的 stream_tiles(tile_names=[...])
                # 才把四块地流进来的——所以这里带上一个当前真实存在、且确实未加载的
                # 关卡名。取不到（编辑器不通/全加载）就退回原来的纯文字。
                return ("ERROR: give center=[x,y] + radius, or tile_names=[...] "
                        "(exact sublevel names from actor_meta's in_level / "
                        "scan_density's tile list)." + _stream_example(sid))
            cz = float(center[2]) if len(center) >= 3 else 0.0
            # R13 起：盲扫路径的**峰值**也要卡住，不能只卡稳态。
            # load_budget 是「加载完之后」才回收，管不了这一发同时拉进内存多少块：
            # 2026-07-30 实测模型一发 stream_tiles(radius=8000, max_tiles=64)，
            # 编辑器 4GB 冲到 53GB、桥 25s 无响应，回收根本来不及救；而 landscape
            # 脏包又让这些块在本进程余生都放不掉（重启前 RAM 一直卡在 53GB）。
            # 既然回收后最多只留 load_budget 块，一次拉 64 块本来就是纯浪费。
            # 超出的块照旧按「skipped，再调一次继续」回报，语义不变。
            # 注意：按名字点的 tile_names 路径不在此列——调用方明确知道自己要哪几块。
            peak = cap_radius_load(max_tiles, load_budget)
            query = {
                "op": "fly_to",
                "coord": [float(center[0]), float(center[1]), cz],
                "load_radius": float(radius),
                "max_tiles": peak,
                "budget_s": float(budget_s),
            }
            # 改动 3：抓一份**已经在手上**的覆盖快照（不额外过桥）留给自曝行用
            # 真实关卡名，然后才 invalidate。
            cov_before = coverage_cached()
            data = server._bridge.request(query, sid, timeout=FLY_TIMEOUT_S)
            if data.get("status") != "ok":
                return f"ERROR: {data.get('error', 'stream_tiles failed')}"
            invalidate_coverage()   # what is loaded just changed
            note_streamed([str(v) for v in (data.get("loaded") or [])])
            budget_lines = _enforce_load_budget(
                sid, keep=[str(v) for v in (data.get("loaded") or [])],
                budget=int(load_budget), center=[float(center[0]), float(center[1])])
            return cook_stream_text(
                data, sid,
                f"stream_tiles(center=[{fnum(center[0])}, {fnum(center[1])}]m, "
                f"radius={fnum(radius)}) -> {sid}", cov=cov_before,
                extra=budget_lines)
        except (BridgeError, ValueError) as e:
            return f"ERROR: {e}"

    def _enforce_load_budget(rid: str, keep: List[str], budget: int,
                             center: Optional[List[float]] = None) -> List[str]:
        """R12-09 加载预算：读一次实时覆盖，超额就把离工作集最远的块交还引擎。

        只在 stream_tiles 成功加载之后调用。永不抛异常——预算管理失败绝不能
        把一次成功的加载变成 ERROR（逃生通道优先，八轮的纪律）。
        返回要贴进返回体的自曝行；什么都没发生就返回 []。
        """
        if budget <= 0:
            return []      # 关闭开关：一块都不卸
        # 台账是主源（完备）；覆盖率窗口只用来兜跨进程残留 + 拿真实总数。
        # 绝不拿窗口当加载集——它最多看得见 128/5514 块，会系统性少数（见上方注释块）。
        try:
            cov = coverage(server, f"{rid}b")
        except (BridgeError, ValueError, AttributeError, OSError):
            cov = None
        world = str((cov or {}).get("world") or "")
        editor_total = int(cov["loaded"]) if cov and cov.get("loaded") is not None else None
        held = list(dict.fromkeys(
            streamed_tiles() + [str(n) for n in ((cov or {}).get("std_loaded") or [])]))
        keep_set = [str(n) for n in keep if str(n).strip()]
        # center 落在哪一块也算工作集——按名字流入时 data["loaded"] 可能为空
        # （块早就加载过了），这时候得有个锚点，否则「最远」无从谈起。
        if center and not keep_set:
            # tile_name_at 只对已验证过的解析网格开口，别的世界一律 None
            near = tile_name_at(center[0], center[1], world)
            if near:
                keep_set = [near]
        if not keep_set:
            keep_set = held[:1]           # 兜底：至少留住一块当锚
        doomed = plan_eviction(held, keep_set, budget)
        if not doomed:
            return cook_budget_lines(len(held), budget, None, [], world=world,
                                     editor_total=editor_total)
        try:
            resp = server._bridge.request(
                {"op": "unload_tiles", "tile_names": doomed, "gc": True},
                f"{rid}u", timeout=UNLOAD_TIMEOUT_S)
        except (BridgeError, ValueError) as e:
            # 老 DLL 没有这个 op（或桥超时）：退回「自曝 + 建议收窄」，
            # 这正是任务书里「没有卸载能力」那一支的行为。
            return cook_budget_lines(len(held), budget, None, doomed, world=world,
                                     editor_total=editor_total) + \
                   [f"  # (unload unavailable: {e})"]
        if resp.get("status") != "ok":
            return cook_budget_lines(len(held), budget, None, doomed, world=world,
                                     editor_total=editor_total)
        forget_streamed([str(n) for n in (resp.get("unloaded") or [])])
        invalidate_coverage()   # 卸载又一次改变了加载集
        return cook_budget_lines(len(held), budget, resp, doomed, world=world,
                                 editor_total=editor_total)

    def _stream_example(rid: str) -> str:
        """一行可直接照抄的 stream_tiles，名字来自真实的覆盖快照（优先挑一块
        当前未加载的标准关卡；没有就挑名册第一块）。取不到返回空串。"""
        try:
            cov = coverage(server, rid) or {}
            pick = (cov.get("std_unloaded") or cov.get("std") or [""])[0]
            if not pick:
                return ""
            return (f'\n  e.g. stream_tiles(tile_names=["{pick}"])'
                    "   <- copy this line, it runs as is")
        except (BridgeError, ValueError, KeyError, TypeError,
                AttributeError, OSError):
            return ""

    def _verify_visibility(gid: str, aim: List[float],
                           actor_name: Optional[str], asset_name: str,
                           cam: List[float],
                           probe_info: Optional[Dict[str, Any]],
                           min_visible: float
                           ) -> Tuple[List[float], Optional[Dict[str, Any]]]:
        """Post-landing truth check for focus_on_asset: one small hit-proxy
        capture measures the target's REAL pixel share (render truth, occlusion
        applied); below `min_visible` the ranked ring alternates are flown and
        measured too (VERIFY_POSES_MAX shots total) and the camera settles on
        the best-measured pose. Returns (final_cam, verify_dict); verify_dict
        None = check skipped (capture path broke before the first measurement),
        {"unavailable": why} = measured nothing (old editor, no mask)."""
        from mcp_server.vision_tools import raw_capture  # lazy: vision imports gsdl only
        poses: List[List[float]] = [list(cam)]
        for alt in (probe_info or {}).get("alternates") or []:
            poses.append([float(v) for v in alt["pos"]])
        tried: List[Dict[str, Any]] = []
        best_i, best_share = 0, -1.0
        flown = 0   # index of the pose the camera actually sits on
        for k, pos in enumerate(poses[:VERIFY_POSES_MAX]):
            if k > 0:
                yaw_v, pitch_v = look_at_to_yaw_pitch(pos, aim)
                fdata = server._bridge.request(
                    {"op": "fly_to", "coord": [pos[0], pos[1], pos[2]],
                     "yaw": yaw_v, "pitch": pitch_v, "load_radius": 0.0},
                    gid, timeout=FLY_TIMEOUT_S)
                if fdata.get("status") != "ok":
                    break
                flown = k
            try:
                data = raw_capture(server, f"{gid}p{k + 1}", width=VERIFY_WIDTH,
                                   extra={"hitmask": True})
            except BridgeError as e:
                if not tried:
                    return list(cam), {"unavailable": f"verify capture failed ({e})"}
                break
            share, has_mask = mask_target_share(data, actor_name, asset_name)
            if not has_mask:
                return list(cam), {"unavailable": "no hit-proxy mask in the "
                                                  "capture (editor predates "
                                                  "capture v1.3?)"}
            s = float(share or 0.0)
            tried.append({"pos": list(pos), "share": s})
            if s > best_share:
                best_share, best_i = s, k
            if s >= min_visible:
                break
        if not tried:
            return list(cam), None
        final = poses[best_i]
        if best_i != flown:
            # the camera sits elsewhere - settle it back on the best pose
            yaw_v, pitch_v = look_at_to_yaw_pitch(final, aim)
            server._bridge.request(
                {"op": "fly_to", "coord": [final[0], final[1], final[2]],
                 "yaw": yaw_v, "pitch": pitch_v, "load_radius": 0.0},
                gid, timeout=FLY_TIMEOUT_S)
        return list(final), {"poses": tried, "share": best_share,
                             "picked": best_i, "min": float(min_visible),
                             "passed": best_share >= float(min_visible)}

    @mcp.tool()
    def focus_on_asset(name: str, nth: int = 0, view: str = "iso",
                       fov: float = 60.0, margin: float = 1.3,
                       from_camera: bool = False,
                       anchor: Optional[List[float]] = None,
                       radius: float = 0.0,
                       select: bool = True,
                       occlusion: str = "avoid",
                       min_visible: float = VERIFY_MIN_VISIBLE) -> str:
        """Frame a found asset in the viewport in ONE call - locate its nearest
        instance, probe which directions can actually SEE it, fly a camera
        there aimed at it, select it (UE outline in every capture), and VERIFY
        the landing with a hit-proxy mask shot: rays are collision truth, the
        mask is render truth and gets the final say. Replaces the manual
        fly_to trial-and-error that shoots walls (skeleton hunt 07-18: hand
        framing put a wall_archway over 67% of the frame, target 0 px).
        `name`: asset short name / wildcard, OR an exact actor name
        (SM_Skeleton_Pose_02_31) to pin one specific instance. `nth` picks
        which instance (0 = nearest; the output's `of:` is the true total).
        `view`: iso (default) | front | side | top - a blocked view is traded
        for the highest-scoring clear direction automatically (9 sight-lines
        per direction: centre + bound corners) and the output says so.
        `occlusion`: "avoid" (default) probes the ring, then measures the
        target's REAL pixel share after landing and retries the best
        alternate pose when it is under `min_visible` (share 0..1, default
        0.02); when even the best pose stays under the bar it KEEPS the best
        one and says so - for a target embedded in geometry chain
        capture_view(xray=true), or re-call with occlusion="allow" /
        min_visible=0 to accept the blocked framing. "allow" skips probe and
        verification: classic geometric framing, filmed as-is.
        `select=false` leaves the user's editor selection untouched.
        Internally: find + select + los_ring (v1.1 multi-sample) + fly_to +
        capture(hitmask, small). On an old NeuroMap DLL the deixis ops are
        missing - it degrades to the classic blind framing and says so. An
        anomalously small mesh (<0.25m min dim) is flagged as a probable
        shard so you can asset_thumbnail-verify before filming."""
        try:
            if not name or not str(name).strip():
                return 'ERROR: name is empty (e.g. "statue" or "*pagoda*").'
            occ = str(occlusion or "").strip().lower()
            if occ not in ("avoid", "allow"):
                return ("ERROR: occlusion must be one of [avoid, allow], got "
                        f"{occlusion!r} (avoid = probe + mask-verify the view; "
                        "allow = film the geometric framing as-is).")
            nm = str(name).strip()
            gid = _next_id("focus", "G")
            # R12-08：B 行为档已删（13/14 误发），只把名字喂给 A 意图档 ——
            # 模型偶尔会把「浮空」这类词直接写进 focus_on_asset 的资产名里。
            note_anomaly_intent(nm)

            # 1) locate the nearest loaded instance. The limit floor keeps the
            #    cook's `of:` honest (a limit-truncated list used to read as
            #    "only 1 instance exists" and pushed callers to blind fly_to).
            fq: Dict[str, Any] = {"op": "find", "class": nm,
                                  "limit": max(int(nth) + 1, 12)}
            if from_camera:
                fq["from_camera"] = True
            elif anchor and len(anchor) >= 2:
                fq["anchor"] = [float(anchor[0]), float(anchor[1])]
            if radius and float(radius) > 0:
                fq["radius"] = float(radius)
            fdata = server._bridge.request(fq, gid, timeout=FIND_TIMEOUT_S)
            if fdata.get("status") != "ok":
                return f"ERROR: {fdata.get('error', 'find failed')}"
            hits = fdata.get("hits") or []
            if not hits:
                return cook_focus_text(
                    gid, nm, nm, None, None, None, view, float(fov),
                    None, 0, 0, None,
                    f"focus_on_asset({name!r}, view={view}) -> {gid}",
                    no_hit=True)
            total = int(fdata.get("total_matched") or len(hits))
            idx = min(max(0, int(nth)), len(hits) - 1)
            hit = hits[idx]
            target = [float(v) for v in (hit.get("at") or [0.0, 0.0, 0.0])]
            target_name = hit.get("name", nm)
            # find gives the unique owning-actor name (SM/BP/skeletal) - pin the
            # EXACT located instance by it (select tier-1) instead of the asset
            # short name, which could collide with an actor label elsewhere and
            # resolve to the wrong instance. `at` stays as the belt-and-braces
            # tie-break for the ISM case where no unique actor name exists.
            sel_token = hit.get("actor") or target_name

            # 2) resolve the concrete instance: per-instance world bounds (works
            #    for blueprints/skeletal where the asset-level bound is empty)
            #    and, by default, the editor selection outline. An old DLL that
            #    predates op=select degrades to the classic actor_meta bound.
            bound: Optional[List[float]] = None
            aim = list(target)
            asset_path: Optional[str] = None
            actor_name: Optional[str] = None
            sel_info: Optional[Dict[str, Any]] = None
            degrade = ""
            sdata = server._bridge.request(
                {"op": "select", "names": [sel_token], "at": target,
                 "limit": 1, "apply": bool(select)}, gid, timeout=FIND_TIMEOUT_S)
            if sdata.get("status") == "ok" and (sdata.get("actors") or []):
                rec = (sdata.get("actors") or [])[0]
                actor_name = rec.get("actor")
                if rec.get("bound"):
                    bound = [float(v) for v in rec["bound"]]
                if rec.get("bound_center"):
                    aim = [float(v) for v in rec["bound_center"]]
                asset_path = rec.get("asset_path") or None
                if select:
                    sel_info = rec
            elif "unknown op" in str(sdata.get("error", "")).lower():
                degrade = ("deixis ops (select/los_ring) unavailable - the NeuroMap "
                           "DLL predates Phase A; framing is occlusion-blind and "
                           "nothing was selected (rebuild the C++ plugin)")
            if bound is None:
                mdata = server._bridge.request({"op": "actor_meta", "name": nm,
                                                "limit": 20}, gid, timeout=FIND_TIMEOUT_S)
                if mdata.get("status") == "ok":
                    for a in mdata.get("assets") or []:
                        if a.get("bound"):
                            bound = [float(v) for v in a["bound"]]
                            asset_path = asset_path or a.get("asset_path")
                            break

            # remember the target so a later MANUAL fly_to can warn when its
            # new pose cannot see it (the 07-18 wall shot had zero feedback)
            _last_target.clear()
            _last_target.update({"label": target_name, "actor": actor_name,
                                 "aim": list(aim),
                                 "bound": list(bound) if bound else None})

            # 3) probe the LOS ring and pick a camera that can actually see it
            #    (occlusion="allow" skips straight to the classic framing)
            cands = ring_candidates(aim, bound, float(fov), view, float(margin))
            probe_info: Optional[Dict[str, Any]] = None
            cam: Optional[List[float]] = None
            probe_skipped = ""
            if occ == "allow":
                probe_skipped = ("occlusion='allow' - framed geometrically, no "
                                 "LOS probe, no visibility verification")
            elif not degrade:
                lq: Dict[str, Any] = {"op": "los_ring", "target": aim,
                                      "candidates": [list(p) for p, _ in cands],
                                      "samples": LOS_SAMPLES}
                if bound:
                    lq["bound"] = [float(v) for v in bound]
                if actor_name:
                    lq["ignore"] = [actor_name]
                ldata = server._bridge.request(lq, gid, timeout=FIND_TIMEOUT_S)
                if ldata.get("status") == "ok":
                    maxdim = max(bound) if bound else 2.0
                    min_clear = max(RING_MIN_CLEAR_M, maxdim * 0.5 + PULL_MARGIN_M)
                    cam, probe_info = pick_candidate(
                        ldata.get("results"), cands, aim, min_clear)
                elif "unknown op" in str(ldata.get("error", "")).lower():
                    degrade = ("los_ring op unavailable - the NeuroMap DLL predates "
                               "Phase A; framing is occlusion-blind (rebuild the "
                               "C++ plugin)")
            if cam is None:
                # blind fallback: classic framing (all-blocked info, if any,
                # survives into the cook so the caller is warned in band)
                cam = list(cands[0][0]) if bound else [aim[0], aim[1] + 5.0, aim[2] + 3.0]
            yaw_ue, pitch_v = look_at_to_yaw_pitch(cam, aim)

            # 4) fly (camera-only)
            flyq = {"op": "fly_to",
                    "coord": [float(cam[0]), float(cam[1]), float(cam[2])],
                    "yaw": yaw_ue, "pitch": pitch_v, "load_radius": 0.0}
            flydata = server._bridge.request(flyq, gid, timeout=FLY_TIMEOUT_S)
            if flydata.get("status") != "ok":
                return f"ERROR: {flydata.get('error', 'fly_to failed')}"

            # 5) mask verification: measure what the landed camera actually
            #    sees; below min_visible fly the ranked alternates and settle
            #    on the best pose (rays prefilter, the mask arbitrates)
            verify: Optional[Dict[str, Any]] = None
            if occ == "avoid" and not degrade:
                cam, verify = _verify_visibility(
                    gid, aim, actor_name, target_name, cam, probe_info,
                    float(min_visible))
            return cook_focus_text(
                gid, nm, target_name, aim, bound, cam, view, float(fov),
                asset_path, total, idx, flydata,
                f"focus_on_asset({name!r}, view={view}) -> {gid}",
                sel=sel_info, probe=probe_info, degrade=degrade,
                verify=verify, probe_skipped=probe_skipped,
                ameta_note=actor_meta_hint(target_name, "focus"),
                anom_note=anomaly_hint("focus"))
        except (BridgeError, ValueError) as e:
            return f"ERROR: {e}"

    nav_selection_tools.register(mcp, server, _next_id, _last_target)
