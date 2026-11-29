"""NeuroMap GSDL MCP server (stdio).

Tools:
  describe_region  - probe a UE region -> cooked GSDL text (the core tool)
  expand / compare / relation_trace / breakdown - GSDL callables (spec sec 7),
                     served from the cached snapshot of the original describe
  gsdl_help        - language card for consumer LLMs
  nm_status       - bridge/editor health check
Vision extension (mcp_server/vision_tools.py):
  capture_view / query_view (point/box/whole-frame) / skyline (ref= compare)
Navigation (mcp_server/nav_tools.py):     scan_density / fly_to / stream_tiles
Locate (mcp_server/locate_tools.py):      search_subjects / filter_subjects / verify_locate
Meta (mcp_server/meta_tools.py):          find_by_class / actor_meta
Semantic (mcp_server/semantic_tools.py):  region_assets_summary (NeuroBrowser handoff)
Query (mcp_server/query_tools.py):        query (sandboxed script over the cache)
  Opening (mcp_server/opening_tools.py):    find_opening (negative-space cave-mouth finder)
  Atlas build (mcp_server/atlas_build_tools.py): atlas_build_status / atlas_build_search
                     (offline large-world encoding library atlas_build.sqlite)
  Piles (mcp_server/pile_tools.py): shot_pile_* - AI-curated shot sets on the
                     shots server (draft -> present -> visible in 搜索记录)
  Local design semantics: search_local_semantics / get_local_semantic_document /
                     query_local_semantics / get_local_semantic_image
  Published semantics: list_semantic_layers / get_semantic_layer /
                     query_semantic_features / get_semantic_image
  Aerial (mcp_server/aerial_tools.py):    aerial_capture (ortho top-down
                     block/level/position capture; the LegacyMapCapturer port)

Run:  python mcp_server/server.py   (cwd anywhere; sys.path self-bootstraps)
Client config example lives in Plugins/NeuroMap/README.md.
"""

from __future__ import annotations

import sys
from collections import OrderedDict
from pathlib import Path
from typing import Any, Dict, List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mcp.server.fastmcp import FastMCP  # noqa: E402

from gsdl import callables as cb  # noqa: E402
from gsdl import encoder as enc  # noqa: E402
from gsdl import model, parser  # noqa: E402
from gsdl.card import LANGUAGE_CARD  # noqa: E402
from gsdl.clustering import organize  # noqa: E402
from gsdl.relations import compute_relations  # noqa: E402
from mcp_server.bridge import BridgeError, FileBridge  # noqa: E402
from mcp_server import freshness as _freshness  # noqa: E402  (stamps load-time mtime NOW)

mcp = FastMCP(
    "neuromap-gsdl",
    instructions=(
        "OpenGSDL standalone runtime: configure UE with --project and external "
        "services with OPENGSDL_PROVIDER_FACTORY or OPENGSDL_<SERVICE>_URL. "
        "No NeuroCore configuration or private service is discovered automatically. "
        "Legacy NeuroBrowser/Shots names in tool descriptions refer to replaceable "
        "providers; missing adapters are unavailable, not evidence of zero results. "
        "Cooked GSDL scene descriptions of Unreal Editor regions. "
        "Start with describe_region; read the summary line first; use "
        "expand/compare/relation_trace/breakdown to dig deeper. Call "
        "gsdl_help once if you have not read GSDL before. "
        "Match the tool to the task instead of eyeballing everything with "
        "capture_view: if asked whether anything is mis-placed / floating / "
        "clipping / sunk / out of place, call find_anomalies FIRST (it scans "
        "the whole scene for placement outliers in ONE call, then verify a "
        "candidate with focus_on_asset); if asked how many openings / mouths / "
        "entrances / ways in or out an enclosed space has, or how wide they "
        "are, call find_opening FIRST - a cave is NEGATIVE SPACE, so no asset "
        "IS the entrance: do not answer by counting Archway-named props, those "
        "are usually part of the enclosing shell, not the gap; to locate or "
        "count things use "
        "search_subjects / find_by_class (exact names) or semantic_search "
        "(concepts and Chinese queries - do NOT guess name patterns one by "
        "one); "
        # R12-03: the only POSITIVE route here. D02 burned two full rounds
        # flying the camera to compare two heights while `bound` sat unread in
        # actor_meta's own output (compare(on="spatial") stayed at zero calls
        # both rounds). Kept to one line - instructions= is a per-session tax.
        # R12-04 单变量证伪：原句以 `never eyeball;` 收尾，紧挨下面那条 capture_view
        # 禁令，两句叠加后疑似把 G02 的拍照一并压掉了（capture_view 3->5->0）。
        # 换成作用域内的 `instead of flying the camera`：语义从「不许目测」变成
        # 「用它替代飞镜头」。整句 102 -> 99 字符（-3），确保观察到的差异不是税变多。
        "how much taller/bigger/wider: "
        "actor_meta/compare(on=\"spatial\") bound "
        "instead of flying the camera; "
        "capture_view is for 'what do I see right now', not for "
        "auditing the whole scene one view at a time. "
        "For authored project/region design intent, start with search_local_semantics "
        "(no args discovers maps); query_local_semantics uses Unreal centimetres. "
        "Local saved documents exclude unsaved editor drafts and are not proof of "
        "publication; list_semantic_layers reads published cloud content."
    ),
)

