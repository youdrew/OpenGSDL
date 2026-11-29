"""Pure shot ownership rules for real streaming Sublevels.

The renderers emit ``level_stats`` before truncating the actor-detail rows.
Those complete aggregates are authoritative.  ``subjects`` exists as a
legacy fallback so old captures remain inspectable, but ownership is always
filtered through the current streaming-Sublevel roster.
"""

from __future__ import annotations

import json
import math
import sqlite3
from typing import Any, Dict, Iterable, List, Mapping, Optional, Set, Tuple


Ownership = Tuple[str, List[str]]

# Roster = every REAL streaming Sublevel (one .umap = one block). The LegacyEditor
# manifest types tiles by terrain kind (LAND / UNDERGROUND / OTHER / REPLACE_* /
# PROTOTYPE); the curated sync_sublevel_roster path types them SUBLEVEL - all of
# these are real, shootable Sublevels. Only the synthetic aggregate rows
# (GRID, RETIRED) are excluded. A 'SUBLEVEL'-only filter leaves the roster empty
# on a LegacyEditor-seeded DB (build_manifest never writes that type), which makes
# resolve() return ("", []) for every shot -> everything lands in "(未记录)".
SYNTHETIC_LEVEL_TYPES = ("GRID", "RETIRED")

ROSTER_SQL = (
    "SELECT level_name FROM blocks "
    "WHERE COALESCE(level_type,'') NOT IN ({}) "
    "ORDER BY level_name COLLATE NOCASE, level_name".format(
        ", ".join("'{}'".format(t) for t in SYNTHETIC_LEVEL_TYPES)
    )
)


def is_real_sublevel(row: Mapping[str, Any]) -> bool:
    """Row-level twin of ROSTER_SQL, for callers holding block dicts rather
    than a cursor. Deliberately adjacent to the SQL: the two express the same
    rule and must never drift apart."""
    return str(row.get("level_type") or "") not in SYNTHETIC_LEVEL_TYPES


def block_for_point(
    blocks: List[Dict[str, Any]],
    x_uu: float,
    y_uu: float,
    level_types: Optional[Set[str]] = None,
) -> Optional[str]:
    """Resolve one XY point to the most specific compatible Sublevel.

    The smallest containing footprint wins; when the point falls in a roster
    gap, the nearest compatible cell is the capture-time fallback. Restricting
    ``level_types`` disambiguates surface and underground rows that share XY.
    """
    contained = None  # (area, level_name)
    nearest = None     # (distance squared, level_name)
    for block in blocks:
        if block.get("center_x") is None or block.get("size_x") is None:
            continue
        if (
            level_types is not None
            and block.get("level_type") not in level_types
        ):
            continue
        size_x = float(block["size_x"])
        size_y = float(block["size_y"])
        dx = abs(float(x_uu) - float(block["center_x"]))
        dy = abs(float(y_uu) - float(block["center_y"]))
        if dx <= size_x / 2.0 and dy <= size_y / 2.0:
            candidate = (size_x * size_y, block["level_name"])
            if contained is None or candidate[0] < contained[0]:
                contained = candidate
        candidate = (dx * dx + dy * dy, block["level_name"])
        if nearest is None or candidate[0] < nearest[0]:
            nearest = candidate
    if contained is not None:
        return contained[1]
    return nearest[1] if nearest else None



def annotation_owner(blocks, x_uu, y_uu, capture_level=""):
    """Keep the selected capture target; XY alone cannot identify a floor.

    A camera may sit outside the tile it is looking into. An explicit real
    Sublevel therefore takes precedence over containment. Without UI context,
    prefer surface tiles instead of letting overlapping underground rows win
    by database order. No image or visibility probe is needed.
    """
    if not isinstance(capture_level, str):
        raise ValueError("采集地块必须是 Sublevel 名称。")
    real = [b for b in blocks if is_real_sublevel(b)]
    if capture_level:
        if not any(b["level_name"] == capture_level for b in real):
            raise ValueError("标注的采集地块不在当前世界中，请刷新地块列表后重试。")
        return capture_level
    surface = [b for b in real if b.get("level_type") == "LAND"]
    return block_for_point(sorted(surface or real, key=lambda b: b["level_name"]),
                           x_uu, y_uu)


