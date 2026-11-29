# -*- coding: utf-8 -*-
"""区域查询层 - LegacyEditor RegionSet 运行时语义的 Python 复刻（阶段 3）。

语义逐条核对自 region_manager.lua / map_utils.lua，不是近似：

- 注册过滤（load_space_region_data:441）：``is_client==1`` 且 ``is_hide!=1``
  且 ``cave_region_names`` 为空（add_region_unit_by_region_data:135）。
- 区域组（:152-180）：``region_group`` 非空的多个子区域合并注册为一个
  逻辑区域，查询返回的 rid 是组 id；独立区域返回自身 id。
- 高度判定（check_in_region:783-796，引擎 quadtree 同款，见
  map_marker_query_problem 的「区域高度检查没通过」注释）：
  有顶面点的区域，``lowest = min(底面点 z)``，
  ``height = 顶面点[0].z − 底面点[0].z``，``highest = lowest + height``；
  pos.z 落在 [lowest, highest] 之外则不命中。z 未给出时不做高度判定。
- 命名（get_three_level_region_by_space_pos:413）：命中 rid 集合分别直查
  三个名字典（不走父链）；二级中配置过 linked_space_no 的行只能用
  ``<space_no>_<rid>`` 键命中；三级默认滤除 level_name 非空且未标
  used_calc_belong_region / marker_ignore_region_level 的行。

数据来源：云端 sem 服务（默认）或本地预览 JSON（--preview / 单测）。
索引：505m 均匀网格预分桶 + 射线法精确判定（与 NeuroMap block 粒度同尺寸，
抄 LegacyEditor RegionSet 的「四叉树深度5/节点100」等效规模，不是同一结构）。
"""
from __future__ import annotations

import json
import math
from typing import Any, Dict, List, Optional, Sequence, Tuple

CELL_CM = 50500.0  # 505m，与 NeuroMap sublevel 粒度一致


def _empty() -> Dict[str, Any]:
    return {"rids": [], "first": "", "second": "", "third": "",
            "region_ids": [0, 0, 0]}


def _in_poly(x: float, y: float, pts: Sequence[Sequence[float]]) -> bool:
    inside = False
    j = len(pts) - 1
    for i in range(len(pts)):
        xi, yi = pts[i]
        xj, yj = pts[j]
        if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / (yj - yi) + xi:
            inside = not inside
        j = i
    return inside


class _SpaceIndex(object):
    """一个 space 的逻辑区域集合 + 均匀网格索引。"""

    def __init__(self) -> None:
        self.entries: List[Dict[str, Any]] = []
        self.grid: Dict[Tuple[int, int], List[int]] = {}

    @staticmethod
    def _cell(v: float) -> int:
        return int(math.floor(v / CELL_CM))

    def add(self, gid: int, points: List[List[float]],
            lowest: Optional[float], highest: Optional[float]) -> None:
        idx = len(self.entries)
        self.entries.append({"gid": gid, "points": points,
                             "lowest": lowest, "highest": highest})
        xs = [p[0] for p in points]
        ys = [p[1] for p in points]
        for cx in range(self._cell(min(xs)), self._cell(max(xs)) + 1):
            for cy in range(self._cell(min(ys)), self._cell(max(ys)) + 1):
                self.grid.setdefault((cx, cy), []).append(idx)

    def candidates(self, x: float, y: float) -> List[int]:
        return self.grid.get((self._cell(x), self._cell(y)), [])


