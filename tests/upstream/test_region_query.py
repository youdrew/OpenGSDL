# -*- coding: utf-8 -*-
"""region_query 单元测试：合成数据，不依赖 F: 盘。

逐条对齐 LegacyEditor 运行时语义（region_manager.lua / map_utils.lua）：
注册过滤 / 组合并 / 高度判定 / linked_space 二级键 / 三级默认过滤 / space 隔离。
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from vector_atlas.region_query import RegionIndex  # noqa: E402


def sq(x0, y0, x1, y1):
    return [[x0, y0], [x1, y0], [x1, y1], [x0, y1]]


def geom(rid, points, group=None, is_client=1, is_hide=None, cave="",
         z_low=None, pz0=None, hz0=None):
    return {"id": rid, "group": group, "is_client": is_client,
            "is_hide": is_hide, "cave": cave, "points": points,
            "z_low": z_low, "pz0": pz0, "hz0": hz0}


# 合成世界（UE cm）：
#   甲区 L1 [(-10万,-10万)..(10万,10万)] ⊃ 丙区 L2 [(-8万,-8万)..(-2万,-2万)]
#   ⊃ 丁区 L3 [(-6万,-6万)..(-4万,-4万)]
GEOM_501 = [
    geom(1002, sq(-100000, -100000, 100000, 100000)),
    geom(10031030, sq(-80000, -80000, -20000, -20000)),
    geom(1003103001, sq(-60000, -60000, -40000, -40000)),
    # 组：两个不连通的方块合并成逻辑区 3000
    geom(2001, sq(200000, 200000, 210000, 210000), group=3000),
    geom(2002, sq(300000, 300000, 310000, 310000), group=3000),
    # 注册过滤三兄弟：都不应命中
    geom(4001, sq(0, 0, 10000, 10000), is_client=0),
    geom(4002, sq(20000, 0, 30000, 10000), is_hide=1),
    geom(4003, sq(40000, 0, 50000, 10000), cave="cave1"),
    # 高度判定：底 0，顶面点高 5000 → [0, 5000]
    geom(5001, sq(200000, 0, 210000, 10000), z_low=0.0, pz0=0.0, hz0=5000.0),
    # 三级默认过滤实验台
    geom(9001, sq(400000, 0, 410000, 10000)),   # level_name 且无豁免 → 无名
    geom(9002, sq(500000, 0, 510000, 10000)),   # marker_ignore → 有名
]
GEOM_1 = [
    # 同 rid 不同 space：几何不同，查询结果按 space 隔离
    geom(1002, sq(-1000000, -1000000, -900000, -900000)),
    # 丙区在 1 里也存在（同 rid），但 linked_space 键是 501 → 二级名不命中
    geom(10031030, sq(-80000, -80000, -20000, -20000)),
]

LEVELS = {
    "l1": [{"no": 1, "name": "甲区", "ins_region_id": 1002}],
    "l2": [
        {"no": 10031030, "name": "丙区", "ins_region_id": 10031030,
         "linked_space_no": 501},
        {"no": 2000, "name": "组区", "ins_region_id": 3000},
    ],
    "l3": [
        {"no": 10012, "name": "丁区", "ins_region_id": 1003103001},
        {"no": 10013, "name": "地下暗区", "ins_region_id": 9001,
         "level_name": "cave_level"},
        {"no": 10014, "name": "豁免区", "ins_region_id": 9002,
         "level_name": "x", "marker_ignore_region_level": 1},
    ],
}


def make_index():
    return RegionIndex.from_tables({"501": GEOM_501, "1": GEOM_1}, LEVELS)


class RegionQueryTest(unittest.TestCase):
    def test_nested_chain(self):
        idx = make_index()
        r = idx.query(-50000.0, -50000.0, space_no=501)
        self.assertEqual((r["first"], r["second"], r["third"]),
                         ("甲区", "丙区", "丁区"))
        self.assertEqual(r["region_ids"], [1002, 10031030, 1003103001])
        self.assertIn(1002, r["rids"])

    def test_only_first_hit_when_outside_children(self):
        idx = make_index()
        r = idx.query(0.0, 90000.0, space_no=501)  # 甲区内、丙区外
        self.assertEqual((r["first"], r["second"], r["third"]), ("甲区", "", ""))
        self.assertEqual(r["region_ids"], [1002, 0, 0])

    def test_boundary(self):
        idx = make_index()
        # 丁区方块边 x=-60000：外侧 1cm 不中，内侧 1cm 中
        self.assertEqual(idx.query(-60001.0, -50000.0, space_no=501)["third"], "")
        self.assertEqual(
            idx.query(-59999.0, -50000.0, space_no=501)["third"], "丁区")

    def test_world_outside_empty(self):
        idx = make_index()
        r = idx.query(9e9, 9e9, space_no=501)
        self.assertEqual(r["rids"], [])
        self.assertEqual(r["region_ids"], [0, 0, 0])

    def test_height_check(self):
        idx = make_index()
        at = (205000.0, 5000.0)
        self.assertEqual(idx.query(*at, z=3000.0, space_no=501)["rids"], [5001])
        # 超出 highest=5000：不命中
        self.assertEqual(idx.query(*at, z=6000.0, space_no=501)["rids"], [])
        # 低于 lowest=0：不命中
        self.assertEqual(idx.query(*at, z=-1.0, space_no=501)["rids"], [])
        # 不给 z：不做高度判定
        self.assertEqual(idx.query(*at, space_no=501)["rids"], [5001])
        # 显式关掉高度检查
        self.assertEqual(idx.query(*at, z=99999.0, space_no=501,
                                   check_height=False)["rids"], [5001])

    def test_group_merged_as_one_logical_region(self):
        idx = make_index()
        r1 = idx.query(205000.0, 205000.0, space_no=501)
        r2 = idx.query(305000.0, 305000.0, space_no=501)
        self.assertEqual(r1["rids"], [3000])
        self.assertEqual(r2["rids"], [3000])
        self.assertEqual(r1["second"], "组区")
        self.assertEqual(r1["region_ids"][1], 3000)

    def test_registration_filter(self):
        idx = make_index()
        self.assertEqual(idx.query(5000.0, 5000.0, space_no=501)["rids"], [1002])  # is_client=0 不中
        self.assertEqual(idx.query(25000.0, 5000.0, space_no=501)["rids"], [1002])  # is_hide=1 不中
        self.assertEqual(idx.query(45000.0, 5000.0, space_no=501)["rids"], [1002])  # cave 不中

    def test_space_isolation(self):
        idx = make_index()
        r = idx.query(-950000.0, -950000.0, space_no=1)
        self.assertEqual(r["first"], "甲区")
        # 501 在同坐标没有几何
        self.assertEqual(idx.query(-950000.0, -950000.0, space_no=501)["rids"], [])
        # 不认识的 space：空
        self.assertEqual(idx.query(0.0, 0.0, space_no=999)["rids"], [])

    def test_linked_space_second_space_key(self):
        idx = make_index()
        # 同位置在 501 命中丙区（linked_space 键匹配）
        self.assertEqual(idx.query(-50000.0, -30000.0, space_no=501)["second"], "丙区")
        # 在 1 里同 rid 命中几何但二级名不命中（键是 501_10031030）
        r = idx.query(-50000.0, -30000.0, space_no=1)
        self.assertEqual(r["second"], "")
        self.assertIn(10031030, r["rids"])

    def test_third_level_default_filter(self):
        idx = make_index()
        # level_name 非空且无豁免 → 不进三级字典
        r = idx.query(405000.0, 5000.0, space_no=501)
        self.assertEqual(r["rids"], [9001])
        self.assertEqual(r["third"], "")
        # marker_ignore_region_level 豁免 → 有名
        r = idx.query(505000.0, 5000.0, space_no=501)
        self.assertEqual(r["third"], "豁免区")

    def test_unknown_space_result_independent(self):
        # 返回的字典互不影响（region_ids 不共享引用）
        idx = make_index()
        a = idx.query(9e9, 9e9, space_no=501)
        b = idx.query(9e9, 9e9, space_no=501)
        a["region_ids"][0] = 999
        self.assertEqual(b["region_ids"], [0, 0, 0])


if __name__ == "__main__":
    unittest.main()
