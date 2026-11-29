"""Round-3 acceptance fixes: nav tools (scan_density / fly_to cooking,
auto-anchor decision), sees/sees_far inventory, AABB pick fallback,
truncation surfacing, and the debug log (JSONL for the editor panel)."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from collections import OrderedDict

from gsdl import callables as cb
from gsdl import encoder as enc
from gsdl import viewblocks as vb
from gsdl.clustering import organize
from gsdl.model import Group, Instance, RegionInfo, Snapshot, Terrain
from gsdl.vocab import yaw_to_bearing
from mcp_server import debuglog
from mcp_server import locate_tools
from mcp_server import nav_tools
from tools.mock_ue_responder import answer

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "office_probe.json"


def _req(query):
    return {"schema_version": 1, "request_id": "t", "region_id": "S1",
            "query": query}


def _group(short, cls, size, positions):
    g = Group(asset=f"/Game/M/{short}.{short}", short=short, cls=cls,
              mesh_size=size, n_total=len(positions))
    for (x, y) in positions:
        g.instances.append(Instance(x=x, y=y, z_bottom=0.0, yaw=0.0,
                                    sx=size[0], sy=size[1], sz=size[2], group=g))
    return g


def _snapshot(groups, bbox=(0, -50, 100, 50), truncated=False, fraction=1.0):
    return Snapshot(region_id="RT", region=RegionInfo(bbox=bbox, area_m2=1.0),
                    groups=groups,
                    total_instances=sum(g.n_total for g in groups),
                    truncated=truncated, sample_fraction=fraction,
                    terrain=Terrain(present=False), viewpoint=None)


# ---------------------------------------------------- coverage footnote (R12-03)

def _cov(std_loaded=24, world="Heightmap_x2_y2", seen=None):
    """A coverage snapshot shaped like coverage_from_scan()'s output."""
    std = [f"{world}_{i}_{j}" for i in range(8) for j in range(8)]
    return {"total": 5514, "loaded": std_loaded, "seen": seen or {},
            "loaded_names": std[:std_loaded], "loaded_exact": False,
            "loaded_unseen": 0, "window": 128, "world": world, "std": std,
            "std_loaded": std[:std_loaded], "std_unloaded": std[std_loaded:],
            "special_loaded": [], "roster_from_disk": True,
            "heightmap_dir": "", "project_dir": None}


class TestCoverageFootnote(unittest.TestCase):
    """R12-02 measured the generic footnote costing B02 +437% chars: on a
    "does X exist at all" question, "the other 51 tiles are invisible" reads as
    "you may not stop yet". Two fixes pinned here - a 0-hit wording that makes
    "none found" a legal conclusion, and one full footnote per session."""

    def setUp(self):
        nav_tools.reset_scope_dedup()

    def test_zero_hit_wording_permits_a_negative_conclusion(self):
        text = " ".join(nav_tools.coverage_lines(_cov(), hits=0))
        self.assertIn("0 hit", text)
        self.assertIn("MORE OF THE SAME WORLD", text)
        self.assertIn("not another era", text)
        self.assertIn("complete answer", text)          # the stop signal
        # and it must NOT be the old "go widen" nag
        self.assertNotIn("to widen", text)

    def test_hits_present_keeps_the_widening_route(self):
        text = " ".join(nav_tools.coverage_lines(_cov(), hits=7))
        self.assertIn("64 tiles, 24 loaded", text)
        self.assertIn("stream_tiles(tile_names=", text)

    def test_second_footnote_of_a_variant_compresses(self):
        cov = _cov()
        first = nav_tools.coverage_lines(cov, hits=7)
        second = nav_tools.coverage_lines(cov, hits=7)
        self.assertGreater(len("".join(first)), 150)
        self.assertEqual(second, ["  # (scope unchanged: 24/64 tiles loaded)"])

    def test_zero_hit_is_its_own_variant(self):
        cov = _cov()
        nav_tools.coverage_lines(cov, hits=7)            # spends the "gen" budget
        text = " ".join(nav_tools.coverage_lines(cov, hits=0))
        self.assertIn("complete answer", text)           # stop signal still spelled out

    def test_a_changed_loaded_count_re_earns_the_full_text(self):
        nav_tools.coverage_lines(_cov(24), hits=7)
        text = " ".join(nav_tools.coverage_lines(_cov(28), hits=7))
        self.assertIn("64 tiles, 28 loaded", text)       # genuinely new -> say it

    def test_named_unloaded_tile_ignores_the_dedup(self):
        cov = _cov(seen={"Heightmap_x2_y2_5_0": False})
        nav_tools.coverage_lines(cov, hits=0)            # spends the "zero" budget
        lines = nav_tools.coverage_lines(cov, named=["Heightmap_x2_y2_5_0"], hits=0)
        self.assertIn("NOT LOADED", lines[0])
        self.assertIn('stream_tiles(tile_names=["Heightmap_x2_y2_5_0"])', lines[0])
        self.assertEqual(lines[1], "  # (scope unchanged: 24/64 tiles loaded)")

    def test_fully_loaded_world_still_pays_nothing(self):
        # nothing unseen anywhere -> the footnote would be a lie, so it is silent
        full = dict(_cov(64), loaded=5514)
        self.assertEqual(nav_tools.coverage_lines(full, hits=0), [])
        self.assertEqual(nav_tools.coverage_lines(full, hits=7), [])

    # ------------------------------------------------- R12-05 改动 1：修缺陷
    def test_zero_hit_keeps_the_escape_hatch(self):
        """R12-04 的 F02：0 命中变体砍掉了普通变体那句可照抄的 stream_tiles，
        模型就再没见过怎么扩范围，被锁死在错误路线上。收手信号和逃生通道必须共存。"""
        text = " ".join(nav_tools.coverage_lines(_cov(), hits=0))
        self.assertIn("complete answer", text)                    # 收手信号还在
        self.assertIn('stream_tiles(tile_names=["Heightmap_x2_y2_3_0"])', text)
        self.assertIn("if the question DOES name a tile", text)   # 严格条件，不是催促

    def test_name_lookup_zero_hit_leaks_no_tile_numbers(self):
        """R12-04 的 F02 第 4 发 actor_meta("Heightmap_x2_y2") 0 命中，收到了
        「0 hit in the 24 LOADED tiles ... (of 64)」——把它要的一半答案送给了一个
        用错的工具，于是它确认「这条路是对的」。名字查找的 0 命中是名字没匹配上，
        不是范围问题，一个 tile 数字都不该给。"""
        lines = nav_tools.coverage_lines(_cov(), hits=0, kind="name_lookup")
        text = " ".join(lines)
        for leak in ("24", "64", "0 hit in", "MORE OF THE SAME WORLD"):
            self.assertNotIn(leak, text, leak)
        self.assertIn("matches by ASSET NAME", text)
        # 但逃生通道照给，而且指向真正能答名单的工具
        self.assertIn('scan_density(world="Heightmap_x2_y2")', text)
        self.assertIn("copy this line", text)

    def test_name_lookup_with_hits_is_unaffected(self):
        text = " ".join(nav_tools.coverage_lines(_cov(), hits=3, kind="name_lookup"))
        self.assertIn("64 tiles, 24 loaded", text)      # 正常命中走原路

    def test_name_lookup_note_is_deduped(self):
        nav_tools.coverage_lines(_cov(), hits=0, kind="name_lookup")
        self.assertEqual(nav_tools.coverage_lines(_cov(), hits=0,
                                                  kind="name_lookup"), [])


# --------------------------------- stream_tiles radius 自曝 (R12-05 改动 3)

class TestRadiusFutility(unittest.TestCase):
    """已确证的工程事实：越界归属把 tile 的 bbox 撑到最宽约 191 公里，几乎每块
    的 bbox 都罩住相机，radius 筛选基本失效。R12-04 的 F02 三发 radius 调用烧掉
    223.9s（占全题 73%）换回无用结果。"""

    def setUp(self):
        nav_tools.reset_radius_warn()

    def _data(self, in_radius=37, skipped=0, loaded=("Heightmap_x2_y2_1_1",)):
        return {"world_composition": True, "tiles_in_radius": in_radius,
                "tiles_already_loaded": 0, "tiles_loaded_now": len(loaded),
                "tiles_skipped": skipped, "loaded": list(loaded),
                "camera": {"pos": [0, 0, 0]}}

    def test_bloated_radius_self_reports_and_hands_over_a_real_name(self):
        lines = nav_tools.radius_futility_lines(self._data(), _cov())
        text = " ".join(lines)
        self.assertIn("does not discriminate", text)
        self.assertIn("191 km", text)                     # 为什么，不是光说别用
        self.assertIn('stream_tiles(tile_names=["Heightmap_x2_y2_3_0"])', text)
        self.assertIn('scan_density(world="Heightmap_x2_y2")', text)

    def test_a_discriminating_radius_says_nothing(self):
        self.assertEqual(nav_tools.radius_futility_lines(self._data(in_radius=2)), [])

    def test_hitting_the_cap_also_counts_as_not_discriminating(self):
        lines = nav_tools.radius_futility_lines(self._data(in_radius=2, skipped=9))
        self.assertTrue(lines)

    def test_world_falls_back_to_the_names_just_loaded(self):
        """覆盖快照是冷的也不能哑火——从刚加载的块名反推世界名，绝不额外过桥。"""
        lines = nav_tools.radius_futility_lines(self._data(), None)
        self.assertIn('scan_density(world="Heightmap_x2_y2")', " ".join(lines))

    def test_second_radius_call_only_gets_a_reminder(self):
        nav_tools.radius_futility_lines(self._data(), _cov())
        second = nav_tools.radius_futility_lines(self._data(), _cov())
        self.assertEqual(len(second), 1)
        self.assertLess(len(second[0]), 110)

    def test_by_name_loads_never_see_it(self):
        text = nav_tools.cook_stream_text(self._data(), "St1", "o", by_name=True)
        self.assertNotIn("does not discriminate", text)


