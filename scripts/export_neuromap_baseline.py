"""Export the complete reachable NeuroMap MCP registration graph."""

import argparse
import ast
import asyncio
from collections import Counter
import copy
import hashlib
import importlib.metadata
import inspect
import json
from pathlib import Path
import subprocess
import typing

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations


ROOT = Path(__file__).resolve().parents[1]
TICK = chr(96)
CATEGORIES = {
    "server.py": ("核心描述与查询", "UE 探针、区域缓存或语言卡，取决于工具"),
    "query_tools.py": ("核心描述与查询", "区域与视觉缓存、受限查询执行器"),
    "locate_tools.py": ("定位与资产分析", "区域缓存；现场核验另需 UE 探针"),
    "meta_tools.py": ("定位与资产分析", "UE 场景、资产元数据与碰撞查询"),
    "nav_tools.py": ("导航与选择", "UE 编辑器、地块流送、相机与可见性探测"),
    "nav_basic_tools.py": ("导航与选择", "UE 编辑器与世界地块信息"),
    "nav_selection_tools.py": ("导航与选择", "UE 编辑器选择集"),
    "vision_tools.py": ("视觉与空间测量", "截图缓存、HitProxy 掩码或 UE 射线"),
    "vision_capture_tool.py": ("视觉与空间测量", "UE 视口或 SceneCapture、图像处理"),
    "opening_tools.py": ("视觉与空间测量", "UE 场景探针与碰撞射线"),
    "aerial_tools.py": ("视觉与空间测量", "UE 正交采集、地块加载与本地图片输出"),
    "region_tools.py": ("区域管理", "区域缓存；持久化工具读写本地文件"),
    "semantic_tools.py": ("资产语义检索", "区域资产清单使用缓存；语义检索另需 NeuroBrowser 与 UE"),
    "introspect_tools.py": ("工具说明与诊断", "工具注册表或已启用的本地调试日志"),
    "gist_tools.py": ("Atlas 与视口摘要", "视口采集、NeuroBrowser 编码与本地图集"),
    "atlas_build_tools.py": ("Atlas 与视口摘要", "已采集图集、本地库或配置的服务；搜索还需语义编码"),
    "pile_tools.py": ("机位集合", "Shots 服务与当前用户身份，含创建、发布、修改和删除"),
    "local_semantic_tools.py": ("设计语义文档", "本机已保存语义文件；图片预览可访问配置的服务"),
    "semantic_layer_tools.py": ("设计语义文档", "本机语义文件及已发布云端快照，图片读取需配置的服务"),
}


def read_tree(path):
    return ast.parse(path.read_text(encoding="utf-8-sig"))


def is_tool_decorator(node):
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "mcp"
        and node.func.attr == "tool"
    )


def is_register_call(node):
    return isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "register"


class SourceGraph:
    def __init__(self, source_root):
        self.root = source_root
        self.trees = {}
        self.visited = set()
        self.definitions = []
        self.edges = []

    def tree(self, path):
        if path not in self.trees:
            self.trees[path] = read_tree(path)
        return self.trees[path]

    def imports(self, path):
        modules, symbols = {}, {}
        for node in self.tree(path).body:
            if not isinstance(node, ast.ImportFrom):
                continue
            if node.module == "mcp_server":
                for alias in node.names:
                    modules[alias.asname or alias.name] = self.root / (alias.name + ".py")
            elif node.module and node.module.startswith("mcp_server."):
                module = self.root / (node.module.removeprefix("mcp_server.").replace(".", "/") + ".py")
                for alias in node.names:
                    symbols[alias.asname or alias.name] = (module, alias.name)
        return modules, symbols

    def literal(self, path, expression):
        try:
            return ast.literal_eval(expression)
        except (ValueError, TypeError):
            pass
        modules, symbols = self.imports(path)
        if isinstance(expression, ast.Name):
            for node in self.tree(path).body:
                if isinstance(node, ast.Assign) and any(isinstance(target, ast.Name) and target.id == expression.id for target in node.targets):
                    return self.literal(path, node.value)
            if expression.id in symbols:
                other, name = symbols[expression.id]
                return self.literal(other, ast.Name(id=name))
        if isinstance(expression, ast.Attribute) and isinstance(expression.value, ast.Name):
            if expression.value.id in modules:
                return self.literal(modules[expression.value.id], ast.Name(id=expression.attr))
        raise ValueError(f"Unresolved constant {ast.unparse(expression)} in {path.name}")

    def visit(self, path, scope_name=None):
        key = (path, scope_name)
        if key in self.visited:
            raise ValueError(f"Repeated or cyclic registration of {path.name}:{scope_name}")
        self.visited.add(key)
        tree = self.tree(path)
        body = tree.body
        if scope_name:
            definitions = [node for node in body if isinstance(node, ast.FunctionDef) and node.name == scope_name]
            if len(definitions) != 1:
                raise ValueError(f"Expected one {scope_name} definition in {path.name}")
            body = definitions[0].body
        modules, _ = self.imports(path)
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                decorators = [item for item in node.decorator_list if is_tool_decorator(item)]
                if decorators:
                    if len(decorators) != 1 or len(node.decorator_list) != 1:
                        raise ValueError(f"Review additional decorators on {node.name}")
                    self.definitions.append((path, node, decorators[0]))
                elif any(is_tool_decorator(item) for item in ast.walk(node)):
                    raise ValueError(f"Tool registration is nested in helper {node.name}")
                continue
            if isinstance(node, ast.Expr) and is_register_call(node.value):
                call = node.value
                receiver = call.func.value
                if not isinstance(receiver, ast.Name) or receiver.id not in modules:
                    raise ValueError(f"Unresolved registration {ast.unparse(call)}")
                destination = modules[receiver.id]
                self.edges.append((path.name, destination.name))
                self.visit(destination, "register")
                continue
            for child in ast.walk(node):
                if is_register_call(child) or is_tool_decorator(child):
                    raise ValueError(f"Conditional or dynamic registration needs review at {path.name}:{node.lineno}")
                if isinstance(child, ast.Call) and isinstance(child.func, ast.Attribute) and child.func.attr in {"add_tool", "remove_tool"}:
                    raise ValueError(f"Dynamic tool mutation needs review at {path.name}:{node.lineno}")


