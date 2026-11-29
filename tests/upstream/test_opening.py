"""find_opening (negative-space cave-mouth finder): pure helpers pinned.

Geometry, scoring gates, wrap-aware escape-sector extraction, opening
synthesis (bearing/throat/width/rim/beyond), the two cooks, and the batch
`rays` contract of the mock responder. No editor needed.
"""

from __future__ import annotations

import math
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mcp_server import opening_tools as ot
from tools.mock_ue_responder import answer


def _req(query):
    return {"schema_version": 1, "request_id": "t", "region_id": "O1",
            "query": query}


def _row(dist, short="SM_Rock"):
    if dist is None:
        return {"hit": False}
    return {"hit": True, "dist": dist, "short": short, "actor": short,
            "class": "StaticMesh"}


def _ring(dists_by_bearing, short_by_bearing=None):
    """FINE_AZ rows from {bearing: dist}; unlisted bearings -> 8m wall."""
    rows = []
    for i in range(ot.FINE_AZ):
        brg = 360.0 * i / ot.FINE_AZ
        d = dists_by_bearing.get(brg, 8.0)
        who = (short_by_bearing or {}).get(brg, "SM_Rock")
        rows.append(_row(d, who))
    return rows


class TestDirs(unittest.TestCase):
    def test_bearing_dir_compass(self):
        # N=+Y, E=+X (probe contract); pitch tilts +Z
        n = ot.bearing_dir(0.0)
        e = ot.bearing_dir(90.0)
        up = ot.bearing_dir(0.0, 90.0)
        self.assertAlmostEqual(n[1], 1.0, places=6)
        self.assertAlmostEqual(n[0], 0.0, places=6)
        self.assertAlmostEqual(e[0], 1.0, places=6)
        self.assertAlmostEqual(up[2], 1.0, places=6)

    def test_ring_dirs_unit_and_order(self):
        dirs = ot.ring_dirs(8)
        self.assertEqual(len(dirs), 8)
        for d in dirs:
            self.assertAlmostEqual(math.sqrt(sum(v * v for v in d)), 1.0, places=6)
        # index 2 of 8 -> bearing 90 -> +X
        self.assertAlmostEqual(dirs[2][0], 1.0, places=6)

    def test_coarse_and_fine_shapes(self):
        self.assertEqual(len(ot.coarse_dirs()), ot.COARSE_AZ + 2)
        self.assertEqual(len(ot.fine_dirs()),
                         len(ot.FINE_PITCHES) * ot.FINE_AZ + 2)
        self.assertEqual(ot.fine_dirs()[-2], [0.0, 0.0, 1.0])

    def test_grid_points_respects_ray_budget(self):
        pts = ot.grid_points(0.0, 0.0, 60.0, lambda x, y: 0.0)
        self.assertGreater(len(pts), 50)
        self.assertLessEqual(len(pts) * len(ot.coarse_dirs()), ot.MAX_BATCH_RAYS)
        # all inside the circle, at the two z levels
        for x, y, z in pts:
            self.assertLessEqual(x * x + y * y, 60.0 * 60.0 + 1e-6)
            self.assertIn(round(z, 2), [round(v, 2) for v in ot.Z_LEVELS])