# ------------------------------------------ actor_meta 就地路由 (R12-04 改动 B)

class TestActorMetaHint(unittest.TestCase):
    """R12-03 的 D02：模型确实在找 `bound`（第 62~65 发绕 select_actors +
    get_selection 拼了个两步替代品，10,215 字符），但 actor_meta 全题零调用，而
    `instructions=` 里那条路由连续三轮买到零。这里钉住「就地给一行可照抄的调用 +
    严格的会话预算」这两件事，别让它退化成 B02 那种无条件常驻脚注。"""

    def setUp(self):
        nav_tools.reset_actor_meta_hint()

    def test_line_carries_the_real_name_and_explains_bound(self):
        lines = nav_tools.actor_meta_hint("pref_building_gatetower_01", "focus")
        self.assertEqual(len(lines), 1)
        self.assertIn('actor_meta("pref_building_gatetower_01")', lines[0])
        self.assertIn("H = height", lines[0])          # bound 的语义，不只是调用
        self.assertLess(len(lines[0]), 160)            # 长度纪律：一行，不许发胖

    def test_same_name_never_repeats(self):
        nav_tools.actor_meta_hint("gatetower_01", "focus")
        self.assertEqual(nav_tools.actor_meta_hint("gatetower_01", "focus"), [])

    def test_a_new_name_is_new_information(self):
        nav_tools.note_intent("城楼比城墙高多少")      # 有尺寸意图 -> 预算放开
        nav_tools.actor_meta_hint("gatetower_01", "focus")
        second = nav_tools.actor_meta_hint("citywall_02", "focus")
        self.assertIn('actor_meta("citywall_02")', second[0])   # D02 要的是两个 bound

    def test_session_budget_caps_the_noise(self):
        nav_tools.note_intent("how tall")
        for i in range(nav_tools.AMETA_HINT_CAP):
            self.assertTrue(nav_tools.actor_meta_hint(f"asset_{i}", "focus"))
        self.assertEqual(nav_tools.actor_meta_hint("asset_x", "focus"), [])

    # ------------------------------------------------- R12-05 改动 6：收紧
    def test_cold_budget_is_one_line(self):
        """没看到任何尺寸意图时只发 1 条：R12-04 的 G02 连发 2 条、0 转化。
        但**第一条必须留着**——A01 唯一一次逐字照抄就发生在一道完全不问尺寸的
        题上（第 6 发提示 -> 第 8 发照抄），做成硬开关会把它一起砍掉。"""
        self.assertTrue(nav_tools.actor_meta_hint("asset_a", "focus"))
        self.assertEqual(nav_tools.actor_meta_hint("asset_b", "focus"), [])

    def test_dimensional_intent_unlocks_the_rest(self):
        self.assertTrue(nav_tools.actor_meta_hint("asset_a", "focus"))
        self.assertEqual(nav_tools.actor_meta_hint("asset_b", "focus"), [])
        nav_tools.note_intent("这栋楼多高")
        self.assertTrue(nav_tools.actor_meta_hint("asset_b", "focus"))

    def test_heightmap_is_not_a_size_question(self):
        """本工程每块关卡都叫 Heightmap_x2_y2_i_j，不剃掉 `height` 这个判据就恒真。"""
        nav_tools.note_intent("Heightmap_x2_y2_3_3")
        self.assertTrue(nav_tools.actor_meta_hint("asset_a", "focus"))
        self.assertEqual(nav_tools.actor_meta_hint("asset_b", "focus"), [])

    def test_editor_helper_meshes_are_never_worth_measuring(self):
        """R12-04 的 D02 第 7 发把提示行点在了 SplineEditorMesh 上。"""
        for bad in ("SplineEditorMesh", "BillboardComponent", "BuilderBrush",
                    "SM_EditorSphere", "Cube"):
            self.assertEqual(nav_tools.actor_meta_hint(bad, "focus"), [], bad)
        self.assertTrue(nav_tools.actor_meta_hint("pref_building_citywall_01",
                                                  "focus"))

    def test_calling_actor_meta_shuts_it_up(self):
        nav_tools.note_actor_meta_call()      # 映射建立了 -> 从此闭嘴
        self.assertEqual(nav_tools.actor_meta_hint("gatetower_01", "focus"), [])

    def test_no_real_name_no_line(self):
        for bad in (None, "", "   ", "?", "*"):
            self.assertEqual(nav_tools.actor_meta_hint(bad, "focus"), [], bad)

    def test_select_cook_carries_it_when_handed_in(self):
        rec = {"actor": "building_citywall159", "asset": "citywall_02",
               "at": [1.0, 2.0, 3.0], "bound": [32.4, 63.79, 43.5]}
        data = {"mode": "current", "actors": [rec], "selection_total": 1}
        note = nav_tools.actor_meta_hint(rec["asset"], "select")
        text = nav_tools.cook_select_text("S9", data, "get_selection() -> S9",
                                          ameta_note=note)
        self.assertIn('actor_meta("citywall_02")', text)
        # 没递进来就一个字也不多说（cook 保持纯函数）
        plain = nav_tools.cook_select_text("S9", data, "o")
        self.assertNotIn("actor_meta(", plain)


# ------------------------------------------------------------------ nav cooking

