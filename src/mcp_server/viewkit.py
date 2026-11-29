"""Pillow-backed helpers for the vision tools: annotated captures, colorized
id masks, and the V3 *baseline* reference-image skyline extractor.

Everything degrades gracefully when Pillow is missing (PIL_OK False): the
tools then return text-only results with a note, never an exception.
"""

from __future__ import annotations

import io
import math
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

try:
    from PIL import Image, ImageDraw, ImageFont
    PIL_OK = True
except ImportError:  # pragma: no cover - environment without pillow
    PIL_OK = False

# readable-on-anything label palette (dark text boxes get light fills)
_PALETTE = [
    (255, 99, 71), (65, 105, 225), (60, 179, 113), (255, 165, 0),
    (186, 85, 211), (0, 206, 209), (255, 215, 0), (250, 128, 114),
    (154, 205, 50), (100, 149, 237), (255, 105, 180), (144, 238, 144),
    (255, 140, 0), (135, 206, 250),
]


def color_for(i: int) -> Tuple[int, int, int]:
    return _PALETTE[i % len(_PALETTE)]


FOCUS_COLOR = (0, 255, 255)      # cyan - reserved for the selected target
MAX_LABELS = 12                  # layout tags beyond this are skipped


def _load_fonts():
    """(focus_font, normal_font) - arial when available (Windows), default
    bitmap font otherwise. The focus label is ~1.5x the normal size."""
    try:
        return (ImageFont.truetype("arial.ttf", 15),
                ImageFont.truetype("arial.ttf", 10))
    except OSError:
        f = ImageFont.load_default()
        return f, f


# distinguishable highlight tints for multi-target focus (cyan first - the
# historic focus colour); beyond this many targets, shoot separately.
FOCUS_TINTS = [
    (0, 255, 255), (255, 0, 255), (255, 230, 0),
    (0, 255, 96), (255, 128, 0), (64, 128, 255),
]


def _colour_selection(mask: "Image.Image",
                      colours: Sequence[Tuple[int, int, int]]) -> "Image.Image":
    """L-mode selection: 255 where the id mask equals ANY of the colours.
    Channel-exact match (no luminance folding), PIL C ops only."""
    from PIL import ImageChops
    sel = Image.new("L", mask.size, 0)
    for c in colours:
        diff = ImageChops.difference(mask, Image.new("RGB", mask.size, tuple(c)))
        m = None
        for band in diff.split():
            b = band.point(lambda v: 255 if v == 0 else 0)
            m = b if m is None else ImageChops.multiply(m, b)
        if m is not None:
            sel = ImageChops.lighter(sel, m)
    return sel


def focus_highlight(image_path: str, mask_path: str, out_path: str,
                    target_width: int,
                    targets: Sequence[Tuple[str, Sequence[Tuple[int, int, int]],
                                            float, float]],
                    others_in_frame: int = 0) -> Optional[Dict[str, object]]:
    """capture_view's `focus` renderer: HIGHLIGHT the target, draw no boxes.
    (Boxes - even mask-tight ones - read as envelopes on scattered clusters;
    per-pixel selection is the honest shape, so the pixels themselves carry
    the answer.)

    Everything that is not a target is dimmed; target pixels (from the
    hit-proxy id mask) stay at full brightness. One target = no tint (the
    engine selection outline in the pixels + the spotlight is the highlight).
    Several targets = each gets its own FOCUS_TINTS colour wash so they stay
    distinguishable. A small label sits at each target's mask centroid.

    targets: (name, [id-mask rgb colours], centroid_x, centroid_y) in ORIGINAL
    capture pixels. Returns {"size", "labeled", "mode"} or None without
    Pillow / readable images."""
    if not PIL_OK or not targets:
        return None
    try:
        img = Image.open(image_path).convert("RGB")
        mask = Image.open(mask_path).convert("RGB")
    except OSError:
        return None
    if mask.size != img.size:
        mask = mask.resize(img.size, Image.NEAREST)

    dimmed = img.point(lambda v: int(v * 0.42))
    single = len(targets) == 1
    out = dimmed
    for i, (_name, colours, _cx, _cy) in enumerate(targets):
        sel = _colour_selection(mask, [tuple(c) for c in colours])
        if single:
            layer = img                                   # full brightness
        else:
            tint = Image.new("RGB", img.size, FOCUS_TINTS[i % len(FOCUS_TINTS)])
            layer = Image.blend(img, tint, 0.40)
        out = Image.composite(layer, out, sel)

    w0, h0 = out.size
    scale = min(1.0, target_width / float(w0)) if w0 > 0 else 1.0
    if scale < 1.0:
        out = out.resize((max(1, int(w0 * scale)), max(1, int(h0 * scale))),
                         Image.LANCZOS)
    W, H = out.size
    draw = ImageDraw.Draw(out)
    focus_font, font = _load_fonts()
    labeled = 0
    for i, (name, _colours, cx, cy) in enumerate(targets):
        tint = FOCUS_COLOR if single else FOCUS_TINTS[i % len(FOCUS_TINTS)]
        label = f" {name} "
        lh = 17
        tw = draw.textlength(label, font=focus_font)
        tx = min(max(0.0, cx * scale - tw / 2.0), max(0.0, W - tw))
        ty = min(max(0.0, cy * scale - lh - 6.0), max(0.0, H - lh))
        draw.rectangle([tx, ty, tx + tw, ty + lh], fill=tint)
        draw.text((tx, ty + 1), label, fill=(0, 0, 0), font=focus_font)
        labeled += 1
    if others_in_frame > 0:
        badge = (f" focus: {labeled} highlighted, {others_in_frame} others "
                 "in frame dimmed ")
        tw = draw.textlength(badge, font=font)
        bx, by = max(0.0, W - tw - 6), max(0.0, H - 16)
        draw.rectangle([bx, by, bx + tw, by + 13], fill=(30, 30, 30))
        draw.text((bx, by + 1), badge, fill=(255, 255, 255), font=font)
    out.save(out_path, "PNG")
    return {"size": out.size, "labeled": labeled,
            "mode": "spotlight" if single else "tint"}


