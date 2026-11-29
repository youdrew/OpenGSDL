"""Vector Atlas - NeuroMap's long-term spatial memory (GSDL 2.0, Phase C v1).

A sparse world grid of AGGREGATED scene vectors in NeuroMap's OWN SQLite
(Saved/NeuroMap/atlas.sqlite). The division of labour stays the v2.3 one:
NeuroBrowser owns the encoders and the per-asset vector library; NeuroMap
stores only aggregation RESULTS (a cell's viewport-image vector and its
asset-coverage-weighted mean), each stamped with the NB model identity so a
library re-encode is detectable as drift instead of silently mixing spaces.

v1 is PASSIVE accumulation: every `viewport_gist` writes the cell the camera
stands in. The batch builder (stream_tiles sweep over the 5.5k-tile grid) is
deliberately deferred until the NB index rebuild lands - aggregating against
a stale library would bake wrong vectors into every cell.

Pure stdlib (sqlite3 + struct half-floats); no numpy in this plugin by design
(mirrors nb_client). Cosine over a few hundred f16 cells is sub-millisecond;
revisit only if the atlas ever grows past ~10k cells.

Cell addressing: `lod` selects the grid pitch (LOD0 = 16 m embodied cells,
LOD1 = 128 m tile-ish cells); cx/cy = floor(world/pitch). Empty cells are
simply absent.
"""

from __future__ import annotations

import json
import math
import sqlite3
import struct
import time
from contextlib import closing
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

