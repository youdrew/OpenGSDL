"""Registration boundary for viewport and pose capture."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from gsdl import viewblocks as vb
from gsdl.viewblocks import Camera
from mcp_server import image_return, viewkit
from mcp_server.bridge import BridgeError
from mcp_server.vision_capture import (
    VIEW_MODES,
    _append_tile_note,
    _append_xray_notes,
    _bearing_to_ue_yaw,
    _keep,
    _next_id,
    _views,
    annotate_mode_of,
    raw_capture,
)

try:
    from mcp.server.fastmcp import Image as MCPImage
except ImportError:
    MCPImage = None


def register(
    mcp, server, _region_extent, _region_entry_for, _rays,
    prune_captures,
) -> None:
    @mcp.tool()
    def capture_view(width: int = 1280, annotate: Any = "auto",
                     targets: Optional[List[str]] = None,
                     with_image: bool = False,
                     max_dim: int = 768,
                     image_quality: int = 80,
                     pose: Optional[List[float]] = None,
                     region: Optional[str] = None,
                     xray: bool = False,
                     xray_target: Optional[List[float]] = None,
                     xray_bound: Optional[List[float]] = None,
                     xray_keep: Optional[List[str]] = None,
                     canonical: bool = False,
                     view_mode: str = "lit",
                     max_labels: int = viewkit.MAX_LABELS) -> Any:
        """neuromap: screenshot the ACTIVE editor viewport (or pose=[x,y,z,
        bearing,pitch], meters/compass-degrees) -> GSDL view block: camera pose
        + which known subjects are in frame.
        Viewport shots render in GAME VIEW (no editor
        icons/gizmos) and carry a per-pixel hit-proxy mask: `sees` cov/screen/
        box are MEASURED (visible pixels, occlusion applied) and fully occluded
        subjects are named instead of listed; pose shots have no mask and fall
        back to AABB projection (~). `sees` lists the biggest subjects,
        `sees_far` the distant/small ones (one entry per asset guaranteed, so
        landmarks survive). Labels come from the LARGEST cached region covering
        the camera - describe a wide region first for full coverage.
        with_image=true attaches an image (auto-compressed to a <=max_dim px
        JPEG, quality=image_quality; defaults 768/80) - leave it off when the
        GSDL text above already answers the question, raise max_dim/
        image_quality only when you truly need more pixels. Pixel coords in
        capture space.

        annotate picks WHICH QUESTION the image answers - they need different
        drawings, so asking for both at once gets you neither:
          "focus"  - "WHERE IS X IN THIS FRAME?" Points the editor at your
                     targets; the cyan box hugs the target's VISIBLE pixels
                     (from the mask), other subjects stay unboxed (count
                     badged). Adds a `focus` block with the target's screen
                     box, above `sees` - so a small near target is not buried
                     under background walls that saturate coverage.
          "layout" - "WHAT IS THE LAYOUT OF THIS FRAME?" The scene blended
                     with the id-colour mask (one colour = one actor, visible
                     pixels only) + tags at the top subjects' mask centroids
                     with measured coverage. No mask -> no overlay, said
                     plainly (the old AABB box collage is retired).
          "auto"   - (default) focus when something is selected/targeted,
                     otherwise layout.
          "off"    - raw shot, nothing drawn.
        targets=["SM_Chest", "BP_Lamp"] selects those actors first (same names
        select_actors takes: actor name, outliner label, or asset short/wildcard)
        - that IS what puts the outline in the pixels. Omit targets to keep the
        current selection (focus_on_asset/select_actors set it). Unknown annotate
        values are a hard error, never a silent fallback.

        xray=true films THROUGH walls: it temporarily hides the geometry
        between the camera and the reveal target, shoots, and restores it
        (reversible, editor state untouched afterwards). The target defaults to
        the current selection - so `focus_on_asset(x)` then
        `capture_view(xray=true)` reveals an enclosed target (the cave-chest
        case). Override with xray_target=[x,y,z] (+ optional xray_bound=[a,b,c]
        size in m for corner probing, xray_keep=["actorName"] to never hide).
        The response lists what was hidden so you can reconcile it with `sees`.
        canonical=true strips the non-deterministic post effects (fog, volumetric
        light, bloom, depth-of-field, vignette, lens flare, motion blur) and locks
        exposure (no auto brighten/darken). Use it for a REPRODUCIBLE shot - to
        compare two views by eye, to feed a stable image to a vision model, or to
        rescue a pitch-black cave where auto-exposure crushed everything. It is
        restored right after (viewport untouched).
        view_mode picks the render channel: "lit" (default, the normal shot),
        "unlit" (pure base colour, zero light dependence - read mesh shapes in a
        pitch-black cave), "wireframe" (topology only - the crispest geometry
        read in the dark). Non-lit modes imply canonical and are restored right
        after; unknown modes are a hard error, never a silent fallback."""
        try:
            vm = str(view_mode or "lit").strip().lower()
            if vm not in VIEW_MODES:
                return ("ERROR: view_mode must be one of [lit, unlit, wireframe]; "
                        f"got {view_mode!r} (no silent fallback).")
            mode = annotate_mode_of(annotate)
            if mode is None:
                return ("ERROR: annotate must be one of "
                        "[auto, off, focus, layout]; got "
                        f"{annotate!r} (no silent fallback). focus = where is my "
                        "target (engine outline); layout = what is the whole "
                        "frame (AABB boxes ~).")
            vid = _next_id("view", "V")
            wire_pose: Optional[List[float]] = None
            if pose:
                if len(pose) < 5:
                    # R12-04 改动 C：`needs [` 这一类拒绝要带一条能跑的调用。
                    # 这里最常见的真实意图是「就拍当前视角」——那条一个参数都不用，
                    # 而它恰恰是 G02 那一轮该做却没做的动作。补的样例把短了的 pose
                    # 原样回显，让模型看清自己缺了哪几位。
                    return ("ERROR: pose needs [x, y, z, bearing, pitch] "
                            f"(meters, compass deg); you passed {len(pose)} value(s) "
                            f"{[float(v) for v in pose]}."
                            "\n  e.g. capture_view()   <- copy this line, it films the "
                            "camera where it stands (no pose needed)")
                wire_pose = [float(pose[0]), float(pose[1]), float(pose[2]),
                             _bearing_to_ue_yaw(float(pose[3])), float(pose[4])]
            extra: Dict[str, Any] = {}
            if xray:
                extra["xray"] = True
                if xray_target and len(xray_target) >= 3:
                    extra["xray_target"] = [float(xray_target[0]), float(xray_target[1]),
                                            float(xray_target[2])]
                if xray_bound and len(xray_bound) >= 3:
                    extra["xray_bound"] = [float(xray_bound[0]), float(xray_bound[1]),
                                           float(xray_bound[2])]
                if xray_keep:
                    extra["xray_keep"] = [str(k) for k in xray_keep]

            # targets -> point the editor BEFORE the shot. op=select is what puts
            # the native outline into the pixels, so this must precede the
            # capture; it also feeds `selected` back on the capture wire.
            select_note: Optional[str] = None
            names = [str(t).strip() for t in (targets or []) if str(t).strip()]
            if names:
                try:
                    sdata = server._bridge.request(
                        {"op": "select", "names": names, "append": False,
                         "limit": 1, "apply": True}, vid)
                    if sdata.get("status") != "ok":
                        select_note = (f"targets: select failed ({sdata.get('error', '?')}) "
                                       "- shot uses the existing selection instead")
                    else:
                        hit = [str(a.get("label") or a.get("actor"))
                               for a in (sdata.get("actors") or [])]
                        miss = [str(m) for m in (sdata.get("not_found") or [])]
                        select_note = ("targets: selected " + (", ".join(hit) if hit else "nothing"))
                        if miss:
                            select_note += (f"; NOT found: {', '.join(miss)} - these are "
                                            "asset/actor names, not describe_region's "
                                            "snake_case display names (find_by_class or "
                                            "search_subjects resolves them)")
                except BridgeError as e:
                    select_note = (f"targets: select failed ({e}) - shot uses the "
                                   "existing selection instead")

            if wire_pose is None:
                # per-pixel truth channel: the editor renders its click-selection
                # buffer once more (~14 ms measured) and reports every visible
                # actor's pixel count / tight box / centroid. This is what turns
                # sees/focus from AABB guesses (~) into measured visibility, and
                # what the layout overlay is drawn from. Viewport path only -
                # a transient scene capture has no hit proxies.
                extra["hitmask"] = True
                if mode == "focus" or targets:
                    # game view drops the editor selection outline; a focus shot
                    # wants it back IN the pixels - the engine outline is the
                    # target's true silhouette (v1.5 `outline`).
                    extra["outline"] = True
            data = raw_capture(server, vid, width=int(width), canonical=canonical,
                               view_mode=vm, pose=wire_pose, extra=extra)

            cam = Camera.from_wire(data.get("camera") or {})
            image_path = data.get("image_path", "")
            source = data.get("source", "viewport")

            rid, entry, notes = _region_entry_for(cam, region)
            _append_xray_notes(notes, data)
            # R12-07 改动 1：G02 判分口径就是「拍的是不是限定的那几块地」，而
            # R12-06 的 G02 自称拍到 4_4、实际相机在 2_3 —— 它拿 tile bbox 现推的。
            # 相机位是本来就在打印的坐标，这里只把归属算出来说清楚。
            # 触发判据：相机确实落在已验证网格的世界里（别的世界一个字不说）。
            _append_tile_note(notes, cam)
            if data.get("view_mode"):
                notes.append(f"view_mode: {data['view_mode']} - diagnostic render "
                             "(reads geometry/base colour, NOT what the lit scene "
                             "looks like; colours/mood are not comparable to lit)")
                if data.get("view_mode_note"):
                    notes.append("view_mode: " + str(data["view_mode_note"]))
            if data.get("canonical"):
                notes.append("canonical: atmospherics off + exposure locked "
                             "(reproducible shot; not what the editor viewport shows)")
            seen: List[vb.SeenSubject] = []
            far: List[vb.SeenSubject] = []
            dropped = 0
            if entry is not None:
                seen, far, dropped = vb.view_inventory(cam, entry["org"])

            # deixis pointer -> annotation priority: map the editor selection
            # (actor labels + asset shorts from the wire) onto in-frame subject
            # names so the annotator can promote the focused target (L3 fix).
            focus_names: List[str] = []
            sel_tokens = data.get("selected") or []
            if sel_tokens and entry is not None and (seen or far):
                focus_names = vb.match_selected_subjects(
                    [str(t) for t in sel_tokens],
                    [v.name for v in seen] + [v.name for v in far],
                    entry["org"])

            # hit-proxy mask -> measured sees/focus. Join happens per subject
            # (asset short + nearest member), THEN the lists re-rank by real
            # visible coverage: envelope ghosts drop out by owning 0 pixels.
            hm = data.get("hitmask") if isinstance(data.get("hitmask"), dict) else None
            mask_stats: Dict[str, Dict[str, float]] = {}
            measured_names: "set[str]" = set()
            occluded_names: List[str] = []
            ground: List[vb.GroundSurface] = []
            if hm and hm.get("note"):
                notes.append("hitmask: " + str(hm["note"]))
                hm = None
            if hm:
                # Ground is read straight off the mask and needs no region: it
                # is not a clustered subject, so a shot with no cached region
                # still reports what it is standing on.
                ground = vb.ground_surfaces(hm)
            if hm and entry is not None and (seen or far):
                mask_stats, mask_total = vb.mask_subject_stats(hm, entry["org"])
                if mask_stats:
                    seen, far, dropped, occluded_names, measured_names = vb.apply_mask(
                        seen, far, mask_stats, mask_total)

            if select_note:
                notes.append(select_note)
            if mode == "auto":
                mode = "focus" if focus_names else "layout"
            if mode == "focus" and not focus_names and not sel_tokens:
                notes.append(
                    "focus: nothing is selected - no focus box drawn. Pass "
                    'targets=["<asset or actor>"], or select_actors/focus_on_asset '
                    'first; annotate="layout" boxes the whole frame instead')
            elif mode == "focus" and not focus_names:
                # Selected but unmatched is NOT "no target" - it is the answer to
                # "where is it in frame": nowhere. Saying "nothing is selected"
                # here would send the model off to re-select what it already has.
                who = ", ".join(str(t) for t in sel_tokens[:3])
                notes.append(
                    f"focus: {who} IS selected, but no subject in this frame matches "
                    "it - so the answer to \"where is it in this shot\" is: it is not "
                    "in it (out of frame / behind the camera, or outside the cached "
                    "region). `sees` below is what IS in frame; focus_on_asset() aims "
                    "the camera at your target")
            elif mode == "focus" and source != "viewport":
                notes.append(
                    f"focus: this shot came from the {source} path (pose=...), which "
                    "renders neither the editor selection outline nor a hit-proxy "
                    "mask - no highlight is possible here. Omit pose to shoot the "
                    "ACTIVE viewport")

            if (mode == "focus" and focus_names and occluded_names
                    and all(n in occluded_names for n in focus_names)):
                notes.append(
                    "focus: your target IS selected and its envelope projects into "
                    "this frame, but it owns 0 visible pixels here (mask-measured) - "
                    "fully occluded, or only its empty envelope was in frame. "
                    "xray=true sees through blockers; focus_on_asset() re-aims "
                    "the camera")

            annotated: Optional[str] = None
            caption: Optional[str] = None
            if mode == "focus" and focus_names:
                # No boxes, not even mask-tight ones - a box around a scattered
                # cluster is still mostly air. The highlight IS the pixels: the
                # engine outline is already in the shot (wire `outline`), and
                # the renderer dims everything that is not the target. Several
                # targets get distinguishable tints; beyond the palette, shoot
                # them separately.
                # Derive from the stamped on-disk name, NOT the bare vid -
                # vid-named siblings would collide across MCP restarts.
                stem = Path(image_path).stem
                out = str(Path(image_path).with_name(f"{stem}_annotated.png"))
                mask_img = str(hm.get("image") or "") if hm else ""
                ftargets = []
                if mask_img and mask_stats:
                    fset = {str(n) for n in focus_names}
                    colours_of: Dict[str, List[Tuple[int, int, int]]] = {}
                    by_asset = vb.mask_assets_of(entry["org"]) if entry else {}
                    for r in (hm.get("actors") or []):
                        subj = vb.mask_row_subject(r, by_asset)
                        cs = str(r.get("color") or "")
                        if (subj is None or subj.name not in fset
                                or len(cs) != 7 or not cs.startswith("#")):
                            continue
                        colours_of.setdefault(subj.name, []).append(
                            (int(cs[1:3], 16), int(cs[3:5], 16), int(cs[5:7], 16)))
                    for name in focus_names:
                        st = mask_stats.get(name)
                        if st is not None and colours_of.get(name):
                            ftargets.append((name, colours_of[name],
                                             st["cx"], st["cy"]))
                if len(ftargets) > len(viewkit.FOCUS_TINTS):
                    notes.append(
                        f"focus: {len(ftargets)} targets but only "
                        f"{len(viewkit.FOCUS_TINTS)} distinguishable highlight "
                        "colours - highlighted the first "
                        f"{len(viewkit.FOCUS_TINTS)}; shoot the rest separately")
                    ftargets = ftargets[:len(viewkit.FOCUS_TINTS)]
                info = (viewkit.focus_highlight(
                    image_path, mask_img, out,
                    target_width=min(int(width), cam.width),
                    targets=ftargets,
                    others_in_frame=len(seen) + len(far) - len(ftargets))
                    if ftargets else None)
                if info is not None:
                    annotated = out
                    caption = ("annotated: target at full brightness (engine "
                               "outline included), everything else dimmed - the "
                               "highlight is the target's own visible pixels"
                               if info.get("mode") == "spotlight" else
                               "annotated: each target washed in its own colour "
                               "(visible pixels, occlusion applied), everything "
                               "else dimmed")
                    left = len(seen) + len(far) - int(info.get("labeled", 0) or 0)
                    notes.append(
                        f"focus: highlighted {info.get('labeled', 0)} target(s)"
                        + (f"; {left} other in-frame subjects dimmed "
                           '(annotate="layout" shows the whole frame)'
                           if left > 0 else ""))
                elif focus_names and not (mask_img and mask_stats):
                    notes.append(
                        "focus: no hit-proxy mask on this shot - nothing drawn; "
                        "if the editor rendered a selection outline it is "
                        "already in the raw pixels")
                elif ftargets and not viewkit.PIL_OK:
                    notes.append("pillow not installed - annotation skipped "
                                 "(pip install pillow into Python/.venv)")
            elif mode == "layout":
                # The layout answer is the per-pixel mask, not boxes: the old
                # AABB collage (~38 mostly-air rectangles stacked over the
                # scene) is retired. Scene blended with the id mask + a few
                # measured-coverage tags; `sees` carries the numbers.
                mask_img = str(hm.get("image") or "") if hm else ""
                if mask_img and mask_stats:
                    stem = Path(image_path).stem
                    out = str(Path(image_path).with_name(f"{stem}_layout.png"))
                    tags = [(v.name, v.cov,
                             mask_stats[v.name]["cx"], mask_stats[v.name]["cy"])
                            for v in seen if v.name in mask_stats]
                    info = viewkit.layout_overlay(
                        image_path, mask_img, out,
                        target_width=min(int(width), cam.width),
                        labels=tags, max_labels=max(1, int(max_labels)))
                    if info is not None:
                        annotated = out
                        caption = ("layout: scene blended with the per-pixel id mask "
                                   "- one colour = one actor, visible pixels only "
                                   "(occlusion applied); tags mark the top subjects "
                                   "by measured coverage")
                        if info.get("skipped"):
                            notes.append(
                                f"layout: {info['labeled']} tags placed, "
                                f"{info['skipped']} skipped (would overlap) - the "
                                "colours already carry the full segmentation; "
                                "`sees` below lists the measured numbers")
                    elif not viewkit.PIL_OK:
                        notes.append("pillow not installed - annotation skipped "
                                     "(pip install pillow into Python/.venv)")
                elif seen or far:
                    notes.append(
                        "layout: no hit-proxy mask on this shot (pose path, or the "
                        "editor predates capture v1.3) - overlay not drawn; `sees` "
                        "below is projection-only (~)")

            text = vb.build_view_block(vid, cam, image_path, annotated, seen,
                                       rid, source, notes,
                                       secondary=far, dropped=dropped,
                                       region_extent=_region_extent(entry),
                                       focus_names=focus_names if mode == "focus" else (),
                                       annotate_caption=caption,
                                       measured_names=measured_names,
                                       occluded_names=occluded_names,
                                       ground=ground)
            # the wire hitmask (or None) rides along so query_view
            # can answer about THIS frame from its own per-pixel mask later -
            # same coordinate space, no re-capture, no camera drift.
            _keep(_views, vid, {"camera": cam, "image_path": image_path,
                                "annotated": annotated, "region_id": rid,
                                "hitmask": hm})
            # --- 本地 VLM sidecar：给画面加自然语言 caption（增强项，失败则字段缺失）---
            # 让无视觉能力的 LLM 也能"看懂"截图；sidecar 是独立进程（默认
            # 127.0.0.1:8767），MCP server 不沾 torch。任何失败都降级为 caption 字段
            # 不出现（不是空串），老 GSDL 契约零变化（I1/I3）。
            # actors 走 A-only（喂清单抑制幻觉）；filter_actors 先剔天空/地形环境层。
            # 默认 Qwen2-VL-2B（延迟 4-8s）；见 research/vision-sidecar/BENCHMARK.md。
            try:
                from mcp_server.sidecar_client import call_sidecar, filter_actors
                # gate: AI Capabilities drawer 的"允许画面描述"开关 (NeuroMap.AllowVlmCaption)。
                # bridge 每次 response stamp neuromap_mode="streaming=.. select=.. caption=on/off"；
                # caption=off -> 用户关了，跳过 sidecar (caption 字段缺失，降级非报错)。
                if "caption=off" not in str(data.get("neuromap_mode", "")):
                    _cap_actors = filter_actors(seen, far) if (seen or far) else []
                    _cap = call_sidecar(image_path, actors=_cap_actors)
                    if _cap and _cap.get("caption"):
                        text = vb.append_caption(
                            text, _cap["caption"],
                            model=_cap.get("model", "unknown"),
                            latency_ms=_cap.get("latency_ms"))
            except Exception as _cap_err:
                # sidecar 是增强项，任何异常（含 import 失败）都不影响 capture_view 主流程
                logging.getLogger("capture_view").debug(
                    "sidecar caption skipped: %s", _cap_err)
            if with_image:
                src = annotated or image_path
                return image_return.result(text, src, int(max_dim),
                                           int(image_quality), MCPImage)
            return text
        except (BridgeError, ValueError, OSError) as e:
            return f"ERROR: {e}"

    # -------------------------------------------------------------- query_view
