"""Sandboxed script layer over the region cache (architecture RFC Phase 1a).

One tool (`query`, see query_tools.py) accepts a small Python script and runs
it READ-ONLY over the SAME cached snapshots the named tools use. This is the
"thick query brain" of the eye/brain split: new query flavours become scripts
here instead of new atomic tool slots, so the tool surface freezes at the op
contract boundary (probe_contract.md "Op 契约总表").

Sandbox model - an ACCIDENT GUARDRAIL, not a security boundary (the MCP server
already runs with the user's full local privileges; the caller is the consumer
LLM, not an adversary):

  static (AST whitelist, before compile)
    - node-type whitelist: expressions, assignments, if/for/while,
      comprehensions, lambda, f-strings; NO import / def / class / try /
      with / del / global / yield / await
    - no identifier starting with "_" (blocks dunder walks), no string
      literal containing "__"
    - assignment targets must be bare names (you cannot write
      `regions["R1"].snapshot.region_id = ...` or `entry["text"] = ...`)
    - in-place mutation method names (append/clear/pop/update/sort/...)
      rejected - build lists with comprehensions or `lst = lst + [x]`;
      `add` stays allowed so _Block.add can compose output
    - calls only to scope symbols, whitelisted builtins, script-assigned
      names, attributes, or inline lambdas
    - READ-ONLY introspection is open (dir / hasattr / isinstance / callable,
      R12-05 改动 4) so the caller can LOOK UP an object's fields instead of
      brute-forcing them; getattr / vars / __dict__ stay closed, since only
      those turn a name back into an object
  dynamic (injected guards, during exec)
    - every for/comprehension iteration and while-loop pass ticks a counter:
      hard cap + wall-clock deadline (`while True: pass` is killed)
    - range() is capped, so C-level loops (`sum(range(10**12))`) cannot run
      away; other C-level allocations (`[0]*10**9`) remain the caller's
      MemoryError - documented residual risk
    - top-level scope is a read-only view (_ReadOnlyMap / _EntryView)
    - output is length-capped

The script's LAST top-level expression is the result (REPL style); everything
is returned as text, errors come back as "ERROR: ..." strings (same contract
as every other tool).
"""

from __future__ import annotations

import ast
import builtins as _py_builtins
import inspect
import time
from types import MappingProxyType, SimpleNamespace
from typing import Any, Dict, List, Optional

MAX_SCRIPT_CHARS = 20_000
MAX_ITERATIONS = 1_000_000     # RFC: cumulative loop tick hard cap
MAX_RANGE_LEN = 1_000_000      # guards C-level loops the tick cannot see
MAX_OUTPUT_CHARS = 16_000
DEFAULT_TIMEOUT_S = 5.0
MAX_TIMEOUT_S = 30.0


class SandboxError(ValueError):
    """Script rejected or stopped; message is safe to surface to the LLM."""


# --------------------------------------------------------------- validation

_ALLOWED_STMT = (ast.Expr, ast.Assign, ast.AugAssign, ast.If, ast.For,
                 ast.While, ast.Break, ast.Continue, ast.Pass)
_ALLOWED_EXPR = (ast.BoolOp, ast.BinOp, ast.UnaryOp, ast.Compare, ast.Call,
                 ast.Name, ast.Constant, ast.Subscript, ast.Attribute,
                 ast.List, ast.Tuple, ast.Dict, ast.Set, ast.Lambda,
                 ast.ListComp, ast.DictComp, ast.SetComp, ast.GeneratorExp,
                 ast.IfExp, ast.Slice, ast.JoinedStr, ast.FormattedValue,
                 ast.Starred)
_ALLOWED_MISC = (ast.Module, ast.comprehension, ast.arguments, ast.arg,
                 ast.keyword, ast.operator, ast.boolop, ast.unaryop,
                 ast.cmpop, ast.expr_context)

# In-place mutators a script must not reach for - not on its own containers
# (build lists with comprehensions / `lst = lst + [x]`) and especially not on
# cache objects (`org.subjects.append(...)` would corrupt the snapshot). `add`
# is deliberately NOT here: _Block.add is the normal way to produce output
# (the cache holds no mutation-critical sets).
_MUTATOR_ATTRS = frozenset({
    "append", "clear", "pop", "popitem", "update", "setdefault", "insert",
    "remove", "extend", "reverse", "sort", "discard", "move_to_end",
})

