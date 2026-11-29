"""The scripted query layer's MCP face (architecture RFC Phase 1a).

One tool, `query(script)`: run a small read-only Python script over the cached
snapshots (the sandbox lives in query_sandbox.py). New query flavours belong
here as scripts - the named cache tools stay as convenient presets/examples,
and the atomic tool surface freezes at the op contract boundary
(probe_contract.md "Op 契约总表").
"""

from __future__ import annotations

from typing import Optional

from mcp_server import query_sandbox


def register(mcp, server) -> None:
    """server: the mcp_server.server module (owns the region cache _store)."""

    @mcp.tool()
    def query(script: str, region: Optional[str] = None,
              timeout_s: float = 5.0) -> str:
        """neuromap: run a small READ-ONLY Python script over the cached region
        snapshots and vision caches; the LAST expression is the result. Use it
        for query flavours no named tool covers (custom filters, cross-region
        set ops, ad-hoc rollups) - the named cache tools are presets of this.
        Scope: regions (entry.snapshot/.org/.relset), region (default id),
        views/skylines, gsdl (callables/encoder/viewblocks/...), helpers
        (every tool's pure cook), block()/shell() for GSDL output. Sandboxed:
        no import/file/network, cache is read-only, loops capped by timeout_s.
        Call query("help") for the full scope doc + examples."""
        return query_sandbox.run_script(server, script, region, timeout_s)
