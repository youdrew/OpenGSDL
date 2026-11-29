"""Semantic axis MCP tools (v2.3 design + v2.5 fusion: neuromap × NeuroBrowser).

Two tools, two directions across the same seam (the asset identity):

`region_assets_summary(region, top_k)` - OUTBOUND handoff. Turns a described
region into the compact asset inventory a semantic layer needs: the unique
asset identifiers **NeuroBrowser indexes by** (the mesh short name / asset
path - NOT neuromap's cluster-slugged subject names like `grass_tuft03_c1`,
which the v2.3 report flagged as the lookup mismatch), ranked by instance
count, plus a by-class composition rollup.

`semantic_search(query, ...)` - INBOUND fusion (v2.5). Fuzzy, natural-language
search of the LOADED scene by MEANING: NeuroBrowser's local server ranks its
~99k-asset library against the query (BGE-M3 description embeddings), neuromap
joins that ranking to a live scene inventory (which assets are actually placed
here) and then live-locates the top matches. "宝箱" finds the chest even when
nothing in the scene is literally named 宝箱.

The division of labour stays the v2.3 one (design §4): neuromap holds NO
vectors, NO model - the embeddings never leave NeuroBrowser; neuromap only
contributes the ground truth NB cannot know (what is placed in this level,
where) and joins on the asset identity. NeuroBrowser stays reference-only:
we consume its public HTTP API (mcp_server/nb_client.py), never its code.

Scene inventory = TWO bridge sweeps, memoized until refresh_index=true:
  op=find(class="*")      by_asset tally - COMPLETE short-name -> count map
                          (the wire caps only the hits list, never by_asset)
  op=actor_meta(name="*") full asset paths for the top-200-by-count assets
plus asset paths from any cached region snapshots. Join key = the mesh short
name (the tail of NB's asset_path); when a full path is known both sides the
match is pinned exactly (match:path), otherwise it is name-level (match:name).

cook_assets_summary / cook_semantic_text are pure (data -> text) for the
test suite; register(mcp, server) wires the tools onto the shared FastMCP.
"""

from __future__ import annotations

import re
import time
from collections import Counter, OrderedDict
from typing import Any, Dict, List, Optional

from gsdl import viewblocks as vb
from gsdl.encoder import _Block, fdict, fnum

from mcp_server import nav_grid, nav_hints, nav_scope, nb_client
from mcp_server.bridge import BridgeError
from mcp_server.semantic_weak_matches import (
    _family,
    _terms,
    _weak_wording_lines,
    note_kw_confirmed,
    prior_confirmation,
    reset_weak_dedup,
    supports_absence,
    weak_match_lines,
    weak_matches,
)
from mcp_server.semantic_render import (
    cook_assets_summary,
    cook_library_text,
    cook_semantic_text,
    cook_world_text,
)


_counters = {"assets": 0, "sem": 0}

FIND_TIMEOUT_S = 60.0        # a world sweep can outrun the 25s bridge default
INVENTORY_META_LIMIT = 200   # actor_meta wire clamp (NeuroMapMeta.cpp)
# R12-09：每个匹配 live-locate 回来几个实例。R12-08 之前硬编码 3，于是 A02 传了
# `locate=50` 想要更多实例，拿回来的每行仍然只有 3 个——`(3 of 148)` 就是这么来的
# （`locate` 管的是「定位几个匹配」，不是「每个匹配几个实例」，两件事被一个参数名盖住了）。
# 默认从 3 提到 6：`found` 只是同一发 op=find 的 `limit`，**不增加过桥次数**，
# 只多出几个 tile 名；而 count<=6 的资产从此拿到完整 tile 名单（不再挂 `(3 of 5)`）。
# 再多就交给逃生通道 find_by_class（它本来就逐实例列全）。
LOCATE_PER_DEFAULT = 6
_ESCALATION = (100, 1000, 5000)   # auto-deepening NB library depths
DESC_CHARS = 90              # shown description budget (first line)
DESC_MAX = 8                 # how many matches get a description at the economy
                             # grade. Each one is a separate NB HTTP round trip,
                             # so a top_k=50 search used to make 50 of them: that
                             # is where the 12.3s / 12.8k-char worst case in
                             # R12-01 came from. The top of the ranking is what
                             # gets verified anyway; verbose=true restores all.

