"""Scripted query layer (architecture RFC Phase 1a).

Two suites:
  * sandbox rejection - the attack cases from the RFC risk table (import /
    open / dunder / cache writes / runaway loops / huge range / output flood)
    all come back as "ERROR: ..." text and never escape or mutate anything.
  * script equivalence - the RFC's scope yardstick: a query() script can
    reproduce the read-only cache tools. Byte-identical for the counter-free
    callables (breakdown/expand/compare/relation_trace/region diff via
    compare_regions); modulo the running L#/A# ids for locate/assets
    (normalised before compare).

Mutating tools (tag/persist/load), bridge tools, file readers (skyline's
ref= image compare) and registry reflection (tool_info) are OUT of the
sandbox's scope by design - not tested as equivalences.
"""

from __future__ import annotations

import json
import re
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from gsdl import encoder as enc
from gsdl.clustering import organize
from gsdl.relations import compute_relations
from mcp_server import vision_tools as vt

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "office_probe.json"


def _norm_ids(text: str) -> str:
    """L3 -> LX, A7 -> AX: the only run-to-run variance in locate/assets
    output is the module-level id counter."""
    return re.sub(r"\b([LA])\d+\b", r"\1X", text)


class _Base(unittest.TestCase):
    def setUp(self):
        import mcp_server.server as srv
        self.srv = srv
        self.tmp = tempfile.TemporaryDirectory()
        srv._bridge.exchange_dir = Path(self.tmp.name)
        srv._store.clear()
        self.T = srv.mcp._tool_manager._tools
        # search_subjects defaults its anchor to the last captured view; park
        # the vision caches so leftovers from other test modules cannot skew
        # the tool-vs-script comparison.
        self._saved_vision = (dict(vt._views), dict(vt._skylines))
        vt._views.clear()
        vt._skylines.clear()

    def tearDown(self):
        self.srv._store.clear()
        for store, saved in zip((vt._views, vt._skylines),
                                self._saved_vision):
            store.clear()
            store.update(saved)
        self.tmp.cleanup()

    def _seed(self, rid):
        from gsdl import model
        raw = json.loads(FIXTURE.read_text(encoding="utf-8"))
        snap = model.from_probe_json(raw)
        org = organize(snap)
        rel = compute_relations(snap, org)
        self.srv._cache(rid, {"snapshot": snap, "org": org, "relset": rel,
                              "text": enc.encode(snap, org=org, relset=rel),
                              "query": {}})

    def _q(self, script, **kw):
        return self.T["query"].fn(script, **kw)


# ------------------------------------------------------------ sandbox: reject

class TestSandboxRejects(_Base):
    def test_import_rejected(self):
        out = self._q("import os")
        self.assertTrue(out.startswith("ERROR"), out)
        self.assertIn("Import", out)

    def test_open_rejected(self):
        out = self._q("open('x.txt')")
        self.assertTrue(out.startswith("ERROR"), out)
        self.assertIn("open", out)

    def test_dunder_attribute_rejected(self):
        out = self._q("().__class__")
        self.assertTrue(out.startswith("ERROR"), out)

    def test_dunder_string_literal_rejected(self):
        out = self._q("'a__b'")
        self.assertTrue(out.startswith("ERROR"), out)

    def test_getattr_not_available(self):
        out = self._q("getattr(regions, 'clear')")
        self.assertTrue(out.startswith("ERROR"), out)

    def test_def_rejected(self):
        out = self._q("def f():\n    pass")
        self.assertTrue(out.startswith("ERROR"), out)

    def test_underscore_name_rejected(self):
        out = self._q("_x = 1\n_x")
        self.assertTrue(out.startswith("ERROR"), out)

    def test_cache_method_mutation_rejected(self):
        self._seed("R1")
        out = self._q("regions['R1'].org.by_name.clear()")
        self.assertTrue(out.startswith("ERROR"), out)
        self.assertTrue(self.srv._store["R1"]["org"].by_name)  # untouched

    def test_cache_append_rejected(self):
        self._seed("R1")
        before = len(self.srv._store["R1"]["org"].subjects)
        out = self._q("regions['R1'].org.subjects.append(1)")
        self.assertTrue(out.startswith("ERROR"), out)
        self.assertEqual(len(self.srv._store["R1"]["org"].subjects), before)

    def test_cache_attribute_assign_rejected(self):
        self._seed("R1")
        out = self._q("regions['R1'].snapshot.region_id = 'hacked'")
        self.assertTrue(out.startswith("ERROR"), out)
        self.assertNotEqual(self.srv._store["R1"]["snapshot"].region_id, "hacked")

    def test_subscript_assign_rejected(self):
        out = self._q("regions['R1'] = 1")
        self.assertTrue(out.startswith("ERROR"), out)

    def test_while_true_is_stopped(self):
        out = self._q("while True: pass", timeout_s=0.5)
        self.assertTrue(out.startswith("ERROR"), out)
        self.assertTrue("iteration cap" in out or "timeout" in out, out)

    def test_huge_range_rejected(self):
        out = self._q("sum(range(10**9))")
        self.assertTrue(out.startswith("ERROR"), out)
        self.assertIn("range", out)

    def test_output_truncated(self):
        out = self._q("'x' * 30000")
        self.assertIn("# truncated", out)
        self.assertLess(len(out), 30000)

    def test_runtime_error_comes_back_as_text(self):
        out = self._q("1 / 0")
        self.assertTrue(out.startswith("ERROR"), out)
        self.assertIn("ZeroDivisionError", out)

    def test_empty_script_hint(self):
        self.assertIn("ERROR", self._q(""))

    def test_statement_only_hint(self):
        out = self._q("x = 1")
        self.assertIn("end with an expression", out)


