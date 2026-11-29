"""Vector Atlas build store - the offline-build database (Impl Plan v1).

SEPARATE from NeuroMap's passive `atlas.sqlite` (the viewport_gist LOD grid).
This is the OFFLINE BUILD database for the large-world encoding pipeline: one row per
sublevel (block) with its geometry + build status + SVN stamp, and one row per
captured shot. It lives under Saved/NeuroMap/vector_atlas/<world>/ so it never
mixes with the passive-accumulation atlas, and so each World Composition world
gets its own DB (see ``atlas_root`` for why short level names collide across
worlds).

Division of labour (Impl Plan §3): geometry/coords/status are written by the
UE-embedded Python side (stdlib only); vectors are filled in later by the NB
environment over HTTP (B-scheme, nb_client). This module is pure stdlib.

The `blocks` table doubles as the MANIFEST: the manifest generator seeds every
row with geometry + status='pending'; the dashboard reads these rows back.

Schema mirrors spec §4 (blocks + shots) with the coordinate fields taken from
the authoritative LegacyLevelEditor APIs (get_level_pos_and_size2d /
get_level_type), NOT the spec's r{row}c{col} 16-way split (retired: 1 sublevel
= 1 block, 252 m).
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional

from vector_atlas import ownership
from vector_atlas import artifact_trash
from vector_atlas import shot_assets, image_state, capture_schedule


SCHEMA_VERSION = 4

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(
  key   TEXT PRIMARY KEY,
  value TEXT
);

-- one row per sublevel (= one .umap = one block, 252 m). Doubles as manifest.
CREATE TABLE IF NOT EXISTS blocks(
  level_name   TEXT PRIMARY KEY,      -- 'Heightmap_x01_y01_7_0' | 'SM_temple_01_tmp'
  block_name   TEXT,                  -- parent block 'Heightmap_x01_y01' (None for OTHER)
  sub_ix       INTEGER,               -- sublevel row index within block (None for OTHER)
  sub_iy       INTEGER,
  level_type   TEXT,                  -- LAND / UNDERGROUND / OTHER (get_level_type)
  center_x     REAL,                  -- world centre (m*100 uu), from pos + size/2
  center_y     REAL,
  size_x       REAL,                  -- real footprint uu (252 m std; varies for UG/OTHER)
  size_y       REAL,
  status       TEXT NOT NULL DEFAULT 'pending',  -- pending/captured/encoded/stale/error
  svn_rev      TEXT,                  -- SVN revision at last build (spec §7)
  captured_at  TEXT,
  encoded_at   TEXT,
  agg_vec      BLOB,                  -- asset-weighted mean, filled by NB side
  agg_dim      INTEGER,
  model        TEXT,                  -- 'model@index_prefix' sovereignty stamp
  description  TEXT,                  -- optional LLM/manual
  tags         TEXT,                  -- JSON array
  terrain      TEXT,                  -- JSON
  lighting     TEXT,                  -- JSON
  note         TEXT,
  updated_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_blocks_status ON blocks(status);
CREATE INDEX IF NOT EXISTS idx_blocks_block  ON blocks(block_name);
CREATE INDEX IF NOT EXISTS idx_blocks_type   ON blocks(level_type);

-- one row per shot (6 auto baseline + N user-annotated), spec §3/§4.
CREATE TABLE IF NOT EXISTS shots(
  shot_id      TEXT PRIMARY KEY,
  level_name   TEXT NOT NULL,         -- FK blocks.level_name
  source       TEXT NOT NULL,         -- 'auto' | 'user'
  height_band  TEXT,                  -- low / high
  pose_x REAL, pose_y REAL, pose_z REAL,
  pitch REAL, yaw REAL, roll REAL,
  fov          REAL,
  img_vec      BLOB, dim INTEGER, model TEXT,
  note         TEXT,
  author       TEXT,
  thumb_path   TEXT,
  full_path    TEXT,
  occluded     INTEGER DEFAULT 0,
  stale        INTEGER DEFAULT 0,
  primary_level TEXT,
  visible_levels TEXT,                 -- JSON array of real streaming Sublevels
  created_at   TEXT
);
CREATE INDEX IF NOT EXISTS idx_shots_block  ON shots(level_name);
CREATE INDEX IF NOT EXISTS idx_shots_source ON shots(level_name, source);

-- per-asset description embedding cache (Task B, description channel). One row
-- per UE asset PACKAGE path: NB's gemini/user description text embedded through
-- the FG-CLIP2 TEXT tower (same space as shots.img_vec, so the two channels and
-- a text query all live in one comparable space). Persisted so a re-run never
-- re-hits NB for an asset it already embedded (large-world has thousands of unique
-- assets); has_desc=0 caches the "NB has no description" answer too.
CREATE TABLE IF NOT EXISTS asset_desc(
  asset_path  TEXT PRIMARY KEY,
  has_desc    INTEGER NOT NULL DEFAULT 0,
  desc_text   TEXT,
  desc_vec    BLOB,
  dim         INTEGER,
  model        TEXT,                  -- 'model@index_prefix' sovereignty stamp
  updated_at  TEXT
);

-- per-(shot, asset) reverse index over shots.subjects (NB -> NM 机位反查).
-- A DETERMINISTIC FUNCTION of shots.subjects: every subjects writer rewrites
-- the shot's rows in the same transaction (shot_assets.replace_for_shot), and
-- every shots DELETE drops the index rows first (no FK cascade here). The
-- cloud merge rewrites per pushed shot (delete-then-insert) for the same
-- reason. frac = SUM of the asset's disjoint per-instance pixel shares (the
-- sky_fraction precedent); max_frac / n are display-only redundancy.
CREATE TABLE IF NOT EXISTS shot_assets(
  shot_id   TEXT NOT NULL,
  asset     TEXT NOT NULL,
  frac      REAL NOT NULL,
  max_frac  REAL NOT NULL,
  n         INTEGER NOT NULL,
  PRIMARY KEY (shot_id, asset)
);
CREATE INDEX IF NOT EXISTS idx_shot_assets_asset ON shot_assets(asset);

-- 兜底触发器：任何路径（面板手术、采集管道择优、手工 SQL、未来的新代码）
-- 删除 shots 行都连带清掉索引行。它跟随 DB 文件本身，与连接方是否记得调
-- shot_assets.delete_for_shots 无关——2026-09-03 事故：采集管道的通道变体
-- 择优漏删索引，pc11 积了 15 万孤儿行，推送合并时撞 UNIQUE 约束整批回滚。
-- 各删除点保留显式 delete_for_shots 调用（幂等双保险；老库在触发器落地前
-- 也靠它们）。触发器不建进 shot_assets.SCHEMA_SQL：那边常被测试单独用来
-- 建 shot_assets 一张表，而 CREATE TRIGGER 要求 shots 表已存在。
CREATE TRIGGER IF NOT EXISTS shots_cascade_shot_assets
AFTER DELETE ON shots BEGIN
  DELETE FROM shot_assets WHERE shot_id = OLD.shot_id;
END;
"""


