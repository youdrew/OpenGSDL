"""Merged semantic MCP tools: local-first reads with cloud supplement and origin labels."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mcp_server import semantic_layer_tools
from semantic_fixtures import snapshot, LID, FID


OTHER_LID = str(uuid.uuid4())
OTHER_FID = str(uuid.uuid4())


class FakeMcp:
    def __init__(self):
        self.tools = {}

    def tool(self, **_kwargs):
        def decorate(fn):
            self.tools[fn.__name__] = fn
            return fn
        return decorate


class MergedSemanticToolsTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        env = patch.dict(os.environ, {"NEUROMAP_SEMANTIC_ROOT": str(self.root)})
        env.start()
        self.addCleanup(env.stop)
        self.mcp = FakeMcp()
        semantic_layer_tools.register(self.mcp, None)

    def save(self, body=None, folder="场景设计/file"):
        body = body or snapshot()
        target = self.root / folder
        target.mkdir(parents=True, exist_ok=True)
        (target / "layer.json").write_text(json.dumps(body["layer"], ensure_ascii=False), encoding="utf-8-sig")
        for relative, text in body["documents"].items():
            path = target / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8", newline="\n")
        return target

    def cloud_list(self, rows):
        return patch.object(semantic_layer_tools, "_get",
                            return_value=json.dumps({"ok": True, "layers": rows}, ensure_ascii=False))

    def cloud_down(self):
        return patch.object(semantic_layer_tools, "_get",
                            return_value=json.dumps({"ok": False, "error": "Semantic cloud request failed"}))

    def test_list_merges_local_and_cloud_with_origin_labels(self):
        self.save()
        rows = [{"layer_uuid": LID, "name": "乙区", "category": "场景设计", "space_no": "501",
                 "feature_count": 1, "revision": 7, "published_at": 1.0, "source": {}},
                {"layer_uuid": OTHER_LID, "name": "仅云端", "category": "场景设计", "space_no": "501",
                 "feature_count": 2, "revision": 3, "published_at": 2.0, "source": {}}]
        with self.cloud_list(rows):
            result = json.loads(self.mcp.tools["list_semantic_layers"]("WLarge_N"))
        self.assertTrue(result["ok"])
        self.assertEqual(result["sources"], {"local": "ok", "cloud": "ok"})
        by_id = {row["layer_uuid"]: row for row in result["layers"]}
        self.assertEqual(by_id[LID]["origin"], "both")
        self.assertEqual(by_id[LID]["published"], {"revision": 7, "published_at": 1.0})
        self.assertEqual(by_id[LID]["relative_path"], "场景设计/file/layer.json")
        self.assertEqual(by_id[OTHER_LID]["origin"], "cloud")
        self.assertNotIn("relative_path", by_id[OTHER_LID])

    def test_list_survives_cloud_outage_and_reports_sources(self):
        self.save()
        with self.cloud_down():
            result = json.loads(self.mcp.tools["list_semantic_layers"]("WLarge_N"))
        self.assertTrue(result["ok"])
        self.assertEqual(result["sources"]["local"], "ok")
        self.assertIn("cloud request failed", result["sources"]["cloud"])
        self.assertEqual([row["origin"] for row in result["layers"]], ["local"])

    def test_list_fails_only_when_both_sources_fail(self):
        with self.cloud_down():
            result = json.loads(self.mcp.tools["list_semantic_layers"]("WLarge_N"))
        self.assertTrue(result["ok"])  # empty local root is a healthy local source
        self.assertEqual(result["layers"], [])
        with patch.object(semantic_layer_tools.local_semantics, "catalog", side_effect=OSError("disk gone")), \
                self.cloud_down():
            result = json.loads(self.mcp.tools["list_semantic_layers"]("WLarge_N"))
        self.assertFalse(result["ok"])
        self.assertIn("disk gone", result["error"])

    def test_get_prefers_local_and_marks_publication(self):
        self.save()
        cloud_snapshot = snapshot(revision=9)
        with patch.object(semantic_layer_tools, "_get",
                          return_value=json.dumps({"ok": True, **cloud_snapshot, "revision": 9, "published_at": 3.0},
                                                  ensure_ascii=False)):
            result = json.loads(self.mcp.tools["get_semantic_layer"]("WLarge_N", LID))
        self.assertTrue(result["ok"])
        self.assertEqual(result["origin"], "local")
        self.assertTrue(result["also_published"])
        self.assertEqual(result["published"], {"revision": 9, "published_at": 3.0})
        self.assertEqual(result["documents"]["regions/" + FID + ".md"], "# 城门\n\n人可以阅读的设计文档。")

    def test_get_falls_back_to_cloud_when_absent_locally(self):
        cloud_snapshot = snapshot(revision=4)
        with patch.object(semantic_layer_tools, "_get",
                          return_value=json.dumps({"ok": True, **cloud_snapshot}, ensure_ascii=False)):
            result = json.loads(self.mcp.tools["get_semantic_layer"]("WLarge_N", LID))
        self.assertTrue(result["ok"])
        self.assertEqual(result["origin"], "cloud")
        self.assertEqual(result["layer"]["layer_uuid"], LID)

    def test_get_reports_absence_only_after_both_sources(self):
        with self.cloud_down():
            result = json.loads(self.mcp.tools["get_semantic_layer"]("WLarge_N", LID))
        self.assertFalse(result["ok"])
        self.assertIn("not found", result["error"])

    def cloud_hit(self, layer_uuid, feature_uuid, distance):
        return {"feature": {"uuid": feature_uuid, "name": "云端要素"}, "markdown": "",
                "distance_cm": distance, "matched_geometry_uuids": [feature_uuid], "schema_version": 1,
                "layer_uuid": layer_uuid, "repository_uuid": "repo", "revision": 2,
                "space_no": "501", "source": {}}

    def test_query_merges_sources_and_local_wins_duplicates(self):
        self.save()
        cloud = {"ok": True, "space_no": "501", "truncated": False,
                 "hits": [self.cloud_hit(LID, FID, 0), self.cloud_hit(OTHER_LID, OTHER_FID, 25)]}
        with patch.object(semantic_layer_tools, "_get", return_value=json.dumps(cloud, ensure_ascii=False)):
            result = json.loads(self.mcp.tools["query_semantic_features"]("WLarge_N", 10, 10))
        self.assertTrue(result["ok"])
        self.assertEqual(result["sources"], {"local": "ok", "cloud": "ok"})
        self.assertEqual(result["total"], 2)
        local_hit, cloud_hit = result["hits"]
        self.assertEqual((local_hit["feature_uuid"], local_hit["origin"]), (FID, "local"))
        self.assertIn("markdown_excerpt", local_hit)  # local shape, not the cloud row
        self.assertEqual((cloud_hit["feature"]["uuid"], cloud_hit["origin"]), (OTHER_FID, "cloud"))

    def test_query_reports_local_failure_but_serves_cloud(self):
        cloud = {"ok": True, "space_no": "501", "truncated": False, "hits": [self.cloud_hit(LID, FID, 0)]}
        with patch.object(semantic_layer_tools.local_semantics, "query",
                          side_effect=OSError("disk gone")), \
                patch.object(semantic_layer_tools, "_get", return_value=json.dumps(cloud, ensure_ascii=False)):
            result = json.loads(self.mcp.tools["query_semantic_features"]("WLarge_N", 10, 10))
        self.assertTrue(result["ok"])
        self.assertIn("disk gone", result["sources"]["local"])
        self.assertEqual([hit["origin"] for hit in result["hits"]], ["cloud"])

    def test_query_fails_only_when_both_sources_fail(self):
        with self.cloud_down():
            result = json.loads(self.mcp.tools["query_semantic_features"]("WLarge_N", 10, 10))
        self.assertTrue(result["ok"])  # healthy empty local root
        self.assertEqual(result["hits"], [])
        with patch.object(semantic_layer_tools.local_semantics, "query", side_effect=OSError("disk gone")), \
                self.cloud_down():
            result = json.loads(self.mcp.tools["query_semantic_features"]("WLarge_N", 10, 10))
        self.assertFalse(result["ok"])

    def test_map_key_is_still_required_before_any_source(self):
        with patch.object(semantic_layer_tools, "_get") as raw, \
                patch.object(semantic_layer_tools.local_semantics, "catalog") as catalog:
            for tool, args in (("list_semantic_layers", ("",)),
                               ("get_semantic_layer", ("", LID)),
                               ("query_semantic_features", ("", 0, 0))):
                self.assertFalse(json.loads(self.mcp.tools[tool](*args))["ok"])
            raw.assert_not_called()
            catalog.assert_not_called()


if __name__ == "__main__":
    unittest.main()
