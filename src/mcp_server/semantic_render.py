"""Pure rendering policy for semantic scene and library results."""

from __future__ import annotations

from collections import Counter, OrderedDict
from typing import Any, Dict, List, Optional

from gsdl import viewblocks as vb
from gsdl.encoder import _Block, fdict, fnum
from mcp_server import nav_grid, nav_hints
from mcp_server.semantic_weak_matches import (
    weak_match_lines,
)


def _clean_path(asset_path: str) -> str:
    if "." in asset_path:
        head, _, tail = asset_path.rpartition(".")
        if head.rsplit("/", 1)[-1] == tail:
            return head
    return asset_path


def short_from_path(asset_path: str) -> str:
    return _clean_path(str(asset_path)).rsplit("/", 1)[-1]


def _fvec_m(xyz: List[float]) -> str:
    return "[" + ", ".join(fnum(v) for v in xyz) + "]m"


def _tile_tag(at: Any) -> str:
    try:
        return nav_grid.tile_tag(at)
    except (AttributeError, TypeError, ValueError):
        return ""


def _grid_note(tagged: int) -> List[str]:
    try:
        return nav_grid.grid_note(tagged=tagged)
    except (AttributeError, TypeError, ValueError):
        return []


def _anom_note(query: Any) -> List[str]:
    try:
        nav_hints.note_anomaly_intent(query)
        return nav_hints.anomaly_hint("semantic")
    except (AttributeError, TypeError, ValueError):
        return []


def cook_assets_summary(aid: str, region_id: str, groups: List[Any],
                        top_k: int, origin: str) -> str:
    """Rank a region's unique assets by instance count and emit a NeuroBrowser-
    ready inventory block. `groups` = snapshot.groups (one per asset, n_total =
    true count)."""
    # Dedup by asset path (groups are per-asset already; sum defends against a
    # rare same-asset-two-classes split).
    by_asset: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
    for g in groups:
        rec = by_asset.get(g.asset)
        if rec is None:
            by_asset[g.asset] = {"short": g.short, "cls": g.cls,
                                 "path": _clean_path(g.asset), "count": int(g.n_total)}
        else:
            rec["count"] += int(g.n_total)
    assets = sorted(by_asset.values(), key=lambda a: -a["count"])
    total = sum(a["count"] for a in assets)
    k = max(1, int(top_k))
    shown = assets[:k]

    # composition by class (distinct assets + instances per class)
    cls_assets: "Counter[str]" = Counter()
    cls_inst: "Counter[str]" = Counter()
    for a in assets:
        cls_assets[a["cls"]] += 1
        cls_inst[a["cls"]] += a["count"]

    b = _Block(None)
    b.add(aid, "inventory", fdict({"unique_assets": str(len(assets)),
          "total_instances": str(total), "shown": str(len(shown))}))
    body = b.render()

    cb = _Block("composition by class")
    for cls, inst in sorted(cls_inst.items(), key=lambda kv: -kv[1]):
        cb.add(aid, "contains", f"{cls} " + fdict({"assets": str(cls_assets[cls]),
                                                   "instances": str(inst)}))
    body.append("")
    body.extend(cb.render())

    ab = _Block("top assets by count (NeuroBrowser lookup keys)")
    for a in shown:
        ab.add(a["short"], "count", f"{a['count']} " + fdict({"class": a["cls"],
                                                              "path": a["path"]}))
    body.append("")
    body.extend(ab.render())

    if not assets:
        body.append("  # region has no assets - describe a populated region first")
    else:
        names = ", ".join(a["short"] for a in shown)
        body.append("  # NeuroBrowser handoff: look up category + scene_tags for each name "
                    "below (search_desc / asset_description),")
        body.append("  # then synthesize a 1-2 sentence scene summary (neuromap stays "
                    "ground-truth geometry; the semantic model lives at the NB/LLM layer)")
        body.append(f"  # names: {names}")
        body.append("  # or let neuromap do the join for you: semantic_search(\"...\") "
                    "searches the whole LOADED scene by meaning")
    return vb.view_shell(aid, origin, body, region_id=region_id,
                         source="region_assets_summary", kind="assets")


# --------------------------------------------------- scene inventory (v2.5)