# {"shorts": {short_lower: {short, count, class, paths}}, "total_instances",
#  "built_at"} - LOADED-content snapshot; None until the first semantic_search.
_inventory: Optional[Dict[str, Any]] = None

# --- NB index-age stamp -----------------------------------------------------
# One memoized /api/health probe per endpoint feeds a footnote when the NB
# library index is old enough to lag the scene. The loop burned ~6 rounds
# rediscovering "door/旗/waterfall missing" against a 500-asset June-28 index
# before anyone said the index age out loud - say it in-band instead.
_NB_HEALTH_TTL_S = 300.0
_NB_INDEX_STALE_DAYS = 7.0
_nb_health_cache: Dict[str, Any] = {"key": None, "at": 0.0, "health": None}


def _nb_index_note_from_health(h: Optional[Dict[str, Any]],
                               now: Optional[float] = None,
                               stale_days: float = _NB_INDEX_STALE_DAYS,
                               ) -> Optional[str]:
    """Pure: NB health dict -> one footnote line, or None when fresh/unknown."""
    if not isinstance(h, dict):
        return None
    built = str(h.get("built_at") or "")
    if not built:
        return None
    try:
        built_t = time.mktime(time.strptime(built[:19], "%Y-%m-%dT%H:%M:%S"))
    except (ValueError, OverflowError):
        return None
    age_days = ((time.time() if now is None else now) - built_t) / 86400.0
    if age_days < stale_days:
        return None
    n = h.get("indexed_assets")
    head = f"{n} assets, " if n is not None else ""
    return (f"  # NB library index: {head}built {built[:10]} "
            f"({int(age_days)}d old) - newer scene content may be missing "
            "from library rankings (index rebuild pending)")


def _nb_index_note(nb_url: Optional[str], nb_key: Optional[str]) -> Optional[str]:
    """Memoized health probe -> footnote. Never raises and never blocks the
    search on a health failure (caches the miss, retries after the TTL)."""
    now = time.time()
    key = nb_url or ""
    if (_nb_health_cache["key"] != key
            or now - _nb_health_cache["at"] >= _NB_HEALTH_TTL_S):
        h: Optional[Dict[str, Any]] = None
        try:
            h = nb_client.health(base=nb_url, api_key=nb_key)
        except nb_client.NBError:
            h = None
        _nb_health_cache.update(key=key, at=now, health=h)
    return _nb_index_note_from_health(_nb_health_cache["health"], now=now)


def _next_id(kind: str = "assets", prefix: str = "A") -> str:
    _counters[kind] += 1
    return f"{prefix}{_counters[kind]}"


def _clean_path(asset_path: str) -> str:
    """`/Game/Res/Grass/grass_tuft_03.grass_tuft_03` ->
    `/Game/Res/Grass/grass_tuft_03` (drop the redundant `.name` object suffix
    UE paths carry, so the path is a clean NeuroBrowser lookup key)."""
    if "." in asset_path:
        head, _, tail = asset_path.rpartition(".")
        if head.rsplit("/", 1)[-1] == tail:
            return head
    return asset_path


def short_from_path(asset_path: str) -> str:
    """NB asset_path -> the mesh short name (the neuromap join key)."""
    return _clean_path(str(asset_path)).rsplit("/", 1)[-1]


def _fvec_m(xyz: List[float]) -> str:
    return "[" + ", ".join(fnum(v) for v in xyz) + "]m"


def _tile_tag(at: Any) -> str:
    """R12-07 改动 1：一个坐标落在哪一块标准 sublevel（`"2_3"` / `"out"` / `""`）。
    映射来自 nav_grid 叶模块；永不抛异常——标注缺失可以，搞坏一次搜索不行。"""
    try:
        return nav_grid.tile_tag(at)
    except (AttributeError, TypeError, ValueError):
        return ""


def _grid_note(tagged: int) -> List[str]:
    """改动 1 的公式脚注（会话预算在 nav_grid）。永不抛异常。"""
    try:
        return nav_grid.grid_note(tagged=tagged)
    except (AttributeError, TypeError, ValueError):
        return []


