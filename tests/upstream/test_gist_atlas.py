"""Vector Atlas + viewport_gist + annotate-overlap + view_mode tests
(GSDL 2.0 Phase B/C; capture proposals L2 view-modes + L3 annotated-overlap).

Layers, all offline:
  * gsdl.atlas store - f16 roundtrip, cell math, cosine ranking, dim guard,
    overwrite semantics, status.
  * selection->subject folding (viewblocks) - the deixis pointer feeding the
    annotator its focus target.
  * viewkit.annotate_capture v2 - dense-frame collapse, label collision cull,
    focus force-label (skipped without Pillow).
  * viewport_gist units (gather_weights / cook_gist_text) + tool e2e over the
    mock UE responder, NB faked at the nb_client._fetch/_post seams.
  * capture_view view_mode plumbing (validation, canonical implication, note).
  * semantic_search scope="library"/"world" branches.
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from gsdl import atlas as at
from gsdl import viewblocks as vb
from gsdl.clustering import organize
from gsdl.model import Group, Instance, RegionInfo, Snapshot, Terrain
from mcp_server import gist_tools, nb_client, semantic_tools, viewkit
from mcp_server import vision_tools
from tools import mock_ue_responder
from tools.mock_ue_responder import answer


def _mini_snap(x: float = 5.0, y: float = 0.0) -> Snapshot:
    g = Group(asset="/Game/Chests/SM_TreasureChest_A_01.SM_TreasureChest_A_01",
              short="SM_TreasureChest_A_01", cls="StaticMesh",
              mesh_size=(1.2, 0.8, 1.0), n_total=1,
              instances=[Instance(x, y, 0.0, 0.0, 1.2, 0.8, 1.0)])
    for m in g.instances:
        m.group = g
    return Snapshot(region_id="R9",
                    region=RegionInfo(bbox=(-50.0, -50.0, 50.0, 50.0)),
                    groups=[g], total_instances=1, truncated=False,
                    sample_fraction=1.0, terrain=Terrain(present=False),
                    viewpoint=None)


def _cluttered_snap() -> Snapshot:
    """The chest plus background clutter, all in frame of the mock camera at
    (3,-2) facing north. The shape of a real frame - which is the only place
    focus mode has anything to suppress."""
    specs = [("SM_TreasureChest_A_01", 3.0, 6.0, (1.2, 0.8, 1.0)),
             ("SM_Wall_6x6", 1.0, 8.0, (6.0, 0.5, 6.0)),
             ("SM_DebrisSmall_C", 4.5, 5.0, (0.6, 0.6, 0.4))]
    groups = []
    for short, x, y, size in specs:
        g = Group(asset=f"/Game/Meshes/{short}.{short}", short=short,
                  cls="StaticMesh", mesh_size=size, n_total=1,
                  instances=[Instance(x, y, 0.0, 0.0, *size)])
        for m in g.instances:
            m.group = g
        groups.append(g)
    return Snapshot(region_id="R9",
                    region=RegionInfo(bbox=(-50.0, -50.0, 50.0, 50.0)),
                    groups=groups, total_instances=len(groups), truncated=False,
                    sample_fraction=1.0, terrain=Terrain(present=False),
                    viewpoint=None)


def _cluttered_hitmask(with_chest: bool = True):
    """Wire hitmask matching _cluttered_snap under the 640x360 mock camera.
    The debris subject deliberately has NO row: it projects into the frame
    but owns 0 visible pixels - the mask's honest verdict is 'occluded'."""
    total = 640 * 360
    rows = [{"actor": "Wall_1", "asset": "SM_Wall_6x6", "px": 46080,
             "box": [200, 40, 520, 200], "c": [360.0, 120.0],
             "pos": [1.0, 8.0, 0.0], "color": "#4080C0"}]
    if with_chest:
        rows.append({"actor": "Chest_1", "asset": "SM_TreasureChest_A_01",
                     "px": 11520, "box": [300, 150, 380, 230],
                     "c": [340.0, 190.0], "pos": [3.0, 6.0, 0.0],
                     "color": "#C08040"})
    return {"ms_proxy_pass": 1.2, "ms_cpu": 3.4,
            "px_total": total, "px_actor": sum(r["px"] for r in rows),
            "px_ism_instance": 0, "px_null": total - sum(r["px"] for r in rows),
            "px_other_proxy": 0, "actors_distinct": len(rows),
            "ism_instances_distinct": 0, "actors": rows}


# ------------------------------------------------------------------- atlas

