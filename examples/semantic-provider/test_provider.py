from pathlib import Path
import unittest

from provider import FileMetadataProvider, ProviderNotConfigured, YourSemanticProvider, enrich_observation


class ProviderTests(unittest.TestCase):
    def setUp(self):
        self.provider = FileMetadataProvider.from_json(Path(__file__).with_name("assets.json"))

    def test_unconfigured_is_not_an_empty_success(self):
        with self.assertRaises(ProviderNotConfigured):
            YourSemanticProvider().search("宝箱")
        missing = enrich_observation(YourSemanticProvider(), "/Example/Unknown", {"px": 0})
        self.assertEqual(missing["semantic_status"], "provider_not_configured")
        self.assertIsNone(missing["semantics"])

    def test_no_match_and_unlabelled_asset_are_distinct_from_unconfigured(self):
        self.assertEqual(self.provider.search("不存在的标签"), [])
        result = enrich_observation(self.provider, "/Example/Unknown", {"px": 7})
        self.assertEqual(result["semantic_status"], "unlabelled")
        self.assertEqual(result["observation"]["px"], 7)

    def test_same_basename_does_not_transfer_labels(self):
        chest = self.provider.describe("/Example/Props/SM_Chest")
        decor = self.provider.describe("/Example/Decor/SM_Chest")
        self.assertEqual(chest.label, "宝箱")
        self.assertEqual(decor.label, "箱形装饰")
        self.assertIsNone(self.provider.describe("SM_Chest"))
        self.assertEqual([r.asset_path for r in self.provider.search("宝箱")],
                         ["/Example/Props/SM_Chest"])

    def test_authored_semantics_preserve_measurement_and_source(self):
        observation = {"px": 1200, "box": [0, 0, 30, 40], "precision": "measured"}
        result = enrich_observation(self.provider, "/Example/Props/SM_Chest", observation)
        self.assertEqual(result["observation"], observation)
        self.assertEqual(result["semantics"]["source"], "authored_metadata")
        self.assertNotIn("confidence", result["semantics"])
        result["observation"]["box"][0] = 99
        self.assertEqual(observation["box"][0], 0)
        self.assertEqual(self.provider.search("宝箱", categories=["植被"]), [])

    def test_wrong_identity_from_provider_is_rejected(self):
        record = self.provider.describe("/Example/Props/SM_Chest")
        class WrongProvider:
            def describe(self, asset_path):
                return record
        with self.assertRaisesRegex(ValueError, "different asset"):
            enrich_observation(WrongProvider(), "/Example/Decor/SM_Chest", {"px": 4})

    def test_duplicate_asset_identity_is_rejected(self):
        record = self.provider.describe("/Example/Props/SM_Chest")
        with self.assertRaisesRegex(ValueError, "Duplicate asset"):
            FileMetadataProvider([record, record])


if __name__ == "__main__":
    unittest.main()
