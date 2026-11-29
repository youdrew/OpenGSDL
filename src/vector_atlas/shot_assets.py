# -*- coding: utf-8 -*-
"""shot_assets - the per-shot ASSET reverse index (NB -> NM 机位反查的底座).

WHY THIS TABLE EXISTS. ``shots.subjects`` is a per-actor JSON blob (mean ~179
rows/shot, 137 MB across the large-world DB): perfect for "what is in THIS shot", useless
for "which shots contain THIS asset" - that question would have to parse every
blob. ``shot_assets`` is the same data pre-aggregated to one row per
(shot_id, asset) so the answer is an indexed SQL lookup:

    shot_id    TEXT      -> shots.shot_id (the join key)
    asset      TEXT      -> the subjects short name (NB indexes asset paths
                            whose BASENAME is this name; family expansion and
                            basename-collision honesty live at the query-BUILD
                            side, never here)
    frac       REAL      -> SUM of the asset's per-instance pixel shares
    max_frac   REAL      -> largest single-instance share (display only)
    n          INTEGER   -> instance count (display only)

WHY frac IS A SUM. The hit-proxy id-mask assigns each pixel to exactly one
actor, so two instances of the same asset own DISJOINT pixel sets - summing
their fracs can never double-count, stays <= 1, and reads as "this asset's
total frame share" (a forest of oaks is 21%, not the 3% of its biggest tree).
Precedent: ``capture_artifacts.sky_fraction`` sums the same way. Subject-level
judgement (「主体级」) also uses this sum (>= 0.15), one knob, one semantics;
``max_frac`` is kept for the detail UI only.

THE TABLE IS A DETERMINISTIC FUNCTION OF shots.subjects. Nothing here carries
information the subjects blob does not, so every writer of ``shots.subjects``
must rewrite the shot's shot_assets rows in the SAME transaction (use
``replace_for_shot``), and every deleter of shots rows must delete the index
rows first (``delete_for_shots`` / ``delete_where_shot``). As a backstop for
the deleters that forget (the 2026-09-03 channel-variant incident), store.py's
_SCHEMA also installs an AFTER DELETE trigger on ``shots`` that cascades into
this table - it lives in the DB file itself, independent of which process or
code path issues the DELETE. (The trigger is deliberately NOT in SCHEMA_SQL:
that script is used standalone in tests where no shots table exists, and
CREATE TRIGGER requires its target table.) ``rebuild`` re-derives the whole
table from subjects alone, which is both the one-shot backfill for existing
atlases and the repair tool when a writer was missed. The cloud merge leans on
the same determinism: atlas_push_remote rewrites each pushed shot's rows
wholesale (delete-then-insert) instead of accumulating.

Pure stdlib; safe to import from capture paths, the panel subprocess, and the
cloud merge helper alike.
"""

from __future__ import annotations