def cook_semantic_text(sid: str, query: str, matches: List[Dict[str, Any]],
                       library_only: List[str], inv: Dict[str, Any],
                       searched_k: int, top_k: int, origin: str,
                       caps_used: Optional[List[str]] = None,
                       caps_failed: Optional[List[str]] = None,
                       nb_index_note: Optional[str] = None,
                       scope_note: Optional[List[str]] = None,
                       nb_warnings: Optional[List[str]] = None,
                       verbose: bool = False,
                       anom_note: Optional[List[str]] = None) -> str:
    """Pure cook: joined matches + inventory stats -> GSDL semantic block.

    caps_used / caps_failed come from NeuroBrowser's unified response
    (capabilities_used / capabilities_failed). `via` reports the engines that
    ACTUALLY ranked this query instead of a fixed "desc", so it stays consistent
    with NB's own search_unified and stays honest when desc is unavailable and
    the hit really came from sql+visual. None = NB did not report it (unknown).

    `scope_note` = nav_tools.coverage_lines() (what this LOADED-only search
    could not see). `nb_warnings` = NB's own retrieval-quality warnings
    (fts_zero_match / no_match) - R12-05 改动 2 feeds the weak-match footnote.
    `verbose=False` is the economy grade: `match:` is printed
    only for the one value that is a WARNING (name~), and `live:` only when it
    disagrees with `count` - both were per-hit constants otherwise, and at
    top_k=50 that is ~1.2k chars of nothing.

    `anom_note` = nav_tools.anomaly_hint() - the copyable find_anomalies call
    (R12-07 改动 3). Empty unless this session showed placement-anomaly intent:
    E01 asked exactly the question `instructions=` routes to find_anomalies and
    still called semantic_search 11 times instead."""
    # honest `via`: reflect the real engines. Distinguish "not reported"
    # (None -> unified) from "reported, none succeeded" ([] -> none).
    if caps_used is None:
        via = "NeuroBrowser unified"
    else:
        via = "NeuroBrowser " + ("+".join(caps_used) if caps_used else "none")
    tagged = 0                       # R12-07 改动 1：本次贴出去几个 tile 标注
    partial_tile = False             # R12-08 修复 1：有没有 tile 只覆盖了部分实例
    b = _Block(None)
    b.add(sid, "matches", fdict({"query": query,
                                 "scene_hits": str(len(matches)),
                                 "searched_top": str(searched_k),
                                 "via": via}))
    b.add(sid, "inventory", fdict({"unique_assets": str(len(inv["shorts"])),
                                   "total_instances": str(inv["total_instances"]),
                                   "indexed_at": inv["built_at"]}))
    body = b.render()

    if matches:
        body.append("")
        mb = _Block("scene matches, semantic rank order")
        for m in matches:
            val: Dict[str, str] = {"count": str(m["count"])}
            if m.get("cls") and m["cls"] != "?":
                val["class"] = m["cls"]
            if m.get("category"):
                val["category"] = m["category"]
            if verbose or m["match"] == "name~":
                val["match"] = m["match"]
            score = m.get("score")
            stxt = ("~" + fnum(float(score)) + " ") if score is not None else ""
            # R12-05 改动 2：3 个字符的置信标记。`kw` = NB 的关键词/FTS 路也排到了
            # 它，即名字层面确实对得上；没有 `kw` 的行纯粹是 embedding 近邻。
            # 只标正例（弱匹配那一侧由下面的自曝脚注一次说清，不必逐行重复）。
            kw = " kw" if "sql" in (m.get("sources") or []) else ""
            mb.add(m["short"], "matches", stxt + fdict(val) + kw)
            found = m.get("found") or []
            if found:
                h = found[0]
                fv = {"dist": f"{fnum(h.get('dist', 0))}m"}
                live = m.get("live_total")
                if live is not None and (verbose or int(live) != int(m["count"])):
                    fv["live"] = str(live)
                # R12-07 改动 1：semantic_search 是「限定的那几块地里有没有 X」
                # 这类题的第一发工具，而它此前只给坐标不给归属。
                # R12-08 修复 1：口径自洽。上一轮只标 found[0] 一个实例的 tile，
                # 而同一行的 `count:` 是**全部**实例数——两个数字口径不一致，
                # 模型会把「某块地有 N 个」当成结论（A02 上轮就是这么蒙对的）。
                # `found` 最多是 `locate_per`(默认 6) 个最近实例，不是全部，所以只有在
                # 「采样数 >= 总数」且「采样到的都在同一块」时，tile 才真的代表 count；
                # 否则一律带上 `(k of n)`，让读者知道这块地只对应其中 k 个。
                tiles = [t for t in (_tile_tag(f.get("at")) for f in found) if t]
                if tiles:
                    uniq = sorted(set(tiles))
                    total = int(live) if live is not None else int(m["count"])
                    if len(found) >= total:
                        # 采样覆盖了全部实例：这份 tile 名单**就是**完整答案，
                        # 跨几块都一样，不能挂 `(k of n)`（n-k=0 时那句
                        # 「另外 n-k 个在别处」是假的）。
                        fv["tile"] = ",".join(uniq)
                    else:
                        fv["tile"] = (",".join(uniq)
                                      + f"({len(found)} of {total})")
                        partial_tile = True
                    tagged += 1
                mb.add(m["short"], "found_at", _fvec_m(h["at"]) + " " + fdict(fv))
        body.extend(mb.render())

    descs = [m for m in matches if m.get("desc")]
    if descs:
        body.append("")
        for m in descs:
            body.append(f"  # desc {m['short']}: {m['desc']}")
        if len(descs) < len(matches):
            body.append(f"  # descriptions fetched for the top {len(descs)} of "
                        f"{len(matches)} matches (one NB call each) - "
                        "semantic_search(..., verbose=true) or NB "
                        "asset_description(<asset_path>) for the rest")
    elif matches:
        # empirical: a description was fetched for every match and NONE came back
        # -> asset_description can't verify these hits here (NB desc table
        # stale/off). Steer the weak model to geometry/visual verification instead
        # of discovering the 404 dead-end one probe at a time.
        body.append("")
        body.append("  # no NB description for these matches (asset_description may "
                    "404 - desc table stale/off); verify by geometry "
                    "(actor_meta/asset_detail) or capture_view, not description")

    body.append("")
    if caps_failed:
        ran = "+".join(caps_used) if caps_used else "nothing"
        body.append("  # NeuroBrowser capability unavailable this query: "
                    + ", ".join(caps_failed)
                    + f" - ranked by {ran} only; semantic/Chinese meaning may be "
                    "weaker than usual, asset_description to verify a match")
    if nb_index_note:
        body.append(nb_index_note)
    if not matches:
        body.append(f"  # 0 of the top-{searched_k} semantic library matches are "
                    "placed in the LOADED scene")
        if library_only:
            body.append("  # library leads (exist in NeuroBrowser, not loaded "
                        "here): " + ", ".join(library_only))
        body.append("  # try other words, search_subjects(...) for literal "
                    "names, or scan_density + stream_tiles to load more tiles first")
    else:
        first = next((m for m in matches if m.get("found")), None)
        if first:
            tx, ty, tz = first["found"][0]["at"]
            body.append(f"  # fly_to([{fnum(tx)}, {fnum(ty)}, {fnum(tz)}], "
                        f"look_at=[{fnum(tx)}, {fnum(ty)}, {fnum(tz)}]) "
                        f"to go see the nearest {first['short']}")
        if len(matches) < top_k and library_only:
            body.append("  # library also has (not in loaded scene): "
                        + ", ".join(library_only))
        missed = [m["short"] for m in matches if m.get("found") == []]
        if missed:
            body.append(f"  # {', '.join(missed)}: 0 live instance at query time "
                        "(streamed out since indexing?) - refresh_index=true")
        if any(m["match"] == "name~" for m in matches):
            body.append("  # match:name~ = scene asset shares the NAME but not the "
                        "library path - the desc may belong to a same-named cousin")
        # R12-08 修复 1：口径脚注。只在真出现过 `tile:...(k of n)` 时才打。
        if partial_tile:
            pt = next((m["short"] for m in matches
                       if m.get("found") and len(m["found"]) > 1), None) \
                 or next((m["short"] for m in matches if m.get("found")), "<short>")
            body.append("  # tile:X(k of n) = only the k NEAREST instances were "
                        "located, and those k sit in X; the other n-k are "
                        "SOMEWHERE ELSE - do NOT read count:n as \"n of them in X\".")
            body.append(f'  # every instance WITH its own tile:  find_by_class("{pt}")'
                        "   <- copy this line")
        loc_err = next((m.get("locate_error") for m in matches
                        if m.get("locate_error")), None)
        if loc_err:
            body.append(f"  # live locate skipped: {loc_err}")
    body.append(f"  # inventory reflects LOADED content at {inv['built_at']}; "
                "after edits or tile streaming: semantic_search(..., refresh_index=true)")
    body.extend(weak_match_lines(matches, caps_used, nb_warnings, query))
    body.extend(anom_note or [])
    body.extend(_grid_note(tagged))
    body.extend(scope_note or [])
    return vb.view_shell(sid, origin, body, source="semantic_search",
                         kind="semantic")