class TestScoring(unittest.TestCase):
    def _dists(self, az, up=4.0, down=2.0):
        return list(az) + [up, down]

    def test_cavity_point_is_interior(self):
        # 14 walls at ~6m, 2 escapes; roofed and floored (step-0 cave profile)
        az = [6.0] * 14 + [None, 40.0]
        s = ot.score_point(self._dists(az))
        self.assertTrue(ot.is_interior(s))
        self.assertEqual(s["escapes"], 2)
        self.assertAlmostEqual(s["enclosure"], 14 / 16)

    def test_open_field_is_not_interior(self):
        az = [None] * 12 + [30.0] * 4
        s = ot.score_point(self._dists(az, up=None))
        self.assertFalse(ot.is_interior(s))
        self.assertLess(s["enclosure"], ot.ENCLOSED_MIN)

    def test_roofless_courtyard_is_not_interior(self):
        az = [5.0] * 15 + [None]
        s = ot.score_point(self._dists(az, up=None))
        self.assertFalse(ot.is_interior(s))
        self.assertFalse(s["roof"])
        self.assertGreaterEqual(s["enclosure"], ot.ENCLOSED_MIN)

    def test_sealed_void_is_not_interior(self):
        az = [5.0] * 16
        s = ot.score_point(self._dists(az))
        self.assertFalse(ot.is_interior(s))
        self.assertEqual(s["escapes"], 0)

    def test_hovering_over_drop_fails_floor_gate(self):
        az = [6.0] * 14 + [None, None]
        s = ot.score_point(self._dists(az, down=25.0))
        self.assertFalse(ot.is_interior(s))

    def test_ankle_height_furniture_gap_is_not_a_cave(self):
        # live regression (Demonstration map): a point 5cm over the floor,
        # wedged among mushroom stems (clearance 0.71m), scored 94% enclosed
        # and cooked the gaps between props into 0.5m "mouths"
        az = [0.71, 0.9, 1.1, 0.8, 1.4, 0.75, 1.0, 0.9] * 2
        s = ot.score_point(self._dists(az[:14] + [None, None], up=7.8, down=0.05))
        self.assertFalse(ot.is_interior(s))
        self.assertLess(s["clearance"], ot.MIN_CLEARANCE_M)

    def test_valley_between_rock_masses_is_not_a_cave(self):
        # live regression (Demonstration map): a roomy bowl walled by cliffs
        # 25-45m out under a 30m canopy scored 94% enclosed because the
        # adaptive gate inflated with the room; walls must be NEAR to enclose
        az = [30.0, 40.0, 25.0, 35.0, 45.0, 28.0, 33.0, 38.0] * 2
        s = ot.score_point(self._dists(az, up=29.7, down=2.0))
        self.assertFalse(ot.is_interior(s))
        self.assertLess(s["enclosure"], ot.ENCLOSED_MIN)   # scenery, not walls
        self.assertFalse(s["roof"])                        # 30m canopy != roof
        # same shell compressed to cave scale IS interior
        s2 = ot.score_point(self._dists([d / 4 for d in az[:14]] + [None, 40.0],
                                        up=5.0, down=2.5))
        self.assertTrue(ot.is_interior(s2))

    def test_far_gate_adapts_and_clamps(self):
        self.assertEqual(ot.far_gate([]), ot.FAR_CLAMP[0])
        self.assertAlmostEqual(ot.far_gate([8.0] * 9), 28.0)   # 3.5 x 8
        self.assertEqual(ot.far_gate([1.0] * 9), ot.FAR_CLAMP[0])   # clamped up
        self.assertEqual(ot.far_gate([100.0] * 9), ot.FAR_CLAMP[1])  # clamped down

    def test_rank_prefers_enclosed_then_roomy(self):
        tight = ot.score_point(self._dists([0.3] * 15 + [None]))
        roomy = ot.score_point(self._dists([5.0] * 15 + [None]))
        self.assertGreater(ot.rank_key(roomy), ot.rank_key(tight))

    def test_select_interior_deixis_beats_tighter_side_pocket(self):
        # live regression (Demonstration map): rank-by-enclosure kept sliding
        # to a 94% broom closet two rooms south of the anchored chamber (87%)
        chamber = ot.score_point(self._dists([6.0] * 14 + [None, None]))
        closet = ot.score_point(self._dists([4.0] * 15 + [None]))
        interior = [(closet, [-6.0, 20.0, 1.4]), (chamber, [-4.0, 28.0, 2.5])]
        s, p = ot.select_interior(interior, -4.0, 28.0)
        self.assertEqual(p, [-4.0, 28.0, 2.5])   # the pointed-at chamber wins
        # equally near (within the metre bucket): higher enclosure wins
        near_a = (chamber, [0.0, 0.4, 1.0])
        near_b = (closet, [0.4, 0.0, 1.0])
        s2, p2 = ot.select_interior([near_a, near_b], 0.0, 0.0)
        self.assertEqual(p2, [0.4, 0.0, 1.0])


