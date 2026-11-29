"""Pure text rendering policy for metadata and class-search results."""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

from gsdl import viewblocks as vb
from gsdl.encoder import _Block, fdict, fnum
from mcp_server import nav_grid, nav_hints
from mcp_server.meta_clustering import (
    CLUSTER_ACTORS_MAX,
    CLUSTER_HINT_MIN_N,
    CLUSTER_LINK_K,
    CLUSTER_LINK_MAX_M,
    CLUSTER_LINK_MIN_M,
    CLUSTER_MANY,
    CLUSTER_SHOW,
    CLUSTER_SINGLE_SHOW,
    cluster_hits,
)

FRAGMENT_MIN_M = 0.25
MATERIALS_BRIEF = 3


def _tile_tag(at: Any) -> str:
    """R12-07 改动 1：一个坐标落在哪一块标准 sublevel（`"2_3"` / `"out"` / `""`）。
    网格映射由无注册副作用的 nav_grid 叶模块提供；永不抛异常 ——
    标注缺失可以，搞坏一次搜索不行。"""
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


def _fvec_plain(xyz: List[float]) -> str:
    return "[" + ", ".join(fnum(v) for v in xyz) + "]"


def _fvec_m(xyz: List[float]) -> str:
    return _fvec_plain(xyz) + "m"


def _fdims(dims: List[float]) -> str:
    return "[" + "×".join(fnum(v) for v in dims) + "]m"


def _package_path(object_path: str) -> str:
    """UE ObjectPath '/Game/Res/SM_Foo.SM_Foo' -> PackageName '/Game/Res/SM_Foo',
    the form NeuroBrowser catalogs by (NB asset_detail matches the EXACT path and
    does not normalise its input). Mirrors NB's own
    Indexer._normalize_object_path_to_package so the two repos stay one voice: cut
    at the last '.' only when it sits after the last '/' (a real .Object suffix);
    a bare package path - or a folder that happens to contain a '.' - passes
    through untouched. This is what lets a weak model copy actor_meta's asset_path
    straight into NB without guessing a folder prefix."""
    if not object_path:
        return object_path
    dot = object_path.rfind(".")
    slash = object_path.rfind("/")
    return object_path[:dot] if dot > slash else object_path


# ---------------------------------------------------------------- cook: find