class RegionIndex(object):
    """从 sem 服务（或预览 JSON）加载的区域查询索引。"""

    def __init__(self) -> None:
        self._spaces: Dict[str, _SpaceIndex] = {}
        self._first: Dict[int, str] = {}
        self._second: Dict[int, str] = {}
        # linked_space 行：(space_no, name)——仅当查询 space 与之相同才命中，
        # 对齐 Lua 的 ("<space>_<rid>") 键查找（multi-space 映射暂未解析）。
        self._second_special: Dict[int, Tuple[str, str]] = {}
        self._third: Dict[int, str] = {}
        self._loaded_from = ""
        # 建索引时的原始三级语义行（含 belong_first/belong_second 父链）；
        # 查询不用它，8777 区域图层画路径/配色用。
        self.level_rows: Dict[str, List[Dict[str, Any]]] = {}

    # ------------------------------------------------------------------
    # 构建
    # ------------------------------------------------------------------

    def entries(self, space: str) -> List[Dict[str, Any]]:
        """某 space 的全部逻辑区域条目（gid/points/lowest/highest，只读视图）。"""
        si = self._spaces.get(str(space))
        return list(si.entries) if si else []

    def name_dicts(self) -> Tuple[Dict[int, str], Dict[int, str],
                                  Dict[int, Tuple[str, str]], Dict[int, str]]:
        """(一级, 二级, linked_space 二级, 三级) 命名字典——8777 区域图层用。"""
        return self._first, self._second, self._second_special, self._third

    @classmethod
    def from_tables(cls, geom_rows_by_space: Dict[str, List[Dict[str, Any]]],
                    level_rows: Dict[str, List[Dict[str, Any]]]) -> "RegionIndex":
        """从行数据建索引。geom 行需带 payload 同名字段（见 _add_geom_row）。"""
        idx = cls()
        for sp, rows in geom_rows_by_space.items():
            si = idx._spaces.setdefault(str(sp), _SpaceIndex())
            for row in rows:
                idx._add_geom_row(si, row)
        idx._build_name_dicts(level_rows)
        idx.level_rows = {k: list(v) for k, v in (level_rows or {}).items()}
        return idx

    @classmethod
    def from_cloud_with_levels(
            cls, base: str = "", api_key: str = "",
            spaces: Sequence[str] = ("501", "1")
    ) -> Tuple["RegionIndex", Dict[str, List[Dict[str, Any]]]]:
        """from_cloud 的孪生：同时把三级语义行捞出来（图层画父链要）。"""
        from vector_atlas import sem_client
        base = sem_client.resolve_base_url(base)
        api_key = sem_client.resolve_api_key(api_key)

        def rows_of(table_id: str) -> List[Dict[str, Any]]:
            out = sem_client._request(base, api_key, "GET", "/api/sem/rows",
                                      params={"table_id": table_id,
                                              "limit": "200000"})
            return out.get("rows", [])

        geom: Dict[str, List[Dict[str, Any]]] = {}
        for sp in spaces:
            rows = rows_of("region_geom_%s" % sp)
            for r in rows:
                p = r.get("payload", {})
                g = r.get("geom") or {}
                p["points"] = g.get("points") or []
                geom[str(sp)] = geom.get(str(sp), []) + [p]
        levels = {lv: [r.get("payload", {}) for r in rows_of("region_level_%s" % lv[-1])]
                  for lv in ("l1", "l2", "l3")}
        idx = cls.from_tables(geom, levels)
        idx._loaded_from = "cloud:%s" % base
        return idx, levels

    @classmethod
    def from_cloud(cls, base: str = "", api_key: str = "",
                   spaces: Sequence[str] = ("501", "1")) -> "RegionIndex":
        from vector_atlas import sem_client
        base = sem_client.resolve_base_url(base)
        api_key = sem_client.resolve_api_key(api_key)

        def rows_of(table_id: str) -> List[Dict[str, Any]]:
            out = sem_client._request(base, api_key, "GET", "/api/sem/rows",
                                      params={"table_id": table_id,
                                              "limit": "200000"})
            return out.get("rows", [])

        geom: Dict[str, List[Dict[str, Any]]] = {}
        for sp in spaces:
            rows = rows_of("region_geom_%s" % sp)
            for r in rows:
                p = r.get("payload", {})
                g = r.get("geom") or {}
                p["points"] = g.get("points") or []
                geom[str(sp)] = geom.get(str(sp), []) + [p]
        levels = {lv: [r.get("payload", {}) for r in rows_of("region_level_%s" % lv[-1])]
                  for lv in ("l1", "l2", "l3")}
        idx = cls.from_tables(geom, levels)
        idx._loaded_from = "cloud:%s" % base
        return idx

    @classmethod
    def from_preview(cls, path: str) -> "RegionIndex":
        """本地 regions_preview.json（region_import 无 --push 时的产物）。"""
        with open(path, encoding="utf-8") as f:
            doc = json.load(f)
        geom = {}
        for sp, blob in doc.get("spaces", {}).items():
            rows = []
            for reg in blob.get("regions", []):
                p = dict(reg)
                p["points"] = reg.get("poly") or []
                rows.append(p)
            geom[str(sp)] = rows
        idx = cls.from_tables(geom, doc.get("names", {}))
        idx._loaded_from = "preview:%s" % path
        return idx

    def _add_geom_row(self, si: _SpaceIndex, row: Dict[str, Any]) -> None:
        # 注册过滤（load_space_region_data）：is_client==1 且 is_hide!=1 且无 cave
        if row.get("is_client") != 1:
            return
        if row.get("is_hide") in (1, "1"):
            return
        if row.get("cave"):
            return
        pts = row.get("points") or []
        if len(pts) < 3:
            return
        rid = row.get("id")
        if rid is None:
            return
        gid = row.get("group") or rid   # 组 id 即逻辑 rid
        lowest = row.get("z_low")
        highest = None
        if row.get("hz0") is not None and lowest is not None and row.get("pz0") is not None:
            highest = lowest + (row["hz0"] - row["pz0"])
        si.add(int(gid), pts, lowest, highest)

    def _build_name_dicts(self, level_rows: Dict[str, List[Dict[str, Any]]]) -> None:
        for r in level_rows.get("l1", []):
            rid = r.get("ins_region_id")
            if rid:
                self._first[int(rid)] = r.get("name") or ""
        for r in level_rows.get("l2", []):
            rid = r.get("ins_region_id")
            if not rid:
                continue
            if r.get("linked_space_no"):
                # 有 linked_space_no 的二级行：只能 <space>_<rid> 命中
                self._second_special[int(rid)] = (
                    str(r.get("linked_space_no")), r.get("name") or "")
            else:
                self._second[int(rid)] = r.get("name") or ""
        for r in level_rows.get("l3", []):
            rid = r.get("ins_region_id")
            if not rid:
                continue
            # 运行时默认过滤：level_name 非空且未标两个豁免旗标的行不进字典
            if (r.get("level_name") and not r.get("used_calc_belong_region")
                    and not r.get("marker_ignore_region_level")):
                continue
            self._third[int(rid)] = r.get("name") or ""

    # ------------------------------------------------------------------
    # dump（C++ 侧的索引交付格式）
    # ------------------------------------------------------------------

    def dump_index(self) -> Dict[str, Any]:
        """索引就绪 JSON：C++ FNeuroMapRegionLibrary 建网格索引的全部原料。

        entries = [gid, points[[x,y]..], lowest, highest|None]——注册过滤、
        组合并、高度原料都已在构建时折进 entries，消费方不需要再懂表格逻辑。
        """
        return {
            "spaces": {sp: {"entries": [
                [e["gid"], e["points"], e["lowest"], e["highest"]]
                for e in si.entries]} for sp, si in self._spaces.items()},
            "names": {
                "first": {str(k): v for k, v in self._first.items()},
                "second": {str(k): v for k, v in self._second.items()},
                "second_special": {str(k): list(v)
                                   for k, v in self._second_special.items()},
                "third": {str(k): v for k, v in self._third.items()},
            },
        }

    @classmethod
    def from_dump(cls, doc: Dict[str, Any]) -> "RegionIndex":
        """从 dump_index 文档重建（对称校验用：dump->重建->查询必须一致）。"""
        idx = cls()
        for sp, blob in doc.get("spaces", {}).items():
            si = idx._spaces.setdefault(str(sp), _SpaceIndex())
            for gid, points, lowest, highest in blob.get("entries", []):
                si.add(int(gid), points, lowest, highest)
        names = doc.get("names", {})
        idx._first = {int(k): v for k, v in names.get("first", {}).items()}
        idx._second = {int(k): v for k, v in names.get("second", {}).items()}
        idx._second_special = {int(k): (str(v[0]), v[1])
                               for k, v in names.get("second_special", {}).items()}
        idx._third = {int(k): v for k, v in names.get("third", {}).items()}
        idx._loaded_from = "dump"
        return idx

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------

    def query(self, x: float, y: float, z: Optional[float] = None,
              space_no: Any = "501", check_height: bool = True) -> Dict[str, Any]:
        """UE 厘米坐标 -> {'rids', 'first', 'second', 'third', 'region_ids'}。

        ``rids`` 为命中的全部逻辑区域 id（组=组 id），与运行时
        ``query_space_pos`` 的返回对齐；``region_ids`` 三级各占一位（缺省 0），
        与 Lua 的 ``listlib.fromvalue(0, 3)`` 对齐。
        """
        sp = self._spaces.get(str(space_no))
        if sp is None:
            return _empty()
        gids: List[int] = []
        seen = set()
        for idx in sp.candidates(x, y):
            e = sp.entries[idx]
            gid = e["gid"]
            if gid in seen:
                continue
            if (check_height and z is not None and e["highest"] is not None
                    and e["lowest"] is not None):
                if z < e["lowest"] or z > e["highest"]:
                    continue
            if _in_poly(x, y, e["points"]):
                seen.add(gid)
                gids.append(gid)
        if not gids:
            return _empty()

        first = second = third = ""
        region_ids = [0, 0, 0]
        for gid in gids:
            if gid in self._first:
                first = self._first[gid]
                region_ids[0] = gid
                break
        for gid in gids:
            if gid in self._second_special:
                sp_no, name = self._second_special[gid]
                if sp_no == str(space_no):
                    second = name
                    region_ids[1] = gid
                    break
                # 该 rid 在此 space 无二级名，继续看后面的命中
            elif gid in self._second:
                second = self._second[gid]
                region_ids[1] = gid
                break
        for gid in gids:
            if gid in self._third:
                third = self._third[gid]
                region_ids[2] = gid
                break
        return {"rids": gids, "first": first, "second": second,
                "third": third, "region_ids": region_ids}


