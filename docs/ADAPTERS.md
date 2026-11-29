# 配置和替换后端

更新：2026-11-19。52 个 MCP 名称和参数保持 draft.3 基准。下面是实现内部的适配合同，不增加 MCP 工具，也不改变协议编号。

## 无服务运行

安装后可直接启动 `python -m opengsdl`，全部工具仍会注册。使用 `--snapshot` 导入自制 probe 样例后可以描述、查询、展开、比较、保存和恢复缓存。没有配置 UE 的实时工具返回 `adapter_not_configured`；没有配置后端的服务能力返回 `provider_not_configured`。各工具沿用原来的文本或 JSON 错误外壳。

## 两种替换方式

1. 配置 HTTP 后端：`OPENGSDL_<NAME>_URL`，可选 `OPENGSDL_<NAME>_API_KEY`。密钥以 `X-API-Key` 传递。不会读取 NeuroCore 配置或自动探测私有服务；不会跟随 HTTP 重定向。
2. Python 提供方：安装自己的包，设置 `OPENGSDL_PROVIDER_FACTORY=your_package.providers:create`。工厂返回名称到对象的字典，同名对象优先于 HTTP 配置。

每个对象实现：

```python
def request(self, method: str, path: str, *, params=None, body=None) -> dict:
    ...
```

`path` 是已有客户端的相对 API 路径；Shots 的查询参数可能已经附在 path 上，应使用 `urllib.parse.urlsplit/parse_qs` 解析。成功返回 JSON 对象；不支持的能力抛 `ProviderError('capability_not_supported: ...')`，没有配置抛 `ProviderNotConfigured`。HTTP 404（资产未标注）和 503（后端不可用）保留区别。写操作只有真正完成后才能返回成功。

完整空壳见 [custom_backend.py](../examples/providers/custom_backend.py)。可以只注册自己支持的提供方；其余名称由环境变量提供，或者保持明确不可用。自定义实现的异常消息不要包含密钥或私人数据。

| NAME | 对应能力 | 后端合同 |
| --- | --- | --- |
| `SEMANTIC` / `semantic` | 资产库检索、说明、图像/文字/资产集合向量 | 下节；客户端为 `src/mcp_server/nb_client.py` |
| `SHOTS` / `shots` | 六个 `shot_pile_*`、世界列表、来源健康状态 | `/api/worlds`、`/api/shots/piles`、`/api/shots/piles/one`、`/api/health` |
| `DOCUMENTS` / `documents` | 已发布的设计语义图层、文档、空间查询 | `/api/sem/layers`、`/api/sem/layers/<uuid>`、`/api/sem/layers/query` |
| `GME` / `gme` | Atlas 的 GME 查询编码 | POST `/embed/text`，body=`{"text":"..."}`，返回 `vector`、`stamp`，可附 `device`、`seconds` |
| `ROSTER` / `roster` | Atlas 的 roster 查询编码 | 同上；向量空间必须匹配索引保存的 stamp |

环境变量前缀用大写 NAME，Python 工厂字典用小写名称。Shots 可显式设置 `OPENGSDL_SHOTS_UID`，HTTP 客户端以 `X-Neuro-Uid` 发送；身份认证与权限仍由接入方实现。旧 `NEUROMAP_NB_URL`、`NEUROMAP_SHOTS_URL` 仅作为显式 URL 的兼容别名。

### 资产语义和编码

| 请求 | 输入 | 返回对象的关键字段 |
| --- | --- | --- |
| GET `/api/health` | 无 | 能力/状态说明 |
| GET `/api/search/unified` | `q`, `top_k`, `category`, `asset_class`, `path_prefix`，以及三种权重 | `results`，`capabilities_used`，`capabilities_failed`；行包含完整 `asset_path`、`asset_name`、`category`、`rank`，可附说明与分数 |
| GET `/api/asset/description` | `path` | `description`；没有标注用 null 或 HTTP 404 |
| GET `/api/embed/text` | `q` | `vector`, `dim`, `model`, `index_prefix`；与图像塔同空间 |
| GET `/api/embed/text_bgem3` | `q` | 同上，但属于 BGE-M3 / roster 空间 |
| POST `/api/embed/image` | `image`：base64 图片 | `vector`, `dim`, `model`, `index_prefix` |
| POST `/api/embed/aggregate` | `items`：`{name 或 path, weight}` 列表 | `vector`（可缺）、`resolved`、`missing`、`total_weight`、`dim`、`model`、`index_prefix` |

