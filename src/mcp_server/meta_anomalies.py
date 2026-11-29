"""Placement-anomaly ranking and rendering for live scene metadata.

The algorithms are pure; only the optional display-name probe reads a cached
server store. Statistical policy stays independent of MCP registration.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from gsdl import viewblocks as vb
from gsdl.encoder import _Block, fdict, fnum
from mcp_server import nav_grid

MAD_FLOOR = 0.5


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


def _display_probe(server, asset_class: str) -> Optional[Dict[str, Any]]:
    """0-match helper: does the same stem hit cached DISPLAY names?

    Runs the search_subjects glob over the cached region store (pure, no
    editor round trip). A positive result means the thing IS placed and the
    caller pasted a display name into the asset-name glob (loop R16's
    ground_lamp trap) - the cook then shows evidence + the exact next step.
    Never raises: any failure degrades to None (= keep the generic hints).
    """
    try:
        from mcp_server.locate_tools import _wrap, search_core
        stem = str(asset_class).strip().strip("*").strip()
        if not stem:
            return None
        hits, _searched = search_core(server._store, [_wrap(stem)], None, limit=200)
        if not hits:
            return None
        return {
            "stem": stem,
            "subjects": len(hits),
            "instances": sum(int(h.get("count", 0)) for h in hits),
            "regions": sorted({h["region"] for h in hits}),
            "sample": hits[0].get("name", "?"),
        }
    except (ImportError, AttributeError, KeyError, TypeError, ValueError):
        return None


def _median(vals: List[float]) -> float:
    s = sorted(vals)
    n = len(s)
    if n == 0:
        return 0.0
    return s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2.0


def rank_anomalies(hits: List[Dict[str, Any]], feature: str
                   ) -> "tuple[float, float, List[Dict[str, Any]]]":
    """(baseline, mad, ranked) for one feature over `hits` (each carrying
    at=[x,y,z] + optional actor). baseline = median (robust: one outlier does
    not drag it); mad = median absolute deviation (the 'normal wobble' scale).
    ranked = hits sorted by |value - baseline| desc, each annotated with `dev`
    (signed) and `sigma` (|dev|/mad, the how-anomalous score). Pure."""
    def value_of(h: Dict[str, Any]) -> float:
        at = h.get("at") or [0.0, 0.0, 0.0]
        return float(at[2] if len(at) > 2 else 0.0)   # feature z/height

    vals = [value_of(h) for h in hits]
    baseline = _median(vals)
    mad = _median([abs(v - baseline) for v in vals]) or 0.0
    ranked = []
    for h, v in zip(hits, vals):
        dev = v - baseline
        ranked.append({**h, "value": v, "dev": dev,
                       "sigma": (abs(dev) / mad) if mad > 1e-9 else 0.0})
    ranked.sort(key=lambda r: abs(r["dev"]), reverse=True)
    return baseline, mad, ranked


def usage_bands(vals: List[float], gap_thresh: float = 1.0) -> List[Dict[str, Any]]:
    """Cluster z values into placement bands by splitting at every gap >=
    gap_thresh metres, sorted low to high. Each band = {count, zmin, zmax,
    label}. The lowest band is 'ground'; a band sitting >=1.5m above ground
    is flagged 'raised/hanging-context' (a designer stacking the asset up
    high) - this is the scene-USAGE view (how the asset actually sits), the
    thing a library thumbnail cannot tell you. Pure."""
    if not vals:
        return []
    s = sorted(vals)
    bands: List[List[float]] = [[s[0]]]
    for v in s[1:]:
        if v - bands[-1][-1] >= gap_thresh:
            bands.append([v])
        else:
            bands[-1].append(v)
    ground_lo = s[0]
    out = []
    for i, band in enumerate(bands):
        lo, hi = band[0], band[-1]
        if i == 0:
            label = "ground"
        elif lo - ground_lo >= 1.5:
            label = "raised/hanging-context"
        else:
            label = "elevated"
        out.append({"count": len(band), "zmin": lo, "zmax": hi, "label": label})
    return out


def scan_scene_anomalies(hits: List[Dict[str, Any]], min_instances: int = 4,
                         sigma_thresh: float = 3.0, min_dev: float = 1.0
                         ) -> "tuple[List[Dict[str, Any]], Dict[str, Any]]":
    """Scene-wide z-placement sweep over a whole find(class='*') hit list.

    Groups hits by ASSET name and, within each group of >= min_instances,
    flags instances whose z deviates >= max(min_dev metres, sigma_thresh * MAD)
    from that group's OWN median. The per-asset baseline is the whole point: a
    wall standing at z=9m is normal for walls, a root at z=9m among ground-level
    roots is not - one global median would drown the real outlier and cry wolf
    on every tall thing. The dual threshold is self-protecting: for a spread /
    bimodal group MAD is large so the bar rises to sigma_thresh*MAD (nothing
    inside the normal spread flags); for a group so uniform MAD~0 the metre
    floor governs (where sigma degenerates to 0 and would miss a real sinker).

    Returns (flagged, coverage). `flagged` = outliers across ALL groups, ranked
    by sigma = |dev| / max(MAD, MAD_FLOOR) - "how many normal wobbles off its own
    type is it". The MAD floor stops a perfectly-aligned group from scoring a 1 m
    nudge as a 100-sigma emergency AND lifts the flag bar to a visible
    displacement, so a slab up on the ceiling (tight group, huge dev) beats a
    prop 2 m off a group that is already spread over many heights (legitimately
    varied - lower sigma). Each flag carries asset name, group baseline/MAD, the
    ground band [zmin,zmax] and sibling count. `coverage` says how much of the
    scene was actually rankable. Pure - no editor.

    WITHIN-CLASS ONLY (v1): a one-off unique mesh floating in the air has no
    siblings to deviate from, so it cannot surface here - that needs a terrain-
    height reference (a heavier future extension). The cook says so plainly."""
    floor = max(2, int(min_instances))
    groups: Dict[str, List[Dict[str, Any]]] = {}
    for h in hits:
        groups.setdefault(str(h.get("name", "?")), []).append(h)

    flagged: List[Dict[str, Any]] = []
    ranked_assets = ranked_instances = skipped_assets = skipped_instances = 0
    for asset_name, grp in groups.items():
        if len(grp) < floor:
            skipped_assets += 1
            skipped_instances += len(grp)
            continue
        ranked_assets += 1
        ranked_instances += len(grp)
        baseline, mad, ranked = rank_anomalies(grp, "z")
        mad_eff = max(mad, MAD_FLOOR)
        bands = usage_bands([float((r.get("at") or [0, 0, 0])[2]) for r in grp])
        ground = bands[0] if bands else {"zmin": baseline, "zmax": baseline}
        thresh = max(float(min_dev), float(sigma_thresh) * mad_eff)
        for r in ranked:
            if abs(r["dev"]) < thresh:
                continue
            flagged.append({**r, "asset": asset_name, "baseline": baseline,
                            "mad": mad, "sigma": abs(r["dev"]) / mad_eff,
                            "siblings": len(grp),
                            "ground_zmin": ground["zmin"],
                            "ground_zmax": ground["zmax"]})
    flagged.sort(key=lambda r: r["sigma"], reverse=True)
    coverage = {"assets": len(groups), "instances": len(hits),
                "ranked_assets": ranked_assets, "ranked_instances": ranked_instances,
                "skipped_assets": skipped_assets, "skipped_instances": skipped_instances}
    return flagged, coverage


def cook_scene_anomalies_text(flagged: List[Dict[str, Any]],
                              coverage: Dict[str, Any], nid: str, origin: str,
                              top_k: int, min_instances: int, sigma_thresh: float,
                              min_dev: float, total_matched: int = 0) -> str:
    """Pure cook for the scene-wide find_anomalies sweep: a coverage header
    (what was actually rankable, honestly) + the global top_k placement outliers,
    each shown next to its OWN asset's normal band so the deviation is judgeable."""
    swept = int(coverage["instances"])
    total = max(int(total_matched), swept)
    truncated = total > swept

    b = _Block(None)
    scan = {"feature": "z", "swept": str(swept)}
    if truncated:
        scan["of_loaded"] = str(total)
    scan["assets"] = str(coverage["assets"])
    b.add(nid, "scene_scan", fdict(scan), "each asset ranked against its OWN instances")
    b.add(nid, "ranked", fdict({"assets": str(coverage["ranked_assets"]),
          "instances": str(coverage["ranked_instances"])}),
          f">= {int(min_instances)} instances/asset")
    if coverage["skipped_assets"]:
        b.add(nid, "unranked",
              f"{coverage['skipped_assets']} assets ({coverage['skipped_instances']} instances)",
              "too few siblings to rank - a lone floating mesh won't show here")
    b.add(nid, "threshold",
          fdict({"dev>=": f"{fnum(min_dev)}m", "or_sigma>=": f"{fnum(sigma_thresh)}x"}))
    b.add(nid, "flagged", str(len(flagged)),
          "placement outliers - CANDIDATES to verify (a raised one may be by "
          "design, e.g. a hung lamp)")
    body = b.render()
    body.append("")

    def _trunc_note() -> None:
        if truncated:
            body.append(f"  # NOTE: swept the {swept} instances nearest the camera of "
                        f"{total} loaded - distant ones not seen; move the camera or "
                        "pass radius= for full local coverage")

    if not flagged:
        body.append(f"  # no instance sits >= max({fnum(min_dev)}m, "
                    f"{fnum(sigma_thresh)}x wobble) off its own asset's height band "
                    "- nothing looks mis-placed on z")
        body.append("  # loosen with min_dev= / sigma=, or pass a specific asset "
                    "name to inspect one class in detail")
        _trunc_note()
        return vb.view_shell(nid, origin, body, source="find_anomalies", kind="anomalies")

    shown = flagged[: max(1, int(top_k))]
    hb = _Block("most anomalous first (each vs its OWN asset's siblings)")
    tagged = 0
    for r in shown:
        at = r.get("at") or [0, 0, 0]
        val = {"dev": f"{'+' if r['dev'] >= 0 else ''}{fnum(r['dev'])}m",
               "at": _fvec_m([float(v) for v in at]),
               "sigma": f"{fnum(r['sigma'])}x"}
        # R12-07 改动 1：E01 问的是「限定的那几块地里有没有摆放异常」，所以
        # 「这个异常在哪一块」和「异常本身」是同一个答案的两半。
        t = _tile_tag(at)
        if t:
            val["tile"] = t
            tagged += 1
        if r.get("actor"):
            val["actor"] = str(r["actor"])
        hb.add(r.get("asset", "?"), "z", fdict(val))
        hb.add(r.get("asset", "?"), "vs_siblings",
               f"band z {fnum(r['ground_zmin'])}..{fnum(r['ground_zmax'])}m (n={r['siblings']})")
    body.extend(hb.render())

    if len(flagged) > len(shown):
        body.append(f"  # +{len(flagged) - len(shown)} more flagged (raise top_k)")
    top = shown[0]
    body.append(f"  # top: {top.get('asset', '?')} sits "
                f"{'+' if top['dev'] >= 0 else ''}{fnum(top['dev'])}m off its siblings' band")
    if top.get("actor"):
        body.append(f"  # focus_on_asset({top.get('asset', '?')!r}) + capture_view to see it, "
                    f"or select_actors([{top['actor']!r}]) to pin that instance")
    _trunc_note()
    body.append("  # within-class sweep: a UNIQUE mesh floating alone (no siblings to "
                "compare) can't be flagged this way")
    body.extend(_grid_note(tagged))
    return vb.view_shell(nid, origin, body, source="find_anomalies", kind="anomalies")


