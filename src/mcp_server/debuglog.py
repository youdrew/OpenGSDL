"""Debug-mode event log: every AI <-> NeuroMap exchange, one JSONL line each.

Consumed by the in-editor debug panel (console command `NeuroMap.Debug`),
which tails <exchange_dir>/debuglog/log.jsonl and renders a waterfall with
timestamps and PNG thumbnails. The MCP server is the single writer: it sees
BOTH conversation layers, so the panel shows

    tool_call / tool_result / tool_error   - the LLM-facing layer (what the
                                             model sent, what text it got back)
    wire_request / wire_response           - the file-bridge layer (raw JSON
                                             the UE plugin consumed/produced)

Gating ("debug mode"): events are dropped unless <exchange_dir>/debug_on
exists (the panel's Logging checkbox creates/deletes it) or NEUROMAP_DEBUG is
set to 1/on/true. Logging must never break a tool: every disk failure is
swallowed after one stderr note.

Rotation: when log.jsonl exceeds _ROTATE_BYTES it is renamed to a timestamped
archive (log-YYYYMMDD-HHMMSS.jsonl) rather than discarded - the panel's Stats
button builds the offline statistics page from every generation. Archives are
pruned oldest-first once they exceed _ARCHIVE_BUDGET_BYTES in total.

Line schema (all fields optional except ts/kind):
    {"ts": "2026-07-13T23:01:02.123", "seq": 5, "pid": 1234,
     "kind": "tool_call", "origin": "interactive", "tool": "capture_view",
     "summary": "capture_view(width=1280)",
     "text": "<full payload>", "artifacts": ["D:/.../V1.png"], "ms": 12.3}

origin is "interactive" for real use, "test" under pytest (or whatever
NEUROMAP_ORIGIN is set to); the stats report folds test traffic out of the
real error rate by default.
"""

from __future__ import annotations

import functools
import inspect
import json
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional

_MAX_TEXT = 65536          # chars kept per event payload
_MANIFEST_NAME = "tools.json"   # <exchange>/debuglog/tools.json (tool purposes)
_ROTATE_BYTES = 16 * 1024 * 1024
# 归档总配额。2026-07-29 从 256MB 提到 3GB：迁入了旧工程(SourceCodeProject/洞穴 demo)
# 的历史遥测，而下面按 mtime 最旧优先删，迁进来的老数据恰好是最旧的一批——256MB 下再
# 轮转几次就会被第一个删掉，等于白迁。3GB 够放下跨工程的完整历史。
_ARCHIVE_BUDGET_BYTES = 3 * 1024 * 1024 * 1024   # total cap across rotated archives
_PNG_RE = re.compile(r'"([^"\n]+?\.png)"')

_dir: Optional[Path] = None
_seq = 0
_pid = os.getpid()
_warned = False


def configure(exchange_dir: Path) -> None:
    """Point the log at <exchange_dir>/debuglog; called by FileBridge.__init__."""
    global _dir
    _dir = Path(exchange_dir)


def enabled() -> bool:
    env = os.environ.get("NEUROMAP_DEBUG", "").lower()
    if env in ("1", "on", "true", "yes"):
        return True
    if env in ("0", "off", "false", "no"):
        return False
    return _dir is not None and (_dir / "debug_on").exists()


def log_path() -> Optional[Path]:
    return (_dir / "debuglog" / "log.jsonl") if _dir else None


def status() -> Dict[str, Any]:
    p = log_path()
    return {
        "debug_log": "on" if enabled() else "off (create Saved/NeuroMap/debug_on "
                                            "or toggle it in the NeuroMap.Debug panel)",
        "debug_log_path": str(p) if p else "unconfigured",
    }


def tail(n: int = 10) -> List[Dict[str, Any]]:
    """The last n parsed events from the log (most recent last); [] if the log
    is empty / unconfigured. Used by the debug_log_sample tool so a caller can
    see the event stream without opening the editor panel."""
    p = log_path()
    if p is None or not p.exists():
        return []
    try:
        lines = p.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out: List[Dict[str, Any]] = []
    for line in lines[-max(1, int(n)):]:
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def _clip(text: str) -> str:
    if len(text) <= _MAX_TEXT:
        return text
    return text[:_MAX_TEXT] + f"\n...[debuglog truncated {len(text) - _MAX_TEXT} chars]"


def artifacts_in(text: str) -> List[str]:
    """PNG paths quoted inside a GSDL/text payload (image/annotated/mask)."""
    seen: List[str] = []
    for m in _PNG_RE.findall(text or ""):
        if m not in seen:
            seen.append(m)
    return seen


def _origin() -> str:
    """Where this process's calls come from: the automated test suite vs real
    interactive use. Stamped on every event so the offline stats report can
    keep the negative-test suite (which deliberately drives error paths) out of
    the real error rate. NEUROMAP_ORIGIN overrides; otherwise a running pytest
    is the tell - the live MCP server never imports it."""
    env = os.environ.get("NEUROMAP_ORIGIN", "").strip()
    if env:
        return env
    if "pytest" in sys.modules:
        return "test"
    return "interactive"


def log_event(kind: str, tool: str = "", summary: str = "", text: str = "",
              artifacts: Iterable[str] = (), **extra: Any) -> None:
    """Append one event; silently a no-op when debug mode is off."""
    global _seq, _warned
    if not enabled():
        return
    p = log_path()
    if p is None:
        return
    _seq += 1
    event: Dict[str, Any] = {
        "ts": datetime.now().isoformat(timespec="milliseconds"),
        "seq": _seq,
        "pid": _pid,
        "kind": kind,
        "origin": _origin(),
    }
    if tool:
        event["tool"] = tool
    if summary:
        event["summary"] = summary[:400]
    if text:
        event["text"] = _clip(text)
    arts = [a for a in artifacts if a]
    if arts:
        event["artifacts"] = arts[:8]
    event.update({k: v for k, v in extra.items() if v is not None})
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        if _seq % 50 == 1 and p.exists() and p.stat().st_size > _ROTATE_BYTES:
            _rotate(p)
        with p.open("a", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps(event, ensure_ascii=False) + "\n")
    except OSError as e:
        if not _warned:
            _warned = True
            print(f"[neuromap] debuglog disabled: {e}", file=sys.stderr)


