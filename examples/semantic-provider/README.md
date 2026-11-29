# 语义提供方最小示例

这是 OpenGSDL 开源适配方案的可运行示例，包含：

- provider.py：SemanticProvider 方法约定、YourSemanticProvider 未配置模板、本地 FileMetadataProvider。
- assets.json / assets.schema.json：自制资产标签与 JSON Schema。
- demo.py：为模拟掩码观测补充语义。
- test_provider.py：无后端、未标注、同名资产与观测保护的行为测试。

运行需要 Python 3.10+，示例与单元测试仅用标准库。在仓库根目录执行：

```powershell
python -X utf8 examples/semantic-provider/demo.py --query 宝箱
python -X utf8 examples/semantic-provider/demo.py --provider unconfigured
python -X utf8 -m unittest discover -s examples/semantic-provider -v
```

文件后端按作者填写的类别、标签、名称与描述做字面子串检索，返回来源 authored_metadata。它不具备向量或视觉理解能力，也不推断可交互性等游戏逻辑。

开发者可以实现 describe(asset_path) 和 search(query, limit, categories)，替换为自己的元数据、模型或服务。必须用已解析的资产身份关联，缺语义返回未标注，缺整个后端明确报不可用。示例资产路径与像素观测均为自制；没有启动 UE 或读取真实场景。

assets.schema.json 验证的是这个例子的标签文件。demo.py 输出是内部适配演示，不替代 MCP 响应格式。独立运行时新增的 opengsdl.example_provider 已把同一标签文件接入真实 MCP；启动命令见 [后端接入说明](../../docs/ADAPTERS.md)。进一步映射与其他后端见 [语义提供方说明](../../docs/SEMANTIC-PROVIDERS.md)。
