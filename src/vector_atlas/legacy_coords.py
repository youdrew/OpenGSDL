"""large-world Heightmap name <-> coordinate decode.

A direct Python port of LegacyLevelEditor's name parsing
(``Util.cpp`` ``GetBlockNameAndSubIndexByLevelName`` / ``FormLevelNameByIndex``).
This is the single place that understands the large-world naming convention, kept out of
the reusable core so a different project can ignore it entirely.

Name format:  ``Heightmap_x{X}_y{Y}_{R}_{C}``
  X, Y  signed PARCEL (block) index. Encoded as digits where a LEADING ZERO
        means NEGATIVE:  "0"->0, "1".."6"->+1..+6, "01"->-1, "04"->-4, "012"->-12.
  R, C  sub-cell row/col within the 8x8 parcel, always >= 0.

Geometry (from LegacyLevelEditor ``Consts.h``):
  one sub-cell = 252 m (25200 uu); one parcel = 2016 m (8x8 cells).

NOTE: the authoritative world position for a tile is its DB ``center_x/y``
(fetched live from UE, exact, includes off-grid tiles). ``name_to_world_xy``
below is a PARCEL-CENTRE approximation used only as a dev/debug fallback when the
DB value is missing - it does NOT resolve the per-cell offset.
"""

from __future__ import annotations

import re
from typing import Optional, Tuple

# Matches the _x{X}_y{Y}_{R}_{C} core (LAND and REPLACE_* both carry it).
_FULL_RE = re.compile(r"_x(\d+)_y(\d+)_(\d+)_(\d+)")
# A bare block/parcel name (no cell), e.g. "Heightmap_x01_y3".
_BLOCK_RE = re.compile(r"_x(\d+)_y(\d+)")
# LAND = exactly Heightmap_x\d+_y\d+_\d+_\d+ (Util.cpp IsLargeWorldMainLevel).
_LAND_RE = re.compile(r"^Heightmap_x\d+_y\d+_\d+_\d+$")

CELL_M = 252.0          # one sublevel side, metres
PARCEL_M = 2016.0       # one parcel side = 8 cells
# Parcel-centre fit to the live DB (centre_uu = idx*201600 +/- 504000):
#   x: idx_x * 201600 - 504000 ;  y: -idx_y * 201600 + 504000   (then /100 -> m)
_X_OFF_UU = -504000.0
_Y_OFF_UU = 504000.0
_STEP_UU = 201600.0


def _signed(token: str) -> int:
    """Leading-zero means negative: '01'->-1, '012'->-12, '0'->0, '3'->3."""
    if len(token) > 1 and token[0] == "0":
        return -int(token[1:])
    return int(token)


def decode(name: str) -> Optional[Tuple[int, int, Optional[int], Optional[int]]]:
    """-> (parcel_x, parcel_y, cell_r, cell_c) or None.

    cell_r/cell_c are None when the name has no sub-cell (a bare parcel, or a
    non-grid level)."""
    m = _FULL_RE.search(name)
    if m:
        return (_signed(m.group(1)), _signed(m.group(2)),
                int(m.group(3)), int(m.group(4)))
    bm = _BLOCK_RE.search(name)
    if bm:
        return (_signed(bm.group(1)), _signed(bm.group(2)), None, None)
    return None


def decode_block(name: str) -> Optional[Tuple[int, int]]:
    """Just the signed parcel index, or None."""
    m = _BLOCK_RE.search(name)
    return (_signed(m.group(1)), _signed(m.group(2))) if m else None


def is_land(name: str) -> bool:
    return bool(_LAND_RE.match(name))


def name_to_world_xy(name: str) -> Optional[Tuple[float, float]]:
    """PARCEL-CENTRE approximation in metres (dev/debug fallback only).

    The DB ``center_x/y`` is authoritative and always preferred (it is exact and
    covers off-grid tiles); this only resolves the parcel centre from the name,
    NOT the per-cell offset, so it can be off by up to ~1 km within a parcel."""
    d = decode(name)
    if d is None:
        return None
    bx, by = d[0], d[1]
    x_m = (bx * _STEP_UU + _X_OFF_UU) / 100.0
    y_m = (-by * _STEP_UU + _Y_OFF_UU) / 100.0
    return (x_m, y_m)
