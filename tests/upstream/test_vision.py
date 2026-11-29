"""Vision extension tests: geom2d, terrainform (V0), camera math + view text
(V1/V2), mock responder ops, and the Pillow baselines (skipped without PIL)."""

from __future__ import annotations

import json
import math
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from gsdl import encoder as enc
from gsdl import geom2d
from gsdl import terrainform as tf
from gsdl import viewblocks as vb
from gsdl.clustering import organize
from gsdl.model import (Group, Instance, RegionInfo, Snapshot, Terrain,
                        from_probe_json)
from mcp_server import viewkit
from tools.mock_ue_responder import answer

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "office_probe.json"


def office_snapshot() -> Snapshot:
    return from_probe_json(json.loads(FIXTURE.read_text(encoding="utf-8")))


def make_terrain(fn, n=32, cell=2.0) -> Terrain:
    heights = [[fn(r, c) for c in range(n)] for r in range(n)]
    vals = [v for row in heights for v in row]
    return Terrain(present=True, origin=(0.0, 0.0), cell=cell, ncols=n, nrows=n,
                   heights=heights, z_min=min(vals), z_max=max(vals),
                   valid_fraction=1.0)


class TestGeom2d(unittest.TestCase):
    def test_dp_straight_line_collapses(self):
        pts = [(float(i), 0.0) for i in range(20)]
        self.assertEqual(len(geom2d.douglas_peucker(pts, 0.1)), 2)

    def test_dp_keeps_corner(self):
        pts = [(0.0, 0.0), (5.0, 0.0), (5.0, 5.0)]
        self.assertEqual(len(geom2d.douglas_peucker(pts, 0.1)), 3)

    def test_resample_and_normalize(self):
        ys = geom2d.resample_1d([0.0, 1.0], [0.0, 10.0], 5)
        self.assertEqual(len(ys), 5)
        self.assertAlmostEqual(ys[2], 5.0, places=6)
        z = geom2d.normalize_series([1.0, 2.0, 3.0])
        self.assertAlmostEqual(sum(z), 0.0, places=9)
        self.assertEqual(geom2d.normalize_series([2.0, 2.0]), [0.0, 0.0])


class TestTerrainForm(unittest.TestCase):
    def test_flat_grid_no_features(self):
        form = tf.extract_form(make_terrain(lambda r, c: 0.0))
        self.assertEqual(form.lines, [])
        self.assertEqual(form.points, [])

    def test_diagonal_ridge_direction(self):
        # crest along r == c: +X+Y diagonal -> NE<->SW
        form = tf.extract_form(make_terrain(
            lambda r, c: 10.0 - 0.9 * abs(c - r) / math.sqrt(2.0)))
        self.assertGreaterEqual(len(form.ridges), 1)
        self.assertEqual(set(form.ridges[0].bearing), {"NE", "SW"})
        self.assertGreater(form.ridges[0].length, 20.0)

    def test_gaussian_bump_is_a_peak(self):
        form = tf.extract_form(make_terrain(
            lambda r, c: 6.0 * math.exp(-((r - 16) ** 2 + (c - 16) ** 2) / 18.0)))
        peaks = [p for p in form.points if p.kind == "peak"]
        self.assertGreaterEqual(len(peaks), 1)
        self.assertAlmostEqual(peaks[0].x, 32.0, delta=4.0)
        self.assertAlmostEqual(peaks[0].y, 32.0, delta=4.0)

    def test_trench_is_a_valley(self):
        form = tf.extract_form(make_terrain(
            lambda r, c: 0.9 * abs(c - 16)))  # V-profile along +Y
        self.assertGreaterEqual(len(form.valleys), 1)


