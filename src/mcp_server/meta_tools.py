"""Asset-metadata / class-search MCP tools (manifest §7 #25 #27; the "what am I
looking for -> where / what is it" half, over the LIVE world rather than the
cached-region search that locate_tools does).

    find_by_class - every LOADED instance whose asset/class matches a wildcard,
                    within an optional radius of an anchor (or the editor
                    camera), nearest first. "All pagodas within 1km of me."
                    group_by="cluster" folds those instances into ENTITIES
                    (R12-06 改动 1): one row per thing standing apart in space,
                    because a wire hit is a mesh COMPONENT and 203 plank rows
                    are not 203 docks.
    actor_meta    - per-asset metadata for a name/wildcard: LOD count + bound +
                    material names + a best-effort dominant colour, which
                    sublevel(s) hold it (+ streaming distance), and any
                    biome/season project TAGS. "What LOD / colour / biome is
                    tree_maple?"

Both round-trip the file bridge (op=find / op=actor_meta) - they need a live
editor. Honesty carries into the marks: found_at / lod_count / in_level are
measured; colour is an inferred material-parameter guess (~); biome/season are
project tags (#) and are simply absent when nothing is tagged (never guessed).

cook_find_text / cook_meta_text are pure (wire dict -> text) for the test suite;
register(mcp, server) wires the tools onto the shared FastMCP instance.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

from gsdl import viewblocks as vb
from gsdl.encoder import _Block, fdict, fnum

from mcp_server import nav_grid, nav_hints, nav_scope
from mcp_server.bridge import BridgeError
from mcp_server.meta_clustering import (
    CLUSTER_ACTORS_MAX,
    CLUSTER_FETCH,
    CLUSTER_HINT_MIN_N,
    CLUSTER_HINT_RATIO,
    CLUSTER_LINK_K,
    CLUSTER_LINK_MAX_M,
    CLUSTER_LINK_MIN_M,
    CLUSTER_MANY,
    CLUSTER_SHOW,
    CLUSTER_SINGLE_SHOW,
    _pts_of,
    cluster_link_distance,
    cluster_hits,
    component_shape,
    median_nn_gap,
)
from mcp_server.meta_anomalies import (
    _display_probe,
    cook_anomalies_text,
    cook_scene_anomalies_text,
    rank_anomalies,
    scan_scene_anomalies,
    usage_bands,
)
from mcp_server.meta_render import (
    _fdims,
    _fvec_m,
    _package_path,
    ameta_parts_lines,
    ameta_parts_shape,
    cluster_route_lines,
    cook_cluster_text,
    cook_find_text,
    cook_meta_text,
    kit_signal,
)


_counters = {"find": 0, "meta": 0}
FIND_TIMEOUT_S = 60.0  # a world sweep can outrun the default 25s bridge timeout
FRAGMENT_MIN_M = 0.25  # bound min dim below this -> likely a shard/fragment/part,
                       # not a filmable whole asset (statue-search loop: a 0.11m
                       # Statue fingertip won the "smallest sculpture" slot)
MATERIALS_BRIEF = 3      # material slots printed per asset at the economy grade
                         # (R12-02: the slot list was the single fattest row in
                         # actor_meta and almost never the thing being asked)
SCENE_SCAN_LIMIT = 5000  # scene-wide anomaly sweep: enough hits to cover a
                         # few-thousand-actor scene in ONE find; the cook warns
                         # honestly if a scene overruns it (narrow with radius=).
def _next_id(kind: str, prefix: str) -> str:
    _counters[kind] += 1
    return f"{prefix}{_counters[kind]}"


def _note_ameta_used() -> None:
    """记一笔「actor_meta 真的被调用了」，让就地路由停止推销。永不抛异常。"""
    try:
        nav_hints.note_actor_meta_call()
    except AttributeError:
        pass


def _ameta_note(name: Optional[str], variant: str) -> List[str]:
    """就地 actor_meta 路由（nav_hints 拥有会话预算）。
    永不抛异常——提示缺失可以，搞坏一次搜索不行。"""
    try:
        return nav_hints.actor_meta_hint(name, variant)
    except (AttributeError, TypeError, ValueError):
        return []


def note_intent(text: Any) -> None:
    """R12-05 改动 6b：把调用方自己写的参数文本喂给尺寸意图判据。永不抛异常。"""
    try:
        nav_hints.note_intent(text)
    except (AttributeError, TypeError, ValueError):
        pass


def _parts_note(data: Dict[str, Any], name: str) -> List[str]:
    """R12-07 改动 2 的就地自曝（nav_hints 拥有会话预算，判据在 ameta_parts_shape）。
    永不抛异常——提示缺失可以，搞坏一次查询不行。"""
    try:
        return nav_hints.ameta_parts_hint(ameta_parts_shape(data), name)
    except (AttributeError, TypeError, ValueError, KeyError):
        return []


def _cluster_note(hits: List[Dict[str, Any]], asset_class: str) -> List[str]:
    """R12-06 改动 1 的就地路由（nav_hints 拥有会话预算，判据在 component_shape）。
    永不抛异常——提示缺失可以，搞坏一次搜索不行。"""
    try:
        return nav_hints.cluster_hint(component_shape(hits), asset_class)
    except (AttributeError, TypeError, ValueError, KeyError):
        return []


def _scope_note(server, rid: str, *args: Any,
                hits: Optional[int] = None,
                kind: str = "sweep") -> List[str]:
    """Coverage footnote for a LOADED-only sweep (nav_scope owns the tile
    facts). `hits` = what THIS sweep matched; 0 switches the footnote to its
    stop-signal wording instead of "you still have N tiles unseen".
    `kind="name_lookup"` (actor_meta) suppresses the tile arithmetic entirely -
    a name lookup that misses is a naming miss, not a coverage gap (R12-05
    改动 1, see nav_scope.coverage_lines).
    Never raises - a missing footnote must not break a search."""
    try:
        return nav_scope.coverage_lines_for(server, rid, *args,
                                            hits=hits, kind=kind)
    except (AttributeError, BridgeError, ValueError, OSError):
        return []


def register(mcp, server) -> None:
    """server: the mcp_server.server module (owns the file bridge)."""

    @mcp.tool()
    def find_by_class(asset_class: str, radius: float = 0.0,
                      anchor: Optional[List[float]] = None,
                      from_camera: bool = False, limit: int = 60,
                      tally_top: int = 25,
                      group_by: Optional[str] = None,
                      link: float = 0.0) -> str:
        """neuromap: find every LOADED instance whose asset/class/ACTOR name
        matches asset_class (a wildcard - bare words auto-wrap to a substring so
        "pagoda" finds *pagoda*; an exact actor name like SM_Skeleton_Pose_02_31
        finds THAT instance), nearest first. radius>0 (meters) bounds the search
        to a circle around the anchor; radius=0 searches the whole loaded world.
        Anchor precedence: anchor=[x,y] if given, else the editor camera (also
        forced by from_camera=true), else world origin. Returns each hit's
        world coord + distance + a per-asset tally, with a ready fly_to for the
        nearest. group_by="cluster" answers "HOW MANY THINGS" instead of "how
        many meshes": every row here is one mesh COMPONENT, so a dock built from
        200 planks or a gateway split into 3 blueprint pieces reads as 200 / 3
        rows - clustering joins instances that stand together in space and
        reports one row per entity (with its members, so you can see which parts
        belong to which whole). Use it for "how many docks / gateways / temples",
        and for "which pieces make up this composite". link= (metres, cluster
        mode only) overrides the join scale, which otherwise follows the spacing
        of the hits themselves - raise it when one thing came back split across
        several groups. Context economy: the
        tally shows the top `tally_top` (default 25) assets by count and folds
        the rest into one `+K assets` line; every hit line costs context too, so
        keep `limit` modest and narrow the wildcard (or use semantic_search)
        instead of dumping the world - cluster mode is CHEAPER than the default
        because it prints groups instead of hits. LIVE query - it needs the
        editor and sees streamed-in content only (scan_density / stream_tiles to
        load more). For a search over regions you already described (no editor
        round trip) use search_subjects instead."""
        try:
            if not asset_class or not str(asset_class).strip():
                return "ERROR: asset_class is empty (e.g. \"pagoda\" or \"*tree*\")."
            grp = str(group_by or "").strip().lower()
            if grp and grp != "cluster":
                return ("ERROR: group_by must be \"cluster\" (or omitted); "
                        f"got {group_by!r} (no silent fallback).")
            note_intent(asset_class)
            nid = _next_id("find", "N")
            # 聚类模式自动抬高 wire limit：拿 60 个实例里的 60 个去聚 203 个实例的
            # 码头，算出来的组数是错的，比不聚类更有害。行数不再逐个打印，所以
            # 抬 limit 只贵在 wire，不贵在上下文。调用方自己传更大的 limit 时听他的。
            wire_limit = max(int(limit), CLUSTER_FETCH) if grp else int(limit)
            query: Dict[str, Any] = {"op": "find", "class": str(asset_class).strip(),
                                     "limit": wire_limit}
            if radius and float(radius) > 0:
                query["radius"] = float(radius)
            if from_camera:
                query["from_camera"] = True
            elif anchor and len(anchor) >= 2:
                query["anchor"] = [float(anchor[0]), float(anchor[1])]
            data = server._bridge.request(query, nid, timeout=FIND_TIMEOUT_S)
            if data.get("status") != "ok":
                return f"ERROR: {data.get('error', 'find failed')}"
            if not (data.get("hits") or []):
                # 0-match: run the display-name glob over cached regions so the
                # cook can say "it IS placed, wrong namespace" with evidence
                # (loop R16's ground_lamp dead end) instead of a blind signpost.
                data["display_probe"] = _display_probe(server, str(asset_class))
            rad = f", radius={fnum(radius)}m" if (radius and float(radius) > 0) else ""
            first = (data.get("hits") or [{}])[0].get("name")
            hits = data.get("hits") or []
            if grp == "cluster":
                lk = float(link) if link and float(link) > 0 else None
                lkt = f", link={fnum(link)}m" if lk else ""
                return cook_cluster_text(
                    data, nid,
                    f"find_by_class({asset_class!r}{rad}, group_by=\"cluster\"{lkt}) -> {nid}",
                    scope_note=_scope_note(server, nid, asset_class, hits=len(hits)),
                    ameta_note=_ameta_note(first, "find") if hits else [],
                    link=lk)
            return cook_find_text(data, nid,
                                  f"find_by_class({asset_class!r}{rad}) -> {nid}",
                                  tally_top=int(tally_top),
                                  scope_note=_scope_note(
                                      server, nid, asset_class,
                                      hits=len(hits)),
                                  ameta_note=_ameta_note(first, "find")
                                  if hits else [],
                                  cluster_note=_cluster_note(hits, str(asset_class))
                                  if hits else [])
        except (BridgeError, ValueError) as e:
            return f"ERROR: {e}"

    @mcp.tool()
    def actor_meta(name: str, limit: int = 10, verbose: bool = False) -> str:
        """Asset metadata for every LOADED asset whose short name matches `name`
        (a wildcard; bare words auto-wrap to a substring match). Per asset:
        lod_count + object bound + material slot names + a best-effort dominant
        colour (an inferred material-parameter read, marked ~ - a material may
        drive colour via textures we do not evaluate, in which case none is
        reported). Plus which sublevel(s) hold it (+ streaming distance under
        World Composition) and any biome/season project TAGS (marked #; absent
        unless the project tagged the actors - never guessed). Context economy:
        `limit` (default 10, ranked by instance count) caps the asset blocks and
        the output SAYS how many were left out; material lists show 3 slots
        (+K more). Escape hatches when you really need the rest: raise `limit`,
        and verbose=true for every material slot plus the raw colour read. LIVE
        query: needs the editor, sees loaded content only. The `bound` row is
        the asset's size in metres - the cheapest way to answer "how tall / how
        much taller than" without flying the camera anywhere."""
        try:
            if not name or not str(name).strip():
                return "ERROR: name is empty (e.g. \"tree_maple\" or \"*pagoda*\")."
            # R12-04 改动 B：模型已经会用 actor_meta 了 —— 就地路由从此闭嘴。
            # 它是发现辅助，不是常驻脚注（B02 的教训：无条件脚注会把 token 打上天）。
            _note_ameta_used()
            mid = _next_id("meta", "M")
            query = {"op": "actor_meta", "name": str(name).strip(), "limit": int(limit)}
            data = server._bridge.request(query, mid)
            if data.get("status") != "ok":
                return f"ERROR: {data.get('error', 'actor_meta failed')}"
            return cook_meta_text(data, mid, f"actor_meta({name!r}) -> {mid}",
                                  scope_note=_scope_note(
                                      server, mid, name,
                                      hits=len(data.get("assets") or []),
                                      kind="name_lookup"),
                                  verbose=bool(verbose),
                                  parts_note=_parts_note(data, str(name).strip()))
        except (BridgeError, ValueError) as e:
            return f"ERROR: {e}"

    @mcp.tool()
    def find_anomalies(asset: Optional[str] = None, feature: str = "z",
                       top_k: int = 3, min_dev: float = 0.0,
                       anchor: Optional[List[float]] = None, radius: float = 0.0,
                       min_instances: int = 4, sigma: float = 3.0) -> str:
        """neuromap: SCAN THE SCENE FOR MIS-PLACED / FLOATING / CLIPPING
        OBJECTS - the FIRST tool to reach for when asked whether anything is
        placed wrong, out of place, floating, sunk, hovering, or clipping.
        It answers in ONE call,
        so do NOT hand-inspect with capture_view for this. It compares every
        instance to OTHERS OF ITS OWN ASSET on z/height and returns the ones
        sitting off their group (a floor slab up near the ceiling, a figure
        hovering above its grounded siblings, a prop sunk through the floor).
        Two modes:
        - SCENE-WIDE (default: OMIT asset, or asset="*"/"scene"): sweeps the whole
          loaded scene and returns the global top_k placement outliers - each with
          its asset's normal height band + the actor name. THE anomaly primitive.
          Only assets with >= min_instances (default 4) rank; a lone unique mesh
          has no siblings to compare and is reported unranked, never dropped.
          min_dev floors at 1.0m here.
        - ONE ASSET (pass a wildcard, e.g. "Skeleton_Pose_04"): usage bands (ground
          vs raised/hanging) PLUS that asset's own outliers.
        Baseline = MEDIAN (one outlier cannot drag it); flagged = z off its group
        by >= max(min_dev m, sigma * wobble). Results are CANDIDATES to verify (a
        raised one may be intentional, e.g. a hung lamp). Returns coord + signed
        deviation + sigma + unique actor name -> feed straight to focus_on_asset /
        select_actors to go look. anchor/radius bound the sweep. LIVE query - needs
        the editor, loaded content only. v1 = z/height; scale & rotation need
        per-instance pose (describe_region LoD3), not wired yet."""
        try:
            feat = (feature or "z").lower()
            if feat not in ("z", "height", "elevation"):
                return (f"ERROR: feature={feature!r} not supported yet - v1 ranks "
                        "z/height only. Scale & rotation need per-instance pose; "
                        "use describe_region(level=LoD3) for those for now.")
            a = (asset or "").strip()
            scene_mode = a.lower() in ("", "*", "scene", "all", "anything")
            nid = _next_id("find", "N")
            query: Dict[str, Any] = {
                "op": "find", "class": "*" if scene_mode else a,
                "limit": SCENE_SCAN_LIMIT if scene_mode else 500}
            if radius and float(radius) > 0:
                query["radius"] = float(radius)
            if anchor and len(anchor) >= 2:
                query["anchor"] = [float(anchor[0]), float(anchor[1])]
            data = server._bridge.request(query, nid, timeout=FIND_TIMEOUT_S)
            if data.get("status") != "ok":
                return f"ERROR: {data.get('error', 'find failed')}"
            hits = data.get("hits") or []

            if scene_mode:
                origin = f"find_anomalies(scene, feature={feat}) -> {nid}"
                if not hits:
                    body = ["  # 0 instances loaded - nothing to scan. scan_density "
                            "/ stream_tiles to stream content in, then find_anomalies()"]
                    return vb.view_shell(nid, origin, body,
                                         source="find_anomalies", kind="anomalies")
                # a whole-scene sweep with no metre floor would flag every non-
                # median instance across 200 assets - degenerate. Default 1.0m.
                sc_min_dev = float(min_dev) if float(min_dev) > 0 else 1.0
                flagged, coverage = scan_scene_anomalies(
                    hits, int(min_instances), float(sigma), sc_min_dev)
                total_matched = int(data.get("total_matched", len(hits)))
                return cook_scene_anomalies_text(
                    flagged, coverage, nid, origin, top_k, int(min_instances),
                    float(sigma), sc_min_dev, total_matched)

            origin = f"find_anomalies({asset!r}, feature={feat}) -> {nid}"
            if not hits:
                return cook_find_text(
                    {"class": a, "hits": [], "by_asset": {},
                     "total_matched": 0, "radius": data.get("radius")},
                    nid, origin)
            baseline, mad, ranked = rank_anomalies(hits, feat)
            return cook_anomalies_text(a, "z", len(hits), baseline, mad, ranked,
                                       nid, origin, top_k, min_dev)
        except (BridgeError, ValueError) as e:
            return f"ERROR: {e}"