# ------------------------------------- 校验类报错带可运行样例 (R12-04 改动 C)

class TestValidationRefusalStaysBare(_Base):
    """R12-05 改动 5：钉住 R12-04 改动 C 的**回退**。

    实测 19 次注入 / 1,892 字符 / **0 次逐字照抄**，而且 D02 的 query 反而从 4 发
    涨到 33 发（23 次失败）——那条固定样例既不教对象模型，又让每次失败看起来
    「还有救」，把一个本该 4 发放弃的死胡同拉成 33 发。真正的病根由改动 4
    （沙箱开放 dir/hasattr）治，见 TestReadOnlyIntrospection。"""

    def _shapes(self):
        return ["import os",                              # ImportFrom/Import
                "help()",                                 # call to unknown name
                "regions['R1'].org.subjects.append(1)",   # mutating method
                "for x in", ]                             # SyntaxError

    def test_validation_refusals_carry_no_canned_example(self):
        self._seed("R1")
        for src in self._shapes():
            out = self._q(src)
            self.assertTrue(out.startswith("ERROR"), src)
            self.assertNotIn("e.g. query(", out, src)
            self.assertNotIn("copy this line", out, src)

    def test_internal_faults_stay_bare_too(self):
        self.assertNotIn("e.g. query(", self._q("1 / 0"))

    def test_attribute_error_still_points_at_dir(self):
        """唯一保留的可照抄一行，而且是改动 4 才成立的那一条：猜错字段名时，
        正解是**去查**。这条与改动 C 的固定样例不同——它解决的正是触发它的错误。"""
        self._seed("R1")
        out = self._q('regions["R1"].snapshot.get("groups")')
        self.assertTrue(out.startswith("ERROR: AttributeError"))
        self.assertIn("dir(regions[region].org)", out)


# ------------------------------------------- sandbox: 只读自省 (R12-05 改动 4)

