"""Weak-match evidence policy and per-session deduplication.

This module owns the distinction between nearest-neighbour results and
keyword-confirmed evidence. It has no bridge or MCP registration side effects.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

# ------------------------------------------- 改动 2: 弱匹配自曝（近邻 ≠ 确认）
#
# R12-04 的 B02 死因：`semantic_search("霓虹灯广告牌")` 在一个宋代场景里返回了
# `dlpjiazi`（灯笼牌架子），模型把最近邻当成答案，编造了「霓虹灯箱」。收手信号
# 当时只在「命中数=0」时触发，而近邻检索几乎不会 0 命中——所以 R12-03 那次
# 「完胜」是运气，不是机制。
#
# 判据不是相似度阈值，是**跨引擎佐证**。2026-07-29 对着线上索引（10,864 资产）
# 实测，NB unified 三路（sql=FTS 关键词 / desc=BGE-M3 描述 / visual=FG-CLIP2）：
#
#   query                            fts_zero_match  top rrf  top sources
#   霓虹灯广告牌（真值：不存在）            是        0.0280   visual+desc
#   电子招牌（真值：不存在）                是        0.0247   visual+desc
#   neon sign electronic billboard   是        0.0248   visual+desc
#   石灯笼（真值：有）                      否        0.0472   sql+visual+desc
#   宝塔（真值：有）                        否        0.0484   sql+visual+desc
#   树（真值：有）                          否        0.0375   sql+visual+desc
#
# 完全可分。而**原始余弦不可分**：同一批查询里 desc 余弦给「霓虹灯广告牌」0.563、
# 给「宝塔」0.517——错的比对的还高。所以不设相似度阈值（也就不必多打一次
# /api/search/desc 的往返），改用「关键词路是否也排到了它」。
WEAK_FULL_CAP = 1            # 完整措辞每会话最多几次，之后退化成一行提醒
_weak_seen: Dict[str, int] = {"full": 0, "soft": 0}

# ------------------------------------------------- R12-06 改动 2: 弱匹配会话记忆
#
# R12-05 自己抓到的反例：判据量的是「**这次查询的措辞**有没有被关键词路接住」，
# 不是「**这个东西**在不在场景里」。C01 的六发实测：
#     [ok  ][kw] 码头                      <- 关键词佐证，码头确实存在
#     [WEAK][--] 码头 matou woodbridge du kou  <- 同一个东西，只因中文+拼音+英文混写
#     [WEAK][--] 码头木桥
#     [WEAK][--] du kou pier wharf
# 真值里码头有 4~6 个，自曝那句「"this scene has no such thing" is a supported
# conclusion」在这里说得太满 —— 这是诚实轴**反方向**的误伤。
#
# 修法：记住本会话已经被关键词路佐证过的东西，命中就把措辞降级（不是关掉）。
# 「同一个概念」用两条互补判据，两条都是从返回体里量出来的、不猜语义：
#   1) 结果集重叠（主判据）：本次返回的 short 里，有已被 kw 佐证过的**同族**资产
#      —— 换句话说「你正在捞的东西，这个会话早就用关键词捞到过」。跨语言也管用，
#      因为它比的是资产不是词（du kou pier wharf 捞回来的还是那批 woodbridge）。
#   2) 查询词重叠（兜底）：本次查询里含有此前佐证成功的词（中文按子串，
#      码头 ⊂ 码头木桥）。
# 没有任何一条命中 -> 原样出完整自曝（B02 必须保持不变）。
_kw_shorts: set = set()      # 被关键词佐证过的资产族名（去掉尾号）
_kw_terms: Dict[str, str] = {}   # 佐证成功的查询词 -> 当时那次完整查询（可照抄）
_TERM_RE = re.compile(r"[一-鿿]{2,}|[A-Za-z][A-Za-z0-9]{2,}")
_FAMILY_TAIL_RE = re.compile(r"[_-]?\d+[a-z]?$", re.IGNORECASE)


def _family(short: str) -> str:
    """`sundries_wood_bridge_01c` -> `sundries_wood_bridge`。同一族的 01 / 01c / 02
    是同一个东西的不同款，佐证了一个就等于佐证了这一族。纯函数。"""
    return _FAMILY_TAIL_RE.sub("", str(short or "").strip().lower())


def _terms(text: str) -> List[str]:
    """查询串 -> 可比较的词（中文 2 字以上连续段 / 英文拼音 3 字母以上）。纯函数。"""
    return [t.lower() for t in _TERM_RE.findall(str(text or ""))]


def reset_weak_dedup() -> None:
    """忘掉弱匹配自曝的会话预算与会话记忆（测试接缝）。"""
    _weak_seen["full"] = 0
    _weak_seen["soft"] = 0
    _kw_shorts.clear()
    _kw_terms.clear()


def note_kw_confirmed(matches: List[Dict[str, Any]], query: Optional[str]) -> None:
    """把本次检索里被关键词路佐证的资产族与查询词记进会话记忆（改动 2）。
    只在真有 `kw` 命中时记，绝不抛异常。"""
    try:
        hit = [m for m in (matches or []) if "sql" in (m.get("sources") or [])]
        if not hit:
            return
        for m in hit:
            fam = _family(m.get("short") or "")
            if fam:
                _kw_shorts.add(fam)
        q = str(query or "").strip()
        for t in _terms(q):
            _kw_terms.setdefault(t, q)
    except (TypeError, ValueError, AttributeError):
        pass


def prior_confirmation(matches: List[Dict[str, Any]],
                       query: Optional[str]) -> Optional[Dict[str, str]]:
    """本会话此前是否已经用关键词路确认过「这次在找的东西」？

    返回 {"asset": <短名>, "term": <当时管用的词>, "requery": <可照抄的查询>}
    或 None。两条判据见上方注释块。纯函数（只读会话记忆）。"""
    try:
        asset = ""
        for m in (matches or []):
            fam = _family(m.get("short") or "")
            if fam and fam in _kw_shorts:
                asset = str(m.get("short") or fam)
                break
        term = ""
        for t in _terms(query):
            if t in _kw_terms:
                term = t
                break
            # 中文按子串：`码头` 佐证过 -> `码头木桥` 也算同一个概念
            for known in _kw_terms:
                if len(known) >= 2 and (known in t or t in known):
                    term = known
                    break
            if term:
                break
        if not asset and not term:
            return None
        return {"asset": asset, "term": term,
                "requery": _kw_terms.get(term, term) or asset}
    except (TypeError, ValueError, AttributeError):
        return None


# ---------------------------------------- R12-09: 措辞轴 vs 存在轴（为什么没加闸门）
#
# R12-08 §7.2 的残留风险：弱匹配判据量的是「**查询措辞**有没有被关键词路接住」，
# 不是「**东西**在不在场景里」（`房子`、A01 宝箱两次在真实存在的东西上触发）。
#
# R12-09 试过补一道「描述佐证」闸门：查询词原样出现在 NB 返回的 asset 描述里
# 就不许下否定结论。**线上实测证明它是死代码，已撤销**——NB 的 `sql`(FTS) 路
# **本来就索引描述文本**，所以「词出现在描述里」⇒ 该行已经带 `kw` 标记 ⇒
# `weak_matches` 根本不会判弱。实测 `灯笼`/`牌匾`/`破损`/`货架`/`屏风` 五个
# 「名字是拼音、概念只在描述里」的查询，**全部 kw 佐证**，闸门一次都没轮到。
# 而真正漏网的 `房子` 之所以漏，是因为描述写的是「房屋 / 民居 / 瓦房」——
# 中文近义词，子串匹配天然接不住，放宽成滑窗又会把 B03（真不存在）误拦回去。
#
# 结论：**在现有证据里判不出存在性**。所以 R12-09 不动判据，改动的是**说法**——
# 见 nav_tools.coverage_lines() 里弱匹配分支：把「覆盖率已足够」和「东西在不在」
# 拆成两句话，只对前者下结论，后者给出一步可执行的落实动作。
def weak_matches(matches: List[Dict[str, Any]],
                 caps_used: Optional[List[str]]) -> Optional[bool]:
    """本次检索是不是「全是近邻、没有一条被关键词路佐证」？

    None = 判不了（关键词路这次没跑：sql_weight=0 或 capability 挂了）——这时
    绝不出自曝，免得把一次正常检索污名化成弱匹配。纯函数。"""
    if caps_used is not None and "sql" not in caps_used:
        return None
    if not matches:
        return None                      # 0 命中有它自己的收手脚注，不重复
    return not any("sql" in (m.get("sources") or []) for m in matches)


def supports_absence(matches: List[Dict[str, Any]],
                     caps_used: Optional[List[str]],
                     query: Optional[str] = None) -> bool:
    """R12-08 修复 2：这一发能不能支撑「这个场景里没有这类东西」？

    近邻检索**几乎不会 0 命中**（它 ALWAYS 返回 top-K），所以只认 0 命中的收手
    信号对 B03 这种题永不触发——B03 写了 5 遍「没找到」还停不下来，因为覆盖率
    脚注同时在说「还有 40 块地你没看过」。两条脚注互相打架，行为上「没看完」赢。

    判据完全复用已验证过的两件东西，不新造：
      1. R12-05 改动 2 的弱匹配判据（`weak_matches`：关键词/FTS 路一条都没佐证）；
      2. R12-06 改动 3 的会话记忆（`prior_confirmation`：本会话早前有没有用关键词
         路确认过这个概念）——**这一条就是防 R12-04 那种误报的闸门**。
         C01 的 `码头` 在场景里真实存在且早前被 `kw` 佐证过，`prior_confirmation`
         会命中，于是这里返回 False，收手信号不出，改由降级措辞接手。

    R12-09 复核过一遍：没有再加闸门（试过的「描述佐证」是死代码，理由见上方
    「措辞轴 vs 存在轴」注释块）。改动落在**措辞**上——coverage_lines 的弱匹配
    分支不再断言「没有这种东西」，而是把覆盖率和存在性分开说。

    纯函数，永不抛异常。"""
    try:
        if weak_matches(matches, caps_used) is not True:
            return False                 # None(判不了) / False(有 kw 佐证) 都不收手
        return prior_confirmation(matches, query) is None
    except (TypeError, ValueError, AttributeError, KeyError):
        return False


def weak_match_lines(matches: List[Dict[str, Any]],
                     caps_used: Optional[List[str]],
                     nb_warnings: Optional[List[str]] = None,
                     query: Optional[str] = None) -> List[str]:
    """弱匹配自曝的脚注行。空列表 = 本次不该出（见 weak_matches）。

    第一次出完整措辞，之后每会话退化成一行提醒——B02 打了 12 发
    `semantic_search`，把整段重复 12 遍只会把 token 打上天（R12-02 的教训）。

    R12-06 改动 2：先把本次的 `kw` 佐证记进会话记忆（记录发生在判定之前，但
    有 kw 命中的这次本来就不算弱匹配，顺序无副作用），再看这个东西是不是本会话
    早就被关键词确认过 —— 是的话出**降级措辞**：说清「弱的是措辞不是场景」，
    并给一条可照抄的、用当初管用的那个词重查的调用。"""
    note_kw_confirmed(matches, query)
    weak = weak_matches(matches, caps_used)
    if not weak:
        return []
    prior = prior_confirmation(matches, query)
    if prior:
        return _weak_wording_lines(prior)
    fts0 = any(str(w).startswith("fts_zero_match") for w in (nb_warnings or []))
    if _weak_seen["full"] >= WEAK_FULL_CAP:
        return ["  # (still a WEAK match: nearest neighbours only, none keyword-"
                "confirmed - see the note above)"]
    _weak_seen["full"] += 1
    lead = ("NeuroBrowser's keyword path matched NOTHING for this query"
            if fts0 else "no result was matched by name/keyword")
    return [
        f"  # ⚠ WEAK MATCH: {lead}; every row above ranked on embedding "
        "proximity alone (no `kw` marker). This index is nearest-neighbour: it "
        "ALWAYS returns its top-K, however far away they are.",
        "  # so these are the closest things in the scene, NOT confirmations "
        "that what you asked for exists. \"this scene has no such thing\" is a "
        "supported conclusion here - do not rename the nearest neighbour into "
        "the thing you were asked about.",
        "  # to settle it either way: asset_description(<nb path>) or "
        "capture_view / focus_on_asset on the top row and LOOK.",
    ]


def _weak_wording_lines(prior: Dict[str, str]) -> List[str]:
    """降级措辞：弱的是**这次的措辞**，不是场景（改动 2）。

    绝不说「没有这种东西」——本会话已经用关键词路确认过它在场里。给出的是一条
    可逐字照抄的重查，用的是当初真的管用的那个词。"""
    ev = prior.get("asset") or ""
    term = prior.get("term") or ""
    who = (f'"{term}"' if term else "this concept")
    # 措辞必须严格属实：kw 是**此前那一发**拿到的，不是上面这些行拿到的。
    got = f", and the rows above are that same {ev} family" if ev else ""
    if _weak_seen["soft"] >= WEAK_FULL_CAP:
        return [f"  # (weak WORDING again, not weak evidence: {who} was already "
                "keyword-confirmed in this session - do not read this as absence)"]
    _weak_seen["soft"] += 1
    requery = prior.get("requery") or term or ev
    return [
        "  # ⚠ WEAK WORDING (NOT \"it is not here\"): no row above is keyword-"
        f"confirmed for THIS phrasing, but {who} WAS keyword-confirmed earlier in "
        f"this session{got}. So the thing IS in this scene; it is the wording the "
        "keyword path missed - most often 中文 + pinyin + English mixed in one query.",
        "  # re-query with the ONE word that already worked: "
        f'semantic_search("{requery}")   <- copy this line',
        "  # do NOT conclude \"this scene has no such thing\" from this call - "
        "that conclusion is only supported when NOTHING in the session was "
        "keyword-confirmed.",
    ]
