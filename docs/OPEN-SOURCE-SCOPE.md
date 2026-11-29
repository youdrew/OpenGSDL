# NeuroMap 接口开放范围与适配边界

更新日期：2026-11-19。以 `0.1.0-draft.3` 已冻结的 52 个接口为基准；本次实际运行时已逐项核对输入、输出 Schema。源项目后来增加的两个接口未纳入这次范围。此范围取代此前只首批交付部分接口的建议。源码位置见 [结构化清单](interface-scope.json)，原始签名和说明见 [完整接口目录](../spec/MCP-TOOLS.md)。

## 1. 已确定的方向

**尽可能开放全部 52 个接口，包括现有掩码方案的实现。** 代码按职责拆包，不因为依赖 UE、模型、项目配置或自有服务而从开放目录中删掉接口。

公开交付包含三类内容：

- 已有可复用实现：算法、缓存、查询、数据解析、掩码分析、UE 采集与编辑器控制。
- 外部能力适配：保留业务流程、输入输出及现有客户端，将地址、认证、模型、数据存储和项目规则接到可替换后端。
- 开发者模板：未配置后端时明确返回不可用，写清需要实现的方法、数据含义、示例和验收用例。空壳不冒充已经完成的功能。

当前交付对象是接口、可复用代码、客户端与模板。线上服务端、项目数据和模型权重分别记录发布范围；下游通过配置接入自己的数据与后端。

| 主要运行路径 | 数量 | 公开交付目标 |
| --- | ---: | --- |
| 通用计算、本地缓存、文件及运行时辅助 | 20 | 实现、测试、示例；解除项目目录和服务导入耦合 |
| UE 观测、控制与状态 | 17 | UE 适配实现，含掩码与航拍；项目规则独立配置 |
| 服务关联或混合路径 | 15 | 业务实现、已有客户端、提供方接口与未配置模板 |
| **合计** | **52** | **全部公开接口与对应实现/适配入口** |

这是主要路径统计。混合接口中的本地算法也开放；不将 15 个接口整体替换成空函数。实际可用性应逐项说明：依赖 UE、需要后端配置、支持降级、尚待实现。

## 2. 52 项交付矩阵

下表记录开放归属。它不修改当前 MCP 方法、参数、探针版本或输出含义。源码已经提取到 src/ 和 adapters/unreal/。52 个接口都实际注册；依赖环境的能力保留明确的适配入口，详见 [配置和替换后端](ADAPTERS.md)。表中“提取处理”记录原始耦合及处理方向；当前完成度以本文第 7 节和验证记录为准。

### 通用或本地：20 项

