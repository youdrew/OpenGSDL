"""Session-scoped navigation hints and routing budgets.

This leaf module owns only hint state and rendering. It deliberately does not
import tool adapters such as nav_tools or meta_tools, so metadata/search tools
can depend on it without forming registration-time cycles.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

from gsdl.encoder import fnum

def ameta_parts_lines(shape: Optional[Dict[str, Any]], name: str) -> List[str]:
    """改动 2 的正文：A 档下结论、B 档只陈述工具事实，两档都给同一条可照抄的调用。

    纯函数 —— 判据在 ameta_parts_shape，会话预算在 nav_tools.ameta_parts_hint。
    双引号写法是 R12-05/06 实测被逐字照抄的那种（scan_density(world="...") /
    group_by="cluster"），照抄格式不要自作主张换成 repr 单引号。"""
    if not shape:
        return []
    call = (f'  # find_by_class("{name}", group_by="cluster")   '
            "<- copy this line: it groups the parts and counts the ENTITIES")
    kit = shape.get("kit")
    if kit:
        piece_note = ""
        if kit.get("pieces"):
            piece_note = (f" ({kit['n']} assets named {kit['stem']}"
                          + "/".join(kit["pieces"]) + ")")
        return [
            f"  # ⚠ INSTANCES != ENTITIES: `instances: {shape['instances']}` counts MESH "
            f"PARTS, and these assets carry a MODULAR-KIT signature{piece_note} - "
            f"{kit['why']}. A kit is one design cut into pieces, so several rows here "
            "are one thing on the ground. Do NOT answer \"how many X\" with this number.",
            call,
        ]
    return [
        f"  # note: `instances: {shape['instances']}` counts MESH PARTS (one actor with 5 "
        "meshes counts 5), not separate objects - it is an upper bound on \"how many "
        "X are there\", not the answer.",
        call,
    ]


def cluster_route_lines(shape: Optional[Dict[str, Any]], asset_class: str) -> List[str]:
    """The in-place routing line for 改动 1: a copyable group_by="cluster" call,
    written with the pattern the caller JUST used.

    Pure - `shape` already encodes the trigger (component_shape returns None
    when the rows really are separate objects) and the caller owns the session
    budget. Five rounds of evidence say a new capability with no in-place route
    gets called ZERO times (find_anomalies 3 rounds, find_opening 2,
    atlas_build_search 1, breakdown/region_assets_summary 5), so the parameter
    and this line ship together or not at all."""
    if not shape:
        return []
    return [
        f"  # ⚠ INSTANCES != ENTITIES: these {shape['instances']} rows sit in only "
        f"{shape['groups']} separate places ({shape['actors']} distinct actors, measured at a "
        f"{fnum(shape['link'])}m link) - so they are mostly PARTS of "
        f"{shape['groups']} bigger things, not {shape['instances']} things. "
        "Counting rows answers the wrong question.",
        # 双引号是 R12-05 实测被逐字照抄的那种写法（scan_density(world="...") /
        # stream_tiles(tile_names=["..."])），照抄格式不要自作主张换成 repr 单引号。
        f'  # find_by_class("{asset_class}", group_by="cluster")   '
        "<- copy this line: it groups the parts and counts the entities",
    ]

# R12-04 改动 B：就地降低 actor_meta 的想起门槛。
# R12-03 的 D02 证据链：模型确实在满世界找 `bound`（第 62~65 发 get_selection ->
# select_actors -> get_selection，花掉 10,215 字符），但它把 bound 映射到了一个两步
# 替代品上，`actor_meta` 全题零调用。三轮实测的规律是「就地路由（写进返回体的、能
# 逐字照抄的一行调用）有效，instructions= 路由无效」——R12-02 的 D02 照抄了返回体给的
# stream_tiles(tile_names=[...])，R12-03 的 F02 照抄了 scan_density 表头的 standard:64。
# 所以这里不再喊得更大声，而是在 find_by_class / focus_on_asset / get_selection 的
# 返回体里，带上一行**用本次返回里真实存在的名字**写好的 actor_meta 调用。
#
# 相关性判据（三条，缺一不出；理由写在 actor_meta_hint 里）：
#   1) 本次返回里真的有一个可抄的资产名（没有真名的提示等于噪音）；
#   2) 本会话还没调用过 actor_meta（它是**发现**辅助，一旦学会就该闭嘴）；
#   3) 同一个名字只点一次，且整个会话最多 AMETA_HINT_CAP 条。
# 这三条合起来把最坏情况钉死在 3 行 / 会话——B02 的教训是无条件常驻脚注会把 token 打上天。
AMETA_HINT_CAP = 3
AMETA_HINT_CAP_COLD = 1              # 还没看到任何尺寸类意图时的预算（改动 6）
_hint_seen: Dict[str, set] = {}      # 提示变体 -> 已经点过名的资产集合（= 变体×状态去重）
_hint_spent: Dict[str, int] = {}     # 提示变体 -> 本会话已出过几条完整提示
_ameta_used: Dict[str, int] = {"n": 0}   # actor_meta 本会话被真正调用过几次
_dim_intent: Dict[str, int] = {"n": 0}   # 调用方自己写的参数里出现过尺寸/高度词吗

# R12-05 改动 6a：无意义目标过滤。R12-04 的 D02 第 7 发把提示行点在了
# `SplineEditorMesh` 上 —— 一个编辑器辅助网格，量它的 bound 对「城楼比城墙高多少」
# 毫无意义。「最近的一次命中」不等于「值得量尺寸的东西」。
# 这个库里的真资产全是拼音/英文实名（tree_*/building_*/sundries_*/pref_*），
# 含 editor / billboard / brush / gizmo 的一律是编辑器自己的辅助物件。
_BAD_TARGET_RE = re.compile(
    r"editor|billboard|builderbrush|brushshape|gizmo|defaultsceneroot|"
    r"^(cube|sphere|plane|cylinder|cone)\d*$", re.IGNORECASE)

# R12-05 改动 6b：调用方有没有在问尺寸/高度/大小。
# 注意 `heightmap` 必须先剃掉 —— 本工程每一个关卡名都叫 Heightmap_x2_y2_i_j，
# 不剃就等于「每道题都在问高度」，判据直接退化成恒真。
_HEIGHTMAP_RE = re.compile(r"heightmap\w*", re.IGNORECASE)
_DIM_RE = re.compile(
    r"高|矮|尺寸|大小|多大|宽|长度|体积|层高|"
    r"height|tall|size|dimension|bound|wide|width|elevation|metre|meter",
    re.IGNORECASE)


def note_actor_meta_call() -> None:
    """actor_meta 被真正调用了 —— 映射已经建立，就地路由从此闭嘴。"""
    _ameta_used["n"] = _ameta_used.get("n", 0) + 1


def note_intent(text: Any) -> None:
    """记下调用方自己写的一段参数文本里有没有尺寸/高度类意图（改动 6b）。
    只读、永不抛异常。"""
    try:
        s = _HEIGHTMAP_RE.sub(" ", str(text or ""))
        if s and _DIM_RE.search(s):
            _dim_intent["n"] = _dim_intent.get("n", 0) + 1
    except (TypeError, ValueError):
        pass


def reset_actor_meta_hint() -> None:
    """忘掉 actor_meta 就地路由的会话预算（测试接缝）。"""
    _hint_seen.clear()
    _hint_spent.clear()
    _ameta_used["n"] = 0
    _dim_intent["n"] = 0


def actor_meta_hint(name: Optional[str], variant: str = "ameta") -> List[str]:
    """一行可直接照抄的 actor_meta 调用，名字取自**本次返回体里真实存在的资产**。

    返回 0 行或 1 行。空列表 = 本次不相关。绝不抛异常：提示缺失可以，搞坏一次
    搜索不行。

    判据（R12-04 的三条 + R12-05 改动 6 的两条）：
      1) 本次返回里真的有一个可抄的资产名；
      2) 本会话还没调用过 actor_meta（它是发现辅助，学会了就该闭嘴）；
      3) 同一个名字只点一次，且整个会话有预算上限；
      4) 【改动 6a】目标必须是真资产，编辑器辅助网格（SplineEditorMesh 之流）
         直接丢掉 —— 量它的尺寸对任何问题都没意义；
      5) 【改动 6b】预算按「调用方写过的参数里有没有尺寸/高度意图」分档：
         有 -> AMETA_HINT_CAP(3)，无 -> AMETA_HINT_CAP_COLD(1)。

    为什么 6b 是**分档**而不是**开关**（这一条推翻了本轮的原始设计，用的是
    R12-04 的日志回测）：题干里的「高出多少米」根本进不了 MCP —— 模型传给工具的
    参数是资产名（`城楼` / `pref_building_city`），不是问题原文。实测
    D02 全程 79 发里，第一个真正带尺寸词的参数出现在**第 59 发**，而买到 bound
    的那次注入在**第 38 发**；A01 唯一一次逐字照抄（第 6 发提示 -> 第 8 发调用）
    整题一个尺寸词都没有。做成硬开关会把**实测到的两次转化全部砍掉**，只留下
    「没误发」。所以改成：默认只发 1 条（G02 那种连发 2 条的浪费被砍掉），
    真看到尺寸意图才放开到 3 条。"""
    try:
        if _ameta_used.get("n"):            # 2) 已经会用了
            return []
        nm = str(name or "").strip().strip("*")
        if not nm or nm in ("?", "scene"):  # 1) 没有可抄的真名
            return []
        if _BAD_TARGET_RE.search(nm):       # 4) 编辑器辅助网格，量了也没用
            return []
        seen = _hint_seen.setdefault(variant, set())
        if nm in seen:                      # 3a) 这个名字点过了
            return []
        cap = AMETA_HINT_CAP if _dim_intent.get("n") else AMETA_HINT_CAP_COLD
        if _hint_spent.get(variant, 0) >= cap:              # 3b/5) 预算用尽
            return []
        seen.add(nm)
        _hint_spent[variant] = _hint_spent.get(variant, 0) + 1
        return [f'  # bound [W x D x H]m: H = height. actor_meta("{nm}") reads it '
                'for any asset - two bounds answer "how much taller/shorter"']
    except (TypeError, ValueError, AttributeError):
        return []


# ------------------------------------------------- R12-06 改动 1: 聚类就地路由
# 新能力没有就地路由 = 零调用，这是五轮实测的铁律（find_anomalies 三轮零调用、
# find_opening 两轮、atlas_build_search 一轮、breakdown / region_assets_summary
# 五轮）。所以 group_by="cluster" 这个参数必须自带一条**能逐字照抄**的调用行。
# 预算按 R12-02 B02 的教训钉死：完整措辞每会话 1 条，之后退化成一行提醒，
# 全会话最多 CLUSTER_HINT_BUDGET 次 —— G01 一题就打了 26 发 find_by_class，
# 无预算的脚注会把 token 直接打上天。
CLUSTER_HINT_FULL_CAP = 1      # 完整措辞每会话几次
CLUSTER_HINT_BUDGET = 4        # 完整 + 提醒的总次数
_cluster_seen: Dict[str, int] = {"full": 0, "spent": 0}
_cluster_pat: set = set()      # 已经点过的搜索模式（同一个 pattern 只说一次）


# R12-07 改动 2：actor_meta 的「构件不是实体」自曝，**独立预算**。
# 为什么不跟改动 1 共用：数数题的主战场在 actor_meta（A02 的 14 就是它加出来的），
# 一个会话如果先打了 4 发 find_by_class 就把共用预算烧光，actor_meta 一句话都出不来
# —— 那正好是 R12-06 已经踩过的坑（挂错宿主 = 零暴露）。所以给它自己的额度：
# 完整措辞 1 次、总共 3 次，同一个 name 只说一次。最坏情况 4+3=7 行/会话。
AMETA_PARTS_FULL_CAP = 1
AMETA_PARTS_BUDGET = 3
_parts_seen: Dict[str, int] = {"full": 0, "spent": 0}
_parts_name: set = set()


def reset_cluster_hint() -> None:
    """忘掉聚类就地路由的会话预算（测试接缝）。R12-07 起连 actor_meta 那份一起清
    —— 两者是同一件事的两个宿主，测试要干净起点时要的是全部。"""
    _cluster_seen["full"] = 0
    _cluster_seen["spent"] = 0
    _cluster_pat.clear()
    _parts_seen["full"] = 0
    _parts_seen["spent"] = 0
    _parts_name.clear()


def ameta_parts_hint(shape: Optional[Dict[str, Any]], name: str) -> List[str]:
    """会话预算 + 去重之后的 actor_meta 自曝行（正文由 meta_tools 生成）。

    空列表 = 本次不该出。判据（命中数门槛 + 套件签名分档）全部在
    meta_tools.ameta_parts_shape 里量，这里只负责「同一件事不要说第二遍」。
    绝不抛异常。"""
    try:
        if not shape:
            return []
        nm = str(name or "").strip()
        if not nm or nm in _parts_name:
            return []
        if _parts_seen["spent"] >= AMETA_PARTS_BUDGET:
            return []
        _parts_name.add(nm)
        _parts_seen["spent"] += 1
        if _parts_seen["full"] >= AMETA_PARTS_FULL_CAP:
            return [f'  # (again: {shape["instances"]} = mesh parts; '
                    f'find_by_class("{nm}", group_by="cluster") counts entities)']
        _parts_seen["full"] += 1
        return ameta_parts_lines(shape, nm)
    except (AttributeError, TypeError, ValueError, KeyError):
        return []


def cluster_hint(shape: Optional[Dict[str, Any]], asset_class: str) -> List[str]:
    """会话预算 + 去重之后的「实例 != 实体」自曝行（正文由 meta_tools 生成）。

    空列表 = 本次不该出。判据全部是**量出来的**（shape 由 meta_tools.component_shape
    从真实坐标算出，没有一条是猜的），这里只负责「同一件事不要说第二遍」：
      1) 同一个搜索模式只说一次（G01 的 26 发是 26 个不同 pattern，靠 2 兜底）；
      2) 完整措辞每会话 1 次，之后退化成一行提醒；
      3) 全会话总预算 CLUSTER_HINT_BUDGET 次，超了彻底闭嘴。
    绝不抛异常。"""
    try:
        if not shape:
            return []
        pat = str(asset_class or "").strip()
        if not pat or pat in _cluster_pat:          # 1) 这个模式说过了
            return []
        if _cluster_seen["spent"] >= CLUSTER_HINT_BUDGET:   # 3) 预算用尽
            return []
        _cluster_pat.add(pat)
        _cluster_seen["spent"] += 1
        if _cluster_seen["full"] >= CLUSTER_HINT_FULL_CAP:  # 2) 退化成提醒
            return [f"  # (again: {shape['instances']} rows -> {shape['groups']} separate "
                    f'places; find_by_class("{pat}", group_by="cluster") counts entities)']
        _cluster_seen["full"] += 1
        return cluster_route_lines(shape, pat)
    except (AttributeError, TypeError, ValueError, KeyError):
        return []


# --------------------------------------------- R12-07 改动 3: find_anomalies 路由
# R11 规律的第 6 个实例，而且这次的证伪最干净：server 的 `instructions=` 里逐字写着
# 「if asked whether anything is mis-placed / floating / clipping / sunk / out of
# place, call find_anomalies FIRST」，E01 的题干一字不差问的就是这个，
# find_anomalies **四轮零调用**（E01 改用 semantic_search×11 + focus_on_asset×10
# 逐个眼看，烧到超时）。已经成功的三次转化全部是同一种形状：**返回体里一行可逐字
# 照抄的调用**（stream_tiles(tile_names=[...]) / scan_density(world=) /
# group_by="cluster"）。所以这条也照这个形状写。
#
# 还有一条 E01 实录直接支持这个做法：第 13 发 actor_meta 零命中 -> 返回体给出
# `scan_density(world="...")   <- copy this line` -> **第 14 发就是
# `ToolSearch{"query":"select:scan_density"}`**。也就是说，返回体里点名一个模型
# 手上还没有 schema 的工具，模型会自己去把它取回来。find_anomalies 不在它 ToolSearch
# 回来的那 10 个工具里 —— 点名就够了，不需要它先知道这个工具存在。
#
# 相关性判据（R12-08 起**只剩 A 意图档**）：
#   A 意图档：调用方**自己写的参数文本**里出现摆放异常类词（E01 第 25 发真的写了
#     「浮空」）。这是模型对题目的自述，比题干可靠。
#
# R12-08 收紧：**B 行为档（focus_on_asset ≥3 发）已删除。** 拿 R12-06+R12-07 全部
# 39 个 case-run 回测，没有任何阈值救得回来：
#     focus>=3  触发 14 次，误发 13，命中 E01 1 次   (精确率 7%)
#     focus>=5  触发 11 次，误发 10                  (9%)
#     focus>=8  触发  6 次，误发  5                  (17%)
#     focus>=12 触发  3 次，误发  3，**E01 一次都不中**（阈值再高就把唯一的真阳性丢了）
# 而且那唯一一次「命中」是 R12-06 E01 —— 那一跑 find_anomalies **根本不在模型
# ToolSearch 回来的工具集里**（见 R12-08-diagnostic.md §1），提示再准也不可能转化。
# 反过来，真正成功的 R12-07 E01 是 focus_on_asset **0 发**、第 2 发直接调
# find_anomalies，从头到尾用不着 B 档。
# A 档在本题库上是完美判别器：23 道题里只有 E01 带摆放异常词（4 个），其余全是 0。
ANOM_HINT_BUDGET = 3
ANOM_HINT_FULL_CAP = 1
_anom_state: Dict[str, int] = {"intent": 0, "full": 0, "spent": 0}
# 注意 `sunk`/`sink` 不能只写 `sink`（水槽也叫 sink）；`穿模` / `压` 一类中文词
# 是这个题库的实际措辞，英文那半边对齐 server instructions 里的原话。
_ANOM_RE = re.compile(
    r"悬空|浮空|漂浮|飘浮|穿模|穿插|沉[入地]|陷[入进]|埋[入进]|错位|摆放异常|"
    r"位置不对|不合理|异常|漏摆|飞天|"
    r"float|hover|clipping|clip through|intersect|sunk|sinking|misplace|"
    r"mis-place|out of place|z-fight|anomal|outlier",
    re.IGNORECASE)


def reset_anomaly_hint() -> None:
    """忘掉 find_anomalies 路由的会话预算与意图判据（测试接缝）。"""
    _anom_state.update(intent=0, full=0, spent=0)


def note_anomaly_intent(text: Any) -> None:
    """A 档：调用方自己写的一段参数文本里有没有「摆放异常」意图。永不抛异常。"""
    try:
        s = str(text or "")
        if s and _ANOM_RE.search(s):
            _anom_state["intent"] = _anom_state.get("intent", 0) + 1
    except (TypeError, ValueError):
        pass


def anomaly_hint(where: str = "") -> List[str]:
    """就地的 find_anomalies 路由行。空列表 = 本次不该出。永不抛异常。

    `where` 只影响措辞的前半句（说清「你现在正在做的这件事」是什么），判据和
    预算与宿主无关 —— 一个会话里所有宿主共用同一份预算，免得三个宿主各喊三遍。

    R12-08 起只认 A 意图档（B 行为档回测 13/14 误发，已删，见上方常量处）。"""
    try:
        if not _anom_state.get("intent"):
            return []
        if _anom_state["spent"] >= ANOM_HINT_BUDGET:
            return []
        _anom_state["spent"] += 1
        if _anom_state["full"] >= ANOM_HINT_FULL_CAP:
            return ["  # (again: find_anomalies() sweeps the whole scene for "
                    "mis-placed/floating/sunk objects in ONE call)"]
        _anom_state["full"] += 1
        lead = {
            "focus": "checking placement ONE OBJECT AT A TIME is the slow way to "
                     "answer \"is anything mis-placed\"",
            "semantic": "searching by NAME cannot find a misplacement - nothing is "
                        "called \"the floating one\"",
        }.get(where, "for \"is anything placed wrong / floating / sunk / clipping\"")
        return [
            f"  # ⚠ {lead}: find_anomalies() scans EVERY loaded instance against "
            "others of its own asset and returns the placement outliers (coord + "
            "how far off + the actor name) in ONE call.",
            "  # find_anomalies()   <- copy this line: no arguments = whole-scene "
            "sweep; find_anomalies(radius=500, anchor=[x, y]) bounds it to one area",
        ]
    except (TypeError, ValueError, KeyError):
        return []
