# -*- coding: utf-8 -*-
"""THE single policy point for a block's world footprint.

WHY THIS EXISTS (2026-08 shots-panel direct-read, Q3 "几何真值源收敛"):
this project had THREE independent answers to "where is tile X and how big is
it", and they did not agree:

  1. ``blocks.center_x/size_x``  - the LegacyEditor manifest's ACTOR-UNION box.
     Known-bad: any actor spilling past the landscape tile (long walls, roads,
     oversized render bounds, a 32768 m sentinel) inflates it. On the large-world DB
     ~7% of base cells claim footprints up to 4.7 km wide. See grid_fit.py.
  2. ``blocks.grid_*``           - the RECTIFIED lattice cell written by
     vector_atlas.grid_fit (re-derived from the DB, residual <= ~2 m). Correct.
  3. ``UWorldComposition::GetTilesList()`` - what the C++ Shots panel used to
     read straight from the editor. Only valid for the currently-loaded world.

(1) and (2) were already being mixed per-caller: render_monitor/layout.py
COALESCEs to the grid rect, while mcp_server/atlas_build_tools.py and
render_monitor/app.py used the raw box naked - so the MCP's fly_to coordinates
and the web panel's grid disagreed on exactly those 7% broken cells, silently.

Rule, now in one place:

    grid_* (rectified)  >  center_*/size_* (raw scan box)  >  no footprint

The C++ panel no longer consults World Composition as a *source*; it compares
against it and warns on divergence (see NeuroMapShotsPanel), so a stale grid fit
is reported instead of silently drawn wrong.

Units are ENGINE UU (cm) throughout, matching the stored columns. Convert at the
presentation edge (``/100.0``), never here.

WHY A PYTHON MODULE AND NOT A SQL VIEW: every consumer is Python (the C++ panel
now goes through panel_query), and a VIEW would have to be CREATEd - a write.
Readers open the build DB ``mode=ro`` precisely so they can never contend with a
running capture, and a legacy DB that has never been opened for writing would
have no view at all. A shared SQL fragment gives the same
"change-the-policy-in-one-place" property with zero migration risk.
"""

from __future__ import annotations

import sqlite3
from typing import Any, Dict, Mapping, Optional, Tuple

# Additive columns written by vector_atlas.grid_fit. Absent on older DBs.
_GRID_COLS = ("grid_cx", "grid_cy", "grid_sx", "grid_sy")

_RAW = ("center_x", "center_y", "size_x", "size_y")


def has_grid_columns(conn: sqlite3.Connection) -> bool:
    cols = {r[1] for r in conn.execute("PRAGMA table_info(blocks)")}
    return all(c in cols for c in _GRID_COLS)


def select_sql(conn: sqlite3.Connection, alias: str = "b") -> str:
    """SELECT fragment yielding ``center_x, center_y, size_x, size_y`` (uu).

    Emits the coalesced rectified rect when the DB carries grid_*, else the raw
    scan box. The OUTPUT column names are deliberately the raw ones so callers
    need no rename; what changes is where the numbers came from.
    """
    p = "{}.".format(alias) if alias else ""
    if has_grid_columns(conn):
        return ", ".join(
            "COALESCE({p}{g}, {p}{r}) AS {r}".format(p=p, g=g, r=r)
            for g, r in zip(_GRID_COLS, _RAW)
        )
    return ", ".join("{p}{r} AS {r}".format(p=p, r=r) for r in _RAW)


def has_footprint(center_x: Optional[float], size_x: Optional[float]) -> bool:
    """Is this row placeable on a coordinate map?

    Rows whose geometry is a sentinel (a marker level stores size -1) have no
    real footprint. NOTE: a real tile in a negatively-offset group has a
    legitimately NEGATIVE center_x - do NOT filter on centre sign, only on the
    size sentinel.
    """
    return center_x is not None and size_x is not None and size_x > 0


def rect_uu(row: Mapping[str, Any]) -> Optional[Tuple[float, float, float, float]]:
    """``(cx, cy, sx, sy)`` in uu for a row selected via :func:`select_sql`,
    or None when the row has no real footprint."""
    cx, sx = row.get("center_x"), row.get("size_x")
    if not has_footprint(cx, sx):
        return None
    return (float(cx), float(row.get("center_y") or 0.0),
            float(sx), float(row.get("size_y") or 0.0))


def rect_m(row: Mapping[str, Any]) -> Optional[Tuple[float, float, float, float]]:
    """Same as :func:`rect_uu` but in METERS - the wire-wide convention."""
    r = rect_uu(row)
    return None if r is None else tuple(v / 100.0 for v in r)  # type: ignore[return-value]


def coalesce_row(row: Mapping[str, Any]) -> Dict[str, Any]:
    """Apply the footprint policy to a RAW ``blocks`` row in Python.

    For callers that already hold a row carrying BOTH the grid_* and center_*
    columns (e.g. ``BuildStore.get_block``) and cannot re-issue the query
    through :func:`select_sql`. Returns a dict with the effective
    ``center_x/center_y/size_x/size_y`` (uu), leaving every other key untouched.
    """
    out = dict(row)
    for g, r in zip(_GRID_COLS, _RAW):
        if out.get(g) is not None:
            out[r] = out[g]
    return out


def source_of(conn: sqlite3.Connection, row: Mapping[str, Any]) -> str:
    """Which source actually supplied this row's rect: ``grid`` | ``scan``.

    Reported to the panel so a divergence warning can name the reason instead of
    just flagging a mismatch.
    """
    if not has_grid_columns(conn):
        return "scan"
    return "grid" if row.get("grid_cx") is not None else "scan"


__all__ = [
    "has_grid_columns", "select_sql", "has_footprint",
    "rect_uu", "rect_m", "coalesce_row", "source_of",
]
