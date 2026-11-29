"""Loaded-world coverage, streamed-tile state, and load-budget policy."""

from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from gsdl.encoder import fnum
from mcp_server.bridge import BridgeError
from mcp_server.nav_grid import parse_tile, reset_grid_note
from mcp_server.nav_hints import (
    reset_actor_meta_hint,
    reset_anomaly_hint,
    reset_cluster_hint,
)

DEFAULT_LOAD_BUDGET = 6
UNLOAD_TIMEOUT_S = 90.0  # 卸载要 FlushLevelStreaming + 全量 GC，和加载同一个量级
def cap_radius_load(max_tiles: int, load_budget: int) -> int:
    """Cap a blind radius load before it can exceed the steady-state budget."""
    peak = int(max_tiles)
    budget = int(load_budget)
    if budget > 0:
        peak = max(1, min(peak, budget))
    return peak
# --------------------------------------------------- sublevel coverage (shared)
# "What did this search NOT see?" - the coverage facts every LOADED-only tool
# (semantic_search / find_by_class / actor_meta) needs and, until R12-02, none of
# them printed. R12-01's #1 root cause: the model answered "the whole scene" from
# the 23 tiles that happened to be streamed in, because no return body ever said
# how big the unseen part was.
#
# Two sources, both cheap:
#   op=scan  -> tiles_total / tiles_loaded (exact, whole project) + the 128
#               nearest tile rows with their loaded flag (measured 215 ms)
#   the level FOLDER on disk -> the COMPLETE standard-tile roster of one world.
#               A tile package sits at
#               /Game/PreviewMap/WLarge_N/Heightmap/Heightmap_x2_y2/Heightmap_x2_y2_1_0
#               and that directory holds exactly this world's 64 `_<i>_<j>`
#               levels; the `_dixia`/`_yincang` specials live under OtherLevels/,
#               so "standard tile" falls out of the layout instead of a regex
#               guess. The 128-tile wire window can never give this (it returned
#               only 37 of the 64), so the roster has to come from disk.
# Memoized with a TTL and invalidated by stream_tiles (which changes what is
# loaded). Every helper degrades to None instead of raising - a missing footnote
# must never break a search.

_BARE_IJ_RE = re.compile(r"(?<![\w-])(\d{1,2})_(\d{1,2})(?![\w-])")
COVERAGE_TTL_S = 300.0
COVERAGE_WINDOW = 128        # the C++ max_tiles hard clamp (NeuroMapNav.cpp)
COVERAGE_NAME_CAP = 8        # how many tile names one footnote may spell out

_coverage_cache: Dict[str, Any] = {"at": 0.0, "data": None}
_roster_cache: Dict[str, Any] = {}
# R12-03: which SCOPE footnote variants this process has already spelled out in
# full, keyed variant -> the coverage state it described. One MCP process = one
# `claude -p` session, so this is a per-session budget. Repeating the same
# sentence 16 times (R12-02 B02) bought nothing but context; a state change
# (stream_tiles moved the loaded count) is genuinely new and re-earns the full
# text. The NAMED-tile branches never consult this - they are executable
# instructions about the tiles the caller just asked for, not background facts.
_scope_seen: Dict[str, str] = {}
def world_roster(project_dir: Path, package: str) -> Optional[List[str]]:
    """COMPLETE standard-tile name list for the world owning `package`, read
    from the level folder on disk (no bridge round trip). Memoized per folder.
    None when the path cannot be resolved - callers then fall back to the
    (truncated) wire window and say so."""
    pkg = str(package or "")
    if not pkg.startswith("/Game/"):
        return None
    folder = pkg.rsplit("/", 1)[0]
    if folder in _roster_cache:
        return _roster_cache[folder]
    rows: Optional[List[str]] = None
    try:
        d = Path(project_dir) / "Content" / folder[len("/Game/"):]
        if d.is_dir():
            names = sorted(p.stem for p in d.glob("*.umap") if parse_tile(p.stem))
            rows = names or None
    except OSError:
        rows = None
    _roster_cache[folder] = rows
    return rows


def invalidate_coverage() -> None:
    """stream_tiles just changed what is loaded - drop the memo."""
    _coverage_cache.update(at=0.0, data=None)


def coverage_cached() -> Optional[Dict[str, Any]]:
    """The memoized coverage snapshot WITHOUT probing the bridge (None when
    cold). R12-05 改动 3 needs a real tile name for the radius footnote, and a
    footnote must never be worth an extra editor round trip - stream_tiles is
    already the slowest tool we have."""
    if _coverage_cache["data"] is None:
        return None
    if time.time() - float(_coverage_cache["at"]) >= COVERAGE_TTL_S:
        return None
    return _coverage_cache["data"]