class TestReadOnlyIntrospection(_Base):
    """R12-04 的 D02 被沙箱拒掉的形状原样记录着它想要什么：
    `call to unknown name 'hasattr'` ×7、`'dir'` ×4、`'getattr'` ×1、
    `underscore attribute '__dict__'` ×1、猜错对象模型的 AttributeError ×4。
    它需要的是查，不是猜。安全边界一寸不许松。"""

    def test_dir_lists_the_scope_when_called_bare(self):
        out = self._q("dir()")
        for sym in ("regions", "helpers", "gsdl", "block", "shell"):
            self.assertIn(sym, out, sym)
        # 沙箱管道绝不能露出来
        self.assertNotIn("sbx", out)
        self.assertNotIn("builtins", out)

    def test_dir_of_an_object_hides_underscore_names(self):
        self._seed("R1")
        out = self._q('dir(regions["R1"].snapshot)')
        self.assertIn("groups", out)
        self.assertNotIn("__", out)

    def test_hasattr_answers_instead_of_the_model_guessing(self):
        self._seed("R1")
        self.assertEqual(self._q('hasattr(regions["R1"].snapshot, "groups")'), "True")
        # 历史红错误 `'Snapshot' object has no attribute 'label'` 的正解
        self.assertEqual(self._q('hasattr(regions["R1"].snapshot, "label")'), "False")

    def test_hasattr_refuses_underscore_just_like_attribute_access(self):
        self._seed("R1")
        out = self._q('hasattr(regions["R1"].snapshot, "_secret")')
        self.assertTrue(out.startswith("ERROR"))
        self.assertIn("underscore", out)

    def test_isinstance_and_callable_are_available(self):
        self.assertEqual(self._q('isinstance("x", str)'), "True")
        self.assertEqual(self._q("callable(block)"), "True")

    def test_the_escape_hatches_stay_shut(self):
        """两个方向都要测：自省开了，越权一样不许。getattr 特别危险——它能把
        一个拼出来的字符串变回对象，dunder 走廊就重开了。"""
        for src, why in (
                ("import os", "import"),
                ("getattr(regions, 'keys')", "getattr"),
                ("vars(regions)", "vars"),
                ("open('x')", "file"),
                ("eval('1')", "eval"),
                ("globals()", "globals"),
                ("dir(regions, 1)", "dir arity"),
        ):
            out = self._q(src)
            self.assertTrue(out.startswith("ERROR"), f"{why}: {src} -> {out[:80]}")


# ------------------------------------------------------------- sandbox: runs

class TestSandboxRuns(_Base):
    def test_help_prints_scope(self):
        out = self._q("help")
        self.assertIn("regions", out)
        self.assertIn("helpers", out)
        self.assertNotIn("ERROR", out.splitlines()[0])

    def test_lambda_assigned_then_called(self):
        self.assertEqual(self._q("f = lambda n: n * 2\nf(21)"), "42")

    def test_scope_is_rebuilt_per_call(self):
        self.assertEqual(self._q("len(regions)"), "0")
        self._seed("R1")
        self.assertEqual(self._q("len(regions)"), "1")

    def test_default_region_is_newest(self):
        self._seed("R1")
        self._seed("R2")
        self.assertEqual(self._q("region"), "R2")
        self.assertEqual(self._q("region", region="R1"), "R1")

    def test_own_lists_via_comprehension_and_concat(self):
        out = self._q("xs = [n for n in range(3)]\nxs = xs + [9]\nsum(xs)")
        self.assertEqual(out, "12")

    def test_entry_supports_attr_and_subscript(self):
        self._seed("R1")
        a = self._q("regions['R1'].snapshot.total_instances")
        b = self._q("regions['R1']['snapshot'].total_instances")
        self.assertEqual(a, b)

    def test_block_and_shell_compose_gsdl(self):
        out = self._q(
            "b = block('demo')\n"
            "b.add('desk', 'count', '3')\n"
            "shell('Q1', 'query demo', b.render(), kind='query')")
        self.assertIn("@gsql v0.1", out)
        self.assertIn("desk", out)

    def test_helper_typeerror_reports_signature(self):
        # Loop R10 (2026-07-23): the model called shell() with one argument and
        # got a bare "missing 2 required positional arguments" - no signature, no
        # usage, so its only option was to guess again. Wrong-arity on a scope
        # helper must come back with the real signature attached.
        out = self._q("shell('V1')")
        self.assertTrue(out.startswith("ERROR"), out)
        self.assertIn("TypeError", out)
        self.assertIn("shell(", out)
        self.assertIn("origin", out)
        self.assertIn("body_lines", out)

    def test_unrelated_typeerror_gets_no_bogus_signature(self):
        # Only a TypeError that actually names a scope callable earns the hint.
        out = self._q("1 + 'a'")
        self.assertTrue(out.startswith("ERROR"), out)
        self.assertIn("TypeError", out)
        self.assertNotIn("->", out)


