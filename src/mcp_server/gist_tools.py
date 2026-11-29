"""viewport_gist + atlas_status - GSDL 2.0 Phase B (viewport awareness).

`viewport_gist` is the "what am I looking at" condenser: ONE canonical capture
plus the view inventory, folded into

  - a human/LLM-readable top-subjects table (measured visible-pixel coverage
    from the hit-proxy mask = attention weight; projected ~ fallback when the
    editor predates capture v1.3), and
  - two scene vectors encoded by NeuroBrowser and stored in NeuroMap's own
    Vector Atlas (gsdl/atlas.py): `agg` = coverage-weighted mean of the
    in-frame assets' library vectors (what the frame CONTAINS), `img` = the
    whole canonical frame through the FG-CLIP2 image tower (what the frame
    LOOKS like). Both towers share one space, so a later text query can cosine
    against either channel.

Vectors NEVER enter the tool output - they go to atlas.sqlite tagged with the
NB model identity; `semantic_search(scope="world")` is the read path.

Zero new wire ops: this is pure composition over op=capture + the cached
region snapshot + NB's /api/embed/*. Degrades honestly: no cached region ->
agg channel skipped; NB unreachable -> both vector channels skipped; the
subjects table survives every degradation.
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from gsdl import viewblocks as vb
from gsdl.atlas import AtlasStore
from gsdl.encoder import _Block, fdict, fnum

from mcp_server import nb_client
from mcp_server import vision_tools
from mcp_server.bridge import BridgeError

_counters = {"gist": 0}
AGG_ITEM_CAP = 64      # NB aggregate call size cap (server caps at 256)
TOP_SHOWN = 8          # subjects shown in the text block


def _next_id() -> str:
    _counters["gist"] += 1
    return f"G{_counters['gist']}"


def _cosine(a: Sequence[float], b: Sequence[float]) -> Optional[float]:
    """Cosine of two equal-length vectors, or None if either is degenerate
    (empty or zero-norm). Both gist channels are FG-CLIP2 vectors in ONE space,
    so cos(agg, img) is a real "do the NAMED assets match the RENDERED pixels"
    signal - the mislabel/odd-composition sentinel."""
    n = min(len(a), len(b))
    if n == 0:
        return None
    dot = na = nb = 0.0
    for i in range(n):
        av, bv = float(a[i]), float(b[i])
        dot += av * bv
        na += av * av
        nb += bv * bv
    if na <= 0.0 or nb <= 0.0:
        return None
    return dot / math.sqrt(na * nb)


def atlas_for(server) -> AtlasStore:
    """The server-wide AtlasStore (Saved/NeuroMap/atlas.sqlite), lazily built
    and memoized on the server module."""
    store = getattr(server, "_atlas", None)
    if store is None:
        store = AtlasStore(Path(server._bridge.exchange_dir) / "atlas.sqlite")
        server._atlas = store
    return store


def gather_weights(seen: List[vb.SeenSubject], far: List[vb.SeenSubject],
                   org) -> List[Dict[str, Any]]:
    """In-frame subjects -> per-ASSET coverage weights, heaviest first.
    Key = the subject's group.short (the NB library key), falling back to the
    display base name when the org lookup misses (mock/stale cache)."""
    acc: "Dict[str, float]" = {}
    for v in seen + far:
        short = None
        if org is not None:
            subj = org.by_name.get(v.name)
            if subj is not None and getattr(subj, "group", None) is not None:
                short = subj.group.short
        if not short:
            short = vb.base_name(v.name)
        acc[short] = acc.get(short, 0.0) + max(0.0, float(v.cov))
    items = [{"name": k, "weight": round(w, 5)} for k, w in acc.items() if w > 0]
    items.sort(key=lambda it: -it["weight"])
    return items


def cook_gist_text(gid: str, cam: vb.Camera, rid: Optional[str],
                   subjects: List[Dict[str, Any]],
                   agg: Optional[Dict[str, Any]],
                   img: Optional[Dict[str, Any]],
                   atlas_cell: Optional[Dict[str, Any]],
                   notes: List[str], origin: str,
                   measured: bool = False,
                   occluded: Sequence[str] = (),
                   agreement: Optional[float] = None) -> str:
    """Pure cook: gist data -> GSDL block (testable without bridge/NB)."""
    b = _Block(None)
    b.add(gid, "camera", fdict({
        "pos": "[" + ", ".join(fnum(v) for v in cam.pos) + "]m",
        "bearing": fnum(cam.bearing), "pitch": fnum(cam.pitch)}))
    total_cov = sum(float(s.get("cov", 0.0)) for s in subjects)
    b.add(gid, "frame", fdict({
        "subjects": str(len(subjects)),
        "coverage": f"{min(1.0, total_cov) * 100:.0f}%",
        "region": rid or "none"}))
    body = b.render()

    if subjects:
        body.append("")
        sb = _Block(
            "top subjects by measured visible-pixel coverage "
            "(hit-proxy mask, occlusion applied; = attention weights)"
            if measured else
            "top subjects by projected screen coverage "
            "(~ envelope estimate; = attention weights)")
        for s in subjects[:TOP_SHOWN]:
            val: Dict[str, str] = {"asset": str(s.get("short", "?"))}
            if s.get("dist") is not None:
                val["dist"] = f"{fnum(float(s['dist']))}m"
            sb.add(str(s.get("name", "?")), "covers",
                   f"{float(s.get('cov', 0.0)) * 100:.1f}% " + fdict(val))
        body.extend(sb.render())
        if len(subjects) > TOP_SHOWN:
            body.append(f"  # +{len(subjects) - TOP_SHOWN} smaller subjects "
                        "folded into the agg vector but not shown")
    if occluded:
        shown = ", ".join(str(n) for n in occluded[:4])
        more = f" +{len(occluded) - 4}" if len(occluded) > 4 else ""
        body.append(f"  # {len(occluded)} in-frame subjects own 0 visible "
                    f"pixels (fully occluded) - weight 0, absent from the "
                    f"vectors: {shown}{more}")

    body.append("")
    cb = _Block("vector channels (stored in the atlas, never shown)")
    if agg is not None:
        cb.add(gid, "vector", "agg " + fdict({
            "dim": str(agg.get("dim", "?")),
            "resolved": str(agg.get("resolved", 0)),
            "missing": str(len(agg.get("missing") or [])),
            "weight": fnum(float(agg.get("total_weight", 0.0)))}))
    else:
        cb.add(gid, "vector", "agg SKIPPED")
    if img is not None:
        cb.add(gid, "vector", "img " + fdict({
            "dim": str(img.get("dim", "?")),
            "model": f"{img.get('model', '?')}@{img.get('index_prefix', '?')}"}))
    else:
        cb.add(gid, "vector", "img SKIPPED")
    if agreement is not None:
        cb.add(gid, "agreement", "agg<->img " + fnum(agreement))
    if atlas_cell is not None:
        cb.add(gid, "atlas", f"cell({atlas_cell['lod']}, {atlas_cell['cx']}, "
               f"{atlas_cell['cy']}) " + fdict(
                   {"kinds": atlas_cell.get("kinds", "?"),
                    "cells_total": str(atlas_cell.get("cells_total", "?"))}))
    body.extend(cb.render())

    if agreement is not None:
        body.append("  # agreement = cos(agg, img): do the NAMED assets match "
                    "what's RENDERED. One FG-CLIP2 space, but agg is a mean of "
                    "clean catalog thumbnails and img is the lit/occluded scene "
                    "- read it RELATIVE across frames; a low outlier flags a "
                    "mislabelled/repurposed asset or an unusual composition.")
        doms = [s for s in subjects if s.get("path")][:3]
        if doms:
            from mcp_server.meta_tools import _package_path
            paths = ", ".join(_package_path(str(s["path"])) for s in doms)
            body.append("  # spot-check the dominant subjects against their "
                        f"catalog render: asset_thumbnail(<path>) for {paths}")

    missing = (agg or {}).get("missing") or []
    if missing:
        shown = ", ".join(str(m) for m in missing[:6])
        more = f" +{len(missing) - 6}" if len(missing) > 6 else ""
        body.append(f"  # NB library cannot resolve: {shown}{more} - these "
                    "assets are absent from the agg vector (library index "
                    "rebuild pending?)")
    if agg is not None and int(agg.get("resolved", 0)) == 0 and subjects:
        body.append("  # agg resolved 0 assets - the NB index knows NONE of "
                    "this frame (stale index or unindexed pack); the agg cell "
                    "was NOT written")
    for n in notes:
        body.append(f"  # {n}")
    if atlas_cell is not None:
        body.append('  # query the atlas later: semantic_search("...", '
                    'scope="world")')
    return vb.view_shell(gid, origin, body, region_id=rid, source="viewport_gist",
                         kind="gist")


# ---------------------------------------------------------------- registration

def register(mcp, server) -> None:

    @mcp.tool()
    def viewport_gist(width: int = 1280, store: bool = True,
                      region: Optional[str] = None) -> str:
        """Condense the CURRENT viewport into a scene gist: one canonical
        capture + the in-frame subjects ranked by screen coverage (the frame's
        attention weights), plus two scene vectors encoded by NeuroBrowser and
        stored in NeuroMap's Vector Atlas - `agg` (coverage-weighted mean of
        the visible assets' library vectors: what the frame CONTAINS) and
        `img` (the whole canonical frame through FG-CLIP2: what it LOOKS
        like). Vectors are stored, never shown; read them back with
        semantic_search(scope="world"). When both channels resolve it also
        reports `agreement` = cos(agg, img): a label<->appearance sentinel
        (low outlier = a mislabelled/repurposed asset or odd composition) with
        the dominant subjects' paths for an asset_thumbnail spot-check. Coverage
        weights are MEASURED from the
        editor's hit-proxy mask (per-pixel, occlusion applied) - a subject
        that projects into frame but owns 0 visible pixels carries weight 0
        and never enters the vectors; without a mask the weights fall back to
        projected envelopes (~). Needs the editor; the vector channels
        additionally need the NB search server (skipped with a note when
        down). store=false computes/reports but writes nothing. The capture is
        always canonical (encoding-grade) - it does not disturb the viewport."""
        try:
            gid = _next_id()
            data = vision_tools.raw_capture(server, gid, width=int(width),
                                            canonical=True,
                                            extra={"hitmask": True})
            cam = vb.Camera.from_wire(data.get("camera") or {})
            image_path = data.get("image_path", "")

            rid, entry, notes = vision_tools.region_entry_for(server, cam, region)
            org = entry["org"] if entry else None
            seen: List[vb.SeenSubject] = []
            far: List[vb.SeenSubject] = []
            if org is not None:
                seen, far, _dropped = vb.view_inventory(cam, org)

            # hit-proxy mask -> measured attention. Same per-pixel channel
            # capture_view uses: cov becomes each subject's real visible-pixel
            # share (occlusion applied) and a projected subject owning 0
            # pixels drops out entirely, so envelope ghosts stop carrying
            # weight 1.0 into the atlas. No display limits here - the gist
            # weights want every visible subject, not a page of them.
            hm = data.get("hitmask") if isinstance(data.get("hitmask"), dict) else None
            occluded_names: List[str] = []
            mask_measured = False
            if hm and hm.get("note"):
                notes.append("hitmask: " + str(hm["note"]))
                hm = None
            if hm and org is not None and (seen or far):
                stats, px_total = vb.mask_subject_stats(hm, org)
                if stats:
                    cap = len(seen) + len(far)
                    seen, far, _cut, occluded_names, _meas = vb.apply_mask(
                        seen, far, stats, px_total,
                        primary_limit=cap, secondary_limit=cap)
                    mask_measured = True
                else:
                    notes.append("hit-proxy mask present but no row joined to "
                                 "a known subject - weights stay projected (~)")
            elif hm is None and (seen or far):
                notes.append("attention weights are projected envelopes (~) - "
                             "no hit-proxy mask on this shot (editor predates "
                             "capture v1.3?)")

            # subjects table rows (display name + NB short + cov + dist)
            weights = gather_weights(seen, far, org)
            subjects: List[Dict[str, Any]] = []
            for v in seen + far:
                short = path = None
                if org is not None:
                    subj = org.by_name.get(v.name)
                    if subj is not None and getattr(subj, "group", None) is not None:
                        short = subj.group.short
                        path = subj.group.asset or None
                subjects.append({"name": v.name,
                                 "short": short or vb.base_name(v.name),
                                 "path": path,
                                 "cov": float(v.cov), "dist": float(v.dist)})
            subjects.sort(key=lambda s: -s["cov"])

            agg_info: Optional[Dict[str, Any]] = None
            img_info: Optional[Dict[str, Any]] = None
            atlas_cell: Optional[Dict[str, Any]] = None

            nb_url = nb_key = None
            try:
                nb_url, nb_key = nb_client.resolve_endpoint(server._bridge, gid)
            except (nb_client.NBError, BridgeError) as e:
                notes.append(f"NB endpoint unresolved - vector channels "
                             f"skipped: {e}")

            if nb_url is not None:
                if weights:
                    try:
                        agg_info = nb_client.embed_aggregate(
                            weights[:AGG_ITEM_CAP], base=nb_url, api_key=nb_key)
                    except nb_client.NBError as e:
                        notes.append(f"agg channel failed: {e}")
                else:
                    notes.append("no in-frame subjects (empty/uncached region) "
                                 "- agg channel skipped")
                try:
                    img_info = nb_client.embed_image_file(
                        image_path, base=nb_url, api_key=nb_key)
                except (nb_client.NBError, OSError) as e:
                    notes.append(f"img channel failed: {e}")

            # label<->appearance agreement (mislabel sentinel): both channels
            # are FG-CLIP2 vectors in one space, so their cosine says whether the
            # NAMED composition matches the RENDERED pixels. Free - reuses what
            # the two channels already computed.
            agreement: Optional[float] = None
            if (agg_info and img_info and agg_info.get("vector")
                    and img_info.get("vector")):
                agreement = _cosine(agg_info["vector"], img_info["vector"])

            if store and (agg_info or img_info):
                atlas = atlas_for(server)
                kinds = []
                meta = {"gid": gid,
                        "pose": [round(v, 2) for v in cam.pos]
                                + [round(cam.bearing, 1), round(cam.pitch, 1)],
                        "top": [[s["short"], round(s["cov"], 4)]
                                for s in subjects[:TOP_SHOWN]],
                        "img": Path(image_path).name if image_path else ""}
                cx = cy = None
                for kind, info in (("agg", agg_info), ("img", img_info)):
                    vec = (info or {}).get("vector")
                    if not vec:
                        continue
                    if kind == "agg" and int(info.get("resolved", 0) or 0) <= 0:
                        continue   # a 0-asset aggregate is noise, never stored
                    model = f"{info.get('model', '?')}@{info.get('index_prefix', '?')}"
                    cx, cy = atlas.write_at(cam.pos[0], cam.pos[1], kind, vec,
                                            model, meta)
                    kinds.append(kind)
                if kinds:
                    st = atlas.status()
                    atlas_cell = {"lod": 0, "cx": cx, "cy": cy,
                                  "kinds": "+".join(kinds),
                                  "cells_total": st.get("cells", "?")}
            elif not store:
                notes.append("store=false - nothing written to the atlas")

            return cook_gist_text(gid, cam, rid, subjects, agg_info, img_info,
                                  atlas_cell, notes,
                                  f"viewport_gist(width={int(width)}) -> {gid}",
                                  measured=mask_measured,
                                  occluded=occluded_names,
                                  agreement=agreement)
        except (BridgeError, ValueError, OSError) as e:
            return f"ERROR: {e}"

    # R12-09 检索层修复：`NeuroMap's` 是一个独立 token，让本工具在裸 `neuromap`
    # 查询下 39/39 次命中前排，而它八轮只有 12 次真调用（95 次召回）——投入产出比全库最差。
    # 改成 `this server's`，语义不变，席位让出。见 R12-09-retrieval-fix.md。
    @mcp.tool()
    def atlas_status() -> str:
        """The Vector Atlas at a glance: how many cells, which channels
        (img/agg), which NB encoder versions, the covered world bbox, and the
        last write. The atlas is this server's long-term spatial memory - cells
        accumulate passively from viewport_gist; query them with
        semantic_search(scope="world"). More than one model version listed =
        NB re-encoded its library since some cells were written (drift):
        re-gist those areas."""
        try:
            st = atlas_for(server).status()
            b = _Block(None)
            b.add("atlas", "cells", fdict({
                "total": str(st["cells"]),
                "img": str((st["by_kind"] or {}).get("img", 0)),
                "agg": str((st["by_kind"] or {}).get("agg", 0))}))
            if st.get("bbox_m"):
                x0, y0, x1, y1 = st["bbox_m"]
                b.add("atlas", "covers", f"[{fnum(x0)}, {fnum(y0)}]..[{fnum(x1)}, "
                      f"{fnum(y1)}]m " + fdict({"lods": ",".join(
                          str(k) for k in sorted((st["by_lod"] or {})))}))
            for m in st.get("models") or []:
                b.add("atlas", "encoder", f'"{m}"')
            body = b.render()
            if st["cells"] == 0:
                body.append("  # empty - run viewport_gist while flying around "
                            "and cells accumulate; then semantic_search(..., "
                            'scope="world")')
            if len(st.get("models") or []) > 1:
                body.append("  # multiple encoder versions present - scores are "
                            "only comparable within one version; re-gist stale "
                            "areas after an NB re-encode")
            if st.get("last_write"):
                body.append(f"  # last write: {st['last_write']}  "
                            f"(file: {st['path']})")
            return vb.view_shell("ATLAS", "atlas_status()", body, kind="atlas")
        except (OSError, ValueError) as e:
            return f"ERROR: {e}"