def _rotate(p: Path) -> None:
    """Archive the full log as log-YYYYMMDD-HHMMSS.jsonl instead of dropping
    it: the offline stats report (debug panel's Stats button) aggregates EVERY
    debuglog/log*.jsonl generation, so history must survive rotation. Oldest
    archives are pruned once their total size exceeds _ARCHIVE_BUDGET_BYTES.
    (Pre-2026-07 builds rotated to a single log.1.jsonl; a leftover one is
    treated as just another archive by both the report and the pruning.)"""
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    dst = p.with_name(f"log-{stamp}.jsonl")
    if dst.exists():  # second rotation within one second: never overwrite
        dst = p.with_name(f"log-{stamp}-{_seq}.jsonl")
    os.replace(p, dst)
    archives = sorted(
        (f for f in p.parent.glob("log*.jsonl") if f.name != p.name),
        key=lambda f: f.stat().st_mtime)
    total = sum(f.stat().st_size for f in archives)
    while archives and total > _ARCHIVE_BUDGET_BYTES:
        oldest = archives.pop(0)
        total -= oldest.stat().st_size
        oldest.unlink()


# ------------------------------------------------------------- tool wrapping

def _digest(result: Any) -> str:
    """MCP tool return -> loggable text (str, or [str, Image, ...])."""
    if isinstance(result, str):
        return result
    if isinstance(result, (list, tuple)):
        parts = []
        for item in result:
            if isinstance(item, str):
                parts.append(item)
            else:
                path = getattr(item, "path", None)
                parts.append(f"<attached image: {path}>" if path else f"<{type(item).__name__}>")
        return "\n".join(parts)
    return repr(result)


def _wrap(name: str, fn: Callable[..., Any]) -> Callable[..., Any]:
    if inspect.iscoroutinefunction(fn):
        @functools.wraps(fn)
        async def async_wrapper(*args: Any, **kwargs: Any) -> Any:
            _log_call(name, kwargs)
            t0 = time.perf_counter()
            result = await fn(*args, **kwargs)
            _log_result(name, result, (time.perf_counter() - t0) * 1000.0)
            return result
        return async_wrapper

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        _log_call(name, kwargs)
        t0 = time.perf_counter()
        result = fn(*args, **kwargs)
        _log_result(name, result, (time.perf_counter() - t0) * 1000.0)
        return result
    return wrapper


def _log_call(name: str, kwargs: Dict[str, Any]) -> None:
    try:
        args_txt = json.dumps(kwargs, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        args_txt = repr(kwargs)
    log_event("tool_call", tool=name,
              summary=f"{name}({args_txt[:300]})", text=args_txt)


def _log_result(name: str, result: Any, ms: float) -> None:
    text = _digest(result)
    first = text.splitlines()[0] if text else ""
    kind = "tool_error" if text.startswith("ERROR") else "tool_result"
    log_event(kind, tool=name,
              summary=f"{first[:220]}  ({len(text)} chars, {ms:.0f} ms)",
              text=text, artifacts=artifacts_in(text), ms=round(ms, 1))


def wrap_tools(mcp: Any) -> int:
    """Wrap every registered FastMCP tool with call/result logging.

    Reaches into FastMCP internals (mcp._tool_manager._tools[..].fn, stable in
    mcp 1.28.x). If the package layout ever changes we log one note and leave
    the tools untouched - functionality over telemetry.
    """
    try:
        tools = mcp._tool_manager._tools
        items = list(tools.items())
    except AttributeError:
        log_event("note", summary="wrap_tools: fastmcp internals changed; "
                                  "tool-level logging unavailable (wire level still on)")
        return 0
    n = 0
    for name, tool in items:
        try:
            tool.fn = _wrap(name, tool.fn)
            n += 1
        except (AttributeError, TypeError, ValueError):
            continue
    return n


def write_tool_manifest(mcp: Any) -> int:
    """Write <exchange>/debuglog/tools.json = {tool: one-line purpose}, so the
    offline stats report can show a ? tooltip per interface whose text is
    sourced from the LIVE tool docstrings. Rewritten on every server start, so a
    docstring edit flows to the report on the next MCP restart + regenerate - the
    two stay in sync with no hand-maintained copy. Independent of debug mode
    (the manifest is metadata, not an event); disk failure is swallowed.

    Purpose = the docstring's first paragraph, whitespace-collapsed (same slice
    tool_info shows), so tooltips read as a sentence, not the full gotcha text."""
    if _dir is None:
        return 0
    try:
        items = list(mcp._tool_manager._tools.items())
    except AttributeError:
        return 0  # fastmcp internals moved - skip quietly, same as wrap_tools
    descs: Dict[str, str] = {}
    for name, tool in items:
        fn = getattr(tool, "fn", None)
        doc = (inspect.getdoc(fn) if fn else "") or getattr(tool, "description", "") or ""
        first = " ".join(doc.split("\n\n")[0].split()) if doc.strip() else ""
        if first:
            descs[name] = first[:400]
    p = _dir / "debuglog" / _MANIFEST_NAME
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(descs, ensure_ascii=False), encoding="utf-8")
    except OSError as e:
        print(f"[neuromap] tool manifest skipped: {e}", file=sys.stderr)
        return 0
    return len(descs)