class TestEscapeRuns(unittest.TestCase):
    def test_single_run(self):
        ds = [5.0] * 10
        ds[3] = None
        ds[4] = 90.0
        runs = ot.escape_runs(ds, 20.0)
        self.assertEqual(runs, [(3, 2)])

    def test_wraparound_run_is_one_sector(self):
        # escapes at indices 9, 0, 1 -> one run of 3 starting at 9
        ds = [None, 80.0] + [5.0] * 7 + [None]
        runs = ot.escape_runs(ds, 20.0)
        self.assertEqual(runs, [(9, 3)])

    def test_all_open_and_all_walled(self):
        self.assertEqual(ot.escape_runs([None] * 6, 20.0), [(0, 6)])
        self.assertEqual(ot.escape_runs([3.0] * 6, 20.0), [])

    def test_two_mouths_stay_separate(self):
        ds = [5.0] * 12
        ds[2] = None
        ds[3] = None
        ds[8] = 70.0
        runs = sorted(ot.escape_runs(ds, 20.0))
        self.assertEqual(runs, [(2, 2), (8, 1)])


class TestAnalyzeOpenings(unittest.TestCase):
    def _bands(self, p0):
        """All non-zero pitch bands solid rock at 8m; p0 as given."""
        return {p: (_ring({}) if p != 0.0 else p0) for p in ot.FINE_PITCHES}

    def test_south_notch_full_synthesis(self):
        # step-0 south mouth, replayed: shell median 8m -> escape gate 28m.
        # 165 (27.2m) is a GREY edge column - a far hit just under the gate -
        # so the run is 168..177 (12 deg); the rim walk must skip past it to
        # the real shell at 162 (5.8m), giving throat (5.8+12.6)/2 = 9.2.
        esc = {165.0: 27.2, 168.0: 66.8, 171.0: 35.3, 174.0: 33.5, 177.0: 38.2}
        who = {168.0: "SM_EntryTotem", 162.0: "SM_Cliff_02", 180.0: "SM_Cliff_06"}
        p0 = _ring({**esc, 162.0: 5.8, 180.0: 12.6}, who)
        out = ot.analyze_openings(self._bands(p0), [-4.0, 28.0, 2.5],
                                  max_openings=3)
        self.assertEqual(len(out["openings"]), 1)
        op = out["openings"][0]
        self.assertAlmostEqual(op["bearing"], 172.5, delta=0.1)
        self.assertAlmostEqual(op["width_deg"], 12.0, delta=0.1)
        self.assertAlmostEqual(op["throat"], 9.2, delta=0.1)
        # position = origin + dir(bearing) * throat: south-ish, y decreases
        self.assertLess(op["pos"][1], 28.0 - 8.0)
        self.assertIn("SM_Cliff_02", op["rim"])
        self.assertIn("SM_Cliff_06", op["rim"])
        names = [w for w, _ in op["beyond"]]
        self.assertIn("SM_EntryTotem", names)   # witness seen THROUGH the mouth
        self.assertFalse(op["broad"])
        self.assertGreater(op["width_m"], 1.0)
        self.assertLess(op["width_m"], 5.0)

    def test_two_mouths_ranked_by_width(self):
        esc = {k: None for k in (300.0, 303.0, 306.0, 309.0, 312.0, 315.0)}
        esc.update({90.0: 50.0, 93.0: 55.0})
        p0 = _ring(esc)
        out = ot.analyze_openings(self._bands(p0), [0.0, 0.0, 2.0])
        self.assertEqual(len(out["openings"]), 2)
        self.assertGreater(out["openings"][0]["width_deg"],
                           out["openings"][1]["width_deg"])
        self.assertAlmostEqual(out["openings"][0]["bearing"], 307.5, delta=1.6)

    def test_crack_below_min_sector_is_a_leak(self):
        p0 = _ring({90.0: None})   # single 3-deg column
        out = ot.analyze_openings(self._bands(p0), [0.0, 0.0, 2.0])
        self.assertEqual(out["openings"], [])
        self.assertEqual(out["leaks"], 1)

    def test_broad_side_saturates_width(self):
        esc = {}
        b = 0.0
        while b < 150.0:
            esc[b] = None
            b += 3.0
        p0 = _ring(esc)
        out = ot.analyze_openings(self._bands(p0), [0.0, 0.0, 2.0])
        self.assertTrue(out["openings"][0]["broad"])
        self.assertIsNone(out["openings"][0]["width_m"])

    def test_ring_actors_enumerate_shell_topology(self):
        # the enclosing shell's actors = "which rocks compose this cavity", the
        # co-occurrence/topology answer that falls straight out of the footprint
        who = {0.0: "SM_Cliff_01", 90.0: "SM_Cliff_02",
               180.0: "SM_Wall_6x6", 270.0: "SM_Pillar_3x6"}
        out = ot.analyze_openings(self._bands(_ring({}, who)), [0.0, 0.0, 2.0])
        ring = out["ring_actors"]
        for name in ("SM_Cliff_01", "SM_Cliff_02", "SM_Wall_6x6",
                     "SM_Pillar_3x6", "SM_Rock"):
            self.assertIn(name, ring)
        self.assertEqual(len(ring), len(set(ring)))    # deduped
        self.assertEqual(out["openings"], [])          # sealed ring: no mouth,
        self.assertTrue(ring)                          # but topology still read

    def test_openings_tagged_doorway_flare_and_open_side(self):
        # doorway: comparable NEAR walls flank the gap on both sides
        door = _ring({168.0: None, 171.0: None, 174.0: None,
                      165.0: 6.0, 177.0: 7.0})
        od = ot.analyze_openings(self._bands(door), [0.0, 0.0, 2.0])["openings"][0]
        self.assertEqual(od["kind"], "doorway")
        # one-sided: near wall on the left only; the right flank opens past the
        # rim cap (a lopsided cave mouth, not a passage of a definite width)
        flare = _ring({168.0: None, 171.0: None, 174.0: None, 165.0: 5.0,
                       177.0: 24.0, 180.0: 24.0, 183.0: 24.0})
        of = ot.analyze_openings(self._bands(flare), [0.0, 0.0, 2.0])["openings"][0]
        self.assertEqual(of["kind"], "one_sided")
        # a very wide gap is an open side, not a mouth
        broad = {}
        b = 0.0
        while b < 150.0:
            broad[b] = None
            b += 3.0
        ob = ot.analyze_openings(self._bands(_ring(broad)),
                                 [0.0, 0.0, 2.0])["openings"][0]
        self.assertEqual(ob["kind"], "open_side")

    def test_vertical_bands_lift_height(self):
        esc = {165.0: None, 168.0: None, 171.0: None, 174.0: None, 177.0: None}
        tall = {p: _ring(esc if p in (0.0, 10.0, 20.0) else {})
                for p in ot.FINE_PITCHES}
        squat = self._bands(_ring(esc))
        h_tall = ot.analyze_openings(tall, [0.0, 0.0, 2.0])["openings"][0]["height_m"]
        h_squat = ot.analyze_openings(squat, [0.0, 0.0, 2.0])["openings"][0]["height_m"]
        self.assertGreater(h_tall, h_squat)

    def test_fly_pose_lands_outside_aimed_back(self):
        op = {"bearing": 180.0, "pos": [0.0, -10.0, 2.0], "throat": 10.0,
              "beyond": [("SM_Far", 30.0)]}
        cam, aim = ot.fly_pose_for(op)
        self.assertEqual(aim, [0.0, -10.0, 2.0])
        self.assertLess(cam[1], -10.0)       # farther out along S
        self.assertGreater(cam[2], 2.0)      # lifted