class TestScanFlyCooking(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.exchange = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_scan_cook(self):
        data = answer(_req({"op": "scan", "cell": 100.0, "top_k": 5}), {}, self.exchange)
        self.assertEqual(data["status"], "ok")
        text = nav_tools.cook_scan_text(data, "S1", "scan_density(cell=100m) -> S1")
        squeezed = " ".join(text.split())
        self.assertIn("scan(id=S1", squeezed)
        self.assertIn("S1 total 47", squeezed)
        self.assertIn("dense_at", squeezed)
        self.assertIn("SM_MockBox", squeezed)
        self.assertIn("sublevels {total:3, loaded:1}", squeezed)
        self.assertIn("MockTile_x1_y0", squeezed)
        self.assertIn("loaded:false", squeezed)
        self.assertIn("stream_tiles", squeezed)  # unloaded-tile hint

    def test_fly_cook_and_bearing(self):
        data = answer(_req({"op": "fly_to", "coord": [50.0, -50.0, 30.0],
                            "yaw": 90.0}), {}, self.exchange)
        text = nav_tools.cook_fly_text(data, "F1", "fly_to([50, -50, 30]m) -> F1")
        squeezed = " ".join(text.split())
        self.assertIn("view(id=F1", squeezed)
        self.assertIn("source=fly_to", squeezed)
        self.assertIn("camera_at", squeezed)
        self.assertIn("yaw=0.0°", squeezed)  # UE yaw 90 -> bearing 0 (north)
        # fly_to is camera-only now: no tile block, and the hint points to stream_tiles
        self.assertNotIn("in_radius", squeezed)
        self.assertIn("camera-only", squeezed)
        self.assertIn("stream_tiles", squeezed)
        # compass -> UE yaw conversion is the inverse map
        self.assertAlmostEqual(nav_tools._bearing_to_ue_yaw(0.0), 90.0)
        self.assertAlmostEqual(nav_tools._bearing_to_ue_yaw(90.0), 0.0)

    def test_stream_tiles_cook(self):
        data = answer(_req({"op": "fly_to", "coord": [50.0, -50.0, 30.0],
                            "load_radius": 500.0, "max_tiles": 8}), {}, self.exchange)
        self.assertEqual(data["status"], "ok")
        text = nav_tools.cook_stream_text(
            data, "St1", "stream_tiles(center=[50, -50]m, radius=500) -> St1")
        squeezed = " ".join(text.split())
        self.assertIn("stream(id=St1", squeezed)
        self.assertIn("source=stream_tiles", squeezed)
        self.assertIn("camera_now", squeezed)
        self.assertIn("in_radius:2", squeezed)
        self.assertIn("loaded_now:1", squeezed)
        self.assertIn("loaded now: MockTile_x1_y0", squeezed)

    def test_stream_tiles_by_name_cook(self):
        # the by-name tile path (stream_tiles tile_names=...): mock matches
        # MockTile_x1_y0 exactly, loads it (x0_y0 counts as already-loaded)
        data = answer(_req({"op": "fly_to", "coord": [0.0, 0.0, 0.0],
                            "tile_names": ["MockTile_x1_y0"]}), {}, self.exchange)
        self.assertEqual(data["status"], "ok")
        self.assertEqual(data["tiles_loaded_now"], 1)
        self.assertEqual(data["tiles_already_loaded"], 0)
        text = nav_tools.cook_stream_text(
            data, "St2",
            "stream_tiles(tile_names=['MockTile_x1_y0']) -> St2", by_name=True)
        squeezed = " ".join(text.split())
        self.assertIn("stream(id=St2", squeezed)
        self.assertIn("loaded now: MockTile_x1_y0", squeezed)

    def test_stream_tiles_by_name_prefix_match(self):
        # a prefix wildcard also matches (MockTile_x1_* -> x1_y0)
        data = answer(_req({"op": "fly_to", "coord": [0.0, 0.0, 0.0],
                            "tile_names": ["MockTile_x1_"]}), {}, self.exchange)
        self.assertEqual(data["status"], "ok")
        self.assertIn("MockTile_x1_y0", data["loaded"])

    def test_pick_anchor_thresholds(self):
        scan = {"cells": [{"bbox": [0, 0, 100, 100], "n": 500}]}
        self.assertIsNotNone(nav_tools.pick_anchor(scan, 10))       # 500 > max(40, 100)
        self.assertIsNone(nav_tools.pick_anchor(scan, 400))         # 500 < 1600
        self.assertIsNone(nav_tools.pick_anchor({"cells": []}, 0))  # nothing scanned


# ------------------------------------------------------------- sees inventory

class TestViewInventory(unittest.TestCase):
    def _org(self):
        # one tree ASSET, two spatial clumps: 3 near + 1 far (same base name);
        # plus a pagoda that is FARTHER and covers FEWER pixels than the far
        # tree - only the per-base guarantee can carry it into `sees_far`
        trees = _group("SM_Tree", "StaticMesh", (4.0, 4.0, 8.0),
                       [(10.0, -1.0), (11.0, 0.0), (12.0, 1.0), (30.0, 6.0)])
        pagoda = _group("SM_Pagoda", "StaticMesh", (6.0, 6.0, 15.0), [(60.0, -5.0)])
        snap = _snapshot([trees, pagoda])
        return organize(snap)

    def _cam(self):
        return vb.Camera(pos=(0.0, 0.0, 2.0), yaw=0.0, pitch=0.0,
                         fov_h=90.0, width=640, height=360)

    def test_base_name(self):
        self.assertEqual(vb.base_name("shrub_haystack03_c1_2"), "shrub_haystack03")
        self.assertEqual(vb.base_name("sm_tree_scattered"), "sm_tree")
        self.assertEqual(vb.base_name("rock20"), "rock20")

    def test_far_landmark_survives(self):
        primary, secondary, dropped = vb.view_inventory(
            self._cam(), self._org(), primary_limit=1, secondary_limit=8)
        self.assertEqual(len(primary), 1)
        names = [v.name for v in primary + secondary]
        self.assertTrue(any("pagoda" in n for n in names),
                        f"pagoda missing from {names}")
        self.assertGreaterEqual(dropped, 0)

    def test_class_guarantee_beats_coverage(self):
        # secondary_limit=1: the pagoda (new base name) must win the single
        # slot even though the far tree has more screen coverage
        primary, secondary, _ = vb.view_inventory(
            self._cam(), self._org(), primary_limit=1, secondary_limit=1)
        self.assertEqual(len(secondary), 1)
        self.assertIn("pagoda", secondary[0].name)

    def test_view_block_text(self):
        cam = self._cam()
        primary, secondary, dropped = vb.view_inventory(cam, self._org(),
                                                        primary_limit=1)
        text = vb.build_view_block("V9", cam, "x.png", None, primary, "R1",
                                   "viewport", secondary=secondary,
                                   dropped=3, region_extent="r=30m")
        squeezed = " ".join(text.split())
        self.assertIn("sees_far", squeezed)
        self.assertIn("extent r=30m", squeezed)
        self.assertIn("+3 more in-frame subjects", squeezed)


# --------------------------------------------------------------- aabb fallback

class TestAabbPick(unittest.TestCase):
    def test_ray_finds_no_collision_box(self):
        box = _group("SM_Water", "StaticMesh", (2.0, 2.0, 2.0), [(6.0, 0.0)])
        org = organize(_snapshot([box], bbox=(0, -10, 20, 10)))
        got = vb.aabb_pick(org, (0.0, 0.0, 1.0), (1.0, 0.0, 0.0), 100.0)
        self.assertIsNotNone(got)
        name, dist = got
        self.assertIn("water", name)
        self.assertAlmostEqual(dist, 5.0, places=2)

    def test_ray_missing_everything(self):
        box = _group("SM_Water", "StaticMesh", (2.0, 2.0, 2.0), [(6.0, 0.0)])
        org = organize(_snapshot([box], bbox=(0, -10, 20, 10)))
        self.assertIsNone(vb.aabb_pick(org, (0.0, 0.0, 1.0), (-1.0, 0.0, 0.0), 100.0))

    def _grass_and_pagoda(self):
        # a huge grass field whose envelope AABB (~[-200..200, -200..200,
        # 0..200]) swallows the camera at z=50, plus a small pagoda 60 m ahead
        grass = _group("SM_Grass", "Foliage", (400.0, 400.0, 200.0), [(0.0, 0.0)])
        pagoda = _group("SM_Pagoda", "StaticMesh", (6.0, 6.0, 15.0), [(60.0, 0.0)])
        return organize(_snapshot([grass, pagoda], bbox=(-200, -200, 200, 200)))

    def test_sky_ray_inside_envelope_is_sky(self):
        # W19: standing inside the grass envelope, a ray at the SKY must not be
        # answered as the grass field (enclosure guard).
        org = self._grass_and_pagoda()
        cam = (0.0, 0.0, 50.0)
        self.assertIsNone(vb.aabb_pick(org, cam, (0.0, 0.0, 1.0), 20000.0))    # straight up
        self.assertIsNone(vb.aabb_pick(org, cam, (0.2, 0.0, 0.98), 20000.0))   # up-and-forward

    def test_forward_pick_past_enclosing_field(self):
        # a ray at the pagoda still resolves it - the enclosing grass is skipped
        # but the pagoda is genuinely ahead
        org = self._grass_and_pagoda()
        got = vb.aabb_pick(org, (0.0, 0.0, 50.0), (1.0, 0.0, -0.6), 20000.0)
        self.assertIsNotNone(got)
        self.assertIn("pagoda", got[0])


# ----------------------------------------------------------- truncation honesty

class TestTruncationSurfacing(unittest.TestCase):
    def _snap(self):
        g = _group("SM_Box", "StaticMesh", (1.0, 1.0, 1.0),
                   [(float(i), 0.0) for i in range(20)])
        return _snapshot([g], truncated=True, fraction=0.51)

    def test_truncated_line_in_region_text(self):
        text = enc.encode(self._snap(), level="LoD1")
        squeezed = " ".join(text.split())
        self.assertIn("truncated {arrays_sampled:~51%}", squeezed)

    def test_breakdown_layer_marks_sampled(self):
        snap = self._snap()
        text = cb.breakdown(snap, organize(snap), "layer")
        squeezed = " ".join(text.split())
        self.assertIn("count ~", squeezed)
        self.assertIn("sampled ~51%", squeezed)

    def test_breakdown_asset_class_stays_exact(self):
        snap = self._snap()
        text = cb.breakdown(snap, organize(snap), "asset_class")
        self.assertNotIn("sampled", text)


# ------------------------------------------------------------------- debug log

class TestDebugLog(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        os.environ.pop("NEUROMAP_DEBUG", None)
        debuglog.configure(self.dir)

    def tearDown(self):
        self.tmp.cleanup()
        os.environ.pop("NEUROMAP_DEBUG", None)

    def _lines(self):
        p = self.dir / "debuglog" / "log.jsonl"
        if not p.exists():
            return []
        return [json.loads(line) for line in
                p.read_text(encoding="utf-8").splitlines() if line.strip()]

    def test_off_by_default(self):
        self.assertFalse(debuglog.enabled())
        debuglog.log_event("tool_call", tool="x", summary="y")
        self.assertEqual(self._lines(), [])

    def test_flag_file_enables(self):
        (self.dir / "debug_on").write_text("on", encoding="utf-8")
        self.assertTrue(debuglog.enabled())
        debuglog.log_event("tool_call", tool="describe_region",
                           summary="describe_region(radius=30)",
                           text='{"radius": 30}')
        rows = self._lines()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["kind"], "tool_call")
        self.assertEqual(rows[0]["tool"], "describe_region")
        self.assertIn("T", rows[0]["ts"])
        self.assertGreater(rows[0]["pid"], 0)

    def test_env_var_enables(self):
        os.environ["NEUROMAP_DEBUG"] = "1"
        self.assertTrue(debuglog.enabled())

    def test_artifact_extraction(self):
        arts = debuglog.artifacts_in(
            'V1 image "D:/proj/Saved/NeuroMap/captures/V1.png" (640x360).\n'
            'V1 image "D:/proj/Saved/NeuroMap/captures/V1_annotated.png".')
        self.assertEqual(len(arts), 2)
        self.assertTrue(arts[0].endswith("V1.png"))

    def test_wrap_tools_logs_call_and_result(self):
        (self.dir / "debug_on").write_text("on", encoding="utf-8")

        def fake_tool(radius: float = 15.0) -> str:
            return f"@gsdl v0.1 radius={radius}"

        tool = SimpleNamespace(fn=fake_tool)
        mcp = SimpleNamespace(_tool_manager=SimpleNamespace(_tools={"fake": tool}))
        self.assertEqual(debuglog.wrap_tools(mcp), 1)
        out = tool.fn(radius=30.0)
        self.assertEqual(out, "@gsdl v0.1 radius=30.0")
        kinds = [r["kind"] for r in self._lines()]
        self.assertEqual(kinds, ["tool_call", "tool_result"])

    def test_error_result_flagged(self):
        (self.dir / "debug_on").write_text("on", encoding="utf-8")

        def broken() -> str:
            return "ERROR: no editor"

        tool = SimpleNamespace(fn=broken)
        mcp = SimpleNamespace(_tool_manager=SimpleNamespace(_tools={"b": tool}))
        debuglog.wrap_tools(mcp)
        tool.fn()
        kinds = [r["kind"] for r in self._lines()]
        self.assertEqual(kinds, ["tool_call", "tool_error"])


# ----------------------------------------------------------- fly_to look_at math

class TestFlyLookAt(unittest.TestCase):
    def test_look_at_cardinals(self):
        # UE yaw 0 = +X (east); grows toward +Y (north)
        yaw, pitch = nav_tools.look_at_to_yaw_pitch([0, 0, 0], [10, 0, 0])
        self.assertAlmostEqual(yaw, 0.0)
        self.assertAlmostEqual(pitch, 0.0)
        self.assertAlmostEqual(yaw_to_bearing(yaw), 90.0)   # facing E
        yaw, _ = nav_tools.look_at_to_yaw_pitch([0, 0, 0], [0, 10, 0])
        self.assertAlmostEqual(yaw, 90.0)
        self.assertAlmostEqual(yaw_to_bearing(yaw), 0.0)    # facing N

    def test_look_at_pitch(self):
        _, pitch = nav_tools.look_at_to_yaw_pitch([0, 0, 0], [10, 0, 10])
        self.assertAlmostEqual(pitch, 45.0)                 # 45 deg up
        _, down = nav_tools.look_at_to_yaw_pitch([0, 0, 100], [10, 0, 90])
        self.assertAlmostEqual(down, -45.0)

    def test_look_at_degenerate_and_clamp(self):
        yaw, pitch = nav_tools.look_at_to_yaw_pitch([5, 5, 5], [5, 5, 5])
        self.assertEqual((yaw, pitch), (0.0, 0.0))          # target == camera
        _, straight_up = nav_tools.look_at_to_yaw_pitch([0, 0, 0], [0, 0, 100])
        self.assertAlmostEqual(straight_up, 89.0)           # pitch clamped


# ---------------------------------------------------------- focus_on_asset framing

class TestFrameCamera(unittest.TestCase):
    def test_front_horizontal_distance_is_framing(self):
        # 8m tall, fov 60, margin 1.3 -> d = 4/tan(30)*1.3 ~ 9.007
        cam = nav_tools.frame_camera([0, 0, 0], [2, 2, 8], fov_deg=60.0,
                                     view="front", margin=1.3)
        self.assertAlmostEqual(cam[0], 0.0)
        self.assertAlmostEqual(cam[1], 9.0067, places=2)
        self.assertAlmostEqual(cam[2], 0.0)

    def test_iso_horizontal_distance_equals_d(self):
        import math
        cam = nav_tools.frame_camera([10, 20, 0], [4, 4, 4], fov_deg=60.0,
                                     view="iso", margin=1.3)
        d = (4 * 0.5) / math.tan(math.radians(60) * 0.5) * 1.3
        d = max(d, 4 * 0.5 + 1.0)
        horiz = math.hypot(cam[0] - 10, cam[1] - 20)
        self.assertAlmostEqual(horiz, d, places=2)
        self.assertGreater(cam[2], 0.0)            # lifted above target

    def test_top_is_overhead(self):
        cam = nav_tools.frame_camera([5, 5, 5], [1, 1, 1], view="top")
        self.assertAlmostEqual(cam[0], 5.0)
        self.assertAlmostEqual(cam[1], 5.0)
        self.assertGreater(cam[2], 5.0)

    def test_tiny_bound_floors_outside(self):
        # 0.11m shard: floor (maxdim/2 + 1) keeps the camera outside it
        cam = nav_tools.frame_camera([0, 0, 0], [0.11, 0.40, 0.11],
                                     view="front", fov_deg=60)
        self.assertGreater(cam[1], 0.5)


class TestFocusCook(unittest.TestCase):
    def _fly(self, cam):
        return {"status": "ok", "camera": {"pos": cam}}

    def test_success_with_bound(self):
        text = nav_tools.cook_focus_text(
            "G1", "statue", "sundries_shrine_statue_01a",
            [100.0, 200.0, 0.0], [6.67, 5.22, 8.57],
            [110.0, 210.0, 8.0], "iso", 60.0,
            "/Game/Res/sundries_shrine_statue_01a.sundries_shrine_statue_01a",
            3, 0, self._fly([110, 210, 8]),
            "focus_on_asset('statue', view=iso) -> G1")
        squeezed = " ".join(text.split())
        self.assertIn("focus(id=G1", squeezed)
        self.assertIn("focused_on", squeezed)
        self.assertIn("bound", squeezed)
        self.assertIn("camera_at", squeezed)
        self.assertIn("capture_view()", squeezed)
        self.assertIn("asset_thumbnail", squeezed)

    def test_fragment_flag(self):
        # 0.11m min dim -> the shard guard fires
        text = nav_tools.cook_focus_text(
            "G2", "statue", "sundries_shrine_statue_02",
            [100.0, 200.0, 0.0], [0.11, 0.40, 0.11],
            [105.0, 205.0, 1.2], "front", 60.0,
            "/Game/Res/g.g", 2, 1, self._fly([105, 205, 1.2]),
            "focus_on_asset -> G2")
        squeezed = " ".join(text.split())
        self.assertIn("fragment?", squeezed)
        self.assertIn("shard", squeezed)

    def test_no_hit_dead_end(self):
        text = nav_tools.cook_focus_text(
            "G3", "nonesuch", "nonesuch", None, None, None, "iso", 60.0,
            None, 0, 0, None, "focus_on_asset -> G3", no_hit=True)
        squeezed = " ".join(text.split())
        self.assertIn("0 loaded instance", squeezed)
        self.assertIn("scan_density", squeezed)

    def test_no_bound_is_a_guess(self):
        text = nav_tools.cook_focus_text(
            "G4", "skel", "SK_Fish", [10, 10, 0], None,
            [10, 15, 3], "iso", 60.0, None, 1, 0, self._fly([10, 15, 3]),
            "focus_on_asset -> G4")
        self.assertIn("no bound", text)


class TestFragmentDetect(unittest.TestCase):
    def _meta(self, bound):
        from mcp_server import meta_tools
        data = {"name": "statue", "match_instances": 24, "asset_count": 1,
                "assets": [{"asset": "statue", "asset_path": "/Game/R/g.g",
                            "class": "StaticMesh", "count": 24,
                            "lod_count": 3, "bound": bound, "materials": ["M"]}],
                "levels": [], "tags": []}
        return meta_tools.cook_meta_text(data, "M1", "actor_meta('statue') -> M1")

    def test_meta_flags_tiny_bound(self):
        text = self._meta([0.11, 0.40, 0.11])
        squeezed = " ".join(text.split())
        self.assertIn("fragment?", squeezed)
        self.assertIn("shard", squeezed)

    def test_meta_clean_for_normal_bound(self):
        text = self._meta([6.67, 5.22, 8.57])
        self.assertNotIn("fragment?", text)


# --------------------------------------------------------------- locate / search

class TestLocateSearch(unittest.TestCase):
    def _store(self):
        hong = _group("SM_Maple01", "StaticMesh", (3.0, 3.0, 6.0), [(100.0, 50.0)])
        grass1 = _group("SM_Grass", "Foliage", (0.3, 0.3, 0.4),
                        [(float(i), 0.0) for i in range(8)])
        org1 = organize(_snapshot([hong, grass1], bbox=(-10, -10, 200, 200)))
        grass2 = _group("SM_Grass", "Foliage", (0.3, 0.3, 0.4),
                        [(float(i), 40.0) for i in range(8)])
        org2 = organize(_snapshot([grass2], bbox=(-10, 30, 20, 60)))
        store = OrderedDict()
        store["R1"] = {"org": org1}
        store["R2"] = {"org": org2}
        return store

    def test_search_core_finds_by_glob(self):
        hits, searched = locate_tools.search_core(self._store(), ["*maple*"])
        self.assertEqual(set(searched), {"R1", "R2"})
        hong = [h for h in hits if "maple" in h["name"]]
        self.assertEqual(len(hong), 1)
        self.assertEqual(hong[0]["region"], "R1")
        self.assertEqual(hong[0]["at"], (100.0, 50.0, 0.0))

    def test_search_core_near_sorts_and_annotates(self):
        hits, _ = locate_tools.search_core(self._store(), ["*grass*"], near=[0.0, 0.0])
        self.assertTrue(hits)
        self.assertIn("dist", hits[0])
        self.assertIn("dir", hits[0])
        self.assertEqual(hits[0]["region"], "R1")   # R1 grass (y=0) beats R2 (y=40)

    def test_search_core_miss(self):
        hits, searched = locate_tools.search_core(self._store(), ["*nonesuch_zzz*"])
        self.assertEqual(hits, [])
        self.assertEqual(len(searched), 2)

    def test_translate_query_alias_and_ascii(self):
        self.assertIn("*maple*", locate_tools.translate_query("红枫"))
        self.assertIn("*maple*", locate_tools.translate_query("这片区域有红枫吗"))
        self.assertIn("*pagoda*", locate_tools.translate_query("pagoda"))
        ta = locate_tools.translate_query("宝塔")
        self.assertTrue(any(p in ("*ta*", "*pagoda*", "*baota*") for p in ta))
        # a bare partial id needs no table entry
        self.assertIn("*escarp_slope*", locate_tools.translate_query("escarp_slope"))

    def test_cook_locate_text(self):
        store = self._store()
        hits, searched = locate_tools.search_core(store, ["*maple*"])
        text = locate_tools.cook_locate_text(hits, searched, "L1",
                                             "lookup('红枫') -> L1", ["*maple*"],
                                             note="红枫 -> ['*maple*']")
        squeezed = " ".join(text.split())
        self.assertIn("locate(id=L1", squeezed)
        self.assertIn("in_region R1", squeezed)
        self.assertIn("fly_to(", squeezed)          # top-hit nudge
        self.assertIn("searched 2 cached region(s)", squeezed)

    def test_cook_locate_empty(self):
        text = locate_tools.cook_locate_text([], ["R2", "R1"], "L2", "o", ["*zzz*"])
        self.assertIn("no cached region matches", text)


# ------------------------------------------- Phase A: LOS ring + deixis (select)

class TestRingCandidates(unittest.TestCase):
    def test_first_candidate_is_frame_camera(self):
        # unblocked probe must reproduce the classic framing bit-for-bit
        for view in ("iso", "front", "side", "top"):
            cands = nav_tools.ring_candidates([10, 20, 3], [2, 2, 2], 60.0, view, 1.3)
            classic = nav_tools.frame_camera([10, 20, 3], [2, 2, 2], 60.0, view, 1.3)
            self.assertEqual([round(v, 6) for v in cands[0][0]],
                             [round(v, 6) for v in classic], view)

    def test_ring_size_and_preference_order(self):
        cands = nav_tools.ring_candidates([0, 0, 0], [2, 2, 2], view="iso")
        self.assertEqual(len(cands), 12)             # 8 main + 4 alternate height
        self.assertEqual(cands[0][1]["az_off"], 0.0)  # requested view first
        tops = nav_tools.ring_candidates([0, 0, 0], [2, 2, 2], view="top")
        self.assertEqual(len(tops), 5)               # overhead + 4 tilted

    def test_generic_bound_when_instance_has_none(self):
        cands = nav_tools.ring_candidates([0, 0, 0], None, view="front")
        self.assertEqual(len(cands), 12)
        self.assertGreater(cands[0][1]["d"], 1.0)


class TestPickCandidate(unittest.TestCase):
    def _cands(self):
        return nav_tools.ring_candidates([0.0, 0.0, 0.0], [2, 2, 2], view="iso")

    def _results(self, cands, blocked_idx, clear_dist=0.5):
        import math
        out = []
        for i, (pos, _) in enumerate(cands):
            seg = round(math.dist(pos, [0.0, 0.0, 0.0]), 2)
            if i in blocked_idx:
                out.append({"i": i, "dist": seg, "clear": False,
                            "clear_dist": clear_dist, "blocker": "SM_Wall"})
            else:
                out.append({"i": i, "dist": seg, "clear": True, "clear_dist": seg})
        return out

    def test_all_clear_keeps_classic_framing(self):
        cands = self._cands()
        cam, info = nav_tools.pick_candidate(
            self._results(cands, set()), cands, [0, 0, 0], 1.0)
        self.assertEqual(cam, list(cands[0][0]))
        self.assertTrue(info["clear"])
        self.assertFalse(info["deviated"])

    def test_blocked_primary_deviates_with_evidence(self):
        cands = self._cands()
        cam, info = nav_tools.pick_candidate(
            self._results(cands, {0}), cands, [0, 0, 0], 1.0)
        self.assertEqual(cam, list(cands[1][0]))     # next-preferred clear dir
        self.assertTrue(info["clear"])
        self.assertTrue(info["deviated"])
        self.assertEqual(info["blocker0"], "SM_Wall")

    def test_all_blocked_pulls_the_camera_in(self):
        import math
        cands = self._cands()
        res = self._results(cands, set(range(len(cands))), clear_dist=2.0)
        cam, info = nav_tools.pick_candidate(res, cands, [0, 0, 0], 1.0)
        self.assertIsNotNone(cam)
        self.assertTrue(info["pulled"])
        # camera sits on the candidate segment, PULL_MARGIN short of the wall
        self.assertAlmostEqual(math.dist(cam, [0.0, 0.0, 0.0]), 1.7, places=2)
        self.assertEqual(info["blocker"], "SM_Wall")

    def test_enclosed_target_returns_none_with_evidence(self):
        cands = self._cands()
        res = self._results(cands, set(range(len(cands))), clear_dist=0.4)
        cam, info = nav_tools.pick_candidate(res, cands, [0, 0, 0], 1.0)
        self.assertIsNone(cam)
        self.assertFalse(info["pulled"])
        self.assertEqual(info["blocker0"], "SM_Wall")
        self.assertAlmostEqual(info["max_clear"], 0.4)


class TestFocusCookPhaseA(unittest.TestCase):
    def _fly(self, cam):
        return {"status": "ok", "camera": {"pos": cam}}

    def _text(self, probe=None, sel=None, degrade=""):
        return nav_tools.cook_focus_text(
            "G9", "chest", "SM_TreasureChest_B_01",
            [10.0, 0.0, 0.5], [0.57, 1.07, 0.77],
            [12.0, 2.0, 1.5], "iso", 60.0, "/Game/P/SM_TreasureChest_B_01",
            2, 0, self._fly([12, 2, 1.5]), "focus -> G9",
            sel=sel, probe=probe, degrade=degrade)

    def test_probe_clear_line(self):
        t = self._text(probe={"clear": True, "pulled": False, "tried": 12,
                              "picked": 0, "az_off": 0.0, "deviated": False,
                              "blocker0": None})
        self.assertIn("view_probe", t)
        self.assertIn("12 dirs checked", t)

    def test_probe_deviation_names_the_blocker(self):
        t = self._text(probe={"clear": True, "pulled": False, "tried": 12,
                              "picked": 3, "az_off": 90.0, "deviated": True,
                              "blocker0": "wall_archway_3x6"})
        squeezed = " ".join(t.split())
        self.assertIn("az +90", squeezed)
        self.assertIn("wall_archway_3x6", squeezed)

    def test_probe_pull_in_says_how_close(self):
        t = self._text(probe={"clear": False, "pulled": True, "tried": 12,
                              "picked": 0, "az_off": 0.0, "pull_dist": 4.2,
                              "blocker": "cliff03", "deviated": False,
                              "blocker0": "cliff03"})
        squeezed = " ".join(t.split())
        self.assertIn("pulled in to 4.2m", squeezed)
        self.assertIn("cliff03", squeezed)

    def test_probe_enclosed_warns_not_silently(self):
        t = self._text(probe={"clear": False, "pulled": False, "tried": 12,
                              "blocker0": "cave_wall", "max_clear": 0.4})
        squeezed = " ".join(t.split())
        self.assertIn("WARNING", squeezed)
        self.assertIn("cave_wall", squeezed)
        self.assertIn("query_view", squeezed)

    def test_selected_line_and_ism_note(self):
        t = self._text(sel={"actor": "BP_TreasureChest_B_C_1"})
        self.assertIn("selected", t)
        self.assertIn("BP_TreasureChest_B_C_1", t)
        t2 = self._text(sel={"actor": "InstancedFoliageActor_0",
                             "ism_instances": 42})
        self.assertIn("42 instances", t2)

    def test_degrade_note_names_the_fix(self):
        t = self._text(degrade="deixis ops (select/los_ring) unavailable - "
                               "rebuild the C++ plugin")
        self.assertIn("deixis ops", t)
        self.assertIn("rebuild", t)


class TestSelectCook(unittest.TestCase):
    def _rec(self, **kw):
        rec = {"actor": "BP_TreasureChest_B_C_1", "label": "TreasureChest_B",
               "asset": "BP_TreasureChest_B",
               "asset_path": "/Game/Blueprints/BP_TreasureChest_B",
               "class": "Blueprint", "level": "Demonstration",
               "at": [-5.93, -9.93, -3.11], "bound": [0.57, 1.07, 0.77]}
        rec.update(kw)
        return rec

    def _data(self, mode="applied", actors=None, not_found=None):
        d = {"mode": mode, "actors": actors or [],
             "selection_total": len(actors or [])}
        if not_found:
            d["not_found"] = not_found
        return d

    def test_applied_lists_actor_and_library_key(self):
        text = nav_tools.cook_select_text(
            "S1", self._data(actors=[self._rec()]), "select_actors -> S1")
        squeezed = " ".join(text.split())
        self.assertIn("select(id=S1", squeezed)
        self.assertIn("BP_TreasureChest_B_C_1", squeezed)
        self.assertIn("asset_path /Game/Blueprints/BP_TreasureChest_B", squeezed)
        self.assertIn("outline", squeezed)
        self.assertIn("NeuroBrowser", squeezed)      # library-key relay note

    def test_not_found_signposts_the_name_check(self):
        text = nav_tools.cook_select_text(
            "S2", self._data(actors=[], not_found=["nonesuch"]), "o")
        squeezed = " ".join(text.split())
        self.assertIn("not found", squeezed)
        self.assertIn("find_by_class", squeezed)

    def test_current_empty_asks_the_user(self):
        text = nav_tools.cook_select_text("S3", self._data(mode="current"), "o")
        self.assertIn("nothing is selected", text)

    def test_ism_note_says_whole_clump(self):
        rec = self._rec(actor="InstancedFoliageActor_0", ism_instances=42)
        text = nav_tools.cook_select_text("S4", self._data(actors=[rec]), "o")
        self.assertIn("42 instances", text)


class TestDebugLogRotation(unittest.TestCase):
    """Rotation keeps history: log.jsonl over the size threshold moves to a
    timestamped archive (never a silent overwrite), and archives are pruned
    oldest-first against the total budget - the offline stats report reads
    every surviving generation."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        os.environ.pop("NEUROMAP_DEBUG", None)
        debuglog.configure(self.dir)
        (self.dir / "debug_on").write_text("on", encoding="utf-8")
        self._rotate_bytes = debuglog._ROTATE_BYTES
        self._budget = debuglog._ARCHIVE_BUDGET_BYTES
        self._seq = debuglog._seq

    def tearDown(self):
        debuglog._ROTATE_BYTES = self._rotate_bytes
        debuglog._ARCHIVE_BUDGET_BYTES = self._budget
        debuglog._seq = self._seq
        self.tmp.cleanup()
        os.environ.pop("NEUROMAP_DEBUG", None)

    def _log(self):
        return self.dir / "debuglog" / "log.jsonl"

    def _archives(self):
        return sorted(f for f in self._log().parent.glob("log*.jsonl")
                      if f.name != "log.jsonl")

    def test_rotation_archives_with_timestamp(self):
        p = self._log()
        p.parent.mkdir(parents=True)
        old = '{"ts": "old", "kind": "note"}\n' * 8
        p.write_text(old, encoding="utf-8")
        debuglog._ROTATE_BYTES = 64          # force rotation on the next event
        debuglog._seq = 0                    # next event hits the %50==1 check
        debuglog.log_event("tool_call", tool="x", summary="y")
        arcs = self._archives()
        self.assertEqual(len(arcs), 1)
        self.assertRegex(arcs[0].name, r"^log-\d{8}-\d{6}\.jsonl$")
        self.assertEqual(arcs[0].read_text(encoding="utf-8"), old)
        rows = [json.loads(l) for l in
                p.read_text(encoding="utf-8").splitlines() if l.strip()]
        self.assertEqual(len(rows), 1)       # fresh log holds only the new event
        self.assertEqual(rows[0]["tool"], "x")

    def test_double_rotation_never_overwrites(self):
        p = self._log()
        p.parent.mkdir(parents=True)
        for content in ("first\n", "second\n"):
            p.write_text(content, encoding="utf-8")
            debuglog._rotate(p)
        arcs = self._archives()
        self.assertEqual(len(arcs), 2)       # same-second clash gets a suffix
        self.assertEqual(sorted(a.read_text(encoding="utf-8") for a in arcs),
                         ["first\n", "second\n"])

    def test_prune_drops_oldest_beyond_budget(self):
        p = self._log()
        p.parent.mkdir(parents=True)
        for i, name in enumerate(["log-20260101-000001.jsonl",
                                  "log-20260101-000002.jsonl",
                                  "log.1.jsonl"]):        # legacy name counts too
            f = p.parent / name
            f.write_text("x" * 40, encoding="utf-8")
            os.utime(f, (1000 + i, 1000 + i))
        debuglog._ARCHIVE_BUDGET_BYTES = 100
        p.write_text("y" * 40, encoding="utf-8")
        debuglog._rotate(p)                  # new archive (mtime = now) -> 160 > 100
        arcs = self._archives()
        self.assertEqual(len(arcs), 2)       # two oldest pruned
        names = {a.name for a in arcs}
        self.assertNotIn("log-20260101-000001.jsonl", names)
        self.assertNotIn("log-20260101-000002.jsonl", names)
        self.assertIn("log.1.jsonl", names)  # third-oldest survives the budget


class TestPickCandidateScored(unittest.TestCase):
    """los_ring v1.1 fractional scoring: highest clear_frac wins, ranked
    alternates ride along for the mask-verify retry loop."""

    def _cands(self):
        return nav_tools.ring_candidates([0.0, 0.0, 0.0], [2, 2, 2], view="iso")

    def _frac_results(self, cands, fracs):
        import math
        out = []
        for i, (pos, _) in enumerate(cands):
            seg = round(math.dist(pos, [0.0, 0.0, 0.0]), 2)
            f = fracs.get(i, 0.0)
            row = {"i": i, "dist": seg, "clear": f >= 1.0,
                   "clear_frac": f, "rays": 9,
                   "clear_dist": seg if f >= 1.0 else 0.5}
            if f < 1.0:
                row["blocker"] = "SM_Wall"
            out.append(row)
        return out

    def test_full_view_beats_slit_view_of_requested_angle(self):
        cands = self._cands()
        # requested angle sees 4/9 sight-lines; az+45 sees all 9
        res = self._frac_results(cands, {0: 0.44, 1: 1.0, 2: 0.22})
        cam, info = nav_tools.pick_candidate(res, cands, [0, 0, 0], 1.0)
        self.assertEqual(cam, list(cands[1][0]))
        self.assertTrue(info["clear"])
        self.assertTrue(info["deviated"])
        self.assertAlmostEqual(info["frac0"], 0.44)
        self.assertEqual(info["rays"], 9)
        alt_is = [a["i"] for a in info["alternates"]]
        self.assertEqual(alt_is[0], 0)              # next-best frac ranked first
        self.assertIn(2, alt_is)

    def test_best_partial_view_when_nothing_fully_clear(self):
        cands = self._cands()
        res = self._frac_results(cands, {0: 0.33, 3: 0.67})
        cam, info = nav_tools.pick_candidate(res, cands, [0, 0, 0], 1.0)
        self.assertEqual(cam, list(cands[3][0]))
        self.assertFalse(info["clear"])
        self.assertFalse(info["pulled"])
        self.assertIn("picked", info)
        self.assertAlmostEqual(info["clear_frac"], 0.67)
        self.assertEqual(info["blocker"], "SM_Wall")

    def test_alternates_capped(self):
        cands = self._cands()
        res = self._frac_results(cands, {i: 1.0 for i in range(len(cands))})
        _cam, info = nav_tools.pick_candidate(res, cands, [0, 0, 0], 1.0)
        self.assertEqual(len(info["alternates"]), nav_tools.VERIFY_ALTS)

    def test_legacy_binary_results_keep_old_behavior(self):
        # no clear_frac at all -> reduces to "first fully-clear wins"
        import math
        cands = self._cands()
        res = []
        for i, (pos, _) in enumerate(cands):
            seg = round(math.dist(pos, [0.0, 0.0, 0.0]), 2)
            if i == 0:
                res.append({"i": i, "dist": seg, "clear": False,
                            "clear_dist": 0.5, "blocker": "SM_Wall"})
            else:
                res.append({"i": i, "dist": seg, "clear": True,
                            "clear_dist": seg})
        cam, info = nav_tools.pick_candidate(res, cands, [0, 0, 0], 1.0)
        self.assertEqual(cam, list(cands[1][0]))
        self.assertTrue(info["clear"])
        self.assertEqual(info["blocker0"], "SM_Wall")


class TestMaskTargetShare(unittest.TestCase):
    HM = {"hitmask": {"px_total": 100000, "actors": [
        {"actor": "SM_Skeleton_Pose_02_31", "asset": "SM_Skeleton_Pose_02",
         "px": 5000, "box": [10, 10, 60, 60], "color": "#804040"},
        {"actor": "SM_Wall_9", "asset": "SM_Wall", "px": 60000,
         "box": [0, 0, 99, 99], "color": "#404080"},
    ]}}

    def test_actor_name_wins(self):
        share, ok = nav_tools.mask_target_share(
            self.HM, "SM_Skeleton_Pose_02_31", "SM_Wall")
        self.assertTrue(ok)
        self.assertAlmostEqual(share, 0.05)

    def test_asset_fallback_takes_largest_row(self):
        share, ok = nav_tools.mask_target_share(self.HM, None, "sm_wall")
        self.assertTrue(ok)
        self.assertAlmostEqual(share, 0.6)

    def test_absent_target_is_zero_not_unknown(self):
        share, ok = nav_tools.mask_target_share(self.HM, "SM_Chest_1", "SM_Chest")
        self.assertTrue(ok)
        self.assertEqual(share, 0.0)

    def test_no_mask_reports_unavailable(self):
        share, ok = nav_tools.mask_target_share({}, "X", "X")
        self.assertFalse(ok)
        self.assertIsNone(share)


class TestFocusCookVerify(unittest.TestCase):
    def _text(self, probe=None, verify=None, probe_skipped=""):
        return nav_tools.cook_focus_text(
            "G9", "skel", "SM_Skeleton_Pose_02",
            [10.0, 0.0, 2.0], [1.0, 0.9, 1.4],
            [12.0, 2.0, 3.0], "iso", 60.0, None,
            2, 0, {"status": "ok", "camera": {"pos": [12, 2, 3]}},
            "focus -> G9", probe=probe, verify=verify,
            probe_skipped=probe_skipped)

    def test_visibility_pass_line(self):
        t = self._text(verify={"poses": [{"pos": [12, 2, 3], "share": 0.142}],
                               "share": 0.142, "picked": 0, "min": 0.02,
                               "passed": True})
        squeezed = " ".join(t.split())
        self.assertIn("visibility", squeezed)
        self.assertIn("14.2% of frame", squeezed)
        self.assertIn("mask-measured", squeezed)
        self.assertNotIn("WARNING: target largely hidden", squeezed)

    def test_visibility_fail_warns_with_escape_hatches(self):
        t = self._text(verify={"poses": [{"pos": [1, 1, 1], "share": 0.002},
                                         {"pos": [2, 2, 2], "share": 0.001}],
                               "share": 0.002, "picked": 0, "min": 0.02,
                               "passed": False})
        squeezed = " ".join(t.split())
        self.assertIn("LOW", squeezed)
        self.assertIn("settled on pose 1/2", squeezed)
        self.assertIn("WARNING: target largely hidden", squeezed)
        self.assertIn("xray=true", squeezed)
        self.assertIn("occlusion='allow'", squeezed)

    def test_visibility_unavailable_is_said(self):
        t = self._text(verify={"unavailable": "no hit-proxy mask in the capture "
                                              "(editor predates capture v1.3?)"})
        self.assertIn("visibility not verified", t)
        self.assertIn("predates", t)

    def test_partial_view_line_not_the_enclosed_warning(self):
        t = self._text(probe={"clear": False, "pulled": False, "picked": 3,
                              "az_off": 90.0, "clear_frac": 0.67, "rays": 9,
                              "tried": 12, "blocker": "wall_archway_3x6",
                              "deviated": True})
        squeezed = " ".join(t.split())
        self.assertIn("best partial view", squeezed)
        self.assertIn("6/9 sight-lines clear", squeezed)
        self.assertIn("wall_archway_3x6", squeezed)
        self.assertNotIn("WARNING: all 12 probe directions blocked", squeezed)

    def test_deviation_reports_requested_angle_fraction(self):
        t = self._text(probe={"clear": True, "pulled": False, "picked": 1,
                              "az_off": 45.0, "clear_frac": 1.0, "rays": 9,
                              "frac0": 0.44, "tried": 12,
                              "blocker0": "wall_archway_3x6", "deviated": True})
        squeezed = " ".join(t.split())
        self.assertIn("4/9 sight-lines clear", squeezed)
        self.assertIn("picked a fully clear direction", squeezed)

    def test_occlusion_allow_note(self):
        t = self._text(probe_skipped="occlusion='allow' - framed geometrically, "
                                     "no LOS probe, no visibility verification")
        self.assertIn("occlusion='allow'", t)


class TestFlyCookWarn(unittest.TestCase):
    def test_warn_line_rides_the_fly_cook(self):
        t = nav_tools.cook_fly_text(
            {"status": "ok", "camera": {"pos": [15.0, 1.35, 4.5],
                                        "yaw": 180.0, "pitch": 23.6}},
            "F9", "fly -> F9",
            warn="selected SM_Skeleton_Pose_02: only 0/9 sight-lines clear "
                 "from this pose (blocker: wall_archway_3x6) - the shot may "
                 "show the blocker; focus_on_asset('SM_Skeleton_Pose_02_31') "
                 "re-frames it")
        squeezed = " ".join(t.split())
        self.assertIn("heads-up", squeezed)
        self.assertIn("0/9 sight-lines", squeezed)
        self.assertIn("wall_archway_3x6", squeezed)

    def test_no_warn_no_line(self):
        t = nav_tools.cook_fly_text(
            {"status": "ok", "camera": {"pos": [0, 0, 0], "yaw": 0, "pitch": 0}},
            "F9", "fly -> F9")
        self.assertNotIn("heads-up", t)


# ------------------------------------------------- R12-07 改动 1: 解析网格换算
# 真值全部来自评测题库自己写的坐标（R12-06 报告的 7 处交叉验证表），单位米。

class TestAnalyticGrid(unittest.TestCase):
    # (x, y, 题库真值 tile)
    BANK_TRUTH = [
        (-1393.12, 905.80, (3, 2)),    # C01 中型码头
        (-1899.25, 686.04, (2, 0)),    # C01 没有船的码头
        (-1361.39, 478.33, (1, 2)),    # C01「属于另外一个 sublevel」的那个
        (-1890.87, 1200.50, (4, 0)),   # D01 道观
        (-1866.14, 717.66, (2, 0)),    # D01 最近的城门
        (-977.93, 1176.82, (4, 4)),    # D02 真值城楼
        (-835.67, 1034.00, (4, 4)),    # G02 真值参考相机位
    ]

    def setUp(self):
        nav_tools.reset_grid_note()

    def test_seven_bank_truths_round_trip(self):
        for x, y, want in self.BANK_TRUTH:
            with self.subTest(at=(x, y)):
                self.assertEqual(nav_tools.tile_ij(x, y), want)
                self.assertEqual(nav_tools.tile_name_at(x, y),
                                 f"Heightmap_x2_y2_{want[0]}_{want[1]}")
                # 反向：真值 tile 的范围必须真的把这个点框进去
                ext = nav_tools.tile_extent(*want)
                self.assertTrue(ext["x0"] <= x < ext["x1"], ext)
                self.assertTrue(ext["y0"] <= y < ext["y1"], ext)

    def test_every_cell_is_252m_and_the_grid_tiles_the_square(self):
        seen = set()
        for i in range(nav_tools.GRID_N):
            for j in range(nav_tools.GRID_N):
                e = nav_tools.tile_extent(i, j)
                self.assertAlmostEqual(e["x1"] - e["x0"], 252.0)
                self.assertAlmostEqual(e["y1"] - e["y0"], 252.0)
                # 每格的中心必须换算回它自己
                self.assertEqual(
                    nav_tools.tile_ij((e["x0"] + e["x1"]) / 2,
                                      (e["y0"] + e["y1"]) / 2), (i, j))
                seen.add((i, j))
        self.assertEqual(len(seen), 64)
        self.assertEqual(nav_tools.tile_extent(0, 0)["x0"], -2016.0)
        self.assertEqual(nav_tools.tile_extent(7, 7)["x1"], 0.0)

    def test_outside_the_square_is_out_not_a_guess(self):
        self.assertIsNone(nav_tools.tile_ij(10.0, 500.0))      # x > 0
        self.assertIsNone(nav_tools.tile_ij(-500.0, -1.0))     # y < 0
        self.assertIsNone(nav_tools.tile_ij(-3000.0, 500.0))   # x 太小
        self.assertEqual(nav_tools.tile_tag([10.0, 500.0, 0.0]), "out")

    def test_unverified_world_says_nothing(self):
        self.assertIsNone(nav_tools.tile_ij(-1393.12, 905.80, "Heightmap_x1_y3"))
        self.assertEqual(nav_tools.tile_tag([-1393.12, 905.80, 0.0],
                                            "Heightmap_x1_y3"), "")
        self.assertEqual(nav_tools.grid_note(tagged=5, world="Heightmap_x1_y3"), [])

    def test_note_only_rides_a_body_that_tagged_something(self):
        self.assertEqual(nav_tools.grid_note(tagged=0), [])
        full = nav_tools.grid_note(tagged=3)
        self.assertTrue(any("252" in ln for ln in full))
        self.assertTrue(any("bbox" in ln for ln in full))
        brief = nav_tools.grid_note(tagged=3)          # 第二次退化成一行
        self.assertEqual(len(brief), 1)
        for _ in range(5):
            nav_tools.grid_note(tagged=3)
        self.assertEqual(nav_tools.grid_note(tagged=3), [])   # 预算用尽后闭嘴

    def test_fly_cook_tags_the_camera_tile(self):
        nav_tools.reset_grid_note()
        t = nav_tools.cook_fly_text(
            {"status": "ok", "camera": {"pos": [-835.67, 1034.0, 60.0],
                                        "yaw": 0, "pitch": 0}},
            "F1", "fly -> F1")
        self.assertIn("{tile: 4_4}", t)

    def test_select_cook_tags_position_but_keeps_level(self):
        nav_tools.reset_grid_note()
        t = nav_tools.cook_select_text(
            "S1", {"mode": "current", "actors": [
                {"actor": "citygate_6", "asset": "pref_citygate",
                 "at": [-1866.14, 717.66, 5.0],
                 "level": "Heightmap_x2_y2_2_0"}]},
            "get_selection() -> S1")
        self.assertIn("tile:2_0", t)
        self.assertIn("level:Heightmap_x2_y2_2_0", t)


# --------------------------------------- R12-07 改动 3: find_anomalies 就地路由

class TestAnomalyRoute(unittest.TestCase):
    def setUp(self):
        nav_tools.reset_anomaly_hint()

    def test_cold_session_stays_quiet(self):
        self.assertEqual(nav_tools.anomaly_hint("semantic"), [])

    def test_intent_in_the_callers_own_words_opens_it(self):
        nav_tools.note_anomaly_intent("桥 阶梯 楼梯 台阶 浮空")   # E01 第 25 发原文
        lines = nav_tools.anomaly_hint("semantic")
        self.assertTrue(lines)
        self.assertIn("find_anomalies()", " ".join(lines))
        self.assertIn("copy this line", " ".join(lines))

    def test_english_intent_matches_the_instructions_wording(self):
        nav_tools.note_anomaly_intent("is anything floating or out of place")
        self.assertTrue(nav_tools.anomaly_hint())

    def test_heightmap_names_are_not_anomaly_intent(self):
        nav_tools.note_anomaly_intent("Heightmap_x2_y2_2_0 标准关卡 建筑")
        self.assertEqual(nav_tools.anomaly_hint("semantic"), [])

    def test_eyeballing_alone_no_longer_opens_it(self):
        """R12-08 收紧：B 行为档已删。

        回测（R12-06+R12-07 全 39 个 case-run）：focus>=3 触发 14 次、误发 13 次，
        而唯一一次「命中」的那一跑 find_anomalies 根本不在模型的工具集里。
        这里走的就是生产路径：focus_on_asset 每发只喂 note_anomaly_intent(资产名)，
        名字里没有异常词就**一发都不该开**，打多少发都一样。"""
        for _ in range(30):
            nav_tools.note_anomaly_intent("SM_Rock_01a")     # 普通资产名
        self.assertEqual(nav_tools.anomaly_hint("focus"), [])

    def test_focus_host_still_feeds_the_intent_tier(self):
        """删掉 B 档不等于 focus_on_asset 不再是宿主：模型偶尔把「浮空」直接
        写进资产名，那仍然是 A 档意图，仍然要出路由。"""
        nav_tools.note_anomaly_intent("浮空的那个箱子")
        lines = nav_tools.anomaly_hint("focus")
        self.assertTrue(lines)
        self.assertIn("ONE OBJECT AT A TIME", " ".join(lines))

    def test_budget_degrades_then_shuts_up(self):
        nav_tools.note_anomaly_intent("悬空")
        self.assertEqual(len(nav_tools.anomaly_hint()), 2)     # 完整
        self.assertEqual(len(nav_tools.anomaly_hint()), 1)     # 简写
        nav_tools.anomaly_hint()
        self.assertEqual(nav_tools.anomaly_hint(), [])         # 预算用尽


class TestLoadBudget(unittest.TestCase):
    """R12-09 sublevel 加载预算：stream_tiles 过去只加载不卸载，八轮下来
    加载集从 24/64 涨到 34/64，R12-08 的 B 段每个工具往返慢 2.2~2.6 倍。
    用户给的硬事实是「同时开 6 个 sublevel 就会非常卡」。"""

    W = "Heightmap_x2_y2"

    def setUp(self):
        nav_tools.reset_streamed()

    def _t(self, i, j):
        return f"{self.W}_{i}_{j}"

    def test_evicts_the_furthest_and_keeps_the_working_set(self):
        loaded = [self._t(i, j) for i in range(5) for j in range(5)]   # 25 块
        doomed = nav_tools.plan_eviction(loaded, [self._t(2, 2)], 6)
        self.assertEqual(len(loaded) - len(doomed), 6)                 # 收敛到预算
        self.assertNotIn(self._t(2, 2), doomed)                        # 工作集保住
        self.assertIn(self._t(0, 0), doomed)                           # 最远的先走

    def test_budget_zero_is_the_off_switch(self):
        loaded = [self._t(0, j) for j in range(8)]
        self.assertEqual(nav_tools.plan_eviction(loaded, [self._t(0, 0)], 0), [])

    def test_radius_load_is_capped_before_peak_memory_spikes(self):
        self.assertEqual(nav_tools.cap_radius_load(64, 6), 6)
        self.assertEqual(nav_tools.cap_radius_load(3, 6), 3)
        self.assertEqual(nav_tools.cap_radius_load(64, 0), 64)
        self.assertEqual(nav_tools.cap_radius_load(1, 6), 1)

    def test_under_budget_evicts_nothing(self):
        loaded = [self._t(0, j) for j in range(4)]
        self.assertEqual(nav_tools.plan_eviction(loaded, [self._t(0, 0)], 6), [])

    def test_keep_is_never_evicted_even_when_it_exceeds_budget(self):
        """调用方明确点名要的东西不许被我们偷偷卸掉——宁可超预算，也要如实说超了。"""
        loaded = [self._t(2, j) for j in range(5)] + [self._t(7, 7)]
        keep = [self._t(2, j) for j in range(5)]
        doomed = nav_tools.plan_eviction(loaded, keep, 3)
        self.assertFalse(set(doomed) & set(keep))

    def test_eviction_is_deterministic(self):
        loaded = [self._t(i, j) for i in range(4) for j in range(4)]
        a = nav_tools.plan_eviction(loaded, [self._t(1, 1)], 5)
        b = nav_tools.plan_eviction(list(reversed(loaded)), [self._t(1, 1)], 5)
        self.assertEqual(a, b)

    def test_ledger_tracks_what_we_streamed(self):
        nav_tools.note_streamed([self._t(1, 1), self._t(1, 2)])
        nav_tools.note_streamed([self._t(1, 2), self._t(1, 3)])   # 幂等
        self.assertEqual(nav_tools.streamed_tiles(),
                         [self._t(1, 1), self._t(1, 2), self._t(1, 3)])
        nav_tools.forget_streamed([self._t(1, 1)])
        self.assertEqual(nav_tools.streamed_tiles(),
                         [self._t(1, 2), self._t(1, 3)])

    def test_report_names_every_tile_given_back(self):
        lines = " ".join(nav_tools.cook_budget_lines(
            8, 6, {"unloaded": [self._t(0, 0)], "skipped_dirty": [],
                   "skipped_foreign": [], "freed_mb": 512.0}, [self._t(0, 0)]))
        self.assertIn("UNLOADED 1", lines)
        self.assertIn(self._t(0, 0), lines)
        self.assertIn("still on disk", lines.replace("they are on disk", "still on disk"))

    def test_dirty_refusal_is_reported_not_swallowed(self):
        """实测：刚流入的 tile 也可能被判 dirty，C++ 拒卸。旧版在这里返回空列表，
        于是「预算 6」变成一句空话而调用方完全看不到原因。"""
        lines = nav_tools.cook_budget_lines(
            9, 6, {"unloaded": [], "skipped_dirty": [self._t(2, 0)],
                   "skipped_foreign": [], "freed_mb": 0}, [self._t(2, 0)])
        joined = " ".join(lines)
        self.assertTrue(lines)
        self.assertIn("engine's own landscape fixup", joined)
        self.assertNotIn("unsaved edits", joined)
        self.assertIn("STILL 9", joined)

    def test_current_level_refusal_is_distinct_from_dirty_packages(self):
        joined = " ".join(nav_tools.cook_budget_lines(
            7, 6, {"unloaded": [], "skipped_dirty": [],
                   "skipped_current_level": [self._t(2, 1)],
                   "skipped_foreign": [], "freed_mb": 0}, []))
        self.assertIn("CURRENT level", joined)
        self.assertIn("switch current level", joined)
        self.assertNotIn("marked dirty", joined)

    def test_foreign_levels_are_called_out(self):
        joined = " ".join(nav_tools.cook_budget_lines(
            7, 6, {"unloaded": [], "skipped_dirty": [],
                   "skipped_foreign": [self._t(3, 3)], "freed_mb": 0}, []))
        self.assertIn("YOU opened these", joined)

    def test_no_unload_capability_falls_back_to_self_report(self):
        """老 DLL 没有 unload_tiles：至少要如实自曝 + 给收窄建议（任务书那一支）。"""
        joined = " ".join(nav_tools.cook_budget_lines(30, 6, None, [self._t(0, 0)],
                                                     world=self.W))
        self.assertIn("over the ~6-tile comfort budget", joined)
        self.assertIn("Narrow the range", joined)

    def test_silent_when_within_budget(self):
        self.assertEqual(nav_tools.cook_budget_lines(4, 6, None, [], world=self.W), [])


if __name__ == "__main__":
    unittest.main()
