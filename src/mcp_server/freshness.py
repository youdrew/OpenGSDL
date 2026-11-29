"""Python-freshness tripwire for the neuromap MCP process.

An MCP stdio server imports the cook layer ONCE at spawn; edits landing on
disk afterwards never reach the live process. On 2026-07-15 that silently
stalled the A/B improvement loop for 16 rounds: fixes were committed, tests
were green, and the tester kept exercising the old code with no first-class
signal telling anyone.

This module stamps the newest cook-layer ``.py`` mtime at import (= process
spawn, because server.py imports it eagerly). ``freshness_line()`` compares
the stamp against the disk NOW, so nm_status can print a one-line verdict:
``python: fresh`` or ``python: STALE - ... restart the neuromap MCP``. Any
consumer - weak tester included - sees staleness on its very first health
check instead of round 16.
"""

from __future__ import annotations

import time
from pathlib import Path

_PKG_DIR = Path(__file__).resolve().parent            # mcp_server/
_GSDL_DIR = _PKG_DIR.parent / "gsdl"                  # sibling cook package

# filesystem timestamp jitter guard (seconds)
_SLACK_S = 1.0


def python_tree_mtime() -> float:
    """Newest ``.py`` mtime across the cook layer (mcp_server/ + gsdl/).

    Flat globs on purpose: tests/ and __pycache__/ are not loaded by the
    server and must not trip the wire.
    """
    newest = 0.0
    for pkg in (_PKG_DIR, _GSDL_DIR):
        if not pkg.is_dir():
            continue
        for f in pkg.glob("*.py"):
            try:
                newest = max(newest, f.stat().st_mtime)
            except OSError:
                continue  # file vanished mid-scan (git checkout); skip
    return newest


LOADED_AT = time.time()
MTIME_AT_LOAD = python_tree_mtime()


def freshness_line(mtime_at_load: float | None = None) -> str:
    """One status line: fresh, or STALE with the restart hint.

    ``mtime_at_load`` is injectable for tests; production callers omit it
    and get the import-time stamp.
    """
    base = MTIME_AT_LOAD if mtime_at_load is None else mtime_at_load
    if python_tree_mtime() > base + _SLACK_S:
        return (
            "python: STALE - .py files changed on disk after this MCP process "
            "loaded them; restart the neuromap MCP server (a live process "
            "never reloads cook code)"
        )
    loaded = time.strftime("%H:%M:%S", time.localtime(LOADED_AT))
    return f"python: fresh (loaded {loaded})"