def layout_overlay(image_path: str, mask_path: str, out_path: str,
                   target_width: int,
                   labels: Sequence[Tuple[str, float, float, float]],
                   max_labels: int = MAX_LABELS) -> Optional[Dict[str, object]]:
    """capture_view's `layout` renderer: the shot blended with the per-pixel
    hit-proxy id mask (one colour = one actor, visible pixels only, occlusion
    already applied by the renderer), plus "name pct%" tags at the mask
    centroids of the top subjects. This replaces the retired AABB collage -
    the colours ARE the segmentation, so a tag that would collide with an
    already-placed tag is skipped (counted), never stacked.

    labels: (name, cov 0..1, cx, cy) in ORIGINAL capture pixels, importance-
    ordered. Returns {"size", "labeled", "skipped"} or None without Pillow."""
    if not PIL_OK:
        return None
    try:
        img = Image.open(image_path).convert("RGB")
        mask = Image.open(mask_path).convert("RGB")
    except OSError:
        return None
    if mask.size != img.size:
        mask = mask.resize(img.size, Image.NEAREST)
    w0, h0 = img.size
    scale = min(1.0, target_width / float(w0)) if w0 > 0 else 1.0
    if scale < 1.0:
        size = (max(1, int(w0 * scale)), max(1, int(h0 * scale)))
        img = img.resize(size, Image.LANCZOS)
        mask = mask.resize(size, Image.NEAREST)
    img = Image.blend(img, mask, 0.45)
    W, H = img.size
    draw = ImageDraw.Draw(img)
    _, font = _load_fonts()
    placed: List[Tuple[float, float, float, float]] = []
    labeled = skipped = 0
    for name, cov, cx, cy in list(labels)[:max(1, int(max_labels))]:
        label = f" {name} {cov * 100:.1f}% "
        tw = draw.textlength(label, font=font)
        tx = min(max(0.0, cx * scale - tw / 2.0), max(0.0, W - tw))
        ty = min(max(0.0, cy * scale - 6.0), max(0.0, H - 12))
        rect = (tx, ty, tx + tw, ty + 12)
        if any(rect[0] < p[2] and p[0] < rect[2] and rect[1] < p[3] and p[1] < rect[3]
               for p in placed):
            skipped += 1
            continue
        draw.rectangle(list(rect), fill=(20, 20, 20))
        draw.text((tx, ty + 1), label, fill=(255, 255, 255), font=font)
        placed.append(rect)
        labeled += 1
    img.save(out_path, "PNG")
    return {"size": img.size, "labeled": labeled, "skipped": skipped}


def colorize_mask(labels: List[List[Optional[str]]], out_path: str,
                  cell_px: int = 8) -> Optional[Dict[str, str]]:
    """Grid of subject labels -> palette PNG + {label: #rrggbb} legend.
    None cells = sky/no-hit -> near-black."""
    if not PIL_OK or not labels:
        return None
    order: List[str] = []
    for row in labels:
        for v in row:
            if v is not None and v not in order:
                order.append(v)
    legend = {name: "#%02x%02x%02x" % color_for(i) for i, name in enumerate(order)}
    rows, cols = len(labels), len(labels[0])
    img = Image.new("RGB", (cols, rows), (12, 12, 16))
    px = img.load()
    for r in range(rows):
        for c in range(cols):
            v = labels[r][c]
            if v is not None:
                px[c, r] = color_for(order.index(v))
    img = img.resize((cols * cell_px, rows * cell_px), Image.NEAREST)
    img.save(out_path, "PNG")
    return legend


# ----------------------------------------------- hit-proxy mask PNG readers