def cook_cluster_text(data: Dict[str, Any], nid: str, origin: str,
                      scope_note: Optional[List[str]] = None,
                      ameta_note: Optional[List[str]] = None,
                      link: Optional[float] = None) -> str:
    """group_by="cluster" cook: ENTITIES instead of instances (R12-06 改动 1).

    Deliberately does NOT print the per-hit list - that list is the thing this
    mode exists to replace, and dropping it makes the entity view CHEAPER than
    the instance view (C01: 203 hit rows -> ~6 group rows). Everything else the
    normal body carries (coverage footnote, actor_meta routing) is kept: the
    discipline from R12-03 is that a body may add information but must never
    quietly remove a working escape hatch."""
    b = _Block(None)
    hits = data.get("hits") or []
    total = int(data.get("total_matched", 0))
    returned = int(data.get("returned", len(hits)))
    res = cluster_hits(hits, link)
    groups = res["groups"]
    tagged = 0                       # R12-07 改动 1：本次贴出去几个 tile 标注

    hdr = {"class": data.get("class", "?")}
    if data.get("radius") is not None:
        hdr["radius"] = f"{fnum(data['radius'])}m"
    hdr["from"] = "camera" if data.get("from_camera") else "anchor"
    b.add(nid, "total", str(total), "loaded instances only")
    b.add(nid, "matched", fdict(hdr))
    b.add(nid, "clustered", fdict({"instances": str(res["instances"]),
                                   "actors": str(res["actors"]),
                                   "groups": str(len(groups)),
                                   "link": f"{fnum(res['link'])}m"}),
          "groups = how many SEPARATE things")
    body = b.render()
    if link is None:
        body.append(f"  # link {fnum(res['link'])}m = {fnum(CLUSTER_LINK_K)} x the median "
                    f"nearest-neighbour gap of these hits, clamped to "
                    f"[{fnum(CLUSTER_LINK_MIN_M)}, {fnum(CLUSTER_LINK_MAX_M)}]m. Two instances "
                    "join the same group when a chain of hops that short connects them.")
        # 尺度是**判据**不是真理：一座牌坊的两半可能正好落在自动值之外（实测
        # A02：两半相距 12.9m，自动 link 11.8m -> 拆成两组）。所以把这个旋钮
        # 摆到台面上，而且写成可逐字照抄的一行——别让模型自己去猜有没有这回事。
        body.append(f'  # one thing split across several groups? re-run with a bigger '
                    f'scale (bigger link = fewer, larger groups): '
                    f'find_by_class("{data.get("class", "")}", group_by="cluster", '
                    f"link={fnum(res['link'] * 2)})   <- copy this line")
    else:
        body.append(f"  # link {fnum(res['link'])}m = the scale YOU passed "
                    "(omit link= to let the hit spacing pick it)")
    body.append("  # `instances` counts MESH PARTS (one actor with 5 meshes = 5 rows); "
                "`actors` counts placed actors; `groups` counts things standing apart "
                "in space. \"how many docks / gates / archways\" is `groups`.")

    if groups:
        # 单件组一行讲完（实测 paifang：27 组里 20 组是 n=1，四行讲一件孤零零的
        # 东西是纯浪费）。信息一个字不丢：名字 + 坐标 + 距离全在，只是排版换成
        # 一行。多件组才值得四行——那四行正是 I01 要的「构件->复合体」映射。
        multi = [g for g in groups if g["n"] > 1]
        singles = [g for g in groups if g["n"] == 1]
        # 几百个组 = 这个通配符同时罩住了好几种东西（实测 `*woodbridge*` -> 289 组，
        # 因为它把破木桥/小木桥/桥楼梯全捞进来了）。那不是「这里有 289 个东西」，
        # 那是问错了问题 —— 缩短清单 + 明说，别把上下文喂给一份没用的长表。
        crowded = len(groups) > CLUSTER_MANY
        cap_m = 8 if crowded else CLUSTER_SHOW
        cap_s = 5 if crowded else CLUSTER_SINGLE_SHOW
        if crowded:
            body.append(f"  # ⚠ {len(groups)} groups is not an answer - a wildcard this wide "
                        "is matching SEVERAL different kinds of thing at once (check the "
                        "per-group `assets` below). Narrow it, or bound it with "
                        "radius=/anchor=, then cluster again.")
        body.append("")
        gb = _Block("groups, largest first")
        for gi, g in enumerate(multi[:cap_m], start=1):
            gid = f"G{gi}"
            # 改动 1：一个「实体」的中心落在哪一块地上 —— 「那几块 sublevel 范围内
            # 有几个 X」正是 A02/C01/C02 的问法，组行不贴 tile 就还得再查一次。
            gt = _tile_tag(g["at"])
            gval = {"n": str(g["n"]), "actors": str(g["actors"]),
                    "span": _fdims(g["span"]), "dist": f"{fnum(g['dist'])}m"}
            if gt:
                gval["tile"] = gt
                tagged += 1
            gb.add(gid, "group", fdict(gval) + " at " + _fvec_m(g["at"]))
            ranked = sorted(g["assets"].items(), key=lambda kv: (-kv[1], kv[0]))
            gb.add(gid, "assets", fdict({k: str(v) for k, v in ranked[:6]}))
            # 小组才列 actor 名：I01 问的正是「这 8 个碎块分别属于哪个复合体」，
            # 答案就是「哪几个 actor 落在同一组里」。大组列名毫无信息量还很贵。
            if g["actor_names"] and g["n"] <= CLUSTER_ACTORS_MAX:
                gb.add(gid, "members", ", ".join(g["actor_names"][:CLUSTER_ACTORS_MAX]))
        for si, g in enumerate(singles[:cap_s], start=1):
            nm = next(iter(g["assets"]), "?")
            st = _tile_tag(g["at"])
            sval = {"actor": (g["actor_names"] or ["?"])[0],
                    "dist": f"{fnum(g['dist'])}m"}
            if st:
                sval["tile"] = st
                tagged += 1
            gb.add(f"S{si}", "alone",
                   f"{nm} {_fvec_m(g['at'])} " + fdict(sval))
        body.extend(gb.render())
        if len(multi) > cap_m:
            rest = sum(g["n"] for g in multi[cap_m:])
            body.append(f"  # +{len(multi) - cap_m} more multi-part groups "
                        f"({rest} instances) not listed - narrow the wildcard or "
                        "pass radius=/anchor= instead of asking for a longer table")
        if len(singles) > cap_s:
            body.append(f"  # +{len(singles) - cap_s} more single-instance "
                        "groups not listed (each is one lone hit standing by itself)")
        gx, gy, gz = groups[0]["at"]
        body.append(f"  # fly_to([{fnum(gx)}, {fnum(gy)}, {fnum(gz)}], "
                    f"look_at=[{fnum(gx)}, {fnum(gy)}, {fnum(gz)}]) "
                    "to go see the biggest group (G1)")
        body.append("  # select_actors([<members>]) frames one whole group; "
                    "actor_meta(<asset>) gives the part's size")
    else:
        body.append(f"  # 0 match for {data.get('class', '?')!r} in the loaded world "
                    "- nothing to group")

    if returned < total:
        # 必须说满：只聚了一部分实例，组数就是下限而不是答案。
        body.append(f"  # ⚠ PARTIAL: clustered {returned} of {total} matched "
                    f"instances, so {len(groups)} is a LOWER BOUND on the group count. "
                    f'find_by_class("{data.get("class", "")}", group_by="cluster", '
                    f"limit={min(int(total) + 50, 5000)})   <- copy this line for the full set")
    body.extend(ameta_note or [])
    body.extend(_grid_note(tagged))
    body.extend(scope_note or [])
    return vb.view_shell(nid, origin, body, source="find_by_class", kind="find")