class TestStations(unittest.TestCase):
    def _pt(self, enc_hits, x, y):
        az = enc_hits + [None] * (16 - len(enc_hits))
        s = ot.score_point(az + [4.0, 2.0])
        return (s, [x, y, 1.4])

    def test_pick_stations_deixis_first_then_core_and_spread(self):
        anchored = self._pt([6.0] * 13, 0.0, 0.0)      # 81%, at the anchor
        core = self._pt([5.0] * 15, 20.0, 0.0)         # 94%, far pocket core
        edge = self._pt([7.0] * 10, -30.0, 0.0)        # 62%, farthest spread
        near_dup = self._pt([6.0] * 13, 1.0, 0.5)      # rides too close
        got = ot.pick_stations([anchored, core, edge, near_dup], 0.0, 0.0, k=3)
        self.assertEqual(got[0][1], [0.0, 0.0, 1.4])   # deixis wins slot 0
        self.assertEqual(got[1][1], [20.0, 0.0, 1.4])  # then the pocket core
        self.assertEqual(got[2][1], [-30.0, 0.0, 1.4])  # then the spread point
        self.assertNotIn(near_dup, got)                # min-sep filtered

    def test_station_fan_layout_shapes(self):
        dirs, layout = ot.station_fan_dirs()
        s, n = layout["fine"]
        self.assertEqual((s, n), (0, len(ot.fine_dirs())))
        s, n = layout["band_hi"]
        self.assertEqual(n, ot.FINE_AZ)
        total = n + len(ot.fine_dirs()) + sum(c for _, c in ot.DOME_SPEC)
        self.assertEqual(len(dirs), total)

    def test_high_gaps_surface_band_only_windows(self):
        # level walled everywhere; +10/+20 open at 320..340 = a climb-over lip
        level_ops = []                                  # no level openings
        opened = {b: None for b in (321.0, 324.0, 327.0, 330.0, 333.0, 336.0, 339.0)}
        bands = {10.0: _ring(opened), 20.0: _ring(opened), 30.0: _ring({})}
        gaps = ot.high_gaps(bands, level_ops, gate=20.0)
        self.assertEqual(len(gaps), 1)
        g = gaps[0]
        self.assertAlmostEqual(g["az0"], 321.0, delta=0.1)
        self.assertAlmostEqual(g["az1"], 339.0, delta=0.1)
        self.assertEqual(g["pitches"], [10.0, 20.0])

    def test_high_gaps_suppressed_when_level_already_opens_there(self):
        opened = {b: None for b in (321.0, 324.0, 327.0, 330.0)}
        level_op = {"window": [int(321.0 / 3), 4]}      # same columns at level
        bands = {10.0: _ring(opened)}
        self.assertEqual(ot.high_gaps(bands, [level_op], gate=20.0), [])

    def test_dome_reads_only_true_sky(self):
        rows_hit_far = [_row(60.0, "SM_Ceiling_Main")] * 8   # cavern roof, hit
        rows_missing = [_row(None)] * 2 + [_row(5.0)] * 6    # 2 rays to sky
        sky = ot.dome_read({45.0: rows_hit_far, 60.0: rows_missing})
        self.assertEqual(len(sky), 1)
        self.assertEqual(sky[0]["pitch"], 60.0)
        self.assertAlmostEqual(sky[0]["span"], 90.0, delta=0.1)