def mask_pixel_colors(mask_path: str, points: Sequence[Tuple[int, int]]
                      ) -> Optional[List[Optional[Tuple[int, int, int]]]]:
    """Sample the id-colour hitmask PNG at capture-space pixels. Out-of-frame
    points come back as None entries. Returns None (whole call) when Pillow is
    missing or the file cannot be read - callers fall back to rays."""
    if not PIL_OK:
        return None
    try:
        img = Image.open(mask_path).convert("RGB")
    except OSError:
        return None
    w, h = img.size
    px = img.load()
    out: List[Optional[Tuple[int, int, int]]] = []
    for x, y in points:
        xi, yi = int(x), int(y)
        out.append(px[xi, yi] if 0 <= xi < w and 0 <= yi < h else None)
    return out


def mask_box_tally(mask_path: str, box: Tuple[float, float, float, float]
                   ) -> Optional[Tuple[Dict[Tuple[int, int, int], int], int]]:
    """Count id colours inside box=[x0,y0,x1,y1] (capture pixels, clamped to
    the frame) -> ({rgb: px}, px_in_box). EVERY pixel in the box is counted -
    exact shares, not a sample grid. None when Pillow/file is unavailable."""
    if not PIL_OK:
        return None
    try:
        img = Image.open(mask_path).convert("RGB")
    except OSError:
        return None
    w, h = img.size
    x0 = max(0, min(int(min(box[0], box[2])), w))
    y0 = max(0, min(int(min(box[1], box[3])), h))
    x1 = max(0, min(int(max(box[0], box[2])) + 1, w))
    y1 = max(0, min(int(max(box[1], box[3])) + 1, h))
    if x1 <= x0 or y1 <= y0:
        return {}, 0
    crop = img.crop((x0, y0, x1, y1))
    total = (x1 - x0) * (y1 - y0)
    colors = crop.getcolors(maxcolors=total) or []
    return {rgb: n for n, rgb in colors}, total


# ------------------------------------------------------- reference-image V3

def ref_skyline(image_path: str, columns: int = 96) -> Optional[List[Tuple[float, float]]]:
    """BASELINE horizon extractor for reference images (concept art, photos).

    Per column, walking down from the top, the boundary is the first row that
    breaks away from the running "sky" statistics (luminance mean/deviation)
    for a few consecutive rows. Crude but model-free; the V3 sidecar replaces
    this once a segmentation model is benchmarked in. Output is normalized
    [(x 0..1, elev 0..1), ...] - elev 1.0 = top of frame.
    """
    if not PIL_OK:
        return None
    try:
        img = Image.open(image_path).convert("L")
    except OSError:
        return None
    w = max(columns, 32)
    h = max(int(img.size[1] * (w / float(img.size[0]))), 32)
    img = img.resize((w, h), Image.LANCZOS)
    px = img.load()

    raw: List[float] = []
    for c in range(w):
        # seed sky stats from the top 8% of the column
        seed = [px[c, r] for r in range(max(2, h // 12))]
        mean = sum(seed) / len(seed)
        var = sum((v - mean) ** 2 for v in seed) / len(seed)
        sd = max(math.sqrt(var), 6.0)
        run = 0
        boundary = h - 1
        n = len(seed)
        for r in range(len(seed), h):
            v = px[c, r]
            if abs(v - mean) > 3.0 * sd + 10.0:
                run += 1
                if run >= 3:
                    boundary = r - run + 1
                    break
            else:
                run = 0
                # sky keeps updating slowly (gradients stay sky)
                mean = (mean * n + v) / (n + 1)
                n += 1
        raw.append(1.0 - boundary / float(h - 1))

    # 5-wide median smoothing knocks out single-column glitches
    smoothed: List[Tuple[float, float]] = []
    for c in range(w):
        lo, hi = max(0, c - 2), min(w, c + 3)
        win = sorted(raw[lo:hi])
        smoothed.append((c / float(w - 1), win[len(win) // 2]))
    # thin to the requested column count
    step = max(1, w // columns)
    return smoothed[::step]


# ----------------------------------------------------------- wire attachment

def wire_jpeg_bytes(image_path: str, max_dim: int = 768,
                    quality: int = 80) -> Optional[bytes]:
    """Shrink an on-disk PNG/JPEG for MCP wire attachment: resize so the
    longest side <= max_dim (skip if already smaller, aspect preserved),
    re-encode as JPEG at `quality`. The on-disk original is untouched - this
    only changes what rides the wire to the client. Returns None without
    Pillow / on read failure, so callers can fall back to attaching the
    original file."""
    if not PIL_OK:
        return None
    try:
        img = Image.open(image_path).convert("RGB")
    except OSError:
        return None
    w, h = img.size
    longest = max(w, h)
    if max_dim > 0 and longest > max_dim:
        scale = max_dim / float(longest)
        img = img.resize((max(1, round(w * scale)), max(1, round(h * scale))),
                         Image.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=max(1, min(int(quality), 95)))
    return buf.getvalue()
