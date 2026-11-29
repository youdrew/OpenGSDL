"""Local VLM sidecar HTTP client - capture_view 的画面描述来源.

sidecar 是独立进程（可选，必须显式配置 SIDECAR_URL），跑本地 Qwen2-VL 生成中文
caption，让无视觉能力的 LLM 也能"看懂"截图。这个模块是最薄的 HTTP 客户端：
health 探测 + caption 请求。stdlib urllib only - venv 不增依赖，sidecar 进程也
保持隔离（我们只说它的 HTTP，从不 import 它的代码 / 不沾 torch）。

失败语义（关键）：所有失败都返回 None（不抛），让 capture_view 优雅降级 -
caption 字段缺失（不是空串），老 GSDL 契约零变化。sidecar 是增强项，不是依赖：
没启动 / GPU OOM / 超时 / HTTP 错误 -> 一律 None -> view 块照常返回，只是没 caption。

模型选型（见 research/vision-sidecar/BENCHMARK.md）：
  默认 Qwen2-VL-2B   (4.42GB / 4-8s, UE 在线余量足)
  高质 Qwen2.5-VL-7B-int4 (5.95GB / 13-17s, 幻觉少但峰值 6.65GB 离 8GB 近)
sidecar 启动时 --model 选；这里不关心是哪个，只读返回的 model 字段记进 caption。

Config (env):
  SIDECAR_URL        base URL; disabled when unset
  SIDECAR_TIMEOUT_S  per-request timeout, default 30 (VLM 推理 4-17s 视模型)

Test seam: tests monkeypatch `_post_multipart` / `_available`.
"""

from __future__ import annotations

import io
import json
import logging
import os
import urllib.error
import urllib.request
import uuid
from typing import Any, Dict, List, Optional

log = logging.getLogger("sidecar_client")

DEFAULT_URL = ""
HEALTH_TIMEOUT_S = 1.5
CAPTION_TIMEOUT_S = float(os.environ.get("SIDECAR_TIMEOUT_S", "30"))
# actors 清单取前 N（按占比）- spike 实测 8 是延迟/信息平衡点（A-only 4.6s 且幻觉压制）
TOP_N = 8

# actors 语义过滤 - 纯环境/地形层对"画面有什么物体"无信息，反而带偏模型
# （见 sceneeye-sky-sphere-fake-underground：天空球系统性占每图 20-30% 像素）
_ENV_PREFIXES = ("BP_Sky_Sphere", "BP_Wind", "BP_PostProcess", "ExponentialHeightFog",
                 "AtmosphericFog", "SkyLight", "DirectionalLight", "BP_Sun", "BP_Cloud")
_ENV_KEYWORDS = ("terrain::", "Water_", "BP_Sky", "fog", "Light", "Wind", "PP_", "Volume")


def _base_url() -> str:
    return (os.environ.get("SIDECAR_URL") or DEFAULT_URL).rstrip("/")


def _available(timeout: float = HEALTH_TIMEOUT_S) -> bool:
    """探测 sidecar 是否就绪。任何异常都返回 False（不抛，不记 warning - 太吵）。"""
    if not _base_url():
        return False
    try:
        req = urllib.request.Request(_base_url() + "/health", method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status == 200
    except Exception:
        return False


def filter_actors(seen: Any, far: Any, top_n: int = TOP_N) -> List[Dict[str, Any]]:
    """从 seen+far 提取 actor 清单（name + 占比），过滤天空/地形/光照环境层，
    按占比降序取 top_n。seen/far 元素需有 .name 和 .cov 属性（vb.SeenSubject）。

    A-only 的核心：把画面里实际有什么物体告诉模型，抑制 VLM 凭空编造
    （spike 实测：Qwen2-VL-2B 把 7_5 的黑结构误判成"长椅"，喂 actors 后消失）。
    但必须先剔环境层 - 天空球/terrain weight 占比再大也不是"物体"。
    """
    out: List[Dict[str, Any]] = []
    for v in list(seen or []) + list(far or []):
        name = getattr(v, "name", "") or ""
        cov = getattr(v, "cov", 0.0) or 0.0
        if any(name.startswith(p) for p in _ENV_PREFIXES):
            continue
        if any(k in name for k in _ENV_KEYWORDS):
            continue
        out.append({"asset": name, "frac": float(cov)})
    out.sort(key=lambda a: -a["frac"])
    return out[:top_n]


def _post_multipart(url: str, fields: Dict[str, str],
                    file_path: str, timeout: float) -> Dict[str, Any]:
    """POST multipart/form-data: 一个图片文件 + 若干 form 字段 -> JSON dict。

    stdlib urllib 手写 boundary（不引入 requests，对齐 nb_client 的 0 依赖原则）。
    """
    with open(file_path, "rb") as f:
        file_bytes = f.read()
    boundary = "----SidecarBoundary" + uuid.uuid4().hex
    body = io.BytesIO()
    for k, v in fields.items():
        if v is None:
            continue
        body.write(f"--{boundary}\r\n".encode("utf-8"))
        body.write(f'Content-Disposition: form-data; name="{k}"\r\n\r\n'.encode("utf-8"))
        body.write(f"{v}\r\n".encode("utf-8"))
    fname = os.path.basename(file_path)
    body.write(f"--{boundary}\r\n".encode("utf-8"))
    body.write(f'Content-Disposition: form-data; name="file"; filename="{fname}"\r\n'
               .encode("utf-8"))
    body.write(b"Content-Type: image/png\r\n\r\n")
    body.write(file_bytes)
    body.write(f"\r\n--{boundary}--\r\n".encode("utf-8"))
    req = urllib.request.Request(url, data=body.getvalue(), method="POST")
    req.add_header("Content-Type", f"multipart/form-data; boundary={boundary}")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def call_sidecar(image_path: str,
                 actors: Optional[List[Dict[str, Any]]] = None,
                 top_n: int = TOP_N,
                 timeout_s: float = CAPTION_TIMEOUT_S) -> Optional[Dict[str, Any]]:
    """请求 sidecar 给图片生成 caption。

    返回 {"caption", "model", "latency_ms"} 或 None。
    actors 非空 -> A-only（/caption_with_context，喂 actors 清单抑制幻觉）；
    actors 为空 -> 裸图（/caption）。

    任何失败（图片不存在 / sidecar 未启动 / 超时 / HTTP 错误 / 解码失败）都返回 None -
    绝不让 capture_view 因 sidecar 而抛错或延迟异常（I3 验收：三种失败全降级）。
    """
    if not image_path or not os.path.exists(image_path):
        return None
    if not _available():
        return None
    actors = actors or []
    try:
        if actors:
            url = _base_url() + "/caption_with_context"
            fields = {"actors_json": json.dumps(actors[:top_n * 2], ensure_ascii=False),
                      "top_n": str(top_n)}
        else:
            url = _base_url() + "/caption"
            fields = {}
        data = _post_multipart(url, fields, image_path, timeout_s)
        cap = str(data.get("caption", "")).strip()
        if not cap:
            return None
        return {
            "caption": cap,
            "model": str(data.get("model", "unknown")),
            "latency_ms": data.get("latency_ms"),
        }
    except urllib.error.URLError as e:
        log.warning("sidecar: 连接失败 (%s) - caption 字段将缺失，capture_view 照常返回", e)
    except TimeoutError:
        log.warning("sidecar: 推理超时 (%.0fs) - caption 字段将缺失", timeout_s)
    except Exception as e:  # noqa: BLE001 - sidecar 是增强项，吞掉一切保主流程
        log.warning("sidecar: 请求异常 (%s) - caption 字段将缺失", e)
    return None