def cook_library_text(sid: str, query: str, rows: List[Dict[str, Any]],
                      resp: Dict[str, Any], origin: str,
                      nb_index_note: Optional[str] = None) -> str:
    """Pure cook for scope="library": NB's ranking as-is, presence in the
    scene deliberately NOT checked (that is scope="scene")."""
    caps_used = resp.get("capabilities_used")
    via = ("NeuroBrowser unified" if caps_used is None
           else "NeuroBrowser " + ("+".join(caps_used) if caps_used else "none"))
    b = _Block(None)
    b.add(sid, "matches", fdict({"query": query, "scope": "library",
                                 "library_hits": str(len(rows)), "via": via}))
    body = b.render()
    if rows:
        body.append("")
        mb = _Block("library matches (scene presence NOT checked)")
        for r in rows:
            short = short_from_path(str(r.get("asset_path") or ""))
            val: Dict[str, str] = {}
            cat = str(r.get("category") or "")
            sub = str(r.get("subcategory") or "")
            if cat:
                val["category"] = (cat + "/" + sub) if sub else cat
            cls = str(r.get("asset_type") or r.get("asset_class") or "")
            if cls:
                val["class"] = cls
            score = r.get("score")
            stxt = ("~" + fnum(float(score)) + " ") if score is not None else ""
            kw = " kw" if "sql" in (r.get("sources") or []) else ""
            mb.add(short, "matches", ((stxt + fdict(val)).strip() or '""') + kw)
        body.extend(mb.render())
    body.append("")
    body.append('  # library-only view - scope="scene" (default) joins these '
                "against the LOADED level and live-locates them")
    # 改动 2 同样护住 library 口：换个 scope 就丢掉弱匹配保护，等于没做。
    # short 必须一起递（R12-06）：会话记忆的主判据是「返回的资产族此前被 kw 佐证过」，
    # 只递 sources 的话 library 口就只剩查询词那条兜底判据。
    body.extend(weak_match_lines(
        [{"sources": r.get("sources") or [],
          "short": short_from_path(str(r.get("asset_path") or ""))} for r in rows],
        caps_used, list(resp.get("warnings") or []), query))
    if nb_index_note:
        body.append(nb_index_note)
    return vb.view_shell(sid, origin, body, source="semantic_search",
                         kind="semantic")