# -------------------------------------------------------- script equivalence

class TestScriptEquivalence(_Base):
    """The RFC yardstick: query() reproduces the read-only cache tools."""

    def _first_subjects(self, rid="R1", n=2):
        names = list(self.srv._store[rid]["org"].by_name)
        self.assertGreaterEqual(len(names), n)
        return names[:n]

    def test_breakdown_byte_identical(self):
        self._seed("R1")
        tool = self.T["breakdown"].fn("R1", "size_class")
        script = self._q("gsdl.callables.breakdown(regions[region].snapshot, "
                         "regions[region].org, 'size_class')")
        self.assertEqual(tool, script)

    def test_expand_stats_byte_identical(self):
        self._seed("R1")
        name = self._first_subjects(n=1)[0]
        tool = self.T["expand"].fn(name, "stats")
        script = self._q(f"gsdl.callables.expand(regions['R1'].snapshot, "
                         f"regions['R1'].org, {name!r}, 'stats')")
        self.assertEqual(tool, script)

    def test_compare_byte_identical(self):
        self._seed("R1")
        a, b = self._first_subjects(n=2)
        tool = self.T["compare"].fn(a, b, "count")
        script = self._q(
            f"gsdl.callables.compare(regions['R1'].snapshot, regions['R1'].org, {a!r}, "
            f"regions['R1'].snapshot, regions['R1'].org, {b!r}, 'count')")
        self.assertEqual(tool, script)

    def test_relation_trace_byte_identical(self):
        self._seed("R1")
        name = self._first_subjects(n=1)[0]
        tool = self.T["relation_trace"].fn(name, "any", 2)
        script = self._q(
            f"gsdl.callables.relation_trace(regions['R1'].snapshot, "
            f"regions['R1'].org, regions['R1'].relset, {name!r}, 'any', 2)")
        self.assertEqual(tool, script)

    def test_search_subjects_equivalent_modulo_id(self):
        self._seed("R1")
        tool = self.T["search_subjects"].fn("*chair*")
        script = self._q(
            "pats = ['*chair*']\n"
            "hits, searched = helpers.search_core(regions, pats, None, 40)\n"
            "note = f'{len(hits)} hit(s) for {pats[0]!r} in "
            "{len(searched)} cached region(s)'\n"
            "helpers.cook_locate_text(hits, searched, 'LX', "
            "\"search_subjects('*chair*') -> LX\", pats, note)")
        self.assertNotIn("ERROR", script)
        self.assertEqual(_norm_ids(tool), _norm_ids(script))

    def test_assets_summary_equivalent_modulo_id(self):
        self._seed("R1")
        tool = self.T["region_assets_summary"].fn("R1", top_k=7)
        script = self._q(
            "helpers.cook_assets_summary('AX', 'R1', "
            "regions['R1'].snapshot.groups, 7, "
            "'region_assets_summary(R1, top_k=7) -> AX')")
        self.assertNotIn("ERROR", script)
        self.assertEqual(_norm_ids(tool), _norm_ids(script))

    def test_region_diff_byte_identical(self):
        self._seed("R1")
        self._seed("R2")           # same fixture -> guaranteed empty diff
        tool = self.T["compare_regions"].fn("R1", "R2", on=["diff"])
        script = self._q(
            "d = helpers.diff_core(regions['R1'], regions['R2'], 1.0)\n"
            "empty = not (d['added'] or d['removed'] or d['moved'] or d['recount'])\n"
            "body = ['  # no subject-level change detected'] if empty "
            "else ['  # diff not empty']\n"
            "shell('CMP', 'compare_regions(A=R1, B=R2)', body, kind='regions')")
        self.assertNotIn("ERROR", script)
        self.assertEqual(tool, script)

    def test_novel_flavour_no_named_tool_has(self):
        # the point of the layer: a filter+sort no atomic tool offers
        self._seed("R1")
        out = self._q(
            "[s.name for s in sorted(regions['R1'].org.subjects, "
            "key=lambda s: -s.count)][:3]")
        self.assertNotIn("ERROR", out)
        self.assertTrue(out.startswith("["))


if __name__ == "__main__":
    unittest.main()