class TestFusion(unittest.TestCase):
    def _cand(self, station, pos, bearing, throat=8.0, kind="doorway",
              width_m=1.0, width_deg=9.0):
        return {"station": station, "pos": list(pos), "bearing": bearing,
                "throat": throat, "kind": kind, "width_m": width_m,
                "width_deg": width_deg, "broad": False, "window": [0, 3],
                "jambs": [[0.0, 0.0], [1.0, 0.0]], "rim": [], "beyond": []}

    def test_same_side_views_merge_closest_view_wins(self):
        a = self._cand(0, [10.0, 0.0, 1.4], 90.0, throat=12.0)
        b = self._cand(1, [11.0, 0.5, 1.4], 85.0, throat=6.0)
        far = self._cand(2, [30.0, 0.0, 1.4], 90.0)
        entries = ot.fuse_same_side([a, b, far])
        self.assertEqual(len(entries), 2)
        merged = next(e for e in entries if len(e["seen_by"]) == 2)
        self.assertEqual(merged["rep"]["throat"], 6.0)   # closest view is rep
        self.assertEqual(merged["seen_by"], [0, 1])

    def test_passage_antiparallel_and_clear_becomes_one_link(self):
        # hall-side view faces N(340), chamber-side view faces S(170) - the
        # real S-door situation: 6.4m apart, opposite outwards
        a = ot.fuse_same_side([self._cand(0, [-4.66, 26.12, 1.4], 340.0)])
        b = ot.fuse_same_side([self._cand(1, [-2.52, 20.04, 1.4], 170.0)])
        entries = a + b
        pairs = ot.passage_candidates(entries)
        self.assertEqual(pairs, [(0, 1)])
        fused = ot.fuse_passages(entries, pairs, {(0, 1): True})
        self.assertEqual(len(fused), 1)
        self.assertEqual(fused[0]["kind"], "passage")
        self.assertAlmostEqual(fused[0]["length"], 6.5, delta=0.3)
        # blocked segment -> two separate mouths of two different cavities
        fused2 = ot.fuse_passages(entries, pairs, {(0, 1): False})
        self.assertEqual([e["kind"] for e in fused2], ["mouth", "mouth"])

    def test_same_direction_views_never_pair_as_passage(self):
        a = ot.fuse_same_side([self._cand(0, [0.0, 0.0, 1.4], 90.0)])
        b = ot.fuse_same_side([self._cand(1, [4.0, 0.0, 1.4], 80.0)])
        self.assertEqual(ot.passage_candidates(a + b), [])