def resolve(
    roster: Iterable[str],
    *,
    level_stats: Optional[Iterable[Mapping[str, Any]]] = None,
    subjects: Optional[Iterable[Mapping[str, Any]]] = None,
) -> Ownership:
    """Return ``(primary_level, visible_levels)`` for one shot.

    Ranking is actor-instance count, then visible fraction, then
    case-insensitive/exact level name.  Complete per-level aggregates take
    precedence over subject rows even when the aggregate is empty.
    """
    accepted = {str(name) for name in roster if str(name)}
    return _resolve(accepted, level_stats=level_stats, subjects=subjects)


def _resolve(accepted, *, level_stats=None, subjects=None) -> Ownership:
    """Reuse the query's roster set across rows, including legacy repairs."""
    subj = list(subjects or ())
    env_deltas = _environment_level_deltas(subj, accepted)
    stats_rows = None if level_stats is None else list(level_stats)
    if stats_rows is not None:
        grouped = _from_level_stats(stats_rows, accepted, env_deltas)
    else:
        grouped = _from_subjects(subj, accepted)
    if not grouped:
        return "", []

    visible = sorted(grouped, key=_name_key)
    primary = min(
        grouped,
        key=lambda name: (
            -grouped[name]["actors"],
            -grouped[name]["frac"],
            name.casefold(),
            name,
        ),
    )
    return primary, visible


def _environment_level_deltas(
    subjects: Iterable[Mapping[str, Any]], accepted: set[str]
) -> Dict[str, Dict[str, float]]:
    """Per-level ``{actors, frac}`` that VISIBLE backdrop contributed and must
    be SUBTRACTED from the C++ level_stats.

    Sky/cloud domes are the one environment actor that reaches the mask (they
    have a StaticMeshComponent, so the render-time atmosphere/fog sweep does not
    hide them). They are parented to a map-wide Sublevel, so without this
    subtraction their 20-30% of every frame is attributed to that Sublevel --
    the "fake underground layer" bug (sceneeye-sky-sphere-fake-underground).

    Sky domes are the LARGEST subjects on screen, so they survive the top-N
    subject truncation that made level_stats authoritative in the first place:
    the subtraction is complete for exactly the actors it exists to correct.
    ``environment::*`` is matched by prefix (not ==) so future non-sky backdrop
    roles are covered without touching this function."""
    deltas: Dict[str, Dict[str, float]] = {}
    for row in subjects or ():
        if not isinstance(row, dict):
            continue
        if not str(row.get("role") or "").startswith("environment"):
            continue
        level = str(row.get("level") or "")
        if level not in accepted:
            continue
        bucket = deltas.setdefault(level, {"actors": 0, "frac": 0.0})
        bucket["actors"] += 1
        bucket["frac"] += max(0.0, _finite_float(row.get("frac")))
    return deltas


def _from_level_stats(
    rows: Iterable[Mapping[str, Any]],
    accepted: set[str],
    env_deltas: Optional[Mapping[str, Mapping[str, float]]] = None,
) -> Dict[str, Dict[str, float]]:
    env_deltas = env_deltas or {}
    grouped: Dict[str, Dict[str, float]] = {}
    for row in rows:
        level = str(row.get("level") or "")
        if level not in accepted:
            continue
        actors = max(0, _int(row.get("actors")))
        frac = max(0.0, _finite_float(row.get("frac")))
        if actors <= 0:
            continue
        delta = env_deltas.get(level)
        if delta:
            actors = max(0, actors - int(delta.get("actors") or 0))
            frac = max(0.0, frac - float(delta.get("frac") or 0.0))
        if actors <= 0:
            continue   # the level's only visible content was backdrop
        bucket = grouped.setdefault(level, {"actors": 0, "frac": 0.0})
        bucket["actors"] += actors
        bucket["frac"] += frac
    return grouped


def _from_subjects(
    rows: Iterable[Mapping[str, Any]], accepted: set[str]
) -> Dict[str, Dict[str, float]]:
    actors_by_level: Dict[str, set[str]] = {}
    frac_by_level: Dict[str, float] = {}
    for row in rows:
        if str(row.get("role") or "").startswith("environment"):
            continue
        level = str(row.get("level") or "")
        actor = str(row.get("actor") or "")
        if level not in accepted or not actor:
            continue
        actors_by_level.setdefault(level, set()).add(actor)
        frac_by_level[level] = (
            frac_by_level.get(level, 0.0)
            + max(0.0, _finite_float(row.get("frac")))
        )
    return {
        level: {
            "actors": len(actor_names),
            "frac": frac_by_level.get(level, 0.0),
        }
        for level, actor_names in actors_by_level.items()
        if actor_names
    }


