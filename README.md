# OpenGSDL

GSDL 把场景观测与空间测量整理成可查询、可下钻、可复核的描述。本仓库现在包含独立 Python 包、**全部 52 个 MCP 接口**、完整的掩码实现和可独立编译的 UE 插件。

协议版本为 **0.1.0-draft.3**，沿用已确认的 NeuroMap 52 接口基准。自有服务改为显式配置的可替换后端；本地场景处理、缓存、文档和几何查询可以独立运行。未配置 UE 或服务时，对应能力明确报告不可用。规范与实现版本分开维护。

当前版本为 **v0.1.0-dev.4 预览版**，见 [发布说明](docs/releases/v0.1.0-dev.4.md) 和 [GitHub Releases](https://github.com/youdrew/OpenGSDL/releases)。

## 快速运行

需要 Python 3.10 或更新版本。首次验证使用 Python 3.13 / Windows。

```powershell
python -m venv .venv
.venv/Scripts/python.exe -m pip install '.[test]'
.venv/Scripts/python.exe -m opengsdl --list-tools
```

上面的命令从实际 MCP 注册表列出 52 个工具。使用自制场景样例运行 stdio MCP：

```powershell
.venv/Scripts/python.exe -m opengsdl --data-dir .local-data --snapshot conformance/fixtures/office.exchange.json
```

此命令等待 MCP 客户端输入，并不是交互式命令行。客户端配置中的 command 指向虚拟环境 Python，args 使用 `-m opengsdl` 及所需参数；`--snapshot`、`--data-dir` 在客户端中建议使用绝对路径。导入后可以调用 `query(script="len(regions)")`，再通过 `list_regions()` 查看样例区域 ID 并调用 `describe_region`。

可运行的标签提供方及其他服务空壳见 [后端接入说明](docs/ADAPTERS.md)。不接服务也可以启动和使用缓存类工具。

## 连接 Unreal Editor

把 `adapters/unreal/NeuroMap` 放到自己项目的 `Plugins/NeuroMap`，编译并启用插件，然后运行：

```powershell
.venv/Scripts/python.exe -m opengsdl --project '<包含 .uproject 的项目目录>'
```

插件包含 NeuroMap、NeuroMapCaptureCore、精简的 NeuroMapLevelSearch 三个模块；不依赖 NeuroCore、NeuroBrowser 或原产品界面。HitProxy 采集、像素归属、掩码统计、可见性、标注、航拍和回退代码都在仓库中。已有 **UE 5.6 Win64 独立编译及 8 项原生测试通过**；RTX 4080 SUPER / D3D11 的真实场景截图、掩码与 MCP 查询链路已通过，见 [实测记录](docs/GPU-VALIDATION.md)。其他 UE 版本及复杂生产场景尚未验证。

## 仓库入口

| 入口 | 内容 |
| --- | --- |
| [协议规范](spec/SPEC.md) / [52 个 MCP 接口](spec/MCP-TOOLS.md) | Markdown 规范、完整接口目录 |
| [JSON Schema](schemas/) / [共享测试](conformance/README.md) | 跨实现的数据与行为基准 |
| [核心与运行时](src/) | gsdl、MCP、提供方、几何与本地文档实现 |
| [UE 插件](adapters/unreal/NeuroMap/) | 独立场景采集、掩码及编辑器适配 |
| [开源范围](docs/OPEN-SOURCE-SCOPE.md) | 52 项分类与交付状态 |
| [后端接入](docs/ADAPTERS.md) / [语义职责](docs/SEMANTIC-PROVIDERS.md) | 配置、可替换合同、可运行示例与空壳 |
| [验证记录](docs/VALIDATION.md) | 已完成验证、复现命令及尚未验证的边界 |
| [提取记录](spec/EXTRACTION.json) | 源码版本、适配后文件指纹、一个无法恢复的工作区快照差异 |

## 开发与验证

```powershell
powershell -ExecutionPolicy Bypass -File scripts/verify.ps1
```

验证会先重新安装非 editable 包，然后运行原有测试、共享用例、适配器测试及真实 MCP 子进程测试。后者从仓库外的临时目录启动，不依赖源项目或 PYTHONPATH。

修改公共行为时，请同步更新规范、Schema 和共享用例；提交一个最小场景样例有助于讨论歧义。协议编号在 spec/VERSION 单独维护。许可见 [LICENSE](LICENSE)。