# ------------------------------------------- R12-07 改动 2: 自曝搬到 actor_meta
# R12-06 把组件自曝挂在 find_by_class 上，但**模型数个数用的是 actor_meta**：
# A02 答的 14 就是 actor_meta 的 per-sublevel 实例数相加出来的，5 道数数题里 4 道
# （A02/C01/C02/I01）在 find_by_class 上零暴露。宿主挂错了，参数再对也白搭。
#
# 难点：actor_meta 的返回体里**没有坐标**，所以不能像 component_shape 那样真的聚一遍。
# 纪律要求判据必须量得出来、结论不能编，所以这里分两档，只说各自量得到的那部分：
#
#   A 档「模块套件」——量得到的强证据。本库的命名约定是：同一个设计被拆成构件时，
#     数字编号相同、只差一个末尾字母（modular_gate_archway_01a / _01b / _01c /
#     _01d 就是 A02 那 14 个「牌坊」的真身）；而 tree_maple_01 / _02 是**两种树**，
#     数字不同 —— 这一条正好把「构件套件」和「同族变体」分开，不会误伤树林。
#     另外 `modular_` 前缀 / `zujian`(组件) 在本库里字面就是「构件」。
#     A 档才敢说「这些是构件」。
#   B 档「只陈述工具事实」——命中数 >= 门槛但没有套件签名（C01 的 116 个
#     wooddeck 木平台就是这种：一个资产重复 116 次，可能是 116 个东西，也可能是
#     6 座码头的铺板）。这时**不下任何结论**，只说「这个计数是网格构件数」并给出
#     能真正回答「几个东西」的那一行调用。
AMETA_PARTS_MIN_N = CLUSTER_HINT_MIN_N   # 与改动 1 同一个门槛（低于 8「几个」无歧义）
_KIT_SPLIT_RE = re.compile(r"^(?P<stem>.*?)(?P<num>\d+)(?P<piece>[a-z])$", re.IGNORECASE)
_KIT_WORD_RE = re.compile(r"(?:^|_)(?:modular|zujian|zj|part|piece|kit)(?:_|$)",
                          re.IGNORECASE)