class TestRefine(unittest.TestCase):
    def test_jamb_width_immune_to_radial_stagger(self):
        # the live trap: L wall at 5.7m, R wall at 10.6m - naive |R-L| gave
        # 5.02m for a 0.8m doorway. Closest cross-pair reads the true gap.
        left = [(-0.4, 5.7), (-0.5, 5.2), (-0.45, 6.3)]
        right = [(0.4, 5.9), (0.5, 8.0), (0.6, 10.6)]
        w, pa, pb = ot.jamb_width(left, right)
        self.assertAlmostEqual(w, 0.82, delta=0.03)
        self.assertEqual(pa, (-0.4, 5.7))
        self.assertEqual(pb, (0.4, 5.9))
        self.assertIsNone(ot.jamb_width([], right))    # one-sided stays honest

    def test_refine_dirs_window_and_vsweep(self):
        dirs, n_az, azs, pitches = ot.refine_dirs(170.0, 6.0)
        self.assertEqual(n_az, len(azs))
        self.assertEqual(len(dirs), n_az + len(pitches))
        self.assertAlmostEqual(azs[0], 170.0 - 7.0, delta=0.01)
        self.assertAlmostEqual(azs[-1], 177.0, delta=0.26)
        self.assertEqual(pitches[0], ot.VSWEEP[0])

    def test_read_refined_full_door(self):
        # synthetic door at bearing 90: walls at 6m on both flanks, open in a
        # 2-deg slot; vertical sweep escapes between -5 and +25 deg
        dirs, n_az, azs, pitches = ot.refine_dirs(90.0, 6.0)
        hits = []
        for az in azs:
            rel = ((az - 90.0 + 180.0) % 360.0) - 180.0
            hits.append(_row(None) if abs(rel) <= 1.0 else _row(6.0, "SM_Jamb"))
        for p in pitches:
            hits.append(_row(None) if -5.0 <= p <= 25.0 else _row(6.0, "SM_Wall"))
        r = ot.read_refined(hits, n_az, azs, pitches, [0.0, 0.0, 1.4], 90.0,
                            gate=20.0, rim_cap=12.0)
        self.assertIsNotNone(r)
        self.assertLess(r["width"], 0.5)               # ~2 deg at 6m = ~0.21m
        self.assertGreater(r["width"], 0.1)
        self.assertAlmostEqual(r["pos"][0], 6.0, delta=0.3)  # on the door line
        self.assertAlmostEqual(r["throat"], 6.0, delta=0.2)
        self.assertIsNotNone(r["height"])
        lo, hi = r["sill_lintel"]
        self.assertLessEqual(lo, -2.5)
        self.assertGreaterEqual(hi, 22.5)
        self.assertEqual(r["obstacle"], [])

    def test_read_refined_reports_mid_gap_obstacle(self):
        dirs, n_az, azs, pitches = ot.refine_dirs(90.0, 9.0)
        hits = []
        for az in azs:
            rel = ((az - 90.0 + 180.0) % 360.0) - 180.0
            if abs(rel) <= 0.4:
                hits.append(_row(7.0, "SM_Mushroom_D"))   # stem in the doorway
            elif abs(rel) <= 3.0:
                hits.append(_row(None))
            else:
                hits.append(_row(6.0, "SM_Jamb"))
        hits.extend(_row(6.0, "SM_Wall") for _ in pitches)
        r = ot.read_refined(hits, n_az, azs, pitches, [0.0, 0.0, 1.4], 90.0,
                            gate=20.0, rim_cap=12.0)
        self.assertIn("SM_Mushroom_D", r["obstacle"])


