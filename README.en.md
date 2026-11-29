# OpenGSDL

English | [中文](README.md)

GSDL turns scene observation and spatial measurement into descriptions that an LLM can query, drill into and verify. This repository contains a standalone Python package, **all 52 MCP tools**, the full 2D asset-mask implementation and an Unreal Engine plugin that builds on its own.

> **Design and benchmark write-up (Chinese)**: [Image masks and semantic abstraction for game scene understanding](https://eugenepage.com/zh-CN/2026/06/24/20260625.AIGameSeries-Article2/)
>
> The article explains why exposing editor UI endpoints to an LLM does not scale, how the 2D asset mask reuses the editor's Hit Proxy buffer as a stable instance segmentation, how GSDL compresses scene facts into LoD layers with explicit precision markers, how measurement tools such as `find_opening` work, and how this compares with Epic's official MCP. This repository is the part the article promised to open-source.

Protocol version **0.1.0-draft.3**, frozen on the confirmed 52-tool NeuroMap baseline. Proprietary services are replaced by explicitly configured, swappable providers; local scene processing, caching, documents and geometry queries run on their own. Without UE or a configured provider, the corresponding tools report that they are unavailable instead of returning empty success. The protocol and the implementation are versioned separately.

Current release: **v0.1.0-dev.5 preview**. See the [release notes](docs/releases/v0.1.0-dev.5.md) and [GitHub Releases](https://github.com/youdrew/OpenGSDL/releases).

## Supported Unreal Engine versions

| UE | Plugin build (Win64) | Native automation tests | Real GPU capture and mask |
| --- | --- | --- | --- |
| 4.27 | ✅ | not run | not run |
| 5.6 | ✅ | ✅ 8 tests | ✅ D3D11, see [GPU validation](docs/GPU-VALIDATION.md) |
| 5.7 | ✅ | not run | not run |
| 5.8 | ✅ | not run | not run |

"Build" means `RunUAT BuildPlugin -TargetPlatforms=Win64` finished without errors. Only 5.6 has been validated at runtime; compiling on another version does not prove runtime behaviour. Linux and macOS are untested.

## Quick start

Python 3.10 or newer is required (first validated with Python 3.13 on Windows).

```powershell
python -m venv .venv
.venv/Scripts/python.exe -m pip install .
.venv/Scripts/python.exe -m opengsdl --list-tools
```

This lists the 52 tools from the real MCP registry. To run the stdio MCP server on the bundled synthetic scene:

```powershell
.venv/Scripts/python.exe -m opengsdl --data-dir .local-data --snapshot conformance/fixtures/office.exchange.json
```

The command waits for an MCP client on stdin; it is not an interactive shell. Once connected, try `query(script="len(regions)")`, then `list_regions()` and `describe_region`.

A runnable author-tag provider and the templates for other backends are described in [docs/ADAPTERS.md](docs/ADAPTERS.md) (Chinese). Cache-based tools work without any backend.

## MCP client setup

Replace every path below with an **absolute path** on your machine. `command` points to the Python inside the virtual environment. Add `--project` to connect to Unreal; for offline use, `--data-dir` or `--snapshot` is enough.

**Claude Code**: add to `.mcp.json` in your project root:

```json
{
  "mcpServers": {
    "opengsdl": {
      "command": "D:/Tools/OpenGSDL/.venv/Scripts/python.exe",
      "args": ["-m", "opengsdl", "--project", "D:/MyUEProject"]
    }
  }
}
```

or from the command line:

```powershell
claude mcp add opengsdl -- D:/Tools/OpenGSDL/.venv/Scripts/python.exe -m opengsdl --project D:/MyUEProject
```

**Codex**: add to `~/.codex/config.toml`:

```toml
[mcp_servers.opengsdl]
command = 'D:\Tools\OpenGSDL\.venv\Scripts\python.exe'
args = ["-m", "opengsdl", "--project", 'D:\MyUEProject']
```

Any other stdio MCP client (Cursor, Cline, ...) works the same way: the virtual-environment Python as the command, `-m opengsdl` plus options as arguments. Semantic, Shots and other backends are configured through environment variables; see [docs/ADAPTERS.md](docs/ADAPTERS.md).

OpenGSDL can run alongside Epic's official MCP: the official server handles atomic editor operations, OpenGSDL handles region description, spatial measurement and masked captures.

## Connecting Unreal Editor

Copy `adapters/unreal/NeuroMap` into your project as `Plugins/NeuroMap`, build and enable it, then run:

```powershell
.venv/Scripts/python.exe -m opengsdl --project '<folder that contains your .uproject>'
```

The plugin has three modules: NeuroMap, NeuroMapCaptureCore and a trimmed NeuroMapLevelSearch. It does not depend on NeuroCore, NeuroBrowser or the original product UI. Hit Proxy capture, pixel ownership, mask statistics, visibility, annotation, aerial capture and the fallback paths are all in this repository.

The plugin does not write into your project content by default: baking an `aerial_capture` shot into a Content basemap texture (`bake_asset`) is off unless the request explicitly passes `true`.

## Where to look

| Entry | Contents |
| --- | --- |
| [Specification](spec/SPEC.md) / [52 MCP tools](spec/MCP-TOOLS.md) | Markdown spec and full tool catalogue |
| [JSON Schema](schemas/) / [conformance tests](conformance/README.md) | Cross-implementation data and behaviour baseline |
| [Core and runtime](src/) | gsdl, MCP server, providers, geometry and local documents |
| [UE plugin](adapters/unreal/NeuroMap/) | Standalone scene probe, masks and editor adapter |
| [Open-source scope](docs/OPEN-SOURCE-SCOPE.md) | Classification and delivery status of the 52 tools |
| [Validation record](docs/VALIDATION.md) | What has been verified, how to reproduce it, and known gaps |

Most design documents are currently written in Chinese.

## Development and validation

```powershell
powershell -ExecutionPolicy Bypass -File scripts/verify.ps1
```

The script reinstalls the package as a normal (non-editable) wheel, then runs the regression suite, the conformance cases, the provider tests and a real MCP subprocess test launched from a temporary directory outside the repository.

When you change public behaviour, update the spec, the schemas and the conformance cases together; a minimal scene sample helps when discussing ambiguities. The protocol number lives in `spec/VERSION`. Licensed under [MIT](LICENSE).
