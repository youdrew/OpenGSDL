"""GSDL v0.1 test suite (stdlib unittest, no editor needed).

Run from Plugins/NeuroMap/Python:
    python -m unittest discover -s tests -v
"""

from __future__ import annotations

import json
import math
import random
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from gsdl import callables as cb                      # noqa: E402
from gsdl import model, parser, stats as st           # noqa: E402
from gsdl.clustering import organize, snake_name      # noqa: E402
from gsdl.encoder import encode                       # noqa: E402
from gsdl.precision import Q, Rank, weakest           # noqa: E402
from gsdl.relations import compute_relations          # noqa: E402
from gsdl.vocab import (bearing_to_compass, dir_to_bearing,  # noqa: E402
                        inherent_rank, lookup, yaw_to_bearing)

FIXTURE_DIR = Path(__file__).parent / "fixtures"


def load_office(viewpoint: bool = False) -> model.Snapshot:
    data = json.loads((FIXTURE_DIR / "office_probe.json").read_text(encoding="utf-8"))
    if viewpoint:
        data["viewpoint"] = {"pos": [3.0, -2.0, 1.7], "yaw": 90.0, "pitch": -10.0}
    return model.from_probe_json(data)


def make_scatter(n_pine: int = 10000, n_rock: int = 20) -> model.Snapshot:
    """Synthetic 200x200 m scatter: pine clumps + rocks + one tower anchor."""
    rng = random.Random(42)
    pine_rows = []
    clumps = [(rng.uniform(20, 180), rng.uniform(20, 180)) for _ in range(12)]
    for _ in range(n_pine):
        cx, cy = clumps[rng.randrange(len(clumps))]
        x = min(max(rng.gauss(cx, 8.0), 0.5), 199.5)
        y = min(max(rng.gauss(cy, 8.0), 0.5), 199.5)
        s = rng.uniform(0.8, 1.3)
        pine_rows.append([round(x, 2), round(y, 2), 0.0,
                          round(rng.uniform(0, 360), 1),
                          round(0.8 * s, 2), round(0.8 * s, 2), round(6.0 * s, 2)])
    rock_rows = []
    for _ in range(n_rock):
        x, y = rng.uniform(5, 195), rng.uniform(5, 195)
        rock_rows.append([round(x, 2), round(y, 2), 0.0,
                          round(rng.uniform(0, 360), 1), 1.8, 1.4, 1.1])
    data = {
        "schema_version": 1, "status": "ok", "request_id": "fixture-scatter",
        "region_id": "R7",
        "world": {"map": "ScatterTest", "units": "m",
                  "compass": "N=+Y,E=+X,wire_yaw=ue_raw"},
        "region": {"bbox": [0.0, 0.0, 200.0, 200.0], "shape": "rect",
                   "area_m2": 40000.0},
        "total_instances": n_pine + n_rock + 1,
        "truncated": False, "sample_fraction": 1.0,
        "z_observed": [0.0, 18.0],
        "groups": [
            {"asset": "/Game/Foliage/SM_Pine.SM_Pine", "short": "SM_Pine",
             "class": "Foliage", "mesh_size": [0.8, 0.8, 6.0],
             "n": n_pine, "instances": pine_rows},
            {"asset": "/Game/Rocks/SM_Rock_Big.SM_Rock_Big", "short": "SM_Rock_Big",
             "class": "StaticMesh", "mesh_size": [1.8, 1.4, 1.1],
             "n": n_rock, "instances": rock_rows},
            {"asset": "/Game/Buildings/SM_WatchTower.SM_WatchTower",
             "short": "SM_WatchTower", "class": "StaticMesh",
             "mesh_size": [6.0, 6.0, 18.0], "n": 1,
             "instances": [[100.0, 100.0, 0.0, 90.0, 6.0, 6.0, 18.0]]},
        ],
        "terrain": {"present": False}, "viewpoint": None,
    }
    return model.from_probe_json(data)


# ------------------------------------------------------------------ precision