# R12-05 改动 3：radius 模式的成本/无效自曝。
# 本工程已确证的事实：越界归属把 tile 的 bbox 撑爆（最夸张的一块约 191 公里宽），
# 于是几乎每块 tile 的 bbox 都罩住相机 —— radius 筛选基本失效，`in_radius` 不是
# 一个距离答案。R12-04 的 F02 就是这么死的：stream_tiles(radius=2000, max_tiles=80)
# 三发烧掉 223.9s（占全题 306s 的 73%），换回来的加载集跟问题无关。
# 触发判据（二选一，都是从返回体里量出来的，不猜）：
#   1) in_radius >= RADIUS_BLOAT_MIN —— 半径没起到筛选作用（健康的世界里
#      radius=500m 顶多罩住个位数的邻块，而这里动辄全世界）；
#   2) skipped > 0 —— 半径选中的块数超过了预算上限，同样说明它没在筛。
# 每会话完整措辞一次，之后一行提醒（一发 radius 调用本身就要几十秒，提醒很便宜）。
RADIUS_BLOAT_MIN = 8
_radius_warned: Dict[str, int] = {"n": 0}


def reset_radius_warn() -> None:
    """忘掉 radius 自曝的会话预算（测试接缝）。"""
    _radius_warned["n"] = 0


def radius_futility_lines(data: Dict[str, Any],
                          cov: Optional[Dict[str, Any]] = None) -> List[str]:
    """radius 模式返回体该带的自曝行。空列表 = 这次半径确实起到了筛选作用。

    纯函数（`cov` 是调用方在 invalidate 之前抓下来的快照，可以是 None）。
    永远同时给出**可照抄的替代写法**——R12-04 的 0 命中脚注证明了「只说别走这条
    路、不说该走哪条」会把模型锁死在原地。"""
    in_radius = int(data.get("tiles_in_radius", 0) or 0)
    skipped = int(data.get("tiles_skipped", 0) or 0)
    if in_radius < RADIUS_BLOAT_MIN and skipped <= 0:
        return []
    if _radius_warned["n"]:
        return ["  # (radius still does not discriminate here - load by "
                "tile_names=[...], see the note above)"]
    _radius_warned["n"] += 1
    cov = cov or {}
    world = str(cov.get("world") or "")
    if not world:                       # 退路：从刚加载的块名里反推世界名
        for n in (data.get("loaded") or []):
            p = parse_tile(str(n))
            if p:
                world = p[0]
                break
    pick = ""
    for n in (cov.get("std_unloaded") or []):
        pick = str(n)
        break
    out = [f"  # ⚠ radius mode does not discriminate in THIS project: "
           f"in_radius={in_radius} because out-of-bounds actors inflate the tile "
           "bboxes (the widest is ~191 km across), so nearly every tile's bbox "
           "covers any camera. The number is not a distance answer, and every "
           "sweep pays the full streaming budget (measured: 3 radius calls = "
           "223.9s, all useless)."]
    if pick:
        out.append(f'  # load BY NAME instead: stream_tiles(tile_names=["{pick}"])'
                   "   <- copy this line, it runs as is")
    else:
        out.append('  # load BY NAME instead: stream_tiles(tile_names=["<exact '
                   'sublevel name>"]) - names come from the call below')
    out.append("  # exact names + which are already loaded: "
               + (f'scan_density(world="{world}")' if world else "scan_density()")
               + "   <- copy this line, it runs as is")
    return out


def reset_scope_dedup() -> None:
    """Forget which scope footnotes were already spelled out (test seam).
    R12-04 起顺带清掉 actor_meta 就地路由的预算——两者都是「本会话已经说过什么」，
    一个测试想要干净起点时要的是全部，而不是一半。R12-05 再加上 radius 自曝，
    R12-06 加上聚类路由，R12-07 加上解析网格脚注与 find_anomalies 路由。"""
    _scope_seen.clear()
    reset_actor_meta_hint()
    reset_radius_warn()
    reset_cluster_hint()
    reset_grid_note()
    reset_anomaly_hint()


