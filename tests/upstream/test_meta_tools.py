"""Meta tools (manifest §7 #25 #27): find_by_class + actor_meta.

Covers the pure cooks (wire dict -> GSDL text) against the mock UE responder's
synthetic asset catalog, the honesty marks (colour ~, biome/season #), the
"nothing loaded / nothing tagged" nudges, the registered tools end-to-end over a
bridge routed to the mock, and the vocab ranks for the new predicates."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from gsdl.precision import Rank
from gsdl.vocab import inherent_rank
from mcp_server import meta_tools
from tools.mock_ue_responder import answer


def _req(query):
    return {"schema_version": 1, "request_id": "t", "region_id": "N1", "query": query}


def _find(query):
    return answer(_req({"op": "find", **query}), {}, Path("."))


def _meta(query):
    return answer(_req({"op": "actor_meta", **query}), {}, Path("."))


# ------------------------------------------------------------------ find cooks

class TestFindCook(unittest.TestCase):
    def test_hits_sorted_nearest_first(self):
        data = _find({"class": "staticmesh"})           # 3 StaticMesh in the mock world
        self.assertEqual(data["status"], "ok")
        text = meta_tools.cook_find_text(data, "N1", "find_by_class('staticmesh') -> N1")
        squeezed = " ".join(text.split())
        self.assertIn("find(id=N1", squeezed)
        self.assertIn("found_at", squeezed)
        # SM_MockBox (dist 6) must precede bell_tower01 (dist ~212)
        self.assertLess(squeezed.index("SM_MockBox"), squeezed.index("bell_tower01"))

    def test_radius_filters(self):
        data = _find({"class": "staticmesh", "radius": 300.0})
        self.assertEqual(data["total_matched"], 2)      # box + pagoda@212; small pagoda@417 out
        text = meta_tools.cook_find_text(data, "N1", "o")
        self.assertIn("SM_MockBox", text)
        self.assertNotIn("pagoda_small", text)
        self.assertIn("radius:300.0m", " ".join(text.split()))

    def test_single_hit_flyto_hint(self):
        data = _find({"class": "pagoda"})               # only pagoda_small matches by name
        text = meta_tools.cook_find_text(data, "N1", "o")
        self.assertEqual(data["total_matched"], 1)
        self.assertIn("fly_to(", text)
        self.assertIn("pagoda_small", text)

    def test_no_match_nudges_to_scan(self):
        data = _find({"class": "no_such_asset", "radius": 50.0})
        text = meta_tools.cook_find_text(data, "N1", "o")
        self.assertIn("0 match", text)
        self.assertIn("scan_density", text)
        self.assertNotIn("found_at", text)              # honest: nothing invented

    def test_no_match_points_to_search_subjects(self):
        # Round 16 weak-tester trap: pasting describe_region's snake_case display
        # name (ground_lamp) into find_by_class returns 0 because it globs the
        # ASSET name. The 0-match nudge must route to search_subjects with the
        # query stem wrapped as a glob, so the model isn't left at a dead end.
        data = _find({"class": "ground_lamp"})
        text = meta_tools.cook_find_text(data, "N1", "o")
        self.assertIn("0 match", text)
        self.assertIn("search_subjects('*ground_lamp*')", text)

    def test_no_match_positive_display_probe_shows_evidence(self):
        # Follow-up to the R16 signpost: when the 0-match display probe finds
        # the stem among cached DISPLAY names, the cook shows proof (counts +
        # regions + a sample) instead of the blind signpost, and must NOT send
        # the model to scan_density - content IS loaded, only the namespace is
        # wrong.
        data = _find({"class": "ground_lamp"})
        data["display_probe"] = {
            "stem": "ground_lamp", "subjects": 2, "instances": 48,
            "regions": ["R1", "R6"], "sample": "ground_lamp_lit01_scattered",
        }
        text = meta_tools.cook_find_text(data, "N1", "o")
        self.assertIn("DOES hit 2 subject(s) / 48 instance(s)", text)
        self.assertIn("R1,R6", text)
        self.assertIn("ground_lamp_lit01_scattered", text)
        self.assertIn("search_subjects('*ground_lamp*')", text)
        self.assertIn("ASSET name", text)
        self.assertNotIn("scan_density", text)

    def test_no_match_empty_display_probe_keeps_generic_hints(self):
        # A probe that found nothing (or was unavailable) must not change the
        # existing dead-end guidance: signpost + not-loaded fallback both stay.
        data = _find({"class": "ground_lamp"})
        data["display_probe"] = None
        text = meta_tools.cook_find_text(data, "N1", "o")
        self.assertIn("search_subjects('*ground_lamp*')", text)
        self.assertIn("scan_density", text)

    def test_no_match_strips_wildcards_in_search_subjects_hint(self):
        # A wildcard query must not double-wrap: '*ground_lamp*' should surface as
        # search_subjects('*ground_lamp*'), never '**ground_lamp**'.
        data = _find({"class": "*ground_lamp*"})        # absent from mock world -> 0 hits
        text = meta_tools.cook_find_text(data, "N1", "o")
        self.assertIn("search_subjects('*ground_lamp*')", text)
        self.assertNotIn("**ground_lamp**", text)

    def test_found_at_is_measured_no_mark(self):
        data = _find({"class": "staticmesh"})
        text = meta_tools.cook_find_text(data, "N1", "o")
        # found_at is measured -> value carries no ~ or # decoration
        for line in text.splitlines():
            if "found_at" in line:
                self.assertNotIn("~", line)
                self.assertNotIn("#", line)


# ------------------------------------------------------------ actor_meta cooks

class TestActorMetaCook(unittest.TestCase):
    def test_lod_color_level_tags(self):
        data = _meta({"name": "maple"})
        self.assertEqual(data["status"], "ok")
        text = meta_tools.cook_meta_text(data, "M1", "actor_meta('maple') -> M1")
        squeezed = " ".join(text.split())
        self.assertIn("asset(id=M1", squeezed)
        self.assertIn("lod_count 4", squeezed)
        self.assertIn("tree_maple04", squeezed)
        self.assertIn("in_level Panjin_x2_y3", squeezed)
        self.assertIn("streams_at:3000", squeezed)

    def test_asset_path_surfaced_as_nb_package_key(self):
        # The mock emits ObjectPath form '/Game/Meshes/tree_maple04.tree_maple04';
        # actor_meta must surface the PackageName the NB catalog keys on, so a weak
        # model can copy it straight into NB asset_detail (which wants the EXACT path).
        data = _meta({"name": "maple"})
        text = meta_tools.cook_meta_text(data, "M1", "o")
        squeezed = " ".join(text.split())
        self.assertIn("asset_path /Game/Meshes/tree_maple04", squeezed)
        # the duplicate '.Object' suffix is stripped - else NB asset_detail misses
        self.assertNotIn("tree_maple04.tree_maple04", squeezed)
        self.assertIn("NeuroBrowser library key", text)   # the handoff footnote
        # asset_path is a measured fact -> no rank decoration on its data line
        # (skip the trailing '# ...' footnote, which is a comment, not a value)
        for ln in text.splitlines():
            if " asset_path " in ln and not ln.strip().startswith("#"):
                self.assertNotIn("~", ln)
                self.assertNotIn("#", ln)

    def test_package_path_normalization_matches_nb_rule(self):
        f = meta_tools._package_path
        self.assertEqual(f("/Game/Res/SM_Foo.SM_Foo"), "/Game/Res/SM_Foo")
        self.assertEqual(f("/Game/Res/SM_Foo"), "/Game/Res/SM_Foo")  # bare passthrough
        self.assertEqual(f(""), "")                                   # empty is safe
        self.assertEqual(f("/Game/A.B/SM_Foo"), "/Game/A.B/SM_Foo")   # dot before slash untouched

    def test_color_estimated_mark(self):
        data = _meta({"name": "maple"})
        text = meta_tools.cook_meta_text(data, "M1", "o")
        color_lines = [ln for ln in text.splitlines() if " color " in ln]
        self.assertTrue(color_lines, "expected a color line")
        self.assertIn("~[0.6, 0.12, 0.1]", color_lines[0])   # estimated -> ~ prefix
        self.assertIn("param:BaseColor", color_lines[0])

    def test_biome_season_classified_mark(self):
        data = _meta({"name": "maple"})
        text = meta_tools.cook_meta_text(data, "M1", "o")
        squeezed = " ".join(text.split())
        self.assertIn("biome #forest", squeezed)             # classified -> # prefix
        self.assertIn("season #autumn", squeezed)
        self.assertIn("project tags", text)                  # the honesty footnote

    def test_no_color_and_no_tags_are_honest(self):
        data = _meta({"name": "bell_tower"})                    # pagoda: no color param, no tags
        text = meta_tools.cook_meta_text(data, "M1", "o")
        self.assertIn("lod_count 3", " ".join(text.split()))
        self.assertNotIn("param:", text)                     # no colour block emitted
        self.assertIn("no colour parameter", text)
        self.assertIn("no biome/season tags", text)

    def test_multi_asset_aggregate(self):
        data = _meta({"name": "*"})                          # both catalog assets
        self.assertEqual(data["asset_count"], 2)
        self.assertEqual(data["match_instances"], 44)        # 42 + 2
        text = meta_tools.cook_meta_text(data, "M1", "o")
        self.assertIn("assets:2", " ".join(text.split()))

    def test_empty_match_nudges(self):
        data = _meta({"name": "nonexistent"})
        text = meta_tools.cook_meta_text(data, "M1", "o")
        self.assertIn("no loaded asset matches", text)
        self.assertIn("scan_density", text)


# ------------------------------------------------------- tools over the bridge

class _RoutedBridgeTest(unittest.TestCase):
    """Routes the server's bridge to the mock responder so the registered
    find_by_class / actor_meta tools run their full request->cook path offline."""

    def setUp(self):
        import mcp_server.server as srv
        self.srv = srv
        self.tmp = tempfile.TemporaryDirectory()
        self.exchange = Path(self.tmp.name)
        self.T = srv.mcp._tool_manager._tools

        def _routed(query, region_id, timeout=None):
            return answer({"query": query, "request_id": region_id,
                           "region_id": region_id}, {}, self.exchange)

        self._routed = _routed
        srv._bridge.request = _routed          # instance attr shadows the method

    def tearDown(self):
        try:
            del self.srv._bridge.request        # fall back to the real method
        except AttributeError:
            pass
        self.tmp.cleanup()


class TestMetaToolsE2E(_RoutedBridgeTest):
    def test_find_by_class_tool(self):
        out = self.T["find_by_class"].fn("staticmesh", radius=300.0)
        self.assertIn("find(id=", out)
        self.assertIn("found_at", out)
        self.assertNotIn("ERROR", out)

    def test_actor_meta_tool(self):
        out = self.T["actor_meta"].fn("maple")
        self.assertIn("lod_count 4", " ".join(out.split()))
        self.assertIn("#forest", out)
        self.assertNotIn("ERROR", out)

    def test_find_empty_asset_class_errors(self):
        self.assertIn("ERROR", self.T["find_by_class"].fn("  "))

    def test_bridge_error_surfaces(self):
        self.srv._bridge.request = lambda q, rid, timeout=None: {"status": "error",
                                                                 "error": "boom"}
        self.assertIn("ERROR: boom", self.T["actor_meta"].fn("maple"))


# ------------------------------------------------------------ display budgets

class TestDisplayBudgets(unittest.TestCase):
    """Wire payloads stay complete; the cooked TEXT caps what the AI reads."""

    def test_by_asset_tally_capped_and_ranked(self):
        by_asset = {f"asset_{i:03d}": i + 1 for i in range(40)}   # counts 1..40
        data = {"status": "ok", "class": "*", "total_matched": 820, "returned": 0,
                "from_camera": True, "anchor": [0, 0],
                "by_asset": by_asset, "hits": []}
        text = meta_tools.cook_find_text(data, "N1", "o", tally_top=10)
        squeezed = " ".join(text.split())
        self.assertIn("asset_039:40", squeezed)    # biggest count leads
        self.assertIn("asset_030:31", squeezed)    # 10th by count still shown
        self.assertNotIn("asset_029", squeezed)    # 11th folded away
        self.assertIn("+30 assets", squeezed)
        self.assertIn("(465 instances)", squeezed)  # sum of folded counts 1..30
        self.assertIn("semantic_search", squeezed)  # the drill-down pointer

    def test_by_asset_default_cap_25(self):
        by_asset = {f"a{i:02d}": 1 for i in range(30)}
        data = {"status": "ok", "class": "*", "total_matched": 30, "returned": 0,
                "by_asset": by_asset, "hits": []}
        text = meta_tools.cook_find_text(data, "N1", "o")
        self.assertIn("+5 assets", " ".join(text.split()))

    def test_small_tally_not_truncated(self):
        data = _find({"class": "staticmesh"})
        text = meta_tools.cook_find_text(data, "N1", "o")
        self.assertNotIn("by_asset_more", text)

    def _mats10(self):
        return {"status": "ok", "op": "actor_meta", "name": "x",
                "match_instances": 1, "asset_count": 1, "levels": [], "tags": [],
                "assets": [{"asset": "sm_x", "asset_path": "/Game/sm_x.sm_x",
                            "class": "StaticMesh", "count": 1, "lod_count": 1,
                            "bound": [1, 1, 1],
                            "materials": [f"M_{i}" for i in range(10)]}]}

    def test_materials_capped_at_brief(self):
        # R12-02 economy grade: 6 -> MATERIALS_BRIEF slots, folded tail kept
        text = meta_tools.cook_meta_text(self._mats10(), "M1", "o")
        self.assertIn("M_2", text)
        self.assertNotIn("M_3", text)
        self.assertIn("+7 more", text)

    def test_verbose_restores_every_material_slot(self):
        text = meta_tools.cook_meta_text(self._mats10(), "M1", "o", verbose=True)
        self.assertIn("M_9", text)
        self.assertNotIn("more", text.split("materials", 1)[1].split("\n", 1)[0])

    def test_zero_colour_read_is_not_reported_as_black(self):
        # an all-zero material read means "no colour parameter", not a black
        # asset - it used to print `~[0.0, 0.0, 0.0] {hex:#000000}` per asset
        data = self._mats10()
        data["assets"][0]["color"] = {"rgb": [0.0, 0.0, 0.0], "hex": "#000000",
                                      "param": "cBaseColor"}
        text = meta_tools.cook_meta_text(data, "M1", "o")
        self.assertNotIn("#000000", text)
        self.assertIn("no colour parameter found", text)
        self.assertIn("#000000",
                      meta_tools.cook_meta_text(data, "M1", "o", verbose=True))

    def test_truncated_asset_list_says_so(self):
        data = self._mats10()
        data["asset_count"] = 19          # 19 matched, 1 returned by `limit`
        text = " ".join(meta_tools.cook_meta_text(data, "M1", "o").split())
        self.assertIn("showing 1 of 19 matched assets", text)
        self.assertIn("raise limit=", text)


# ---------------------------------------------------------------- vocab ranks

class TestMetaVocabRanks(unittest.TestCase):
    def test_ranks_are_honest(self):
        self.assertEqual(inherent_rank("found_at"), Rank.MEASURED)
        self.assertEqual(inherent_rank("lod_count"), Rank.MEASURED)
        self.assertEqual(inherent_rank("in_level"), Rank.MEASURED)
        self.assertEqual(inherent_rank("color"), Rank.ESTIMATED)
        self.assertEqual(inherent_rank("biome"), Rank.CLASSIFIED)
        self.assertEqual(inherent_rank("season"), Rank.CLASSIFIED)


class TestFindAnomalies(unittest.TestCase):
    """z-outlier ranking: the hanging skeleton 4m above its ground siblings."""

    def _skeletons(self):
        # 7 at ground z~0.5, one HANGING at z=4.77 (the odd one out)
        base = [{"name": "SM_Skel", "at": [float(i), 0.0, 0.5 + 0.02 * i],
                 "actor": f"SM_Skel_{i}"} for i in range(7)]
        base.append({"name": "SM_Skel", "at": [11.36, 0.05, 4.77],
                     "actor": "SM_Skel_26"})
        return base

    def test_median_baseline_ignores_the_outlier(self):
        baseline, mad, ranked = meta_tools.rank_anomalies(self._skeletons(), "z")
        self.assertLess(baseline, 1.0)                 # median stays at ground
        self.assertEqual(ranked[0]["actor"], "SM_Skel_26")  # hanging one ranks first
        self.assertGreater(ranked[0]["dev"], 3.5)

    def test_cook_names_the_hanging_one_with_next_step(self):
        baseline, mad, ranked = meta_tools.rank_anomalies(self._skeletons(), "z")
        text = meta_tools.cook_anomalies_text(
            "SM_Skel", "z", 8, baseline, mad, ranked, "N1",
            "find_anomalies('SM_Skel') -> N1", top_k=3, min_dev=0.0)
        squeezed = " ".join(text.split())
        self.assertIn("anomalies", squeezed)
        self.assertIn("SM_Skel_26", squeezed)
        self.assertIn("baseline", squeezed)
        self.assertIn("focus_on_asset", squeezed)     # actionable next step
        self.assertIn("usage", squeezed)               # scene-usage bands (N5)
        self.assertIn("hanging-context", squeezed)     # the raised band is flagged

    def test_usage_bands_splits_ground_from_hanging(self):
        # 7 ground (~0.5) + 1 hanging (4.77) -> two bands, the high one flagged
        bands = meta_tools.usage_bands([0.5, 0.52, 0.48, 0.5, 0.55, 0.5, 0.51, 4.77])
        self.assertEqual(len(bands), 2)
        self.assertEqual(bands[0]["label"], "ground")
        self.assertEqual(bands[0]["count"], 7)
        self.assertEqual(bands[1]["label"], "raised/hanging-context")
        self.assertEqual(bands[1]["count"], 1)

    def test_usage_bands_uniform_is_one_band(self):
        bands = meta_tools.usage_bands([1.0, 1.1, 0.9, 1.05])
        self.assertEqual(len(bands), 1)
        self.assertEqual(bands[0]["label"], "ground")

    def test_min_dev_filters_uniform_group(self):
        flat = [{"name": "SM_Wall", "at": [float(i), 0.0, 1.0], "actor": f"w{i}"}
                for i in range(5)]
        baseline, mad, ranked = meta_tools.rank_anomalies(flat, "z")
        text = meta_tools.cook_anomalies_text(
            "SM_Wall", "z", 5, baseline, mad, ranked, "N2", "o",
            top_k=3, min_dev=0.5)
        self.assertIn("uniform", text)

    def test_find_anomalies_e2e_via_mock(self):
        # the mock world has no skeletons, but SM_Vault has two instances at
        # different z? both z=0 -> uniform. Exercise the tool wiring path.
        from tools.mock_ue_responder import answer as _answer
        r = _answer({"request_id": "t", "query": {"op": "find",
                    "class": "SM_Vault", "limit": 500}}, {})
        baseline, mad, ranked = meta_tools.rank_anomalies(r["hits"], "z")
        self.assertEqual(len(ranked), 2)


class TestSceneAnomalies(unittest.TestCase):
    """Scene-wide sweep: each asset judged against its OWN siblings, so a tall
    wall is normal but a root at wall-height among ground roots is not."""

    def _scene(self):
        hits = []
        # 8 ground roots (~0) + one HANGING root at z=9 (a within-class outlier)
        for i in range(8):
            hits.append({"name": "SM_Root_04", "at": [float(i), 0.0, 0.05 * i],
                         "actor": f"root{i}"})
        hits.append({"name": "SM_Root_04", "at": [2.0, 2.0, 9.0], "actor": "root_hang"})
        # 6 walls LEGITIMATELY tall (~9) - must NOT flag (normal for walls)
        for i in range(6):
            hits.append({"name": "SM_Wall_6x6", "at": [float(i), 5.0, 9.0 + 0.1 * i],
                         "actor": f"wall{i}"})
        # 5 uniform lamps at exactly z=3 + one SUNK to z=1 (MAD=0 -> metre floor)
        for i in range(5):
            hits.append({"name": "BP_Lamp", "at": [float(i), 9.0, 3.0],
                         "actor": f"lamp{i}"})
        hits.append({"name": "BP_Lamp", "at": [2.0, 9.0, 1.0], "actor": "lamp_sunk"})
        # a 2-instance rare asset 50m apart - too few to rank (must be honest,
        # NOT flagged despite the gap - we can't call a 2-sample "normal")
        hits.append({"name": "SM_Rare", "at": [0, 0, 0], "actor": "rare0"})
        hits.append({"name": "SM_Rare", "at": [0, 0, 50.0], "actor": "rare1"})
        return hits

    def test_within_class_flags_root_not_wall(self):
        flagged, cov = meta_tools.scan_scene_anomalies(self._scene())
        names = {f["actor"] for f in flagged}
        self.assertIn("root_hang", names)                 # 9m above ground roots
        self.assertNotIn("wall0", names)                  # tall is normal for walls
        self.assertFalse(any(f["asset"] == "SM_Wall_6x6" for f in flagged))

    def test_uniform_group_sinker_caught_by_metre_floor(self):
        # BP_Lamp MAD=0 (five at z=3) -> sigma degenerates; the -2m sinker must
        # still be caught by the min_dev floor, not missed.
        flagged, _ = meta_tools.scan_scene_anomalies(self._scene(), min_dev=1.0)
        self.assertIn("lamp_sunk", {f["actor"] for f in flagged})

    def test_rare_asset_unranked_not_flagged(self):
        flagged, cov = meta_tools.scan_scene_anomalies(self._scene())
        self.assertNotIn("rare1", {f["actor"] for f in flagged})   # 50m gap, but n<4
        self.assertEqual(cov["skipped_assets"], 1)                 # SM_Rare
        self.assertEqual(cov["skipped_instances"], 2)
        self.assertEqual(cov["ranked_assets"], 3)                  # Root, Wall, Lamp
        self.assertEqual(cov["assets"], 4)

    def test_most_anomalous_ranks_first(self):
        flagged, _ = meta_tools.scan_scene_anomalies(self._scene())
        self.assertEqual(flagged[0]["actor"], "root_hang")   # highest eff sigma

    def test_cook_scene_names_asset_band_and_honest_scope(self):
        flagged, cov = meta_tools.scan_scene_anomalies(self._scene())
        text = meta_tools.cook_scene_anomalies_text(
            flagged, cov, "N1", "find_anomalies(scene) -> N1", top_k=3,
            min_instances=4, sigma_thresh=3.0, min_dev=1.0)
        squeezed = " ".join(text.split())
        self.assertIn("scene_scan", squeezed)
        self.assertIn("SM_Root_04", squeezed)
        self.assertIn("root_hang", squeezed)              # the actionable actor
        self.assertIn("vs_siblings", squeezed)            # its own asset's band
        self.assertIn("focus_on_asset", squeezed)         # next step
        self.assertIn("CANDIDATES", text)                 # honest framing
        self.assertIn("within-class", squeezed)           # the v1 limitation stated
        self.assertIn("unranked", squeezed)               # SM_Rare surfaced, not hidden

    def test_cook_scene_empty_is_honest(self):
        flagged, cov = meta_tools.scan_scene_anomalies(
            [{"name": "SM_Flat", "at": [float(i), 0.0, 1.0], "actor": f"f{i}"}
             for i in range(6)])
        self.assertEqual(flagged, [])
        text = meta_tools.cook_scene_anomalies_text(
            flagged, cov, "N1", "o", top_k=3, min_instances=4,
            sigma_thresh=3.0, min_dev=1.0)
        self.assertIn("nothing looks mis-placed", text)

    def test_scene_mode_e2e_via_bridge(self):
        # full tool path: omitting `asset` sweeps the whole mock world in one call
        import mcp_server.server as srv
        T = srv.mcp._tool_manager._tools

        def _routed(query, region_id, timeout=None):
            return answer({"query": query, "request_id": region_id,
                           "region_id": region_id}, {}, Path("."))
        srv._bridge.request = _routed
        try:
            out = T["find_anomalies"].fn()                # no asset -> scene mode
            self.assertIn("scene_scan", " ".join(out.split()))
            self.assertNotIn("ERROR", out)
        finally:
            try:
                del srv._bridge.request
            except AttributeError:
                pass


class TestInstanceVsEntity(unittest.TestCase):
    """R12-06 改动 1：一行 = 一个 mesh 构件，不是一个东西。

    C++ 侧按 StaticMeshComponent 枚举（NeuroMapMeta.cpp 的 Consider()），所以
    一座 203 块板的码头返回 203 行、一个被打散的牌坊返回若干行。R12-05 的三条
    失分（C01 把 203 个 plank 当码头数、A02 把 14 个 paifang 实例当 14 个牌坊、
    G01 缺功能分区）是同一个能力缺口。

    聚类口径：单链接 + 并查集，连接距离 = 3 × 最近邻中位距，钳在 [6, 40]m。
    「宁可不并，不可乱并」——上限那一档就是为均匀铺开的林地准备的。"""

    @staticmethod
    def _dock(x0, y0, n=20, pitch=2.0, tag="d"):
        return [{"name": "plank", "actor": f"SM_{tag}_{i}",
                 "at": [x0 + i * pitch, y0, -60.0], "dist": abs(x0)}
                for i in range(n)]

    def test_three_docks_converge_to_three_groups(self):
        hits = (self._dock(0, 0, tag="a") + self._dock(400, 400, tag="b")
                + self._dock(-500, 250, tag="c"))
        res = meta_tools.cluster_hits(hits)
        self.assertEqual(len(res["groups"]), 3)
        self.assertEqual(res["instances"], 60)
        self.assertEqual([g["n"] for g in res["groups"]], [20, 20, 20])

    def test_evenly_spread_forest_is_never_merged(self):
        """最近邻 50m 的林地：link 被上限钳在 40m < 50m -> 每棵树自成一组。"""
        hits = [{"name": "tree", "actor": f"T{i}",
                 "at": [(i % 8) * 50.0, (i // 8) * 50.0, 0.0], "dist": 0.0}
                for i in range(64)]
        res = meta_tools.cluster_hits(hits)
        self.assertEqual(res["link"], meta_tools.CLUSTER_LINK_MAX_M)
        self.assertEqual(len(res["groups"]), 64)
        self.assertIsNone(meta_tools.component_shape(hits))   # 不该自曝

    def test_link_distance_follows_the_data(self):
        tight = [{"at": [i * 1.0, 0.0, 0.0]} for i in range(10)]
        loose = [{"at": [i * 9.0, 0.0, 0.0]} for i in range(10)]
        self.assertEqual(meta_tools.cluster_link_distance(
            meta_tools._pts_of(tight)), meta_tools.CLUSTER_LINK_MIN_M)
        self.assertAlmostEqual(meta_tools.cluster_link_distance(
            meta_tools._pts_of(loose)), 27.0, places=6)

    def test_single_linkage_follows_a_chain(self):
        """码头是一条链不是一个球——质心类算法会把它切两半，单链接不会。"""
        hits = [{"name": "plank", "actor": f"A{i}", "at": [i * 3.0, 0.0, 0.0],
                 "dist": 0.0} for i in range(40)]
        res = meta_tools.cluster_hits(hits)
        self.assertEqual(len(res["groups"]), 1)
        self.assertGreater(res["groups"][0]["span"][0], 100.0)

    def test_components_of_one_actor_are_counted_apart(self):
        """同一个 actor 的 5 个网格 = 5 个 instance / 1 个 actor / 1 个 group。"""
        hits = [{"name": f"part_{i}", "actor": "SM_Archgate_7",
                 "at": [float(i), 0.0, float(i)], "dist": 0.0} for i in range(5)]
        res = meta_tools.cluster_hits(hits)
        self.assertEqual(res["instances"], 5)
        self.assertEqual(res["actors"], 1)
        self.assertEqual(len(res["groups"]), 1)
        self.assertEqual(res["groups"][0]["actors"], 1)

    def test_empty_hits_do_not_explode(self):
        res = meta_tools.cluster_hits([])
        self.assertEqual(res["groups"], [])
        self.assertIsNone(meta_tools.component_shape([]))

    def test_component_shape_needs_enough_rows(self):
        """行数少的时候「几个」没有歧义，不值得付这段字符。"""
        few = self._dock(0, 0, n=meta_tools.CLUSTER_HINT_MIN_N - 1)
        self.assertIsNone(meta_tools.component_shape(few))

    def test_cluster_cook_reports_entities_and_members(self):
        data = {"class": "*paifang*", "total_matched": 14, "returned": 14,
                "hits": (self._dock(0, 0, n=8, pitch=3.0, tag="p1")
                         + self._dock(900, 0, n=6, pitch=3.0, tag="p2"))}
        text = meta_tools.cook_cluster_text(data, "N1", "o")
        squeezed = " ".join(text.split())
        self.assertIn("clustered", squeezed)
        self.assertIn("groups:2", squeezed)
        self.assertIn("instances:14", squeezed)
        # I01 要的是「哪个构件属于哪个复合体」= 小组的成员名单
        self.assertIn("members", squeezed)
        self.assertIn("SM_p2_0", squeezed)
        # 逃生通道不能被砍：fly_to 仍在
        self.assertIn("fly_to", squeezed)

    def test_cluster_cook_is_honest_about_truncation(self):
        data = {"class": "*woodbridge*", "total_matched": 203, "returned": 60,
                "hits": self._dock(0, 0, n=60)}
        text = meta_tools.cook_cluster_text(data, "N1", "o")
        self.assertIn("PARTIAL", text)
        self.assertIn("LOWER BOUND", text)
        self.assertIn('group_by="cluster"', text)     # 可照抄的补救调用

    def test_lone_hits_collapse_to_one_line_each(self):
        """实测 paifang：27 组里 20 组是 n=1，四行讲一件孤零零的东西是纯浪费。
        信息不能丢——名字/坐标/actor/距离仍在，只是排版换成一行。"""
        hits = self._dock(0, 0, n=6, tag="grp") + [
            {"name": f"lone_{i}", "actor": f"SM_Lone_{i}",
             "at": [3000.0 + i * 400.0, 0.0, 0.0], "dist": float(i)}
            for i in range(6)]
        text = meta_tools.cook_cluster_text(
            {"class": "*x*", "total_matched": 12, "returned": 12, "hits": hits},
            "N1", "o")
        squeezed = " ".join(text.split())
        self.assertIn("groups:7", squeezed)
        self.assertIn("S1 alone", squeezed)
        self.assertIn("SM_Lone_0", squeezed)         # actor 名没丢
        self.assertIn("lone_0", squeezed)            # 资产名没丢
        self.assertEqual(sum(1 for ln in text.splitlines() if " alone " in ln), 6)

    def test_explicit_link_overrides_the_auto_scale(self):
        """尺度是判据不是真理：一座牌坊的两半可能正好落在自动值之外
        （实测 A02：两半相距 12.9m，自动 link 11.8m -> 拆成两组；link=23.7 -> 合成一组）。"""
        hits = [{"name": "col", "actor": f"C{i}", "dist": 0.0,
                 "at": [x, y, 0.0]}
                for i, (x, y) in enumerate([(0, 0), (0, 2.7),
                                            (12.9, 0), (12.9, 2.7)])]
        self.assertEqual(len(meta_tools.cluster_hits(hits, 11.8)["groups"]), 2)
        self.assertEqual(len(meta_tools.cluster_hits(hits, 23.7)["groups"]), 1)
        auto = meta_tools.cook_cluster_text(
            {"class": "paifang", "total_matched": 4, "returned": 4, "hits": hits},
            "N1", "o")
        self.assertIn('link=16.2', auto)              # 2x 自动值，可逐字照抄
        self.assertIn("bigger link = fewer, larger groups", auto)
        forced = meta_tools.cook_cluster_text(
            {"class": "paifang", "total_matched": 4, "returned": 4, "hits": hits},
            "N1", "o", link=23.7)
        self.assertIn("the scale YOU passed", forced)
        self.assertIn("groups:1", " ".join(forced.split()))

    def test_cluster_cook_drops_the_per_hit_list(self):
        """聚类模式比默认模式**更便宜**：203 行命中换成几行组。"""
        hits = self._dock(0, 0, n=60) + self._dock(700, 700, n=60, tag="b")
        data = {"class": "*woodbridge*", "total_matched": 120, "returned": 120,
                "hits": hits}
        clustered = meta_tools.cook_cluster_text(data, "N1", "o")
        plain = meta_tools.cook_find_text(data, "N1", "o")
        self.assertNotIn("found_at", clustered)
        self.assertLess(len(clustered), len(plain))

    def test_route_line_is_copyable_and_conditional(self):
        shape = meta_tools.component_shape(
            self._dock(0, 0, n=20) + self._dock(600, 0, n=20, tag="b"))
        self.assertIsNotNone(shape)
        lines = meta_tools.cluster_route_lines(shape, "*woodbridge*")
        text = " ".join(lines)
        self.assertIn("INSTANCES != ENTITIES", text)
        self.assertIn('find_by_class("*woodbridge*", group_by="cluster")', text)
        self.assertEqual(meta_tools.cluster_route_lines(None, "*woodbridge*"), [])

    def test_route_hint_budget_and_dedup(self):
        from mcp_server import nav_tools
        nav_tools.reset_cluster_hint()
        shape = meta_tools.component_shape(
            self._dock(0, 0, n=20) + self._dock(600, 0, n=20, tag="b"))
        first = nav_tools.cluster_hint(shape, "*woodbridge*")
        again = nav_tools.cluster_hint(shape, "*woodbridge*")     # 同一个模式
        other = nav_tools.cluster_hint(shape, "*paifang*")    # 换个模式
        self.assertEqual(len(first), 2)
        self.assertEqual(again, [])                           # 1) 模式去重
        self.assertEqual(len(other), 1)                       # 2) 退化成提醒
        spent = 2
        for i in range(6):                                    # 3) 总预算封顶
            if nav_tools.cluster_hint(shape, f"*p{i}*"):
                spent += 1
        self.assertEqual(spent, nav_tools.CLUSTER_HINT_BUDGET)
        nav_tools.reset_cluster_hint()


class TestGroupByRegistered(unittest.TestCase):
    """注册层：默认值 None 必须零回归，坏值不许静默降级。"""

    def _routed(self, query, region_id, timeout=None):
        self.seen.append(dict(query))
        return answer({"query": query, "request_id": region_id,
                       "region_id": region_id}, {}, Path("."))

    def setUp(self):
        import mcp_server.server as srv
        self.srv = srv
        self.seen = []
        srv._bridge.request = self._routed

    def tearDown(self):
        try:
            del self.srv._bridge.request
        except AttributeError:
            pass

    def test_default_is_unchanged(self):
        T = self.srv.mcp._tool_manager._tools
        out = T["find_by_class"].fn(asset_class="staticmesh")
        self.assertNotIn("clustered", out)
        self.assertEqual(self.seen[0]["limit"], 60)      # wire limit 不被抬高

    def test_cluster_mode_raises_the_wire_limit(self):
        """拿 60/203 个实例聚类会算出错的实体数，比不聚类更有害。"""
        T = self.srv.mcp._tool_manager._tools
        out = T["find_by_class"].fn(asset_class="staticmesh", group_by="cluster")
        self.assertIn("clustered", out)
        self.assertEqual(self.seen[0]["limit"], meta_tools.CLUSTER_FETCH)

    def test_bad_group_by_errors_loudly(self):
        T = self.srv.mcp._tool_manager._tools
        out = T["find_by_class"].fn(asset_class="staticmesh", group_by="asset")
        self.assertTrue(out.startswith("ERROR"), out)
        self.assertIn("no silent fallback", out)


# ------------------------------------ R12-07 改动 2: 自曝换宿主到 actor_meta
# R12-06 的实测：A02 答的 14 是 actor_meta 的 per-sublevel 实例数相加，而组件自曝
# 挂在 find_by_class 上 —— 5 道数数题里 4 道零暴露。这一组测的是新宿主 + 判据分档。

class TestAmetaPartsDisclosure(unittest.TestCase):
    def setUp(self):
        from mcp_server import nav_tools
        nav_tools.reset_cluster_hint()

    def tearDown(self):
        from mcp_server import nav_tools
        nav_tools.reset_cluster_hint()

    @staticmethod
    def _wire(instances, assets, levels=2):
        return {"name": "*paifang*", "match_instances": instances,
                "asset_count": len(assets),
                "assets": [{"asset": a, "class": "StaticMesh", "count": 1,
                            "lod_count": 3, "bound": [10.0, 3.0, 12.0]}
                           for a in assets],
                "levels": [{"name": f"Heightmap_x2_y2_2_{k}", "count": 3}
                           for k in range(levels)]}

    # ---- 判据：A 档（模块套件签名）
    def test_kit_signature_is_the_real_a02_asset_family(self):
        kit = meta_tools.kit_signal([
            "modular_gate_archway_01a", "modular_gate_archway_01b",
            "modular_gate_archway_01c", "modular_gate_archway_01d"])
        self.assertIsNotNone(kit)
        self.assertEqual(kit["pieces"], ["a", "b", "c", "d"])

    def test_numbered_variants_are_NOT_a_kit(self):
        """tree_maple_01 / _02 是**两种树**，不是一棵树的两块 —— 数字不同就不是套件。
        这一条是防止自曝在树林上误报（R12-06 的 find_by_class('Car') 教训）。"""
        self.assertIsNone(meta_tools.kit_signal(
            ["tree_maple_01", "tree_maple_02", "tree_maple_03"]))

    def test_modular_word_alone_is_enough(self):
        kit = meta_tools.kit_signal(["modular_parapet_zujian_05"])
        self.assertIsNotNone(kit)
        self.assertIn("modular", kit["why"])

    # ---- 判据：命中数门槛
    def test_below_the_floor_it_says_nothing(self):
        self.assertIsNone(meta_tools.ameta_parts_shape(
            self._wire(4, ["modular_x_01a", "modular_x_01b"])))

    def test_a_grade_claims_parts_b_grade_only_states_the_tool_fact(self):
        a = meta_tools.ameta_parts_shape(self._wire(
            14, ["modular_gate_archway_01a", "modular_gate_archway_01b",
                 "modular_gate_archway_01c", "modular_gate_archway_01d"]))
        atext = " ".join(meta_tools.ameta_parts_lines(a, "*paifang*"))
        self.assertIn("INSTANCES != ENTITIES", atext)
        self.assertIn("MODULAR-KIT", atext)
        self.assertIn('find_by_class("*paifang*", group_by="cluster")', atext)

        b = meta_tools.ameta_parts_shape(self._wire(
            116, ["building_wood_deck_01"]))          # C01 的木平台：无签名
        btext = " ".join(meta_tools.ameta_parts_lines(b, "*wooddeck*"))
        self.assertNotIn("INSTANCES != ENTITIES", btext)   # 不下结论
        self.assertIn("upper bound", btext)                # 只陈述工具事实
        self.assertIn('group_by="cluster"', btext)         # 但路由照给

    # ---- 宿主：这些话必须出现在 actor_meta 的返回体里
    def test_the_lines_ride_actor_meta_not_find_by_class(self):
        from mcp_server import nav_tools
        data = self._wire(14, ["modular_gate_archway_01a",
                               "modular_gate_archway_01b"])
        text = meta_tools.cook_meta_text(
            data, "M1", "actor_meta('*paifang*') -> M1",
            parts_note=nav_tools.ameta_parts_hint(
                meta_tools.ameta_parts_shape(data), "*paifang*"))
        self.assertIn("MODULAR-KIT", text)
        self.assertIn('group_by="cluster"', text)
        # A02 的加法陷阱就在 sublevels 那一块下面
        self.assertIn("adding them up gives the total number of PARTS", text)

    def test_sum_trap_line_needs_two_sublevels_and_the_floor(self):
        text = meta_tools.cook_meta_text(self._wire(14, ["x_01a"], levels=1),
                                         "M1", "o")
        self.assertNotIn("adding them up", text)
        text2 = meta_tools.cook_meta_text(self._wire(3, ["x_01a"], levels=3),
                                          "M1", "o")
        self.assertNotIn("adding them up", text2)

    def test_budget_is_separate_from_find_by_class(self):
        """独立预算：先把 find_by_class 那份烧光，actor_meta 仍然说得出话。"""
        from mcp_server import nav_tools
        shape = meta_tools.component_shape(
            [{"at": [float(k) * 2, 0.0, 0.0], "actor": f"a{k}"} for k in range(20)])
        for i in range(nav_tools.CLUSTER_HINT_BUDGET + 2):
            nav_tools.cluster_hint(shape, f"*p{i}*")
        parts = meta_tools.ameta_parts_shape(self._wire(14, ["m_01a", "m_01b"]))
        self.assertTrue(nav_tools.ameta_parts_hint(parts, "*paifang*"))

    def test_parts_hint_dedups_and_degrades(self):
        from mcp_server import nav_tools
        shape = meta_tools.ameta_parts_shape(self._wire(14, ["m_01a", "m_01b"]))
        self.assertEqual(len(nav_tools.ameta_parts_hint(shape, "*paifang*")), 2)
        self.assertEqual(nav_tools.ameta_parts_hint(shape, "*paifang*"), [])
        self.assertEqual(len(nav_tools.ameta_parts_hint(shape, "*woodbridge*")), 1)


# ------------------------------------------ R12-07 改动 1: 命中行的 tile 标注

class TestTileTagsOnFindBodies(unittest.TestCase):
    def setUp(self):
        from mcp_server import nav_tools
        nav_tools.reset_grid_note()

    def test_find_hits_carry_their_tile(self):
        data = {"class": "citygate", "total_matched": 2, "returned": 2,
                "by_asset": {"pref_citygate": 2},
                "hits": [{"name": "pref_citygate", "at": [-1866.14, 717.66, 5.0],
                          "dist": 12.0, "class": "StaticMesh", "actor": "cm_1"},
                         {"name": "pref_citygate", "at": [-977.93, 1176.82, 5.0],
                          "dist": 900.0, "class": "StaticMesh", "actor": "cm_2"}]}
        text = meta_tools.cook_find_text(data, "N1", "o")
        self.assertIn("tile:2_0", text)
        self.assertIn("tile:4_4", text)
        self.assertIn("NOT from tile bboxes", text)     # 公式脚注跟着标注一起出

    def test_no_tags_no_footnote(self):
        """一次都没标注的返回体一个字符都不该付。"""
        data = {"class": "x", "total_matched": 0, "returned": 0,
                "by_asset": {}, "hits": []}
        text = meta_tools.cook_find_text(data, "N1", "o")
        self.assertNotIn("tile:", text)
        self.assertNotIn("NOT from tile bboxes", text)

    def test_cluster_groups_carry_their_tile(self):
        hits = [{"at": [-1393.12 + k * 2.0, 905.80, 0.0], "actor": f"p{k}",
                 "name": "sundries_wood_bridge_01a"} for k in range(12)]
        text = meta_tools.cook_cluster_text(
            {"class": "*woodbridge*", "total_matched": 12, "returned": 12,
             "hits": hits}, "N1", "o")
        self.assertIn("tile:3_2", text)


if __name__ == "__main__":
    unittest.main()
