# 独立运行验证记录

首次验证：2026-11-19；发布前复验：2026-11-29。发布目标为公开仓库 youdrew/OpenGSDL，预览版本 v0.1.0-dev.4。下表所有检查在发布前重新执行并通过。

## 本次实际验证

| 检查 | 结果 | 证明范围 |
| --- | --- | --- |
| Python 非 editable 安装 | 成功，Python 3.13，MCP SDK 1.27.0 | 运行时从安装包加载，不要求原插件目录 |
| 原有回归测试 | 503 项：502 通过、1 跳过 | GSDL、缓存、查询、可见性/标注、导航、Atlas、本地和合并语义 |
| 协议共享测试 | 11 项通过，包含 20 个数据用例 | Schema、采样与计数规则、独立版本、提取后 GSDL 内核 |
| 最小语义示例 | 6 项通过 | 未标注与未配置区分、同名资产身份、保护观测输入 |
| 接口导出器 | 4 项通过 | 完整注册链、签名与元数据的静态导出 |
| 安装包/提供方测试 | 7 项通过 | 真实 stdio MCP 两项，以及 HTTP/空壳错误语义五项 |
| 独立 UE 插件构建 | UE 5.6.1 Win64 BuildPlugin 成功 | 三个模块无需 NeuroCore、NeuroBrowser 或源产品项目即可编译链接 |
| UE 原生自动化 | 8 项全部通过，无警告 | HitProxy 分类、表面投影、世界地块索引、航拍网格/命名/清单合并、PNG 颜色往返 |
| 真实 GPU 场景 | 7 组截图及掩码通过 | MCP → UE 5.6.1 / D3D11 → PNG / HitProxy → 查询、标注、遮挡与视图恢复；见 [实测记录](GPU-VALIDATION.md) |

唯一跳过项需要创建文件系统符号链接，当前 Windows 账户没有该权限。Windows reparse/junction 属性拒绝逻辑的其他测试仍然执行并通过。

真实 MCP 测试从仓库外临时目录启动已安装包，删除继承的 `PYTHONPATH`、`NEUROMAP_*`、`OPENGSDL_*`、`SIDECAR_*` 配置，然后：

- 初始化会话，列出 **52** 个工具，逐项核对名称和 `inputSchema` / `outputSchema` 与冻结目录一致。
- 导入自制 probe 样例，调用描述、查询、持久化及重新加载。
- 验证截图、具名地块航拍在没有 UE 时明确报适配器缺失。
- 验证缺少语义后端与 Shots 写后端不会返回成功空结果或虚假删除。
- 显式配置作者标签提供方，真实调用 library 语义检索；请求未实现的向量能力时明确报错。

HTTP 测试只启动临时回环测试服务器，不连接私有服务；覆盖 404 未标注、503 不可用、不跟随重定向、写请求实际传递、自定义提供方返回类型。测试没有使用实际账户或业务数据。

## 复现

在仓库根目录建立虚拟环境，然后：

```powershell
python -m venv .venv
powershell -ExecutionPolicy Bypass -File scripts/verify.ps1
```

该脚本会重新安装当前源码的普通 wheel，并在任一检查失败时终止。原有固定网格测试显式开启 `OPENGSDL_GRID_PROFILE=legacy_heightmap`，安装包隔离测试恢复默认未配置状态。

拥有 UE 5.6 与相应 C++ 工具链的开发者可以运行：

```powershell
powershell -ExecutionPolicy Bypass -File scripts/verify-unreal.ps1 -EngineRoot '<UE_5.6 安装目录>'
```

脚本在新的 artifacts 子目录内构建插件、创建仅启用该插件的测试项目，运行 NullRHI 自动化并检查 JSON 报告。首轮等价命令的日志为 `ue-build.log`、`ue-tests-stdout.log`，原生报告为 `artifacts/ue-tests/index.json`；这些本地生成文件不纳入源码发布。

2026-11-29 的 dev.4 复验使用 `scripts/verify.ps1`、`scripts/verify-unreal.ps1` 和 `scripts/verify-unreal-render.ps1`。本机 Python / 原生构建日志为 `gpu-release-python.log`、`gpu-release-unreal.log`，GPU 结果见 [实测记录](GPU-VALIDATION.md)。每次 UE 脚本都会输出独立报告目录。GitHub Actions 额外在 Windows / Python 3.13 上运行同一套 Python 验证；云端 CI 不安装 UE，UE 结果来自本地独立编译与实际编辑器测试。

2026-11-30 的 dev.5 复验：`scripts/verify.ps1` 全部通过（503 项回归 502 通过、1 项跳过，另有 11 + 6 + 4 + 7 项全部通过）；UE 4.27、5.6、5.7、5.8 的 `BuildPlugin -TargetPlatforms=Win64` 全部成功且插件代码无编译警告；`scripts/verify-unreal.ps1` 在 UE 5.6 上 8 项原生测试通过。4.27、5.7、5.8 只验证了编译，未运行编辑器测试。

构建可分发 Python wheel：

```powershell
.venv/Scripts/python.exe -m pip wheel --no-deps . -w dist
```

## 基准与提取差异

52 接口目录以 `spec/BASELINE.json` 中记录的源提交 `5b41d75645ca0ae8b849e57884bac62781261288` 及当时工作区文件哈希为准。源项目此后已发展到 54 个工具，本次保留用户确认的 52 个范围。

部分文件当时尚未提交，因此按记录哈希从历史或现存工作区恢复。`vision_capture_tool.py` 的当时工作区字节快照无法恢复，本次使用上述记录提交中的版本；其工具名称、参数与返回 Schema 仍与冻结基准一致。不能把此次提取描述为当时工作区的逐字节复刻。

剥离修改集中在：显式项目/数据目录、服务路由和认证注入、纯几何/名称解析搬移、独立 UE 模块及 UE 5.6 兼容修正。`spec/EXTRACTION.json` 记录来源和交付文件哈希。`scripts/extract_runtime.py` 仅用于向新目录恢复未适配上游快照，不能覆盖或重生成现有独立实现。

## 尚未验证与限制

- 原生算法测试使用 NullRHI；新增 GPU 集成测试使用真实 D3D11 硬件渲染，已通过基础不透明静态网格场景。复杂生产地图、地形/植被、透明材质、Nanite 及其他 RHI 尚未验收。
- 没有逐项连接真实 UE 场景和实际服务执行全部 52 个工具；已验证全量注册/Schema，运行测试覆盖上述路径。
- 其他 UE 版本、Linux/macOS 与其他 Python 小版本未执行验证；兼容头存在不代表这些组合已经通过。
- 自有服务端、模型权重、业务数据库及产品界面没有打包；需使用提供方配置、明确空壳或自己的实现。
- MCP 1.27.0 与本次安装的 pydantic-settings 组合会在 stderr 输出 lifespan 注解警告；当前初始化、工具发现和调用测试均通过。它不会进入 stdio 协议输出。
- 场景探针、掩码行与项目地块仍保留 UE 及原基准语义，跨引擎采集适配需要另行实现。