_bridge = FileBridge()
_store: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
_MAX_CACHED = 16
_seq = 0


def _next_region_id() -> str:
    global _seq
    _seq += 1
    return f"R{_seq}"


def _cache(region_id: str, entry: Dict[str, Any]) -> None:
    _store[region_id] = entry
    _store.move_to_end(region_id)
    while len(_store) > _MAX_CACHED:
        _store.popitem(last=False)


def _entry_for_subject(name: str) -> Optional[Dict[str, Any]]:
    if name in _store:
        return _store[name]
    for entry in reversed(_store.values()):
        if name in entry["org"].by_name:
            return entry
    return None


def _latest() -> Optional[Dict[str, Any]]:
    return next(reversed(_store.values())) if _store else None


def _known_subjects_hint(limit: int = 12) -> str:
    """One line the model can self-correct from: latest region + its subjects."""
    entry = _latest()
    if entry is None:
        return "no cached regions - call describe_region first"
    rid = next(reversed(_store))
    names = list(entry["org"].by_name.keys())
    more = ", ..." if len(names) > limit else ""
    return f"known subjects in {rid}: {', '.join(names[:limit])}{more}"


@mcp.tool()
def describe_region(
    bbox: Optional[List[float]] = None,
    anchor: Optional[List[float]] = None,
    radius: float = 15.0,
    from_camera: bool = False,
    level: str = "LoD2",
    channels: Optional[List[str]] = None,
    zrange: Optional[List[float]] = None,
    max_instances: int = 20000,
    region_id: Optional[str] = None,
    refresh: bool = False,
    auto_anchor: bool = False,
    exclude_classes: Optional[List[str]] = None,
    budget_chars: int = 8000,
) -> str:
    """neuromap: describe a UE world region as GSDL text.

    Spatial spec (meters, world frame; compass N=+Y, E=+X): give ONE of
    `bbox=[x0, y0, x1, y1]`, `anchor=[x, y]` + `radius`, or `from_camera=true`
    (region around the editor viewport camera, adds a `me` block). Give none
    of the three and this defaults to `from_camera=true` - the safe first
    call for "what's around me right now".

    WARNING (big worlds): the probe sees LOADED sublevels only - in a World
    Composition world, content outside the streamed-in tiles reads as empty
    (use scan_density to find it, stream_tiles to load it). Results cap at
    `max_instances`: `count` stays exact, but the text then carries a
    `truncated {...}` line and per-instance attributes (layer/size splits)
    come from a sample - do not sum them against `count`.

    `auto_anchor=true`: if the spec captured little, scan for the densest
    LOADED cell and describe that instead (the note says what happened).
    `level`: LoD0 summary only | LoD1 +inventory/stats | LoD2 +geometry/
    relations/terrain (default) | LoD3 +per-instance poses.
    `channels`: subset of [L1, L2, L3, L4a] to include (default: all).
    `region_id` + `refresh=false` re-renders a cached snapshot (e.g. a
    different LoD) without re-probing the editor; `region_id` + `refresh=true`
    re-probes the same region (original query) after scene edits.
    `exclude_classes`: drop groups whose class / asset name matches any entry
    (e.g. ["Foliage", "water"]) before describing - focus on the buildings.
    `budget_chars` (default 8000): if the text exceeds this, auto-downshift
    the LoD until it fits (a note records the downshift) - a dense region can
    otherwise cook to 100k+ chars and blow the context window. Raise it for
    one-shot detail, or pass 0 for uncapped; cheaper habit: tight region /
    lower LoD first, then expand.
    """
    global _seq
    try:
        # re-render from cache (same display budget as a fresh probe)
        if region_id and not refresh:
            entry = _store.get(region_id)
            if entry is not None:
                text = enc.encode(entry["snapshot"], level=level, channels=channels,
                                  org=entry["org"], relset=entry["relset"])
                if budget_chars and len(text) > int(budget_chars):
                    text = _fit_budget(entry["snapshot"], entry["org"], entry["relset"],
                                       channels, level, int(budget_chars), text)
                entry["text"] = text
                return text
            cached = ", ".join(_store.keys()) or "none"
            return (f"ERROR: region {region_id!r} not cached (cached: {cached}). "
                    "Use an id from a previous describe_region, or call without region_id.")

        query: Dict[str, Any] = {"max_instances": int(max_instances)}
        if bbox:
            query["bbox"] = [float(v) for v in bbox]
        if anchor:
            query["anchor"] = [float(v) for v in anchor]
            query["radius"] = float(radius)
        if from_camera:
            query["from_camera"] = True
            query["radius"] = float(radius)
        if zrange:
            query["zrange"] = [float(v) for v in zrange]
        if not (bbox or anchor or from_camera):
            # refresh=true on a cached region: re-probe with the original query
            prev = _store.get(region_id) if region_id else None
            if prev is not None:
                query = dict(prev["query"])
            elif region_id:
                # region_id was given but isn't cached (evicted / stale / typo'd) -
                # silently substituting the current camera would describe an
                # unrelated place under the id the caller asked to refresh, so
                # surface the real problem instead of guessing.
                cached = ", ".join(_store.keys()) or "none"
                return (f"ERROR: region {region_id!r} not cached (cached: {cached}). "
                        "Use an id from a previous describe_region, or call without region_id.")
            else:
                # no locator at all, no region_id to refresh: default to the
                # safe, unambiguous shortcut - describe what the editor camera
                # currently sees (never a guess between bbox/anchor/from_camera,
                # since only from_camera needs no extra coordinates to be valid).
                query["from_camera"] = True
                query["radius"] = float(radius)
        rid = region_id or _next_region_id()  # ids are only consumed by valid probes

        data = _bridge.request(query, rid)
        snapshot = model.from_probe_json(data)

        # auto_anchor: when the spec came up sparse, look for the densest
        # LOADED cell and re-probe there (m3 acceptance report, defect #1).
        anchor_note: Optional[str] = None
        if auto_anchor:
            snapshot, query, anchor_note = _auto_anchor(snapshot, query, rid, int(max_instances))

        excl_note: Optional[str] = None
        if exclude_classes:
            snapshot, excl_note = _apply_exclude(snapshot, exclude_classes)

        org = organize(snapshot)
        relset = compute_relations(snapshot, org)
        text = enc.encode(snapshot, level=level, channels=channels, org=org, relset=relset)
        for note in (excl_note, anchor_note):
            if note:
                text = text.replace("@gsql v0.1\n", f"@gsql v0.1\n# {note}\n", 1)
        if budget_chars and len(text) > int(budget_chars):
            text = _fit_budget(snapshot, org, relset, channels, level, int(budget_chars), text)
        _cache(rid, {"snapshot": snapshot, "org": org, "relset": relset,
                     "text": text, "query": query})
        return text
    except (BridgeError, ValueError) as e:
        return f"ERROR: {e}"