def cook_world_text(sid: str, query: str, cells: List[Dict[str, Any]],
                    status: Dict[str, Any], emb: Dict[str, Any],
                    origin: str) -> str:
    """Pure cook for scope="world": Vector Atlas cells resembling the query
    (text tower vs stored img/agg cells - one FG-CLIP2 space)."""
    b = _Block(None)
    b.add(sid, "matches", fdict({
        "query": query, "scope": "world", "cells": str(len(cells)),
        "atlas_total": str(status.get("cells", 0)),
        "encoder": f"{emb.get('model', '?')}@{emb.get('index_prefix', '?')}"}))
    body = b.render()
    if not cells:
        body.append("  # no comparable atlas cells - viewport_gist a few views "
                    "and cells accumulate passively")
        if status.get("cells"):
            body.append("  # (cells exist but none matched the query encoder's "
                        "dim - NB re-encoded its library? re-gist those areas)")
    else:
        body.append("")
        cb = _Block("world cells resembling the query (atlas cosine, ~)")
        for c in cells:
            x, y = c["center"]
            val: Dict[str, str] = {"kind": str(c["kind"]),
                                   "at": f"[{fnum(x)}, {fnum(y)}]m"}
            top = ", ".join(str(t[0]) for t in (c["meta"].get("top") or [])[:3])
            if top:
                val["saw"] = top
            cb.add(f"cell({c['lod']},{c['cx']},{c['cy']})", "resembles",
                   f"~{fnum(float(c['score']))} " + fdict(val))
        body.extend(cb.render())
        bx, by = cells[0]["center"]
        pose = (cells[0]["meta"].get("pose") or [])
        z = pose[2] if len(pose) >= 3 else 2.0
        body.append(f"  # fly_to([{fnum(bx)}, {fnum(by)}, {fnum(float(z))}]) "
                    "then viewport_gist/describe_region to confirm on site")
        if len({c["model"] for c in cells}) > 1:
            body.append("  # cells span multiple encoder versions - scores are "
                        "comparable only within one version")
    body.append("  # atlas similarity is a LEAD (~), not ground truth - "
                "confirm with find_by_class/semantic_search(scope=\"scene\") "
                "once on site")
    return vb.view_shell(sid, origin, body, source="semantic_search",
                         kind="semantic")


# ---------------------------------------------------------------- registration