def coverage(server, rid: str) -> Optional[Dict[str, Any]]:
    """Memoized coverage snapshot, or None when it cannot be measured.

    {total, loaded, loaded_names, loaded_exact, world, std (complete roster),
     std_loaded, std_unloaded, roster_from_disk}
    `loaded_exact` = every loaded tile fell inside the wire window, so "not in
    loaded_names" really does mean "not loaded" (measured, not assumed)."""
    now = time.time()
    if (_coverage_cache["data"] is not None
            and now - float(_coverage_cache["at"]) < COVERAGE_TTL_S):
        return _coverage_cache["data"]
    try:
        data = server._bridge.request(
            {"op": "scan", "cell": 100000.0, "top_k": 1,
             "max_tiles": COVERAGE_WINDOW}, f"{rid}c")
    except (BridgeError, ValueError, AttributeError):
        return None
    if data.get("status") != "ok" or not data.get("world_composition"):
        return None
    cov = coverage_from_scan(data, getattr(server._bridge, "project_dir", None))
    _coverage_cache.update(at=now, data=cov)
    return cov


def coverage_from_scan(data: Dict[str, Any], project_dir: Optional[Path],
                       want_world: str = "") -> Dict[str, Any]:
    """Pure: an op=scan wire dict (+ the project dir for the on-disk roster)
    -> the coverage snapshot. Split out so the tests can pin it without an
    editor. `want_world` scopes to a named world instead of the camera's."""
    tiles = data.get("tiles") or []
    loaded_names = [str(t.get("name") or "") for t in tiles if t.get("loaded")]
    total = int(data.get("tiles_total", 0))
    loaded = int(data.get("tiles_loaded", 0))

    # "the world" = the one asked for, else the world holding the MOST LOADED
    # standard tiles. Not "the world under the camera": a focus_on_asset in the
    # middle of a run moves the camera, and the footnote then described a world
    # the question was never about (measured: a search answered from 17 loaded
    # x2_y2 tiles reported "x1_y2 has 64 tiles, 1 loaded"). Loaded content is
    # what these tools can actually see, so anchor on it - it does not move.
    want = (want_world or "").strip().lower()
    tally: Dict[str, int] = {}
    for n in loaded_names:
        p = parse_tile(n)
        if p:
            tally[p[0]] = tally.get(p[0], 0) + 1
    world = ""
    if want:
        world = (want_world or "").strip()
    elif tally:
        world = max(sorted(tally), key=lambda w: tally[w])
    else:
        for t in tiles:
            p = parse_tile(str(t.get("name") or ""))
            if p:
                world = p[0]
                break

    # the package of ANY tile fixes the level folder; a sibling world lives in
    # the folder next door, so a world with nothing in the window still resolves
    package, sibling = "", ""
    for t in tiles:
        p = parse_tile(str(t.get("name") or ""))
        pkg = str(t.get("package") or "")
        if not (p and pkg):
            continue
        sibling = sibling or pkg
        if world and p[0].lower() == world.lower():
            package = pkg
            break
    if world and not package and sibling:
        package = sibling.rsplit("/", 2)[0] + f"/{world}/{world}_0_0"
    heightmap_dir = package.rsplit("/", 2)[0] if package else ""

    std = world_roster(project_dir, package) if (project_dir and package) else None
    from_disk = std is not None
    if std is None and world:
        # no folder -> fall back to whatever standard tiles the window showed
        std = sorted({str(t.get("name")) for t in tiles
                      if (parse_tile(str(t.get("name") or "")) or ("",))[0] == world})
    std = std or []
    loaded_set = set(loaded_names)
    # every tile the window DID show, with its measured flag: a named tile that
    # appears here is answered exactly, whether or not the window happened to
    # catch all of the project's loaded tiles.
    seen = {str(t.get("name") or ""): bool(t.get("loaded")) for t in tiles}
    return {
        "total": total, "loaded": loaded, "seen": seen,
        "loaded_names": loaded_names, "loaded_exact": len(loaded_names) == loaded,
        "loaded_unseen": max(0, loaded - len(loaded_names)),
        "window": len(tiles), "world": world,
        "std": std,
        "std_loaded": [n for n in std if n in loaded_set],
        "std_unloaded": [n for n in std if n not in loaded_set],
        "special_loaded": [n for n in loaded_names if not parse_tile(n)],
        "roster_from_disk": from_disk,
        "heightmap_dir": heightmap_dir, "project_dir": project_dir,
    }


