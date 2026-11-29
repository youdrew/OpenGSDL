# UE 截图与掩码实测

2026-11-29，在 Windows、UE 5.6.1、NVIDIA GeForce RTX 4080 SUPER、D3D11 上通过完整链路：

`已安装的 MCP → 文件桥 → UE 编辑器视口 → GPU 截图 / HitProxy → 无损 PNG → MCP 图像返回 → query_view`

编辑器使用 `-RenderOffscreen`，真实硬件渲染；本次图像测试未使用 NullRHI。测试建立独立临时项目，只启用 OpenGSDL 的 NeuroMap 插件和 UE PythonScriptPlugin，不需要原产品项目、资产或私有服务。场景由地板、方块、球、圆柱、被遮挡的圆锥和一盏方向光组成，几何体来自引擎 BasicShapes。

## 通过的检查

- 连续生成 7 组 1024×768 截图与掩码：正面、布局标注、目标聚焦、lit、首次 wireframe、恢复 lit、侧面。
- 检查文件签名和解码结果，截图及 ID 掩码均为真正的 PNG；逐对象核对掩码 RGB 像素数量与 UE 返回的 `px` 完全相等。
- 从掩码中选取球体像素，`query_view` 正确解析球体；桥接响应文件未变化，确认使用已保存掩码，没有回退到实时射线。
- 全屏区域查询统计 786,432 个像素，MCP 返回掩码预览、布局标注和目标聚焦图。
- 正面圆锥完全被方块遮挡，掩码中没有圆锥；侧面圆锥出现 6,254 个像素。
- unlit 与 lit 的每通道平均绝对差约 20.2，wireframe 与 lit 约 62–64；首次 wireframe 请求正常出图，没有预热请求或延时重试。
- wireframe 后重新拍摄 lit，前后每通道平均绝对差低于 0.063（0–255 范围），确认视图模式恢复。

| 对象 | 正面掩码像素 | 侧面掩码像素 |
| --- | ---: | ---: |
| 地板 | 316,697 | 343,437 |
| 方块 | 40,300 | 29,594 |
| 球体 | 8,506 | 23,087 |
| 圆柱 | 8,945 | 886 |
| 圆锥 | 0 | 6,254 |

原始生成图与精简机器可读结果保存在 [evidence/gpu](evidence/gpu/)。线框图展示透过表面的拓扑；ID 掩码仍是正常表面遮挡下的 HitProxy 归属，不代表线框图中每一条可见边。

![正面布局标注](evidence/gpu/front-layout.png)

![正面无损 ID 掩码](evidence/gpu/front-mask.png)

![首次线框截图](evidence/gpu/wireframe.png)

## 实测发现并修复的问题

1. UE5 兼容函数使用缩略图压缩，实际输出 JPEG，却命名为 `.png`。掩码身份色因有损压缩而改变。现已明确使用 PNG 编码，并增加原生 PNG 签名及逐字节颜色往返测试。
2. 仅修改 show flags 未同步编辑器的 view mode，导致 unlit 仍按 lit 渲染。现同步设置并恢复透视、正交视图模式及原 show flags。
3. 首次线框截图可能使用尚未就绪的诊断材质，输出黑图。UE5 线框捕获现等待该材质着色器完成，再读取画面。

以上修复包含于 v0.1.0-dev.4；dev.3 的 UE 采集端应升级。协议版本与全部 52 个工具的 Schema 不变。

## 复现

先按 README 安装 Python 环境，并运行独立 UE 构建及原生测试：

```powershell
powershell -ExecutionPolicy Bypass -File scripts/verify-unreal.ps1 -EngineRoot '<UE_5.6 安装目录>'
```

然后把构建日志中 `artifacts/ue-…/package` 的实际路径传入：

```powershell
powershell -ExecutionPolicy Bypass -File scripts/verify-unreal-render.ps1 `
  -EngineRoot '<UE_5.6 安装目录>' `
  -PluginPackage '<本次构建的 package 目录>'
```

脚本会创建独立项目、启动硬件渲染编辑器、构造场景、调用已安装 MCP，并在结束后退出该编辑器。完整报告、原始协议响应和图像保留在本次 `artifacts/gpu-…/results`，编辑器日志在同级目录。`examples/unreal-smoke/build_scene.py` 只允许在专用测试项目执行。可用 `-Rhi d3d12` 另行测试 D3D12，但本记录仅证明 D3D11。

覆盖边界：这是可复现的基础不透明静态网格场景。尚未实测生产大地图、Landscape 分层、植被实例、透明/Masked 材质、Nanite、其他 RHI 或其他 UE 版本；也未实际执行全部 52 个接口及私有服务联调。