# --------------------------------------------------------------------------
# CLI：手动验证用
# --------------------------------------------------------------------------

def main() -> int:
    import argparse
    ap = argparse.ArgumentParser(description="区域落点查询（本地/云端）")
    ap.add_argument("--server", default="", help="云端 shots 服务地址；不给则用 --preview")
    ap.add_argument("--api-key", default="")
    ap.add_argument("--preview", default="", help="regions_preview.json 路径")
    ap.add_argument("--spaces", default="501", help="逗号分隔（--dump 用）")
    ap.add_argument("--space", default="")
    ap.add_argument("--x", type=float, default=None)
    ap.add_argument("--y", type=float, default=None)
    ap.add_argument("--z", type=float, default=None)
    ap.add_argument("--dump", action="store_true",
                    help="输出索引就绪 JSON（C++ FNeuroMapRegionLibrary 的输入）")
    ap.add_argument("--out", default="", help="--dump 写出路径，缺省打到 stdout")
    args = ap.parse_args()

    spaces = tuple(s.strip() for s in args.spaces.split(",") if s.strip())
    if args.server or not args.preview:
        idx = RegionIndex.from_cloud(args.server, args.api_key, spaces=spaces)
    else:
        idx = RegionIndex.from_preview(args.preview)
    if args.dump:
        doc = json.dumps(idx.dump_index(), ensure_ascii=False,
                         separators=(",", ":"))
        if args.out:
            with open(args.out, "w", encoding="utf-8") as f:
                f.write(doc)
            print("dump 已写出: %s (%.1f MB)" % (args.out, len(doc) / 1048576.0))
        else:
            print(doc)
        return 0
    space = args.space or spaces[0]
    print(json.dumps(idx.query(args.x, args.y, args.z, space),
                     ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