def kit_signal(asset_names: List[str]) -> Optional[Dict[str, Any]]:
    """本库的「模块套件」签名，纯粹从资产短名量出来。None = 没有签名。

    命中条件（任一）：
      1) >=2 个资产的 stem + 数字编号完全相同、只差末尾那个构件字母
         (`..._01a` / `..._01b`)  <- 这是「一个设计被拆成几块」的库内约定；
      2) 名字里带 modular / zujian(组件) / part / piece / kit 这种字面构件词。
    返回 {"stem": 共同前缀, "pieces": [字母...], "n": 命中的资产数, "why": 判据}。
    纯函数，永不抛异常。"""
    try:
        fams: Dict[str, List[str]] = {}
        for nm in asset_names or []:
            m = _KIT_SPLIT_RE.match(str(nm or "").strip())
            if m:
                fams.setdefault(f"{m.group('stem')}{m.group('num')}".lower(),
                                []).append(m.group("piece").lower())
        for stem, pieces in sorted(fams.items()):
            if len(set(pieces)) >= 2:
                return {"stem": stem, "pieces": sorted(set(pieces)),
                        "n": len(pieces),
                        "why": "same stem + same number, different piece letter"}
        for nm in asset_names or []:
            if _KIT_WORD_RE.search(str(nm or "")):
                return {"stem": str(nm), "pieces": [], "n": 0,
                        "why": "the asset name itself says modular/component"}
        return None
    except (TypeError, ValueError):
        return None


