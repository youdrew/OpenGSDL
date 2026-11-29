"""Automatic capture selection and durable, shot-level stale refresh progress.

Polling is read-only. Only an explicitly launched incremental job prepares a
refresh snapshot; successful artifact ingestion advances it in its transaction.
Image paths are capture receipts, not local-file probes (workers can hold cloud
paths). Missing image *files* and missing vectors are separate repair concerns.
"""
from __future__ import annotations

import sqlite3
import uuid
from typing import Dict, Iterable, List, Optional


def eligible_sql(alias: str = "s") -> str:
    # Retired shot plans are not failed captures. Never resurrect them here.
    return " AND ".join([
        f"{alias}.stale=0",
        f"{alias}.source IN ('seed','auto','user')",
        *(f"{alias}.pose_{axis} BETWEEN -1e100 AND 1e100" for axis in "xyz"),
    ])


def captured_sql(alias: str = "s") -> str:
    return f"NULLIF(TRIM({alias}.full_path),'') IS NOT NULL"


def _has_refresh(c: sqlite3.Connection) -> bool:
    return c.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                     "AND name='capture_refresh'").fetchone() is not None


def _generation_sql(level: str) -> str:
    return (
        "(COALESCE((SELECT value FROM meta WHERE key="
        f"'stale_target_svn_rev:' || {level}), '') || ':' || "
        "COALESCE((SELECT value FROM meta WHERE key="
        f"'capture_invalidation:' || {level}), ''))"
    )


def note_invalidation(c: sqlite3.Connection, level: str, target) -> None:
    """Distinguish repeated checks of one SVN revision from a new invalidation."""
    key = "capture_invalidation:" + level
    if target is None:
        c.execute("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)",
                  (key, uuid.uuid4().hex))
    else:
        c.execute("DELETE FROM meta WHERE key=?", (key,))


def refresh_due_sql(c: sqlite3.Connection, alias: str = "s") -> str:
    stale = ("EXISTS(SELECT 1 FROM blocks b WHERE b.level_name="
             f"{alias}.level_name AND b.status='stale')")
    if not _has_refresh(c):
        return stale
    level_plan = f"SELECT 1 FROM capture_refresh r WHERE r.level_name={alias}.level_name"
    return (
        f"(({stale} AND NOT EXISTS({level_plan})) OR "
        f"EXISTS({level_plan} AND r.generation != "
        f"{_generation_sql(f'{alias}.level_name')}) OR "
        f"EXISTS({level_plan} AND r.shot_id={alias}.shot_id "
        f"AND r.full_path IS {alias}.full_path "
        f"AND r.created_at IS {alias}.created_at))"
    )


def due_sql(c: sqlite3.Connection, alias: str = "s") -> str:
    return f"(NOT ({captured_sql(alias)}) OR {refresh_due_sql(c, alias)})"


def pending_levels(c: sqlite3.Connection) -> List[str]:
    """Red/stale -> interrupted/new poses in started blocks -> seeded new blocks."""
    refresh = refresh_due_sql(c)
    rows = c.execute(
        "SELECT b.level_name FROM blocks b JOIN shots s ON s.level_name=b.level_name "
        "WHERE COALESCE(b.level_type,'') NOT IN ('GRID','RETIRED') AND "
        + eligible_sql() + " GROUP BY b.level_name "
        + f"HAVING SUM(CASE WHEN {due_sql(c)} THEN 1 ELSE 0 END)>0 "
        + "ORDER BY CASE WHEN b.status='stale' OR "
        + f"MAX(CASE WHEN {refresh} THEN 1 ELSE 0 END)>0 THEN 0 "
        + f"WHEN b.status='error' OR MAX(CASE WHEN {captured_sql()} "
        + "THEN 1 ELSE 0 END)>0 THEN 1 ELSE 2 END, b.level_name"
    )
    return [r[0] for r in rows]


