"""Analytic NeuroMap world-grid mapping and its session note budget."""

from __future__ import annotations

import math
import os
import re
from typing import Any, Dict, List, Optional, Tuple

_STD_TILE_RE = re.compile(r"^(?P<world>Heightmap_x\d+_y\d+)_(?P<i>\d+)_(?P<j>\d+)$",
                          re.IGNORECASE)
def parse_tile(name: str) -> Optional[Tuple[str, int, int]]:
    """`Heightmap_x2_y2_3_3` -> ("Heightmap_x2_y2", 3, 3); None for anything
    that is not a STANDARD tile (specials like `..._2_2_dl_01_dixia` fail on
    purpose - the test bank counts only the `_<i>_<j>` grid). Pure."""
    m = _STD_TILE_RE.match(str(name or "").strip())
    if not m:
        return None
    return m.group("world"), int(m.group("i")), int(m.group("j"))


# ------------------------------------------------- R12-07 改动 1: 解析网格换算
# 「这个坐标属于哪一块 sublevel」是 R12-06 里三道题的共同死因，而它有封闭解：
#
#   C01 看门狗    - 读 scan_density 的 tile bbox 判归属，bbox 被越界 actor 撑爆且
#                   互相重叠（2_0: X[-3161,13] 与 2_3: X[-1812,-12] 交叠），模型
#                   原话「等等，[-1180,405] 同时在 2_0 和 2_3 的 bbox 内？」，
#                   在这句话上兜圈到被杀。
#   A01 答错块    - 自己现推网格（「X 在 -512..0 是 col 1」）-> 报 1_6，真值 0_3。
#   G02 拍错块    - 同样的 bbox 推理，自称拍到 4_4，实际那个城门在 2_3。
#
# bbox 为什么不可用（C++ 侧的工程事实）：NeuroMapNav.cpp 的 TileWorldBounds() 返回
# `Tile.Info.Bounds.ShiftBy(AbsolutePosition)` —— Bounds 是关卡**内容**的包围盒，
# 一个越界摆放的 actor 就能把它撑到几公里外。真正的格子原点 `Tile.Info.AbsolutePosition`
# 没有走上 wire（补它要改 C++ 并重编译），所以这里走解析式。
#
# 网格（对 Heightmap_x2_y2 这一个世界成立，磁盘 roster 实测 64 = 8×8）：
#     tile j 的 x 范围 = [-2016 + 252·j, -1764 + 252·j]      j = 0..7
#     tile i 的 y 范围 = [252·i,          252·(i+1)]         i = 0..7
# 即整块世界是 [-2016, 0] × [0, 2016] 的正方形，(x_max, y_min) 角落正好压在世界原点。
# 单位是**米**（返回体口径；wire 是厘米，C++ 侧已经除过 CmPerM）。
#
# 用题库自己写的真值坐标做过 7 处独立交叉验证，全部一致（见 R12-06 报告表）。
# **只对这一个世界开口**：别的世界（Heightmap_x1_y3 等）偏移未经验证，
# 一律返回 None、一个字都不说 —— 编出来的归属比没有归属更糟。
GRID_WORLD = "Heightmap_x2_y2"
GRID_TILE_M = 252.0                       # 一块地的边长（米）
GRID_N = 8                                # 每边 8 块 -> 64 块标准关卡
GRID_X0_M = -GRID_TILE_M * GRID_N         # -2016.0：x 的下界（j=0 的左边）
GRID_Y0_M = 0.0                           # y 的下界（i=0 的下边）


def grid_of(world: Optional[str]) -> bool:
    """这个世界的解析网格经过验证吗？（大小写不敏感，None/空 = 未知 = False）"""
    return (os.environ.get("OPENGSDL_GRID_PROFILE") == "legacy_heightmap"
            and str(world or "").strip().lower() == GRID_WORLD.lower())


def tile_ij(x: Any, y: Any, world: str = GRID_WORLD) -> Optional[Tuple[int, int]]:
    """世界坐标（米）-> (i, j)，落在 64 格之外或世界不认识时 None。纯函数。"""
    if not grid_of(world):
        return None
    try:
        fx, fy = float(x), float(y)
    except (TypeError, ValueError):
        return None
    j = int(math.floor((fx - GRID_X0_M) / GRID_TILE_M))
    i = int(math.floor((fy - GRID_Y0_M) / GRID_TILE_M))
    if not (0 <= i < GRID_N and 0 <= j < GRID_N):
        return None
    return i, j


def tile_name_at(x: Any, y: Any, world: str = GRID_WORLD) -> Optional[str]:
    """世界坐标（米）-> `Heightmap_x2_y2_<i>_<j>`；格子外 None。纯函数。"""
    ij = tile_ij(x, y, world)
    return f"{GRID_WORLD}_{ij[0]}_{ij[1]}" if ij else None


