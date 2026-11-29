"""Optionally check shared examples against the existing NeuroMap Python core."""

import importlib
import json
import os
from pathlib import Path
import sys
import unittest


HERE = Path(__file__).resolve().parent


class ExistingNeuroMapTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        configured = os.environ.get("NEUROMAP_PYTHON")
        if not configured:
            raise unittest.SkipTest("Set NEUROMAP_PYTHON to run the existing GSDL implementation")
        source = Path(configured).resolve()
        if not (source / "gsdl" / "model.py").is_file():
            raise ValueError(f"Invalid NeuroMap Python directory: {source}")
        sys.path.insert(0, str(source))
        cls.addClassCleanup(lambda: sys.path.remove(str(source)))
        cls.model = importlib.import_module("gsdl.model")
        if Path(cls.model.__file__).resolve().parent.parent != source:
            raise RuntimeError("A different gsdl package is already imported")
        cls.encoder = importlib.import_module("gsdl.encoder")
        cls.parser = importlib.import_module("gsdl.parser")
        cls.vocab = importlib.import_module("gsdl.vocab")
        cls.precision = importlib.import_module("gsdl.precision")
        cls.clustering = importlib.import_module("gsdl.clustering")
        cls.callables = importlib.import_module("gsdl.callables")

    def setUp(self):
        data = json.loads((HERE / "fixtures" / "office.exchange.json").read_text(encoding="utf-8"))
        self.snapshot = self.model.from_probe_json(data["response"])

    def test_existing_lod_and_text_header(self):
        for level in range(4):
            with self.subTest(level=level):
                text = self.encoder.encode(self.snapshot, level=f"LoD{level}")
                self.assertTrue(text.startswith("@gsdl v0.1\n"))
                self.assertEqual(self.parser.parse(text).errors, [])
                self.assertIn("summary (LoD0)", text)
                self.assertEqual("# -- inventory (L1) --" in text, level >= 1)
                self.assertEqual("# -- geometry & role (L2) --" in text, level >= 2)
                self.assertEqual("# -- assets (LoD3) --" in text, level >= 3)

    def test_lod3_expands_cluster_members_when_present(self):
        group = self.model.Group(asset="/Synthetic/Shrub.Shrub", short="Shrub", cls="Foliage", mesh_size=(0.2, 0.2, 0.4), n_total=100)
        group.instances = []
        for index in range(100):
            group.instances.append(self.model.Instance(
                x=0.2 + (index % 10) * 0.1, y=0.2 + (index // 10) * 0.1,
                z_bottom=0, yaw=0, sx=0.2, sy=0.2, sz=0.4, group=group))
        self.snapshot.groups.append(group)
        self.snapshot.total_instances += 100
        organized = self.clustering.organize(self.snapshot)
        self.assertTrue(organized.clusters)
        text = self.encoder.encode(self.snapshot, level="LoD3")
        self.assertIn("# -- instances (LoD3) --", text)
        self.assertEqual(self.parser.parse(text).errors, [])

    def test_same_snapshot_expand_is_repeatable(self):
        organized = self.clustering.organize(self.snapshot)
        first = self.callables.expand(self.snapshot, organized, "desk", "instances")
        second = self.callables.expand(self.snapshot, organized, "desk", "instances")
        self.assertEqual(first, second)
        self.assertTrue(self.parser.parse(first).regions[0].find("desk", "pose"))

    def test_existing_compass(self):
        self.assertEqual(self.vocab.yaw_to_bearing(0), 90)
        self.assertEqual(self.vocab.yaw_to_bearing(90), 0)

    def test_precision_uses_weakest_input(self):
        self.assertEqual(self.precision.weakest("measured", "estimated"), "estimated")
        self.assertEqual(self.precision.classify("measured"), "classified")

    def test_sampled_rows_preserve_original_counts(self):
        self.snapshot.groups[0].n_total = 10
        self.snapshot.total_instances = 12
        self.snapshot.truncated = True
        self.snapshot.sample_fraction = 0.25
        organized = self.clustering.organize(self.snapshot)
        self.assertEqual(sum(subject.count for subject in organized.subjects), 12)


if __name__ == "__main__":
    unittest.main()