def _anom_note(query: Any) -> List[str]:
    """R12-07 改动 3 的就地路由：先把调用方自己写的查询词喂给 A 档意图判据，
    再问 nav_hints 要（预算与判据都在那边）。永不抛异常。"""
    try:
        nav_hints.note_anomaly_intent(query)
        return nav_hints.anomaly_hint("semantic")
    except (AttributeError, TypeError, ValueError):
        return []


# ------------------------------------------------------- assets summary (v2.3)

def build_scene_inventory(server, sid: str) -> Dict[str, Any]:
    """TWO bridge sweeps -> the loaded level's unique-asset inventory.

    find(class="*") gives the COMPLETE short->count tally (by_asset is never
    capped); actor_meta(name="*") adds full asset paths + class labels for the
    top-200-by-count assets (its wire clamp); cached region snapshots enrich
    paths for anything already described. Note the two ops count blueprints
    differently (find = one row per BP actor under the BP class name;
    actor_meta = per mesh asset) - the union is kept, presence is what the
    join needs. Raises BridgeError/ValueError with an actionable message."""
    find = server._bridge.request({"op": "find", "class": "*", "limit": 1},
                                  sid, timeout=FIND_TIMEOUT_S)
    if find.get("status") != "ok":
        raise ValueError(find.get("error", "inventory sweep (op=find) failed"))

    shorts: Dict[str, Dict[str, Any]] = {}
    for short, n in (find.get("by_asset") or {}).items():
        shorts[str(short).lower()] = {"short": str(short), "count": int(n),
                                      "class": "?", "paths": []}

    meta = server._bridge.request({"op": "actor_meta", "name": "*",
                                   "limit": INVENTORY_META_LIMIT},
                                  sid, timeout=FIND_TIMEOUT_S)
    if meta.get("status") == "ok":
        for a in meta.get("assets") or []:
            short = str(a.get("asset", ""))
            if not short:
                continue
            rec = shorts.setdefault(short.lower(),
                                    {"short": short, "count": int(a.get("count", 0)),
                                     "class": "?", "paths": []})
            p = _clean_path(str(a.get("asset_path") or ""))
            if p and p not in rec["paths"]:
                rec["paths"].append(p)
            if rec["class"] == "?" and a.get("class"):
                rec["class"] = str(a["class"])

    # cached region snapshots know full paths too - enrich, never add (a cached
    # region may describe content that has since streamed OUT; find() is live).
    for entry in server._store.values():
        snap = entry.get("snapshot")
        if snap is None:
            continue
        for g in snap.groups:
            rec = shorts.get(str(g.short).lower())
            if rec is None:
                continue
            p = _clean_path(g.asset)
            if p and p not in rec["paths"]:
                rec["paths"].append(p)
            if rec["class"] == "?":
                rec["class"] = g.cls

    return {"shorts": shorts,
            "total_instances": int(find.get("total_matched", 0)),
            "built_at": time.strftime("%H:%M:%S")}


def _scene_join(rows: List[Dict[str, Any]],
                shorts: Dict[str, Dict[str, Any]]) -> List[Dict[str, Any]]:
    """NB-ranked library rows -> the ones present in the scene inventory,
    rank order preserved, deduped by scene short. match confidence:
    path  = NB's asset path is a known scene path (pinned exactly)
    name  = scene knows no path for this short (name-level join)
    name~ = scene paths are known and NB's is NOT among them (likely a
            same-named cousin asset - desc may not be this exact mesh)."""
    out: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
    for row in rows:
        p = _clean_path(str(row.get("asset_path") or ""))
        key = p.rsplit("/", 1)[-1].lower()
        rec = shorts.get(key)
        if rec is None or key in out:
            continue
        if p in rec["paths"]:
            conf = "path"
        elif not rec["paths"]:
            conf = "name"
        else:
            conf = "name~"
        cat = str(row.get("category") or "")
        sub = str(row.get("subcategory") or "")
        out[key] = {"short": rec["short"], "count": rec["count"],
                    "cls": rec["class"], "score": row.get("score"),
                    "rank": row.get("rank"), "match": conf, "nb_path": p,
                    # R12-05 改动 2：把 NB 真正的排序信号带出来。unified 路只填
                    # rrf_score / sources（score 恒为 None，所以上面那个 `~score`
                    # 槽从来没打印过东西）。sources = 哪几路检索同时排到了它，
                    # 这是 RRF 下唯一有绝对意义的置信量（rrf 本身是名次的倒数和，
                    # 换个查询就不可比）。
                    "rrf": row.get("rrf_score"),
                    "sources": list(row.get("sources") or []),
                    "category": (cat + "/" + sub) if (cat and sub) else cat}
    return list(out.values())