def _auto_anchor(snapshot, query, rid, max_instances):
    """Scan for a denser loaded cell; re-probe it when it clearly wins.
    Returns (snapshot, query, note) - unchanged snapshot on no-op."""
    from mcp_server import nav_tools as _nav
    try:
        scan = _bridge.request({"op": "scan", "cell": 200.0, "top_k": 5,
                                "max_tiles": 8}, f"{rid}s")
    except BridgeError as e:
        return snapshot, query, f"auto_anchor skipped: scan failed ({e})"
    if scan.get("status") != "ok":
        return snapshot, query, f"auto_anchor skipped: {scan.get('error', 'scan failed')}"

    best = _nav.pick_anchor(scan, snapshot.total_instances)
    unloaded = int(scan.get("tiles_total", 0)) - int(scan.get("tiles_loaded", 0))
    if best is None:
        note = (f"auto_anchor: kept original region (n={snapshot.total_instances}); "
                f"no loaded cell is decisively denser")
        if unloaded > 0:
            note += (f"; {unloaded} sublevel tile(s) not loaded - "
                     f"scan_density lists them, stream_tiles streams them in")
        return snapshot, query, note

    bb = [float(v) for v in best.get("bbox", [0, 0, 0, 0])]
    pad = 0.25 * max(bb[2] - bb[0], bb[3] - bb[1])
    new_query = {"max_instances": max_instances,
                 "bbox": [bb[0] - pad, bb[1] - pad, bb[2] + pad, bb[3] + pad]}
    if "zrange" in query:
        new_query["zrange"] = query["zrange"]
    data2 = _bridge.request(new_query, rid)
    snap2 = model.from_probe_json(data2)
    if snap2.total_instances <= snapshot.total_instances:
        return snapshot, query, "auto_anchor: densest cell re-probe did not improve; kept original"
    note = (f"auto_anchor: original spec had {snapshot.total_instances} instance(s); "
            f"re-anchored to densest loaded cell "
            f"[{bb[0]:.0f}..{bb[2]:.0f}, {bb[1]:.0f}..{bb[3]:.0f}]m "
            f"(scan n={best.get('n', 0)})")
    if unloaded > 0:
        note += f"; note {unloaded} tile(s) still unloaded elsewhere"
    return snap2, new_query, note