文字标签检索不需要模型。已有 [MetadataProvider](../src/opengsdl/example_provider.py) 把作者标签映射到原 MCP 检索行，已用真实 MCP 验证：

```powershell
$env:OPENGSDL_PROVIDER_FACTORY = 'opengsdl.example_provider:create'
$env:OPENGSDL_METADATA_FILE = (Resolve-Path examples/semantic-provider/assets.json).Path
.venv\Scripts\python.exe -m opengsdl
```

调用 `semantic_search(query="宝箱", scope="library")` 即可得到示例资产。它只做字面匹配，声明 `authored_metadata` 来源；不会伪造嵌入向量。`scope="scene"` 还需要 UE，`scope="world"` 需要实际编码器及匹配的 Atlas 数据。向量维数相同不足以证明空间相同，原有模型/索引标识校验继续生效。

### Shots 与设计文档

Shots 客户端保留草稿、追加、发布、修改、删除编排，见 [pile_tools.py](../src/mcp_server/pile_tools.py)。`GET /api/worlds` 返回 `worlds`；列表返回 `piles`；读取、创建与修改返回 `pile`。pile 至少包含 `id/title/state/shot_count`，详情附 `shot_ids`，可附 `source/note/pinned`。提供方负责持久化、身份隔离与实际写入。完整请求字段就在六个工具函数中，空壳不创建虚假的集合。

文档服务的列表返回 `layers`，详情返回 `layer/documents/source`，空间查询返回 `hits`；请求及合并规则见 [semantic_layer_tools.py](../src/mcp_server/semantic_layer_tools.py) 和 [对应回归用例](../tests/upstream/test_semantic_merged_tools.py)。本地文件与已发布文档保留各自来源；没有远端时允许明确标记的本地部分结果。本地目录通过 `NEUROMAP_SEMANTIC_ROOT` 指定，无须 UE；无显式目录时读取项目或数据目录下的 `ConfigArt/NeuroMap/Semantics`。本地几何距离算法已经从服务端拆出。

### 文档图片与可选 Caption

图片使用单独的 `OPENGSDL_IMAGES_URL` / `OPENGSDL_IMAGES_API_KEY` HTTP 适配，当前不使用上面的 JSON factory。接入方实现 `/api/sem/images/<sha256>.<png|jpg|webp>`，返回实际图片字节。保留文档引用验证、同源/路径校验、禁止重定向、大小/格式/哈希校验。`get_semantic_image` 先查文档提供方，`get_local_semantic_image` 先查本地文档。

Caption 仅在显式设置 `SIDECAR_URL` 时启用，沿用 [sidecar_client.py](../src/mcp_server/sidecar_client.py) 的 health 与 multipart 请求合同。不附带模型权重或自动下载；未配置时不影响正常掩码截图。

## UE 和项目规则

`--project <目录>` 或 `NEUROMAP_PROJECT_DIR` 必须指向包含 `.uproject` 的目录，交换文件在该项目 `Saved/NeuroMap`。不开启原产品插件也可以使用独立 NeuroMap 插件。

- `OPENGSDL_DATA_DIR` / `--data-dir`：未连接 UE 时的本地缓存与日志目录，默认 `~/.opengsdl`。
- `NEUROMAP_SEMANTIC_ROOT`：独立的本地设计语义目录。
- `OPENGSDL_GRID_PROFILE=legacy_heightmap`：显式启用原世界的 252m、8×8 地块约定；默认不套用此规则。其他地图可修改 `nav_grid.py`，原生世界索引与航拍几何代码一起提供。
- `OPENGSDL_TERRAIN_SEMANTICS`：项目自备的地形语义 CSV；没有映射时保留层代码，不能把未知代码猜成“草地”。列结构见 `terrain_query.load_semantics()`。
- Atlas 构建数据需接入方提供；`NEUROMAP_WORLD` 显式选择世界。编码器和查询代码已开放，原产品的批量构建/管理服务与业务数据库未打包。

当前保留原 UE、资产路径和项目兼容逻辑，不宣称已有 Unity/Blender 适配器。其他软件可以遵循规范实现采集侧，复用纯 Python 数据处理和共享测试。
