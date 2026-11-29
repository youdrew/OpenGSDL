"""v2.2 waterfall bug + verify_locate.

The waterfall report: a cluster's reported `at` (the centroid) fell in empty
space between far-apart members, so probing there found 0 instances. Fix =
`located_at` returns the medoid (a real member); `geo_center` keeps the centroid
for relations. Plus locate surfaces cluster `spread`, and a new verify_locate
tool cross-checks a cached `at` against a live probe."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from gsdl import encoder as enc
from gsdl.clustering import Subject, organize
from gsdl.model import Group, Instance
from gsdl.relations import compute_relations
from mcp_server import locate_tools as lt
from tools.mock_ue_responder import answer

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "office_probe.json"


def _group(short="waterfall_flat_h2_w15", cls="Foliage", size=(2.0, 2.0, 10.0), n=3):
    return Group(asset=f"/Game/Res/{short}.{short}", short=short, cls=cls,
                 mesh_size=size, n_total=n)


def _inst(g, x, y, z=-65.0):
    return Instance(x=x, y=y, z_bottom=z, yaw=0.0,
                    sx=g.mesh_size[0], sy=g.mesh_size[1], sz=g.mesh_size[2], group=g)


# ------------------------------------------------------------- medoid vs centroid

class TestMedoidLocatedAt(unittest.TestCase):
    def _dumbbell(self):
        """Two tight members + one far member: the centroid lands in empty space
        between the tight pair and the far one (the waterfall failure mode)."""
        g = _group()
        m1 = _inst(g, -2090.0, -38.0)
        m2 = _inst(g, -2085.0, -37.0)
        m3 = _inst(g, -1900.0, -30.0)
        return Subject(name="waterfall_flat_h2_w15_c1", kind="cluster",
                       group=g, members=[m1, m2, m3]), (m1, m2, m3)

    def test_located_at_is_a_real_member(self):
        s, members = self._dumbbell()
        at = s.located_at
        member_xy = {(m.x, m.y) for m in members}
        self.assertIn((at[0], at[1]), member_xy)          # a real instance, not empty space
        self.assertEqual(at[2], min(m.z_bottom for m in [members[1]]))  # medoid's own z

    def test_located_at_is_not_the_empty_centroid(self):
        s, _ = self._dumbbell()
        cx, cy = s.centroid                               # (-2025, -35): between the groups
        self.assertNotEqual((s.located_at[0], s.located_at[1]), (cx, cy))

    def test_medoid_is_nearest_member_to_centroid(self):
        s, (m1, m2, m3) = self._dumbbell()
        self.assertEqual((s.located_at[0], s.located_at[1]), (m2.x, m2.y))  # m2 nearest centroid

    def test_geo_center_stays_the_centroid_for_relations(self):
        s, _ = self._dumbbell()
        self.assertEqual(s.geo_center, s.centroid)        # relations/dist unchanged

    def test_single_member_cluster_uses_that_member(self):
        g = _group(n=1)
        m = _inst(g, -100.0, 50.0)
        s = Subject(name="x_c1", kind="cluster", group=g, members=[m])
        self.assertEqual(s.located_at, (m.x, m.y, m.z_bottom))

    def test_instance_subject_unchanged(self):
        g = _group(n=1)
        m = _inst(g, 7.0, 8.0, z=1.0)
        s = Subject(name="x", kind="instance", group=g, members=[m])
        self.assertEqual(s.located_at, (7.0, 8.0, 1.0))


# ------------------------------------------------------------------- spread flag

class TestSpread(unittest.TestCase):
    class _Stub:
        def __init__(self, kind, bound):
            self.kind = kind
            self.bound_size = bound

    def test_large_cluster_gets_spread(self):
        h = {}
        lt._attach_spread(h, self._Stub("cluster", (200.0, 15.0, 30.0)))
        self.assertEqual(h["spread"], (200.0, 15.0))

    def test_small_cluster_no_spread(self):
        h = {}
        lt._attach_spread(h, self._Stub("cluster", (3.0, 3.0, 3.0)))
        self.assertNotIn("spread", h)

    def test_instance_no_spread(self):
        h = {}
        lt._attach_spread(h, self._Stub("instance", (1.0, 1.0, 1.0)))
        self.assertNotIn("spread", h)

    def test_cook_renders_spread_and_note(self):
        hits = [{"name": "waterfall_c1", "region": "R6", "at": (-2085.0, -37.0, -65.0),
                 "count": 3, "spread": (200.0, 15.0)}]
        text = lt.cook_locate_text(hits, ["R6"], "L1", "o", ["*waterfall*"])
        squeezed = " ".join(text.split())
        self.assertIn("spread:[200.0×15.0]m", squeezed)
        self.assertIn("representative member (medoid)", squeezed)


# ------------------------------------------------------------------- verify_core

class TestVerifyCore(unittest.TestCase):
    def _claim(self, radius=15.0):
        return {"name": "waterfall_flat_h2_w15_c1", "base": "waterfall_flat_h2_w15",
                "at": (-2085.0, -37.0, -65.0), "count": 3, "region": "R6", "radius": radius}

    def test_pass_when_asset_is_live(self):
        probe = {"total_instances": 2, "groups": [
            {"short": "waterfall_flat_h2_w15", "n": 2,
             "instances": [[-2085.0, -37.0, -65.0, 0, 2, 2, 10]]}]}
        r = lt.verify_core(self._claim(), probe)
        self.assertEqual(r["verdict"], "PASS")
        self.assertEqual(r["matched_count"], 2)
        self.assertAlmostEqual(r["nearest"], 0.0, places=1)

    def test_mismatch_when_nothing_loaded(self):
        r = lt.verify_core(self._claim(), {"total_instances": 0, "groups": []})
        self.assertEqual(r["verdict"], "MISMATCH")
        self.assertIn("streamed OUT", r["reason"])

    def test_mismatch_when_other_assets_there(self):
        probe = {"total_instances": 5, "groups": [{"short": "grass_leafy", "n": 5}]}
        r = lt.verify_core(self._claim(), probe)
        self.assertEqual(r["verdict"], "MISMATCH")
        self.assertIn("grass_leafy(5)", r["reason"])

    def test_cook_verify_renders_block(self):
        probe = {"total_instances": 0, "groups": []}
        r = lt.verify_core(self._claim(), probe)
        text = lt.cook_verify_text(self._claim(), r, "Vf1", "verify_locate('x') -> Vf1")
        squeezed = " ".join(text.split())
        self.assertIn("verify(id=Vf1", squeezed)
        self.assertIn("claimed_at", squeezed)
        self.assertIn("probe_found", squeezed)
        self.assertIn("verdict MISMATCH", squeezed)


# ------------------------------------------- round-7 Bug 5.1: name normalization

class TestVerifyNameNormalization(unittest.TestCase):
    """A subject name is snake_name(mesh short), which drops the bar before
    trailing digits (grass_tuft_03 -> grass_tuft03); the LIVE probe echoes
    the RAW mesh short WITH the bar. Comparing raw-vs-snaked made every
    foliage/decorative cluster read MISMATCH though the probe plainly saw it
    (3/4 false-negatives). verify_core must normalize both sides."""

    def _claim(self, radius=214.5):
        # base as describe_region would have snaked it from the mesh short
        return {"name": "grass_tuft03_c1", "base": "grass_tuft03",
                "at": (-2304.95, -173.07, -58.21), "count": 49447,
                "region": "R1", "radius": radius}

    def test_snaked_subject_matches_raw_mesh_short(self):
        # probe reports the RAW short (grass_tuft_03) - the pre-fix blind spot;
        # total_instances is huge so the probe clearly DID see the foliage
        probe = {"total_instances": 62062, "groups": [
            {"short": "grass_tuft_03", "n": 49447,
             "instances": [[-2304.95, -173.07, -58.21, 0, 2, 2, 1]]},
            {"short": "grass_weed_07a", "n": 12615}]}
        r = lt.verify_core(self._claim(), probe)
        self.assertEqual(r["verdict"], "PASS")
        self.assertEqual(r["matched_count"], 49447)
        self.assertAlmostEqual(r["nearest"], 0.0, places=1)

    def test_engine_prefixed_short_also_matches(self):
        # SM_Desk_01 -> subject desk01; probe still echoes the raw prefixed short
        claim = {"name": "desk01_c1", "base": "desk01", "at": (0.0, 0.0, 0.0),
                 "count": 3, "region": "R1", "radius": 10.0}
        probe = {"total_instances": 3, "groups": [{"short": "SM_Desk_01", "n": 3,
                 "instances": [[0.0, 0.0, 0.0, 0, 1, 1, 1]]}]}
        self.assertEqual(lt.verify_core(claim, probe)["verdict"], "PASS")

    def test_normalization_does_not_over_match_a_different_asset(self):
        # a genuinely different asset loaded there must still be MISMATCH
        probe = {"total_instances": 500,
                 "groups": [{"short": "rock_dirtpile_02", "n": 500}]}
        r = lt.verify_core(self._claim(), probe)
        self.assertEqual(r["verdict"], "MISMATCH")
        self.assertIn("rock_dirtpile02(500)", r["reason"])


# ------------------------------------------------------ verify_locate over bridge

class TestVerifyLocateE2E(unittest.TestCase):
    def setUp(self):
        import mcp_server.server as srv
        self.srv = srv
        self.tmp = tempfile.TemporaryDirectory()
        srv._bridge.exchange_dir = Path(self.tmp.name)
        srv._store.clear()
        raw = json.loads(FIXTURE.read_text(encoding="utf-8"))
        snap = self._snap(raw)
        self.T = srv.mcp._tool_manager._tools
        self.subject = next(iter(snap[1].by_name))          # a real office subject name

    def _snap(self, raw):
        from gsdl import model
        snap = model.from_probe_json(raw)
        org = organize(snap)
        rel = compute_relations(snap, org)
        self.srv._cache("R1", {"snapshot": snap, "org": org, "relset": rel,
                               "text": enc.encode(snap, org=org, relset=rel),
                               "query": {"bbox": list(snap.region.bbox)}})
        return snap, org

    def tearDown(self):
        self.srv._store.clear()
        self.tmp.cleanup()

    def test_pass_when_probe_echoes_the_scene(self):
        # mock's plain-probe answer returns the office fixture -> the subject is
        # present at the probed point -> PASS.
        raw = json.loads(FIXTURE.read_text(encoding="utf-8"))
        self.srv._bridge.request = lambda q, rid, timeout=None: {**raw, "status": "ok"}
        out = self.T["verify_locate"].fn(self.subject)
        self.assertIn("verify(id=", out)
        self.assertIn("verdict PASS", " ".join(out.split()))

    def test_mismatch_when_probe_empty(self):
        self.srv._bridge.request = lambda q, rid, timeout=None: {
            "status": "ok", "total_instances": 0, "groups": []}
        out = self.T["verify_locate"].fn(self.subject)
        self.assertIn("verdict MISMATCH", " ".join(out.split()))
        self.assertIn("streamed OUT", out)

    def test_unknown_subject_errors(self):
        self.assertIn("ERROR", self.T["verify_locate"].fn("no_such_subject_xyz"))


# --------------------------------------------- round-7 Bug 5.2: radius adapts

class TestVerifyRadiusAdaptsToSpread(unittest.TestCase):
    """radius was hard-capped at 60m, so a 418m-spread field probed only 60m
    (7x too small). It must scale with the cluster's half-extent, still bounded."""

    def setUp(self):
        import mcp_server.server as srv
        self.srv = srv
        self._orig_request = srv._bridge.request
        srv._store.clear()

    def tearDown(self):
        self.srv._bridge.request = self._orig_request
        self.srv._store.clear()

    def _wide_grass(self):
        # members spanning ~418m x ~380m -> a big-spread cluster
        g = _group(short="grass_tuft_03", cls="Foliage", size=(1.0, 1.0, 1.0))
        pts = [(-209.0, -190.0), (209.0, 190.0), (0.0, 0.0), (100.0, -50.0)]
        members = [_inst(g, x, y) for x, y in pts]
        return Subject(name="grass_tuft03_c1", kind="cluster",
                       group=g, members=members)

    def test_radius_covers_half_extent_not_capped_at_60(self):
        from types import SimpleNamespace
        s = self._wide_grass()
        self.srv._store["R1"] = {"org": SimpleNamespace(by_name={s.name: s},
                                                        subjects=[s])}
        captured = {}

        def _req(q, rid, timeout=None):
            captured.update(q)
            return {"status": "ok", "total_instances": 4, "groups": [
                {"short": "grass_tuft_03", "n": 4,
                 "instances": [[-209.0, -190.0, -65.0, 0, 1, 1, 1]]}]}

        self.srv._bridge.request = _req
        tools = self.srv.mcp._tool_manager._tools
        out = tools["verify_locate"].fn("grass_tuft03_c1", "R1")
        self.assertGreater(captured["radius"], 200.0)     # was capped at 60m
        self.assertLessEqual(captured["radius"], 300.0)   # still bounded
        # 5.1 also holds end-to-end: snaked subject matches the raw probe short
        self.assertIn("verdict PASS", " ".join(out.split()))


if __name__ == "__main__":
    unittest.main()