def _locate_live(server, sid: str, m: Dict[str, Any],
                 anchor: Optional[List[float]], radius: float,
                 per: int = LOCATE_PER_DEFAULT) -> None:
    """One find(op) pinned to the exact short (pattern 'short *' matches the
    C++ haystack 'short label') -> nearest instances into m['found']."""
    q: Dict[str, Any] = {"op": "find", "class": f"{m['short']} *",
                         "limit": max(1, int(per))}
    if radius and float(radius) > 0:
        q["radius"] = float(radius)
    if anchor and len(anchor) >= 2:
        q["anchor"] = [float(anchor[0]), float(anchor[1])]
    else:
        q["from_camera"] = True
    data = server._bridge.request(q, sid, timeout=FIND_TIMEOUT_S)
    if data.get("status") != "ok":
        raise ValueError(data.get("error", "locate find failed"))
    m["live_total"] = int(data.get("total_matched", 0))
    m["found"] = [{"at": h.get("at") or [0, 0, 0], "dist": h.get("dist", 0)}
                  for h in (data.get("hits") or [])[:per]]


# ------------------------------------------------------ cook: semantic (pure)

def _note_intent(text: Any) -> None:
    """R12-05 改动 6b：把调用方自己写的查询词喂给尺寸意图判据。永不抛异常。"""
    try:
        nav_hints.note_intent(text)
    except (AttributeError, TypeError, ValueError):
        pass


def _scope_note(server, rid: str, *args: Any,
                hits: Optional[int] = None,
                weak: bool = False) -> List[str]:
    """Coverage footnote for a LOADED-only search (nav_scope owns the tile
    facts). `hits` = library matches actually placed in the loaded scene;
    0 switches the footnote to its stop-signal wording, because on a "does this
    exist at all" question the old "N tiles still unseen" line reads as a ban on
    concluding. `weak` = R12-08 修复 2: hits>0 but not one of them is keyword-
    confirmed, and this session never confirmed the concept either - that
    supports the same negative conclusion 0 hits does, so it takes the same
    stop-signal wording instead of the "N tiles still unseen" one that was
    silently overriding the WEAK MATCH note.
    Never raises - a missing footnote must not break a search."""
    try:
        return nav_scope.coverage_lines_for(server, rid, *args, hits=hits,
                                            weak=weak)
    except (AttributeError, BridgeError, ValueError, OSError):
        return []