_LODS = ["LoD0", "LoD1", "LoD2", "LoD3"]


def _apply_exclude(snapshot, exclude_classes):
    """Drop groups whose class / short / asset matches any exclude term
    (case-insensitive substring). Mutates & returns (snapshot, note)."""
    terms = [str(e).lower() for e in exclude_classes if str(e).strip()]
    if not terms:
        return snapshot, None

    def _drop(g):
        hay = f"{g.cls} {g.short} {g.asset}".lower()
        return any(t in hay for t in terms)

    dropped = [g for g in snapshot.groups if _drop(g)]
    if not dropped:
        return snapshot, f"exclude_classes {exclude_classes}: nothing matched"
    snapshot.groups = [g for g in snapshot.groups if not _drop(g)]
    snapshot.total_instances = sum(g.n_total for g in snapshot.groups)
    removed_n = sum(g.n_total for g in dropped)
    return snapshot, (f"exclude_classes {exclude_classes}: dropped "
                      f"{len(dropped)} group(s) / {removed_n} instance(s)")


def _fit_budget(snapshot, org, relset, channels, level, budget, text):
    """Re-encode at progressively lower LoD until the text fits `budget` chars;
    prepends a note recording the downshift. Returns the best-fitting text."""
    try:
        idx = _LODS.index(level)
    except ValueError:
        idx = 2
    orig_len = len(text)
    for lower in range(idx - 1, -1, -1):
        t = enc.encode(snapshot, level=_LODS[lower], channels=channels,
                       org=org, relset=relset)
        note = (f"# budget_chars={budget}: downshifted {level}->{_LODS[lower]} "
                f"({orig_len}->{len(t)} chars)")
        t = t.replace("@gsql v0.1\n", f"@gsql v0.1\n{note}\n", 1)
        if len(t) <= budget or lower == 0:
            return t
    return text