# ------------------------------------------------- R12-09: sublevel 加载预算
#
# 用户给的硬事实：「一般最多同时开 6 个 sublevel 就会非常卡了。这个 load/unload
# 的操作会由人实现，在这里应该由 qwen 的上一级 harness 来实现。」
#
# 八轮 loop 全程加载集从 24/64 一路涨到 34/64、`project_loaded` 最高 94 —— 因为
# stream_tiles 只有加载路径，**从来不卸载，只进不出**。R12-08 的 B 段同工具往返
# 变慢 2.2~2.6 倍（find_by_class 1.05s->2.30s、capture_view 2.91s->7.46s）就是
# 这么来的，报告 §3 已判定为「环境劣化，不是题目难度」。
#
# 预算不该让模型管（它没有这个信息，也没有这个动机），所以放在 MCP 层。
#
# 淘汰策略 = **距工作集的网格距离，最远的先卸**（不是 LRU）：它只依赖「谁被加载着」
# 这一个读数，跨 MCP 进程重启依然正确，而且直接对齐「留下你正在看的那几块」的意图。
# 距离口径：网格 Chebyshev 距离（相邻块含斜角=1），对 `<world>_<i>_<j>` 标准块成立。
#
# ⚠ 为什么**不能**用 coverage() 的 std_loaded 当加载集（实测踩到的坑）：
#   op=scan 的 tiles 是个**窗口**，C++ 侧 `NMaxTiles = Clamp(max_tiles, 0, 128)` 写死上限
#   128，而本工程有 5514 个 sublevel，窗口按关卡列表顺序取前 128 个、**不优先取已加载的**。
#   2026-07-29 实测：编辑器实际 `tiles_loaded=9`，窗口里只看得见 4 个
#   （`loaded_exact=False`, `loaded_unseen=5`）。拿它当加载集会**系统性少数**，
#   预算该触发的时候不触发——第一版就是这么静默失效的。
#
# 所以改用**本进程的流入台账**：每次 stream_tiles 成功后把 C++ 回报的 `loaded` 记下来。
#   - 完备：我们自己加载了什么，一个不漏；
#   - 与 C++ 的安全模型口径一致：unload_tiles 本来也只肯卸 wire 自己建的
#     RF_Transient 关卡（用户在 Levels 窗口手开的一律 skipped_foreign），
#     所以「我们能卸的」恰好就是「我们加载过的」；
#   - 跨进程残留（上一个 MCP 进程流入、编辑器还留着的）用窗口可见的那部分兜底，
#     两者取并集。真实总数（C++ 的 tiles_loaded）照实写进自曝行，不假装看得全。
_streamed: Dict[str, int] = {}      # tile 名 -> 流入序号（dict 保序，越早越前）
_stream_seq = {"n": 0}


def note_streamed(names: List[str]) -> None:
    """记下本进程刚流入的 tile（幂等：已在台账里的不改次序）。"""
    for n in names:
        s = str(n or "").strip()
        if s and s not in _streamed:
            _stream_seq["n"] += 1
            _streamed[s] = _stream_seq["n"]


def forget_streamed(names: List[str]) -> None:
    """这些 tile 已经交还引擎，从台账里划掉。"""
    for n in names:
        _streamed.pop(str(n or "").strip(), None)


def streamed_tiles() -> List[str]:
    """本进程当前still持有的流入 tile（按流入先后）。测试接缝。"""
    return [k for k, _ in sorted(_streamed.items(), key=lambda kv: kv[1])]


def reset_streamed() -> None:
    """忘掉流入台账（测试接缝）。"""
    _streamed.clear()
    _stream_seq["n"] = 0
def plan_eviction(std_loaded: List[str], keep: List[str],
                  budget: int) -> List[str]:
    """哪些已加载的标准 tile 该交还给引擎？纯函数（无桥、无 IO），供测试钉。

    `std_loaded` 当前已加载的标准 tile 名单；`keep` 本次要保住的（刚加载的 +
    调用方点名的）；`budget` 允许同时加载的块数上限。
    返回**最远的先排**的待卸名单；budget<=0（关闭预算）或没超额时返回 []。
    keep 里的块永不入选，即使 keep 本身就比 budget 多 —— 调用方明确要的东西
    不能被我们偷偷卸掉（宁可超预算，也要如实在返回体里说超了）。
    """
    if budget <= 0:
        return []
    loaded = [n for n in dict.fromkeys(std_loaded) if n]
    if len(loaded) <= budget:
        return []
    keep_set = {n for n in keep if n}
    anchors = [p for p in (parse_tile(n) for n in keep_set) if p]

    def _dist(name: str) -> float:
        """离工作集最近的那一步有多远；解析不出网格坐标的块排最后卸（保守）。"""
        p = parse_tile(name)
        if not p or not anchors:
            return -1.0
        return min(max(abs(p[1] - a[1]), abs(p[2] - a[2])) for a in anchors)

    victims = [n for n in loaded if n not in keep_set]
    # 最远的先卸；同距离按名字定序，保证同样输入给同样输出（可复现）
    victims.sort(key=lambda n: (-_dist(n), n))
    over = len(loaded) - budget
    return victims[:max(0, min(over, len(victims)))]


