# 共享测试

共享测试是一套随协议提供的样例与检查程序。不同软件的开发者可以用同一组数据检查自己是否实现了相同规则。

当前测试以 NeuroMap 的已有行为为基准，包含 20 个探针数据用例，以及 MCP 参数、独立版本和现行 Python 内核的检查。

## 运行协议样例

在仓库根目录按主 README 配置 Python 环境后运行以下命令。

```powershell
.venv\Scripts\python.exe -m unittest discover -s conformance -v
.venv\Scripts\python.exe conformance/validate.py conformance/fixtures/office.exchange.json
```

未指定 NeuroMap 源码路径时，现行内核检查会明确显示 skipped。Schema 和探针用例仍然执行。

office.exchange.json 使用自制桌椅与显示器数据，采用当前 probe 的字段和七值实例行格式。可以把另一个实现的请求响应放入同样的 request/response 外壳，再交给 validate.py 检查。失败退出码为 1，通过为 0。

## 对照现有 NeuroMap 内核

将环境变量设置为本仓库 src 目录即可验证已提取内核，也可以指向另一个包含 gsdl 包的 NeuroMap Python 目录。

```powershell
$env:NEUROMAP_PYTHON = (Resolve-Path src).Path
.venv\Scripts\python.exe -m unittest discover -s conformance -v
```

此时测试直接使用现有 model、encoder、parser、clustering、precision 和 callables，验证 LoD、文本头、罗盘转换、精度传播、聚合计数及展开结果可重复性。它们运行纯 Python 管线，编辑器实时采集另需集成验证。

## 用例格式

cases.json 中每项从 office.exchange.json 的深拷贝开始，按顺序应用 changes。path 是对象键和数组下标组成的数组，set 写入 value，remove 删除指定值。expected_errors 是预期错误码集合，空数组表示有效。

这些用例记录了几个现有约定。采样前的数量由组 n 和 total_instances 保留；每组至少保留一个代表；实际返回数量可能超过 max_instances；空结果仅说明本次已加载内容的采集结果。

校验器检查字段、计数、采样标记和请求关联。原始坐标的边界采集和真实覆盖范围仍需由适配器测试验证，因为探针返回值已经舍入。

## 更新工具参数定义

参数目录从现有函数签名导出。导出环境需要 spec/BASELINE.json 记录的 MCP SDK 版本，目前为 1.27.0。

```powershell
.venv\Scripts\python.exe -m pip install mcp==1.27.0
.venv\Scripts\python.exe scripts/export_neuromap_baseline.py $env:NEUROMAP_PYTHON --check
```

导出脚本从 server.py 沿 register 调用链收集全部工具，再重建函数签名交给 FastMCP 生成 Schema；它不启动真实服务器或调用工具业务。当前目录包含 52 个接口，保留声明的 MCP annotations。--check 同时比较完整注册目录、Schema 和生成的 Markdown，接口增删或签名变化会导致检查失败。

显式更新基准时使用实际整理日期：

```powershell
.venv\Scripts\python.exe scripts/export_neuromap_baseline.py $env:NEUROMAP_PYTHON --captured-on YYYY-MM-DD
.venv\Scripts\python.exe -m unittest discover -s scripts -p "test_*.py" -v
```

更新会重写 schemas/mcp-tools.json、spec/MCP-TOOLS.md 和 spec/BASELINE.json。导出器回归测试检查嵌套注册、未注册文件的排除、跨文件默认值、装饰器元数据，以及无法静态判断的注册方式。接口目录完整不代表全部接口已经通过运行时集成测试。