def build_catalog(python_dir):
    graph = SourceGraph(python_dir / "mcp_server")
    graph.visit(graph.root / "server.py")
    server = FastMCP("NeuroMap signature export")
    origins = {}
    for path, original, decorator in graph.definitions:
        stub = copy.deepcopy(original)
        stub.decorator_list = []
        stub.body = [ast.Pass()]
        stub.args.defaults = [ast.parse(repr(graph.literal(path, value)), mode="eval").body for value in stub.args.defaults]
        stub.args.kw_defaults = [
            ast.parse(repr(graph.literal(path, value)), mode="eval").body if value is not None else None
            for value in stub.args.kw_defaults
        ]
        module = ast.fix_missing_locations(ast.Module(body=[stub], type_ignores=[]))
        namespace = dict(vars(typing), __name__="neuromap_signature_export")
        exec(compile(module, "<signature-only>", "exec"), namespace)
        function = namespace[original.name]
        options = {}
        for keyword in decorator.keywords:
            if keyword.arg == "annotations":
                annotation = keyword.value
                if not isinstance(annotation, ast.Call) or not isinstance(annotation.func, ast.Name) or annotation.func.id != "ToolAnnotations" or annotation.args:
                    raise ValueError(f"Unsupported annotations on {original.name}")
                options["annotations"] = ToolAnnotations(**{
                    item.arg: graph.literal(path, item.value) for item in annotation.keywords
                })
            elif keyword.arg in {"name", "title", "description", "structured_output"}:
                options[keyword.arg] = graph.literal(path, keyword.value)
            else:
                raise ValueError(f"Unreviewed tool option {keyword.arg} on {original.name}")
        name = options.get("name", original.name)
        if name in origins:
            raise ValueError(f"Duplicate registered tool {name}")
        options.setdefault("description", ast.get_docstring(original) or name)
        server.add_tool(function, **options)
        category, dependency = CATEGORIES.get(path.name, ("待分类接口", "按实现确认依赖"))
        origins[name] = {
            "file": path.relative_to(python_dir.parent).as_posix(),
            "line": original.lineno,
            "function": original.name,
            "signature": str(inspect.signature(function)),
            "category": category,
            "dependencies": dependency,
        }

    tools = asyncio.run(server.list_tools())
    names = [tool.name for tool in tools]
    if len(names) != len(origins) or set(names) != set(origins):
        raise ValueError("Registration and exported catalog disagree")
    version = (ROOT / "spec" / "VERSION").read_text(encoding="utf-8").strip()
    catalog = {
        "specification_version": version,
        "scope": "Complete reachable NeuroMap MCP registration from server.py",
        "tool_count": len(tools),
        "registration_edges": graph.edges,
        "tools": [tool.model_dump(mode="json", exclude_none=True) for tool in tools],
        "origins": origins,
    }
    return catalog, list(graph.trees)