def cook_budget_lines(held_before: int, budget: int,
                      unload: Optional[Dict[str, Any]],
                      planned: List[str],
                      world: str = "",
                      editor_total: Optional[int] = None) -> List[str]:
    """预算管理的自曝行。纯函数。`unload` 是 op=unload_tiles 的返回 dict
    （None = 没做卸载：没超额 / 预算关闭 / 卸载不可用）。
    `held_before` = 卸载前我们持有的块数；`editor_total` = C++ 回报的编辑器
    实际已加载总数（含用户自己开的、含非标准关卡），拿不到就 None。

    纪律（八轮验证过的）：严格条件触发、不砍逃生通道、卸了什么必须逐块说清。
    """
    out: List[str] = []
    extra = (f"; editor holds {editor_total} level(s) in total"
             if editor_total is not None and editor_total != held_before else "")
    if unload is not None:
        freed = unload.get("unloaded") or []
        dirty = unload.get("skipped_dirty") or []
        # 老插件把「当前关卡」也塞进 skipped_dirty，新插件拆开了；缺字段就是空。
        current = unload.get("skipped_current_level") or []
        foreign = unload.get("skipped_foreign") or []
        mb = unload.get("freed_mb")
        now = held_before - len(freed)
        if freed:
            out.append(f"  # load budget {budget}: was holding {held_before}, "
                       f"UNLOADED {len(freed)} furthest from what you just asked "
                       f"for -> {now} held now"
                       + (f" ({fnum(mb)} MB freed)" if mb else "") + extra)
            out.append(f"  #   given back: {', '.join(str(n) for n in freed)}")
            out.append("  #   they are on disk, not gone - stream_tiles(tile_names=[...]) "
                       "re-loads any of them")
        if dirty:
            # R12-09 查实：这个 dirty 基本不是用户的编辑，是引擎自己写的——
            # ALandscapeProxy::FixupSharedData 在 actor 注册时比对父 Landscape 的
            # 共享 LOD 属性，不符即写回并 MarkPackageDirty，全程无日志。
            # 所以措辞不能说「会丢掉你的编辑」（旧版就是这么说的，是错的），
            # 但也不能承诺能卸——这些块在本进程余生都卸不掉，只能重启编辑器。
            out.append(f"  # NOT unloaded - {len(dirty)} package(s) are marked dirty "
                       f"(usually the engine's own landscape fixup on load, not your "
                       f"edits) and stay resident for this editor session: "
                       f"{', '.join(str(n) for n in dirty)}")
        if current:
            out.append(f"  # NOT unloaded - this is the editor's CURRENT level, UE "
                       f"forbids unloading it (switch current level to release): "
                       f"{', '.join(str(n) for n in current)}")
        if foreign:
            # C++ 只卸 wire 自己建的 RF_Transient 关卡，用户在 Levels 窗口手动打开的
            # 一律 skipped_foreign。这条要说出来，否则模型会以为预算没生效。
            out.append(f"  # left alone (YOU opened these in the editor, not us): "
                       f"{', '.join(str(n) for n in foreign)}")
        if not freed and not dirty and not current and not foreign:
            out.append(f"  # load budget {budget}: nothing could be handed back "
                       f"this call (still holding {held_before}){extra}")
        # 卸完还超预算：把「收窄范围」这条路给足，别让调用方以为已经安全了
        if budget > 0 and now > budget:
            out.append(f"  # STILL {now} sublevel(s) held, over the ~{budget}-tile "
                       "comfort budget - the editor gets measurably slower past "
                       "this on EVERY tool call. Narrow the range (fewer "
                       "tile_names, smaller radius), save the dirty levels so "
                       "they can be released, or restart the editor.")
        return out
    # 没卸载：只有真超阈值才出这一行（严格条件触发，避免每发都刷）
    if budget > 0 and held_before > budget:
        where = f" of {world}" if world else ""
        out.append(f"  # {held_before} sublevel(s) streamed in{where}, over the "
                   f"~{budget}-tile comfort budget - past this the editor slows "
                   f"down measurably (every tool round trip, not just this one)"
                   + extra)
        if planned:
            out.append("  # could not hand any tile back this call. Narrow the range "
                       "(fewer tile_names, smaller radius), save the dirty levels so "
                       "they can be released, or restart the editor.")
    return out