def required_revisions(c: sqlite3.Connection, levels: Iterable[str]) -> Dict[str, int]:
    """Known SVN targets must be present on disk before an automatic refresh."""
    result = {}
    for level in levels:
        row = c.execute("SELECT b.status,m.value FROM blocks b JOIN meta m "
                        "ON m.key='stale_target_svn_rev:' || b.level_name "
                        "WHERE b.level_name=?", (level,)).fetchone()
        has_plan = _has_refresh(c) and c.execute(
            "SELECT 1 FROM capture_refresh WHERE level_name=? LIMIT 1", (level,)).fetchone()
        if row and (row[0] == "stale" or has_plan):
            result[level] = int(row[1])
    return result


def prepare_refresh(c: sqlite3.Connection, levels: Iterable[str],
                    verified_revs: Optional[Dict[str, int]] = None) -> None:
    """Snapshot red blocks BEFORE rendering, preserving progress across retries.

    Keep completed entries until the entire refresh ends: deleting them early
    would re-add already refreshed shots on the next attempt. A new SVN target
    invalidates that snapshot, even if the previous attempt made progress.
    """
    c.execute("CREATE TABLE IF NOT EXISTS capture_refresh ("
              "shot_id TEXT PRIMARY KEY, level_name TEXT NOT NULL, "
              "full_path TEXT, created_at TEXT, generation TEXT NOT NULL, verified_rev INTEGER)")
    c.execute("CREATE INDEX IF NOT EXISTS idx_capture_refresh_level "
              "ON capture_refresh(level_name)")
    for level in levels:
        row = c.execute("SELECT status," + _generation_sql("level_name") +
                        " FROM blocks WHERE level_name=? AND "
                        "COALESCE(level_type,'') NOT IN ('GRID','RETIRED')",
                        (level,)).fetchone()
        if not row:
            continue
        previous = c.execute("SELECT generation FROM capture_refresh "
                             "WHERE level_name=? LIMIT 1", (level,)).fetchone()
        if previous and previous[0] == row[1]:
            continue
        if not previous and row[0] != "stale":
            continue
        target = c.execute("SELECT value FROM meta WHERE key=?",
                           ("stale_target_svn_rev:" + level,)).fetchone()
        verified = (verified_revs or {}).get(level) if target else None
        if verified_revs is not None and target:
            if int(target[0]) < 0 or verified is None or verified < int(target[0]):
                raise RuntimeError("SVN target changed before capture preparation: " + level)
        c.execute("DELETE FROM capture_refresh WHERE level_name=?", (level,))
        c.execute("INSERT INTO capture_refresh "
                  "SELECT s.shot_id,s.level_name,s.full_path,s.created_at,?,? "
                  "FROM shots s WHERE s.level_name=? AND " + eligible_sql(),
                  (row[1], verified, level))


def reconcile_refresh(c: sqlite3.Connection, levels: Iterable[str]) -> None:
    """Run in the SAME transaction as image ingestion and block status updates."""
    if not _has_refresh(c):
        return
    for level in levels:
        plan = c.execute("SELECT generation,verified_rev FROM capture_refresh "
                         "WHERE level_name=? LIMIT 1", (level,)).fetchone()
        if not plan:
            continue
        current = c.execute("SELECT " + _generation_sql("level_name") +
                            " FROM blocks WHERE level_name=?", (level,)).fetchone()
        pending = c.execute(
            "SELECT 1 FROM capture_refresh r JOIN shots s ON s.shot_id=r.shot_id "
            "AND s.level_name=r.level_name WHERE r.level_name=? AND "
            + eligible_sql() + " AND (NOT (" + captured_sql() + ") OR "
            "(s.full_path IS r.full_path AND s.created_at IS r.created_at)) LIMIT 1",
            (level,)).fetchone()
        if pending or (current and current[0] != plan[0]):
            c.execute("UPDATE blocks SET status='stale' WHERE level_name=?", (level,))
        else:
            c.execute("DELETE FROM capture_refresh WHERE level_name=?", (level,))
            c.execute("UPDATE blocks SET status='captured' "
                      "WHERE level_name=? AND status='stale'", (level,))
            if plan[1] is not None:
                # Only stamp a revision verified BEFORE this entire refresh.
                # Never copy the current HEAD (it may have advanced mid-run).
                c.execute("UPDATE blocks SET svn_rev=? WHERE level_name=?",
                          (str(plan[1]), level))