class TestCameraMath(unittest.TestCase):
    CAM = vb.Camera(pos=(0.0, 0.0, 0.0), yaw=0.0, pitch=0.0, fov_h=90.0,
                    width=800, height=800)

    def test_forward_point_is_screen_center(self):
        px, py, depth = self.CAM.world_to_screen((10.0, 0.0, 0.0))
        self.assertAlmostEqual(px, 400.0, places=4)
        self.assertAlmostEqual(py, 400.0, places=4)
        self.assertAlmostEqual(depth, 10.0, places=6)

    def test_fov_edge(self):
        px, _, _ = self.CAM.world_to_screen((10.0, 10.0, 0.0))  # 45deg right
        self.assertAlmostEqual(px, 800.0, places=3)

    def test_behind_camera_is_none(self):
        self.assertIsNone(self.CAM.world_to_screen((-5.0, 0.0, 0.0)))

    def test_screen_dir_roundtrip(self):
        cam = vb.Camera(pos=(3.0, -2.0, 1.7), yaw=137.0, pitch=-12.0,
                        fov_h=90.0, width=1280, height=720)
        for target in ((123.0, 77.0), (640.0, 360.0), (1200.0, 700.0)):
            d = cam.screen_to_dir(*target)
            p = (cam.pos[0] + d[0] * 10, cam.pos[1] + d[1] * 10, cam.pos[2] + d[2] * 10)
            px, py, _ = cam.world_to_screen(p)
            self.assertAlmostEqual(px, target[0], delta=0.5)
            self.assertAlmostEqual(py, target[1], delta=0.5)


class TestViewSubjects(unittest.TestCase):
    def setUp(self):
        self.snap = office_snapshot()
        self.org = organize(self.snap)

    def test_visible_subjects_sees_a_target(self):
        m = self.snap.groups[0].instances[0]
        cam = vb.Camera(pos=(m.x - 8.0, m.y, m.z_bottom + 1.5), yaw=0.0,
                        pitch=0.0, fov_h=90.0, width=1280, height=720)
        seen = vb.visible_subjects(cam, self.org)
        self.assertTrue(seen)
        self.assertTrue(all(v.cov > 0 for v in seen))
        self.assertEqual(seen, sorted(seen, key=lambda v: -v.cov))

    def test_map_hit_finds_member(self):
        g = self.snap.groups[0]
        m = g.instances[0]
        t = vb.map_hit(self.org, g.short, "", (m.x, m.y, m.z_bottom))
        self.assertIsNotNone(t)
        self.assertLessEqual(t.gap, 0.05)
        self.assertIn(t.subject, self.org.by_name)

    def test_map_hit_terrain_passthrough(self):
        t = vb.map_hit(self.org, "terrain", "", (0, 0, 0))
        self.assertEqual(t.subject, "terrain")

    def test_hit_subject_text_unmapped(self):
        name, comment = vb.hit_subject_text(self.org, {
            "hit": True, "short": "SM_NotInRegion", "class": "StaticMesh",
            "pos": [0, 0, 0], "actor": "Weird_7"})
        self.assertTrue(name)
        self.assertIn("unmapped", comment)


class TestSkylineText(unittest.TestCase):
    def test_block_contents(self):
        sky = vb.SkylineData(bearings=[0.0, 90.0, 180.0, 270.0],
                             elevs=[5.0, 10.0, None, 3.0],
                             who=["terrain", "SM_Rock", None, "terrain"])
        text = vb.build_skyline_block("V1", sky, -20.0, "R1", "skyline(test)")
        squeezed = " ".join(text.split())
        self.assertIn("]deg#", squeezed)
        self.assertIn("sky_gap", squeezed)
        self.assertIn("skyline_peak", squeezed)
        self.assertIn("dir:E", squeezed)  # peak at bearing 90