| 接口 | 协议定位 | 依赖与提取处理 | 开放形式 |
| --- | --- | --- | --- |
| [`expand`](../spec/MCP-TOOLS.md#expand) | 场景核心 | UE：无需实时 UE；服务：无。缓存快照上的实例、子簇和统计展开。 | 公开实现 |
| [`compare`](../spec/MCP-TOOLS.md#compare) | 场景核心 | UE：无需实时 UE；服务：无。缓存对象的标量或空间关系比较。 | 公开实现 |
| [`relation_trace`](../spec/MCP-TOOLS.md#relation_trace) | 场景核心 | UE：无需实时 UE；服务：无。在已有关系图上遍历。 | 公开实现 |
| [`breakdown`](../spec/MCP-TOOLS.md#breakdown) | 场景核心 | UE：无需实时 UE；服务：无。按资产类、尺寸和层位拆分统计。 | 公开实现 |
| [`gsdl_help`](../spec/MCP-TOOLS.md#gsdl_help) | 协议辅助 | UE：无；服务：无。语言卡；保留现有 GSDL 规则。 | 公开实现 |
| [`search_subjects`](../spec/MCP-TOOLS.md#search_subjects) | 通用检索 | UE：只读已有场景/视图缓存；服务：无。缓存名称检索；中文别名表应独立为可配置数据。 | 公开实现 |
| [`filter_subjects`](../spec/MCP-TOOLS.md#filter_subjects) | 通用检索 | UE：只读已有场景/视图缓存；服务：无。缓存主语过滤；默认附近位置来自已有截图，不另采集。 | 公开实现 |
| [`region_assets_summary`](../spec/MCP-TOOLS.md#region_assets_summary) | 通用资产清单 | UE：只读场景缓存；服务：业务调用无；同文件导入 nb_client。只产出资产标识和计数，并不调用 NeuroBrowser；需与 semantic_search 拆文件。 | 公开实现 |
| [`tag_region`](../spec/MCP-TOOLS.md#tag_region) | 通用区域管理 | UE：无实时依赖；服务：无。给缓存区域加标签。 | 公开实现 |
| [`list_regions`](../spec/MCP-TOOLS.md#list_regions) | 通用区域管理 | UE：无实时依赖；服务：无。列出已缓存区域及范围。 | 公开实现 |
| [`compare_regions`](../spec/MCP-TOOLS.md#compare_regions) | 通用区域管理 | UE：无实时依赖；服务：无。比较快照及主语级差异；现行 diff 按主语名称匹配，不承诺跨编辑稳定对象 ID。 | 公开实现 |
| [`persist_regions`](../spec/MCP-TOOLS.md#persist_regions) | 本地存储扩展 | UE：默认目录来自 UE 文件桥；服务：无。保存 raw probe、查询与标签；将存储目录从 bridge 中解耦。 | 公开实现 |
| [`load_regions`](../spec/MCP-TOOLS.md#load_regions) | 本地存储扩展 | UE：默认目录来自 UE 文件桥；服务：无。从 raw probe 重建 Snapshot；显式目录和重建流程可独立运行。 | 公开实现 |
| [`tool_info`](../spec/MCP-TOOLS.md#tool_info) | MCP 运行时辅助 | UE：无；服务：无。依赖 FastMCP 工具注册表；不是 GSDL 数据格式的必选能力。 | 公开实现 |
| [`debug_log_sample`](../spec/MCP-TOOLS.md#debug_log_sample) | 运行时诊断 | UE：日志目录目前由文件桥配置；服务：无。本地日志读取；日志位置与服务注册解耦。 | 公开实现 |
| [`query`](../spec/MCP-TOOLS.md#query) | Python 查询扩展 | UE：缓存数据，无实时场景请求；服务：业务调用无；构造作用域会导入 semantic_tools。受限 Python 查询，可开源现有执行器；不要求其他语言照搬 Python 对象内部结构。 | 公开实现 |
| [`atlas_status`](../spec/MCP-TOOLS.md#atlas_status) | Atlas 扩展 | UE：路径来自 bridge；不需要实时编辑器；服务：业务调用无；所在 gist_tools 导入 nb_client。本地库状态实现一起开放；与 gist_tools 的 NB 导入拆开。 | 公开实现 |
| [`search_local_semantics`](../spec/MCP-TOOLS.md#search_local_semantics) | 设计语义文档扩展 | UE：默认读项目配置；显式根目录可解除；服务：无网络调用。公开本地文件发现和文字检索实现；不是资产向量检索。 | 公开实现 |
| [`get_local_semantic_document`](../spec/MCP-TOOLS.md#get_local_semantic_document) | 设计语义文档扩展 | UE：数据坐标为 unreal_cm；不调用编辑器；服务：无网络调用。公开 Markdown 读取、分页与内容哈希实现；保留本地来源语义。 | 公开实现 |
| [`query_local_semantics`](../spec/MCP-TOOLS.md#query_local_semantics) | 设计语义文档扩展 | UE：按已保存的厘米制几何查询；服务：无网络调用。公开点、路径、多边形查询实现；Sublevel 几何不现场重算。 | 公开实现 |

### UE 适配：17 项

| 接口 | 协议定位 | 依赖与提取处理 | 开放形式 |
| --- | --- | --- | --- |
| [`describe_region`](../spec/MCP-TOOLS.md#describe_region) | 场景核心＋采集适配 | UE：新采集/刷新需要 UE；缓存重渲染不需要；服务：无。协议定义区域、Snapshot、LoD；probe 与相机查询放 UE 适配器。 | 公开实现 |
| [`nm_status`](../spec/MCP-TOOLS.md#nm_status) | 适配器诊断 | UE：读取 bridge 状态、缓存和响应文件时间；服务：无。本身主要检查文件和本地状态，不要求每次发 UE 请求；名称暂按基准保留。 | 公开实现 |
| [`capture_view`](../spec/MCP-TOOLS.md#capture_view) | 通用视觉能力＋UE 实现 | UE：视口/SceneCapture/HitProxy，可能调整选择集；服务：可选本地 VLM sidecar；不是主流程必需。开放截图、掩码、标注与可见性结果；VLM caption 保留为可选扩展，缺失时仍可截图。 | 公开实现 |
| [`query_view`](../spec/MCP-TOOLS.md#query_view) | 通用视觉查询＋UE 实现 | UE：已有 HitProxy 缓存可直接读；回退射线需要 UE；服务：无。像素/区域/全帧查询；跨引擎定义可见性含义，HitProxy 算法属于 UE 实现。 | 公开实现 |
| [`skyline`](../spec/MCP-TOOLS.md#skyline) | 通用测量＋UE 实现 | UE：场景天际线射线采集需要 UE；服务：无。参考图剪影比较可离线；保留测量与估计的区分。 | 公开实现 |
| [`scan_density`](../spec/MCP-TOOLS.md#scan_density) | 通用场景扫描＋UE 扩展 | UE：UE 世界、已加载内容及流送关卡；服务：无。密度与加载覆盖信息可复用；地块和项目网格信息属于适配器。 | 公开实现 |
| [`fly_to`](../spec/MCP-TOOLS.md#fly_to) | 编辑器相机控制 | UE：UE 视口；可涉及地块加载；服务：无。相机位姿可通用；UE 朝向换算、加载策略及状态修改保留在适配器。 | 公开实现 |
| [`stream_tiles`](../spec/MCP-TOOLS.md#stream_tiles) | UE 流送扩展 | UE：当前主要面向 World Composition；服务：无。开源 UE 扩展；项目地块命名和预算逻辑单独配置，不作为其他软件必选能力。 | 公开实现 |
| [`focus_on_asset`](../spec/MCP-TOOLS.md#focus_on_asset) | 通用定位任务＋UE 实现 | UE：查找、相机、选择、遮挡与可见性验证；服务：无。业务编排可复用；实际导航和证据采集通过 UE 适配器。 | 公开实现 |
| [`select_actors`](../spec/MCP-TOOLS.md#select_actors) | UE 选择扩展 | UE：UE Actor/实例选择集；服务：无。保留现有 Actor/组件/实例语义；其他软件可以另做对象选择适配。 | 公开实现 |
| [`get_selection`](../spec/MCP-TOOLS.md#get_selection) | UE 选择扩展 | UE：UE 当前选择集；服务：无。读取当前选择；不把 Actor 标识格式提升为通用对象标准。 | 公开实现 |
| [`verify_locate`](../spec/MCP-TOOLS.md#verify_locate) | 通用证据核验＋UE 实现 | UE：对缓存声明位置重新 probe；服务：无。比较规则可通用，现场证据来自 UE。 | 公开实现 |
| [`find_by_class`](../spec/MCP-TOOLS.md#find_by_class) | 对象查询＋UE 类型扩展 | UE：实时 find，类名/资产路径采用 UE 语义；服务：无。匹配与结果规则可复用；UE 类型、资产与 Sublevel 字段留在适配器。 | 公开实现 |
| [`actor_meta`](../spec/MCP-TOOLS.md#actor_meta) | 对象元数据＋UE 扩展 | UE：UE Mesh/材质/LOD/关卡元数据；服务：无。公共尺寸等可通用；材质、LOD 和项目标签保持扩展字段。 | 公开实现 |
| [`find_anomalies`](../spec/MCP-TOOLS.md#find_anomalies) | 通用分析＋UE 证据 | UE：场景枚举、包围盒与碰撞射线；服务：无。异常判定代码可开放；当前检测依赖 UE 证据且含场景启发式。 | 公开实现 |
| [`find_opening`](../spec/MCP-TOOLS.md#find_opening) | 通用空间测量＋UE 实现 | UE：多测站 probe 与碰撞射线；服务：无。开口识别与精度规则可复用；射线后端由 UE 提供。 | 公开实现 |
| [`aerial_capture`](../spec/MCP-TOOLS.md#aerial_capture) | 航拍与项目地图扩展 | UE：UE 正交采集；LevelSearch 地块/世界索引与烘焙路径；服务：采集不需要远端服务，但所在模块有项目/工具链耦合。纳入开放实现；把 Capture、网格、WorldIndex 与项目纹理路径拆成适配模块，不因此删除接口。 | 公开实现 |

### 服务关联与混合：15 项

| 接口 | 协议定位 | 依赖与提取处理 | 开放形式 |
| --- | --- | --- | --- |
| [`semantic_search`](../spec/MCP-TOOLS.md#semantic_search) | 资产语义检索扩展 | UE：scene 模式需 UE 清单和定位；world/library 路径不同；服务：NeuroBrowser 检索/编码及认证路由。公开 scene/world/library 调度、资产关联及定位逻辑；检索/描述通过可替换 SemanticProvider，向量通过 EmbeddingProvider。 | 实现＋可替换后端/模板 |
| [`viewport_gist`](../spec/MCP-TOOLS.md#viewport_gist) | 视图语义与 Atlas 扩展 | UE：需要 UE 截图与视图缓存；服务：NeuroBrowser 编码；不可用时向量部分降级。公开掩码覆盖率汇总、摘要与写库编排；外接编码器，缺失时保留已有降级语义。 | 实现＋可替换后端/模板 |
| [`atlas_build_status`](../spec/MCP-TOOLS.md#atlas_build_status) | 离线图集诊断扩展 | UE：读取本地构建库，不需实时编辑器；服务：本地统计可运行；额外检查本地 worker 与已配置 Shots 来源。公开本地统计及来源报告；服务/worker 状态查询可替换，缺失须明确报告。 | 实现＋可替换后端/模板 |
| [`atlas_build_search`](../spec/MCP-TOOLS.md#atlas_build_search) | 图集检索扩展 | UE：已有构建库可脱离实时 UE；自动找 NB 地址可能用桥；服务：img 需 NB；roster 可本地或 NB；gme 为本地 worker；另有云来源检查。公开匹配与排序；编码器按模型身份适配，本地或服务均可，不能混合向量空间。 | 实现＋可替换后端/模板 |
| [`shot_pile_list`](../spec/MCP-TOOLS.md#shot_pile_list) | Shots 产品服务扩展 | UE：可显式 world；默认世界解析使用项目资料；服务：Shots 服务、路由和身份。列出服务端机位集合。 公开接口、客户端与适配模板；服务端存储/身份由 ShotsProvider 实现。 | 实现＋可替换后端/模板 |
| [`shot_pile_get`](../spec/MCP-TOOLS.md#shot_pile_get) | Shots 产品服务扩展 | UE：可显式 world；服务：Shots 服务、路由和身份。读取集合详情。 公开接口、客户端与适配模板；服务端存储/身份由 ShotsProvider 实现。 | 实现＋可替换后端/模板 |
| [`shot_pile_add`](../spec/MCP-TOOLS.md#shot_pile_add) | Shots 产品服务扩展 | UE：可显式 world；服务：Shots 服务、路由和身份。创建草稿集合；属于服务端状态写入。 公开接口、客户端与适配模板；服务端存储/身份由 ShotsProvider 实现。 | 实现＋可替换后端/模板 |
| [`shot_pile_present`](../spec/MCP-TOOLS.md#shot_pile_present) | Shots 产品服务扩展 | UE：可显式 world；服务：Shots 服务、路由和身份。将集合提交为用户可见结果，涉及发布状态。 公开接口、客户端与适配模板；服务端存储/身份由 ShotsProvider 实现。 | 实现＋可替换后端/模板 |
| [`shot_pile_update`](../spec/MCP-TOOLS.md#shot_pile_update) | Shots 产品服务扩展 | UE：可显式 world；服务：Shots 服务、路由和身份。更新服务端集合。 公开接口、客户端与适配模板；服务端存储/身份由 ShotsProvider 实现。 | 实现＋可替换后端/模板 |
| [`shot_pile_clear`](../spec/MCP-TOOLS.md#shot_pile_clear) | Shots 产品服务扩展 | UE：可显式 world；服务：Shots 服务、路由和身份。删除整个指定集合；当前调用 DELETE，返回 deleted，不只是清空集合里的机位。 公开接口、客户端与适配模板；服务端存储/身份由 ShotsProvider 实现。 | 实现＋可替换后端/模板 |
| [`list_semantic_layers`](../spec/MCP-TOOLS.md#list_semantic_layers) | 设计语义多源扩展 | UE：本地文件与项目配置；无实时场景采集；服务：本地优先＋云发布快照补充；单侧失败可降级。公开本地/云端合并与来源报告；已发布资料由 PublishedDocumentProvider 提供。 | 实现＋可替换后端/模板 |
| [`get_semantic_layer`](../spec/MCP-TOOLS.md#get_semantic_layer) | 设计语义多源扩展 | UE：本地已保存文件；无实时场景采集；服务：本地优先＋云快照与发布状态。公开本地优先读取、发布信息与来源区分；发布资料接口提供模板。 | 实现＋可替换后端/模板 |
| [`query_semantic_features`](../spec/MCP-TOOLS.md#query_semantic_features) | 设计语义多源扩展 | UE：本地厘米制几何；无实时场景采集；服务：本地优先＋云查询补充。公开空间查询、去重与来源合并；远端数据查询通过发布文档适配器。 | 实现＋可替换后端/模板 |
| [`get_semantic_image`](../spec/MCP-TOOLS.md#get_semantic_image) | 发布文档媒体扩展 | UE：不需要实时 UE；服务：Shots 文档图片服务与认证。公开引用验证与预览逻辑；DocumentImageProvider 提供服务路由与取图能力。 | 实现＋可替换后端/模板 |
| [`get_local_semantic_image`](../spec/MCP-TOOLS.md#get_local_semantic_image) | 本地文档媒体扩展 | UE：先读本地已保存 Markdown；服务：图片仍来自配置的 Shots 文档服务。公开本地文档引用验证；图片后端可替换，缺省模板不伪装成离线取图。 | 实现＋可替换后端/模板 |

## 3. 掩码方案完整纳入

开放的范围包括：

1. UE 视口 HitProxy 采集，以及已有离线/commandlet 的 ID 缓冲分析入口。
2. 像素到 Actor/实例组件/地形层的归属、无对象及其他代理像素的处理。
3. 像素数、包围矩形、质心、颜色表、关卡统计与 PNG 输出。
4. Python 对象关联、可见像素占比、已知对象的零像素结果、点/框/全帧查询。
5. focus/layout 标注、地形层标签适配、无掩码时的射线或 AABB 回退，以及对应测试。

主要代码起点是：

- Source/NeuroMapCaptureCore：NeuroMapHitProxyAnalysis、NeuroMapSurfaceProjection、NeuroMapCaptureQuality 及测试。
- Source/NeuroMap/Private/Scene/NeuroMapView.cpp：采集与 hitmask 输出。
- Source/NeuroMapCompat、所需的最小 ticker 兼容代码；离线采集适配器按实际调用链提取。
- Python/gsdl/viewblocks.py 与 mcp_server 的 vision_capture、vision_capture_tool、vision_tools、viewkit、image_return。
- vision_capture._name_terrain_rows 及必要的 terrain/capture_artifacts 适配逻辑；地形层语义映射表改为可配置文件，提供自制示例。

必须保留现有边界：ISM/HISM 的掩码主体按组件聚合，不宣称每一株草都有稳定独立 ID；掩码颜色是当前采集归属的标识，不自动成为跨场景永久标识。Actor 行可能截断，完整关卡统计应保留。地形逐像素求解、面积主导回退和无标签状态要可区分。pose、活动视口和离线采集路径按各自实际能力报告，不能统一标成实测掩码。

掩码回答“哪些可见像素属于哪个已知对象或地形层”；类别、用途、设计意图由元数据或语义提供方补充。像素测量和语义解释分别保留证据。详见 [语义与掩码适配说明](SEMANTIC-PROVIDERS.md)。

## 4. 语义如何提供

公开基础数据和拼接流程，允许下游提供语义来源：

- 作者填写的资产类别、标签、别名与说明；引擎已有的类型和显式标签。
- 区域设计 Markdown 与几何范围，保留本地保存/已发布来源和单位差异。
- 可选的文本/图片模型、向量检索或既有资产库服务。

不要求下游必须使用 NeuroBrowser 或某个模型。先给一个能实际运行的文件标签后端，再给 SemanticProvider 模板，开发者可以接自己的服务。当前已有示例位于 [examples/semantic-provider](../examples/semantic-provider/README.md)。

现有 semantic_search 的 scene/library/world 含义继续保留：资产库检索命中不证明场景里存在对象；scene 需要联接场景清单并按需现场定位；world 需要与已有 Atlas 向量匹配的编码器。本地示例只演示资产语义读取和字面标签检索，不声称已替代完整 semantic_search。

## 5. 空壳必须包含的约定

| 情况 | 约定 |
| --- | --- |
| 未配置后端 | 明确说明所需提供方和如何实现/配置；不能返回成功空数组 |
| 已配置但没有匹配 | 正常空结果，并保留查询范围与数据来源 |
| 单个对象没有标注 | 保留几何/像素观测，标为未标注，不删除对象或猜标签 |
| 后端超时或失败 | 报告失败来源；只有原有接口支持时才降级 |
| 仅支持部分能力 | 明确所支持的检索/编码/文档/图片能力，不伪装全部可用 |
| 需要写入或删除 | 无后端时明确失败，绝不返回虚构的创建/更新/删除成功 |

适配器的不可用状态已映射到现有工具的文本或 JSON 错误返回方式。尚未统一不同工具的错误格式，不能把示例 JSON 当成当前 52 个工具的通用返回协议。

公开模板可以被注册给开发者检查，但工具描述和状态应明确标记 requires provider / not configured；也允许部署方仅启用可用模块。无论部署选择哪种方式，完整接口目录与模板都公开保留。

## 6. 提取工作的边界

建议同仓库维护规范、gsdl-core、MCP 运行层、UE 适配器和 providers，避免把实现依赖写成协议强制依赖。

| 已发现的耦合 | 处理 |
| --- | --- |
| server.py 启动即创建 FileBridge 并导入所有服务模块 | 分离状态/存储/采集配置，按模块装配；缺服务不影响无关工具启动 |
| region_assets_summary 与 semantic_search 共用 semantic_tools.py | 抽出纯资产摘要和纯渲染，不连带导入 NB |
| query_sandbox 及 gist_tools 间接引入服务模块 | 纯辅助函数、本地缓存和服务提供方分离 |
| nb_client、pile_tools、文档服务使用 NeuroCore 认证/路由 | 公开客户端逻辑，配置和凭据由调用方注入；保留产品路由作为可选适配 |
| uplugin/Build.cs/NeuroMap.cpp 同时绑定产品界面、协作和场景功能 | 建立独立可编译的场景/捕获模块；界面或服务模块各自可选 |
| CaptureCore 的兼容头间接依赖 NeuroCore ticker | 独立提供所需小组件，不把完整账号/产品模块作为强制依赖 |
| nav_grid 固定某世界 252m、8×8，nav_scope 使用项目路径 | 提供 ProjectLayoutProvider 或配置样例，未知地图不能套用这些假设 |
| aerial_capture 进入 LevelSearch 网格、世界索引、纹理烘焙 | 保留接口及可复用采集实现，把项目地图/目录规则放提供方 |
| 本地语义模块混有 SVN、发布与图片端点代码 | 只读文档/几何、发布文档、图片读取分别装配 |

完整接口都开放，并不要求把线上产品单体直接复制成开源包。保留已有可复用算法及客户端；真正属于下游环境的数据、服务、模型和项目规则，通过显式接口提供。

## 7. 当前交付与验证边界

本次已完成：

- 52 个接口全部保留，20/17/15 分类不变；真实 MCP 注册表的名称、输入/输出 Schema 与基准一致。
- gsdl、MCP、文档几何、查询与缓存剥离为可安装的独立 Python 包。
- 完整掩码和航拍代码进入独立 UE 插件，UE 5.6 Win64 编译和 8 项原生自动化测试通过。
- semantic、shots、documents、gme、roster 接到统一可替换提供方；images 与 caption 保留显式 HTTP 适配。没有配置时不访问原产品配置或默认服务。
- 作者标签示例已接入真实 MCP，其他服务有空壳和请求/响应合同。
- 原项目网格启发式改为显式启用，地形标签表由接入方配置；本地语义几何算法已解除对私有 Shots 服务端的导入。
- 已运行安装包隔离测试、原有回归测试、协议共享用例和提供方错误语义测试，详见 [验证记录](VALIDATION.md)。

基础 UE 场景的 GPU 截图、掩码与 MCP 查询已通过，见 [实测记录](GPU-VALIDATION.md)。复杂生产场景、多 UE 版本及接入方真实服务尚未做端到端验证。Atlas 业务数据库、模型权重、线上服务端和原产品界面不随本包发布。项目布局目前采用显式配置及可修改的适配代码，尚未抽象为完整的跨引擎 ProjectLayoutProvider 插件接口。

2026-11-29 完成发布前复验，首个公开代码预览版为 v0.1.0-dev.3，发布目标为 youdrew/OpenGSDL。后续贡献应优先补充真实场景样例、其他引擎适配与可重复的后端合同测试。

v0.1.0-dev.4 补充真实 GPU 验证，并修复 PNG 编码及视图模式问题。

v0.1.0-dev.5 统一输出头为 `@gsdl`、关闭航拍默认写入 Content，并在 UE 4.27 / 5.7 / 5.8 上补充插件编译验证，见 [发布说明](releases/v0.1.0-dev.5.md)。