EXPAND_BUDGET_CHARS = 12000  # instances listing beyond this auto-samples
EXPAND_AUTO_SAMPLE = 48


@mcp.tool()
def expand(target: str, into: str = "instances", region: Optional[str] = None,
           sample: Optional[int] = None, seed: int = 0) -> str:
    """GSDL callable: expand(target, into=instances|subclusters|stats).
    `target` is a subject or region id from a previous describe_region.
    `sample=N` (instances): emit N evenly-spaced representatives of a big
    cluster instead of every member (seeded, reproducible). Without `sample`,
    a listing that would exceed ~12k chars auto-samples 48 and says so - pass
    an explicit sample=N (any size) to choose the cut yourself."""
    try:
        entry = _store.get(region) if region else _entry_for_subject(target)
        if entry is None:
            return f"ERROR: no cached region knows subject {target!r}; {_known_subjects_hint()}."
        text = cb.expand(entry["snapshot"], entry["org"], target, into, sample, seed)
        # display budget: a big cluster expanded without `sample` can cook to
        # 30k+ chars; auto-sample and say so rather than dump it.
        if into == "instances" and sample is None and len(text) > EXPAND_BUDGET_CHARS:
            sampled = cb.expand(entry["snapshot"], entry["org"], target, into,
                                EXPAND_AUTO_SAMPLE, seed)
            note = (f"# full listing is {len(text)} chars (> {EXPAND_BUDGET_CHARS} "
                    f"display budget) - re-cut with sample={EXPAND_AUTO_SAMPLE}; "
                    f"pass an explicit sample=N to size the cut yourself")
            marker = "@gsql v0.1\n"
            text = (sampled.replace(marker, marker + note + "\n", 1)
                    if marker in sampled else note + "\n" + sampled)
        return text
    except (cb.CallableError, ValueError) as e:
        return f"ERROR: {e}"


@mcp.tool()
def compare(A: str, B: str, on: str = "size") -> str:
    """GSDL callable: compare(A, B, on=size|count|density|salience|
    yaw_entropy|height|spatial). Scalar modes accept subjects or region ids
    (cross-region ok); spatial profiles two subjects in one world frame and
    includes AABB-topology, direction, 3D gap, yaw relation and support."""
    try:
        ea = _entry_for_subject(A)
        eb = _entry_for_subject(B)
        if ea is None or eb is None:
            missing = A if ea is None else B
            return f"ERROR: {missing!r} not found in any cached region; {_known_subjects_hint()}."
        return cb.compare(ea["snapshot"], ea["org"], A, eb["snapshot"], eb["org"], B, on)
    except (cb.CallableError, ValueError) as e:
        return f"ERROR: {e}"


@mcp.tool()
def relation_trace(from_: str, via: str = "any", depth: int = 2) -> str:
    """GSDL callable: relation_trace(from_, via, depth) - follow relation
    edges (on/near/of/attached_to/surrounds) outward from a subject."""
    try:
        entry = _entry_for_subject(from_)
        if entry is None:
            return f"ERROR: subject {from_!r} not found in any cached region; {_known_subjects_hint()}."
        return cb.relation_trace(entry["snapshot"], entry["org"], entry["relset"],
                                 from_, via, depth)
    except (cb.CallableError, ValueError) as e:
        return f"ERROR: {e}"


@mcp.tool()
def breakdown(region: Optional[str] = None, by: str = "asset_class") -> str:
    """GSDL callable: breakdown(R, by=asset_class|size_class|layer).
    Defaults to the most recent described region."""
    try:
        entry = _store.get(region) if region else _latest()
        if entry is None:
            return "ERROR: no cached region; call describe_region first."
        return cb.breakdown(entry["snapshot"], entry["org"], by)
    except (cb.CallableError, ValueError) as e:
        return f"ERROR: {e}"


@mcp.tool()
def gsdl_help() -> str:
    """GSDL v0.1 reading guide (language card) for consumer LLMs."""
    return LANGUAGE_CARD


