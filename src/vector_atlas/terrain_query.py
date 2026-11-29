# -*- coding: utf-8 -*-
"""Terrain point-query tool (2026-08-05, the TA weightmap-sampling approach).

Question this answers: **what surface is at this world point?**

It samples the Landscape weightmap at the point via the engine's own method
``ULandscapeComponent.editor_get_paint_layer_weight_by_name_at_location`` --
which does the world-coord -> UV -> weightmap-texel sample internally -- and
maps each painted layer to its surface semantic using the scene-team FIELD
TABLE (the authoritative CSV; the old texture-filename-voting map was ~42%
accurate and has been removed).

The sampling only exists inside the UE process, so this module is the LOCAL
half: it loads the field table, collects the layer-code candidates, builds a
UE-Python snippet, POSTs it to the explicitly configured aapf bridge (NEUROMAP_AAPF_URL), parses the
returned per-layer weights, and maps them to semantics. No recompile needed.

CLI (coordinates are METERS, project convention; 1 m = 100 uu)::

    python terrain_query.py X_M Y_M
    python terrain_query.py -741 -993        # known grass point on Heightmap_x2_y3_4_5

Programmatic::

    from vector_atlas.terrain_query import query_point
    blend = query_point(-741.0, -993.0)      # -> {proxy, dominant, rows:[...]}
"""
from __future__ import annotations

import csv
import io
import json
import os
import re
import sys
import urllib.request
from pathlib import Path
from typing import Dict, List, Optional, Sequence

HERE = Path(__file__).resolve().parent
# THE master table: one row per layer code, hand-editable, Chinese authoritative.
SEMANTICS_CSV = Path(os.environ.get("OPENGSDL_TERRAIN_SEMANTICS", str(HERE / "terrain_semantics.csv")))
# Provenance / regeneration inputs. NOT read at runtime -- they exist so
# build_semantics_table.py can rebuild a first draft and so a human can see
# where a row came from. Edit terrain_semantics.csv, not these.
FIELD_CSV = HERE / "terrain_field_table.csv"
TOKEN_CSV = HERE / "terrain_material_tokens.csv"
# aapf bridge (wuzu-aapf) exec endpoint. The host:port is overridable via
# NEUROMAP_AAPF_URL (scheme-less accepted); the /api/aapf/exec/python path is
# fixed by the bridge contract, so only the base is configurable. See aapf_url().
AAPF_BASE = ""
_AAPF_EXEC_PATH = "/api/aapf/exec/python"
UU_PER_M = 100.0

# field-table Chinese feature -> canonical English surface word
FEATURE_EN = {
    "草": "grass", "土": "soil", "水坑": "puddle", "泥": "mud", "沙": "sand",
    "石": "stone", "砖": "brick", "冰": "ice", "雪": "snow", "落叶": "leaf",
    "灰": "ash",
}
# field-table column index -> feature (sheet layout: col0=code, cols 5..15)
_FEAT_COL = {5: "草", 6: "土", 7: "水坑", 8: "泥", 9: "沙", 10: "石",
             11: "砖", 12: "冰", 13: "雪", 14: "落叶", 15: "灰"}
_CODE_RE = re.compile(r"^([A-Za-z]+_weight\d+)")

# Material token -> the field table's surface word, used ONLY to decide whether
# a token is redundant with the class or contradicts it. Tokens with no entry
# (e.g. 'don', 'wear') simply never trigger a conflict.
TOKEN_SURFACE = {
    "grass": "grass", "rainforest": "grass", "moss": "grass",
    "leaf": "leaf", "soil": "soil", "siol": "soil",   # 'siol' is an art typo
    "mudsoil": "mud", "roadmud": "mud", "swamp": "mud",
    "mudwater": "puddle", "shuikeng": "puddle",
    "stone": "stone", "pebble": "stone", "roadrock": "stone", "rock": "stone",
    "shidui": "stone", "ice": "ice", "sand": "sand", "shadi": "sand",
    "ases": "ash", "brick": "brick", "snow": "snow",
}

