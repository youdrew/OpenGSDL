"""Regression coverage for complete registration-based tool export."""

from pathlib import Path
import tempfile
import textwrap
import unittest

from export_neuromap_baseline import build_catalog, render_reference


class ExportTests(unittest.TestCase):
    def setUp(self):
        self.workspace = tempfile.TemporaryDirectory()
        self.addCleanup(self.workspace.cleanup)
        self.python_dir = Path(self.workspace.name) / "Python"
        self.modules = self.python_dir / "mcp_server"
        self.modules.mkdir(parents=True)

    def write_module(self, name, source):
        (self.modules / name).write_text(textwrap.dedent(source), encoding="utf-8")

    def test_nested_registration_constants_and_annotations(self):
        self.write_module("server.py", '''
            from mcp_server import branch as tools
            @mcp.tool()
            def root_tool() -> str:
                """A root tool."""
                raise RuntimeError("Business code must never execute during export")
            tools.register(mcp)
        ''')
        self.write_module("branch.py", '''
            from mcp_server import leaf
            def register(mcp):
                leaf.register(mcp)
        ''')
        self.write_module("constants.py", "LIMIT = 6\n")
        self.write_module("leaf.py", '''
            from mcp_server.constants import LIMIT
            from mcp.types import ToolAnnotations
            def register(mcp):
                @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False))
                def nested_tool(query: str, limit: int = LIMIT) -> str:
                    """A nested tool."""
                    raise RuntimeError("Business code must never execute during export")
        ''')
        self.write_module("orphan.py", '''
            @mcp.tool()
            def never_registered() -> str:
                return "unused"
        ''')
        catalog, _ = build_catalog(self.python_dir)
        tools = {tool["name"]: tool for tool in catalog["tools"]}
        self.assertEqual(set(tools), {"root_tool", "nested_tool"})
        self.assertEqual(catalog["tool_count"], 2)
        self.assertEqual(catalog["registration_edges"], [("server.py", "branch.py"), ("branch.py", "leaf.py")])
        self.assertEqual(tools["nested_tool"]["inputSchema"]["properties"]["limit"]["default"], 6)
        self.assertEqual(tools["nested_tool"]["inputSchema"]["required"], ["query"])
        self.assertTrue(tools["nested_tool"]["annotations"]["readOnlyHint"])
        self.assertFalse(tools["nested_tool"]["annotations"]["destructiveHint"])
        reference = render_reference(catalog)
        self.assertIn("\n## nested_tool\n", reference)
        self.assertNotIn("never_registered", reference)

    def test_new_registered_tool_is_included_without_a_whitelist_change(self):
        self.write_module("server.py", '''
            @mcp.tool()
            def original() -> str:
                return "original"
        ''')
        before, _ = build_catalog(self.python_dir)
        with (self.modules / "server.py").open("a", encoding="utf-8") as source:
            source.write('\n@mcp.tool()\ndef newly_added() -> str:\n    return "new"\n')
        after, _ = build_catalog(self.python_dir)
        self.assertEqual(before["tool_count"], 1)
        self.assertEqual(after["tool_count"], 2)
        self.assertEqual({tool["name"] for tool in after["tools"]}, {"original", "newly_added"})
        self.assertIn("\n## newly_added\n", render_reference(after))

    def test_conditional_registration_requires_review_instead_of_silent_omission(self):
        self.write_module("server.py", '''
            from mcp_server import branch
            if enabled:
                branch.register(mcp)
        ''')
        with self.assertRaisesRegex(ValueError, "Conditional or dynamic registration"):
            build_catalog(self.python_dir)

    def test_duplicate_tool_names_fail_instead_of_overwriting(self):
        self.write_module("server.py", '''
            @mcp.tool(name="duplicate")
            def first() -> str:
                return "first"
            @mcp.tool(name="duplicate")
            def second() -> str:
                return "second"
        ''')
        with self.assertRaisesRegex(ValueError, "Duplicate registered tool duplicate"):
            build_catalog(self.python_dir)


if __name__ == "__main__":
    unittest.main()