def tiles_named_in(text: str, cov: Dict[str, Any]) -> List[str]:
    """Which sublevels did the CALLER point at in its own arguments? Accepts
    both the full name (`Heightmap_x2_y2_3_3`) and the bare grid index the
    questions are written in (`3_3`), resolved against the scoped world.
    Only tiles that REALLY exist come back - a full name from another world is
    confirmed against that world's level folder, never invented."""
    known = {n.lower(): n for n in (cov.get("std") or [])}
    world = cov.get("world") or ""
    hm_dir, proj = cov.get("heightmap_dir") or "", cov.get("project_dir")
    out: List[str] = []
    hay = str(text or "")
    for tok in re.findall(r"Heightmap_x\d+_y\d+_\d+_\d+", hay, re.IGNORECASE):
        n = known.get(tok.lower())
        if n is None and hm_dir and proj:
            p = parse_tile(tok)
            other = world_roster(proj, f"{hm_dir}/{p[0]}/{tok}") if p else None
            n = {k.lower(): k for k in (other or [])}.get(tok.lower())
        if n and n not in out:
            out.append(n)
    if world:
        for i, j in _BARE_IJ_RE.findall(hay):
            n = known.get(f"{world}_{i}_{j}".lower())
            if n and n not in out:
                out.append(n)
    return out


def _name_list(names: List[str], cap: int = COVERAGE_NAME_CAP) -> str:
    shown = names[:cap]
    tail = f", +{len(names) - len(shown)} more" if len(names) > len(shown) else ""
    return ", ".join(shown) + tail


def _scope_state(cov: Dict[str, Any]) -> str:
    """Fingerprint of what the SCOPE footnote would say. Same fingerprint =
    same sentence = nothing new to tell the model."""
    world, std = cov.get("world") or "", cov.get("std") or []
    if world and std:
        return f"{world}:{len(cov.get('std_loaded') or [])}/{len(std)}"
    return f"*:{int(cov.get('loaded', 0))}/{int(cov.get('total', 0))}"


def _scope_brief(cov: Dict[str, Any]) -> str:
    """The one-line reminder that replaces an already-spelled-out footnote."""
    world, std = cov.get("world") or "", cov.get("std") or []
    if world and std:
        return (f"  # (scope unchanged: {len(cov.get('std_loaded') or [])}/"
                f"{len(std)} tiles loaded)")
    return (f"  # (scope unchanged: {int(cov.get('loaded', 0))}/"
            f"{int(cov.get('total', 0))} sublevels loaded)")