def _name_key(name: str) -> Tuple[str, str]:
    return name.casefold(), name


def _int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return 0


def _finite_float(value: Any) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return result if math.isfinite(result) else 0.0


# ------------------------------------------------------------------- repair
#
# WHY THIS LIVES ON THE WRITE SIDE (2026-08 shots-panel direct-read):
# every ingest path already resolves ownership as it writes the row
# (collector._write_shots, capture_store, offline_pipeline._ingest). What is
# left is LEGACY data: rows written before those fixes landed, or written while
# the roster table was still empty, which carry a NULL/empty/out-of-roster
# primary_level.
#
# That repair used to happen inside panel_export.export() - i.e. a *reader*
# silently opened a WRITE connection and UPDATEd the DB every time the panel
# refreshed. Once the panel reads the DB directly that is untenable: a reader
# must never take a write lock on a DB the capture pipeline may be writing.
#
# So the fix is hoisted here and called explicitly from the write paths. Readers
# (panel_query, the 8777 web panel) are now strictly mode=ro.


def repair(conn, *, log=None) -> int:
    """Re-resolve ownership for legacy shot rows. Returns rows updated.

    ``conn`` must be a WRITABLE sqlite3 connection; the caller owns the
    transaction. Idempotent: a second run over a repaired DB updates 0 rows.
    """
    prev_factory = conn.row_factory
    try:
        conn.row_factory = sqlite3.Row
        roster = [r[0] for r in conn.execute(ROSTER_SQL)]
        roster_set = set(roster)
        rows = [dict(r) for r in conn.execute(
            "SELECT shot_id, level_name, subjects, primary_level,"
            " visible_levels FROM shots WHERE stale=0 ORDER BY shot_id")]

        updates: List[Tuple[str, str, str]] = []
        for s in rows:
            primary, visible, changed = resolve_row(s, roster, roster_set)
            if changed:
                updates.append((
                    primary,
                    json.dumps(visible, ensure_ascii=False),
                    s["shot_id"],
                ))
        if updates:
            conn.executemany(
                "UPDATE shots SET primary_level=?, visible_levels=? "
                "WHERE shot_id=?",
                updates,
            )
        if log and updates:
            log("[ownership] repaired {} legacy shot rows".format(len(updates)))
        return len(updates)
    finally:
        conn.row_factory = prev_factory


def resolve_row(
    shot: Mapping[str, Any],
    roster: Iterable[str],
    roster_set: Optional[set] = None,
) -> Tuple[str, List[str], bool]:
    """Ownership for ONE stored shot row -> (primary, visible, changed).

    ``changed`` is True when the stored value was missing or invalid and had to
    be re-derived, which is exactly the condition ``repair`` writes back on.
    This is THE single definition of "is this row's ownership sane?" - both the
    repair pass and the read-only panel query call it, so a reader can never
    disagree with what a repair would have written.
    """
    accepted = roster_set if roster_set is not None else set(roster)
    subjects = json_list(shot.get("subjects"))
    visible = [str(v) for v in json_list(shot.get("visible_levels"))]
    primary = shot.get("primary_level")

    # Re-resolve when ownership is absent (NULL *or* the empty-string / "[]" an
    # ingest wrote while its own roster was still empty) or when the stored
    # value points outside the current roster.
    missing = not primary or shot.get("visible_levels") is None
    invalid = (
        (bool(primary) and primary not in accepted)
        or any(level not in accepted for level in visible)
        or (bool(primary) and primary not in visible)
        or (not primary and bool(visible))
    )
    changed = False
    if missing or invalid:
        primary, visible = _resolve(accepted, subjects=subjects)
        changed = True
    # Last resort: a shot always belongs to its own seed level when that level
    # is a real roster block. The offline capture loads exactly one Sublevel, so
    # its subjects may name only the persistent map (sky), which is not a roster
    # owner - fall back to the tile it was seeded for so the shot never lands in
    # the ownerless "(未记录)" bucket.
    seed = shot.get("level_name")
    if not primary and seed in accepted:
        primary = seed
        if not visible:
            visible = [seed]
        changed = True
    return str(primary or ""), [str(v) for v in visible], changed


def json_list(value: Any) -> List[Any]:
    if not value:
        return []
    try:
        parsed = json.loads(value) if isinstance(value, str) else value
    except (TypeError, ValueError):
        return []
    return list(parsed) if isinstance(parsed, list) else []


__all__ = ["Ownership", "resolve", "resolve_row", "repair", "json_list",
           "ROSTER_SQL"]