def tile_extent(i: Any, j: Any, world: str = GRID_WORLD
                ) -> Optional[Dict[str, float]]:
    """反向：(i, j) -> 这块地的 x/y 范围（米）。格子外 None。纯函数。"""
    if not grid_of(world):
        return None
    try:
        ii, jj = int(i), int(j)
    except (TypeError, ValueError):
        return None
    if not (0 <= ii < GRID_N and 0 <= jj < GRID_N):
        return None
    return {"x0": GRID_X0_M + GRID_TILE_M * jj,
            "x1": GRID_X0_M + GRID_TILE_M * (jj + 1),
            "y0": GRID_Y0_M + GRID_TILE_M * ii,
            "y1": GRID_Y0_M + GRID_TILE_M * (ii + 1)}


def tile_tag(at: Any, world: str = GRID_WORLD) -> str:
    """一个坐标行要贴的 `tile` 值：`"2_3"`，格子外 `"out"`，世界不认识 `""`。

    **触发判据（改动 1 的第一档）**：这一行本来就在打印一个世界坐标。不新增行、
    只往已有的 fdict 里加一个 ~11 字符的键 —— 「这个点在哪一块」正是 A01/G02
    问的东西，而它此前只能靠模型自己现推。`out` 不是失败，它是答案：那个点
    不在这 64 块标准关卡里（题库判分口径明说 `_dixia`/`_yincang` 不计入）。
    永不抛异常。"""
    try:
        seq = list(at or [])
        if len(seq) < 2 or not grid_of(world):
            return ""
        ij = tile_ij(seq[0], seq[1], world)
        return f"{ij[0]}_{ij[1]}" if ij else "out"
    except (TypeError, ValueError):
        return ""


# 公式脚注的会话预算：完整措辞 1 次，之后一行简写，总共 GRID_NOTE_BUDGET 次。
# 理由同 R12-02 B02 的教训 —— 无条件常驻脚注会把 token 打上天，而这条脚注
# 有 ~330 字符，G01 一题打 26 发 find_by_class，不设预算就是 8,500 字符。
GRID_NOTE_FULL_CAP = 1
GRID_NOTE_BUDGET = 4
_grid_seen: Dict[str, int] = {"full": 0, "spent": 0}


def reset_grid_note() -> None:
    """忘掉解析网格脚注的会话预算（测试接缝）。"""
    _grid_seen["full"] = 0
    _grid_seen["spent"] = 0


def grid_note(tagged: int = 0, world: str = GRID_WORLD) -> List[str]:
    """双向换算公式的可复述脚注（改动 1 的第二档）。

    **触发判据**：本次返回体真的标注过至少一个 `tile:` 值（`tagged>=1`）。
    也就是说，脚注永远跟着它解释的那些标注一起出现，绝不空转；一次都没标注的
    返回体一个字符都不付。空列表 = 本次不该出。永不抛异常。"""
    try:
        if int(tagged) <= 0 or not grid_of(world):
            return []
        if _grid_seen["spent"] >= GRID_NOTE_BUDGET:
            return []
        _grid_seen["spent"] += 1
        # 整数写法：这几个常数本来就是整米，`fnum` 的 252.0 / -2016.0 既难读又多字符。
        sz, x0, n = int(GRID_TILE_M), int(GRID_X0_M), GRID_N
        if _grid_seen["full"] >= GRID_NOTE_FULL_CAP:
            return [f"  # (tile:i_j = the {GRID_WORLD} sublevel that coord sits in; "
                    f"x=[{x0}+{sz}j, {x0 + sz}+{sz}j], y=[{sz}i, {sz}i+{sz}], metres)"]
        _grid_seen["full"] += 1
        return [
            f"  # tile:i_j = which {GRID_WORLD}_<i>_<j> sublevel that coordinate "
            "falls in - computed from the world grid, NOT from tile bboxes "
            "(those are CONTENT extents, blown out by out-of-place actors, and "
            "they OVERLAP - never decide belonging from them).",
            f"  # the grid is exact and closed: {n}x{n}={n * n} tiles of {sz}m. "
            f"tile _<i>_<j> covers x=[{x0}+{sz}j, {x0 + sz}+{sz}j], "
            f"y=[{sz}i, {sz}i+{sz}] metres, so both directions are arithmetic: "
            f"i=floor(y/{sz}), j=floor((x+{-x0})/{sz}).",
            f"  # e.g. tile _3_2 = x[-1512, -1260] y[756, 1008]; `out` = outside all "
            f"{n * n} standard tiles (a `_dixia`/`_yincang` special, or another world).",
        ]
    except (TypeError, ValueError, KeyError):
        return []