def cook_anomalies_text(asset: str, feature: str, total: int, baseline: float,
                        mad: float, ranked: List[Dict[str, Any]], nid: str,
                        origin: str, top_k: int, min_dev: float) -> str:
    """Pure cook for find_anomalies: the group baseline + the top_k most-deviant
    instances (coord + signed deviation + actor name for a one-hop select)."""
    b = _Block(None)
    b.add(nid, "anomalies", fdict({"asset": asset, "feature": feature,
                                   "instances": str(total)}))
    b.add(nid, "baseline", f"{feature}={fnum(baseline)}m",
          f"median; typical wobble +-{fnum(mad)}m (MAD)")
    # scene-usage view: how this asset actually sits across the scene (the
    # thing a library thumbnail / NB description cannot know - N5). Only for z.
    if feature in ("z", "height", "elevation"):
        bands = usage_bands([float((r.get("at") or [0, 0, 0])[2]) for r in ranked])
        if len(bands) > 1:
            desc = "; ".join(
                f"{bd['count']} {bd['label']} (z {fnum(bd['zmin'])}-{fnum(bd['zmax'])}m)"
                for bd in bands)
            b.add(nid, "usage", desc,
                  "placement bands - a raised/hanging band means the asset is "
                  "used elevated, not just standing (scene truth, not thumbnail)")
        elif bands:
            b.add(nid, "usage",
                  f"all {bands[0]['count']} at one level (z "
                  f"{fnum(bands[0]['zmin'])}-{fnum(bands[0]['zmax'])}m)")
    body = b.render()
    body.append("")
    shown = [r for r in ranked if abs(r["dev"]) >= float(min_dev)][:max(1, int(top_k))]
    if not shown:
        body.append(f"  # no instance deviates >= {fnum(min_dev)}m from the {feature} "
                    "baseline - the group is uniform on this feature")
        return vb.view_shell(nid, origin, body, source="find_anomalies", kind="anomalies")
    hb = _Block(f"most {feature}-deviant first")
    for r in shown:
        at = r.get("at") or [0, 0, 0]
        val = {"dev": f"{'+' if r['dev'] >= 0 else ''}{fnum(r['dev'])}m",
               "at": _fvec_m([float(v) for v in at])}
        if mad > 1e-9:
            val["sigma"] = f"{fnum(r['sigma'])}x"
        if r.get("actor"):
            val["actor"] = str(r["actor"])
        hb.add(r.get("name", asset), feature, fdict(val))
    body.extend(hb.render())
    top = shown[0]
    at = top.get("at") or [0, 0, 0]
    body.append(f"  # most deviant: {top.get('name', asset)} at {feature}="
                f"{fnum(top['value'])}m ({'+' if top['dev'] >= 0 else ''}"
                f"{fnum(top['dev'])}m vs baseline)")
    if top.get("actor"):
        body.append(f"  # focus_on_asset({top.get('name', asset)!r}) then capture_view, "
                    f"or select_actors([{top['actor']!r}]) to point at it")
    else:
        body.append(f"  # fly_to([{fnum(at[0])}, {fnum(at[1])}, {fnum(at[2])}]) to go see it")
    return vb.view_shell(nid, origin, body, source="find_anomalies", kind="anomalies")