def ameta_parts_shape(data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """actor_meta 的返回体看起来像「一堆构件」还是「一堆东西」？

    None = 这个问题不成立（命中太少，数几个没有歧义）。否则返回
    {"instances", "assets", "levels", "kit": kit_signal 或 None} —— `kit` 有值
    才是 A 档。全部量自返回体本身，没有额外过桥。纯函数。"""
    try:
        n = int(data.get("match_instances", 0) or 0)
        if n < AMETA_PARTS_MIN_N:
            return None
        assets = [str(a.get("asset", "")) for a in (data.get("assets") or [])]
        return {"instances": n, "assets": len(assets),
                "levels": len(data.get("levels") or []),
                "kit": kit_signal(assets)}
    except (TypeError, ValueError, AttributeError):
        return None


def ameta_parts_lines(shape: Optional[Dict[str, Any]], name: str) -> List[str]:
    """改动 2 的正文：A 档下结论、B 档只陈述工具事实，两档都给同一条可照抄的调用。

    纯函数 —— 判据在 ameta_parts_shape，会话预算在 nav_hints.ameta_parts_hint。
    双引号写法是 R12-05/06 实测被逐字照抄的那种（scan_density(world="...") /
    group_by="cluster"），照抄格式不要自作主张换成 repr 单引号。"""
    return nav_hints.ameta_parts_lines(shape, name)


def cluster_route_lines(shape: Optional[Dict[str, Any]], asset_class: str) -> List[str]:
    """The in-place routing line for 改动 1: a copyable group_by="cluster" call,
    written with the pattern the caller JUST used.

    Pure - `shape` already encodes the trigger (component_shape returns None
    when the rows really are separate objects) and the caller owns the session
    budget. Five rounds of evidence say a new capability with no in-place route
    gets called ZERO times (find_anomalies 3 rounds, find_opening 2,
    atlas_build_search 1, breakdown/region_assets_summary 5), so the parameter
    and this line ship together or not at all."""
    return nav_hints.cluster_route_lines(shape, asset_class)


def cook_find_text(data: Dict[str, Any], nid: str, origin: str,
                   tally_top: int = 25,
                   scope_note: Optional[List[str]] = None,
                   ameta_note: Optional[List[str]] = None,
                   cluster_note: Optional[List[str]] = None) -> str:
    """`scope_note` = nav_scope.coverage_lines() - how much of the world this
    LOADED-only sweep could actually see. Empty when everything is loaded, so
    a fully covered search pays no context for it.
    `ameta_note` = nav_hints.actor_meta_hint() - the copyable one-liner that
    turns the nearest hit into its size (R12-04 改动 B). Empty most of the
    time: it is a discovery aid with a 3-line per-session budget.
    `cluster_note` = cluster_route_lines() behind nav_hints' session budget -
    the "these rows are parts, not things" self-disclosure (R12-06 改动 1)."""
    b = _Block(None)
    cls = data.get("class", "?")
    total = int(data.get("total_matched", 0))
    returned = int(data.get("returned", 0))

    hdr = {"class": cls}
    if data.get("radius") is not None:
        hdr["radius"] = f"{fnum(data['radius'])}m"
    if data.get("anchor"):
        hdr["anchor"] = _fvec_m(data["anchor"])
    hdr["from"] = "camera" if data.get("from_camera") else "anchor"
    b.add(nid, "total", str(total), "loaded instances only")
    b.add(nid, "matched", fdict(hdr))
    by_asset = data.get("by_asset") or {}
    if by_asset:
        # Display budget: the wire tally is complete by contract (the scene
        # inventory needs it), but the TEXT must not dump thousands of assets
        # into the AI's context - show the top slice by count, count the rest.
        ranked = sorted(by_asset.items(), key=lambda kv: (-int(kv[1]), kv[0]))
        shown = ranked[: max(int(tally_top), 1)] if tally_top else ranked
        b.add(nid, "by_asset", fdict({k: str(v) for k, v in shown}))
        if len(ranked) > len(shown):
            rest_assets = len(ranked) - len(shown)
            rest_n = sum(int(v) for _, v in ranked[len(shown):])
            b.add(nid, "by_asset_more",
                  f"+{rest_assets} assets ({rest_n} instances)",
                  "raise tally_top for more; semantic_search finds by meaning")

    body = b.render()
    body.append("")

    hb = _Block("nearest first")
    any_actor = False
    tagged = 0
    for h in data.get("hits") or []:
        at = h.get("at") or [0, 0, 0]
        val = {"class": h.get("class", "?"), "dist": f"{fnum(h.get('dist', 0))}m"}
        if h.get("actor"):
            val["actor"] = str(h["actor"])   # unique name -> select_actors / focus pins THIS one
            any_actor = True
        # R12-07 改动 1：A01 的主战场。「这些命中里哪些落在题目限定的那几块地上」
        # 此前只能靠模型自己现推网格（R12-06 的 A01 推成 1_6，真值 0_3）。
        # 一行 ~11 字符，而且只在坐标已经要打印的行上贴。
        t = _tile_tag(at)
        if t:
            val["tile"] = t
            tagged += 1
        hb.add(h.get("name", "?"), "found_at", _fvec_m(at) + " " + fdict(val))
    body.extend(hb.render())
    if any_actor:
        body.append("  # `actor` is the unique instance name - select_actors([<actor>]) "
                    "or focus_on_asset(<asset name>, anchor=[x,y]) pins THAT instance")

    hits = data.get("hits") or []
    if not hits:
        body.append(f"  # 0 match for {cls!r}"
                    + (f" within {fnum(data['radius'])}m" if data.get("radius") is not None else " in the loaded world")
                    + " - searched LOADED content only")
        # The #1 weak-model 0-match trap: pasting describe_region's snake_case
        # DISPLAY name (ground_lamp_lit01) here, when find_by_class globs the
        # underlying ASSET name (BP_GroundLamp_Lit_01) - the underscores/case
        # differ, so it misses. Point them at search_subjects, which globs the
        # display names across already-described regions (no editor round trip).
        stem = str(cls).strip("*").strip() or cls
        probe = data.get("display_probe")
        if probe and probe.get("subjects"):
            # We already ran the display-name glob for them (pure, over cached
            # regions) - a positive probe turns the dead end into proof + the
            # exact next step, one hop shorter than the generic signpost.
            body.append(
                f"  # display-name check: search_subjects('*{probe['stem']}*') "
                f"DOES hit {probe['subjects']} subject(s) / "
                f"{probe['instances']} instance(s) in "
                + ",".join(probe["regions"])
                + f" (e.g. {probe['sample']}) - it IS placed; find_by_class "
                "globs the underlying ASSET name (BP_/SM_ CamelCase), not this "
                "snake_case display name")
        else:
            body.append(f"  # this globs the ASSET name, not describe_region's snake_case "
                        f"display name - for a display-name/substring hit try "
                        f"search_subjects('*{stem}*')")
            body.append("  # or truly not loaded? scan_density to find where content is, "
                        "stream_tiles to stream it in, then find_by_class again")
    else:
        if returned < total:
            body.append(f"  # returned {returned} of {total} matched (raise limit for more)")
        tx, ty, tz = hits[0].get("at") or [0, 0, 0]
        body.append(f"  # fly_to([{fnum(tx)}, {fnum(ty)}, {fnum(tz)}], "
                    f"look_at=[{fnum(tx)}, {fnum(ty)}, {fnum(tz)}]) "
                    f"to go see the nearest ({hits[0].get('name', '?')})")
        # R12-04 改动 B：find 的命中行里没有任何尺寸，而这里握着最近命中的真实
        # 资产名——注册点算好那条可照抄的 actor_meta 递进来（去重带会话状态，所以
        # 跟 scope_note 一样从外面传，cook 保持纯函数）。
        body.extend(ameta_note or [])
        body.extend(cluster_note or [])
    body.extend(_grid_note(tagged))
    body.extend(scope_note or [])
    return vb.view_shell(nid, origin, body, source="find_by_class", kind="find")


# ------------------------------------------------------------ cook: actor_meta

def cook_meta_text(data: Dict[str, Any], mid: str, origin: str,
                   scope_note: Optional[List[str]] = None,
                   verbose: bool = False,
                   parts_note: Optional[List[str]] = None) -> str:
    """`verbose=False` (the default from R12-02) is the ECONOMY grade: material
    slots trimmed to MATERIALS_BRIEF, and the colour row dropped when the
    material read came back all-zero - that is "no colour parameter", not a
    black asset, and printing `~[0.0, 0.0, 0.0] {hex:#000000}` per asset was
    both ~60 chars of noise each and quietly WRONG. verbose=true restores the
    full slot list and prints the raw read anyway.

    `parts_note` = ameta_parts_lines() behind nav_tools' session budget - the
    "this count is mesh PARTS, not things" self-disclosure (R12-07 改动 2).
    It lives here and not on find_by_class because THIS is the body the wrong
    counts come out of: A02 answered 14 by summing the per-sublevel counts
    below."""
    name = data.get("name", "?")
    instances = int(data.get("match_instances", 0))
    assets = data.get("assets") or []
    asset_count = int(data.get("asset_count", len(assets)))

    b = _Block(None)
    b.add(mid, "matches", fdict({"name": name, "instances": str(instances),
                                 "assets": str(asset_count)}))
    body = b.render()

    any_color = False
    for a in assets:
        body.append("")
        ab = _Block(None)
        short = a.get("asset", "?")
        head = {"class": a.get("class", "?"), "count": str(a.get("count", 0))}
        if a.get("bound"):
            head["bound"] = _fdims(a["bound"])
        if a.get("lod_count") is not None:
            ab.add(short, "lod_count", f"{int(a['lod_count'])} " + fdict(head))
        else:
            ab.add(short, "instance_of", fdict(head), "lod/bound n/a (skeletal)")
        # shard/fragment guard: an asset whose smallest bound dim is tiny is
        # often a broken-off part (statue-search loop: a 0.11m Statue fingertip
        # won "smallest sculpture"), not a filmable whole. Flag it in-band so the
        # consumer verifies with a thumbnail before spending fly_to attempts.
        if a.get("bound"):
            mindim = min(float(v) for v in a["bound"])
            if mindim < FRAGMENT_MIN_M:
                ab.add(short, "fragment?", f"~{fnum(mindim)}m min dim",
                       "likely shard/fragment/part - NeuroBrowser asset_thumbnail "
                       "to verify before fly_to/filming")
        # The NB library key rides in on the wire (C++ asset_path = GetPathName);
        # surface it normalised to PackageName so the scene->library handoff is a
        # copy-paste, not a prefix guess. Measured fact -> no rank mark.
        apath = a.get("asset_path")
        if apath:
            ab.add(short, "asset_path", _package_path(apath))
        mats = a.get("materials") or []
        if mats:
            # display budget: some assets carry a dozen material slots
            cap = len(mats) if verbose else MATERIALS_BRIEF
            shown_m = mats[:cap]
            tail_m = (f", +{len(mats) - len(shown_m)} more"
                      if len(mats) > len(shown_m) else "")
            ab.add(short, "materials", "{" + ", ".join(shown_m) + tail_m + "}")
        col = a.get("color")
        if col and col.get("rgb") and (verbose or any(
                abs(float(v)) > 1e-6 for v in col["rgb"])):
            any_color = True
            cval = {"hex": col.get("hex", "?"), "param": col.get("param", "?")}
            # estimated -> '~' prefix, mirroring the sample's `salience ~x`
            ab.add(short, "color", "~" + _fvec_plain(col["rgb"]) + " " + fdict(cval))
        body.extend(ab.render())

    levels = data.get("levels") or []
    if levels:
        body.append("")
        lb = _Block("sublevels")
        for lv in levels:
            val = {"count": str(lv.get("count", 0))}
            if lv.get("streaming_dist") is not None:
                val["streams_at"] = f"{fnum(lv['streaming_dist'])}m"
            lb.add(name if len(assets) != 1 else assets[0].get("asset", name),
                   "in_level", f"{lv.get('name', '?')} " + fdict(val))
        body.extend(lb.render())
        # R12-07 改动 2：A02 那个 14 就是把这几行的 count 加起来得到的。加法本身
        # 没错，错在被加的量 —— 说清楚一次，比在别的返回体里喊十次有用。
        # 触发判据：真的有 >=2 行可加，且总数已经到了「几个」有歧义的门槛。
        if len(levels) >= 2 and int(data.get("match_instances", 0) or 0) >= AMETA_PARTS_MIN_N:
            body.append("  # these per-sublevel `count`s are MESH-PART counts; adding them "
                        "up gives the total number of PARTS, not the number of things "
                        "standing there. It also answers \"stored in which sublevel\" - "
                        "for \"physically standing on which tile\" use the coords from "
                        "find_by_class (each hit carries its tile).")

    # biome / season: project tags -> classified '#' prefix, like `facing #N`
    biome, season = data.get("biome"), data.get("season")
    tags = data.get("tags") or []
    if biome or season:
        body.append("")
        tb = _Block(None)
        if biome:
            tb.add(mid, "biome", f"#{biome}")
        if season:
            tb.add(mid, "season", f"#{season}")
        body.extend(tb.render())

    if not assets:
        body.append(f"  # no loaded asset matches {name!r} - searched LOADED content only")
        body.append("  # scan_density / stream_tiles to stream the content in, then actor_meta again")
        body.extend(scope_note or [])
        return vb.view_shell(mid, origin, body, source="actor_meta", kind="asset")

    # honest truncation: `limit` silently dropped the tail before R12-02, so a
    # 19-asset match shown 10-deep read as "there are 10".
    if asset_count > len(assets):
        body.append(f"  # showing {len(assets)} of {asset_count} matched assets "
                    f"(by instance count) - raise limit= for the rest")
    body.append("  # asset_path is the NeuroBrowser library key - hand it straight to "
                "NB asset_detail / asset_description (no path-prefix guessing)")
    if tags:
        body.append(f"  # tags on matched actors: {', '.join(sorted(tags))}")
    else:
        body.append("  # no biome/season tags on these actors - the project must tag them "
                    "(e.g. actor tag \"biome:forest\"); not inferred")
    if not any_color:
        body.append("  # no colour parameter found on the materials "
                    "(colour may be texture-driven or unparameterised)")
    else:
        body.append("  # colour ~ is a best-effort material-parameter read (heuristic); "
                    "biome/season # are project tags")
    if not verbose:
        body.append("  # economy grade: material slots trimmed - actor_meta(..., "
                    "verbose=true) for every slot and the raw colour read")
    body.extend(parts_note or [])
    body.extend(scope_note or [])
    return vb.view_shell(mid, origin, body, source="actor_meta", kind="asset")


# ---------------------------------------------------------------- registration