_FIELD_TABLE: Optional[Dict[str, List[str]]] = None
_MATERIAL_TOKENS: Optional[Dict[str, str]] = None
_DIFFUSE_TEXTURES: Optional[Dict[str, str]] = None
_SEMANTICS: Optional[Dict[str, Dict[str, str]]] = None
_CANDIDATES: Optional[List[str]] = None


# ------------------------------------------------------------ master table

def load_semantics() -> Dict[str, Dict[str, str]]:
    """code -> ``{zh, class_, qualifier, texture, confidence, note}``.

    terrain_semantics.csv is THE table. It is hand-edited: a human owns the
    Chinese, and everything shown to a user comes from the ``中文名`` column
    verbatim. Columns:

        code        layer weight code, e.g. A_weight017
        中文名       what we display. AUTHORITATIVE -- edit this to rename.
        class       canonical English feature(s), '+'-joined, for grouping and
                    filtering (a mask query for all stone-ish ground)
        qualifier   machine-readable grain/degree, when the class alone cannot
                    separate two rows (sparse vs dense moss)
        贴图        the diffuse texture token the layer binds, for a human
                    deciding whether a row is right. Reference only.
        确认        'artist' = a person opened the textures and ruled;
                    'derived' = machine-composed from the scene team's sheet
                    plus the texture name, review before trusting
        备注        free text

    A row with an empty 中文名 is skipped: an unnamed code should fall back to
    the raw ``terrain::<code>`` rather than display a blank."""
    global _SEMANTICS
    if _SEMANTICS is not None:
        return _SEMANTICS
    out: Dict[str, Dict[str, str]] = {}
    if SEMANTICS_CSV.is_file():
        with SEMANTICS_CSV.open(encoding="utf-8-sig", newline="") as f:
            for r in csv.reader(f):
                if not r or (r[0] or "").startswith("#"):
                    continue
                m = _CODE_RE.match((r[0] or "").strip())
                if not m:
                    continue   # header
                def col(i):
                    return (r[i] or "").strip() if len(r) > i else ""
                zh = col(1)
                if not zh:
                    continue
                out[m.group(1)] = {
                    "zh": zh, "class_": col(2), "qualifier": col(3),
                    "texture": col(4), "confidence": col(5) or "derived",
                    "note": col(6),
                }
    _SEMANTICS = out
    return out


# ---------------------------------------------------------------- field table

def load_field_table() -> Dict[str, List[str]]:
    """code -> list of English surface features, from the scene-team CSV.

    Multi-label is preserved (a layer can be grass+leaf). Codes absent from the
    table map to an empty list (semantic unknown)."""
    global _FIELD_TABLE
    if _FIELD_TABLE is not None:
        return _FIELD_TABLE
    table: Dict[str, List[str]] = {}
    if FIELD_CSV.is_file():
        with FIELD_CSV.open(encoding="utf-8-sig", newline="") as f:
            for r in csv.reader(f):
                code = (r[0] or "").strip() if r else ""
                m = _CODE_RE.match(code)
                if not m:
                    continue  # skip header / blank / non-conforming rows
                feats = []
                for i, zh in _FEAT_COL.items():
                    if i < len(r) and (r[i] or "").strip() and zh in FEATURE_EN:
                        feats.append(FEATURE_EN[zh])
                # dedupe keep order
                seen = set(); ordered = []
                for ft in feats:
                    if ft not in seen:
                        seen.add(ft); ordered.append(ft)
                table[m.group(1)] = ordered
    _FIELD_TABLE = table
    return table


# ------------------------------------------------------- material qualifiers

def load_material_tokens() -> Dict[str, str]:
    """code -> material token (``pebble``, ``roadrock``, ``swamp`` ...).

    Generated by build_material_tokens.py from the textures the world's
    landscape materials actually bind; codes that resolved ambiguously are
    absent by construction (refused, never voted). Empty dict when the file
    is missing -- the qualifier is optional everywhere."""
    _load_token_csv()
    return _MATERIAL_TOKENS or {}


