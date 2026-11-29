"""Registration boundary for density scanning and camera-only flight."""

from __future__ import annotations

import time
from typing import Any, Dict, List, Optional

from gsdl.encoder import fnum
from mcp_server.bridge import BridgeError
from mcp_server.nav_camera import (
    FLY_WARN_FRAC,
    LOS_SAMPLES,
    _bearing_to_ue_yaw,
    _frac_of,
    look_at_to_yaw_pitch,
)
from mcp_server.nav_cooking import cook_fly_text, cook_scan_text
from mcp_server.nav_scope import (
    COVERAGE_WINDOW,
    _coverage_cache,
    coverage_from_scan,
)

FLY_TIMEOUT_S = 90.0
FIND_TIMEOUT_S = 60.0


def register(mcp, server, _next_id, _last_target) -> None:
    @mcp.tool()
    def scan_density(cell: float = 100.0, top_k: int = 5, max_tiles: int = 8,
                     world: str = "") -> str:
        """neuromap: find WHERE the content is before describing it - buckets
        every LOADED instance into an XY grid (cell m), returns top_k densest
        cells, plus the sublevel/tile roster of ONE world - which standard tiles
        (`<world>_<i>_<j>`) exist, which are loaded, which are not.
        `world` picks that world (e.g. "Heightmap_x2_y2"); the default is
        whichever world the camera is standing in. The roster is COMPLETE for
        that world (read from its level folder), while the project as a whole
        holds thousands of sublevels across many worlds, so scope the question
        to a world before counting anything. `max_tiles` only caps the extra
        per-tile bbox rows printed for fly_to/stream_tiles(center=...) - it does
        NOT cap the roster. Big-world bootstrap: scan_density -> stream_tiles
        the tiles you need -> describe_region."""
        try:
            sid = _next_id("scan", "S")
            # Always pull the server's full window (its own hard cap): the
            # roster is built from it, and `max_tiles` is a DISPLAY budget now.
            query = {"op": "scan", "cell": float(cell), "top_k": int(top_k),
                     "max_tiles": COVERAGE_WINDOW}
            data = server._bridge.request(query, sid)
            if data.get("status") != "ok":
                return f"ERROR: {data.get('error', 'scan failed')}"
            cov = None
            try:
                cov = coverage_from_scan(
                    data, getattr(server._bridge, "project_dir", None), str(world or ""))
                _coverage_cache.update(at=time.time(), data=cov)
            except (ValueError, KeyError, TypeError, OSError):
                cov = None
            scoped = f", world={world!r}" if world else ""
            return cook_scan_text(
                data, sid,
                f"scan_density(cell={fnum(cell)}m, top_k={int(top_k)}{scoped}) -> {sid}",
                cov=cov, world=str(world or ""), detail_tiles=int(max_tiles))
        except (BridgeError, ValueError) as e:
            return f"ERROR: {e}"
    @mcp.tool()
    def fly_to(coord: List[float], look_at: Optional[List[float]] = None,
               bearing: Optional[float] = None, pitch: Optional[float] = None) -> str:
        """Move the editor viewport camera to coord=[x,y,z] (meters, world
        frame; compass N=+Y, E=+X) AND aim it - a pure camera move, identical
        to dragging the editor camera by hand (no scene mutation, no tile
        loading). Aiming (pick one):
          look_at=[x,y,z] - point the camera straight at a world coordinate
                            (the ergonomic default: fly to a found subject and
                            actually SEE it, no trig by hand);
          bearing=deg     - compass heading to face (0=N, 90=E);
          pitch=deg       - + up. bearing/pitch override the look_at result, so
                            you can fine-tune. Omit all three (look_at=None) to
                            keep the current camera orientation.
        Pass look_at=None (Python null) to KEEP the current orientation.
        Common agent mistake: look_at=[] (empty list) does NOT mean "no aim"
        - an empty or too-short list is a malformed target and is REJECTED on
        purpose (never silent fallback); to keep the aim, use null, not [].
        Camera-only - returns in well under a second. It does NOT load World
        Composition tiles: if the target sits in an unloaded tile you'll see
        empty geometry until you stream_tiles it in. Use stream_tiles (not
        fly_to) to load content. When something was framed/selected earlier
        (focus_on_asset / select_actors), the output warns if the new pose
        cannot actually see it (cheap sight-line check, warn-only) - manual
        flights used to get zero occlusion feedback until after the capture."""
        try:
            if not coord or len(coord) < 3:
                # R12-04 改动 C：`needs [` 这一类畸形入参过去只说形状、不给样例。
                # 上一次 focus_on_asset / select_actors 框过的目标坐标就在手边，
                # 用它拼一条真能跑的调用；没有就给一条形状正确的通用样例。
                aim = (_last_target or {}).get("aim")
                ex = (f"[{fnum(aim[0])}, {fnum(aim[1])}, {fnum(aim[2])}]"
                      if aim and len(aim) >= 3 else "[-863.3, 1065.4, -63.8]")
                return ("ERROR: coord needs [x, y, z] in meters."
                        f"\n  e.g. fly_to(coord={ex}, look_at={ex})"
                        "   <- copy this line, it runs as is")
            # A given-but-malformed look_at is a caller mistake, not "keep
            # orientation" - reject it loudly (never silent fallback). Be
            # DIAGNOSTIC so the caller sees exactly what it passed and how to
            # fix it: an EMPTY list is the common "I meant no aim" mistake
            # (-> null), a short NON-empty list is a botched coord (-> 3 values).
            if look_at is not None and len(look_at) < 3:
                if len(look_at) == 0:
                    return ("ERROR: look_at got [] (an EMPTY list). An empty "
                            "list does NOT mean 'keep orientation' - that is "
                            "look_at=null (Python None). Empty/malformed aims "
                            "are rejected on purpose (never silent fallback). "
                            "Fix: pass look_at=null, or use bearing=/pitch= "
                            "for angle-only aim.")
                return (f"ERROR: look_at must be [x, y, z] (3 meters); you passed "
                        f"{len(look_at)} value(s) {list(look_at)}. To keep the "
                        f"current orientation use look_at=null, not a short list.")
            fid = _next_id("fly", "F")
            query: Dict[str, Any] = {
                "op": "fly_to",
                "coord": [float(coord[0]), float(coord[1]), float(coord[2])],
                "load_radius": 0.0,   # camera-only: skip the C++ tile-load phase
            }
            aim = ""
            if look_at is not None:
                yaw_ue, pitch_v = look_at_to_yaw_pitch(coord, look_at)
                query["yaw"] = yaw_ue
                query["pitch"] = pitch_v
                aim = (f" look_at [{fnum(look_at[0])}, {fnum(look_at[1])}, "
                       f"{fnum(look_at[2])}]m")
            if bearing is not None:               # explicit bearing wins over look_at
                query["yaw"] = _bearing_to_ue_yaw(float(bearing))
            if pitch is not None:                 # explicit pitch wins over look_at
                query["pitch"] = float(pitch)
            data = server._bridge.request(query, fid, timeout=FLY_TIMEOUT_S)
            if data.get("status") != "ok":
                return f"ERROR: {data.get('error', 'fly_to failed')}"
            # occlusion heads-up: one cheap los_ring from the new pose to the
            # last framed/selected target. Warn-only (manual flights stay free
            # to shoot scenery); silently skipped on an old DLL. This is the
            # feedback the 07-18 wall shot never got.
            warn = ""
            tgt = dict(_last_target)
            if tgt.get("aim"):
                lq: Dict[str, Any] = {
                    "op": "los_ring",
                    "target": [float(v) for v in tgt["aim"]],
                    "candidates": [[float(coord[0]), float(coord[1]),
                                    float(coord[2])]],
                    "samples": LOS_SAMPLES}
                if tgt.get("bound"):
                    lq["bound"] = [float(v) for v in tgt["bound"]]
                if tgt.get("actor"):
                    lq["ignore"] = [str(tgt["actor"])]
                try:
                    ldata = server._bridge.request(lq, fid, timeout=FIND_TIMEOUT_S)
                except BridgeError:
                    ldata = {}
                res_rows = (ldata.get("results") or []) \
                    if ldata.get("status") == "ok" else []
                if res_rows:
                    res = res_rows[0]
                    f = _frac_of(res) or 0.0
                    if f < FLY_WARN_FRAC:
                        rays = int(ldata.get("samples", 1) or 1)
                        who = tgt.get("label") or tgt.get("actor") or "target"
                        refr = tgt.get("actor") or tgt.get("label") or ""
                        warn = (f"selected {who}: only {int(round(f * rays))}/"
                                f"{rays} sight-lines clear from this pose "
                                f"(blocker: {res.get('blocker') or 'geometry'})"
                                f" - the shot may show the blocker; "
                                f"focus_on_asset({refr!r}) re-frames it")
            return cook_fly_text(
                data, fid,
                f"fly_to([{fnum(coord[0])}, {fnum(coord[1])}, {fnum(coord[2])}]m{aim}) -> {fid}",
                warn=warn)
        except (BridgeError, ValueError) as e:
            return f"ERROR: {e}"
