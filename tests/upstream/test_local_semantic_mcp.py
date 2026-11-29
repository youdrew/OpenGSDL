"""Saved local semantics: discovery, geometry, provenance, boundaries and real MCP."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mcp_server import local_semantic_tools
from vector_atlas import local_semantics as local, semantic_layers as schema
from semantic_fixtures import compound, shape, png, snapshot, LID, FID, MD


class LocalSemanticTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.project = Path(self.temp.name).resolve()
        (self.project / "Test.uproject").write_text("{}", encoding="utf-8")
        self.root = self.project / "ConfigArt/NeuroMap/Semantics"
        env = patch.dict(os.environ, {"NEUROMAP_PROJECT_DIR": str(self.project), "NEUROMAP_SEMANTIC_ROOT": ""})
        env.start()
        self.addCleanup(env.stop)

    def save(self, body=None, folder="场景设计/file"):
        body = body or compound()
        target = self.root / folder
        target.mkdir(parents=True, exist_ok=True)
        (target / "layer.json").write_text(json.dumps(body["layer"], ensure_ascii=False), encoding="utf-8-sig")
        for relative, text in body["documents"].items():
            path = target / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8", newline="\n")
        return target

    def ini(self, relative, root, encoding="utf-8"):
        target = self.project / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(f'[{local.SECTION}]\nSemanticLayersRoot=(Path="{root}")\n', encoding=encoding)

    def test_missing_root_is_reported_without_creation(self):
        result = local.search()
        self.assertTrue(result["ok"] and result["complete"])
        self.assertFalse(result["root_exists"])
        self.assertEqual(result["maps"], [])
        self.assertEqual(result["root_origin"], "project_default")
        self.assertFalse(self.root.exists())

    def test_config_root_precedence_and_utf16_editor_settings(self):
        default = self.project / "Default semantics"
        saved = self.project / "自定义语义"
        self.ini("Config/DefaultEditorPerProjectUserSettings.ini", default)
        self.assertEqual(local.resolve_root(), (default, "editor_settings"))
        self.ini("Saved/Config/Windows/EditorPerProjectUserSettings.ini", saved, "utf-16")
        self.assertEqual(local.resolve_root(), (saved, "editor_settings"))
        with patch.dict(os.environ, {"NEUROMAP_SEMANTIC_ROOT": str(self.root)}):
            self.assertEqual(local.resolve_root(), (self.root, "NEUROMAP_SEMANTIC_ROOT"))
        self.ini("Saved/Config/Windows/EditorPerProjectUserSettings.ini", "")
        self.assertEqual(local.resolve_root(), (self.root, "project_default"))

    def test_conflicting_platforms_and_relative_roots_are_not_guessed(self):
        self.ini("Saved/Config/Windows/EditorPerProjectUserSettings.ini", self.root)
        self.ini("Saved/Config/WindowsEditor/EditorPerProjectUserSettings.ini", self.project / "other")
        with self.assertRaisesRegex(schema.LayerError, "disagree"):
            local.resolve_root()
        with patch.dict(os.environ, {"NEUROMAP_SEMANTIC_ROOT": "relative"}):
            with self.assertRaisesRegex(schema.LayerError, "absolute"):
                local.resolve_root()

    def test_discover_then_search_names_summaries_and_markdown(self):
        body = compound()
        body["layer"]["features"][0]["summary"] = "城防沿线保持连续"
        self.save(body)
        result = local.search()
        self.assertEqual(result["maps"], [{"map_key": "WLarge_N", "spaces": ["501"]}], result)
        self.assertEqual(result["total"], 1)
        self.assertEqual(result["results"][0]["kind"], "file")
        for word in ("城门", "城防", "人可以阅读"):
            with self.subTest(word=word):
                found = local.search("WLarge_N", word)["results"]
                self.assertEqual(len(found), 1)
                self.assertEqual(found[0]["feature_uuid"], FID)
                self.assertEqual(found[0]["source"]["kind"], "local_saved")
                self.assertEqual(found[0]["source"]["publication_status"], "unknown")
        self.assertEqual(local.search("WLarge_N", "文件总体设计")["results"][0]["kind"], "file")
        self.assertEqual(local.search("different-map")["results"], [])
        with self.assertRaisesRegex(schema.LayerError, "map_key"):
            local.search(query="城门")

    def test_search_pagination_file_and_space_filters(self):
        self.save()
        first = local.search("WLarge_N", limit=1)
        second = local.search("WLarge_N", limit=1, offset=first["next_offset"])
        self.assertEqual(first["total"], 2)
        self.assertEqual(first["results"][0]["kind"], "file")
        self.assertEqual(second["results"][0]["kind"], "semantic")
        self.assertIsNone(second["next_offset"])
        self.assertEqual(local.search("WLarge_N", layer_uuid=LID.upper())["total"], 2)
        self.assertEqual(local.search("WLarge_N", layer_uuid=str(uuid.uuid4()))["total"], 0)
        self.assertEqual(local.search("WLarge_N", space_no="1")["total"], 0)
        for kwargs in ({"limit": 0}, {"limit": 101}, {"offset": -1}, {"offset": True}, {"query": "x" * 257}):
            with self.subTest(kwargs=kwargs), self.assertRaises(schema.LayerError):
                local.search("WLarge_N", **kwargs)

    def test_file_and_semantic_documents_have_paging_and_snapshot_hash(self):
        body = compound()
        folder = self.save(body)
        page = local.document("WLarge_N", LID, max_chars=5)
        self.assertEqual(page["markdown"], body["documents"]["document.md"][:5])
        self.assertEqual(page["next_offset"], 5)
        digest = page["source"]["content_sha256"]
        next_page = local.document("WLarge_N", LID, offset=5, expected_hash=digest)
        self.assertEqual(page["markdown"] + next_page["markdown"], body["documents"]["document.md"])
        feature = local.document("WLarge_N", LID, FID.upper())
        self.assertEqual(feature["markdown"], body["documents"][MD])
        self.assertEqual(feature["shape_count"], 4)
        self.assertEqual(feature["geometry_types"], ["path", "point", "polygon", "sublevels"])
        self.assertNotIn("geometries", feature)
        (folder / "document.md").write_text("新版文档", encoding="utf-8")
        with self.assertRaisesRegex(schema.LayerError, "changed"):
            local.document("WLarge_N", LID, offset=5, expected_hash=digest)
        with self.assertRaisesRegex(schema.LayerError, "not found"):
            local.document("WLarge_N", LID, str(uuid.uuid4()))

    def test_v1_compatibility_and_no_history_read_or_rewrite(self):
        body = snapshot()
        body["layer"]["history_path"] = "history.json"
        folder = self.save(body)
        (folder / "history.json").write_text("history is deliberately not valid JSON", encoding="utf-8")
        before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in self.root.rglob("*") if p.is_file()}
        with patch.object(schema, "load_history", side_effect=AssertionError("history read")), \
                patch.object(schema, "resolve_document_endpoint", side_effect=AssertionError("network config lookup")):
            self.assertEqual(local.search("WLarge_N")["total"], 2)
            self.assertEqual(local.document("WLarge_N", LID)["markdown"], "")
            self.assertEqual(local.document("WLarge_N", LID, FID)["markdown"], body["documents"][MD])
            self.assertEqual(local.query("WLarge_N", 10, 10)["hits"][0]["matched_geometry_uuids"], [FID])
        after = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in self.root.rglob("*") if p.is_file()}
        self.assertEqual(before, after)

    def test_spatial_holes_boundary_radius_height_and_disconnected_sublevels(self):
        self.save()
        cases = [(10, 10, {}, 1), (50, 50, {}, 0), (30, 50, {}, 1),
                 (50, 50, {"radius_cm": 19}, 0), (50, 50, {"radius_cm": 20}, 1),
                 (80, 80, {"z": 11}, 0), (80, 80, {"z": 5}, 1),
                 (150, 15, {"z": 10000}, 1), (205, 205, {}, 1),
                 (305, 305, {}, 1), (250, 250, {}, 0)]
        for x, y, params, total in cases:
            with self.subTest(x=x, y=y, params=params):
                self.assertEqual(local.query("WLarge_N", x, y, **params)["total"], total)
        hit = local.query("WLarge_N", 10, 10)["hits"][0]
        self.assertEqual(hit["matched_geometry_count"], 2)
        self.assertEqual(hit["feature_uuid"], FID)
        self.assertFalse(hit["matched_geometry_uuids_truncated"])
        for params in ({"x": float("nan")}, {"radius_cm": -1}, {"z": float("inf")}):
            with self.subTest(params=params), self.assertRaises(schema.LayerError):
                local.query(**({"map_key": "WLarge_N", "x": 0, "y": 0} | params))

    def test_multi_space_is_explicit_and_query_hits_are_paged(self):
        self.save()
        second = compound()
        second["layer"].update(layer_uuid=str(uuid.uuid4()), space_no="1")
        self.save(second, "other/file")
        with self.assertRaisesRegex(schema.LayerError, "multiple spaces"):
            local.query("WLarge_N", 10, 10)
        result = local.query("WLarge_N", 10, 10, space_no="1")
        self.assertEqual(result["hits"][0]["layer_uuid"], second["layer"]["layer_uuid"])
        second["layer"]["space_no"] = "501"
        self.save(second, "other/file")
        first = local.query("WLarge_N", 10, 10, limit=1)
        last = local.query("WLarge_N", 10, 10, limit=1, offset=first["next_offset"])
        self.assertEqual(first["total"], 2)
        self.assertNotEqual(first["hits"][0]["layer_uuid"], last["hits"][0]["layer_uuid"])
        self.assertIsNone(last["next_offset"])

    def test_many_matching_shapes_return_one_hit_with_bounded_identifiers(self):
        body = compound()
        body["layer"]["features"][0]["geometries"] = [shape("point", [[0, 0, 0]]) for _ in range(105)]
        self.save(body)
        result = local.query("WLarge_N", 0, 0)
        self.assertEqual(result["total"], 1)
        hit = result["hits"][0]
        self.assertEqual(hit["matched_geometry_count"], 105)
        self.assertEqual(len(hit["matched_geometry_uuids"]), 100)
        self.assertTrue(hit["matched_geometry_uuids_truncated"])

    def test_invalid_and_duplicate_files_are_visible_and_block_exact_reads(self):
        self.save()
        folder = self.save(folder="bad/file")
        for manifest in ("broken JSON", json.dumps(compound()["layer"])):
            (folder / "layer.json").write_text(manifest, encoding="utf-8")
            result = local.search()
            self.assertFalse(result["complete"])
            self.assertTrue(result["warnings"])
            for operation in (lambda: local.document("WLarge_N", LID), lambda: local.query("WLarge_N", 0, 0)):
                with self.assertRaisesRegex(schema.LayerError, "incomplete"):
                    operation()

    def test_missing_document_and_path_escape_fail_closed(self):
        body = compound()
        del body["documents"][MD]
        self.save(body)
        self.assertFalse(local.search()["complete"])
        body["layer"]["features"][0]["description_path"] = "../secret.md"
        self.save(body)
        self.assertFalse(local.search()["complete"])

    def test_scan_limits_are_reported_not_silent_empty_success(self):
        self.save()
        for name, value in (("MAX_FILES", 0), ("MAX_ENTRIES", 0), ("MAX_MANIFEST_BYTES", 1), ("MAX_SCAN_BYTES", 1)):
            with self.subTest(limit=name), patch.object(local, name, value):
                result = local.search()
                self.assertFalse(result["complete"])
                self.assertIn("limit", result["warnings"][0]["error"])

    def test_changed_document_is_detected_during_read(self):
        folder = self.save()
        original = local._stamp
        calls = 0
        def changing(path):
            nonlocal calls
            stamp = original(path)
            calls += 1
            return (*stamp[:3], stamp[3] + (1 if calls > 1 else 0))
        with patch.object(local, "_stamp", side_effect=changing):
            with self.assertRaisesRegex(schema.LayerError, "changed"):
                local._read(folder / MD, folder, 4096, [4096], {})

    def test_linked_documents_are_not_followed(self):
        folder = self.save()
        target = self.project / "external.md"
        target.write_text("must not appear", encoding="utf-8")
        (folder / MD).unlink()
        try:
            (folder / MD).symlink_to(target)
        except OSError as exc:
            self.skipTest(f"Host cannot create test symlinks: {exc}")
        result = local.search()
        self.assertFalse(result["complete"])
        self.assertIn("links", result["warnings"][0]["error"])
        self.assertNotIn("must not appear", json.dumps(result))

    def test_windows_reparse_attributes_and_linked_root_are_rejected(self):
        # Covers the Windows Junction flag even on hosts that cannot create links.
        info = SimpleNamespace(st_mode=0, st_file_attributes=0x400)
        with patch.object(Path, "lstat", return_value=info):
            self.assertTrue(local._linked(Path("junction")))
        folder = self.save()
        original = local._linked
        with patch.object(local, "_linked", side_effect=lambda p: p == folder or original(p)):
            result = local.search()
            self.assertFalse(result["complete"])
            self.assertIn("Linked directory", result["warnings"][0]["error"])
        with patch.object(local, "_linked", side_effect=lambda p: p == self.root or original(p)):
            with self.assertRaisesRegex(schema.LayerError, "junctions"):
                local.resolve_root()

    def test_windows_ctime_difference_is_not_mistaken_for_changed_content(self):
        first = SimpleNamespace(st_dev=1, st_ino=2, st_size=3, st_mtime_ns=4, st_ctime_ns=5)
        second = SimpleNamespace(st_dev=1, st_ino=2, st_size=3, st_mtime_ns=4, st_ctime_ns=6)
        self.assertEqual(local._stat_identity(first), local._stat_identity(second))

    def test_image_must_be_an_actual_reference_in_the_selected_document(self):
        body = compound()
        url = "https://shots.test/api/sem/images/" + "a" * 64 + ".png"
        literal = "https://shots.test/api/sem/images/" + "b" * 64 + ".png"
        body["documents"]["document.md"] = f"![参考]({url})\n`![仅示例]({literal})`"
        self.save(body)
        with patch.object(schema, "resolve_document_endpoint", return_value=("https://shots.test", "test-key")), \
                patch.object(schema, "verified_image", return_value=(png(), "png")) as fetch:
            self.assertTrue(local.image("WLarge_N", LID, "", url).startswith(b"\x89PNG"))
            fetch.assert_called_once_with(url, "https://shots.test", "test-key")
            fetch.reset_mock()
            for feature, candidate in ((FID, url), ("", literal), ("", "file:///secret"), ("", "http://127.0.0.1/private")):
                with self.subTest(feature=feature, candidate=candidate), self.assertRaises(schema.LayerError):
                    local.image("WLarge_N", LID, feature, candidate)
            fetch.assert_not_called()

    def test_tool_errors_and_response_budget(self):
        self.assertFalse(json.loads(local_semantic_tools._call(local.search, query="城门"))["ok"])
        result = local_semantic_tools._call(lambda: {"markdown": "字" * 50000})
        self.assertFalse(json.loads(result)["ok"])
        self.assertIn("128 KiB", result)

    def test_stdio_registration_and_local_calls_preserve_published_tools(self):
        """A fresh server over real MCP transport, no editor or cloud dependency."""
        import anyio
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        self.save()
        entry = Path(__file__).resolve().parents[2] / "src/mcp_server/server.py"
        params = StdioServerParameters(command=sys.executable, args=["-B", str(entry)],
            env={**os.environ, "PYTHONUTF8": "1", "PYTHONDONTWRITEBYTECODE": "1"})

        async def run():
            with anyio.fail_after(40):
                async with stdio_client(params) as (read, write):
                    async with ClientSession(read, write) as session:
                        initialized = await session.initialize()
                        self.assertIn("search_local_semantics", initialized.instructions)
                        tools = {tool.name: tool for tool in (await session.list_tools()).tools}
                        for name in ("list_semantic_layers", "get_semantic_layer", "query_semantic_features", "get_semantic_image",
                                     "search_local_semantics", "get_local_semantic_document", "query_local_semantics", "get_local_semantic_image"):
                            self.assertIn(name, tools)
                        self.assertTrue(tools["search_local_semantics"].annotations.readOnlyHint)
                        for name, arguments in (("search_local_semantics", {}),
                            ("get_local_semantic_document", {"map_key": "WLarge_N", "layer_uuid": LID}),
                            ("query_local_semantics", {"map_key": "WLarge_N", "x": 10, "y": 10})):
                            response = await session.call_tool(name, arguments)
                            self.assertFalse(response.isError, response)
                            result = json.loads(response.content[0].text)
                            self.assertTrue(result["ok"], result)
                            self.assertTrue(result["complete"])
                        blocked = await session.call_tool("search_local_semantics", {"query": "城门"})
                        self.assertFalse(json.loads(blocked.content[0].text)["ok"])

        asyncio.run(run())
        self.assertFalse((self.project / "Saved/NeuroMap/nm_request.json").exists())


if __name__ == "__main__":
    unittest.main()