class TestAtlasStore(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = at.AtlasStore(Path(self.tmp.name) / "atlas.sqlite")

    def tearDown(self):
        self.tmp.cleanup()

    def test_f16_roundtrip(self):
        v = [0.125, -0.5, 0.333333, 1.0]
        out = at.unpack_vec(at.pack_vec(v), 4)
        for a, b in zip(v, out):
            self.assertAlmostEqual(a, b, places=2)

    def test_cell_math(self):
        self.assertEqual(at.cell_of(0.0, 0.0), (0, 0))
        self.assertEqual(at.cell_of(-0.1, 15.9), (-1, 0))
        self.assertEqual(at.cell_of(33.0, -5.0), (2, -1))          # 16 m cells
        self.assertEqual(at.cell_center(2, -1), (40.0, -8.0))
        self.assertEqual(at.cell_of(200.0, 0.0, lod=1), (1, 0))    # 128 m cells

    def test_query_ranks_by_cosine(self):
        self.store.write_at(8, 8, "img", [1, 0, 0], "m@x", {"gid": "G1"})
        self.store.write_at(40, 8, "img", [0, 1, 0], "m@x", {"gid": "G2"})
        self.store.write_at(72, 8, "img", [0.9, 0.1, 0], "m@x", {"gid": "G3"})
        got = self.store.query([1, 0, 0], top_k=2, kind="img")
        self.assertEqual([g["meta"]["gid"] for g in got], ["G1", "G3"])
        self.assertGreater(got[0]["score"], 0.99)
        self.assertEqual(got[0]["center"], (8.0, 8.0))             # cell(0,0)@16m

    def test_same_cell_overwrites(self):
        self.store.write_at(1.0, 1.0, "img", [1, 0], "m@x", {})
        self.store.write_at(2.0, 2.0, "img", [0, 1], "m@x", {})    # same 16m cell
        self.assertEqual(self.store.status()["cells"], 1)

    def test_dim_mismatch_skipped_not_zero(self):
        self.store.write_at(0.0, 0.0, "img", [1, 0, 0], "m@x", {})
        self.assertEqual(self.store.query([1, 0], top_k=3), [])

    def test_status_shape(self):
        self.store.write_at(0.0, 0.0, "img", [1, 0], "m@x", {})
        self.store.write_at(100.0, 100.0, "agg", [0, 1], "m@y", {})
        st = self.store.status()
        self.assertEqual(st["cells"], 2)
        self.assertEqual(st["by_kind"], {"agg": 1, "img": 1})
        self.assertEqual(st["models"], ["m@x", "m@y"])
        self.assertIsNotNone(st["bbox_m"])
        self.assertTrue(st["last_write"])


# ------------------------------------------- selection -> subject folding

class TestSelectionFold(unittest.TestCase):
    def test_fold_variants_cover_both_namings(self):
        f = vb.fold_asset_token("SM_TreasureChest_A_01_14")
        self.assertIn("treasurechesta01", f)          # display-name fold
        self.assertIn("smtreasurechesta0114", f)      # verbatim fold

    def test_short_stripped_variant_guard(self):
        # stripping _01 must not turn SM_Rock_01 into a match-anything "rock"
        self.assertNotIn("rock", vb.fold_asset_token("SM_Rock_01"))

    def test_match_via_group_short(self):
        org = organize(_mini_snap())
        names = [s.name for s in org.subjects]
        hit = vb.match_selected_subjects(["SM_TreasureChest_A_01_14"], names, org)
        self.assertEqual(hit, [org.subjects[0].name])

    def test_no_match_returns_empty(self):
        org = organize(_mini_snap())
        names = [s.name for s in org.subjects]
        self.assertEqual(vb.match_selected_subjects(["BP_Door_C_1"], names, org),
                         [])


# ---------------------------------------------- focus / layout renderers (L3)

@unittest.skipUnless(viewkit.PIL_OK, "pillow not installed")
class TestFocusAndLayoutRender(unittest.TestCase):
    """Boxes are gone from focus entirely (even mask-tight ones read as
    envelopes on scattered clusters): the target is HIGHLIGHTED - its own
    visible pixels stay bright / get a tint, everything else dims. Layout
    blends the per-pixel id mask instead of stacking rectangles."""

    def setUp(self):
        from PIL import Image
        self.tmp = tempfile.TemporaryDirectory()
        self.src = str(Path(self.tmp.name) / "src.png")
        self.mask = str(Path(self.tmp.name) / "mask.png")
        self.out = str(Path(self.tmp.name) / "out.png")
        Image.new("RGB", (320, 180), (40, 40, 48)).save(self.src, "PNG")
        # id mask: chest colour patch on black (void), wall patch beside it
        m = Image.new("RGB", (320, 180), (0, 0, 0))
        for x in range(100, 180):
            for y in range(60, 110):
                m.putpixel((x, y), (192, 128, 64))          # chest
        for x in range(10, 60):
            for y in range(40, 90):
                m.putpixel((x, y), (64, 128, 192))          # wall
        m.save(self.mask, "PNG")

    def tearDown(self):
        self.tmp.cleanup()

    def _px(self, x, y):
        from PIL import Image
        return Image.open(self.out).convert("RGB").getpixel((x, y))

    def test_single_target_spotlight_keeps_target_bright(self):
        info = viewkit.focus_highlight(
            self.src, self.mask, self.out, 320,
            [("chest", [(192, 128, 64)], 140.0, 20.0)], others_in_frame=19)
        self.assertEqual(info["mode"], "spotlight")
        self.assertEqual(info["labeled"], 1)
        self.assertEqual(self._px(140, 90), (40, 40, 48))   # target: original
        self.assertLess(sum(self._px(250, 160)), sum((40, 40, 48)))  # dimmed

    def test_multi_target_tints_are_distinct(self):
        info = viewkit.focus_highlight(
            self.src, self.mask, self.out, 320,
            [("chest", [(192, 128, 64)], 140.0, 20.0),
             ("wall", [(64, 128, 192)], 35.0, 170.0)])
        self.assertEqual(info["mode"], "tint")
        self.assertEqual(info["labeled"], 2)
        chest_px, wall_px = self._px(140, 90), self._px(35, 65)
        self.assertNotEqual(chest_px, wall_px)              # tints differ
        self.assertNotEqual(chest_px, (40, 40, 48))         # actually washed

    def test_focus_without_mask_returns_none(self):
        self.assertIsNone(viewkit.focus_highlight(
            self.src, str(Path(self.tmp.name) / "nope.png"), self.out, 320,
            [("chest", [(192, 128, 64)], 10.0, 10.0)]))

    def test_layout_blends_mask_and_tags_top_subjects(self):
        labels = [("floor", 0.31, 160.0, 150.0), ("wall", 0.22, 80.0, 40.0)]
        info = viewkit.layout_overlay(self.src, self.mask, self.out, 320, labels)
        self.assertEqual(info["labeled"], 2)
        self.assertEqual(info["skipped"], 0)
        self.assertTrue(Path(self.out).exists())

    def test_layout_skips_colliding_tags_and_counts_them(self):
        # six tags on one centroid: the colours already carry the segmentation,
        # so collisions are skipped and counted, never stacked into a pile.
        labels = [(f"s{i}", 0.1, 160.0, 90.0) for i in range(6)]
        info = viewkit.layout_overlay(self.src, self.mask, self.out, 320, labels)
        self.assertEqual(info["labeled"], 1)
        self.assertEqual(info["skipped"], 5)

    def test_layout_without_a_mask_file_returns_none(self):
        self.assertIsNone(viewkit.layout_overlay(
            self.src, str(Path(self.tmp.name) / "nope.png"), self.out, 320, []))


# --------------------------------------------------------- gist pure units

class TestGistUnits(unittest.TestCase):
    def _seen(self, name, cov, dist=5.0):
        return vb.SeenSubject(name=name, x0=0, y0=0, x1=100, y1=100,
                              dist=dist, cov=cov, direction="N")

    def test_gather_weights_keys_on_group_short(self):
        org = organize(_mini_snap())
        subj = org.subjects[0]
        w = gist_tools.gather_weights(
            [self._seen(subj.name, 0.30)], [self._seen(subj.name, 0.05)], org)
        self.assertEqual(w[0]["name"], "SM_TreasureChest_A_01")
        self.assertAlmostEqual(w[0]["weight"], 0.35, places=3)

    def test_gather_weights_falls_back_to_base_name(self):
        w = gist_tools.gather_weights(
            [self._seen("mystery_rock_c1", 0.2)], [], None)
        self.assertEqual(w[0]["name"], "mystery_rock")

    def test_cook_degrades_honestly(self):
        cam = vb.Camera(pos=(1.0, 2.0, 3.0), yaw=0.0, pitch=-10.0, fov_h=90.0,
                        width=1280, height=720)
        text = gist_tools.cook_gist_text(
            "G9", cam, None, [], None, None, None,
            ["NB endpoint unresolved - vector channels skipped: down"],
            "viewport_gist() -> G9")
        self.assertIn("agg SKIPPED", text)
        self.assertIn("img SKIPPED", text)
        self.assertIn("NB endpoint unresolved", text)

    def test_cook_reports_missing_and_atlas(self):
        cam = vb.Camera(pos=(0.0, 0.0, 2.0), yaw=0.0, pitch=0.0, fov_h=90.0,
                        width=1280, height=720)
        agg = {"dim": 4, "resolved": 2, "missing": ["SM_Wall_6x6"],
               "total_weight": 0.5, "model": "m", "index_prefix": "x"}
        img = {"dim": 4, "model": "m", "index_prefix": "x"}
        cell = {"lod": 0, "cx": 1, "cy": 2, "kinds": "agg+img", "cells_total": 3}
        subs = [{"name": "chest_c1", "short": "SM_Chest", "cov": 0.2, "dist": 3.0}]
        text = gist_tools.cook_gist_text("G1", cam, "R1", subs, agg, img, cell,
                                         [], "viewport_gist() -> G1")
        self.assertIn("cannot resolve: SM_Wall_6x6", text)
        self.assertIn("cell(0, 1, 2)", text)
        self.assertIn('scope="world"', text)
        self.assertIn("covers", text)

    def test_cosine_values(self):
        self.assertAlmostEqual(gist_tools._cosine([1, 0, 0], [1, 0, 0]), 1.0)
        self.assertAlmostEqual(gist_tools._cosine([0, 1, 0], [0, 0, 1]), 0.0)
        self.assertAlmostEqual(gist_tools._cosine([1, 2, 2], [2, 4, 4]), 1.0)
        self.assertIsNone(gist_tools._cosine([0, 0, 0], [1, 0, 0]))  # zero-norm
        self.assertIsNone(gist_tools._cosine([], []))               # empty

    def test_cook_reports_agreement_and_thumbnail_nudge(self):
        cam = vb.Camera(pos=(0.0, 0.0, 2.0), yaw=0.0, pitch=0.0, fov_h=90.0,
                        width=1280, height=720)
        agg = {"dim": 4, "resolved": 2, "missing": [], "total_weight": 0.5,
               "model": "m", "index_prefix": "x"}
        img = {"dim": 4, "model": "m", "index_prefix": "x"}
        subs = [{"name": "chest_c1", "short": "SM_Chest",
                 "path": "/Game/Chests/SM_Chest.SM_Chest", "cov": 0.2,
                 "dist": 3.0}]
        text = gist_tools.cook_gist_text("G1", cam, "R1", subs, agg, img, None,
                                         [], "viewport_gist() -> G1",
                                         agreement=0.12)
        self.assertIn("agreement agg<->img 0.12", text)
        self.assertIn("asset_thumbnail", text)
        # the object path is trimmed to the NB package key (drops .SM_Chest)
        self.assertIn("asset_thumbnail(<path>) for /Game/Chests/SM_Chest", text)

    def test_cook_without_agreement_stays_silent(self):
        cam = vb.Camera(pos=(0.0, 0.0, 2.0), yaw=0.0, pitch=0.0, fov_h=90.0,
                        width=1280, height=720)
        text = gist_tools.cook_gist_text("G1", cam, "R1", [], None, None, None,
                                         [], "viewport_gist() -> G1")
        self.assertNotIn("agreement", text)


# ----------------------------------------------------------- e2e harness

class _FakeEmbedNB:
    """NB HTTP fake covering search + embed at the _fetch/_post seams."""

    def __init__(self, rows=()):
        self.rows = list(rows)
        self.calls = []

    def fetch(self, path, params=None, timeout=None, base=None, api_key=None):
        self.calls.append(("GET", path, dict(params or {})))
        if path == "/api/embed/text":
            return {"vector": [1.0, 0.0, 0.0], "dim": 3,
                    "model": "fgclip2", "index_prefix": "test"}
        if path in ("/api/search/desc", "/api/search/unified"):
            k = int(params["top_k"])
            return {"results": self.rows[:k], "total": min(k, len(self.rows)),
                    "capabilities_used": ["visual"], "capabilities_failed": []}
        if path == "/api/health":
            return {"status": "ok"}
        if path == "/api/asset/description":
            raise nb_client.NBError("NeuroBrowser HTTP 404 on /api/asset/description")
        raise AssertionError(f"unexpected GET {path}")

    def post(self, path, body, timeout=None, base=None, api_key=None):
        self.calls.append(("POST", path, dict(body or {})))
        if path == "/api/embed/aggregate":
            items = body.get("items") or []
            return {"vector": [0.0, 1.0, 0.0], "dim": 3,
                    "model": "fgclip2", "index_prefix": "test",
                    "resolved": len(items), "missing": [],
                    "total_weight": sum(i.get("weight", 1) for i in items)}
        if path == "/api/embed/image":
            return {"vector": [0.0, 0.0, 1.0], "dim": 3,
                    "model": "fgclip2", "index_prefix": "test"}
        raise AssertionError(f"unexpected POST {path}")


class _E2E(unittest.TestCase):
    """Real server module; bridge routed to the mock UE responder; NB faked at
    the client seams; atlas redirected into a tempdir."""

    ROWS = [{"asset_path": "/Game/Meshes/bell_tower01",
             "asset_name": "bell_tower01", "category": "Building",
             "subcategory": "Tower", "asset_type": "StaticMesh",
             "score": 0.61, "rank": 1}]

    def setUp(self):
        import mcp_server.server as srv
        self.srv = srv
        self.tmp = tempfile.TemporaryDirectory()
        self.exchange = Path(self.tmp.name)
        self.T = srv.mcp._tool_manager._tools
        self.bridge_ops = []

        def _routed(query, region_id, timeout=None):
            self.bridge_ops.append(dict(query))
            return answer({"query": query, "request_id": region_id,
                           "region_id": region_id}, {}, self.exchange)

        srv._bridge.request = _routed
        srv._store.clear()
        # pre-seed a region covering the mock camera (3,-2) AND the pose-path
        # test camera (0,0): no auto-probe, deterministic in-frame subject
        # (a chest straight north of the mock camera's bearing-0 gaze).
        snap = _mini_snap(x=3.0, y=6.0)
        srv._store["R1"] = {"snapshot": snap, "org": organize(snap)}
        srv._atlas = at.AtlasStore(self.exchange / "atlas.sqlite")
        self.nb = _FakeEmbedNB(rows=list(self.ROWS))
        self._fetch, self._post = nb_client._fetch, nb_client._post
        nb_client._fetch = self.nb.fetch
        nb_client._post = self.nb.post
        os.environ["NEUROMAP_NB_URL"] = "http://fake-nb:1"
        semantic_tools._inventory = None
        mock_ue_responder._mock_hitmask = None

    def tearDown(self):
        nb_client._fetch, nb_client._post = self._fetch, self._post
        os.environ.pop("NEUROMAP_NB_URL", None)
        semantic_tools._inventory = None
        mock_ue_responder._mock_hitmask = None
        try:
            del self.srv._bridge.request
        except AttributeError:
            pass
        if hasattr(self.srv, "_atlas"):
            del self.srv._atlas
        self.srv._store.clear()
        self.tmp.cleanup()


class TestViewportGistE2E(_E2E):
    def test_gist_writes_both_channels(self):
        out = self.T["viewport_gist"].fn()
        self.assertNotIn("ERROR", out)
        self.assertIn("gist(id=G", out)
        self.assertIn("covers", out)                       # subjects table
        st = self.srv._atlas.status()
        self.assertEqual(st["by_kind"], {"agg": 1, "img": 1})
        self.assertEqual(st["models"], ["fgclip2@test"])
        # the aggregate call carried coverage weights for scene assets
        agg_calls = [c for c in self.nb.calls if c[1] == "/api/embed/aggregate"]
        self.assertEqual(len(agg_calls), 1)
        self.assertTrue(agg_calls[0][2]["items"])

    def test_gist_reports_label_appearance_agreement(self):
        # both channels resolve; mock agg=[0,1,0] vs img=[0,0,1] -> orthogonal
        # -> 0.0. The sentinel line + the thumbnail spot-check must appear with
        # the in-frame chest's NB package path.
        out = self.T["viewport_gist"].fn()
        self.assertNotIn("ERROR", out)
        self.assertIn("agreement agg<->img 0.0", out)
        self.assertIn("asset_thumbnail", out)
        self.assertIn("/Game/Chests/SM_TreasureChest_A_01", out)

    def test_gist_agreement_absent_when_a_channel_skips(self):
        # NB img channel dies -> no img vector -> no agreement line (agg-only).
        def _post_no_img(path, body, timeout=None, base=None, api_key=None):
            if path == "/api/embed/image":
                raise nb_client.NBError("NeuroBrowser server not reachable")
            return self.nb.post(path, body, timeout, base, api_key)

        nb_client._post = _post_no_img
        out = self.T["viewport_gist"].fn()
        self.assertNotIn("ERROR:", out.splitlines()[0])
        self.assertNotIn("agreement agg<->img", out)

    def test_gist_store_false_writes_nothing(self):
        out = self.T["viewport_gist"].fn(store=False)
        self.assertNotIn("ERROR", out)
        self.assertIn("store=false", out)
        self.assertEqual(self.srv._atlas.status()["cells"], 0)

    def test_gist_survives_nb_down(self):
        def _dead_fetch(path, params=None, timeout=None, base=None, api_key=None):
            if path == "/api/embed/text":
                raise nb_client.NBError("NeuroBrowser server not reachable")
            return self.nb.fetch(path, params, timeout, base, api_key)

        def _dead_post(path, body, timeout=None, base=None, api_key=None):
            raise nb_client.NBError("NeuroBrowser server not reachable")

        nb_client._fetch = _dead_fetch
        nb_client._post = _dead_post
        out = self.T["viewport_gist"].fn()
        self.assertNotIn("ERROR:", out.splitlines()[0])    # tool succeeds
        self.assertIn("SKIPPED", out)
        self.assertIn("channel failed", out)
        self.assertEqual(self.srv._atlas.status()["cells"], 0)

    def test_atlas_status_tool(self):
        self.T["viewport_gist"].fn()
        out = self.T["atlas_status"].fn()
        self.assertIn("cells", out)
        self.assertIn("fgclip2@test", out)

    def test_gist_weights_follow_the_mask(self):
        # cluttered frame + mask: wall 20% / chest 5% MEASURED, debris projects
        # into frame but owns 0 pixels -> weight 0, named occluded, absent
        # from the agg vector items sent to NB.
        snap = _cluttered_snap()
        self.srv._store["R1"] = {"snapshot": snap, "org": organize(snap)}
        mock_ue_responder._mock_hitmask = _cluttered_hitmask()
        out = self.T["viewport_gist"].fn()
        self.assertNotIn("ERROR", out)
        self.assertIn("measured visible-pixel coverage", out)
        self.assertIn("20.0%", out)                  # wall, px truth
        self.assertIn("5.0%", out)                   # chest, px truth
        self.assertIn("0 visible pixels", out)       # debris called occluded
        self.assertIn("debris", out)
        agg = [c for c in self.nb.calls if c[1] == "/api/embed/aggregate"]
        items = agg[0][2]["items"]
        self.assertEqual(items[0], {"name": "SM_Wall_6x6", "weight": 0.2})
        self.assertEqual(items[1],
                         {"name": "SM_TreasureChest_A_01", "weight": 0.05})
        self.assertNotIn("SM_DebrisSmall_C", [i["name"] for i in items])

    def test_gist_without_mask_says_projected(self):
        # no mock hitmask = editor predates capture v1.3: weights fall back to
        # envelopes and the block must say so instead of posing as measured.
        out = self.T["viewport_gist"].fn()
        self.assertNotIn("ERROR", out)
        self.assertIn("projected", out)
        self.assertNotIn("measured visible-pixel coverage", out)


class TestMaskChannelQueryAndMask(_E2E):
    """query_view (point / box / whole-frame - the old view_mask folded in)
    on the hit-proxy mask channel: a view shot through the viewport answers
    pixel questions from its OWN mask - zero bridge traffic, occlusion
    applied, no collision needed. Views without a mask keep the ray
    fallback."""

    def _shoot_cluttered(self):
        snap = _cluttered_snap()
        self.srv._store["R1"] = {"snapshot": snap, "org": organize(snap)}
        mock_ue_responder._mock_hitmask = _cluttered_hitmask()
        out = self.T["capture_view"].fn(annotate="off")
        self.assertNotIn("ERROR", out)
        self.bridge_ops.clear()          # anything after this is the query's

    def test_query_pixel_reads_the_mask_not_rays(self):
        self._shoot_cluttered()
        out = self.T["query_view"].fn(x=340, y=190)   # inside the chest box
        self.assertNotIn("ERROR", out)
        self.assertIn("SM_TreasureChest_A_01", out)   # asset identity
        self.assertIn("occlusion applied", out)
        self.assertIn("select_actors(['Chest_1']", out)  # 2D->3D nudge
        self.assertEqual(self.bridge_ops, [])         # answered locally

    def test_query_pixel_on_void_says_nothing(self):
        self._shoot_cluttered()
        out = self.T["query_view"].fn(x=10, y=300)    # black mask pixel
        self.assertIn("nothing", out)
        self.assertIn("sky / void", out)
        self.assertEqual(self.bridge_ops, [])

    def test_query_box_counts_every_pixel(self):
        self._shoot_cluttered()
        out = self.T["query_view"].fn(box=[300, 150, 380, 230])
        self.assertNotIn("ERROR", out)
        self.assertIn("contains", out)
        self.assertIn("100%", out)                    # chest owns its box
        self.assertIn("all 6561 pixels counted", out)  # 81x81, not a 6x6 grid
        self.assertEqual(self.bridge_ops, [])

    def test_frame_coverage_uses_per_pixel_truth(self):
        self._shoot_cluttered()
        # no x/y/box -> whole-frame coverage (the old view_mask surface)
        out = self.T["query_view"].fn(with_image=True)
        text = out[0] if isinstance(out, list) else out
        self.assertNotIn("ERROR", text)
        self.assertIn("per-pixel hit-proxy mask", text)
        self.assertIn("20.0%", text)                  # wall px share
        self.assertIn("5.0%", text)                   # chest px share
        self.assertIn("sky/void", text)
        self.assertIn("owns 0 visible pixels", text)  # debris, measured
        self.assertIn("debris", text)
        self.assertIn("_hitmask.png", text)           # the C++ id PNG reused
        self.assertIn("legend", text)
        self.assertEqual(self.bridge_ops, [])

    def test_frame_coverage_without_mask_falls_back_to_rays(self):
        snap = _cluttered_snap()
        self.srv._store["R1"] = {"snapshot": snap, "org": organize(snap)}
        out = self.T["capture_view"].fn(annotate="off")   # no mock hitmask
        self.assertNotIn("ERROR", out)
        self.bridge_ops.clear()
        out = self.T["query_view"].fn(with_image=False)
        text = out[0] if isinstance(out, list) else out
        self.assertIn("ray grid; collision geometry only", text)
        self.assertEqual([o.get("op") for o in self.bridge_ops], ["rays"])


class TestViewModeE2E(_E2E):
    def test_unknown_mode_is_hard_error(self):
        out = self.T["capture_view"].fn(view_mode="foo")
        self.assertTrue(out.startswith("ERROR"))
        self.assertIn("view_mode", out)
        self.assertEqual(self.bridge_ops, [])              # rejected pre-bridge

    def test_unlit_reports_mode_and_canonical(self):
        out = self.T["capture_view"].fn(view_mode="unlit", annotate=False)
        self.assertNotIn("ERROR", out)
        self.assertIn("view_mode: unlit", out)
        self.assertIn("canonical", out)                    # implied by unlit

    def test_wireframe_pose_notes_best_effort(self):
        out = self.T["capture_view"].fn(view_mode="wireframe", annotate=False,
                                        pose=[0.0, 0.0, 5.0, 90.0, -10.0])
        self.assertNotIn("ERROR", out)
        self.assertIn("best-effort", out)

    def test_lit_default_sends_no_view_mode(self):
        self.T["capture_view"].fn(annotate=False)
        caps = [q for q in self.bridge_ops if q.get("op") == "capture"]
        self.assertTrue(caps)
        self.assertNotIn("view_mode", caps[0])             # wire stays v1.1-clean


class TestAnnotateModeMapping(unittest.TestCase):
    """capture_view's annotate contract is a pure mapping - test it away from
    the bridge."""

    def test_canonical_modes_round_trip(self):
        for m in ("auto", "off", "focus", "layout"):
            self.assertEqual(vision_tools.annotate_mode_of(m), m)
            self.assertEqual(vision_tools.annotate_mode_of(f"  {m.upper()} "), m)

    def test_legacy_bool_keeps_v1_callers_working(self):
        self.assertEqual(vision_tools.annotate_mode_of(True), "auto")
        self.assertEqual(vision_tools.annotate_mode_of(False), "off")

    def test_unknown_never_silently_falls_back(self):
        for bad in ("disco", "on", "focused", "", None):
            self.assertIsNone(vision_tools.annotate_mode_of(bad))


class TestAnnotateModesE2E(_E2E):
    """focus vs layout over the mock responder. focus is the ground-truth path:
    the ENGINE outlines the target, so the annotator must get out of the way -
    and the target must come back as data, not only as pixels."""

    def setUp(self):
        super().setUp()
        mock_ue_responder._mock_selection = []
        mock_ue_responder._mock_hitmask = None

    def tearDown(self):
        mock_ue_responder._mock_selection = []
        mock_ue_responder._mock_hitmask = None
        super().tearDown()

    def _select_the_chest(self):
        """What op=select leaves behind; op=capture echoes it as `selected`."""
        mock_ue_responder._mock_selection = [
            {"name": "SM_TreasureChest_A_01", "label": "Chest_1",
             "class": "StaticMesh", "at": [3.0, 6.0, 0.0],
             "bound": [1.2, 0.8, 1.0]}]

    def test_unknown_mode_is_hard_error_pre_bridge(self):
        out = self.T["capture_view"].fn(annotate="disco")
        self.assertTrue(out.startswith("ERROR"))
        self.assertIn("annotate", out)
        self.assertEqual(self.bridge_ops, [])          # rejected before any op

    def test_off_draws_nothing(self):
        out = self.T["capture_view"].fn(annotate="off")
        self.assertNotIn("ERROR", out)
        self.assertNotIn("_annotated.png", out)

    def test_auto_without_a_pointer_is_layout(self):
        # no mock hitmask set = a pre-v1.3 editor: layout must say plainly why
        # there is no overlay instead of resurrecting the retired AABB collage.
        out = self.T["capture_view"].fn()
        self.assertIn("layout: no hit-proxy mask on this shot", out)
        self.assertNotIn("_layout.png", out)
        self.assertIn("projection-only (~)", out)      # honest about the fallback

    def test_auto_with_a_pointer_is_focus(self):
        self._select_the_chest()
        out = self.T["capture_view"].fn()
        self.assertIn("focus:", out)
        self.assertNotIn("layout ~", out)              # modes never blend

    def test_focus_returns_the_target_as_data_above_sees(self):
        self._select_the_chest()
        out = self.T["capture_view"].fn(annotate="focus")
        self.assertIn("focus (what you pointed at", out)
        self.assertIn("box:", out)                     # the region, not a centre
        # the whole point: a small near target must not sink under background
        # walls that saturate coverage - the focus block outranks sees.
        self.assertLess(out.index("focus (what you pointed at"),
                        out.index("sees (projected from"))

    def test_focus_highlights_the_target_and_dims_the_rest(self):
        # THE point of focus mode: no boxes at all - the target's own visible
        # pixels stay bright, everything else dims, and the dim count is
        # declared, never hidden. (debris owns 0 px and left sees, so only
        # the wall remains to dim.)
        snap = _cluttered_snap()
        self.srv._store["R1"] = {"snapshot": snap, "org": organize(snap)}
        mock_ue_responder._mock_hitmask = _cluttered_hitmask()
        self._select_the_chest()
        out = self.T["capture_view"].fn(annotate="focus")
        self.assertIn("focus: highlighted 1 target(s)", out)
        self.assertIn("1 other in-frame subjects dimmed", out)
        self.assertIn("full brightness", out)              # spotlight caption
        self.assertIn("_annotated.png", out)
        # the outline came back into the pixels via the v1.5 wire flag
        cap = [q for q in self.bridge_ops if q.get("op") == "capture"]
        self.assertTrue(cap and cap[-1].get("outline") is True)

    def test_focus_without_mask_draws_nothing_and_says_why(self):
        # no hitmask (pre-v1.3 editor): no highlight is possible - say it,
        # never resurrect a box.
        snap = _cluttered_snap()
        self.srv._store["R1"] = {"snapshot": snap, "org": organize(snap)}
        self._select_the_chest()
        out = self.T["capture_view"].fn(annotate="focus")
        self.assertIn("focus: no hit-proxy mask on this shot", out)
        self.assertNotIn("_annotated.png", out)

    def test_layout_overlays_the_mask_with_measured_stats(self):
        # the contrast case: same frame, other question - the whole frame,
        # answered by the per-pixel mask, not by a pile of loose boxes.
        snap = _cluttered_snap()
        self.srv._store["R1"] = {"snapshot": snap, "org": organize(snap)}
        mock_ue_responder._mock_hitmask = _cluttered_hitmask()
        out = self.T["capture_view"].fn(annotate="layout")
        self.assertNotIn("unboxed on purpose", out)
        self.assertIn("_layout.png", out)
        self.assertIn("one colour = one actor", out)

    def test_mask_measures_sees_reranks_and_names_the_occluded(self):
        # wall 46080/230400 px = 20%, chest 11520 = 5%; debris projects into
        # the frame but has no row -> it must LEAVE sees and be named, not sit
        # there wearing an envelope cov. This is the round-8/10 lie, fixed.
        snap = _cluttered_snap()
        self.srv._store["R1"] = {"snapshot": snap, "org": organize(snap)}
        mock_ue_responder._mock_hitmask = _cluttered_hitmask()
        out = self.T["capture_view"].fn(annotate="off")
        self.assertIn("measured from the hit-proxy mask", out)
        self.assertIn("cov:20.0%", out)
        self.assertIn("cov:5.0%", out)
        self.assertIn("0 visible pixels", out)
        self.assertIn("debris_small_c", out.split("0 visible pixels")[1])
        sees_lines = [ln for ln in out.splitlines() if " sees " in ln]
        self.assertFalse([ln for ln in sees_lines if "debris_small_c" in ln])

    def test_focus_block_reports_the_mask_tight_box_as_data(self):
        # the box lives on as DATA in the focus block (a crop/zoom needs it);
        # it is just never drawn on the image any more.
        snap = _cluttered_snap()
        self.srv._store["R1"] = {"snapshot": snap, "org": organize(snap)}
        mock_ue_responder._mock_hitmask = _cluttered_hitmask()
        self._select_the_chest()
        out = self.T["capture_view"].fn(annotate="focus")
        self.assertIn("VISIBLE pixels", out)               # measured wording
        self.assertIn("box:[300,150,380,230]", out)        # the mask-tight box
        self.assertNotIn("cyan box", out)                  # boxes are retired

    def test_focus_target_with_zero_pixels_is_called_occluded(self):
        # selected + envelope in frame + 0 px = "fully occluded", said plainly -
        # NOT "nothing is selected", NOT a phantom box.
        snap = _cluttered_snap()
        self.srv._store["R1"] = {"snapshot": snap, "org": organize(snap)}
        mock_ue_responder._mock_hitmask = _cluttered_hitmask(with_chest=False)
        self._select_the_chest()
        out = self.T["capture_view"].fn(annotate="focus")
        self.assertIn("owns 0 visible pixels here", out)
        self.assertIn("fully occluded", out)
        self.assertNotIn("nothing is selected", out)
        self.assertNotIn("_annotated.png", out)            # no phantom box drawn

    def test_focus_without_a_target_says_so_and_draws_nothing(self):
        out = self.T["capture_view"].fn(annotate="focus")
        self.assertNotIn("ERROR", out)                 # an honest note, not a failure
        self.assertIn("nothing is selected", out)
        self.assertNotIn("_annotated.png", out)

    def test_targets_point_the_editor_before_the_shot(self):
        self.T["capture_view"].fn(annotate="focus", targets=["SM_MockBox"])
        ops = [q["op"] for q in self.bridge_ops]
        self.assertEqual(ops[:2], ["select", "capture"])   # order IS the feature:
        sel = self.bridge_ops[0]                           # no outline otherwise
        self.assertEqual(sel["names"], ["SM_MockBox"])
        self.assertTrue(sel["apply"])

    def test_targets_miss_is_reported_not_swallowed(self):
        out = self.T["capture_view"].fn(annotate="focus", targets=["NoSuchThing"])
        self.assertIn("NOT found", out)
        self.assertIn("NoSuchThing", out)

    def test_focus_via_pose_admits_it_has_no_engine_outline(self):
        # the pose path renders through a scene capture, which draws neither
        # the editor selection nor hit proxies - claiming a highlight there
        # would be a lie.
        self._select_the_chest()
        out = self.T["capture_view"].fn(annotate="focus",
                                        pose=[3.0, 0.0, 1.0, 0.0, 0.0])
        self.assertIn("focus (what you pointed at", out)    # target IS in frame
        self.assertIn("renders neither the editor selection outline nor a "
                      "hit-proxy mask", out)

    def test_selected_but_out_of_frame_is_an_answer_not_a_missing_target(self):
        # camera faces south; the chest is north -> "where is it in this shot?"
        # answers "it is not in it". Reporting "nothing is selected" here would
        # send the model off to re-select what it already has selected.
        self._select_the_chest()
        out = self.T["capture_view"].fn(annotate="focus",
                                        pose=[3.0, 0.0, 1.0, 180.0, 0.0])
        self.assertIn("IS selected", out)
        self.assertIn("it is not in it", out)
        self.assertNotIn("nothing is selected", out)


class TestSemanticScopes(_E2E):
    def test_scope_validation(self):
        out = self.T["semantic_search"].fn("x", scope="galaxy")
        self.assertTrue(out.startswith("ERROR"))
        self.assertIn("scope", out)

    def test_library_scope_skips_scene_join(self):
        out = self.T["semantic_search"].fn("钟楼", top_k=3, scope="library")
        self.assertNotIn("ERROR", out)
        self.assertIn("scope:library", " ".join(out.split()))
        self.assertIn("bell_tower01", out)
        self.assertIn("NOT checked", out)
        sweeps = [q for q in self.bridge_ops
                  if q.get("class") == "*" or q.get("name") == "*"]
        self.assertEqual(sweeps, [])                       # no inventory build

    def test_world_scope_ranks_atlas_cells(self):
        self.srv._atlas.write_at(8.0, 8.0, "img", [1.0, 0.0, 0.0], "fgclip2@test",
                                 {"gid": "G1", "top": [["SM_Chest", 0.2]],
                                  "pose": [8.0, 8.0, 2.0, 0.0, 0.0]})
        self.srv._atlas.write_at(200.0, 8.0, "agg", [0.0, 1.0, 0.0],
                                 "fgclip2@test", {"gid": "G2"})
        out = self.T["semantic_search"].fn("宝箱", top_k=2, scope="world")
        self.assertNotIn("ERROR", out)
        sq = " ".join(out.split())
        self.assertIn("scope:world", sq)
        self.assertIn("cell(0,0,0)", sq)                   # best cell first
        self.assertIn("SM_Chest", out)                     # meta top shown
        self.assertIn("fly_to", out)

    def test_world_scope_empty_atlas_guides(self):
        out = self.T["semantic_search"].fn("宝箱", scope="world")
        self.assertNotIn("ERROR", out)
        self.assertIn("viewport_gist", out)


class TestFocusVerifyE2E(_E2E):
    """focus_on_asset occlusion channel end to end: multi-sample ring
    prefilter -> land -> hit-proxy mask verdict -> retry/settle/degrade;
    plus the manual fly_to occlusion heads-up (the 07-18 wall shot)."""

    def setUp(self):
        super().setUp()
        from mcp_server import nav_tools
        self.nav = nav_tools
        nav_tools._last_target.clear()
        mock_ue_responder._mock_selection = []

    def _hm(self, px):
        total = 100000
        return {"ms_proxy_pass": 1.0, "ms_cpu": 2.0, "px_total": total,
                "px_actor": px, "px_ism_instance": 0, "px_null": total - px,
                "px_other_proxy": 0, "actors_distinct": 1,
                "ism_instances_distinct": 0,
                "actors": [{"actor": "SM_MockBox_2", "asset": "SM_MockBox",
                            "px": px, "box": [10, 10, 60, 60],
                            "c": [35.0, 35.0], "pos": [6.0, 0.0, 1.0],
                            "color": "#804040"}]}

    def _ops(self, op):
        return [q for q in self.bridge_ops if q.get("op") == op]

    def test_focus_verifies_with_mask_and_reports_share(self):
        mock_ue_responder._mock_hitmask = self._hm(5000)     # 5% of the frame
        out = self.T["focus_on_asset"].fn(name="SM_MockBox")
        self.assertNotIn("ERROR", out)
        self.assertIn("visibility", out)
        self.assertIn("5.0% of frame", out)
        self.assertIn("mask-measured", out)
        rings = self._ops("los_ring")
        self.assertEqual(len(rings), 1)
        self.assertEqual(rings[0].get("samples"), self.nav.LOS_SAMPLES)
        self.assertEqual(rings[0].get("bound"), [2.0, 2.0, 2.0])
        caps = self._ops("capture")
        self.assertEqual(len(caps), 1)                       # bar met on shot 1
        self.assertTrue(caps[0].get("hitmask"))
        self.assertEqual(caps[0].get("width"), self.nav.VERIFY_WIDTH)

    def test_focus_low_visibility_retries_settles_and_warns(self):
        mock_ue_responder._mock_hitmask = self._hm(100)      # 0.1% everywhere
        out = self.T["focus_on_asset"].fn(name="SM_MockBox")
        self.assertNotIn("ERROR", out)
        squeezed = " ".join(out.split())
        self.assertIn("LOW", squeezed)
        self.assertIn("WARNING: target largely hidden", squeezed)
        self.assertIn("xray=true", squeezed)
        self.assertIn("occlusion='allow'", squeezed)
        self.assertEqual(len(self._ops("capture")), 2)       # tried an alternate
        self.assertEqual(len(self._ops("fly_to")), 3)        # land + alt + settle back

    def test_focus_occlusion_allow_skips_probe_and_verify(self):
        mock_ue_responder._mock_hitmask = self._hm(5000)
        out = self.T["focus_on_asset"].fn(name="SM_MockBox", occlusion="allow")
        self.assertNotIn("ERROR", out)
        self.assertIn("occlusion='allow'", out)
        self.assertEqual(self._ops("los_ring"), [])
        self.assertEqual(self._ops("capture"), [])

    def test_focus_rejects_unknown_occlusion_value(self):
        out = self.T["focus_on_asset"].fn(name="SM_MockBox", occlusion="foo")
        self.assertTrue(out.startswith("ERROR"))
        self.assertIn("avoid", out)
        self.assertIn("allow", out)
        self.assertEqual(self.bridge_ops, [])                # rejected pre-wire

    def test_focus_finds_an_exact_actor_name(self):
        mock_ue_responder._mock_hitmask = self._hm(5000)
        out = self.T["focus_on_asset"].fn(name="SM_Vault_B")
        self.assertNotIn("ERROR", out)
        self.assertIn("SM_Vault_B", out)                     # pinned THAT instance

    def test_manual_fly_warns_when_selected_target_blocked(self):
        self.T["select_actors"].fn(names=["SM_MockBox_2"])
        out = self.T["fly_to"].fn(coord=[6.0, 0.0, -8.0],
                                  look_at=[6.0, 0.0, 2.0])
        squeezed = " ".join(out.split())
        self.assertIn("heads-up", squeezed)
        self.assertIn("sight-lines clear", squeezed)
        self.assertIn("focus_on_asset", squeezed)            # the way out is named
        self.assertEqual(len(self._ops("los_ring")), 1)

    def test_manual_fly_stays_silent_when_view_clear(self):
        self.T["select_actors"].fn(names=["SM_MockBox_2"])
        out = self.T["fly_to"].fn(coord=[12.0, 0.0, 3.0],
                                  look_at=[6.0, 0.0, 2.0])
        self.assertNotIn("ERROR", out)
        self.assertNotIn("heads-up", out)

    def test_manual_fly_without_selection_probes_nothing(self):
        out = self.T["fly_to"].fn(coord=[12.0, 0.0, 3.0])
        self.assertNotIn("heads-up", out)
        self.assertEqual(self._ops("los_ring"), [])


if __name__ == "__main__":
    unittest.main()