class TestPrecision(unittest.TestCase):
    def test_propagation_weakest(self):
        self.assertEqual(weakest(Rank.MEASURED, Rank.MEASURED), Rank.MEASURED)
        self.assertEqual(weakest(Rank.MEASURED, Rank.ESTIMATED), Rank.ESTIMATED)
        self.assertEqual(weakest(Rank.ESTIMATED, Rank.CLASSIFIED), Rank.CLASSIFIED)

    def test_one_way_valve(self):
        q = Q(1.8, Rank.MEASURED)
        self.assertEqual(q.classified_as("L").rank, Rank.CLASSIFIED)

    def test_marks_vs_inherent(self):
        # same as inherent -> no symbol
        self.assertEqual(Q(1.0, Rank.MEASURED).mark(Rank.MEASURED), "")
        self.assertEqual(Q("anchor", Rank.CLASSIFIED).mark(Rank.CLASSIFIED), "")
        # weaker than inherent -> explicit symbol
        self.assertEqual(Q(1.0, Rank.ESTIMATED).mark(Rank.MEASURED), "~")
        self.assertEqual(Q("N", Rank.CLASSIFIED).mark(Rank.MEASURED), "#")
        # stronger than inherent is inexpressible -> degrade silently
        self.assertEqual(Q(1.0, Rank.MEASURED).mark(Rank.CLASSIFIED), "")

    def test_derived(self):
        a = Q(2.0, Rank.MEASURED)
        b = Q(3.0, Rank.ESTIMATED)
        self.assertEqual(a.derived(6.0, b).rank, Rank.ESTIMATED)


class TestVocab(unittest.TestCase):
    def test_backbone_ranks(self):
        self.assertEqual(inherent_rank("located_at"), Rank.MEASURED)
        self.assertEqual(inherent_rank("salience"), Rank.ESTIMATED)
        self.assertEqual(inherent_rank("role"), Rank.CLASSIFIED)
        self.assertEqual(inherent_rank("on"), Rank.CLASSIFIED)

    def test_enrichment_fallback(self):
        p = lookup("@project:threat_level")
        self.assertEqual(p.tier, "enrichment")
        self.assertEqual(p.inherent, Rank.CLASSIFIED)

    def test_compass(self):
        self.assertEqual(bearing_to_compass(0), "N")
        self.assertEqual(bearing_to_compass(93), "E")
        self.assertEqual(bearing_to_compass(181), "S")
        # UE yaw 90 faces +Y = north
        self.assertEqual(bearing_to_compass(yaw_to_bearing(90.0)), "N")
        # direction (0, -1) = due south
        self.assertEqual(bearing_to_compass(dir_to_bearing(0, -1)), "S")

    def test_snake_name(self):
        self.assertEqual(snake_name("SM_Desk"), "desk")
        self.assertEqual(snake_name("SM_Rock_Big"), "rock_big")
        self.assertEqual(snake_name("BP_WatchTower"), "watch_tower")


# ---------------------------------------------------------------------- stats

class TestStats(unittest.TestCase):
    def test_yaw_entropy(self):
        aligned = [model.Instance(0, 0, 0, 90, 1, 1, 1) for _ in range(10)]
        self.assertAlmostEqual(st.yaw_entropy(aligned).value, 0.0)
        rng = random.Random(1)
        scattered = [model.Instance(0, 0, 0, rng.uniform(0, 360), 1, 1, 1)
                     for _ in range(4000)]
        self.assertGreater(st.yaw_entropy(scattered).value, 0.9)

    def test_size_classes(self):
        small = model.Instance(0, 0, 0, 0, 0.4, 0.4, 0.9)
        large = model.Instance(0, 0, 0, 0, 1.0, 1.0, 4.0)
        self.assertEqual(st.size_class(small).value, "S")
        self.assertEqual(st.size_class(large).value, "L")
        self.assertEqual(st.size_class(small).rank, Rank.CLASSIFIED)

    def test_clark_evans_direction(self):
        # tight clump in a big area -> R << 1
        rng = random.Random(2)
        clump = [model.Instance(50 + rng.gauss(0, 1), 50 + rng.gauss(0, 1), 0, 0, 1, 1, 1)
                 for _ in range(100)]
        self.assertLess(st.evenness_clark_evans(clump, 10000.0).value, 0.5)
        # perfect grid -> R > 1
        grid = [model.Instance(x * 10.0, y * 10.0, 0, 0, 1, 1, 1)
                for x in range(10) for y in range(10)]
        self.assertGreater(st.evenness_clark_evans(grid, 10000.0).value, 1.2)

    def test_hopkins_direction(self):
        rng = random.Random(3)
        clump = [model.Instance(30 + rng.gauss(0, 2), 70 + rng.gauss(0, 2), 0, 0, 1, 1, 1)
                 for _ in range(200)]
        h = st.clustering_hopkins(clump, (0, 0, 100, 100))
        self.assertGreater(h.value, 0.7)

    def test_quantile(self):
        self.assertAlmostEqual(st.quantile([1, 2, 3, 4, 5], 0.5), 3.0)
        self.assertAlmostEqual(st.quantile([0, 10], 0.9), 9.0)


