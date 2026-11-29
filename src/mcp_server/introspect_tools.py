"""Introspection / self-check MCP tools (v2.1 backlog E/F groups).

    tool_info         - a tool's parameter schema + a hand-written example and
                        known gotcha, without reading gsdl_help end to end
    debug_log_sample  - the last N debug-log events (needs debug mode on), so a
                        caller can inspect the AI<->plugin stream without the
                        editor panel

(R6 surface cut: `health` folded into nm_status - its strict superset - and
`probe_point` was a thin wrapper, use describe_region(anchor=[x,y], radius=N).)

Pure Python over the server + FastMCP registry; no new wire ops.
"""

from __future__ import annotations

import difflib
import inspect
from typing import Any, Dict, List, Optional

from gsdl.encoder import _Block, fdict
from gsdl import viewblocks as vb
from mcp_server import debuglog

# Hand-written per-tool example + gotcha. Anything not listed still gets its
# real signature + docstring; this table just adds the "how do I actually use
# it / what bites me" that a raw signature cannot carry.
TOOL_HINTS: Dict[str, Dict[str, str]] = {
    "describe_region": {
        "example": "describe_region(from_camera=true, radius=30)",
        "gotcha": "LOADED sublevels only; in a big world scan_density->fly_to first, or pass auto_anchor=true"},
    "scan_density": {
        "example": "scan_density(cell=100, top_k=5)",
        "gotcha": "counts LOADED instances only; unloaded tiles show in the tile list at 0"},
    "fly_to": {
        "example": "fly_to(coord=[-2350,-1250,50], look_at=[-2350,-1250,0])",
        "gotcha": "camera-only (never loads tiles); use look_at to actually face the target; load tiles with stream_tiles"},
    "stream_tiles": {
        "example": "stream_tiles(tile_names=[\"Heightmap_x1_y3_7_7\"])  # or center=[x,y]+radius",
        "gotcha": "the ONLY tile-loading tool; by name (from actor_meta's in_level) beats blind radius in a 5000-tile world; genuinely slow (waits up to 90s); camera also moves to center"},
    "focus_on_asset": {
        "example": "focus_on_asset(name=\"sundries_shrine_statue_01a\", view=\"iso\")",
        "gotcha": "locate+probe+frame+fly+select in one call (needs editor); name is the asset short name (find_by_class), NOT the snake_case display name; a blocked view is traded for a clear direction (view_probe line says so) and the camera pulls in when enclosed; select=false to leave the user's selection alone; flags <0.25m shards - asset_thumbnail them first"},
    "select_actors": {
        "example": "select_actors([\"BP_TreasureChest_B_C_1\"])  # or asset short + at=[x,y,z]",
        "gotcha": "selection + outline ONLY (camera stays put - focus_on_asset moves it); accepts actor name, outliner label, or asset short (nearest instance; pin one with at=); names=[] clears; ISM/foliage select the whole clump actor"},
    "get_selection": {
        "example": "get_selection()",
        "gotcha": "reads the USER's current selection - the answer to \"this one / 把这个\" pointing; read-only; empty selection means ask the user to click the thing"},
    "find_anomalies": {
        "example": "find_anomalies(asset=\"Skeleton_Pose_04\", feature=\"z\", top_k=3)",
        "gotcha": "placement analysis: usage bands (ground vs raised/hanging - the scene truth a thumbnail can't show) + the odd-one-out (median baseline so one outlier doesn't hide itself); v1 = z/height only (scale/rotation need describe_region LoD3); returns the actor name -> focus_on_asset/select_actors"},
    "capture_view": {
        "example": "capture_view(view_mode=\"unlit\")  # or xray=true after focus_on_asset",
        "gotcha": "labels come from the LARGEST cached region covering the camera - describe a wide one first; xray=true films through walls (hides camera->target occluders, restores after; target defaults to the selection) - hidden actors still show in `sees`, reconcile via the xray note; view_mode unlit/wireframe = dark-cave rescue channels (light-independent, imply canonical); dense frames keep only the top labels + a '+K' badge - the SELECTED actor's box is bold cyan, so select/focus first; with_image=true attaches a compressed JPEG (opt-in, auto-shrunk to max_dim/image_quality) - only ask for it when the GSDL text isn't enough"},
    "viewport_gist": {
        "example": "viewport_gist()  # after fly_to / focus_on_asset",
        "gotcha": "condenses the CURRENT viewport: top subjects by screen coverage + two NB-encoded vectors (agg=what it contains, img=what it looks like) written to the Vector Atlas; vectors are never shown - read them back with semantic_search(scope=\"world\"); NB server down = subjects still work, vector channels skip with a note"},
    "atlas_status": {
        "example": "atlas_status()",
        "gotcha": "cells accumulate passively from viewport_gist (no batch builder yet - deliberately deferred until the NB index rebuild); >1 encoder version listed = drift, re-gist stale areas"},
    "query_view": {
        "example": "query_view(box=[400,200,700,400])  # or no args = whole-frame coverage",
        "gotcha": "mask-backed views (viewport shots) answer per-pixel with occlusion; only the ray fallback (pose shots) is collision-only, where no-collision meshes come back as overlaps ~"},
    "search_subjects": {
        "example": "search_subjects(name_pattern=\"*maple*\", near=[0,0])",
        "gotcha": "searches CACHED regions only - describe_region / scan_density first if it finds nothing; a Chinese literal like 红枫 also expands via a seed alias table (unknown concepts: use semantic_search instead)"},
    "filter_subjects": {
        "example": "filter_subjects(region=\"R7\", name_pattern=\"*tree*\", min_height=3)",
        "gotcha": "filters CACHED subjects by name/class/height; for colour/biome use actor_meta"},
    "find_by_class": {
        "example": "find_by_class(asset_class=\"*pagoda*\", radius=1000, from_camera=true)",
        "gotcha": "LIVE world (needs editor), LOADED content only; locate's cache-only twin is search_subjects; one row = one mesh COMPONENT, so group_by=\"cluster\" for \"how many THINGS\" (203 planks -> N docks)"},
    "actor_meta": {
        "example": "actor_meta(name=\"tree_maple\")",
        "gotcha": "colour is a best-effort material guess (~); biome/season are project tags (#), absent unless set"},
    "verify_locate": {
        "example": "verify_locate(name=\"grass_tuft03_c1\", region=\"R1\")",
        "gotcha": "LIVE re-probe of a cached `at` (needs editor); MISMATCH means the tile streamed OUT / cache went stale, not that the asset type is wrong - foliage & decorative meshes verify fine"},
    "region_assets_summary": {
        "example": "region_assets_summary(region=\"R1\", top_k=20)",
        "gotcha": "the `# names:` are mesh keys an external semantic index (NeuroBrowser) looks up by, NOT neuromap cluster subjects; reads the cache, runs no model"},
    "semantic_search": {
        "example": "semantic_search(\"宝箱\", top_k=5, locate=3)  # scope=\"library\"/\"world\" for other spaces",
        "gotcha": "needs BOTH the UE editor AND the NeuroBrowser search server (address resolved at call time - local or cloud); first call sweeps the scene into an inventory (~1-2s) and memoizes it - refresh_index=true after edits/tile streaming; match:name~ means a same-named cousin asset, verify with actor_meta; scope: scene=joined to the LOADED level (default), library=NB ranking only (what COULD be placed), world=Vector Atlas (which VISITED areas resemble the query - needs viewport_gist cells)"},
    "query": {
        "example": "query('gsdl.callables.breakdown(regions[region].snapshot, regions[region].org, \"size_class\")')",
        "gotcha": "READ-ONLY cache scripts only - no probing/mutating/import; the LAST expression is the result; query(\"help\") prints the full scope + examples"},
    "expand": {
        "example": "expand(target=\"pine_c1\", into=instances, sample=20)",
        "gotcha": "sample=N only helps clusters; a bare instance ignores it"},
    "compare_regions": {
        "example": "compare_regions(A=\"R1\", B=\"R2\", on=[\"diff\"])",
        "gotcha": "on=[\"diff\"] lists added/removed/moved subjects (matched by name; re-probe the SAME area first to compare before/after an edit); default on= is the numeric measures"},
    "persist_regions": {
        "example": "persist_regions()",
        "gotcha": "only regions with a raw probe payload persist; load_regions rehydrates them"},
}


