# 语义提供方与掩码的连接方式

更新日期：2026-11-19。本文件说明语义职责和观测边界。独立运行时与标签示例已接到现有 MCP；实际配置及 request() 合同见 [后端接入说明](ADAPTERS.md)。下述 describe/search 是最小语义概念接口，运行时通过请求包装器接入，不改变 52 个工具的签名。

## 1. 开放的内容

掩码采集、像素归属、统计、对象关联、可见性与图像标注实现全部纳入开放范围。语义接口同时公开业务流程、提供方入口和可替换实现。下游只需补齐自己的数据、模型或服务，不应重写整个场景工具。

推荐的链路是：

```mermaid
flowchart LR
    A[UE 掩码与场景快照] --> B[对象与资产身份关联]
    B --> C[像素数、位置与可见性观测]
    B --> D[SemanticProvider]
    E[标签文件、引擎标签、设计文档] --> D
    F[可选模型或资产库服务] --> D
    C --> G[带来源的场景描述与查询]
    D --> G
```

例如掩码给出“某个对象占 1200 像素”，场景适配器确认它对应某资产，提供方返回该资产由作者标注为“宝箱”。结果保留像素观测和语义来源。名称/标签无法证明它在游戏中可交互，掩码也不负责判断奖励机制。

## 2. 哪些信息已经存在，哪些需要下游提供

| 信息 | 当前可用来源 | 下游职责 |
| --- | --- | --- |
| 可见像素归属、数量、边界、质心 | HitProxy 分析和 hitmask 输出 | 非 UE 软件实现等价采集；UE 复用公开实现 |
| 对象位置、尺寸、类型、资产路径、显式标签 | probe、actor_meta、场景清单 | 提供自己的场景适配器和数据 |
| 类别、标签、别名、文字说明 | 作者元数据、设计文档、资产库 | 文件映射即可开始；可换数据库或服务 |
| 地形“草地/泥土/水面”等名称 | 掩码层代码＋配置的语义映射表 | 维护项目层代码映射；未知代码原样保留 |
| 模糊自然语言或视觉相似检索 | 当前 NeuroBrowser/本地编码器路径 | 实现检索或编码提供方，声明所用能力与模型 |
| 设计意图、区域用途 | 已保存 Markdown 与几何，或已发布资料 | 提供文档数据，保留坐标、来源和发布状态 |

公开的文件示例是资产语义元数据，不是现有设计语义文件的替代格式。两者应由不同读取器接入，避免混淆资产类别和区域设计意图。

## 3. 最小 SemanticProvider：已有可运行模板

见 [provider.py](../examples/semantic-provider/provider.py)。

| 方法 | 输入 | 输出与含义 |
| --- | --- | --- |
| describe | 已解析的 asset_path | AssetSemantics，或 None 表示该资产尚未标注 |
| search | 查询文字、数量上限、可选类别 | 资产语义记录列表；在资产库内匹配，不代表场景里有这些对象 |

AssetSemantics 包含 asset_path、label、category、tags、description、source。未配置的模板抛出 ProviderNotConfigured。文件后端从作者填写的 JSON 读取标签，使用字面子串检索，不加载模型、不访问网络。

模板同时给出 enrich_observation 示例：保留 observation，另附 semantic_status 和 semantics。这个示例外壳是内部适配演示，不是当前 capture_view 或 semantic_search 的 MCP 响应格式。原工具适配时仍需经过现有渲染与错误处理。

示例文件格式由 [assets.schema.json](../examples/semantic-provider/assets.schema.json) 定义。它只验证示例元数据文件，未扩大 draft.3 的规范范围。

## 4. 接回现有语义接口时如何实现

现有语义检索路径位于 Python/mcp_server/semantic_tools.py，NB 调用位于 nb_client.py，输出组织位于 semantic_render.py。提取时保留场景清单建立、匹配深度、定位、计数和证据提示，仅替换检索/描述调用。