def diffuse_texture(code: str) -> str:
    """code -> the package path of the diffuse map that surface is painted
    with, e.g. ``/Game/PreviewMap/WLarge/LandTex/A_weight001_grass_d``.

    Read from the asset registry when the table was generated, NOT rebuilt
    from the ``<code>_<token>_d`` filename convention: a link that lands on
    the wrong texture is worse than no link, and art is free to rename.
    Returns "" for an unknown or ambiguously-bound code."""
    _load_token_csv()
    return (_DIFFUSE_TEXTURES or {}).get((code or "").strip(), "")


def _load_token_csv() -> None:
    """Parse terrain_material_tokens.csv once into both lookups."""
    global _MATERIAL_TOKENS, _DIFFUSE_TEXTURES
    if _MATERIAL_TOKENS is not None:
        return
    tokens: Dict[str, str] = {}
    textures: Dict[str, str] = {}
    if TOKEN_CSV.is_file():
        with TOKEN_CSV.open(encoding="utf-8-sig", newline="") as f:
            for r in csv.reader(f):
                if not r or (r[0] or "").startswith("#"):
                    continue
                m = _CODE_RE.match((r[0] or "").strip())
                if not m:
                    continue
                if len(r) > 1 and (r[1] or "").strip():
                    tokens[m.group(1)] = r[1].strip().lower()
                # column added later; older files simply have no texture link
                if len(r) > 3 and (r[3] or "").strip():
                    textures[m.group(1)] = r[3].strip()
    _MATERIAL_TOKENS = tokens
    _DIFFUSE_TEXTURES = textures


def describe_code(code: str) -> Dict[str, object]:
    """One layer code -> ``{label, class_, token, confidence, note, source}``.

    ``label`` is the ``中文名`` column of terrain_semantics.csv, verbatim -- one
    hand-editable table owns every Chinese string a user ever sees, so renaming
    a surface is a CSV edit and nothing else.

    That table was merged from three sources of decreasing authority (an artist
    who opened the textures, the scene team's field sheet, the bound texture's
    filename) and each row records which one answered in ``confidence``:
    ``artist`` rows were adjudicated, ``derived`` rows were machine-composed and
    are the ones to review. The merge is a one-off -- build_semantics_table.py
    can redraft it, but the CSV is edited by hand from here on.

    Codes absent from the table return an empty label; the caller keeps the raw
    ``terrain::<code>`` rather than inventing a name."""
    code = (code or "").strip()
    row = load_semantics().get(code)
    if not row:
        return {"label": "", "class_": "", "token": "",
                "confidence": "none", "note": "", "source": "none"}
    return {"label": row["zh"], "class_": row["class_"],
            "token": row["qualifier"] or row["texture"],
            "confidence": row["confidence"], "note": row["note"],
            "source": "semantics"}


# ------------------------------------------------- hit-proxy mask translation

TERRAIN_PREFIX = "terrain::"
# Water in LegacyEditor is a SEPARATE LandscapeStreamingProxy (the "Water_" actor),
# and its codes are data-layer / ocean tokens the scene-team sheet never covers.
_SELF_DESCRIBING_WATER = ("DataLayer__", "ocean_", "watermesh_")
# Emitted by the C++ sampler (NeuroMapHitProxyAnalysis) for a terrain pixel
# whose camera ray crosses a Water_* proxy's surface before the terrain bed:
# translucent water writes no hit proxy (the sea cannot even be mouse-picked),
# so this geometric override is the only way water reaches the mask at all.
WATER_LAYER_CODE = "water"
WATER_LABEL = "水体"
UNKNOWN_TERRAIN_LABEL = "地面·未标注"