def register(mcp, server) -> None:

    @mcp.tool()
    def tool_info(tool: str) -> str:
        """Parameters (name=default), the one-line purpose, plus a worked
        example and a known gotcha for one tool - a focused alternative to
        reading the whole gsdl_help card."""
        tools = mcp._tool_manager._tools
        t = tools.get(tool)
        if t is None:
            # R12-04 改动 C：原来一次性回吐全部 37 个工具名（约 650 字符/次），
            # R12-03 的 D02 查了 4 次 tool_info 都没接上。名单不是可照抄的东西——
            # 一条写好的调用才是。改成「最近的几个 + 一行能直接跑的 tool_info」，
            # 顺带把返回体缩短一个数量级；实在找不到近似名才退回完整名单。
            near = difflib.get_close_matches(str(tool), sorted(tools), n=5, cutoff=0.4)
            if not near:
                return (f"ERROR: unknown tool {tool!r}; have: "
                        f"{', '.join(sorted(tools))}")
            return (f"ERROR: unknown tool {tool!r}; closest: {', '.join(near)}\n"
                    f"  e.g. tool_info({near[0]!r})   <- copy this line, it runs as is")
        fn = getattr(t, "fn", None)
        params: List[str] = []
        if fn is not None:
            for name, p in inspect.signature(fn).parameters.items():
                if name in ("self", "args", "kwargs"):
                    continue
                params.append(name if p.default is inspect._empty
                              else f"{name}={p.default!r}")
        doc = (inspect.getdoc(fn) or getattr(t, "description", "") or "").strip()
        first = " ".join(doc.split("\n\n")[0].split()) if doc else "(no docstring)"
        b = _Block(None)
        b.add(tool, "params", fdict({"args": f"[{', '.join(params)}]"}) if params
              else "()")
        b.add(tool, "purpose", f'"{first[:280]}"')
        hint = TOOL_HINTS.get(tool)
        if hint:
            b.add(tool, "example", f'"{hint["example"]}"')
            b.add(tool, "gotcha", f'"{hint["gotcha"]}"')
        body = b.render()
        # R12-09：诊断 §5 —— 80 次 `select:` 查询里 20 次是「点对了工具、写了短名、被判
        # 不存在」（scan_density ×5、stream_tiles ×4、fly_to ×4…），每次烧 1 发。
        # harness 侧的解析行为服务器改不了，但这里是模型问「这个工具是什么」的地方，
        # 顺手把能直接照抄的全限定名给它，成本 ~60 字符。
        body.append(f"  # deferred-tool harness: select: needs the FULL name -"
                    f" select:mcp__neuromap__{tool}   <- copy this line")
        return vb.view_shell("INFO", f"tool_info({tool})", body, kind="tool_info")

    @mcp.tool()
    def debug_log_sample(n: int = 10) -> str:
        """The last n debug-log events (tool calls / results / wire exchanges).
        Needs debug mode ON (nm_status shows how). Handy to confirm what the
        LLM actually sent/received when a call behaves oddly."""
        if not debuglog.enabled():
            s = debuglog.status()
            return ("debug mode is OFF - " + s["debug_log"] + "\n# path: "
                    + s["debug_log_path"])
        events = debuglog.tail(int(n))
        if not events:
            return "debug mode is on but no events logged yet - make a tool call first."
        b = _Block(None)
        for e in events:
            b.add(str(e.get("ts", "?"))[-12:], e.get("kind", "?"),
                  f"{e.get('tool', '')} {e.get('summary', '')}".strip())
        body = b.render()
        arts = [a for e in events for a in (e.get("artifacts") or [])]
        if arts:
            body.append(f"  # artifacts: {', '.join(arts[:6])}")
        return vb.view_shell("DBG", f"debug_log_sample(n={n}) -> {len(events)}",
                             body, kind="debug_log")
