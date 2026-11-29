"""Aerial top-down capture MCP tool (NeuroMap 航拍图).

Wraps the C++ bridge op ``aerial_capture``
(NeuroMapLevelSearch/Capture/NeuroMapAerialCapture.cpp - the native port of
LegacyLevelEditor's LegacyMapCapturer). Three modes:

  block - one World Composition block ("Heightmap_x5_y5" or [5,5]); streams
          its 8x8 tiles + the margin ring in, then shoots the quadtree to
          `depth`. depth=0 is the 8777 basemap shape: one 512 px JPG at
          <out_dir>/<block>.jpg (+ manifest merge when asked).
  level - a non-grid level (special/underground map), framed by its
          LevelBounds; appends LevelCaptureInfo.json (LegacyEditor's schema).
  pos   - arbitrary world position [x,y(,z)] meters + ortho_size_m.

Same design contract as the other tools: cooked text out, "ERROR: ..." on
failure. Capturing is SLOW (tile streaming per block is tens of seconds);
multi-block sweeps belong to the 8777 panel button or a Python loop, not one
MCP call.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from mcp_server.bridge import BridgeError

_seq = 0


def _rid(tag: str) -> str:
    global _seq
    _seq += 1
    return "mcp_aerial_{}_{}".format(tag, _seq)


def _cook(data: Dict[str, Any]) -> str:
    lines: List[str] = []
    shots = data.get("shots") or []
    for s in shots[:24]:
        loc = " block={}".format(s["block"]) if s.get("block") else ""
        lines.append("  {}{} depth={} -> {}".format(
            s.get("name"), loc, s.get("depth"), s.get("path")))
    if len(shots) > 24:
        lines.append("  ... +{} more".format(len(shots) - 24))
    for w in (data.get("warnings") or [])[:8]:
        lines.append("  WARN {}".format(w))
    for e in (data.get("errors") or [])[:8]:
        lines.append("  ERROR {}".format(e))
    head = "aerial_capture {}: {} shot(s), {} tile(s) loaded, {:.1f}s".format(
        data.get("status"), len(shots), data.get("tiles_loaded") or 0,
        float(data.get("seconds") or 0.0))
    return "\n".join([head] + lines)


def register(mcp, server) -> None:
    """server: the mcp_server.server module (holds the shared FileBridge)."""

    @mcp.tool()
    def aerial_capture(mode: str = "block",
                       blocks: Optional[List[List[int]]] = None,
                       block_names: Optional[List[str]] = None,
                       levels: Optional[List[str]] = None,
                       positions: Optional[List[List[float]]] = None,
                       ortho_size_m: float = 0.0,
                       out_dir: str = "",
                       depth: int = 0,
                       resolution: int = 2048,
                       export_size: int = 0,
                       camera_z_m: float = 0.0,
                       light_boost: float = 10.0,
                       load_tiles: bool = True,
                       merge_manifest: bool = False,
                       timeout_s: float = 600.0) -> str:
        """neuromap: AERIAL TOP-DOWN capture (航拍图) - shoot orthographic
        top-down images of the world with a transient SceneCapture2D. This is
        NeuroMap's native port of LegacyLevelEditor's LegacyMapCapturer; no
        LegacyEditor assets are read.

        WHEN TO USE ME:
        - A 8777-panel basemap block has no image (LegacyEditor never captured it):
          mode="block", block_names=["Heightmap_x01_y7"], merge_manifest=True,
          export_size=512, out_dir=<Saved/NeuroMap/basemaps/<world>>.
        - A special (non-grid) map needs its top view: mode="level".
        - An arbitrary spot needs a top-down shot: mode="pos".

        mode="block" needs blocks=[[5,5],...] (signed indices) OR block_names
        (Heightmap_xN_yM; the leading-zero-means-negative encoding is decoded
        here). Tile streaming per block is tens of seconds - pass a handful of
        blocks per call, not the whole map (for a sweep use the 8777 panel's
        航拍补采 button, which loops and logs progress).

        out_dir is required (absolute). export_size>0 box-downsamples before
        encoding (512 = the basemap contract; 0 = keep `resolution`).
        """
        if not out_dir:
            return "ERROR: out_dir is required (absolute path)"

        query: Dict[str, Any] = {
            "op": "aerial_capture", "mode": mode, "out_dir": out_dir,
            "depth": int(depth), "resolution": int(resolution),
            "export_size": int(export_size),
            "camera_z_m": float(camera_z_m), "light_boost": float(light_boost),
            "load_tiles": bool(load_tiles), "merge_manifest": bool(merge_manifest),
        }
        if mode == "block":
            idx: List[List[int]] = [list(map(int, b)) for b in (blocks or [])]
            for name in (block_names or []):
                # decode_block handles the leading-zero negative encoding.
                from vector_atlas.legacy_coords import decode_block
                d = decode_block(str(name))
                if d is None:
                    return "ERROR: not a block name: {}".format(name)
                idx.append([d[0], d[1]])
            if not idx:
                return "ERROR: mode=block needs blocks=[[x,y],...] or block_names=[...]"
            query["blocks"] = idx
        elif mode == "level":
            names = [str(n) for n in (levels or []) if str(n).strip()]
            if not names:
                return "ERROR: mode=level needs levels=[name,...]"
            query["levels"] = names
        elif mode == "pos":
            if not positions or ortho_size_m <= 0:
                return "ERROR: mode=pos needs positions=[[x,y(,z)]m,...] and ortho_size_m"
            query["positions"] = [list(map(float, p)) for p in positions]
            query["ortho_size_m"] = float(ortho_size_m)
        else:
            return "ERROR: unknown mode '{}' (block|level|pos)".format(mode)

        try:
            data = server._bridge.request(query, _rid(mode), timeout=float(timeout_s))
        except BridgeError as e:
            return "ERROR: aerial_capture bridge failed: {}".format(e)
        if data.get("status") == "error" and not (data.get("shots") or []):
            errs = data.get("errors") or [data.get("error", "unknown")]
            return "ERROR: aerial_capture: " + "; ".join(str(x) for x in errs)
        return _cook(data)
