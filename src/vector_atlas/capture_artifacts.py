"""Backend-neutral capture artifact normalization.

Editor captures return a wire ``hitmask`` object whose subject array is named
``actors``.  The commandlet writes the same information to ``*_hp.json`` under
``rows``.  Everything after rendering should see one schema, otherwise fixes to
coverage, ownership, or truncation silently diverge between the two backends.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional


SKY_MAX_FRAC = 0.80
_SKY_KEYS = (
    "sky_sphere",
    "skysphere",
    "sky_dome",
    "skydome",
    "skybox",
    "sky_atmosphere",
    "skyatmosphere",
    "bp_sky",
)


@dataclass
class CaptureArtifact:
    """One rendered shot in DB units, independent of its render backend."""

    shot_id: str
    level_name: str
    source: str
    image_path: Path
    pose_x: float
    pose_y: float
    pose_z: float
    pitch: float
    yaw: float
    roll: float
    fov: float
    height_band: Optional[str] = None
    occluded: int = 0
    subjects: List[Dict[str, Any]] = field(default_factory=list)
    level_stats: Optional[List[Dict[str, Any]]] = None
    hitproxy_payload: Optional[Dict[str, Any]] = None
    anno_id: Optional[str] = None
    aim_x: Optional[float] = None
    aim_y: Optional[float] = None
    ground_offset: Optional[float] = None

    def __post_init__(self) -> None:
        self.image_path = Path(self.image_path)


@dataclass
class CaptureArtifactBatch:
    artifacts: List[CaptureArtifact] = field(default_factory=list)
    # Backends that stream artifacts into the canonical store no longer retain
    # every CaptureArtifact until execute() returns. Keep the successfully
    # parsed IDs so completeness checks do not depend on the in-memory list.
    completed_shot_ids: List[str] = field(default_factory=list)
    replace_auto_levels: List[str] = field(default_factory=list)
    replace_seed_levels: List[str] = field(default_factory=list)
    assets_by_level: Dict[str, List[Dict[str, Any]]] = field(
        default_factory=dict
    )
    terrain_by_level: Dict[str, Dict[str, Any]] = field(default_factory=dict)


def _non_negative_int(value: Any) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError, OverflowError):
        return 0


def normalize_subject_rows(
    rows: Iterable[Dict[str, Any]],
    px_total: Any = 0,
    limit: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """Copy subject rows and make pixel-derived coverage exact.

    ``frac`` is always recomputed from integer ``px / px_total`` whenever the
    renderer supplied a frame size.  This deliberately ignores legacy rounded
    fractions, keeping Editor and Commandlet ingestion byte-for-byte equivalent
    for coverage semantics.

    Terrain rows are named here for the same reason. The renderer emits ground
    as ``asset="terrain::<layer-code>"``; turning that into the word a human
    reads is not the Editor path's private business, and when it lived there
    the Commandlet path stored raw codes -- the same class of divergence the
    ``frac`` rule above exists to prevent. Every ingest path reaches the store
    through this function, so naming here is the one place no capture route
    can bypass.
    """
    frame_pixels = _non_negative_int(px_total)
    normalized: List[Dict[str, Any]] = []
    if limit is not None and int(limit) <= 0:
        return normalized
    if isinstance(rows, dict):
        candidates: Iterable[Any] = (rows,)
    elif isinstance(rows, (str, bytes)):
        candidates = ()
    else:
        candidates = rows or ()
    for source in candidates:
        if not isinstance(source, dict):
            continue
        row = dict(source)
        pixels = _non_negative_int(row.get("px"))
        row_total = frame_pixels or _non_negative_int(row.get("px_total"))
        if row_total:
            row["px"] = pixels
            row["px_total"] = row_total
            row["frac"] = pixels / row_total
        elif row.get("frac") is not None:
            try:
                fraction = float(row["frac"])
                row["frac"] = (
                    max(0.0, fraction) if math.isfinite(fraction) else 0.0
                )
            except (TypeError, ValueError, OverflowError):
                row["frac"] = 0.0
        normalized.append(row)
        if limit is not None and len(normalized) >= max(0, int(limit)):
            break
    name_terrain_rows(normalized)
    name_actor_roles(normalized)
    return normalized


def name_terrain_rows(rows: List[Dict[str, Any]]) -> int:
    """Ground rows -> readable surface words, via the one owner of that rule.

    A missing/unreadable semantics table is not fatal: rows keep their raw
    ``terrain::<code>``, which is still true, just not yet meaningful."""
    if not rows:
        return 0
    try:
        from vector_atlas import terrain_query
    except Exception:
        return 0
    try:
        return terrain_query.translate_mask_rows(rows)
    except Exception:
        return 0


def name_actor_roles(rows: List[Dict[str, Any]]) -> int:
    """Tag each subject with a ``role`` (sky/cloud domes -> environment::*),
    via the one owner of that rule. See ``actor_roles.translate_actor_roles``.

    A missing/unreadable roles table is not fatal: rows keep no role, which
    leaves ownership attribution exactly as it was before roles existed."""
    if not rows:
        return 0
    try:
        from vector_atlas import actor_roles
    except Exception:
        return 0
    try:
        return actor_roles.translate_actor_roles(rows)
    except Exception:
        return 0


def level_stats_from_payload(
    payload: Optional[Dict[str, Any]]
) -> Optional[List[Dict[str, Any]]]:
    """Read the complete pre-row-cap Level aggregate from either backend."""
    data = payload if isinstance(payload, dict) else {}
    if data.get("level_stats_complete") is False:
        return []
    value = data.get("level_stats")
    if not isinstance(value, list):
        return None
    return [dict(row) for row in value if isinstance(row, dict)]


def subjects_from_editor_capture(
    capture_response: Optional[Dict[str, Any]], top: Optional[int] = None
) -> List[Dict[str, Any]]:
    response = (
        capture_response if isinstance(capture_response, dict) else {}
    )
    mask = response.get("hitmask") or {}
    if not isinstance(mask, dict):
        mask = {}
    return normalize_subject_rows(
        mask.get("actors") or (),
        px_total=mask.get("px_total"),
        limit=top,
    )


def level_stats_from_editor_capture(
    capture_response: Optional[Dict[str, Any]]
) -> Optional[List[Dict[str, Any]]]:
    response = (
        capture_response if isinstance(capture_response, dict) else {}
    )
    return level_stats_from_payload(response.get("hitmask") or {})


def subjects_from_hitproxy_payload(
    payload: Optional[Dict[str, Any]], top: Optional[int] = None
) -> List[Dict[str, Any]]:
    data = payload if isinstance(payload, dict) else {}
    return normalize_subject_rows(
        data.get("rows") or (),
        px_total=data.get("px_total"),
        limit=top,
    )


def sky_fraction(
    subjects: Optional[List[Dict[str, Any]]],
    hitproxy_payload: Optional[Dict[str, Any]] = None,
) -> Optional[float]:
    """Measured sky/void share, shared by Editor and Commandlet ingestion."""
    if not subjects and not hitproxy_payload:
        return None
    sky = 0.0
    if isinstance(subjects, dict):
        candidates: Iterable[Any] = (subjects,)
    elif isinstance(subjects, (str, bytes)):
        candidates = ()
    else:
        candidates = subjects or ()
    for row in candidates:
        if not isinstance(row, dict):
            continue
        label = "{} {}".format(
            row.get("asset") or "", row.get("actor") or ""
        ).lower()
        if any(key in label for key in _SKY_KEYS):
            try:
                sky += float(row.get("frac") or 0.0)
            except (TypeError, ValueError, OverflowError):
                pass
    if isinstance(hitproxy_payload, dict):
        try:
            total = float(hitproxy_payload.get("px_total") or 0.0)
            if total > 0:
                sky += float(hitproxy_payload.get("px_null") or 0.0) / total
        except (TypeError, ValueError, OverflowError):
            pass
    return round(min(1.0, max(0.0, sky)), 4)


__all__ = [
    "SKY_MAX_FRAC",
    "CaptureArtifact",
    "CaptureArtifactBatch",
    "level_stats_from_editor_capture",
    "level_stats_from_payload",
    "name_actor_roles",
    "name_terrain_rows",
    "normalize_subject_rows",
    "sky_fraction",
    "subjects_from_editor_capture",
    "subjects_from_hitproxy_payload",
]