CELL_M: Dict[int, float] = {0: 16.0, 1: 128.0}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS cells(
  lod        INTEGER NOT NULL,
  cx         INTEGER NOT NULL,
  cy         INTEGER NOT NULL,
  kind       TEXT    NOT NULL,          -- 'img' (whole-frame) | 'agg' (asset-weighted)
  dim        INTEGER NOT NULL,
  vec        BLOB    NOT NULL,          -- little-endian float16, L2-normalized
  model      TEXT    NOT NULL,          -- NB encoder identity (model@index_prefix)
  meta       TEXT    NOT NULL DEFAULT '{}',
  updated_at TEXT    NOT NULL,
  PRIMARY KEY (lod, cx, cy, kind)
);
"""


def pack_vec(vec: Sequence[float]) -> bytes:
    return struct.pack(f"<{len(vec)}e", *[float(v) for v in vec])


def unpack_vec(blob: bytes, dim: int) -> List[float]:
    return list(struct.unpack(f"<{dim}e", blob))


def cosine(a: Sequence[float], b: Sequence[float]) -> float:
    n = min(len(a), len(b))
    dot = sum(a[i] * b[i] for i in range(n))
    na = math.sqrt(sum(v * v for v in a[:n]))
    nb = math.sqrt(sum(v * v for v in b[:n]))
    if na <= 1e-12 or nb <= 1e-12:
        return 0.0
    return dot / (na * nb)


def cell_of(x_m: float, y_m: float, lod: int = 0) -> Tuple[int, int]:
    pitch = CELL_M.get(int(lod), CELL_M[0])
    return int(math.floor(x_m / pitch)), int(math.floor(y_m / pitch))


def cell_center(cx: int, cy: int, lod: int = 0) -> Tuple[float, float]:
    pitch = CELL_M.get(int(lod), CELL_M[0])
    return (cx + 0.5) * pitch, (cy + 0.5) * pitch


class AtlasStore:
    """One sqlite file; connections are per-call (the MCP server is
    single-threaded per request, and per-call connects keep the file safe to
    inspect from outside while the editor runs)."""

    def __init__(self, db_path: Path | str):
        self.path = Path(db_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._conn()) as c, c:
            c.executescript(_SCHEMA)

    def _conn(self) -> sqlite3.Connection:
        # NOTE: sqlite3's `with conn:` is a TRANSACTION, not a close - always
        # pair with contextlib.closing or Windows keeps the file handle and
        # tempdir cleanup (and editor-side inspection) fails.
        c = sqlite3.connect(str(self.path))
        c.row_factory = sqlite3.Row
        return c

    # ------------------------------------------------------------- writing

    def upsert(self, lod: int, cx: int, cy: int, kind: str,
               vec: Sequence[float], model: str,
               meta: Optional[Dict[str, Any]] = None) -> None:
        if not vec:
            raise ValueError("atlas upsert: empty vector")
        blob = pack_vec(vec)
        with closing(self._conn()) as c, c:
            c.execute(
                "INSERT INTO cells(lod,cx,cy,kind,dim,vec,model,meta,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(lod,cx,cy,kind) DO UPDATE SET "
                "dim=excluded.dim, vec=excluded.vec, model=excluded.model, "
                "meta=excluded.meta, updated_at=excluded.updated_at",
                (int(lod), int(cx), int(cy), str(kind), len(vec), blob,
                 str(model), json.dumps(meta or {}, ensure_ascii=False),
                 time.strftime("%Y-%m-%dT%H:%M:%S")))

    def write_at(self, x_m: float, y_m: float, kind: str,
                 vec: Sequence[float], model: str,
                 meta: Optional[Dict[str, Any]] = None,
                 lod: int = 0) -> Tuple[int, int]:
        cx, cy = cell_of(x_m, y_m, lod)
        self.upsert(lod, cx, cy, kind, vec, model, meta)
        return cx, cy

    # ------------------------------------------------------------- reading

    def query(self, vec: Sequence[float], top_k: int = 5,
              kind: Optional[str] = None, lod: Optional[int] = None,
              model: Optional[str] = None) -> List[Dict[str, Any]]:
        """Cosine-ranked cells, best first. Rows whose dim mismatches the query
        are skipped (a different encoder - incomparable, not zero-similar)."""
        sql = "SELECT * FROM cells"
        cond, args = [], []
        if kind is not None:
            cond.append("kind=?"); args.append(str(kind))
        if lod is not None:
            cond.append("lod=?"); args.append(int(lod))
        if model is not None:
            cond.append("model=?"); args.append(str(model))
        if cond:
            sql += " WHERE " + " AND ".join(cond)
        out: List[Dict[str, Any]] = []
        with closing(self._conn()) as c:
            for row in c.execute(sql, args):
                if int(row["dim"]) != len(vec):
                    continue
                cell_vec = unpack_vec(row["vec"], int(row["dim"]))
                try:
                    meta = json.loads(row["meta"])
                except (TypeError, ValueError):
                    meta = {}
                wx, wy = cell_center(int(row["cx"]), int(row["cy"]), int(row["lod"]))
                out.append({
                    "lod": int(row["lod"]), "cx": int(row["cx"]), "cy": int(row["cy"]),
                    "kind": row["kind"], "model": row["model"], "meta": meta,
                    "updated_at": row["updated_at"],
                    "center": (round(wx, 2), round(wy, 2)),
                    "score": round(cosine(vec, cell_vec), 4),
                })
        out.sort(key=lambda r: -r["score"])
        return out[:max(1, int(top_k))]

    def status(self) -> Dict[str, Any]:
        with closing(self._conn()) as c:
            total = c.execute("SELECT COUNT(*) FROM cells").fetchone()[0]
            by_kind = {r[0]: r[1] for r in
                       c.execute("SELECT kind, COUNT(*) FROM cells GROUP BY kind")}
            by_lod = {int(r[0]): r[1] for r in
                      c.execute("SELECT lod, COUNT(*) FROM cells GROUP BY lod")}
            models = [r[0] for r in
                      c.execute("SELECT DISTINCT model FROM cells ORDER BY model")]
            bbox = None
            row = c.execute(
                "SELECT lod, MIN(cx), MIN(cy), MAX(cx), MAX(cy) FROM cells "
                "GROUP BY lod ORDER BY COUNT(*) DESC LIMIT 1").fetchone()
            if row is not None and row[1] is not None:
                lod = int(row[0])
                pitch = CELL_M.get(lod, CELL_M[0])
                bbox = (round(row[1] * pitch, 1), round(row[2] * pitch, 1),
                        round((row[3] + 1) * pitch, 1), round((row[4] + 1) * pitch, 1))
            latest = c.execute(
                "SELECT MAX(updated_at) FROM cells").fetchone()[0]
        return {"path": str(self.path), "cells": int(total), "by_kind": by_kind,
                "by_lod": by_lod, "models": models, "bbox_m": bbox,
                "last_write": latest}