def translate_mask_rows(rows: Optional[List[Dict]], force: bool = False) -> int:
    """Rewrite the terrain rows of a hit-proxy mask IN PLACE; return how many.

    The C++ resolves the painted layer under each pixel and emits
    ``asset="terrain::<code>"``. This turns that code into the word a human
    reads, and it is the ONLY place that rule lives -- the capture pipeline
    (stored subjects, retrieval prose) and the live MCP view blocks both call
    here, so the ground cannot be named one thing in the database and another
    on screen.

    Per row: ``asset`` becomes the surface word, ``terrain_code`` keeps the raw
    code (also the structural marker that says "this row is ground" to callers
    that must not know any vocabulary), ``terrain_class`` keeps the canonical
    English class for grouping, ``terrain_note`` carries the artist's own words,
    and ``terrain_tex`` is the diffuse map that surface is painted with -- the
    one asset a reader can actually open to see what the row means, since the
    row's own name is a word and no longer resolves to anything in the browser.

    Rows are NOT merged: two codes that both mean 草地 stay two rows, so the
    per-code pixel accounting still adds up. Idempotent -- a row that already
    carries ``terrain_code`` is left alone, so translating twice is harmless.

    ``force=True`` re-resolves those already-translated rows FROM their stored
    ``terrain_code`` instead of skipping them. That is what makes the CSV the
    source of truth rather than a one-time stamp: rename a surface in the table
    and every stored shot can be brought back in line (terrain_rename.py),
    without re-capturing anything.
    """
    if not rows:
        return 0
    table = load_semantics()
    n = 0
    for row in rows:
        if not isinstance(row, dict):
            continue
        done = "terrain_code" in row
        if done and not force:
            continue
        asset = str(row.get("asset") or "")
        actor = str(row.get("actor") or "")
        is_water_proxy = actor.startswith("Water_")
        if done:
            # Re-name from the code we kept; the asset field is a word by now
            # and can no longer be parsed back into one.
            code = str(row.get("terrain_code") or "")
            if not code:
                # Unlayered ground/water: the verdict came from the actor, and
                # the actor has not changed. Refresh the label anyway so a
                # renamed constant propagates.
                row["asset"] = WATER_LABEL if is_water_proxy \
                    else UNKNOWN_TERRAIN_LABEL
                n += 1
                continue
        elif asset.startswith(TERRAIN_PREFIX):
            code = asset[len(TERRAIN_PREFIX):]
        elif is_water_proxy and asset == "LandscapeStreamingProxy":
            # A water component whose weightmap carries no allocated layer: the
            # C++ honestly reports "unknown terrain", but the ACTOR already says
            # it is water, and that was 21% of a lakeside frame.
            row["terrain_code"] = ""
            row["asset"] = WATER_LABEL
            n += 1
            continue
        elif asset == "LandscapeStreamingProxy":
            # Real ground, no layer resolved. Name it as unlabelled ground
            # rather than leaking the UE class name into a scene description.
            row["terrain_code"] = ""
            row["asset"] = UNKNOWN_TERRAIN_LABEL
            n += 1
            continue
        else:
            continue
        if (is_water_proxy or code.startswith(_SELF_DESCRIBING_WATER)
                or code == WATER_LAYER_CODE):
            row["terrain_code"] = code
            row["asset"] = WATER_LABEL
            _attach_texture(row, code)
            n += 1
            continue
        entry = table.get(code)
        if not entry or not entry["zh"]:
            if not done:
                continue    # unnamed code -> keep the raw terrain::<code>
            # A code that WAS named and no longer is: fall back to the honest
            # raw form rather than freezing a name the table has withdrawn.
            row["asset"] = TERRAIN_PREFIX + code
            for k in ("terrain_class", "terrain_note"):
                row.pop(k, None)
            n += 1
            continue
        row["terrain_code"] = code
        row["asset"] = entry["zh"]
        for key, value in (("terrain_class", entry["class_"]),
                           ("terrain_note", entry["note"])):
            if value:
                row[key] = value
            else:
                row.pop(key, None)
        _attach_texture(row, code)
        n += 1
    return n


def _attach_texture(row: Dict, code: str) -> None:
    """Link the row to the diffuse map, when the code has an unambiguous one."""
    tex = diffuse_texture(code)
    if tex:
        row["terrain_tex"] = tex