# ----------------------------------------------------------------- organize

class TestOrganize(unittest.TestCase):
    def test_office_all_individuals(self):
        snap = load_office()
        org = organize(snap)
        self.assertEqual(len(org.individuals), 5)
        self.assertEqual(len(org.clusters), 0)
        self.assertIn("desk", org.by_name)
        self.assertEqual([a.name for a in org.anchors], ["desk"])
        self.assertEqual(org.by_name["desk"].role, "anchor")

    def test_scatter_aggregates(self):
        snap = make_scatter()
        org = organize(snap)
        self.assertGreater(len(org.clusters), 0)
        # tower is rare + big -> salient individual
        self.assertIn("watch_tower", org.by_name)
        self.assertEqual(org.by_name["watch_tower"].kind, "instance")
        # counts survive aggregation
        total = sum(s.count for s in org.subjects)
        self.assertEqual(total, snap.total_instances)


# ----------------------------------------------------------------- relations

class TestRelations(unittest.TestCase):
    def setUp(self):
        self.snap = load_office()
        self.org = organize(self.snap)
        self.rels = compute_relations(self.snap, self.org)

    def _find(self, subj, pred):
        return [r for r in self.rels.relations if r.subj == subj and r.pred == pred]

    def test_monitor_on_desk(self):
        on = self._find("monitor", "on")
        self.assertEqual(len(on), 1)
        self.assertEqual(on[0].obj, "desk")

    def test_chair_of_desk_offset_south(self):
        of = self._find("chair", "of")
        self.assertEqual(of[0].obj, "desk")
        off = self._find("chair", "offset")
        self.assertIn("dir=S", off[0].obj)
        self.assertIn("d=0.4m", off[0].obj)

    def test_chair_facing_north(self):
        facing = self._find("chair", "facing")
        self.assertEqual(facing[0].obj, "#N")

    def test_painting_attached_west_wall(self):
        att = self._find("painting", "attached_to")
        self.assertEqual(att[0].obj, "wall.W")
        h = self._find("painting", "height_at")
        self.assertEqual(h[0].obj, "1.8m")

    def test_wall_attached_feeds_layers(self):
        vl = st.vertical_layers(self.snap, self.rels.wall_attached).value
        self.assertEqual(vl.get("wall"), 2)      # painting + plant
        self.assertEqual(vl.get("floor"), 2)     # desk + chair
        self.assertEqual(vl.get("elevated"), 1)  # monitor


# ------------------------------------------------------------------- encoder

