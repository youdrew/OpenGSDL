"""Registration boundary for editor actor selection."""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from mcp_server.bridge import BridgeError
from mcp_server.nav_cooking import cook_select_text
from mcp_server.nav_hints import actor_meta_hint

FIND_TIMEOUT_S = 60.0


def register(mcp, server, _next_id, _last_target) -> None:
    @mcp.tool()
    def select_actors(names: List[str], append: bool = False,
                      at: Optional[List[float]] = None,
                      limit: int = 1) -> str:
        """Select actor(s) in the UE editor - World Outliner highlight + the
        native selection outline in the viewport (so the NEXT capture_view
        shows exactly which thing you mean: 3D->2D pointing). Each name may
        be an exact actor name (BP_TreasureChest_B_C_1), an exact outliner
        label, or an asset short name / wildcard (nearest instance wins;
        pass at=[x,y,z] from a find_by_class hit to pin WHICH instance, and
        limit>1 to select several instances of the same asset). names=[]
        clears the selection. Selection only - the camera does not move
        (focus_on_asset does both). NOT for library lookups (that's
        NeuroBrowser) and NOT a search tool (find_by_class / search_subjects
        first, then select what they returned)."""
        try:
            sid = _next_id("select", "S")
            q: Dict[str, Any] = {"op": "select",
                                 "names": [str(n) for n in (names or [])],
                                 "append": bool(append),
                                 "limit": max(1, int(limit)), "apply": True}
            if at and len(at) >= 3:
                q["at"] = [float(at[0]), float(at[1]), float(at[2])]
            data = server._bridge.request(q, sid, timeout=FIND_TIMEOUT_S)
            if data.get("status") != "ok":
                return f"ERROR: {data.get('error', 'select failed')}"
            # keep the manual-fly_to occlusion warning aimed at what the
            # caller just pointed at (cleared with the selection)
            actors = data.get("actors") or []
            if not (names or []):
                _last_target.clear()
            elif actors:
                rec = actors[0]
                aim0 = rec.get("bound_center") or rec.get("at")
                if aim0:
                    _last_target.clear()
                    _last_target.update({
                        "label": rec.get("label") or rec.get("actor"),
                        "actor": rec.get("actor"),
                        "aim": [float(v) for v in aim0],
                        "bound": [float(v) for v in rec["bound"]]
                        if rec.get("bound") else None})
            return cook_select_text(
                sid, data, f"select_actors({names!r}) -> {sid}",
                ameta_note=_select_ameta_note(data))
        except (BridgeError, ValueError) as e:
            return f"ERROR: {e}"

    def _select_ameta_note(data: Dict[str, Any]) -> List[str]:
        """R12-04 改动 B：挑第一条**带 `asset` 短名**的选中记录 —— actor_meta globs
        的是资产名，不是 actor 名。实测 get_selection 的第一条常常只有 actor
        （`building_citywall142`，bound 全 0 的空壳），拿它拼出来的调用会落空；
        递一个抄了会 0 命中的名字，比不递更糟。整批都没有 asset 就干脆不出。"""
        for rec in data.get("actors") or []:
            if rec.get("asset"):
                return actor_meta_hint(rec["asset"], "select")
        return []

    @mcp.tool()
    def get_selection() -> str:
        """What does the USER have selected in the editor right now? Reads the
        current selection back (actor name, label, asset, asset_path, world
        position, per-instance bound) - the user's pointing finger. Call this
        when they say "this one" / "把这个换掉" / "what's this" without a name.
        Read-only, no editor state change. Empty selection is an answer too
        (ask them to click the thing they mean)."""
        try:
            sid = _next_id("select", "S")
            data = server._bridge.request({"op": "select"}, sid,
                                          timeout=FIND_TIMEOUT_S)
            if data.get("status") != "ok":
                return f"ERROR: {data.get('error', 'get_selection failed')}"
            return cook_select_text(sid, data, f"get_selection() -> {sid}",
                                    ameta_note=_select_ameta_note(data))
        except (BridgeError, ValueError) as e:
            return f"ERROR: {e}"