| 现有调用或能力 | 提供方责任 | 必须保留的规则 |
| --- | --- | --- |
| nb_client.search_unified | 搜索资产库，返回可关联的 asset_path、类别、排序与所用能力 | 结果排序或融合分数不能当作正确率；空结果与后端缺失分开 |
| nb_client.asset_description | 按资产身份读取说明 | 对象未标注可为空；后端失败须区分 |
| semantic_search(scope=library) | 使用库检索结果 | 不宣称该对象已放置在当前场景 |
| semantic_search(scope=scene) | 检索结果联接场景清单，再按需现场定位 | 保留 path/name/name~ 匹配差异和“仅已加载内容”范围 |
| semantic_search(scope=world) | 用查询向量检索已有 Atlas | 不能用文字标签示例冒充向量能力；编码空间要一致 |
| viewport_gist | 提供图像/资产聚合编码 | 可见性权重来自掩码；缺编码时沿用已声明的降级 |
| atlas_build_search | 提供对应 img/roster/gme 路径的查询编码 | 相同维度不代表相同空间，保留模型/索引身份检查 |

最小示例继续保留 describe/search。现已新增 src/opengsdl/example_provider.py 包装器，将同一标签文件映射为现有检索行与 capabilities_used/failed，并通过真实 semantic_search(scope=library) 验证。它不实现编码能力；请求 world 向量检索会明确报 capability_not_supported。NB 兼容客户端保留在独立运行时中，地址与认证来自显式提供方配置。

## 5. 其他需要公开模板的提供方

这些是职责划分，不是新增 MCP 工具。已实现的接入名称与限制见 ADAPTERS.md；其中 ProjectLayoutProvider 目前落为配置及适配代码：

| 提供方 | 下游需实现的内容 | 对应接口 |
| --- | --- | --- |
| EmbeddingProvider | 文本、图片或资产聚合向量；模型/索引身份、维度与能力报告 | world 语义检索、viewport_gist、Atlas 搜索 |
| ShotsProvider | 列表、详情、创建、发布、更新、删除及身份范围 | 六个 shot_pile_* |
| PublishedDocumentProvider | 读取/查询已发布的语义文档与来源 | list_semantic_layers、get_semantic_layer、query_semantic_features 的远端部分 |
| DocumentImageProvider | 读取被文档引用且允许访问的图片 | get_semantic_image、get_local_semantic_image |
| ProjectLayoutProvider | 地块命名、世界索引、地图尺寸、项目目录 | 航拍、导航及项目地图扩展 |
| CaptionProvider | 可选图像说明，附生成来源 | capture_view 的 VLM 增强 |

已有的本地文档查询、图集排序、来源合并和图片引用检查照常开放，不挖成空壳。只有真正需要下游环境的后端能力留下待实现入口。每个模板都要写清方法输入、返回结构、不可用行为和测试资料。

## 6. 掩码与语义关联的边界

- 当前 hitmask 行含 actor、asset、level、px、box、c、pos、color 等字段。asset 通常是短名，不直接等同于完整资产身份。
- 现有 viewblocks.mask_row_subject 用短名候选和位置关联缓存主语；semantic_tools._scene_join 则区分 path/name/name~。提取时保留这种证据强弱，不能把弱匹配升格为已确认身份。
- 示例要求调用方传入已解析的完整 asset_path，两个不同目录下的 SM_Chest 不会共享标签。该示例没有实现 UE 身份解析，也没有替换现有关联算法。
- 普通 Actor、ISM/HISM 组件聚合、地形表面有不同粒度。标签应挂在正确层级；未知地形标签不能靠猜测补齐。
- 掩码仅描述当前采集可见性。没有对应像素不等于世界中不存在对象；身份未知、行被截断、缺掩码或采集失败也不能归为“完全遮挡”。
- 类别和用途属于语义分类。几何值与像素数保留各自的测量/估计来源；模型解释不能覆盖采集证据。
- 示例 source=authored_metadata 指作者标注。接模型时应记录模型与方法，分数没有校准依据就不能称为真实概率。

## 7. 模板可用性的验收

示例已有测试覆盖：

1. 未配置提供方不会返回成功空结果。
2. 无检索匹配、资产未标注与后端不可用可区分。
3. 同短名、不同路径的资产不会串用类别。
4. 语义补充不修改观测输入；错误身份的返回被拒绝。
5. 重复资产身份不会静默覆盖。

现有验证已覆盖标签到 MCP 行格式、library 成功与 world 缺编码错误、文档本地/已发布来源合并，以及 HTTP 缺失、故障、重定向和写入传递。真实场景的 scene 路径、远端模型与线上服务仍需接入方集成验证。详细结果见 [验证记录](VALIDATION.md)。