def layer_codes() -> List[str]:
    """Candidate layer codes to query at a point.

    The engine method is per-layer (no way to enumerate a component's painted
    layers from Python -- GetLandscapeInfo isn't bound), so we query a candidate
    set and keep the nonzero ones. Candidates = every *_LayerInfo.uasset code
    under Content/PreviewMap (the complete set that exists on the project's
    maps), unioned with the field-table keys. Cached."""
    global _CANDIDATES
    if _CANDIDATES is not None:
        return _CANDIDATES
    codes = set(load_field_table().keys())
    content = _content_preview_dir()
    if content and content.is_dir():
        for dp, _dn, fns in os.walk(str(content)):
            for fn in fns:
                if fn.endswith("_LayerInfo.uasset"):
                    m = _CODE_RE.match(fn[: -len("_LayerInfo.uasset")])
                    if m:
                        codes.add(m.group(1))
    _CANDIDATES = sorted(codes)
    return _CANDIDATES


def _content_preview_dir() -> Optional[Path]:
    try:
        sys.path.insert(0, str(HERE.parent))  # NeuroMap/Python for mcp_server
        from mcp_server.bridge import default_project_dir  # type: ignore
        return Path(default_project_dir()) / "Content" / "PreviewMap"
    except Exception:
        here = HERE.resolve()
        for p in [here, *here.parents]:
            if any(p.glob("*.uproject")):
                return p / "Content" / "PreviewMap"
        return Path("Content") / "PreviewMap"


# ---------------------------------------------------------------- UE sampling

def _build_ue_snippet(x_uu: float, y_uu: float, codes: Sequence[str]) -> str:
    """The UE-Python that routes (X,Y) to its owning ULandscapeComponent and
    samples every candidate layer's weight there. Returns JSON on stdout."""
    return (
        "import unreal, json\n"
        "X = {x}\n"
        "Y = {y}\n"
        "CODES = {codes}\n"
        "w = unreal.EditorLevelLibrary.get_editor_world()\n"
        "gs = unreal.GameplayStatics\n"
        "out = {{}}\n"
        "for a in gs.get_all_actors_of_class(w, unreal.LandscapeStreamingProxy):\n"
        "    comps = a.get_components_by_class(unreal.LandscapeComponent)\n"
        "    if not comps:\n"
        "        continue\n"
        "    origins = []\n"
        "    for cc in comps:\n"
        "        try:\n"
        "            p = cc.get_world_location()\n"
        "            origins.append((p.x, p.y, cc))\n"
        "        except Exception:\n"
        "            pass\n"
        "    if not origins:\n"
        "        continue\n"
        "    xs = sorted(set(o[0] for o in origins))\n"
        "    stride = None\n"
        "    for i in range(len(xs) - 1):\n"
        "        d = xs[i+1] - xs[i]\n"
        "        if d > 1:\n"
        "            stride = float(d); break\n"
        "    if stride is None:\n"
        "        stride = 3150.0\n"
        "    owner = None\n"
        "    for (ox, oy, cc) in origins:\n"
        "        if ox - 1.0 <= X <= ox + stride + 1.0 and "
        "oy - 1.0 <= Y <= oy + stride + 1.0:\n"
        "            owner = cc; break\n"
        "    if owner is None:\n"
        "        continue\n"
        "    az = a.get_actor_location().z\n"
        "    loc = unreal.Vector(float(X), float(Y), float(az))\n"
        "    weights = {{}}\n"
        "    for code in CODES:\n"
        "        try:\n"
        "            v = owner.editor_get_paint_layer_weight_by_name_at_location"
        "(loc, code)\n"
        "            if v is not None and float(v) > 1e-4:\n"
        "                weights[code] = round(float(v), 4)\n"
        "        except Exception:\n"
        "            pass\n"
        "    if weights:\n"
        "        out[a.get_name()] = weights\n"
        "print(json.dumps(out))\n"
    ).format(x=float(x_uu), y=float(y_uu), codes=list(codes))