def coverage_lines(cov: Optional[Dict[str, Any]],
                   named: Optional[List[str]] = None,
                   hits: Optional[int] = None,
                   kind: str = "sweep",
                   weak: bool = False) -> List[str]:
    """Pure-ish: coverage snapshot -> the footnote lines a LOADED-only return
    body should carry. EMPTY when everything is loaded (a fully covered search
    pays zero context for this), so the note only ever appears when it is true.

    `hits` = how many things THIS call actually matched in the loaded scene.
    0 flips the SCOPE footnote to its stop-signal wording: R12-02 measured that
    the plain "the other 51 tiles are invisible here" reads, on a question whose
    answer is "no such thing exists", as "you are not allowed to stop yet"
    (B02: 6 calls -> 34, +437% chars). The unloaded tiles are a different PATCH
    OF THE SAME WORLD, not a different era or asset family, and the footnote now
    says so, so that "none found" stays a legal reading.

    `kind` = what the CALLING tool is bounded by. R12-05 改动 1，两条修正：

      "sweep" (find_by_class / semantic_search): the result set really is
        bounded by which tiles are streamed in, so the tile arithmetic is
        on-topic. The 0-hit variant now ALSO carries the copyable
        stream_tiles(tile_names=[...]) that the plain variant has - R12-04 F02
        proved that a stop signal which DELETES the escape hatch locks the
        model onto whatever route it is already on. 收手信号和逃生通道必须共存。
      "name_lookup" (actor_meta): matches by ASSET NAME over whatever is
        loaded. A 0 hit there is a naming miss, not a range problem, so the
        `24/64` arithmetic is not just useless - it is actively misleading.
        R12-04 F02 asked actor_meta("Heightmap_x2_y2") (a LEVEL name handed to
        an asset-name tool), got "0 hit in the 24 LOADED tiles of ... (of 64)"
        back, read that as "half my answer, so this tool is the right route",
        and burned the题 chasing the other half. This kind prints NO tile
        numbers; it points at the tool that does answer roster questions.

    `weak` = R12-08 修复 2. hits>0, but the CALLER has determined that not one
    of those hits is keyword-confirmed and the session never confirmed the
    concept either (semantic_tools.supports_absence). A nearest-neighbour index
    almost never returns 0 rows, so a stop signal keyed on hits==0 alone can
    never fire for it - B03 wrote "没找到" five times and still could not stop,
    because this footnote was simultaneously telling it "40 tiles are still
    invisible to you". The two notes contradicted each other and "not done
    looking" won. When `weak`, the coverage note therefore takes the SAME
    stop-signal wording as hits==0 (with honest hit counts), so the two agree.
    The escape hatch stays (R12-04 F02) and the false-positive guard lives in
    the caller, not here.

    Deduped per session against _scope_seen (see there); the NAMED-tile branches
    below are exempt - those are per-call instructions, not background facts."""
    if not cov or int(cov.get("total", 0)) <= 0:
        return []
    out: List[str] = []
    # Per-tile verdict, not "was the whole loaded set in view": the tile window
    # is sorted by camera distance, so ONE flight can push a loaded tile out of
    # it - but any tile the window DID show is measured exactly.
    seen = cov.get("seen") or {}
    unloaded = [n for n in (named or []) if seen.get(n) is False]
    unknown = [n for n in (named or []) if n not in seen]
    if unknown and cov.get("loaded_exact"):
        unloaded, unknown = unloaded + unknown, []   # every loaded tile was in view
    if unloaded:
        # the caller pointed AT tiles that are not loaded - name them and hand
        # back the exact call that fixes it (R12-01 G02 answered from a tile it
        # was never asked about because nothing said these four were missing).
        quoted = ", ".join(f'"{n}"' for n in unloaded[:COVERAGE_NAME_CAP])
        out.append(f"  # NOT LOADED, so invisible to this search: {_name_list(unloaded)}"
                   f" - stream_tiles(tile_names=[{quoted}]) first, then repeat this call")
    if unknown:
        out.append(f"  # load state unconfirmed for {_name_list(unknown)} - "
                   'scan_density(world="' + (cov.get("world") or "") + '") lists '
                   "which tiles of that world are loaded before you answer")
    if int(cov.get("loaded", 0)) >= int(cov.get("total", 0)):
        return out
    world = cov.get("world") or ""
    std, std_loaded = cov.get("std") or [], cov.get("std_loaded") or []
    # 改动 1b：名字查找类工具的 0 命中，一个 tile 数字都不给（见 docstring）。
    # 它拿到的是「名字没匹配上」这个事实，外加**枚举名单该问谁**——那正好是 F02
    # 真正需要的 scan_density，而且写成能逐字照抄的一行。
    if kind == "name_lookup" and hits == 0:
        if _scope_seen.get("name0") == (world or "*"):
            return out
        _scope_seen["name0"] = world or "*"
        out.append("  # this tool matches by ASSET NAME over the loaded scene - a 0 "
                   "hit means the NAME did not match, not that your range is too "
                   "small. Do NOT read it as a coverage problem.")
        out.append("  # sublevel/tile names are not asset names: for \"which "
                   "sublevels exist / are loaded\" call "
                   + (f'scan_density(world="{world}")' if world else "scan_density()")
                   + "   <- copy this line, it runs as is")
        return out
    # Say it once per session per state; after that a 30-char reminder. The
    # zero-hit wording is its OWN variant, so a run that opens with ordinary
    # hits still gets the stop signal in full the first time it draws a blank.
    # 修复 2：全弱匹配是它自己的变体——和 0 命中同一个结论口径，但命中数不同，
    # 所以措辞不能照抄 0 命中那句（那句会变成假话）。
    stop = (hits == 0) or bool(weak)
    variant = "zero" if hits == 0 else ("weak" if weak else "gen")
    state = _scope_state(cov)
    if _scope_seen.get(variant) == state:
        out.append(_scope_brief(cov))
        return out
    _scope_seen[variant] = state
    if world and std:
        rest = len(std) - len(std_loaded)
        if stop:
            # Stop signal. Two facts the plain footnote never carried: what the
            # unloaded part IS (more of the same world), and that "none found"
            # is an answer this tool considers complete.
            if hits == 0:
                out.append(f"  # scope: 0 hit in the {len(std_loaded)} LOADED tiles of "
                           f"{world} (of {len(std)}). The other {rest} are MORE OF THE "
                           "SAME WORLD - another patch of ground, not another era and "
                           "not another asset family.")
            else:
                # 修复 2：命中数照实说，别把 0 命中那句挪用过来。
                out.append(f"  # scope: {hits} row(s) came back from the "
                           f"{len(std_loaded)} LOADED tiles of {world} (of {len(std)}), "
                           "but NOT ONE of them is keyword-confirmed (see the WEAK "
                           f"MATCH note above). The other {rest} are MORE OF THE SAME "
                           "WORLD - another patch of ground, not another era and not "
                           "another asset family.")
            # R12-09：把**两种不确定性**分开说。R12-08 §7.2 实测到这句话在
            # 「东西真实存在」的查询上触发过两次（`房子`、A01 的宝箱）——因为
            # 弱匹配量的是「措辞有没有被关键词路接住」，不是「东西在不在」。
            # 0 命中变体（名字查找真的一个都没匹配上）不受影响，照旧下结论；
            # 弱匹配变体只认「覆盖率够了」，存在性交给一条可执行的落实步骤。
            if hits == 0:
                out.append("  # so for \"does this kind of thing exist here at all\", the "
                           "loaded tiles are already a representative sample: answering "
                           "\"no, none in this scene\" is a complete answer, not a gap.")
            else:
                out.append("  # two DIFFERENT uncertainties - keep them apart: "
                           "(a) COVERAGE is settled - the loaded tiles are a "
                           "representative sample of this world, so more tiles would "
                           "not change the answer; (b) EXISTENCE is NOT settled by "
                           "this call - what it measured is that your WORDING matched "
                           "nothing by name, which also happens when the thing is here "
                           "under a pinyin/English asset name.")
                out.append("  # settle (b) before you answer: read the `# desc` lines, "
                           "or capture_view / focus_on_asset the top row and LOOK. "
                           "After that check comes back negative, \"no, none in this "
                           "scene\" IS a complete answer - stop widening the range.")
            # 改动 1a：逃生通道必须和收手信号共存。R12-04 F02 的教训是 0 命中变体
            # 砍掉了普通变体那句带真名的 stream_tiles，模型就再没见过怎么扩范围。
            sample0 = (cov.get("std_unloaded") or [""])[0]
            if sample0:
                out.append("  # if the question DOES name a tile you have not loaded: "
                           f'stream_tiles(tile_names=["{sample0}"]) widens, then '
                           "repeat this call")
        else:
            sample = (cov.get("std_unloaded") or [""])[0]
            out.append(f"  # scope: LOADED sublevels only - {world} has {len(std)} tiles, "
                       f"{len(std_loaded)} loaded; the other {rest} "
                       f'are invisible here (stream_tiles(tile_names=["{sample}"]) to widen)')
    elif stop:
        lead = ("0 hit in" if hits == 0
                else f"{hits} row(s) but none keyword-confirmed, from")
        out.append(f"  # scope: {lead} the {cov['loaded']} loaded of "
                   f"{cov['total']} sublevels - the rest are more of the same world, "
                   "not another era; \"none in this scene\" is a complete answer "
                   "unless the question names an unloaded sublevel")
    else:
        out.append(f"  # scope: LOADED sublevels only - {cov['loaded']} of "
                   f"{cov['total']} sublevels are loaded; the rest are invisible "
                   "here (stream_tiles to widen)")
    return out


def coverage_lines_for(server, rid: str, *args: Any,
                       hits: Optional[int] = None,
                       kind: str = "sweep",
                       weak: bool = False) -> List[str]:
    """Convenience for the registration sites: probe (memoized) + parse any
    tile the caller named in `args` + cook the lines. `hits` = this call's own
    match count in the loaded scene (0 selects the stop-signal wording; None =
    unknown, treated as a normal hit). `weak` = hits>0 but all of them weak
    (R12-08 修复 2, see coverage_lines). `kind` = "sweep" | "name_lookup", see
    coverage_lines(). Never raises."""
    try:
        cov = coverage(server, rid)
        if not cov:
            return []
        named = tiles_named_in(" ".join(str(a) for a in args if a), cov)
        return coverage_lines(cov, named, hits=hits, kind=kind, weak=weak)
    except (BridgeError, ValueError, KeyError, TypeError, AttributeError, OSError):
        return []