import math
import sqlite3
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS shot_assets(
  shot_id   TEXT NOT NULL,
  asset     TEXT NOT NULL,
  frac      REAL NOT NULL,
  max_frac  REAL NOT NULL,
  n         INTEGER NOT NULL,
  PRIMARY KEY (shot_id, asset)
);
CREATE INDEX IF NOT EXISTS idx_shot_assets_asset ON shot_assets(asset);
"""

# One aggregated row: (asset, frac_sum, max_frac, instance_count).
Row = Tuple[str, float, float, int]

# Boundaries where a writer touches shots rows and must keep the index in step
# (delete side). Chunked like _existing_rows: SQLite caps bound variables.
_CHUNK = 900


def aggregate(subjects: Optional[Iterable[Dict[str, Any]]]) -> List[Row]:
    """Collapse per-actor subject rows into per-asset index rows.

    Rows without an ``asset`` name are skipped; a missing/unparseable ``frac``
    counts as 0 (the row still proves the asset was visible - hitmask rows are
    emitted from measured pixels). The sum is clamped to [0, 1] defensively
    (overlapping would be a renderer bug, but the invariant this table
    promises is "frame share", and lying upward is worse than clamping).
    """
    acc: Dict[str, List[Any]] = {}
    for row in subjects or ():
        if not isinstance(row, dict):
            continue
        asset = str(row.get("asset") or "").strip()
        if not asset:
            continue
        try:
            frac = float(row.get("frac") or 0.0)
        except (TypeError, ValueError, OverflowError):
            frac = 0.0
        if not math.isfinite(frac) or frac < 0.0:
            frac = 0.0
        slot = acc.get(asset)
        if slot is None:
            acc[asset] = [frac, frac, 1]
        else:
            slot[0] += frac
            if frac > slot[1]:
                slot[1] = frac
            slot[2] += 1
    return [
        (asset, round(min(1.0, total), 6), round(peak, 6), count)
        for asset, (total, peak, count) in sorted(acc.items())
    ]


def replace_for_shot(
    conn: sqlite3.Connection,
    shot_id: str,
    subjects: Optional[Iterable[Dict[str, Any]]],
) -> int:
    """Rewrite ONE shot's index rows from its (already normalized) subjects.

    Call inside the same transaction that writes ``shots.subjects`` so the two
    can never disagree across a crash boundary. Returns rows written.
    """
    conn.execute("DELETE FROM shot_assets WHERE shot_id=?", (shot_id,))
    rows = aggregate(subjects)
    conn.executemany(
        "INSERT INTO shot_assets(shot_id, asset, frac, max_frac, n)"
        " VALUES(?,?,?,?,?)",
        [(shot_id, asset, frac, peak, count)
         for asset, frac, peak, count in rows],
    )
    return len(rows)


def delete_for_shots(conn: sqlite3.Connection, shot_ids: Sequence[str]) -> int:
    """Drop index rows for explicit shot ids (chunked; returns rows deleted)."""
    ids = [s for s in dict.fromkeys(shot_ids) if s]
    removed = 0
    for offset in range(0, len(ids), _CHUNK):
        chunk = ids[offset:offset + _CHUNK]
        placeholders = ",".join("?" for _ in chunk)
        removed += conn.execute(
            "DELETE FROM shot_assets WHERE shot_id IN ({})".format(
                placeholders),
            chunk,
        ).rowcount
    return max(0, removed)


def delete_where_shot(
    conn: sqlite3.Connection,
    shot_where_sql: str,
    params: Sequence[Any],
) -> int:
    """Drop index rows for shots matched by a WHERE clause on ``shots``.

    For the batch deletes that name their shots by rule rather than by id
    (``DELETE FROM shots WHERE source='auto' AND level_name IN (...)``): run
    this with the SAME condition first so no orphan index rows survive.
    """
    return max(0, conn.execute(
        "DELETE FROM shot_assets WHERE shot_id IN"
        " (SELECT shot_id FROM shots WHERE {})".format(shot_where_sql),
        list(params),
    ).rowcount)


def rebuild(
    conn: sqlite3.Connection,
    shot_ids: Optional[Sequence[str]] = None,
    *,
    log=print,
) -> Dict[str, int]:
    """Re-derive index rows from shots.subjects (full table or a subset).

    Full rebuild wipes the table first - the table is a deterministic function
    of subjects, so wholesale rewrite is the honest repair and never loses
    information. Streams the subjects column (137 MB on the large-world DB): cursor
    iteration, never a materialized list.
    """
    written = 0
    shots_seen = 0
    if shot_ids is None:
        conn.execute("DELETE FROM shot_assets")
        # NB: INSERTs must run on `conn`, never on the cursor being iterated
        # (executing on an active cursor resets its iteration).
        cur = conn.execute("SELECT shot_id, subjects FROM shots")
        for row in cur:
            shots_seen += 1
            written += _rebuild_one(conn, row)
    else:
        ids = [s for s in dict.fromkeys(shot_ids) if s]
        delete_for_shots(conn, ids)
        for offset in range(0, len(ids), _CHUNK):
            chunk = ids[offset:offset + _CHUNK]
            placeholders = ",".join("?" for _ in chunk)
            for row in conn.execute(
                    "SELECT shot_id, subjects FROM shots"
                    " WHERE shot_id IN ({})".format(placeholders), chunk):
                shots_seen += 1
                written += _rebuild_one(conn, row)
    log("shot_assets rebuild: {} shots -> {} rows".format(
        shots_seen, written))
    return {"shots": shots_seen, "rows": written}


def _rebuild_one(conn: sqlite3.Connection, row: Any) -> int:
    shot_id = row[0]
    subjects = parse_subjects(row[1])
    if not subjects:
        return 0
    rows = aggregate(subjects)
    conn.executemany(
        "INSERT INTO shot_assets(shot_id, asset, frac, max_frac, n)"
        " VALUES(?,?,?,?,?)",
        [(shot_id, asset, frac, peak, count)
         for asset, frac, peak, count in rows],
    )
    return len(rows)


def parse_subjects(raw: Any) -> List[Dict[str, Any]]:
    if not raw:
        return []
    if isinstance(raw, (list, tuple)):
        return [r for r in raw if isinstance(r, dict)]
    try:
        import json as _json
        data = _json.loads(raw)
    except (TypeError, ValueError):
        return []
    if isinstance(data, list):
        return [r for r in data if isinstance(r, dict)]
    return []


def unindexed_shots_count(conn: sqlite3.Connection) -> int:
    """CAPTURED (rendered, non-stale) shots with no index rows - the blind
    spot every boolean query must disclose. Single source of this number:
    the count document (shot_query.execute) and audit() must never drift."""
    return int(conn.execute(
        "SELECT COUNT(*) FROM shots s WHERE s.stale=0"
        " AND s.full_path IS NOT NULL AND s.full_path <> ''"
        " AND NOT EXISTS (SELECT 1 FROM shot_assets sa"
        "                WHERE sa.shot_id = s.shot_id)").fetchone()[0])


def index_is_empty(conn: sqlite3.Connection) -> bool:
    """True when the table exists but holds zero rows - a just-migrated v4
    atlas before any writer/backfill produced rows. Callers gate on table
    existence first (this helper does not catch "no such table")."""
    return conn.execute(
        "SELECT 1 FROM shot_assets LIMIT 1").fetchone() is None


def orphan_rows_count(conn: sqlite3.Connection) -> int:
    """Index rows whose shot_id no longer exists in shots - the leak gauge.

    Should always be 0: deleters clean via delete_for_shots/delete_where_shot
    and the AFTER DELETE trigger (store._SCHEMA) cascades anything missed. A
    nonzero value means some path bypassed both - investigate before it grows
    (the 2026-09-03 incident accumulated 155k orphans on pc11 and broke the
    cloud merge on UNIQUE collision).
    """
    return int(conn.execute(
        "SELECT COUNT(*) FROM shot_assets WHERE shot_id NOT IN"
        " (SELECT shot_id FROM shots)").fetchone()[0])


def audit(conn: sqlite3.Connection) -> Dict[str, Any]:
    """Health numbers for the index (panel footer + backfill report).

    ``unindexed_shots`` counts CAPTURED shots (full_path present) with no index
    rows - the honest blind spot of every boolean query (a seed/user-pending
    row was never rendered, so it is not "missing", it just has no pixels yet).
    ``orphan_rows`` counts index rows pointing at deleted shots (should be 0).
    """
    rows = conn.execute("SELECT COUNT(*) FROM shot_assets").fetchone()[0]
    assets = conn.execute(
        "SELECT COUNT(DISTINCT asset) FROM shot_assets").fetchone()[0]
    indexed = conn.execute(
        "SELECT COUNT(DISTINCT shot_id) FROM shot_assets").fetchone()[0]
    unindexed = unindexed_shots_count(conn)
    return {
        "rows": int(rows),
        "distinct_assets": int(assets),
        "indexed_shots": int(indexed),
        "unindexed_shots": int(unindexed),
        "orphan_rows": orphan_rows_count(conn),
    }


__all__ = [
    "Row",
    "SCHEMA_SQL",
    "aggregate",
    "audit",
    "delete_for_shots",
    "delete_where_shot",
    "index_is_empty",
    "orphan_rows_count",
    "parse_subjects",
    "rebuild",
    "replace_for_shot",
    "unindexed_shots_count",
]