def atlas_root(project_dir: str | Path) -> Path:
    """``Saved/NeuroMap/vector_atlas`` under the project - the root the
    per-world data directories hang off.

    WHY A PER-WORLD DIRECTORY (the bug this layout kills): this project has 7
    World Composition worlds (WLarge_N, WMedium, W4K_A, ...) whose sublevels are
    ALL named ``Heightmap_x<N>_y<N>_<I>_<J>``. A short level name is therefore
    unique ONLY inside one world - ``Heightmap_x1_y2_3_4`` is a different tile
    in WLarge_N vs WMedium. ``atlas_build.sqlite`` keys ``blocks``/``shots`` by that
    short name, so one flat DB cannot hold two worlds without primary-key
    collisions and cross-world data overwriting each other. Each world gets its
    own directory: ``vector_atlas/<WorldName>/atlas_build.sqlite``.
    """
    return Path(project_dir) / "Saved" / "NeuroMap" / "vector_atlas"


def current_world(project_dir: str | Path) -> Optional[str]:
    """The world the atlas should target, from the pointer file then the env.

    Priority: ``current_world.txt`` (a one-line short name like ``WLarge_N``,
    written by the C++ side when the Shots panel opens / the world switches) is
    more trustworthy than ``NEUROMAP_WORLD`` (the operator override for
    headless runs), because the file reflects what the editor is *actually*
    looking at. Returns None when neither is available - callers must then
    resolve explicitly rather than guess.
    """
    pointer = atlas_root(project_dir) / "current_world.txt"
    if pointer.is_file():
        name = pointer.read_text(encoding="utf-8").strip()
        if name:
            return name
    return os.environ.get("NEUROMAP_WORLD") or None


class WorldResolutionError(RuntimeError):
    """No world could be determined for the per-world atlas layout.

    A ``RuntimeError`` (not ``SystemExit``) on purpose: the read-only panel
    wraps its whole body in ``except Exception`` and must turn a missing world
    into a clean ``{"ok": false}`` document, not a traceback.
    """


def resolve_world(project_dir: str | Path, world: Optional[str] = None) -> str:
    """Resolve which world the atlas should target, or raise a clear error.

    Priority: explicit ``world`` arg > ``current_world.txt`` > ``NEUROMAP_WORLD``.
    It NEVER guesses and NEVER falls back to the old flat ``vector_atlas/``
    path - a silent fallback would write WMedium data into the WLarge_N DB, which is
    exactly the cross-world corruption this layout exists to prevent.

    The result is validated as a SHORT name, because the difference between a
    short name and a package path is invisible until it has already scattered a
    database across the disk: ``Path(atlas_root) / "/Game/PreviewMap/WMedium/WMedium"``
    silently discards the atlas root (pathlib resets on an absolute component)
    and yields ``D:/Game/PreviewMap/WMedium/WMedium``. That is exactly what a first-time
    init did once - it seeded 2957 blocks into a directory nobody would ever
    read. A caller holding a package path must pass ``name.rpartition("/")[2]``.

    Raises ``WorldResolutionError`` (a ``RuntimeError``, so callers that wrap
    everything in ``except Exception`` - e.g. the read-only panel - still turn
    it into a clean error document rather than a traceback).
    """
    if world:
        return _validate_world_name(world)
    resolved = current_world(project_dir)
    if resolved:
        return _validate_world_name(resolved)
    raise WorldResolutionError(
        "NeuroMap: cannot determine the current World Composition world. "
        "Open the target world in the editor and open the NeuroMap Shots "
        "panel once (it writes vector_atlas/current_world.txt), or pass "
        "--world <name>, or set NEUROMAP_WORLD."
    )