def _find_key(obj, key):
    if isinstance(obj, dict):
        if key in obj:
            return obj
        for v in obj.values():
            r = _find_key(v, key)
            if r:
                return r
    return None


def aapf_url() -> str:
    """aapf bridge exec endpoint (AAPF_BASE + _AAPF_EXEC_PATH).

    NEUROMAP_AAPF_URL overrides the host:port (scheme-less hosts get an implicit
    http://, matching NEUROMAP_NB_URL); the exec path stays fixed."""
    base = (os.environ.get("NEUROMAP_AAPF_URL") or AAPF_BASE).strip().rstrip("/")
    if base and "://" not in base:
        base = "http://" + base
    return base + _AAPF_EXEC_PATH


def _post_aapf(code: str) -> dict:
    body = json.dumps({"code": code}).encode("utf-8")
    req = urllib.request.Request(
        aapf_url(), data=body, headers={"Content-Type": "application/json"})
    raw = urllib.request.urlopen(req, timeout=60).read().decode("utf-8", "replace")
    j = json.loads(raw)
    logwrap = _find_key(j, "log_output") or {}
    # the UE snippet prints one JSON line; find the log entry that parses as dict
    for line in (logwrap.get("log_output") or []):
        msg = line.get("output", "") if isinstance(line, dict) else str(line)
        msg = msg.strip()
        if msg.startswith("{"):
            try:
                return json.loads(msg)
            except Exception:
                pass
    return {}


# ---------------------------------------------------------------- public API

def query_point(x_m: float, y_m: float) -> Dict:
    """Surface blend at world point (x_m, y_m) in meters.

    Returns ``{point_m, proxies: [{proxy, dominant_layer, dominant_features,
    rows: [{layer, weight, features}]}]}``. Empty ``proxies`` means no terrain
    component covers the point (void / unloaded tile)."""
    codes = layer_codes()
    ue = _build_ue_snippet(x_m * UU_PER_M, y_m * UU_PER_M, codes)
    raw = _post_aapf(ue)
    field = load_field_table()
    proxies = []
    for proxy_name, weights in raw.items():
        rows = []
        for layer, weight in sorted(weights.items(),
                                    key=lambda kv: -kv[1]):
            rows.append({"layer": layer, "weight": weight,
                         "features": field.get(layer, [])})
        dom = rows[0] if rows else None
        proxies.append({
            "proxy": proxy_name,
            "dominant_layer": dom["layer"] if dom else None,
            "dominant_features": dom["features"] if dom else [],
            "rows": rows,
        })
    return {"point_m": (x_m, y_m), "proxies": proxies}


def format_blend(result: Dict) -> str:
    """Human-readable ASCII report (cp936-safe: English semantics only)."""
    x, y = result["point_m"]
    lines = ["point ({:.0f}, {:.0f}) m".format(x, y)]
    if not result["proxies"]:
        lines.append("  (no terrain component at this point)")
        return "\n".join(lines)
    for p in result["proxies"]:
        dom = p["dominant_layer"]
        domfeat = "+".join(p["dominant_features"]) or "?"
        lines.append("  [{}] dominant={} ({})".format(
            p["proxy"], dom, domfeat))
        for r in p["rows"]:
            feat = "+".join(r["features"]) or "(unlabeled)"
            lines.append("    {:<14s} {:.4f}  -> {}".format(
                r["layer"], r["weight"], feat))
    return "\n".join(lines)


def main(argv: Sequence[str]) -> int:
    if len(argv) < 3:
        print("usage: python terrain_query.py X_M Y_M")
        print("  (coordinates in meters; e.g. python terrain_query.py -741 -993)")
        return 2
    try:
        x, y = float(argv[1]), float(argv[2])
    except ValueError:
        print("X_M Y_M must be numbers (meters)."); return 2
    try:
        result = query_point(x, y)
    except Exception as e:
        print("query failed: {}: {}".format(type(e).__name__, e))
        print("(is the editor running with the aapf bridge on 8766, and a tile loaded?)")
        return 1
    print(format_blend(result))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