def render_reference(catalog):
    version, tools, origins = catalog["specification_version"], catalog["tools"], catalog["origins"]
    counts = Counter(origins[tool["name"]]["category"] for tool in tools)
    lines = [
        "# NeuroMap MCP 完整接口目录", "",
        f"规范版本为 {TICK}{version}{TICK}，共 {len(tools)} 个接口。目录沿 server.py 的注册调用链生成，包含嵌套 register 调用。", "",
        "每项保留现有名称、参数默认值、返回类型标注、工具说明和声明的 MCP annotations。依赖说明用于理解当前实现，开源包的代码剥离范围另行确定。", "",
        "JSON Schema 见 [mcp-tools.json](../schemas/mcp-tools.json)。条目描述来自现有源码，历史提示与边界条件按原文保留。", "",
        "| 类别 | 数量 |", "| --- | --- |",
    ]
    lines.extend(f"| {category} | {count} |" for category, count in counts.items())
    lines.extend(["", "| 工具 | 类别 | 当前依赖 |", "| --- | --- | --- |"])
    for tool in tools:
        name, origin = tool["name"], origins[tool["name"]]
        lines.append(f"| {TICK}{name}{TICK} | {origin['category']} | {origin['dependencies']} |")
    for tool in tools:
        name, origin = tool["name"], origins[tool["name"]]
        lines.extend(["", f"## {name}", "", f"源码位置为 {TICK}{origin['file']}:{origin['line']}{TICK}。", "",
                      TICK * 3 + "python", f"{name}{origin['signature']}", TICK * 3, "",
                      tool["description"], "", "| 参数 | 必填 | 默认值 |", "| --- | --- | --- |"])
        schema = tool["inputSchema"]
        required = set(schema.get("required", []))
        for parameter, settings in schema.get("properties", {}).items():
            default = json.dumps(settings["default"], ensure_ascii=False) if "default" in settings else "—"
            marker = "是" if parameter in required else "否"
            lines.append(f"| {TICK}{parameter}{TICK} | {marker} | {TICK}{default}{TICK} |")
        if not schema.get("properties"):
            lines.append("| 无参数 | — | — |")
        if "annotations" in tool:
            lines.extend(["", "源码声明的 MCP annotations 如下。", "",
                          TICK * 3 + "json", json.dumps(tool["annotations"], ensure_ascii=False, indent=2), TICK * 3])
    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("neuromap_python", type=Path)
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--captured-on", help="Baseline date YYYY-MM-DD for an explicit export")
    args = parser.parse_args()
    python_dir = args.neuromap_python.resolve()
    catalog, sources = build_catalog(python_dir)
    target = ROOT / "schemas" / "mcp-tools.json"
    reference_path = ROOT / "spec" / "MCP-TOOLS.md"
    reference = render_reference(catalog)
    if args.check:
        existing = json.loads(target.read_text(encoding="utf-8"))
        # JSON arrays represent registration edges persisted from Python tuples.
        if existing != json.loads(json.dumps(catalog)):
            raise SystemExit("Tool catalog differs from the complete NeuroMap registration graph")
        if reference_path.read_text(encoding="utf-8") != reference:
            raise SystemExit("Human-readable tool reference differs from the catalog")
        print(f"PASS all {len(catalog['tools'])} registered MCP tools match schemas and reference")
        return
    if not args.captured_on:
        parser.error("--captured-on is required when writing a baseline")

    plugin_root = python_dir.parent
    sources.extend([
        python_dir / "mcp_server" / "bridge.py",
        *sorted((python_dir / "gsdl").glob("*.py")),
        python_dir / "tests" / "test_gsdl.py",
        plugin_root / "Source" / "NeuroMap" / "Private" / "Scene" / "NeuroMapProbe.cpp",
    ])
    commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=plugin_root, text=True).strip()
    baseline = {
        "specification_version": catalog["specification_version"],
        "source": "NeuroMap local working tree",
        "git_head": commit,
        "captured_on": args.captured_on,
        "schema_export_mcp_sdk": importlib.metadata.version("mcp"),
        "tool_count": catalog["tool_count"],
        "files": {path.relative_to(plugin_root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest() for path in sorted(set(sources))},
    }
    target.write_text(json.dumps(catalog, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    reference_path.write_text(reference, encoding="utf-8")
    (ROOT / "spec" / "BASELINE.json").write_text(json.dumps(baseline, indent=2) + "\n", encoding="utf-8")
    print(f"Exported all {len(catalog['tools'])} registered tools, reference and source fingerprints")


if __name__ == "__main__":
    main()
