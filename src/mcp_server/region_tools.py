"""Region-management MCP tools (v2.1 backlog: cross-session + edit workflows).

    tag_region / list_regions  - name the regions you have described so you can
                                 refer to "Panjin_mountain" instead of "R7"
    compare_regions            - two regions side by side on several measures;
                                 on=["diff"] lists what changed (added / removed
                                 / moved / count) - the edit loop
    persist_regions/load_regions - dump the region cache to JSON and restore it,
                                 so an MCP restart does not lose your R1..Rn

Pure over the server region cache (server._store): persistence rides
Snapshot.raw (the original probe JSON is kept on every snapshot), so a loaded
region rehydrates through the exact describe_region pipeline (from_probe_json ->
organize -> compute_relations -> encode) and its callables work identically.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from gsdl import encoder as enc
from gsdl import viewblocks as vb
from gsdl.clustering import organize
from gsdl.encoder import _Block, fdict, fnum
from gsdl.model import from_probe_json
from gsdl.relations import compute_relations
from gsdl.viewblocks import base_name


def _shell(rid: str, origin: str, body: List[str]) -> str:
    return vb.view_shell(rid, origin, body, kind="regions")


def _extent(entry: Dict[str, Any]) -> str:
    reg = entry["snapshot"].region
    if reg.radius:
        return f"r={fnum(reg.radius)}m"
    x0, y0, x1, y1 = reg.bbox
    return f"{fnum(x1 - x0)}x{fnum(y1 - y0)}m"


def _subject_index(entry: Dict[str, Any]) -> Dict[str, Any]:
    """name -> subject for one cached region."""
    return dict(entry["org"].by_name)


# --------------------------------------------------------------------- diff

def diff_core(entry_a: Dict[str, Any], entry_b: Dict[str, Any],
              move_thresh: float = 1.0) -> Dict[str, List[Any]]:
    """Subject-level diff A->B by name: added / removed / moved / recount."""
    a = _subject_index(entry_a)
    b = _subject_index(entry_b)
    added = sorted(set(b) - set(a))
    removed = sorted(set(a) - set(b))
    moved: List[Tuple[str, float]] = []
    recount: List[Tuple[str, int, int]] = []
    for name in sorted(set(a) & set(b)):
        sa, sb = a[name], b[name]
        ax, ay, _ = sa.located_at
        bx, by, _ = sb.located_at
        d = ((ax - bx) ** 2 + (ay - by) ** 2) ** 0.5
        if d > move_thresh:
            moved.append((name, round(d, 2)))
        if sa.count != sb.count:
            recount.append((name, sa.count, sb.count))
    return {"added": added, "removed": removed, "moved": moved, "recount": recount}


# ---------------------------------------------------------------- registration

def register(mcp, server) -> None:
    """server: the mcp_server.server module (owns _store / _cache / ids)."""

    def _default_dir() -> Path:
        d = Path(server._bridge.exchange_dir) / "regions"
        return d

    @mcp.tool()
    def tag_region(region: str, label: str) -> str:
        """Give a cached region a human label so later calls (and you) can refer
        to it by meaning. Stored on the cached snapshot; list_regions shows it.
        Labels do not survive an MCP restart unless you persist_regions."""
        entry = server._store.get(region)
        if entry is None:
            cached = ", ".join(server._store) or "none"
            return f"ERROR: region {region!r} not cached (cached: {cached})."
        entry["label"] = str(label)
        return f"tagged {region} = {label!r}. cached: {list(server._store.keys())}"

    @mcp.tool()
    def list_regions() -> str:
        """List every cached region: id, label (if tagged), extent, instance
        count and top asset classes. Newest last (LRU order)."""
        if not server._store:
            return "no cached regions - call describe_region first."
        b = _Block(None)
        for rid, entry in server._store.items():
            snap = entry["snapshot"]
            val = {"extent": _extent(entry), "count": str(snap.total_instances),
                   "classes": str(len(snap.asset_classes))}
            if entry.get("label"):
                val = {"label": entry["label"], **val}
            b.add(rid, "is_a", "region " + fdict(val))
        return _shell("REGIONS", f"list_regions() -> {len(server._store)}", b.render())

    @mcp.tool()
    def compare_regions(A: str, B: str, on: Optional[List[str]] = None,
                        move_thresh: float = 1.0) -> str:
        """Two cached regions side by side: count / density / size / height
        (numeric deltas) plus asset_class_dist (top classes) and top_subject -
        and/or "diff" (subjects added / removed / moved > move_thresh m /
        count-changed, matched by name; e.g. the same area re-probed before
        and after an edit). on= picks any mix; defaults to all the measures
        (no diff)."""
        from gsdl import callables as cb
        ea, eb = server._store.get(A), server._store.get(B)
        if ea is None or eb is None:
            miss = A if ea is None else B
            return f"ERROR: region {miss!r} not cached (cached: {', '.join(server._store) or 'none'})."
        measures = on or ["count", "density", "size", "height",
                          "asset_class_dist", "top_subject"]
        b = _Block(f"compare_regions {A} vs {B}")
        d = None
        for m in measures:
            if m == "diff":
                d = diff_core(ea, eb, float(move_thresh))
                for name in d["added"]:
                    b.add(name, "added", f"in {B}")
                for name in d["removed"]:
                    b.add(name, "removed", f"was in {A}")
                for name, dist in d["moved"]:
                    b.add(name, "moved", fdict({"by": f"{fnum(dist)}m"}))
                for name, ca, cb_ in d["recount"]:
                    b.add(name, "recount", fdict({"from": str(ca), "to": str(cb_)}))
                continue
            if m in ("count", "density", "size", "height"):
                try:
                    # _measure treats name==snapshot.region_id as a region; the
                    # cache key (A/B) may differ from the probe's region_id
                    qa = cb._measure(ea["snapshot"], ea["org"], ea["snapshot"].region_id, m)
                    qb = cb._measure(eb["snapshot"], eb["org"], eb["snapshot"].region_id, m)
                    va, vb_ = float(qa.value), float(qb.value)
                    delta = f"+{fnum(va - vb_)}" if va >= vb_ else fnum(va - vb_)
                    b.add(m, "cmp", fdict({A: fnum(va), B: fnum(vb_), "delta": delta}))
                except cb.CallableError as e:
                    b.add(m, "cmp", f"n/a ({e})")
            elif m == "asset_class_dist":
                b.add("asset_class_dist", "cmp",
                      fdict({A: str(ea["snapshot"].asset_classes[:4]),
                             B: str(eb["snapshot"].asset_classes[:4])}) + "#")
            elif m == "top_subject":
                b.add("top_subject", "cmp",
                      fdict({A: _top_subject(ea), B: _top_subject(eb)}) + "#")
        body = b.render()
        if d is not None:
            if not (d["added"] or d["removed"] or d["moved"] or d["recount"]):
                body.append("  # no subject-level change detected")
            else:
                body.append(f"  # +{len(d['added'])} / -{len(d['removed'])} / "
                            f"~{len(d['moved'])} moved / {len(d['recount'])} recounted")
        return _shell("CMP", f"compare_regions(A={A}, B={B})", body)

    # R12-09 检索层修复：persist_regions / load_regions 的 docstring 原本写死
    # `Saved/NeuroMap/regions/`，路径里的 `NeuroMap` 被 ToolSearch 分词成一个独立
    # token，于是这两个**八轮 0 调用**的运维工具稳占裸 `neuromap` 查询前 7 名里的 2 席
    # （39/39 次召回）。改写成 `<exchange dir>` 后信息没丢（nm_status 打印真实目录），
    # 席位让给真正干活的工具。依据见 docs/evaluation/loop-R12/R12-09-retrieval-fix.md。
    @mcp.tool()
    def persist_regions(to: Optional[str] = None) -> str:
        """Dump every cached region (that came from a real probe) to a JSON file
        so an MCP restart does not lose them - saves the raw probe payload +
        query + label per region. load_regions restores them. Defaults to
        `<exchange dir>/regions/regions.json` (nm_status prints the dir)."""
        try:
            path = Path(to) if to else (_default_dir() / "regions.json")
            path.parent.mkdir(parents=True, exist_ok=True)
            out = []
            skipped = 0
            for rid, entry in server._store.items():
                raw = getattr(entry["snapshot"], "raw", None)
                if not raw:
                    skipped += 1
                    continue
                out.append({"rid": rid, "label": entry.get("label"),
                            "query": entry.get("query"), "raw": raw})
            path.write_text(json.dumps({"regions": out}, ensure_ascii=False),
                            encoding="utf-8")
            note = f"persisted {len(out)} region(s) -> {path}"
            if skipped:
                note += f" ({skipped} skipped: no raw probe payload)"
            return note
        except (OSError, TypeError, ValueError) as e:
            return f"ERROR: {e}"

    @mcp.tool()
    def load_regions(from_: Optional[str] = None) -> str:
        """Restore regions saved by persist_regions back into the cache
        (rehydrated through the normal pipeline, so expand/breakdown/etc. work).
        Existing ids are overwritten. Defaults to
        `<exchange dir>/regions/regions.json` (nm_status prints the dir)."""
        try:
            path = Path(from_) if from_ else (_default_dir() / "regions.json")
            if not path.is_file():
                return f"ERROR: no saved regions at {path}"
            data = json.loads(path.read_text(encoding="utf-8"))
            restored: List[str] = []
            for rec in data.get("regions") or []:
                rid = rec.get("rid")
                raw = rec.get("raw")
                if not rid or not raw:
                    continue
                snap = from_probe_json(raw)
                org = organize(snap)
                relset = compute_relations(snap, org)
                text = enc.encode(snap, org=org, relset=relset)
                server._cache(rid, {"snapshot": snap, "org": org, "relset": relset,
                                    "text": text, "query": rec.get("query") or {},
                                    "label": rec.get("label")})
                restored.append(rid)
            return f"loaded {len(restored)} region(s): {', '.join(restored) or 'none'}"
        except (OSError, ValueError, KeyError) as e:
            return f"ERROR: {e}"


def _top_subject(entry: Dict[str, Any]) -> str:
    subs = entry["org"].subjects
    if not subs:
        return "none"
    top = max(subs, key=lambda s: s.count)
    return f"{base_name(top.name)}({top.count})"