def register(mcp, server) -> None:
    """server: the mcp_server.server module (owns the region cache _store and
    the file bridge)."""

    # R12-09 检索层修复：`neuromap's` 是一个独立 token，让本工具在裸 `neuromap`
    # 查询下 39/39 次命中前排，而它八轮只有 15 次真调用（74 次召回，R12-08 记录的
    # 「召回 46 转化 6」也是它）。改成 `this server's`，语义不变，席位让出。
    @mcp.tool()
    def region_assets_summary(region: Optional[str] = None, top_k: int = 20) -> str:
        """Compact asset inventory of a described region, in a shape ready to hand
        off to a semantic index (NeuroBrowser): the region's UNIQUE assets ranked
        by instance count, each shown with the mesh short name and asset path
        NeuroBrowser indexes by (not this server's cluster subject names), plus a
        by-class composition rollup. Feed the emitted names to NeuroBrowser
        (search_desc / asset_description) for category + scene_tags, then
        synthesize a scene summary. Pure over the cache - no probe, no LLM.
        Defaults to the most recent region; top_k caps the asset list."""
        try:
            if region:
                entry = server._store.get(region)
                rid = region
            elif server._store:
                rid = next(reversed(server._store))
                entry = server._store[rid]
            else:
                return "ERROR: no cached region; call describe_region first."
            if entry is None:
                return (f"ERROR: region {region!r} not cached "
                        f"(cached: {', '.join(server._store) or 'none'}).")
            # memo per (entry, top_k): the summary is pure over the snapshot, so
            # the same region needs no recompute (v2.3 acceptance, optional #4).
            # Lives ON the entry dict - a refresh/load builds a NEW entry, which
            # drops the memo for free; persist_regions whitelists its fields and
            # never serialises this key.
            memo = entry.setdefault("_assets_summary", {})
            hit = memo.get(int(top_k))
            if hit is not None:
                return hit
            groups = entry["snapshot"].groups
            aid = _next_id()
            text = cook_assets_summary(
                aid, rid, groups, int(top_k),
                f"region_assets_summary({rid}, top_k={int(top_k)}) -> {aid}")
            memo[int(top_k)] = text
            return text
        except (ValueError, KeyError) as e:
            return f"ERROR: {e}"

    @mcp.tool()
    def semantic_search(query: str, top_k: int = 5, locate: int = 3,
                        category: Optional[List[str]] = None,
                        anchor: Optional[List[float]] = None,
                        radius: float = 0.0, search_k: int = 0,
                        refresh_index: bool = False,
                        scope: str = "scene", verbose: bool = False,
                        locate_per: int = LOCATE_PER_DEFAULT) -> str:
        """Fuzzy, natural-language search of the LOADED scene by MEANING -
        "宝箱" finds the chest assets even when nothing is literally named 宝箱.
        NeuroBrowser ranks its asset library against the query (unified RRF over
        name + visual + description, each path skipped if its capability is off);
        neuromap joins that ranking to a live scene inventory and live-locates the
        top matches (nearest instance from
        anchor=[x,y] or the editor camera; radius>0 bounds the locate circle).
        First call builds the inventory (2 editor sweeps, ~1-2s) and memoizes
        it - pass refresh_index=true after edits or tile streaming. locate=N
        limits the per-match live find calls (0 = join only, no extra editor
        round trips); locate_per=M (default 6) is how many INSTANCES each of
        those calls brings back - raise it when you need every instance's tile
        (that is what the `tile:a,b(M of N)` suffix is telling you), it costs
        no extra round trip, only output; category filters by NB category; search_k forces the
        library depth (default auto-deepens 100 -> 1000 -> 5000 until top_k
        scene hits). Needs BOTH the UE editor (bridge) and the NeuroBrowser
        search server (its address is resolved at call time - local or cloud -
        by the NeuroBrowser plugin; NEUROMAP_NB_URL overrides for offline/dev).
        scope picks the search space: "scene" (default - NB ranking joined to
        the LOADED level and live-located), "library" (NB's ranking as-is, no
        scene check - what COULD be placed), "world" (the Vector Atlas: which
        VISITED areas of the whole map resemble the query - cells accumulate
        from viewport_gist, so an empty atlas means gist some views first).
        Context economy: the top matches carry a description (one NB call each,
        so only the first few are fetched) and per-hit bookkeeping is printed
        only when it is a warning - verbose=true for every description plus the
        full per-hit detail. Scene scope reports how much of the world was
        actually loaded when the coverage is partial.
        For literal name/glob search use search_subjects / find_by_class;
        for one region's inventory use region_assets_summary."""
        global _inventory
        try:
            if not query or not str(query).strip():
                return "ERROR: query is empty (e.g. \"宝箱\" or \"broken wooden bridge\")."
            q = str(query).strip()
            _note_intent(q)          # R12-05 改动 6b
            sc = str(scope or "scene").strip().lower()
            if sc not in ("scene", "library", "world"):
                return ("ERROR: scope must be one of [scene, library, world]; "
                        f"got {scope!r} (no silent fallback).")
            sid = _next_id("sem", "SEM")

            if sc == "library":
                nb_url, nb_key = nb_client.resolve_endpoint(server._bridge, sid)
                resp = nb_client.search_unified(
                    q, max(1, int(top_k)),
                    visual_weight=1.0, desc_weight=1.0, sql_weight=1.0,
                    categories=category, base=nb_url, api_key=nb_key)
                return cook_library_text(
                    sid, q, list(resp.get("results") or []), resp,
                    f"semantic_search({q!r}, scope=\"library\") -> {sid}",
                    nb_index_note=_nb_index_note(nb_url, nb_key))

            if sc == "world":
                from mcp_server import gist_tools
                nb_url, nb_key = nb_client.resolve_endpoint(server._bridge, sid)
                emb = nb_client.embed_text(q, base=nb_url, api_key=nb_key)
                vec = emb.get("vector") or []
                if not vec:
                    return ("ERROR: NB /api/embed/text returned no vector "
                            "(visual capability off?)")
                atlas = gist_tools.atlas_for(server)
                cells = atlas.query(vec, top_k=max(1, int(top_k)))
                return cook_world_text(
                    sid, q, cells, atlas.status(), emb,
                    f"semantic_search({q!r}, scope=\"world\") -> {sid}")

            if _inventory is None or refresh_index:
                _inventory = build_scene_inventory(server, sid)
            shorts = _inventory["shorts"]
            if not shorts:
                return ("ERROR: scene inventory is empty - the loaded world has "
                        "0 mesh instances (is a level open? scan_density to check).")

            # Where is NeuroBrowser's search server right now? NeuroBrowser owns
            # the local/cloud decision (op=nb_endpoint -> its C++ resolver); we
            # just get told and pass it through, so this tool never hard-codes a
            # server. NEUROMAP_NB_URL still overrides for offline/dev.
            nb_url, nb_key = nb_client.resolve_endpoint(server._bridge, sid)

            want = max(1, int(top_k))
            depths = ((max(1, min(int(search_k), 50000)),) if int(search_k) > 0
                      else _ESCALATION)
            rows: List[Dict[str, Any]] = []
            matches: List[Dict[str, Any]] = []
            searched_k = 0
            for K in depths:
                resp = nb_client.search_unified(
                    q, K,
                    # balanced RRF: sql + visual + desc weighted equally, so a
                    # query hits by name, by look, AND by description (each path
                    # NB skips if its capability is disabled).
                    visual_weight=1.0, desc_weight=1.0, sql_weight=1.0,
                    categories=category,
                    base=nb_url, api_key=nb_key,
                )
                searched_k = K
                rows = list(resp.get("results") or [])
                matches = _scene_join(rows, shorts)
                if len(matches) >= want or len(rows) < K:
                    break
            matches = matches[:want]

            library_only: List[str] = []
            for row in rows:
                s = short_from_path(str(row.get("asset_path") or ""))
                if s.lower() not in shorts:
                    library_only.append(s)
                if len(library_only) >= 3:
                    break

            for m in matches[:max(0, int(locate))]:
                try:
                    _locate_live(server, sid, m, anchor, radius,
                                 per=max(1, int(locate_per)))
                except (BridgeError, ValueError) as e:
                    m["found"] = None
                    m["locate_error"] = str(e)

            # one NB round trip per description: cap it at the top of the
            # ranking unless the caller explicitly asked for the lot.
            for m in (matches if verbose else matches[:DESC_MAX]):
                try:
                    d = nb_client.asset_description(m["nb_path"],
                                                    base=nb_url, api_key=nb_key)
                except nb_client.NBError:
                    d = None
                if d:
                    line = str(d).strip().splitlines()[0]
                    m["desc"] = line[:DESC_CHARS] + ("…" if len(line) > DESC_CHARS else "")

            # honest source labelling: report the engines NB actually ran (it
            # returns capabilities_used/failed), so `via` matches search_unified
            # and does not claim "desc" when desc was skipped -> sql+visual.
            return cook_semantic_text(sid, q, matches, library_only, _inventory,
                                      searched_k, want,
                                      f"semantic_search({q!r}) -> {sid}",
                                      caps_used=resp.get("capabilities_used"),
                                      caps_failed=resp.get("capabilities_failed"),
                                      nb_index_note=_nb_index_note(nb_url, nb_key),
                                      scope_note=_scope_note(
                                          server, sid, q, hits=len(matches),
                                          # 修复 2：判定必须发生在 cook 之前，
                                          # 因为 weak_match_lines 会把本发的 kw
                                          # 佐证写进会话记忆，之后再问就不是
                                          # 「此前」了。
                                          weak=supports_absence(
                                              matches,
                                              resp.get("capabilities_used"), q)),
                                      nb_warnings=list(resp.get("warnings") or []),
                                      verbose=bool(verbose),
                                      anom_note=_anom_note(q))
        except nb_client.NBError as e:
            return f"ERROR: {e}"
        except (BridgeError, ValueError, KeyError) as e:
            return f"ERROR: {e}"