class TestEncoder(unittest.TestCase):
    def test_office_lod2_structure(self):
        snap = load_office()
        text = encode(snap, level="LoD2")
        head = text.splitlines()[:5]
        self.assertEqual(head[0], "@gsql v0.1")
        self.assertTrue(head[1].startswith("@project:"))
        self.assertTrue(head[4].startswith("@frame: m"))
        self.assertIn("region(id=R1, bbox=[2.0..4.4, 0.0..2.0, 0.0..2.5]m) {", text)
        self.assertIn("# -- inventory (L1) --", text)
        self.assertIn("# -- geometry & role (L2) --", text)
        self.assertIn("# -- stats (L4a) --", text)
        self.assertIn("# -- summary (LoD0) --", text)
        squeezed = " ".join(text.split())
        self.assertIn("R1 contains desk.", squeezed)
        self.assertIn("monitor on desk.", squeezed)
        self.assertIn("desk role anchor.", squeezed)
        self.assertIn("~1.0", text.replace("~1.00", "~1.0"))  # salience marked
        self.assertIn("}#", text)                              # composite classified
        self.assertIn("callable [", text)

    def test_lod_gating(self):
        snap = load_office()
        lod0 = encode(snap, level="LoD0")
        self.assertIn("summary", lod0)
        self.assertNotIn("located_at", lod0)
        self.assertNotIn("contains", lod0)
        lod1 = encode(snap, level="LoD1")
        self.assertIn("contains", lod1)
        self.assertIn("density", lod1)
        self.assertNotIn("located_at", lod1)

    def test_channels_filter(self):
        snap = load_office()
        text = encode(snap, level="LoD2", channels=["L1"])
        self.assertIn("contains", text)
        self.assertNotIn("# -- geometry", text)
        self.assertNotIn("# -- stats", text)

    def test_egocentric_block(self):
        snap = load_office(viewpoint=True)
        text = encode(snap, level="LoD2")
        self.assertIn("# -- viewpoint --", text)
        self.assertIn("me", text)
        self.assertIn("from=me", text)

    def test_scatter_compression_ratio(self):
        snap = make_scatter()
        # LoD0-2 must honor the compression valve (spec section 2 hard rule)
        for level in ("LoD1", "LoD2"):
            text = encode(snap, level=level)
            tokens = max(len(text) // 4, 1)
            ratio = snap.total_instances / tokens
            self.assertGreaterEqual(
                ratio, 5.0,
                f"{level}: ratio {ratio:.1f} < 5 (len {len(text)})")
        # explicit LoD3 is a drill-down opt-in: per-instance data is kept even
        # when that blows the ratio, and the output says so (never silently
        # degraded back to LoD2 - the behavior the acceptance report flagged)
        lod3 = encode(snap, level="LoD3")
        self.assertIn("pose", lod3)
        self.assertIn("explicit LoD3", lod3)
        # and the description still parses
        doc = parser.parse(encode(snap, level="LoD2"))
        self.assertFalse(doc.errors)


# -------------------------------------------------------------------- parser

class TestParser(unittest.TestCase):
    def test_roundtrip_office(self):
        snap = load_office()
        text = encode(snap, level="LoD2")
        doc = parser.parse(text)
        self.assertEqual(doc.errors, [])
        self.assertEqual(doc.version, "v0.1")
        r = doc.regions[0]
        self.assertEqual(r.id, "R1")
        self.assertEqual(r.bbox[0], (2.0, 4.4))
        self.assertGreater(len(r.triples), 20)
        self.assertGreater(len(r.callables), 0)
        # ranks resolved through symbols / inherent table
        sal = r.find("desk", "salience")[0]
        self.assertEqual(sal.rank, Rank.ESTIMATED)
        self.assertEqual(sal.explicit_mark, "~")
        on = r.find("monitor", "on")[0]
        self.assertEqual(on.rank, Rank.CLASSIFIED)
        self.assertIsNone(on.explicit_mark)
        fs = r.find("R1", "footprint_share")[0]
        self.assertEqual(fs.explicit_mark, "#")
        self.assertIsInstance(fs.value, dict)

    def test_value_primitives(self):
        pv = parser.parse_value
        self.assertEqual(pv("0.34"), 0.34)
        self.assertEqual(pv("1.8m"), {"num": 1.8, "unit": "m"})
        self.assertEqual(pv("~") or "~", "~")  # degenerate, no crash
        v = pv("[3.2, 0.8, 0.0]m")
        self.assertEqual(v["vec"], [3.2, 0.8, 0.0])
        d = pv("[1.6×0.7×0.75]m")
        self.assertEqual(d["dims"], [1.6, 0.7, 0.75])
        rg = pv("[2.0..4.4, 0.0..2.0]m")
        self.assertEqual(rg["ranges"][0], (2.0, 4.4))
        dd = pv("{desk:0.62, chair:0.13}")
        self.assertEqual(dd["desk"], 0.62)
        call = pv("quantile(p50=14°, p90=27°)")
        self.assertEqual(call["fn"], "quantile")

    def test_comment_vs_mark_disambiguation(self):
        text = (
            "@gsql v0.1\n"
            "region(id=T, bbox=[0..1, 0..1, 0..1]m) {\n"
            "  # -- block --\n"
            "  a facing #N.   # a trailing comment\n"
            "  T footprint_share {a:0.5}#.\n"
            "  a @project:lootable yes.\n"
            "}\n"
        )
        doc = parser.parse(text)
        self.assertEqual(doc.errors, [])
        t = doc.regions[0].triples
        self.assertEqual(t[0].value, "N")
        self.assertEqual(t[0].explicit_mark, "#")
        self.assertEqual(t[0].comment, "a trailing comment")
        self.assertEqual(t[1].explicit_mark, "#")
        self.assertTrue(t[2].enrichment)
        self.assertIn("@project:lootable", doc.enrichment_predicates)

    def test_modifier_forms(self):
        text = (
            "@gsql v0.1\n"
            "region(id=T, bbox=[0..1, 0..1, 0..1]m) {\n"
            "  a located_at [1.0, 2.0, 0.0]m @ yaw=90°.\n"
            "  a connected_to b via=door1.\n"
            "  a offset (dir=S, d=0.4m).\n"
            "}\n"
        )
        doc = parser.parse(text)
        self.assertEqual(doc.errors, [])
        t = doc.regions[0].triples
        self.assertEqual(t[0].modifiers["yaw"], {"num": 90.0, "unit": "°"})
        self.assertEqual(t[1].modifiers["via"], "door1")
        self.assertEqual(t[2].modifiers["dir"], "S")


# ------------------------------------------------------------------ callables

class TestCallables(unittest.TestCase):
    def setUp(self):
        self.snap = load_office()
        self.org = organize(self.snap)
        self.rels = compute_relations(self.snap, self.org)

    def test_expand_instances_legal_and_idempotent(self):
        a = cb.expand(self.snap, self.org, "desk", "instances")
        b = cb.expand(self.snap, self.org, "desk", "instances")
        self.assertEqual(a, b)
        doc = parser.parse(a)
        self.assertEqual(doc.errors, [])
        self.assertTrue(doc.regions[0].find("desk", "pose"))

    def test_expand_stats_scatter_cluster(self):
        snap = make_scatter()
        org = organize(snap)
        target = org.clusters[0].name
        out = cb.expand(snap, org, target, "stats")
        doc = parser.parse(out)
        self.assertEqual(doc.errors, [])
        self.assertTrue(doc.regions[0].find(target, "count"))

    def test_compare(self):
        out = cb.compare(self.snap, self.org, "desk", self.snap, self.org, "chair", "size")
        doc = parser.parse(out)
        self.assertEqual(doc.errors, [])
        self.assertTrue(doc.regions[0].find("desk", "larger_than"))

    def test_relation_trace(self):
        out = cb.relation_trace(self.snap, self.org, self.rels, "chair", "any", 2)
        doc = parser.parse(out)
        self.assertEqual(doc.errors, [])
        self.assertGreater(len(doc.regions[0].triples), 0)

    def test_breakdown(self):
        out = cb.breakdown(self.snap, self.org, "asset_class")
        doc = parser.parse(out)
        self.assertEqual(doc.errors, [])
        self.assertTrue(doc.regions[0].find("staticmesh", "count"))

    def test_bad_target_message(self):
        with self.assertRaises(cb.CallableError):
            cb.expand(self.snap, self.org, "sofa", "instances")


if __name__ == "__main__":
    unittest.main(verbosity=2)