_SAFE_BUILTIN_NAMES = (
    "abs", "all", "any", "bool", "callable", "dict", "dir", "divmod",
    "enumerate", "filter", "float", "hasattr", "int", "isinstance", "len",
    "list", "map", "max", "min", "repr", "reversed", "round", "set", "sorted",
    "str", "sum", "tuple", "zip",
)

# R12-05 改动 4：只读自省。R12-04 的 D02 花了 91% 的时间在模型生成上，其中一大块
# 是盲目试探对象模型——23 次参数瞎猜里，被沙箱拒掉的形状原样记录着它想要什么：
#   call to unknown name 'hasattr' ×7、'dir' ×4、'getattr' ×1、
#   underscore attribute '__dict__' ×1、AttributeError（猜错对象模型）×4
# 历史红错误也是同一个病（`'Snapshot' object has no attribute 'label'`、
# `'Group' object has no attribute 'group'`）。它需要的是**查**，不是**猜**。
#
# 安全边界一寸没松：仍然没有 import / 文件 / 网络 / 属性写入 / 任何变更类操作。
# 明确**不开** getattr —— AST 只拦得住含 `__` 的字符串字面量，`"_"*2 + "class" + "_"*2`
# 这种拼接绕得过去，一旦有 getattr 就等于把 dunder 走廊重新打开。dir/hasattr
# 只吐名字、不吐对象，拿不到就走不了那条路。
_DIR_NAME_CAP = 200

_SCOPE_NAMES = frozenset({"regions", "views", "skylines", "gsdl",
                          "helpers", "block", "shell", "region", "range",
                          "semantic"})