def _validate_world_name(world: str) -> str:
    """A world name must be one path component - see ``resolve_world``."""
    name = world.strip()
    if not name or name in (".", ".."):
        raise WorldResolutionError(
            "NeuroMap: empty or degenerate world name {!r}.".format(world))
    if "/" in name or "\\" in name or ":" in name:
        raise WorldResolutionError(
            "NeuroMap: world name {!r} is a path, not a short name. Pass the "
            "world's package short name (e.g. 'WMedium'), not its package path "
            "('/Game/PreviewMap/WMedium/WMedium'). Joining a path here would escape "
            "the atlas root and write the DB somewhere nobody reads."
            .format(world))
    return name


def world_atlas_dir(project_dir: str | Path, world: Optional[str] = None) -> Path:
    """``vector_atlas/<world>/``, created on demand so callers can drop files
    straight in. This is the single source of truth for the per-world layout."""
    d = atlas_root(project_dir) / resolve_world(project_dir, world)
    d.mkdir(parents=True, exist_ok=True)
    return d


def default_db_path(project_dir: str | Path, world: Optional[str] = None) -> Path:
    """``vector_atlas/<world>/atlas_build.sqlite`` under the project (see
    ``atlas_root`` for why it is world-scoped, not flat)."""
    return world_atlas_dir(project_dir, world) / "atlas_build.sqlite"


def project_root(start: Optional[Path] = None) -> Path:
    """Resolve the UE project root -- the directory holding a ``*.uproject``.

    Honours ``NEUROMAP_PROJECT_DIR`` if set; otherwise walks up from ``start``
    (default: this file) to the nearest ancestor that contains a ``*.uproject``.
    Layout-agnostic: works for a flat ``Plugins/NeuroMap`` install AND for the
    GSDL meta-plugin's ``Plugins/<wrapper>/Plugins/NeuroMap`` nesting. Use this
    instead of hard-coded ``parents[N]`` (depth-dependent) or absolute
    ``D:\\...`` paths (machine-dependent).
    """
    env = os.environ.get("NEUROMAP_PROJECT_DIR")
    if env:
        return Path(env)
    here = (start or Path(__file__)).resolve()
    for p in [here, *here.parents]:
        if any(p.glob("*.uproject")):
            return p
    raise SystemExit(
        "NeuroMap: cannot locate a *.uproject above {}; set NEUROMAP_PROJECT_DIR.".format(here))