class TestCooks(unittest.TestCase):
    def _analysis(self):
        return {"openings": [{
            "bearing": 171.0, "width_deg": 15.0, "width_m": 2.4,
            "height_m": 3.1, "throat": 9.2, "pos": [-5.4, 18.9, 2.5],
            "bands": [0.0, 10.0], "broad": False,
            "rim": ["SM_Cliff_06", "SM_Cliff_02"],
            "beyond": [("SM_EntryTotem", 27.2)],
        }], "gate": 26.4, "leaks": 1}

    def test_success_cook_carries_the_story(self):
        cavity = {"enclosure": 0.81, "roof_d": 5.1, "floor_d": 2.8,
                  "clearance": 2.5, "escapes": 2, "gate": 26.0, "roof": True}
        txt = ot.cook_opening_text(
            "O1", "find_opening(anchor=[-4.0, 28.0], r=20.0)", cavity,
            [-4.0, 28.0, 2.5], self._analysis(),
            {"grid": "566pt(9 interior)", "rays": "10188+602"},
            roof_who="SM_Ceiling_Main")
        self.assertIn("cavity_at [-4.0, 28.0, 2.5]m", txt)
        self.assertIn("enclosure:81%", txt)
        self.assertIn("opening   [-5.4, 18.9, 2.5]m", txt)
        self.assertIn("dir:S(171°)", txt)
        self.assertIn("width:~2.4m", txt)
        self.assertIn("throat:9.2m", txt)
        self.assertIn("SM_EntryTotem@27.2m", txt)
        self.assertIn("roof:SM_Ceiling_Main@5.1m", txt)
        self.assertIn("fly_to(", txt)
        self.assertIn("bands:#level+high", txt)

    def test_cook_reports_topology_and_flags_flare(self):
        analysis = {
            "openings": [{
                "bearing": 322.0, "width_deg": 30.0, "width_m": 6.3,
                "height_m": 4.0, "throat": 11.7, "pos": [-11.1, 37.3, 1.4],
                "bands": [0.0], "broad": False, "kind": "one_sided",
                "rim": ["SM_Cliff_03"], "beyond": [("SM_Mushroom_Green_C", 38.9)]}],
            "gate": 21.3, "leaks": 0,
            "ring_actors": ["SM_Cliff_01", "SM_Cliff_02", "SM_Cliff_03",
                            "SM_Wall_6x6", "SM_Pillar_3x6", "SM_EntryRock_01"]}
        cavity = {"enclosure": 0.88, "roof_d": 6.2, "floor_d": 2.5,
                  "clearance": 2.5, "escapes": 3, "gate": 21.0, "roof": True}
        txt = ot.cook_opening_text(
            "O1", "find_opening(anchor=[-4.0, 28.0], r=12.0)", cavity,
            [-4.0, 28.0, 1.4], analysis, {"grid": "226pt(46 interior)"})
        self.assertIn("composed_of", txt)
        self.assertIn("6 shell actors", txt)      # the enclosing rocks, deduped
        self.assertIn("SM_Cliff_03", txt)
        self.assertIn("(one-sided flare)", txt)   # the NW mouth is not a doorway
        self.assertIn("topology", txt)

    def test_complex_cook_measured_mouth_passage_window(self):
        rep = {"bearing": 170.0, "width_deg": 6.0, "width_m": 0.8,
               "height_m": 4.5, "throat": 8.1, "pos": [-2.52, 20.04, 1.4],
               "bands": [0.0], "broad": False, "kind": "doorway",
               "window": [56, 2], "jambs": [[-2.9, 20.2], [-2.1, 19.9]],
               "rim": ["SM_Cliff_02"], "beyond": [("SM_Root_04", 23.9)],
               "station": 0}
        mouth = {"kind": "mouth", "rep": rep, "seen_by": [0, 2],
                 "refined": {"width": 0.82, "jambs": [[-2.93, 20.21], [-2.14, 19.94]],
                             "pos": [-2.54, 20.08, 1.4], "throat": 8.1,
                             "height": 4.2, "sill_lintel": (-5.0, 25.0),
                             "obstacle": ["SM_Mushroom_D"]}}
        pa = {"kind": "mouth", "seen_by": [1],
              "rep": dict(rep, bearing=340.0, pos=[-4.66, 26.12, 1.4], station=1)}
        pb = {"kind": "mouth", "seen_by": [0],
              "rep": dict(rep, bearing=170.0, pos=[-2.52, 20.04, 1.4])}
        passage = {"kind": "passage", "a": pa, "b": pb,
                   "pos": [-3.59, 23.08, 1.4], "length": 6.5, "seen_by": [0, 1]}
        windows = [{"az0": 321.0, "az1": 339.0, "span": 21.0,
                    "pitches": [10.0, 20.0], "beyond": ["SM_Wall_6x6"],
                    "station": 3}]
        sky = [{"pitch": 60.0, "az0": 0.0, "az1": 45.0, "span": 90.0,
                "station": 2}]
        cavity = {"enclosure": 0.88, "roof_d": 6.2, "clearance": 2.5,
                  "floor_d": 1.7, "escapes": 3, "roof": True}
        txt = ot.cook_complex_text(
            "O1", "find_opening(anchor=[-4.0, 28.0], r=12.0)", cavity,
            [-4.0, 28.0, 1.4], [mouth, passage], windows, sky,
            ["SM_Cliff_01", "SM_Cliff_02"], {"stations": 3, "refined": 2})
        self.assertIn("width:0.82m", txt)              # measured: no tilde
        self.assertNotIn("width:~0.82", txt)
        self.assertIn("obstacle:SM_Mushroom_D", txt)
        self.assertIn("seen_by:[0, 2]", txt)
        self.assertIn("passage", txt)
        self.assertIn("length:6.5m", txt)
        self.assertIn("# interior link", txt)
        self.assertIn("window", txt)
        self.assertIn("az:321", txt)
        self.assertIn("skylight", txt)
        self.assertIn("jambs", txt)
        self.assertIn("[-2.93, 20.21]", txt)
        self.assertIn("composed_of", txt)

    def test_verdict_cook_names_the_failure_and_next_step(self):
        best = {"enclosure": 0.22, "roof_d": None, "floor_d": 1.0,
                "escapes": 12, "roof": False, "gate": 15.0, "clearance": 9.0}
        txt = ot.cook_verdict_text(
            "O2", "find_opening(from_camera, r=20.0)",
            "no enclosed cavity within r=20.0m", best, [1.0, 2.0, 3.0],
            {"grid": "300pt"}, ["scan_density() finds the rocks"])
        self.assertIn("verdict", txt)
        self.assertIn("no enclosed cavity", txt)
        self.assertIn("best_point [1.0, 2.0, 3.0]m", txt)
        self.assertIn("roof_over:none", txt)
        self.assertIn("# scan_density() finds the rocks", txt)