@mcp.tool()
def nm_status() -> str:
    """Bridge/editor health: python freshness (a STALE first line means this
    MCP process runs outdated code - restart it before trusting any output),
    exchange dir, cached regions/views, last response age, debug-log state."""
    s = _bridge.status()
    lines = [_freshness.freshness_line()]
    lines += [f"{k}: {v}" for k, v in s.items()]
    lines.append(f"cached_regions: {list(_store.keys())}")
    from mcp_server import vision_tools as _vt
    for k, v in _vt.status_summary().items():
        lines.append(f"{k}: {v}")
    from mcp_server import debuglog as _dl
    for k, v in _dl.status().items():
        lines.append(f"{k}: {v}")
    return "\n".join(lines)


# vision extension tools (capture_view / query_view / skyline), navigation
# tools (scan_density / fly_to / stream_tiles) and locate tools
# (search_subjects / filter_subjects / verify_locate) register onto the same
# FastMCP instance
from mcp_server import vision_tools as _vision_tools  # noqa: E402
from mcp_server import nav_tools as _nav_tools  # noqa: E402
from mcp_server import locate_tools as _locate_tools  # noqa: E402
from mcp_server import meta_tools as _meta_tools  # noqa: E402
from mcp_server import semantic_tools as _semantic_tools  # noqa: E402
from mcp_server import region_tools as _region_tools  # noqa: E402
from mcp_server import introspect_tools as _introspect_tools  # noqa: E402
from mcp_server import query_tools as _query_tools  # noqa: E402
from mcp_server import gist_tools as _gist_tools  # noqa: E402
from mcp_server import opening_tools as _opening_tools  # noqa: E402
from mcp_server import atlas_build_tools as _atlas_build_tools  # noqa: E402
from mcp_server import pile_tools as _pile_tools  # noqa: E402
from mcp_server import semantic_layer_tools as _semantic_layer_tools  # noqa: E402
from mcp_server import local_semantic_tools as _local_semantic_tools  # noqa: E402
from mcp_server import aerial_tools as _aerial_tools  # noqa: E402

_vision_tools.register(mcp, sys.modules[__name__])
_nav_tools.register(mcp, sys.modules[__name__])
_locate_tools.register(mcp, sys.modules[__name__])
_meta_tools.register(mcp, sys.modules[__name__])
_semantic_tools.register(mcp, sys.modules[__name__])
_region_tools.register(mcp, sys.modules[__name__])
_introspect_tools.register(mcp, sys.modules[__name__])
_query_tools.register(mcp, sys.modules[__name__])
_gist_tools.register(mcp, sys.modules[__name__])
_opening_tools.register(mcp, sys.modules[__name__])
_atlas_build_tools.register(mcp, sys.modules[__name__])
_pile_tools.register(mcp, sys.modules[__name__])
_semantic_layer_tools.register(mcp, sys.modules[__name__])
_local_semantic_tools.register(mcp, sys.modules[__name__])
_aerial_tools.register(mcp, sys.modules[__name__])

# debug mode: wrap every registered tool with call/result logging (JSONL under
# Saved/NeuroMap/debuglog, gated by the debug_on flag - see the NeuroMap.Debug
# panel in the editor). Must run AFTER all register() calls above.
from mcp_server import debuglog as _debuglog  # noqa: E402

_debuglog.wrap_tools(mcp)
# tool purposes -> <exchange>/debuglog/tools.json, so the offline stats report's
# per-interface ? tooltips stay sourced from the live docstrings (AFTER wrap_tools
# so functools.wraps has preserved every __doc__).
_debuglog.write_tool_manifest(mcp)


def _selftest() -> None:
    """`python server.py --selftest`: parse the language card mentions and
    confirm imports wire up. No editor needed."""
    doc = parser.parse("@gsql v0.1\nregion(id=T, bbox=[0..1, 0..1, 0..1]m) {\n  T count 1.\n}\n")
    assert doc.version.startswith("v0.1") and doc.regions[0].id == "T"
    print("selftest ok: parser + imports wired")


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        _selftest()
    else:
        mcp.run()