def _validate(tree: ast.Module) -> None:
    """Reject anything outside the whitelist. Raises SandboxError."""
    assigned: set = set()
    # first pass: collect script-assigned names so `f = lambda ...; f()` works
    for node in ast.walk(tree):
        if isinstance(node, (ast.Assign, ast.AugAssign, ast.For)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for t in targets:
                for n in ast.walk(t):
                    if isinstance(n, ast.Name):
                        assigned.add(n.id)
        elif isinstance(node, ast.comprehension):
            for n in ast.walk(node.target):
                if isinstance(n, ast.Name):
                    assigned.add(n.id)
        elif isinstance(node, ast.arg):
            assigned.add(node.arg)

    for node in ast.walk(tree):
        if not isinstance(node, _ALLOWED_STMT + _ALLOWED_EXPR + _ALLOWED_MISC):
            raise SandboxError(
                f"{type(node).__name__} is not allowed in a query script "
                "(no import/def/class/try/with/del; see query('help'))")
        if isinstance(node, ast.Name) and node.id.startswith("_"):
            raise SandboxError(f"underscore name {node.id!r} is not allowed")
        if isinstance(node, ast.Attribute):
            if node.attr.startswith("_"):
                raise SandboxError(f"underscore attribute {node.attr!r} is not allowed")
            if node.attr in _MUTATOR_ATTRS:
                raise SandboxError(
                    f"mutating method .{node.attr}() is not allowed (the scope "
                    "is read-only; use sorted()/comprehensions on copies)")
        if isinstance(node, ast.arg) and node.arg.startswith("_"):
            raise SandboxError(f"underscore argument {node.arg!r} is not allowed")
        if isinstance(node, ast.keyword) and node.arg and node.arg.startswith("_"):
            raise SandboxError(f"underscore keyword {node.arg!r} is not allowed")
        if isinstance(node, ast.Constant) and isinstance(node.value, str) \
                and "__" in node.value:
            raise SandboxError("string literals containing '__' are not allowed")
        if isinstance(node, (ast.Assign, ast.AugAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for t in targets:
                inner = t.elts if isinstance(t, (ast.Tuple, ast.List)) else [t]
                for n in inner:
                    if not isinstance(n, ast.Name):
                        raise SandboxError(
                            "assignment targets must be bare names - the cache "
                            "is read-only (no obj.attr = / obj[key] = )")
        if isinstance(node, ast.Call):
            f = node.func
            if isinstance(f, ast.Name):
                if f.id not in _SAFE_BUILTIN_NAMES and f.id not in _SCOPE_NAMES \
                        and f.id not in assigned:
                    raise SandboxError(
                        f"call to unknown name {f.id!r}; callable names are the "
                        "scope symbols, safe builtins, and names your script "
                        "assigned (see query('help'))")
            elif not isinstance(f, (ast.Attribute, ast.Lambda)):
                raise SandboxError("only name/attribute/lambda calls are allowed")


# ----------------------------------------------------------- instrumentation

class _Instrument(ast.NodeTransformer):
    """Wrap every for/comprehension iterable in __sbx_it(...) and make every
    while-loop pass call __sbx_tick() - the tick enforces the iteration cap
    and the wall-clock deadline. User code cannot name these (underscore names
    are rejected before this transform runs)."""

    def _wrap_iter(self, node: ast.expr) -> ast.expr:
        return ast.Call(func=ast.Name(id="__sbx_it", ctx=ast.Load()),
                        args=[node], keywords=[])

    def visit_For(self, node: ast.For) -> ast.For:
        self.generic_visit(node)
        node.iter = self._wrap_iter(node.iter)
        return node

    def visit_While(self, node: ast.While) -> ast.While:
        self.generic_visit(node)
        tick = ast.Expr(value=ast.Call(func=ast.Name(id="__sbx_tick", ctx=ast.Load()),
                                       args=[], keywords=[]))
        node.body = [tick] + node.body
        return node

    def visit_comprehension(self, node: ast.comprehension) -> ast.comprehension:
        self.generic_visit(node)
        node.iter = self._wrap_iter(node.iter)
        return node


def _make_guards(timeout_s: float):
    """(tick, guarded_iter, safe_range) sharing one budget."""
    deadline = time.monotonic() + max(0.1, min(float(timeout_s), MAX_TIMEOUT_S))
    state = {"n": 0}

    def tick() -> None:
        state["n"] += 1
        if state["n"] > MAX_ITERATIONS:
            raise SandboxError(
                f"iteration cap hit ({MAX_ITERATIONS}); narrow the query")
        if (state["n"] & 0x1FF) == 0 and time.monotonic() > deadline:
            raise SandboxError("script exceeded timeout_s; narrow the query")

    def guarded_iter(it):
        for v in it:
            tick()
            yield v

    def safe_range(*args):
        r = range(*args)
        if len(r) > MAX_RANGE_LEN:
            raise SandboxError(
                f"range of {len(r)} exceeds the {MAX_RANGE_LEN} cap")
        return r

    return tick, guarded_iter, safe_range


# ------------------------------------------------------------------- scope

class _ReadOnlyMap:
    """Dict-shaped read-only view. Not MappingProxyType because the pure
    helpers iterate `reversed(store)` and mappingproxy only grew __reversed__
    in Python 3.11; this works on any supported interpreter."""

    def __init__(self, d: Dict[str, Any]) -> None:
        self._d = dict(d)

    def __getitem__(self, key: str) -> Any:
        return self._d[key]

    def get(self, key: str, default: Any = None) -> Any:
        return self._d.get(key, default)

    def __iter__(self):
        return iter(self._d)

    def __reversed__(self):
        return reversed(self._d)

    def __len__(self) -> int:
        return len(self._d)

    def __contains__(self, key: object) -> bool:
        return key in self._d

    def keys(self):
        return self._d.keys()

    def values(self):
        return self._d.values()

    def items(self):
        return self._d.items()

    def __repr__(self) -> str:
        return f"<read-only map of {len(self._d)}: {list(self._d)}>"


class _EntryView:
    """Read-only view of one cache entry; supports both regions[rid].snapshot
    and regions[rid]["snapshot"] so the pure helpers (which take entry dicts)
    work unchanged."""

    __slots__ = ("snapshot", "org", "relset", "query", "text", "label")

    def __init__(self, entry: Dict[str, Any]) -> None:
        object.__setattr__(self, "snapshot", entry.get("snapshot"))
        object.__setattr__(self, "org", entry.get("org"))
        object.__setattr__(self, "relset", entry.get("relset"))
        object.__setattr__(self, "query", MappingProxyType(dict(entry.get("query") or {})))
        object.__setattr__(self, "text", entry.get("text"))
        object.__setattr__(self, "label", entry.get("label"))

    def __setattr__(self, name: str, value: Any) -> None:
        raise SandboxError("cache entries are read-only")

    def __getitem__(self, key: str) -> Any:
        if key in self.__slots__:
            return getattr(self, key)
        raise KeyError(key)

    def get(self, key: str, default: Any = None) -> Any:
        return getattr(self, key, default) if key in self.__slots__ else default

    def __repr__(self) -> str:
        rid = getattr(self.snapshot, "region_id", "?") if self.snapshot else "?"
        return f"<region entry {rid}>"


def _gsdl_namespace() -> SimpleNamespace:
    from gsdl import (callables, clustering, encoder, geom2d, model,  # noqa: F401
                      relations, spatial, stats, viewblocks, vocab)
    return SimpleNamespace(callables=callables, clustering=clustering,
                           encoder=encoder, geom2d=geom2d, model=model,
                           relations=relations, spatial=spatial, stats=stats,
                           viewblocks=viewblocks, vocab=vocab)


def _helpers_namespace() -> SimpleNamespace:
    """The pure cook/core functions of every tool module, re-exported in one
    place (RFC 1.2). All of them are (data -> text/data) with no bridge I/O."""
    from gsdl.clustering import snake_name
    from gsdl.viewblocks import base_name
    from mcp_server.locate_tools import (cook_locate_text, cook_verify_text,
                                         search_core, translate_query,
                                         verify_core)
    from mcp_server.meta_tools import cook_find_text, cook_meta_text
    from mcp_server.nav_camera import look_at_to_yaw_pitch
    from mcp_server.nav_cooking import cook_fly_text, cook_scan_text
    from mcp_server.region_tools import diff_core
    from mcp_server.semantic_tools import cook_assets_summary
    return SimpleNamespace(
        base_name=base_name, snake_name=snake_name,
        search_core=search_core, translate_query=translate_query,
        cook_locate_text=cook_locate_text,
        verify_core=verify_core, cook_verify_text=cook_verify_text,
        cook_find_text=cook_find_text, cook_meta_text=cook_meta_text,
        cook_scan_text=cook_scan_text, cook_fly_text=cook_fly_text,
        look_at_to_yaw_pitch=look_at_to_yaw_pitch,
        diff_core=diff_core, cook_assets_summary=cook_assets_summary,
    )


def build_scope(server, region: Optional[str] = None) -> Dict[str, Any]:
    """The read-only symbols a query script sees. `server` is the
    mcp_server.server module (owns _store); vision caches come along."""
    from gsdl.encoder import _Block
    from gsdl.viewblocks import view_shell
    from mcp_server import vision_tools as vt

    regions = _ReadOnlyMap({rid: _EntryView(e)
                            for rid, e in server._store.items()})
    default_region = region
    if default_region is None and server._store:
        default_region = next(reversed(server._store))

    # scene inventory from semantic_search (empty map until it has run once);
    # values are per-call copies of plain data, so scripts can't reach the
    # real cache through them.
    from mcp_server import semantic_tools as st
    inv = st._inventory
    semantic = _ReadOnlyMap({rec["short"]: {"count": rec["count"],
                                            "class": rec["class"],
                                            "paths": tuple(rec["paths"])}
                             for rec in (inv["shorts"].values() if inv else ())})

    def block(title: Optional[str] = None) -> "_Block":
        return _Block(title)

    def shell(view_id: str, origin: str, body_lines: List[str],
              region_id: Optional[str] = None, source: Optional[str] = None,
              kind: str = "view") -> str:
        return view_shell(view_id, origin, body_lines, region_id=region_id,
                          source=source, kind=kind)

    return {
        "regions": regions,
        "views": _ReadOnlyMap(vt._views),
        "skylines": _ReadOnlyMap(vt._skylines),
        "semantic": semantic,
        "gsdl": _gsdl_namespace(),
        "helpers": _helpers_namespace(),
        "block": block,
        "shell": shell,
        "region": default_region,
    }


# --------------------------------------------------------------------- run

def _make_introspect(glob: Dict[str, Any]):
    """(safe_dir, safe_hasattr) bound to this run's globals.

    `dir()` with no argument lists the SCOPE symbols (not the raw globals -
    `__builtins__` / `__sbx_*` are plumbing the script must never see or name).
    `dir(x)` drops every underscore name, which both keeps the dunder walk shut
    and keeps the output small - a raw dir() on a Snapshot is mostly noise.
    `hasattr(x, "_foo")` is refused for the same reason the AST refuses
    `x._foo`: one rule, stated once, wherever the caller comes at it from."""

    def safe_dir(*args: Any) -> List[str]:
        if len(args) > 1:
            raise SandboxError("dir() takes at most 1 argument")
        if not args:
            return sorted(k for k in glob if not k.startswith("_"))
        names = [n for n in dir(args[0]) if not n.startswith("_")]
        if len(names) > _DIR_NAME_CAP:
            names = names[:_DIR_NAME_CAP] + [f"...+{len(names) - _DIR_NAME_CAP} more"]
        return names

    def safe_hasattr(obj: Any, name: Any) -> bool:
        n = str(name)
        if n.startswith("_"):
            raise SandboxError(f"underscore attribute {n!r} is not allowed")
        return hasattr(obj, n)

    return safe_dir, safe_hasattr


def _find_scope_callable(scope: Dict[str, Any], name: str) -> Optional[Any]:
    """Locate `name` among the callables a script can reach: top-level scope
    first, then the `helpers` / `gsdl` namespaces (and gsdl's submodules)."""
    if not name:
        return None
    fn = scope.get(name)
    if callable(fn):
        return fn
    for ns_name in ("helpers", "gsdl"):
        ns = scope.get(ns_name)
        if ns is None:
            continue
        fn = getattr(ns, name, None)
        if callable(fn):
            return fn
        for sub in vars(ns).values():          # gsdl holds submodules
            fn = getattr(sub, name, None)
            if callable(fn):
                return fn
    return None


def _signature_hint(scope: Dict[str, Any], exc: TypeError) -> str:
    """A bare "missing 2 required positional arguments" leaves the caller
    guessing and burning turns. If the TypeError names a callable that lives in
    the query scope, append its real signature so the next call can be right."""
    head = str(exc).split("(", 1)[0].strip()   # "build_scope.<locals>.shell"
    name = head.rsplit(".", 1)[-1]             # "shell"
    fn = _find_scope_callable(scope, name)
    if fn is None:
        return ""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):            # builtins / C callables
        return ""
    return (f"\n  -> {name}{sig}"
            f"\n     call it with those arguments; query('help') lists the full scope.")


def run_script(server, script: str, region: Optional[str] = None,
               timeout_s: float = DEFAULT_TIMEOUT_S) -> str:
    """Validate + instrument + exec `script`; the last top-level expression is
    the result. Never raises - errors come back as 'ERROR: ...' text."""
    src = (script or "").strip()
    try:                    # R12-05 改动 6b：脚本正文也是调用方写的意图
        from mcp_server import nav_hints
        nav_hints.note_intent(src)
    except (ImportError, AttributeError, TypeError, ValueError):
        pass
    if not src:
        return "ERROR: empty script - try query('help') for the scope and examples."
    if src in ("help", "?"):
        return SCOPE_DOC
    if len(src) > MAX_SCRIPT_CHARS:
        return f"ERROR: script over {MAX_SCRIPT_CHARS} chars; split the query."
    glob: Dict[str, Any] = {}   # bound early so the error handlers can read the scope
    try:
        tree = ast.parse(src, mode="exec")
        _validate(tree)
        tree = _Instrument().visit(tree)
        ast.fix_missing_locations(tree)

        last_expr: Optional[ast.Expression] = None
        if tree.body and isinstance(tree.body[-1], ast.Expr):
            last_expr = ast.Expression(body=tree.body.pop().value)

        tick, guarded_iter, safe_range = _make_guards(timeout_s)
        safe_builtins: Dict[str, Any] = {n: getattr(_py_builtins, n)
                                         for n in _SAFE_BUILTIN_NAMES}
        safe_builtins["range"] = safe_range
        glob = {"__builtins__": safe_builtins,
                "__sbx_tick": tick, "__sbx_it": guarded_iter}
        glob.update(build_scope(server, region))
        # 改动 4：自省原语要看得见整个 scope，所以在 scope 装好之后才绑
        safe_builtins["dir"], safe_builtins["hasattr"] = _make_introspect(glob)

        exec(compile(tree, "<query>", "exec"), glob)  # noqa: S102 - sandboxed above
        if last_expr is None:
            return ("(script ran but ended with a statement - end with an "
                    "expression to return its value)")
        value = eval(compile(last_expr, "<query>", "eval"), glob)  # noqa: S307
        out = value if isinstance(value, str) else repr(value)
        if len(out) > MAX_OUTPUT_CHARS:
            out = out[:MAX_OUTPUT_CHARS] + f"\n# truncated ({len(out)} chars total)"
        return out
    # R12-05 改动 5：回退 R12-04 改动 C 的 query 分支。实测 19 次注入 / 1,892 字符
    # / **0 次照抄**，而且 D02 的 query 反而从 4 发涨到 33 发（23 次参数瞎猜）——
    # 「给一条能跑的样例」在这里没有转化，反倒像是在鼓励继续试。真正的病根是
    # 模型不知道对象模型长什么样，那由 R12-05 改动 4（沙箱开放 dir/hasattr）治。
    # tool_info 的 difflib（563→134 字符，净减 429）是赚的，保留。
    except SandboxError as e:
        return f"ERROR: {e}"
    except SyntaxError as e:
        return f"ERROR: syntax: {e.msg} (line {e.lineno})"
    except AttributeError as e:  # usually dict-access (.get) on an object - diagnose it
        # R12-05 改动 4：这一类报错的正解现在是**去查**，不是再猜一个字段名。
        # 历史上它被连撞 4 次（`'Snapshot' object has no attribute 'label'` 之流），
        # 每次返回体都只有一段散文；现在多给一条能直接跑的 dir()。
        return (f"ERROR: AttributeError: {e}\n"
                "  -> list the real fields instead of guessing: "
                "query('dir(regions[region].org)')   <- copy this line, it runs as is "
                "(dir(x) / hasattr(x, \"name\") are available; swap .org for "
                ".snapshot / .relset)\n"
                "  -> also likely dict access on an object. The per-region fields "
                "(.snapshot / .org / .relset) are read-only OBJECTS, not dicts - "
                "do NOT call .get()/.keys() on them; use attribute access like "
                ".snapshot.groups / .org.subjects / .snapshot.region_id. "
                "(regions[rid] and the regions map itself DO support .get()/[] - "
                "it is the objects they RETURN that do not.) See query('help').")
    except TypeError as e:  # usually a scope helper called with the wrong arguments
        return f"ERROR: TypeError: {e}{_signature_hint(glob, e)}"
    except Exception as e:  # noqa: BLE001 - tool contract: text out, never raise
        return f"ERROR: {type(e).__name__}: {e}"


SCOPE_DOC = """\
query(script) - run a small READ-ONLY Python script over the cached snapshots.
The LAST top-level expression is the result. Errors return as "ERROR: ...".

scope (read-only):
  regions            {rid: entry} of every described region (newest last);
                     entry.snapshot / .org / .relset / .query / .text / .label
                     (subscript entry["snapshot"] works too, for the helpers)
  region             default region id (the most recent describe, or the
                     tool's region= argument)
  views / skylines   the vision caches (name -> record dict)
  semantic           {short: {count, class, paths}} scene-asset inventory
                     built by semantic_search (empty until it has run) -
                     path lookups / count filters are one-liner scripts
  gsdl               gsdl package namespaces: callables (expand/compare/
                     relation_trace/breakdown), encoder (fdict/fnum/fvec),
                     viewblocks (base_name/view_shell), vocab, geom2d,
                     clustering (snake_name), relations, spatial
                     (analyze_pair/neighbor_profiles), model, stats
  helpers            the pure cooks of every tool, in one place:
                     search_core / translate_query / cook_locate_text /
                     verify_core / cook_verify_text / cook_scan_text /
                     cook_fly_text / cook_find_text / cook_meta_text /
                     cook_assets_summary / diff_core / base_name / snake_name /
                     look_at_to_yaw_pitch
  block() / shell()  build GSDL output: b = block(); b.add(subj, pred, val);
                     shell("Q1", "origin", b.render(), kind="query")
  builtins           len sum min max abs round sorted enumerate zip map filter
                     any all reversed dict list tuple set str int float bool
                     repr divmod range(capped)
                     dir hasattr isinstance callable  <- READ-ONLY INTROSPECTION:
                     do not guess an object's fields, LOOK them up.
                       dir()                      the scope symbols above
                       dir(regions[region].org)   that object's public fields
                       dir(helpers)               every pure cook by name
                     (underscore names are hidden and refused everywhere;
                      getattr/vars/__dict__ stay closed by design)

limits: no import / def / class / try / file / network; no underscore names;
assignments to bare names only and no mutating methods (.append/.sort/... are
rejected - build lists with comprehensions or `lst = lst + [x]`; the cache
cannot be mutated); loop iteration cap + timeout_s wall clock; output
truncated over budget. Not covered by design: mutating tools (tag/persist/
load), bridge tools (describe/capture/fly_to/...), reflection (tool_info) -
call those tools directly.

examples:
  # same output as breakdown(by="size_class"):
  query('gsdl.callables.breakdown(regions[region].snapshot, regions[region].org, "size_class")')

  # a flavour no named tool has - tallest 5 non-Foliage subjects in R1:
  query('[s.name for s in sorted(regions["R1"].org.subjects,'
        ' key=lambda s: -s.bound_size[2])'
        ' if not (s.group and s.group.cls == "Foliage")][:5]')

  # cross-region asset intersection:
  query('sorted({g.short for g in regions["R1"].snapshot.groups}'
        ' & {g.short for g in regions["R2"].snapshot.groups})')
"""