class TestGroundFn(unittest.TestCase):
    def test_terrain_nearest_with_null_fallback(self):
        data = {"terrain": {"present": True, "origin": [0.0, 0.0], "cell": 10.0,
                            "heights": [[1.0, None], [3.0, 4.0]]},
                "groups": [{"instances": [[0, 0, -0.5, 0, 1, 1, 1]]}]}
        g = ot.ground_fn_from_probe(data)
        self.assertEqual(g(0.0, 0.0), 1.0)
        self.assertEqual(g(10.0, 10.0), 4.0)
        self.assertEqual(g(10.0, 0.0), 1.0)   # null cell walks to a neighbour
        self.assertEqual(g(500.0, 500.0), -0.5)  # off-grid -> instance floor

    def test_no_terrain_uses_instance_percentile(self):
        data = {"groups": [{"instances": [[0, 0, z, 0, 1, 1, 1]
                                          for z in (0.0, 0.1, 0.2, 9.9)]}]}
        g = ot.ground_fn_from_probe(data)
        self.assertLessEqual(g(0.0, 0.0), 0.2)


class TestMockBatchContract(unittest.TestCase):
    def test_batch_rows_align_and_echo_origin(self):
        q = {"op": "rays", "origins": [[0, 0, 2], [6, 0, 1]],
             "dirs": [[0, 0, -1], [1, 0, 0], [0, 0, 1]], "max_dist": 50}
        data = answer(_req(q), {})
        self.assertEqual(data["status"], "ok")
        self.assertEqual(data["n"], 6)
        rows = data["results"]
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["origin"], [0, 0, 2])
        # origin 1: down hits ground at 2m; +X hits the mock box (x5..7) at 5m
        self.assertAlmostEqual(rows[0]["dists"][0], 2.0, places=2)
        self.assertAlmostEqual(rows[0]["dists"][1], 5.0, places=2)
        self.assertIsNone(rows[0]["dists"][2])          # straight up: sky
        # origin 2 sits inside the box: its own backfaces don't hit, ground does
        self.assertAlmostEqual(rows[1]["dists"][0], 1.0, places=2)

    def test_single_origin_shape_unchanged(self):
        q = {"op": "rays", "origin": [0, 0, 2], "dirs": [[0, 0, -1]],
             "max_dist": 50}
        data = answer(_req(q), {})
        self.assertIn("hits", data)
        self.assertNotIn("results", data)
        self.assertTrue(data["hits"][0]["hit"])


if __name__ == "__main__":
    unittest.main()