class TestEncoderVision(unittest.TestCase):
    def test_ridge_line_reaches_gsdl_text(self):
        snap = office_snapshot()
        snap.terrain = make_terrain(
            lambda r, c: 10.0 - 0.9 * abs(c - r) / math.sqrt(2.0))
        text = enc.encode(snap, level="LoD2")
        self.assertIn("ridge_line", text)
        self.assertIn("]m#", " ".join(text.split()))

    def test_explicit_lod3_bypasses_valve(self):
        insts = []
        g = Group(asset="/Game/M/SM_Box.SM_Box", short="SM_Box", cls="StaticMesh",
                  mesh_size=(1.0, 1.0, 1.0), n_total=450)
        for i in range(450):
            g.instances.append(Instance(x=float(i % 30), y=float(i // 30),
                                        z_bottom=0.0, yaw=0.0,
                                        sx=1.0, sy=1.0, sz=1.0, group=g))
        snap = Snapshot(region_id="RT", region=RegionInfo(bbox=(0, 0, 30, 16), area_m2=480),
                        groups=[g], total_instances=450, truncated=False,
                        sample_fraction=1.0, terrain=Terrain(present=False),
                        viewpoint=None)
        text = enc.encode(snap, level="LoD3")
        self.assertIn("pose", text)                       # per-instance data kept
        self.assertIn("explicit LoD3", text)              # annotated, not degraded
        lod2 = enc.encode(snap, level="LoD2")
        self.assertNotIn("explicit LoD3", lod2)


class TestMockResponderOps(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.exchange = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _req(self, query):
        return {"schema_version": 1, "request_id": "t", "region_id": "V1",
                "query": query}

    def test_capture_writes_png(self):
        r = answer(self._req({"op": "capture", "width": 64, "image_name": "V1"}),
                   {}, self.exchange)
        self.assertEqual(r["status"], "ok")
        p = Path(r["image_path"])
        self.assertTrue(p.is_file())
        self.assertEqual(p.read_bytes()[:4], b"\x89PNG")
        self.assertEqual(r["camera"]["width"], 64)

    def test_rays_hit_box_ground_and_sky(self):
        r = answer(self._req({"op": "rays", "origin": [0, 0, 2],
                              "dirs": [[1, 0, -0.2], [0, 1, -1], [0, 0, 1]],
                              "max_dist": 100}), {}, self.exchange)
        hits = r["hits"]
        self.assertEqual(hits[0]["short"], "SM_MockBox")
        self.assertEqual(hits[1]["short"], "terrain")
        self.assertFalse(hits[2]["hit"])

    def test_skyline_columns(self):
        r = answer(self._req({"op": "skyline", "columns": 60}), {}, self.exchange)
        cols = r["columns"]
        self.assertEqual(len(cols), 60)
        best = max(cols, key=lambda c: c["elev"])
        self.assertAlmostEqual(best["az"], 90.0, delta=10.0)
        sky = vb.skyline_from_wire(r)
        self.assertAlmostEqual(
            sky.bearings[cols.index(best)], (90.0 - best["az"]) % 360.0, places=3)


@unittest.skipUnless(viewkit.PIL_OK, "pillow not installed")
class TestPillowBaselines(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_ref_skyline_step_image(self):
        from PIL import Image
        img = Image.new("L", (64, 64), 220)          # bright sky
        for y in range(30, 64):                       # dark ground below row 30
            for x in range(64):
                img.putpixel((x, y), 40)
        p = self.dir / "ref.png"
        img.save(p)
        pts = viewkit.ref_skyline(str(p), columns=32)
        self.assertTrue(pts)
        mean_elev = sum(e for _, e in pts) / len(pts)
        self.assertAlmostEqual(mean_elev, 1.0 - 30.0 / 63.0, delta=0.15)

    def test_annotate_and_mask(self):
        from PIL import Image
        base = self.dir / "cap.png"
        Image.new("RGB", (320, 180), (30, 40, 50)).save(base)
        mask = self.dir / "cap_hitmask.png"
        m = Image.new("RGB", (320, 180), (0, 0, 0))
        for x in range(10, 100):
            for y in range(10, 80):
                m.putpixel((x, y), (200, 100, 100))
        m.save(mask)
        out = self.dir / "cap_annotated.png"
        size = viewkit.focus_highlight(str(base), str(mask), str(out), 320,
                                       [("desk", [(200, 100, 100)], 55.0, 45.0)])
        self.assertIsNotNone(size)
        self.assertTrue(out.is_file())
        legend = viewkit.colorize_mask([["a", None], [None, "b"]],
                                       str(self.dir / "mask.png"))
        self.assertEqual(set(legend), {"a", "b"})
        self.assertTrue((self.dir / "mask.png").is_file())


class TestPickBlockSelectHint(unittest.TestCase):
    """R33/Phase A: a query_view hit closes the 2D->3D loop in band - the hint
    must suggest a key op=select can actually match (the wire actor name),
    never the cooked display name with its .N instance suffix."""

    def test_hit_suggests_select_actors_with_actor_name(self):
        hit = {"hit": True, "pos": [12.98, 2.46, 1.73], "dist": 3.2,
               "actor": "SM_Wall_Archway_3x6_7", "short": "wall_archway_3x6",
               "class": "StaticMesh"}
        text = vb.build_pick_block("V9", "R1", [((512, 259), hit)], None,
                                   "query_view -> V9")
        squeezed = " ".join(text.split())
        self.assertIn("select_actors(['SM_Wall_Archway_3x6_7'])", squeezed)
        self.assertIn("focus_on_asset('SM_Wall_Archway_3x6_7')", squeezed)
        self.assertIn("2D->3D", squeezed)

    def test_miss_emits_no_select_hint(self):
        text = vb.build_pick_block("V9", "R1", [((10, 10), {"hit": False})],
                                   None, "query_view -> V9")
        self.assertNotIn("select_actors", text)


class TestMockDeixisOps(unittest.TestCase):
    """The mock responder mirrors the op=select / op=los_ring contract so the
    focus_on_asset chain can run without an editor."""

    def _ask(self, query):
        return answer({"request_id": "t", "query": query}, {})

    def test_select_resolves_asset_short_and_applies(self):
        r = self._ask({"op": "select", "names": ["SM_MockBox"],
                       "at": [6.0, 0.0, 1.0], "limit": 1, "apply": True})
        self.assertEqual(r["mode"], "applied")
        self.assertEqual(r["actors"][0]["actor"], "SM_MockBox_2")
        self.assertIn("bound", r["actors"][0])
        cur = self._ask({"op": "select"})
        self.assertEqual(cur["mode"], "current")
        self.assertEqual(cur["selection_total"], 1)
        cleared = self._ask({"op": "select", "names": [], "apply": True})
        self.assertEqual(cleared["selection_total"], 0)

    def test_select_reports_not_found(self):
        r = self._ask({"op": "select", "names": ["nonesuch_xyz"], "apply": False})
        self.assertEqual(r["mode"], "resolved")
        self.assertEqual(r.get("not_found"), ["nonesuch_xyz"])

    def test_select_at_is_authoritative_over_label_hijack(self):
        # SM_Vault_A (label == "SM_Vault") is FAR from at; SM_Vault_B is NEAR.
        # The exact-label match must not win over the nearer asset match.
        r = self._ask({"op": "select", "names": ["SM_Vault"],
                       "at": [410.0, 400.0, 0.0], "limit": 1, "apply": False})
        self.assertEqual(r["actors"][0]["actor"], "SM_Vault_B")

    def test_select_exact_actor_name_wins_regardless_of_at(self):
        # an exact actor name is unique - `at` must not pull it to a neighbour
        r = self._ask({"op": "select", "names": ["SM_Vault_A"],
                       "at": [410.0, 400.0, 0.0], "apply": False})
        self.assertEqual(r["actors"][0]["actor"], "SM_Vault_A")

    def test_find_hit_carries_unique_actor_name(self):
        r = self._ask({"op": "find", "class": "SM_Vault", "anchor": [410.0, 400.0]})
        # nearest to the anchor is SM_Vault_B; the hit names the exact actor
        self.assertEqual(r["hits"][0]["name"], "SM_Vault")
        self.assertEqual(r["hits"][0]["actor"], "SM_Vault_B")

    def test_los_ring_blocked_behind_mock_box(self):
        # target east of the box, candidate west of it: the segment crosses
        # the SM_MockBox slab (x 5..7, y -1..1, z 0..2) -> blocked; a candidate
        # on the open side stays clear.
        r = self._ask({"op": "los_ring", "target": [8.0, 0.0, 1.0],
                       "candidates": [[2.0, 0.0, 1.0], [12.0, 0.0, 1.0]]})
        self.assertEqual(r["clear_count"], 1)
        blocked, clear = r["results"][0], r["results"][1]
        self.assertFalse(blocked["clear"])
        self.assertEqual(blocked["blocker"], "SM_MockBox")
        self.assertLess(blocked["clear_dist"], blocked["dist"])
        self.assertTrue(clear["clear"])

    def test_los_ring_ignore_removes_the_target_itself(self):
        r = self._ask({"op": "los_ring", "target": [8.0, 0.0, 1.0],
                       "candidates": [[2.0, 0.0, 1.0]],
                       "ignore": ["SM_MockBox"]})
        self.assertTrue(r["results"][0]["clear"])


class TestXrayCapture(unittest.TestCase):
    """Phase A': the capture op hides camera->target occluders and reports
    them; the cook folds that into the view notes so `sees` stays honest."""

    def _cap(self, extra, exchange):
        req = {"request_id": "t", "query": dict({"op": "capture",
               "image_name": "V", "width": 320}, **extra)}
        return answer(req, {}, exchange)

    def test_mock_reports_hidden_occluder(self):
        with tempfile.TemporaryDirectory() as d:
            # camera at mock origin [3,-2,1.7]; target on the far side of the
            # SM_MockBox slab (x5..7) -> the box is the occluder.
            r = self._cap({"xray": True, "xray_target": [9.0, 0.0, 1.0]}, Path(d))
            self.assertTrue(r["xray"])
            self.assertEqual(r["xray_hidden"], ["SM_MockBox"])

    def test_mock_no_target_notes_it(self):
        with tempfile.TemporaryDirectory() as d:
            r = self._cap({"xray": True}, Path(d))
            self.assertTrue(r["xray"])
            self.assertIn("xray_note", r)

    def test_cook_note_reconciles_with_sees(self):
        from mcp_server.vision_tools import _append_xray_notes
        notes: list = []
        _append_xray_notes(notes, {"xray": True, "xray_hidden": ["SM_Wall_6x6",
                                   "wall_archway"], "xray_hidden_count": 2})
        joined = " ".join(notes)
        self.assertIn("SM_Wall_6x6", joined)
        self.assertIn("sees", joined)          # tells the model to reconcile
        self.assertIn("2 occluder", joined)

    def test_cook_note_no_target(self):
        from mcp_server.vision_tools import _append_xray_notes
        notes: list = []
        _append_xray_notes(notes, {"xray": True,
                                   "xray_note": "no reveal target - select first"})
        self.assertIn("no reveal target", " ".join(notes))

    def test_cook_note_absent_when_not_xray(self):
        from mcp_server.vision_tools import _append_xray_notes
        notes: list = []
        _append_xray_notes(notes, {"source": "viewport"})
        self.assertEqual(notes, [])

    def test_mock_canonical_echoes_flag(self):
        with tempfile.TemporaryDirectory() as d:
            req = {"request_id": "t", "query": {"op": "capture",
                   "image_name": "V", "width": 320, "canonical": True}}
            r = answer(req, {}, Path(d))
            self.assertTrue(r["canonical"])


class TestCaptureDiskNames(unittest.TestCase):
    """On-disk capture names are session-unique and captures/ is pruned to a
    byte budget. Ids restart from 1 per MCP process, so bare-id file names
    collided across restarts: a NEW session's V1.png overwrote an OLD one's,
    and debug-panel history rows silently re-pointed at the new pixels."""

    def test_disk_stem_is_stamped_and_wire_safe(self):
        from mcp_server import vision_tools as vt
        stem = vt.disk_stem("V7")
        self.assertRegex(stem, r"^V7-\d{8}-\d{6}-\d+$")
        # the C++ side sanitizes image_name to [alnum_-]: the stem must
        # survive that untouched or path and wire name would diverge
        self.assertTrue(all(c.isalnum() or c in "_-" for c in stem))
        self.assertEqual(stem, vt.disk_stem("V7"))  # stable within a process

    def test_raw_capture_sends_stamped_name(self):
        from mcp_server import vision_tools as vt
        sent: dict = {}

        class _Bridge:
            def __init__(self, d): self.exchange_dir = d

            def request(self, query, tag):
                sent.update(query)
                return {"status": "ok", "image_path": "x.png"}

        class _Server:
            pass

        with tempfile.TemporaryDirectory() as d:
            srv = _Server()
            srv._bridge = _Bridge(d)
            vt.raw_capture(srv, "V9", width=64)
        self.assertRegex(sent["image_name"], r"^V9-\d{8}-\d{6}-\d+$")

    def test_prune_drops_oldest_beyond_budget(self):
        import os
        from mcp_server import vision_tools as vt
        with tempfile.TemporaryDirectory() as d:
            cap = Path(d)
            for i in range(5):
                p = cap / f"V{i}-x.png"
                p.write_bytes(b"p" * 100)
                os.utime(p, (1000 + i, 1000 + i))
            keep = cap / "notes.txt"  # non-png: never touched
            keep.write_text("x")
            old = vt._CAPTURES_BUDGET_BYTES
            vt._CAPTURES_BUDGET_BYTES = 250
            try:
                vt.prune_captures(cap)
            finally:
                vt._CAPTURES_BUDGET_BYTES = old
            left = sorted(q.name for q in cap.glob("*.png"))
            self.assertEqual(left, ["V3-x.png", "V4-x.png"])  # newest 2 fit
            self.assertTrue(keep.exists())

    def test_prune_noop_under_budget_and_on_missing_dir(self):
        from mcp_server import vision_tools as vt
        with tempfile.TemporaryDirectory() as d:
            cap = Path(d)
            (cap / "a.png").write_bytes(b"x")
            vt.prune_captures(cap)             # far under budget: untouched
            self.assertTrue((cap / "a.png").exists())
            vt.prune_captures(cap / "missing")  # absent dir: must not raise


if __name__ == "__main__":
    unittest.main()
