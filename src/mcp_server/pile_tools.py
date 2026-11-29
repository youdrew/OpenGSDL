"""Shots collection tools, backed by an explicitly supplied provider."""
import urllib.parse
from typing import Any, Dict, List, Optional
from opengsdl import providers

def _call(method, path, body=None):
    return providers.request('shots', method, path, body=body)

def _resolve_world(world: str) -> str:
    """world 必填（服务端按世界分库）。空参时：服务器只有一个世界就用它，
    否则报错并列出可选世界。"""
    world = (world or "").strip()
    if world:
        return world
    resp = _call("GET", "/api/worlds")
    worlds = resp.get("worlds") or []
    names = [w.get("world") if isinstance(w, dict) else str(w) for w in worlds]
    if len(names) == 1:
        return names[0]
    raise RuntimeError(
        "world required - available on this server: {}".format(
            ", ".join(names) or "(none)"))


def _fmt_summary(p: Dict[str, Any]) -> str:
    flag = "★" if p.get("pinned") else " "
    return "{} {} [{}] shots={} id={} :: {} {}".format(
        flag, p.get("state", "?"), p.get("source", "?"),
        p.get("shot_count", 0), p.get("id", "?"),
        p.get("title", ""), ("- " + p["note"]) if p.get("note") else "")


# ---------------------------------------------------------------- tools


def register(mcp, _server) -> None:
    """Register the shot pile tools onto the shared FastMCP instance."""

    @mcp.tool()
    def shot_pile_list(include_drafts: bool = False, world: str = "") -> str:
        """List YOUR shot piles on the shots server (curated shot sets).

        Committed piles are the ones the user can see in their 搜索记录 panel;
        drafts are your scratch space (pass include_drafts=True to see them).
        world: the atlas world (e.g. "WLarge_N"); omit when the server hosts
        exactly one."""
        try:
            w = _resolve_world(world)
            path = "/api/shots/piles?world=" + urllib.parse.quote(w)
            if include_drafts:
                path += "&drafts=1"
            resp = _call("GET", path)
            piles = resp.get("piles") or []
            if not piles:
                return ("no piles (world={}{})".format(
                    w, ", drafts included" if include_drafts else ""))
            lines = ["world={}  piles={}".format(w, len(piles))]
            lines += [_fmt_summary(p) for p in piles]
            return "\n".join(lines)
        except RuntimeError as e:
            return "ERROR: {}".format(e)

    @mcp.tool()
    def shot_pile_get(pile_id: str, world: str = "") -> str:
        """Fetch one pile WITH its full shot_ids list (the list tool only
        returns counts)."""
        try:
            w = _resolve_world(world)
            resp = _call("GET", "/api/shots/piles/one?world={}&id={}".format(
                urllib.parse.quote(w), urllib.parse.quote(pile_id)))
            p = resp["pile"]
            lines = [_fmt_summary(p), "shot_ids:"]
            lines += ["  " + s for s in p.get("shot_ids", [])]
            return "\n".join(lines)
        except RuntimeError as e:
            return "ERROR: {}".format(e)

    @mcp.tool()
    def shot_pile_add(title: str, shot_ids: List[str], note: str = "",
                      pile_id: str = "", present: bool = False,
                      world: str = "") -> str:
        """Create a draft pile of shots, or APPEND to one (pass pile_id).

        title: short user-facing name (single line, e.g. 「北宋码头机位」).
        shot_ids: ["<block>::<name>", ...] - copy them from
        atlas_build_search results, never retype. note: why this set hangs
        together (shown to the user). present=True commits immediately (user
        sees it at once); the default False keeps a hidden draft you present
        once, at the end, with shot_pile_present."""
        try:
            w = _resolve_world(world)
            if pile_id:
                resp = _call("PATCH",
                             "/api/shots/piles?world={}&id={}".format(
                                 urllib.parse.quote(w),
                                 urllib.parse.quote(pile_id)),
                             {"append_shot_ids": list(shot_ids)})
                p = resp["pile"]
                return "appended: {} (shots now {}, state={})".format(
                    p["id"], p["shot_count"], p["state"])
            body = {"title": title, "note": note, "shot_ids": list(shot_ids),
                    "source": "ai",
                    "state": "committed" if present else "draft"}
            resp = _call("POST", "/api/shots/piles?world=" +
                         urllib.parse.quote(w), body)
            p = resp["pile"]
            hint = "visible to the user NOW" if present else \
                "DRAFT - call shot_pile_present when the set is complete"
            return "created pile id={} shots={} ({})".format(
                p["id"], p["shot_count"], hint)
        except RuntimeError as e:
            return "ERROR: {}".format(e)

    @mcp.tool()
    def shot_pile_present(pile_id: str, world: str = "") -> str:
        """Present a draft pile: flips it to committed so it appears in the
        user's 搜索记录 panel. Present ONCE when the set is final."""
        try:
            w = _resolve_world(world)
            resp = _call("PATCH", "/api/shots/piles?world={}&id={}".format(
                urllib.parse.quote(w), urllib.parse.quote(pile_id)),
                {"state": "committed"})
            p = resp["pile"]
            return "presented: {} 「{}」 shots={}".format(
                p["id"], p["title"], p["shot_count"])
        except RuntimeError as e:
            return "ERROR: {}".format(e)

    @mcp.tool()
    def shot_pile_update(pile_id: str, title: str = "", note: str = "",
                         pinned: Optional[bool] = None,
                         world: str = "") -> str:
        """Rename / re-note / pin a pile (only the fields you pass change).
        Pinned piles survive the retention cap - pin the ones the user
        flagged as keepers."""
        try:
            w = _resolve_world(world)
            patch: Dict[str, Any] = {}
            if title:
                patch["title"] = title
            if note:
                patch["note"] = note
            if pinned is not None:
                patch["pinned"] = bool(pinned)
            if not patch:
                return "ERROR: nothing to update (pass title, note or pinned)"
            resp = _call("PATCH", "/api/shots/piles?world={}&id={}".format(
                urllib.parse.quote(w), urllib.parse.quote(pile_id)), patch)
            return "updated: {}".format(_fmt_summary(resp["pile"]))
        except RuntimeError as e:
            return "ERROR: {}".format(e)

    @mcp.tool()
    def shot_pile_clear(pile_id: str, world: str = "") -> str:
        """Delete one of your piles (e.g. a botched draft you want to redo).
        There is no undo."""
        try:
            w = _resolve_world(world)
            _call("DELETE", "/api/shots/piles?world={}&id={}".format(
                urllib.parse.quote(w), urllib.parse.quote(pile_id)))
            return "deleted: {}".format(pile_id)
        except RuntimeError as e:
            return "ERROR: {}".format(e)