class BuildStore:
    """One sqlite file; per-call connections (keeps the file inspectable from
    outside while the editor holds it, mirrors AtlasStore's discipline)."""

    def __init__(self, db_path: Path | str, *, backfill_assets: bool = True):
        self.path = Path(db_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.backup_path: Optional[Path] = None
        if self._needs_schema_migration():
            self.backup_path = self._backup_before_migration()
        with closing(self._conn()) as c, c:
            c.executescript(_SCHEMA)
            # additive migrations for DBs created before a column existed
            # (CREATE IF NOT EXISTS never retrofits columns):
            #   assets - per-block asset roster JSON [{short, asset, cls, n,
            #   area}], captured by Stage 1 from the block probe so Stage 2
            #   (offline NB encoding) can build agg weights WITHOUT the editor.
            self._ensure_column(c, "blocks", "assets", "TEXT")
            #   subjects - per-shot hitmask coverage JSON [{actor, asset,
            #   frac, level?}] (viewport render path only) - feeds the
            #   in-editor shots panel's "what is in this view" column.
            self._ensure_column(c, "shots", "subjects", "TEXT")
            #   anno_id - user-annotation identity: the shots panel inserts a
            #   pending source='user' row and mirrors its pose to annotations.json;
            #   Stage 1 fills that row's image paths. Re-runs upsert instead of
            #   duplicating, and the panel can distinguish a gray pending mark.
            self._ensure_column(c, "shots", "anno_id", "TEXT")
            #   desc_vec / desc_dim / desc_model - the description channel
            #   (Task B): a per-shot coverage-weighted mean of its visible
            #   assets' description vectors (FG-CLIP2 text tower), same space as
            #   img_vec. blocks gets the block-level aggregate of the same.
            self._ensure_column(c, "shots", "desc_vec", "BLOB")
            self._ensure_column(c, "shots", "desc_dim", "INTEGER")
            self._ensure_column(c, "shots", "desc_model", "TEXT")
            self._ensure_column(c, "blocks", "desc_agg_vec", "BLOB")
            self._ensure_column(c, "blocks", "desc_agg_dim", "INTEGER")
            self._ensure_column(c, "blocks", "desc_model", "TEXT")
            #   aim_x / aim_y / ground_offset - the OFFLINE SEED intent
            #   (source='seed' rows). A seed row is a pose PLANNED from the
            #   block footprint alone (no editor probe): pose_z is a nominal
            #   placeholder and the offline commandlet resolves the real Z by
            #   ground trace (pose_z := ground + ground_offset), raises the
            #   camera when the forward view is blocked, then re-aims pitch at
            #   (aim_x, aim_y) on the ground. Ground_offset is in uu; aim_* in
            #   uu world. NULL on non-seed rows (they carry a captured pose).
            self._ensure_column(c, "shots", "aim_x", "REAL")
            self._ensure_column(c, "shots", "aim_y", "REAL")
            self._ensure_column(c, "shots", "ground_offset", "REAL")
            #   sky_frac - post-capture audit: fraction of the frame covered by
            #   sky assets (+ proxy-less void), computed from the hit-proxy
            #   subjects at ingest. The 撒点 design rule is "no more than 80%
            #   sky"; the panel badges shots that break it.
            self._ensure_column(c, "shots", "sky_frac", "REAL")
            #   grid_cx/... - the RECTIFIED lattice footprint (uu) written by
            #   vector_atlas.grid_fit. center_x/size_x keep the raw actor-union
            #   scan box (display/debug); pose seeding must use grid_* because
            #   the raw box balloons whenever an actor spills past the tile.
            self._ensure_column(c, "blocks", "grid_cx", "REAL")
            self._ensure_column(c, "blocks", "grid_cy", "REAL")
            self._ensure_column(c, "blocks", "grid_sx", "REAL")
            self._ensure_column(c, "blocks", "grid_sy", "REAL")
            # Shot ownership is independent from the capture-ledger
            # shots.level_name compatibility column.
            self._ensure_column(c, "shots", "primary_level", "TEXT")
            self._ensure_column(c, "shots", "visible_levels", "TEXT")
            #   gme_vec / roster_vec - the two ALTERNATIVE retrieval channels
            #   selected by the encoder benchmark
            #   (research/vector-atlas-benchmark, Task A/B/C).
            #   They sit BESIDE img_vec, never replacing it: img_vec (FG-CLIP2)
            #   stays the fallback so an un-ingested DB keeps working.
            #     gme_vec    1536-d, GME (Alibaba-NLP/gme-Qwen2-VL-2B-Instruct)
            #                image tower over the shot PNG. Benchmark: best on
            #                HUMAN-written atmosphere/affordance queries and the
            #                only channel with loc_err = 0 m there.
            #     roster_vec 1024-d, BGE-M3 over the shot's R3 roster PROSE
            #                (subject labels + coverage + screen position woven
            #                into a sentence -- t2_roster_only.build_roster_texts).
            #                Benchmark: best on object/species-name queries.
            #   ⚠️ THREE INCOMPATIBLE SPACES. A query vector may only be compared
            #   against the channel encoded by the SAME tower, and the *_model
            #   stamp is the only safe discriminator: roster_vec (BGE-M3) and
            #   img_vec (fg-clip2-large) are BOTH 1024-d, so a dimension check
            #   does NOT catch a cross-space mix-up -- it would return plausible
            #   but meaningless cosines. Readers must gate on the stamp.
            self._ensure_column(c, "shots", "gme_vec", "BLOB")
            self._ensure_column(c, "shots", "gme_dim", "INTEGER")
            self._ensure_column(c, "shots", "gme_model", "TEXT")
            self._ensure_column(c, "shots", "roster_vec", "BLOB")
            self._ensure_column(c, "shots", "roster_dim", "INTEGER")
            self._ensure_column(c, "shots", "roster_model", "TEXT")
            c.execute(
                "INSERT INTO meta(key,value) VALUES('schema_version',?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (str(SCHEMA_VERSION),))
        # A just-migrated legacy atlas has an EMPTY shot_assets: the table is
        # new and no writer has produced rows yet. The index is a
        # deterministic function of shots.subjects, so derive it here
        # (seconds for the large-world atlas) instead of leaving every boolean query
        # to answer 0 until someone remembers a manual backfill script. Fresh
        # atlases (no shots yet) and already-indexed ones no-op on this check.
        # The panel subprocess never constructs BuildStore (mode=ro), so this
        # fires on the first capture/push/backfill process to open the DB -
        # view-only machines are covered by shot_query's index_empty advisory.
        if backfill_assets:
            with closing(self._conn()) as c, c:
                has_shots = c.execute("SELECT 1 FROM shots LIMIT 1").fetchone()
                has_rows = c.execute(
                    "SELECT 1 FROM shot_assets LIMIT 1").fetchone()
                if has_shots and not has_rows:
                    shot_assets.rebuild(c, log=lambda _m: None)

    def _needs_schema_migration(self) -> bool:
        """Inspect without mutation so a legacy file can be backed up first."""
        if not self.path.exists() or self.path.stat().st_size == 0:
            return False
        with closing(sqlite3.connect(str(self.path))) as c:
            tables = {
                row[0]
                for row in c.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            if not {"meta", "blocks", "shots", "asset_desc",
                    "shot_assets"} <= tables:
                return True
            block_cols = {
                row[1] for row in c.execute("PRAGMA table_info(blocks)")
            }
            shot_cols = {
                row[1] for row in c.execute("PRAGMA table_info(shots)")
            }
            if not {
                "assets",
                "desc_agg_vec",
                "desc_agg_dim",
                "desc_model",
                "grid_cx",
                "grid_cy",
                "grid_sx",
                "grid_sy",
            } <= block_cols or not {
                "subjects",
                "anno_id",
                "desc_vec",
                "desc_dim",
                "desc_model",
                "aim_x",
                "aim_y",
                "ground_offset",
                "primary_level",
                "visible_levels",
                "sky_frac",
                "gme_vec",
                "gme_dim",
                "gme_model",
                "roster_vec",
                "roster_dim",
                "roster_model",
            } <= shot_cols:
                return True
            version = c.execute(
                "SELECT value FROM meta WHERE key='schema_version'"
            ).fetchone()
            return not version or str(version[0]) != str(SCHEMA_VERSION)

    def _backup_before_migration(self) -> Path:
        """Create one recoverable SQLite backup before any schema write."""
        backup = self.path.with_name(
            "{}.pre-schema-v{}.sqlite".format(self.path.stem, SCHEMA_VERSION)
        )
        if backup.exists():
            return backup
        with closing(sqlite3.connect(str(self.path))) as source:
            with closing(sqlite3.connect(str(backup))) as destination:
                source.backup(destination)
        return backup

    @staticmethod
    def _ensure_column(conn: sqlite3.Connection, table: str,
                       col: str, decl: str) -> None:
        cols = {r[1] for r in conn.execute(
            "PRAGMA table_info({})".format(table))}
        if col not in cols:
            conn.execute("ALTER TABLE {} ADD COLUMN {} {}".format(
                table, col, decl))

    def _conn(self) -> sqlite3.Connection:
        # busy timeout 180s: capture ingest / encode / push-merge all write the
        # same file from different processes; the 5s default turned any overlap
        # into an instant "database is locked" (256-block job lost 2026-09-04).
        c = sqlite3.connect(str(self.path), timeout=180)
        c.row_factory = sqlite3.Row
        return c

    def _ro_conn(self) -> sqlite3.Connection:
        """Read-only connection (mode=ro, uri=True). Safe to open from a reader
        (the web panel) while a capture worker is writing via _conn - SQLite
        holds no long write lock, and a ro reader never escalates one."""
        uri = "file:{}?mode=ro".format(str(self.path).replace("\\", "/"))
        c = sqlite3.connect(uri, uri=True, timeout=180)
        c.row_factory = sqlite3.Row
        return c

    # --------------------------------------------------------------- manifest

    def seed_blocks(self, rows: Iterable[Dict[str, Any]]) -> int:
        """Upsert manifest rows (geometry + status). Preserves an existing
        row's build columns (status/vectors/svn) on conflict - re-seeding after
        a map change only refreshes geometry, never wipes progress. Brand-new
        level_names arrive as status='pending'. Returns rows written."""
        now = time.strftime("%Y-%m-%dT%H:%M:%S")
        n = 0
        with closing(self._conn()) as c, c:
            for r in rows:
                c.execute(
                    "INSERT INTO blocks(level_name,block_name,sub_ix,sub_iy,"
                    "level_type,center_x,center_y,size_x,size_y,status,updated_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?, 'pending', ?) "
                    "ON CONFLICT(level_name) DO UPDATE SET "
                    "block_name=excluded.block_name, sub_ix=excluded.sub_ix, "
                    "sub_iy=excluded.sub_iy, level_type=excluded.level_type, "
                    "center_x=excluded.center_x, center_y=excluded.center_y, "
                    "size_x=excluded.size_x, size_y=excluded.size_y, "
                    "updated_at=excluded.updated_at",
                    (r["level_name"], r.get("block_name"), r.get("sub_ix"),
                     r.get("sub_iy"), r.get("level_type"),
                     r.get("center_x"), r.get("center_y"),
                     r.get("size_x"), r.get("size_y"), now))
                n += 1
        return n

    def sync_sublevel_roster(
        self,
        rows: Iterable[Dict[str, Any]],
        *,
        map_name: str = "",
        map_package: str = "",
    ) -> Dict[str, Any]:
        """Synchronize the complete authoritative streaming-Sublevel roster.

        Historic shot/image rows are retained.  Shots whose capture-ledger
        level is no longer in the roster become stale, and only retired GRID
        manifest rows are removed.
        """
        roster = [dict(row) for row in rows]
        names = {str(row.get("level_name") or "") for row in roster}
        if not roster or "" in names or len(names) != len(roster):
            raise ValueError("authoritative Sublevel roster cannot be empty")
        if any(
            row.get("level_type") not in (None, "SUBLEVEL")
            or "__g" in str(row.get("level_name"))
            for row in roster
        ):
            raise ValueError("authoritative roster accepts real Sublevels only")

        now = time.strftime("%Y-%m-%dT%H:%M:%S")
        with closing(self._conn()) as c, c:
            for row in roster:
                c.execute(
                    "INSERT INTO blocks(level_name,block_name,sub_ix,sub_iy,"
                    "level_type,center_x,center_y,size_x,size_y,status,updated_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,'pending',?) "
                    "ON CONFLICT(level_name) DO UPDATE SET "
                    "block_name=excluded.block_name, sub_ix=NULL, sub_iy=NULL, "
                    "level_type='SUBLEVEL', center_x=excluded.center_x, "
                    "center_y=excluded.center_y, size_x=excluded.size_x, "
                    "size_y=excluded.size_y, updated_at=excluded.updated_at",
                    (
                        row["level_name"],
                        row.get("block_name") or map_name,
                        None,
                        None,
                        "SUBLEVEL",
                        row.get("center_x"),
                        row.get("center_y"),
                        row.get("size_x"),
                        row.get("size_y"),
                        now,
                    ),
                )

            placeholders = ",".join("?" for _ in names)
            stale = c.execute(
                "UPDATE shots SET stale=1 WHERE stale=0 "
                "AND level_name NOT IN ({})".format(
                    placeholders
                ),
                sorted(names),
            ).rowcount
            retired = c.execute(
                "UPDATE blocks SET level_type='RETIRED', status='stale', "
                "updated_at=? WHERE level_type='SUBLEVEL' "
                "AND level_name NOT IN ({})".format(placeholders),
                [now, *sorted(names)],
            ).rowcount
            removed = c.execute(
                "DELETE FROM blocks WHERE level_type='GRID' "
                "AND level_name NOT IN ({})".format(placeholders),
                sorted(names),
            ).rowcount
            for key, value in (
                ("map_name", map_name),
                ("map_package", map_package),
                ("sublevel_roster", json.dumps(sorted(names), ensure_ascii=False)),
                ("sublevel_roster_synced_at", now),
            ):
                c.execute(
                    "INSERT INTO meta(key,value) VALUES(?,?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (key, value),
                )
        return {
            "levels": sorted(names, key=lambda name: (name.casefold(), name)),
            "stale_shots": max(0, stale),
            "retired_sublevel_rows": max(0, retired),
            "removed_grid_rows": max(0, removed),
        }

    def known_level_names(self) -> List[str]:
        with closing(self._conn()) as c:
            return [r[0] for r in c.execute("SELECT level_name FROM blocks")]

    def authoritative_level_names(self) -> List[str]:
        with closing(self._conn()) as c:
            return [
                row[0]
                for row in c.execute(
                    "SELECT level_name FROM blocks WHERE level_type='SUBLEVEL' "
                    "ORDER BY level_name COLLATE NOCASE, level_name"
                )
            ]

    def real_level_names(self) -> List[str]:
        """The one authoritative definition of captureable Sublevel rows."""
        with closing(self._conn()) as c:
            return [
                row[0]
                for row in c.execute(
                    "SELECT level_name FROM blocks "
                    "WHERE COALESCE(level_type,'') NOT IN ('GRID','RETIRED') "
                    "ORDER BY level_name COLLATE NOCASE, level_name"
                )
            ]

    def get_meta(self, key: str, default: Optional[str] = None) -> Optional[str]:
        with closing(self._conn()) as c:
            row = c.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
            return row[0] if row else default

    def set_meta(self, key: str, value: Any) -> None:
        with closing(self._conn()) as c, c:
            c.execute(
                "INSERT INTO meta(key,value) VALUES(?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, str(value)),
            )

    def repair_ownership(self, log=None) -> int:
        """Re-resolve ownership for legacy shot rows. Returns rows updated.

        WRITE-SIDE ONLY, and deliberately so. This repair used to live inside
        ``panel_export.export()`` - i.e. it ran whenever the panel's data was
        regenerated, which made a *reader* silently open a write connection.
        Now that the Shots panel queries the DB directly (mode=ro), that is no
        longer acceptable: a reader must never take a write lock on a DB the
        capture pipeline may be writing.

        So the pipelines call this explicitly after an ingest. Idempotent - a
        second run over a repaired DB updates 0 rows - so calling it once per
        batch is cheap and safe. Do NOT call it from a query path.
        """
        with closing(self._conn()) as c, c:
            return ownership.repair(c, log=log)

    def stale_targets(self) -> Dict[str, str]:
        """Per-block SVN revision that a new capture must cover before push."""
        prefix = "stale_target_svn_rev:"
        with closing(self._conn()) as c:
            return {row[0][len(prefix):]: row[1] for row in c.execute(
                "SELECT key,value FROM meta WHERE key GLOB ?", (prefix + "*",))}

    def mark_stale(self, level_names: Iterable[str], note: str = "",
                   target_revs: Optional[Dict[str, int]] = None) -> int:
        """Flag sublevels whose SVN changed as needing a re-scan. Only touches
        auto-build status; does not delete anything."""
        now = time.strftime("%Y-%m-%dT%H:%M:%S")
        names = list(level_names)
        if not names:
            return 0
        with closing(self._conn()) as c, c:
            c.executemany(
                "UPDATE blocks SET status='stale', note=?, updated_at=? "
                "WHERE level_name=?",
                [(note, now, n) for n in names])
            for name in names:
                key = "stale_target_svn_rev:" + name
                target = (target_revs or {}).get(name)
                capture_schedule.note_invalidation(c, name, target)
                if target is None:
                    # An unknown new invalidation must not inherit an older,
                    # easier threshold and accidentally look resolved.
                    c.execute("DELETE FROM meta WHERE key=?", (key,))
                    continue
                previous = c.execute("SELECT value FROM meta WHERE key=?",
                                     (key,)).fetchone()
                target = int(target)
                if target >= 0 and previous and str(previous[0]).isdigit():
                    target = max(target, int(previous[0]))
                c.execute("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)",
                          (key, str(target)))
        return len(names)

    def set_svn_rev(self, level_name: str, rev: str) -> None:
        with closing(self._conn()) as c, c:
            c.execute("UPDATE blocks SET svn_rev=?, updated_at=? WHERE level_name=?",
                      (rev, time.strftime("%Y-%m-%dT%H:%M:%S"), level_name))

    def set_svn_revs(self, revs: Dict[str, Any]) -> int:
        """Stamp several sublevels with the revision their shots were taken from.

        This is the baseline the whole freshness signal rests on: without it
        there is nothing to compare today's level against, and 「采集后又被改过」
        can never be answered. It is written at INGEST - the moment shots for a
        level land - because that, and not the manifest seeding, is when we
        learn which content the pictures actually depict.
        """
        if not revs:
            return 0
        now = time.strftime("%Y-%m-%dT%H:%M:%S")
        with closing(self._conn()) as c, c:
            c.executemany(
                "UPDATE blocks SET svn_rev=?, updated_at=? WHERE level_name=?",
                [(str(r), now, n) for n, r in revs.items()])
        return len(revs)

    # ---------------------------------------------------------------- reading

    def all_blocks(self) -> List[Dict[str, Any]]:
        with closing(self._conn()) as c:
            return [dict(r) for r in c.execute(
                "SELECT level_name,block_name,sub_ix,sub_iy,level_type,"
                "center_x,center_y,size_x,size_y,status,svn_rev,captured_at,"
                "encoded_at,updated_at,note,"
                # grid_* is the rectified lattice footprint pose seeding MUST
                # use (see the schema note above); the collector sweep plans
                # from these, so all_blocks has to carry them.
                "grid_cx,grid_cy,grid_sx,grid_sy "
                "FROM blocks ORDER BY level_name")]

    def status_counts(self) -> Dict[str, int]:
        with closing(self._conn()) as c:
            return {r[0]: r[1] for r in c.execute(
                "SELECT status, COUNT(*) FROM blocks GROUP BY status")}

    def stats(self) -> Dict[str, Any]:
        with closing(self._conn()) as c:
            total = c.execute("SELECT COUNT(*) FROM blocks").fetchone()[0]
            by_type = {r[0]: r[1] for r in c.execute(
                "SELECT level_type, COUNT(*) FROM blocks GROUP BY level_type")}
            shots = c.execute("SELECT COUNT(*) FROM shots").fetchone()[0]
        return {"path": str(self.path), "blocks": total,
                "by_status": self.status_counts(), "by_type": by_type,
                "shots": shots, "schema_version": SCHEMA_VERSION}

    # ----------------------------------------------- web-panel read accessors
    #
    # These use the read-only connection so the panel's /api/state, /api/block
    # and /api/query can answer safely while a capture sweep is writing. They
    # are pure SELECTs; nothing here mutates the DB.

    def get_block(self, level_name: str) -> Optional[Dict[str, Any]]:
        """One block row by level_name (read-only), or None."""
        with closing(self._ro_conn()) as c:
            r = c.execute(
                "SELECT level_name,block_name,sub_ix,sub_iy,level_type,"
                "center_x,center_y,size_x,size_y,status,svn_rev,captured_at,"
                "encoded_at,updated_at,note,"
                "grid_cx,grid_cy,grid_sx,grid_sy "
                "FROM blocks WHERE level_name=?",
                (level_name,)).fetchone()
            return dict(r) if r else None

    def shots_for(self, level_name: str) -> List[Dict[str, Any]]:
        """All shots for one block (read-only). Mirrors panel_export's shot
        SELECT (positions stay in uu; the panel divides by 100 for display)."""
        with closing(self._ro_conn()) as c:
            return [dict(r) for r in c.execute(
                "SELECT shot_id, level_name, source, height_band, pose_x, pose_y,"
                " pose_z, pitch, yaw, roll, fov, occluded, subjects, full_path,"
                " primary_level, visible_levels, created_at, model, anno_id,"
                " aim_x, aim_y, ground_offset, sky_frac, note,"
                " " + image_state.encoded_sql(c) + " AS encoded, desc_vec IS NOT NULL AS desc_encoded"
                " FROM shots WHERE level_name=? AND stale=0 ORDER BY shot_id",
                (level_name,))]

    # ------------------------------------------------ web-panel write helpers
    #
    # Panel-driven DB surgery (删除撒点 / 删除机位 / 整块重置). Deleting shots
    # invalidates the block-level rollup AND its aggregate vectors, so both are
    # recomputed/cleared in the same transaction - the map never shows a stale
    # status after surgery.

    # capture artifacts that ride along with one shot image
    _SIDE_SUFFIXES = ("_mask.png", "_hp.json")

    def _shot_files(self, row: Dict[str, Any]) -> List[Path]:
        out: List[Path] = []
        seen = set()
        for key in ("full_path", "thumb_path"):
            v = row.get(key)
            if not v or v in seen:
                continue
            seen.add(v)
            p = Path(v)
            stem = p.name[:-4] if p.name.lower().endswith(".png") else p.name
            candidates = [p] + [p.with_name(stem + suf) for suf in self._SIDE_SUFFIXES]
            for candidate in candidates:
                # Cloud copies retain the producer's absolute project path.
                # Resolve each sidecar independently, including when its PNG
                # is already missing. ArtifactTrash still enforces containment.
                relocated, _reason = image_state.resolve_image_path(candidate, self.path)
                out.append(relocated or candidate)
        return out

    def _stage_files(
        self, rows: List[Dict[str, Any]]
    ) -> artifact_trash.ArtifactTrash:
        """Move atlas-owned artifacts to a recoverable transaction area."""
        plan = artifact_trash.ArtifactTrash(self.path.parent)
        paths = []
        for row in rows:
            paths.extend(self._shot_files(row))
        plan.stage(paths)
        return plan

    def _recompute_block_status(self, c: sqlite3.Connection,
                                level_name: str) -> str:
        """Re-derive blocks.status from the shots that REMAIN, clear aggregate
        vectors (they averaged the deleted shots), and return the new status."""
        now = time.strftime("%Y-%m-%dT%H:%M:%S")
        r = c.execute(
            "SELECT SUM(CASE WHEN stale=0 THEN 1 ELSE 0 END) live,"
            " SUM(CASE WHEN full_path IS NOT NULL AND full_path<>'' AND stale=0 THEN 1 ELSE 0 END) cap,"
            " SUM(CASE WHEN " + image_state.encoded_sql(c) + " AND stale=0 THEN 1 ELSE 0 END) enc"
            " FROM shots WHERE level_name=?", (level_name,)).fetchone()
        live, cap, enc = (int(r[0] or 0), int(r[1] or 0), int(r[2] or 0))
        if live > 0 and enc == live:
            status = "encoded"
        elif cap > 0:
            status = "captured"
        else:
            status = "pending"   # nothing, or only un-captured seed poses
        c.execute(
            "UPDATE blocks SET status=?, agg_vec=NULL, agg_dim=NULL,"
            " desc_agg_vec=NULL, desc_agg_dim=NULL,"
            " captured_at=CASE WHEN ?>0 THEN captured_at ELSE NULL END,"
            " encoded_at=CASE WHEN ?='encoded' THEN encoded_at ELSE NULL END,"
            " updated_at=? WHERE level_name=?",
            (status, cap, status, now, level_name))
        return status

    def delete_shots(self, shot_ids: Iterable[str],
                     delete_files: bool = False) -> Dict[str, Any]:
        """Delete shot rows by id (seed poses AND captured shots alike); with
        ``delete_files`` also unlink their PNG/mask/hp artifacts (vector_atlas
        dir only). Recomputes every touched block's status."""
        ids = [s for s in shot_ids if s]
        if not ids:
            return {"deleted": 0, "files_deleted": 0, "levels": {}}
        file_plans: List[artifact_trash.ArtifactTrash] = []
        with closing(self._conn()) as c:
            try:
                c.execute("BEGIN IMMEDIATE")
                result = self._delete_shots_locked(
                    c, ids, file_plans, delete_files=delete_files
                )
                c.commit()
            except Exception as error:
                c.rollback()
                try:
                    artifact_trash.rollback_all(file_plans)
                except RuntimeError as rollback_error:
                    raise RuntimeError(
                        "{}; artifact rollback also failed: {}".format(
                            error, rollback_error
                        )
                    ) from error
                raise
        result["warnings"] = artifact_trash.commit_all(file_plans)
        return result

    def _delete_shots_locked(
        self,
        c: sqlite3.Connection,
        ids: List[str],
        file_plans: List[artifact_trash.ArtifactTrash],
        delete_files: bool = False,
        before_delete: Optional[
            Callable[[List[Dict[str, Any]]], None]
        ] = None,
    ) -> Dict[str, Any]:
        """Delete under a caller-owned ``BEGIN IMMEDIATE`` transaction.

        The callback lets the application boundary update annotations after
        artifact cleanup but before DELETE. No DB writer can insert a capture
        between this row snapshot and the mutation.
        """
        ph = ",".join("?" * len(ids))
        rows = [dict(r) for r in c.execute(
            "SELECT shot_id, level_name, full_path, thumb_path, anno_id "
            "FROM shots WHERE shot_id IN ({})".format(ph), ids)]
        plan = self._stage_files(rows) if delete_files else None
        if plan is not None:
            file_plans.append(plan)
        files = plan.count if plan is not None else 0
        if before_delete is not None:
            before_delete(rows)
        shot_assets.delete_for_shots(c, ids)
        c.execute("DELETE FROM shots WHERE shot_id IN ({})".format(ph), ids)
        levels = {}
        for lv in sorted({r["level_name"] for r in rows}):
            levels[lv] = self._recompute_block_status(c, lv)
        return {
            "deleted": len(rows),
            "deleted_shot_ids": [row["shot_id"] for row in rows],
            "files_deleted": files,
            "levels": levels,
            "annotation_ids": sorted({
                row["anno_id"] for row in rows if row.get("anno_id")
            }),
        }

    def reset_level_shots(self, level_name: str,
                          delete_files: bool = False) -> Dict[str, Any]:
        """Drop ALL shots of one block (撒点 rows included) and reset it to
        pending - the panel's 整块清空 operation."""
        file_plans: List[artifact_trash.ArtifactTrash] = []
        with closing(self._conn()) as c:
            try:
                c.execute("BEGIN IMMEDIATE")
                result = self._reset_level_shots_locked(
                    c, level_name, file_plans, delete_files=delete_files
                )
                c.commit()
            except Exception as error:
                c.rollback()
                try:
                    artifact_trash.rollback_all(file_plans)
                except RuntimeError as rollback_error:
                    raise RuntimeError(
                        "{}; artifact rollback also failed: {}".format(
                            error, rollback_error
                        )
                    ) from error
                raise
        result["warnings"] = artifact_trash.commit_all(file_plans)
        return result

    def _reset_level_shots_locked(
        self,
        c: sqlite3.Connection,
        level_name: str,
        file_plans: List[artifact_trash.ArtifactTrash],
        delete_files: bool = False,
        before_delete: Optional[
            Callable[[List[Dict[str, Any]]], None]
        ] = None,
    ) -> Dict[str, Any]:
        """Level-clear twin of :meth:`_delete_shots_locked`."""
        rows = [dict(r) for r in c.execute(
            "SELECT shot_id, level_name, full_path, thumb_path, anno_id "
            "FROM shots WHERE level_name=?", (level_name,))]
        plan = self._stage_files(rows) if delete_files else None
        if plan is not None:
            file_plans.append(plan)
        files = plan.count if plan is not None else 0
        if before_delete is not None:
            before_delete(rows)
        shot_assets.delete_where_shot(c, "level_name=?", (level_name,))
        c.execute("DELETE FROM shots WHERE level_name=?", (level_name,))
        status = self._recompute_block_status(c, level_name)
        return {
            "deleted": len(rows),
            "deleted_shot_ids": [row["shot_id"] for row in rows],
            "files_deleted": files,
            "levels": {level_name: status},
            "annotation_ids": sorted({
                row["anno_id"] for row in rows if row.get("anno_id")
            }),
        }
