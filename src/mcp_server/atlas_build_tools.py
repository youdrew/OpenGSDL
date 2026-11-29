"""atlas_build_status / atlas_build_search - MCP read path for the OFFLINE
large-world encoding library (Saved/NeuroMap/vector_atlas/atlas_build.sqlite).

This is a DIFFERENT store from the passive `atlas.sqlite` that
`viewport_gist` accumulates and `semantic_search(scope="world")` reads:

  atlas.sqlite        passive LOD-grid cells, written while flying around;
                      one img/agg vector per visited viewport cell.
  atlas_build.sqlite  the deliberate offline build (run_stage1 capture +
                      encode_stage2 NB encoding): one row per sublevel/block
                      (5514 for WLarge) and one row per captured shot, each shot
                      carrying THREE channels in one FG-CLIP2 space -
                        img_vec   whole-frame image tower (look / mood)
                        desc_vec  coverage-weighted asset descriptions (content)
                      fused by RRF at query time (rank fusion, scale-invariant),
                      plus block-level agg_vec / desc_agg_vec aggregates.

Both tools are READ-ONLY: the DB is opened `mode=ro` and closed immediately
(the C++ Shots panel discipline - never hold or mutate the build file, which
run_stage1 / encode_stage2 may be writing). A text query still needs the
NeuroBrowser server (its FG-CLIP2 text tower embeds the query); the editor is
only needed to RESOLVE where NB lives (op=nb_endpoint), unless NEUROMAP_NB_URL
is set - so with that env var the search runs fully offline.

Registration mirrors the other tool modules: register(mcp, server).
"""

from __future__ import annotations

import math
import os
import sqlite3
from array import array
from contextlib import closing
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from gsdl import viewblocks as vb
from gsdl.encoder import _Block, fdict, fnum

from mcp_server import nb_client
from mcp_server.bridge import BridgeError
from vector_atlas import geom

_RRF_K = 60.0            # reciprocal-rank-fusion constant (matches encode_stage2)
_counter = {"n": 0}


def _next_id() -> str:
    _counter["n"] += 1
    return f"AB{_counter['n']}"


# --------------------------------------------------------------- vector helpers


def _unpack(blob: bytes) -> List[float]:
    a = array("f")
    a.frombytes(blob)
    return list(a)


def _cos(a: Sequence[float], b: Sequence[float]) -> Optional[float]:
    """Cosine of two vectors, or None if lengths differ (a dim mismatch means a
    different encoder wrote one of them - silently truncating would fabricate a
    score) or either is zero-norm."""
    if len(a) != len(b) or not a:
        return None
    dot = na = nb = 0.0
    for x, y in zip(a, b):
        dot += x * y
        na += x * x
        nb += y * y
    if na <= 0.0 or nb <= 0.0:
        return None
    return dot / math.sqrt(na * nb)


def _db_path(server) -> Path:
    from vector_atlas import store
    return store.default_db_path(server._bridge.project_dir)


def _served_atlas(server) -> Optional[Dict[str, Any]]:
    """What the CLOUD shots service holds for this world, or None if local-only.

    WHY THESE TOOLS HAVE TO CARE. Everything below reads the atlas database on
    THIS machine. Once a studio moves the atlas to a build server, that local
    file is either absent or somebody's half-finished experiment - and an agent
    answering "how much of the world is encoded?" from it would be quoting a
    private snapshot as if it were the shared truth. The number would look
    perfectly ordinary. Nothing would say which machine it came from.

    Best-effort and non-fatal: if the service is unreachable we return None and
    the caller carries on with local data, because a degraded answer beats no
    answer here - the tools are read-only diagnostics, not the panel.
    """
    try:
        from vector_atlas import shots_client, store

        if not shots_client.configured():
            return None
        world = store.resolve_world(server._bridge.project_dir)
        health = shots_client.health(timeout=5.0)
        for w in health.get("worlds_detail") or []:
            if w.get("world") == world:
                return {"world": world, "base": shots_client.base_url(), **w}
        return {"world": world, "base": shots_client.base_url(),
                "missing": True}
    except Exception:   # noqa: BLE001 - diagnostics must not fail on the network
        return None


def _source_note(server, path: Path) -> str:
    """One line naming which atlas answered, whenever that is in doubt.

    Emitted only when a cloud service is configured, i.e. only when "local" is
    a surprising answer. Silence is correct on a machine that has no service:
    there is nothing to confuse it with.
    """
    served = _served_atlas(server)
    if not served:
        return ""
    if served.get("missing"):
        return ("\nNOTE: 已配置云端机位服务 {} ，但它没有世界 {} 的图集；"
                "以下数字来自本机 {}".format(
                    served["base"], served["world"], path))
    local_shots = None
    try:
        if path.exists():
            with closing(_ro_conn(path)) as c:
                local_shots = c.execute("SELECT COUNT(*) FROM shots").fetchone()[0]
    except Exception:   # noqa: BLE001
        pass
    if local_shots == served.get("shots"):
        return ""      # same numbers - nothing worth interrupting the read for
    return ("\nNOTE: 以下数字来自本机图集（{} 张机位）；云端 {} 上世界 {} 有 {} 张。"
            "本机这份不是美术看到的那份。".format(
                "?" if local_shots is None else local_shots,
                served["base"], served["world"], served.get("shots")))


def _ro_conn(path: Path) -> sqlite3.Connection:
    """Read-only connection (URI mode=ro): never creates the file, never takes a
    write lock, so it coexists with a running build."""
    c = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    c.row_factory = sqlite3.Row
    return c


def _embed_query(server, q: str, sid: str) -> Tuple[List[float], Dict[str, Any]]:
    """Query string -> FG-CLIP2 text-tower vector via NB (endpoint resolved by
    the editor, or NEUROMAP_NB_URL). Raises with an actionable message."""
    nb_url, nb_key = nb_client.resolve_endpoint(server._bridge, sid)
    emb = nb_client.embed_text(q, base=nb_url, api_key=nb_key)
    vec = emb.get("vector") or []
    if not vec:
        raise nb_client.NBError(
            "NB /api/embed/text returned no vector (is the visual capability "
            "loaded on the search server?)")
    return [float(x) for x in vec], emb


def _stamp(emb: Dict[str, Any]) -> str:
    return f"{emb.get('model', '?')}@{emb.get('index_prefix', '?')}"


# ------------------------------------------------------- retrieval schemes
# Three encoders wrote three INCOMPATIBLE spaces into shots. A query may only be
# cosined against the channel whose own tower produced it.
#
# ⚠️ THE DIMENSION IS NOT A SAFE GUARD. img_vec (fg-clip2-large) and roster_vec
# (BGE-M3) are BOTH 1024 wide, so _cos()'s length check does not fire and a
# cross-space comparison returns confident nonsense instead of an error. The
# 'model@index_prefix' stamp is the only discriminator, so every channel here
# carries one and every ranking verifies it.
#
# Which channel to prefer is an empirical result, not a guess
# (research/vector-atlas-benchmark):
#   roster  wins object / species-name queries      (auto track MRR .822 vs .466)
#   gme     wins atmosphere / affordance queries    (human track .755, loc_err 0m)
#   img     the incumbent; loses to both on the benchmark, kept as the fallback
#           that always works without a worker or a new endpoint.
# ⛔ And do NOT add an automatic router here: the oracle-ceiling round (runbook
# §20) showed the channels are POSITIVELY correlated per query (+0.28..+0.55) and
# the observed ceiling sits BELOW what mere independence buys, i.e. there is no
# routable structure to exploit. Selection belongs to the CALLER, who knows what
# they are looking for; that is what `scheme` is for.
_SCHEMES: Dict[str, Dict[str, Any]] = {
    "img": {"col": "img_vec", "model_col": "model", "tower": "fgclip2",
            "label": "img_vec / FG-CLIP2 image tower",
            "why": "incumbent; works with no extra service"},
    "roster": {"col": "roster_vec", "model_col": "roster_model",
               "tower": "bgem3",
               "label": "roster_vec / BGE-M3 over the shot's subject prose",
               "why": "best on object & species-name queries"},
    "gme": {"col": "gme_vec", "model_col": "gme_model", "tower": "gme",
            "label": "gme_vec / GME image tower",
            "why": "best on atmosphere & affordance queries; only channel with "
                   "loc_err 0 m on human queries"},
}
# schemes that read a per-SHOT column only (blocks have no such aggregate)
_SHOT_ONLY = ("roster", "gme")


def _embed_for(server, tower: str, q: str, sid: str) -> Tuple[List[float], str,
                                                              Dict[str, Any]]:
    """(vector, stamp, meta) from the requested tower. Raises on failure - never
    substitutes a different tower, because a substituted vector would be scored
    against the wrong space and look like a normal (wrong) answer."""
    if tower == "fgclip2":
        vec, emb = _embed_query(server, q, sid)
        return vec, _stamp(emb), {"device": emb.get("device", "?")}
    if tower == "bgem3":
        return _embed_roster(server, q, sid)
    if tower == "gme":
        from vector_atlas import gme_client
        r = gme_client.embed_text(q)
        return ([float(x) for x in r["vector"]], str(r["stamp"]),
                {"device": r.get("device", "?"),
                 "seconds": r.get("seconds")})
    raise ValueError("unknown tower %r" % tower)


def _embed_roster(server, q: str, sid: str) -> Tuple[List[float], str,
                                                     Dict[str, Any]]:
    """Roster query vector, preferring NeuroMap's own worker over the NB service.

    Both sources were measured to sit in shots.roster_vec's space (the local
    worker's --selftest reports cos >= 0.99999799 against the corpus-era query
    vectors; the live NB service measured >= 0.99999897), so this is an
    availability and ownership choice, not an accuracy one:

      * LOCAL FIRST. NeuroMap produced the roster corpus itself, so it should not
        need another plugin's HTTP service to query it. Local also survives NB
        being down, restarted, or too old to expose the endpoint -- the exact
        404 that made this channel dead on arrival last round.
      * NB AS FALLBACK, not as a silent equal. When the local worker cannot start
        (no interpreter with torch), NB still answers; `via` records which one
        served the query so a surprising result can be traced to its source.
      * NEVER a different TOWER. If both fail, this raises with both reasons
        rather than reaching for FG-CLIP2, which is also 1024-wide and would
        therefore produce plausible nonsense rather than an error.

    NEUROMAP_ROSTER_SOURCE = local | nb | auto (default) pins the choice, which is
    what makes "is the local path really being used?" answerable in a test.
    """
    pref = (os.environ.get("NEUROMAP_ROSTER_SOURCE") or "auto").strip().lower()
    if pref not in ("auto", "local", "nb"):
        raise ValueError("NEUROMAP_ROSTER_SOURCE must be local|nb|auto, got %r"
                         % pref)
    why: List[str] = []

    if pref in ("auto", "local"):
        try:
            from vector_atlas import roster_client
            r = roster_client.embed_text(q)
            return ([float(x) for x in r["vector"]], str(r["stamp"]),
                    {"via": "local worker", "device": r.get("device", "?"),
                     "seconds": r.get("seconds")})
        except Exception as e:  # noqa: BLE001  (any local failure -> try NB)
            if pref == "local":
                raise
            why.append("local worker: %s" % e)

    if pref in ("auto", "nb"):
        try:
            nb_url, nb_key = nb_client.resolve_endpoint(server._bridge, sid)
            emb = nb_client.embed_text_bgem3(q, base=nb_url, api_key=nb_key)
            vec = [float(x) for x in (emb.get("vector") or [])]
            if not vec:
                raise nb_client.NBError(
                    "NB /api/embed/text_bgem3 returned no vector. That endpoint "
                    "needs a NeuroBrowser new enough to expose it.")
            return vec, _stamp(emb), {"via": "NB service",
                                      "device": emb.get("device", "?")}
        except Exception as e:  # noqa: BLE001
            if pref == "nb":
                raise
            why.append("NB service: %s" % e)

    raise RuntimeError(
        "the roster channel has no working text encoder.\n  %s\nEither set "
        "OPENGSDL_ROSTER_URL / OPENGSDL_PROVIDER_FACTORY, or configure "
        "the semantic provider for the BGE-M3 fallback."
        % "\n  ".join(why))


def _rank_channel(rows: List[Dict[str, Any]], col: str, model_col: str,
                  vec: List[float], qstamp: str, top_k: int
                  ) -> Tuple[List[Tuple[Dict[str, Any], float]], Dict[str, int]]:
    """Cosine-rank `rows` on one channel, refusing rows the query cannot address.

    Counts, rather than hides, every reason a row was dropped: a channel with
    holes (gme covers 2048 of 2560 shots, roster 1936) must report "cannot
    answer" instead of letting a NULL read as a zero vector, and a stamp mismatch
    must be visible because it is the difference between a stale re-encode and a
    cross-space mix-up."""
    scored: List[Tuple[Dict[str, Any], float]] = []
    n = {"no_vec": 0, "stamp": 0, "dim": 0}
    for r in rows:
        blob = r.get(col)
        if not blob:
            n["no_vec"] += 1
            continue
        rs = r.get(model_col)
        if qstamp and rs and str(rs) != qstamp:
            n["stamp"] += 1
            continue
        sc = _cos(vec, _unpack(blob))
        if sc is None:
            n["dim"] += 1
            continue
        scored.append((r, sc))
    scored.sort(key=lambda t: -t[1])
    return scored[:top_k], n


def _top_subjects(subjects_json: Optional[str], k: int = 3) -> str:
    """The heaviest-coverage assets in a shot's hitmask, for the match line."""
    if not subjects_json:
        return ""
    import json
    try:
        subs = json.loads(subjects_json)
    except (TypeError, ValueError):
        return ""
    subs = sorted(subs, key=lambda s: -(s.get("frac") or 0.0))[:k]
    return ", ".join(str(s.get("asset") or s.get("actor") or "?") for s in subs)


# ------------------------------------------------------------------- searching


def _rrf(ranked_img: List[Tuple[Any, float]],
         ranked_desc: List[Tuple[Any, float]],
         w: float) -> Dict[int, float]:
    """Fuse two cosine rankings by RANK (scale-invariant): the img and desc
    channels share a space but sit on very different scales (cross-modal
    img<->text ~0.1 vs same-modal text<->text ~0.86), so a raw weighted sum of
    cosines is swamped by the desc baseline. RRF fuses positions instead - the
    same trick NB's own unified search uses. w = desc weight in [0, 1]."""
    img_rank = {id(row): i for i, (row, _sc) in enumerate(ranked_img)}
    desc_rank = {id(row): i for i, (row, _sc) in enumerate(ranked_desc)}
    fused: Dict[int, float] = {}
    for key in set(img_rank) | set(desc_rank):
        score = 0.0
        if key in img_rank:
            score += (1.0 - w) / (_RRF_K + img_rank[key])
        if key in desc_rank:
            score += w / (_RRF_K + desc_rank[key])
        fused[key] = score
    return fused


def _search_shots(rows: List[Dict[str, Any]], vec: List[float],
                  top_k: int, w: float) -> Tuple[List[Dict[str, Any]], int]:
    """Rank shots by img, desc, and their RRF fusion. Returns (fused_top, n_skip)
    where each entry carries the fused score + per-channel cosine + pose."""
    n_skip = 0
    img_scored: List[Tuple[Dict[str, Any], float]] = []
    desc_scored: List[Tuple[Dict[str, Any], float]] = []
    for r in rows:
        if r["img_vec"]:
            sc = _cos(vec, _unpack(r["img_vec"]))
            if sc is None:
                n_skip += 1
            else:
                r["_img"] = sc
                img_scored.append((r, sc))
        if r["desc_vec"]:
            sc = _cos(vec, _unpack(r["desc_vec"]))
            if sc is not None:
                r["_desc"] = sc
                desc_scored.append((r, sc))
    img_scored.sort(key=lambda t: -t[1])
    desc_scored.sort(key=lambda t: -t[1])

    if desc_scored:
        fused = _rrf(img_scored, desc_scored, w)
        by_key = {id(r): r for r, _ in img_scored + desc_scored}
        ordered = sorted(fused.items(), key=lambda kv: -kv[1])
        out = []
        for key, fscore in ordered[:top_k]:
            r = by_key[key]
            r["_fused"] = fscore
            out.append(r)
        return out, n_skip
    # no description channel encoded: pure image ranking
    return [r for r, _ in img_scored[:top_k]], n_skip


def _search_blocks(rows: List[Dict[str, Any]], vec: List[float],
                   top_k: int, w: float) -> Tuple[List[Dict[str, Any]], int]:
    n_skip = 0
    img_scored: List[Tuple[Dict[str, Any], float]] = []
    desc_scored: List[Tuple[Dict[str, Any], float]] = []
    for r in rows:
        if r["agg_vec"]:
            sc = _cos(vec, _unpack(r["agg_vec"]))
            if sc is None:
                n_skip += 1
            else:
                r["_img"] = sc
                img_scored.append((r, sc))
        if r["desc_agg_vec"]:
            sc = _cos(vec, _unpack(r["desc_agg_vec"]))
            if sc is not None:
                r["_desc"] = sc
                desc_scored.append((r, sc))
    img_scored.sort(key=lambda t: -t[1])
    desc_scored.sort(key=lambda t: -t[1])
    if desc_scored:
        fused = _rrf(img_scored, desc_scored, w)
        by_key = {id(r): r for r, _ in img_scored + desc_scored}
        out = []
        for key, fscore in sorted(fused.items(), key=lambda kv: -kv[1])[:top_k]:
            r = by_key[key]
            r["_fused"] = fscore
            out.append(r)
        return out, n_skip
    return [r for r, _ in img_scored[:top_k]], n_skip


# ---------------------------------------------------------------- registration


def register(mcp, server) -> None:
    """server: the mcp_server.server module (owns the file bridge)."""

    @mcp.tool()
    def atlas_build_status() -> str:
        """The OFFLINE large-world encoding library at a glance (atlas_build.sqlite - the
        deliberate run_stage1/encode_stage2 build, NOT the passive viewport_gist
        atlas that atlas_status() reports). Shows blocks by build status
        (pending/captured/encoded/stale/error), shot counts with how many carry
        an image vector and a description vector, block aggregate coverage, the
        per-asset description-embed cache, the covered world bbox, and the NB
        encoder stamp(s). More than one stamp = a mixed build (re-encode before
        trusting cross-block cosine). Read-only; the editor is not needed."""
        sid = _next_id()
        path = _db_path(server)
        if not path.exists():
            return (f"ERROR: no build DB at {path}. Run the Vector Atlas "
                    "pipeline first (build_manifest -> run_stage1 -> "
                    "encode_stage2), or open the NeuroMap settings page.")
        try:
            with closing(_ro_conn(path)) as c:
                by_status = {r[0]: r[1] for r in c.execute(
                    "SELECT status, COUNT(*) FROM blocks GROUP BY status")}
                # World bbox from the SHARED footprint policy (vector_atlas.geom):
                # the rectified grid_* rect when grid_fit has run, else the raw
                # scan box. Using center_x/size_x naked - as this did - let the
                # ~7% of base cells whose actor-union box ballooned (up to 4.7 km
                # on the large-world DB) inflate the reported world bounds, so the MCP's
                # numbers disagreed with what the panels drew from the same DB.
                g = geom.select_sql(c, "b")
                blk = c.execute(
                    "SELECT COUNT(*) n,"
                    " SUM(CASE WHEN agg_vec IS NULL THEN 0 ELSE 1 END) agg,"
                    " SUM(CASE WHEN desc_agg_vec IS NULL THEN 0 ELSE 1 END) dagg,"
                    " MIN(center_x - size_x/2) x0, MIN(center_y - size_y/2) y0,"
                    " MAX(center_x + size_x/2) x1, MAX(center_y + size_y/2) y1"
                    " FROM (SELECT b.agg_vec, b.desc_agg_vec, {} FROM blocks b)"
                    .format(g)).fetchone()
                sht = c.execute(
                    "SELECT COUNT(*) n,"
                    " SUM(CASE WHEN img_vec IS NULL THEN 0 ELSE 1 END) img,"
                    " SUM(CASE WHEN desc_vec IS NULL THEN 0 ELSE 1 END) desc,"
                    " SUM(CASE WHEN source='user' THEN 1 ELSE 0 END) usr"
                    " FROM shots").fetchone()
                ad = c.execute(
                    "SELECT COUNT(*) n, SUM(has_desc) has,"
                    " SUM(CASE WHEN desc_vec IS NULL THEN 0 ELSE 1 END) vec"
                    " FROM asset_desc").fetchone()
                stamps = [r[0] for r in c.execute(
                    "SELECT DISTINCT model FROM shots WHERE model IS NOT NULL")]
                # the alternative retrieval channels (may not exist on an old DB)
                have = {r[1] for r in c.execute("PRAGMA table_info(shots)")}
                chan: Dict[str, Dict[str, Any]] = {}
                for name, spec in _SCHEMES.items():
                    if name == "img" or spec["col"] not in have:
                        continue
                    n = c.execute("SELECT COUNT(*) FROM shots WHERE %s IS NOT "
                                  "NULL" % spec["col"]).fetchone()[0]
                    st = [r[0] for r in c.execute(
                        "SELECT DISTINCT %s FROM shots WHERE %s IS NOT NULL"
                        % (spec["model_col"], spec["col"]))]
                    chan[name] = {"n": n or 0, "stamps": st}
        except sqlite3.Error as e:
            return f"ERROR: reading {path.name}: {e}"

        b = _Block(None)
        b.add("build", "blocks", fdict(
            {"total": str(sum(by_status.values()))}
            | {k: str(v) for k, v in sorted(by_status.items())}))
        b.add("build", "shots", fdict({
            "total": str(sht["n"] or 0), "img_vec": str(sht["img"] or 0),
            "desc_vec": str(sht["desc"] or 0), "user": str(sht["usr"] or 0)}))
        b.add("build", "block_agg", fdict({
            "agg_vec": str(blk["agg"] or 0),
            "desc_agg_vec": str(blk["dagg"] or 0)}))
        b.add("build", "asset_desc_cache", fdict({
            "assets": str(ad["n"] or 0), "with_desc": str(ad["has"] or 0),
            "vectors": str(ad["vec"] or 0)}))
        if blk["x0"] is not None:
            b.add("build", "covers",
                  f"[{fnum(blk['x0']/100.0)}, {fnum(blk['y0']/100.0)}].."
                  f"[{fnum(blk['x1']/100.0)}, {fnum(blk['y1']/100.0)}]m")
        for s in stamps:
            b.add("build", "encoder", f'"{s}"')
        # Per-channel coverage, so "this channel cannot answer" is visible BEFORE
        # a search returns a short list. A channel with holes is normal here (gme
        # 2048 shots, roster 1936, img 2048 of 2560 rows) and a NULL must read as
        # "no answer", never as a zero vector.
        total = sht["n"] or 0
        for name, info in chan.items():
            spec = _SCHEMES[name]
            v = {"shots": f"{info['n']}/{total}",
                 "scheme": f"atlas_build_search(scheme={name!r})",
                 "good_for": spec["why"]}
            if len(info["stamps"]) == 1:
                v["encoder"] = str(info["stamps"][0])
            elif len(info["stamps"]) > 1:
                v["encoder"] = "MIXED: " + ", ".join(str(x) for x in info["stamps"])
            b.add("build", "channel_" + name, fdict(v))
        body = b.render()
        if not chan:
            body.append("  # only the img_vec channel exists in this DB. The "
                        "benchmark-selected channels (gme_vec / roster_vec) need "
                        "the schema migration + "
                        "vector_atlas/ingest_bench_vecs.py")
        else:
            for name, info in chan.items():
                if len(info["stamps"]) > 1:
                    body.append(f"  # {name}: MIXED encoder stamps - a query can "
                                "only be scored against ONE of them; the others "
                                "are skipped at search time")
            try:
                from vector_atlas import gme_client
                st = gme_client.status()
                if "gme" in chan:
                    body.append("  # gme worker: %s%s"
                                % ("warm" if st.get("warm") else
                                   ("ready (first query pays ~9s to load the "
                                    "model on CPU)" if st.get("available")
                                    else "UNAVAILABLE"),
                                   "" if st.get("available")
                                   else " -> " + str(st.get("why", "?"))))
            except Exception:  # noqa: BLE001
                pass
            # The roster channel has TWO possible encoders, so say which one would
            # serve a query: silently switching between NeuroMap's worker and NB's
            # service would make an odd result untraceable.
            try:
                from vector_atlas import roster_client
                st = roster_client.status()
                if "roster" in chan:
                    pref = (os.environ.get("NEUROMAP_ROSTER_SOURCE")
                            or "auto").strip().lower()
                    if st.get("available"):
                        local = "warm" if st.get("warm") else \
                            "ready (first query pays ~4s to load bge-m3 on CPU)"
                    else:
                        local = "UNAVAILABLE -> " + str(st.get("why", "?"))
                    body.append("  # roster encoder: local worker %s" % local)
                    if pref != "auto":
                        body.append("  #   pinned to %r by "
                                    "NEUROMAP_ROSTER_SOURCE" % pref)
                    elif not st.get("available"):
                        body.append("  #   will fall back to NB "
                                    "/api/embed/text_bgem3")
            except Exception:  # noqa: BLE001
                pass
        if not (sht["img"] or sht["desc"]):
            body.append("  # no vectors yet - run encode_stage2 after a capture "
                        "pass, then atlas_build_search")
        if len(stamps) > 1:
            body.append("  # MIXED encoder stamps - cross-block cosine is not "
                        "trustworthy; re-encode (encode_stage2 --recompute)")
        body.append(f"  # db: {path}")
        note = _source_note(server, path)
        if note:
            body.append("  #" + note.replace("\nNOTE:", " NOTE:"))
        return vb.view_shell(sid, "atlas_build_status()", body, kind="atlas")

    @mcp.tool()
    def atlas_build_search(query: str, top_k: int = 8, level: str = "shot",
                           desc_weight: float = 0.5,
                           scheme: str = "gme") -> str:
        """Semantic search over the OFFLINE large-world encoding library
        (atlas_build.sqlite): a natural-language / Chinese query -> the captured
        SHOTS (or BLOCKS) across the whole map that best match, with a world
        pose you can fly_to. This is the map-wide "where in the large world does X
        look/exist" tool - distinct from semantic_search(scope="scene") (only
        the LOADED level) and scope="world" (the passive gist atlas).

        `scheme` picks WHICH ENCODER answers, and it is the main knob here. The
        encoder benchmark (research/vector-atlas-benchmark) found no single best channel - only
        channels that suit different KINDS of query - so the choice is yours to
        make, not something this tool guesses:

          "gme"    (DEFAULT) GME image tower. Best for ATMOSPHERE / affordance /
                   material queries ("阴森的洞口", "能落脚的平台"): human-written
                   queries put it first and it is the only channel that scored
                   loc_err 0 m there. Covers 2048 shots. Runs a CPU worker in its
                   own interpreter, so the FIRST call in a session costs ~9 s to
                   warm up, then ~0.7 s per query.
          "roster" BGE-M3 over each shot's subject prose. Best for OBJECT and
                   SPECIES NAMES ("红枫", "宝塔", "石阶"): MRR .822 vs gme's .466
                   on that query family. Covers 1936 shots. Needs no worker.
          "img"    FG-CLIP2 img_vec (+ desc_vec RRF when present) - the original
                   behaviour, and the fallback that works on any build. It loses
                   to both of the above on the benchmark, so prefer it only when
                   the others are unavailable.
          "dual"   Runs roster AND gme and returns BOTH top-K lists side by side,
                   unfused. Use it when you do not know which family the query
                   belongs to, or want to see where the two disagree.

        ⛔ Deliberately NOT offered: an automatic router, and a fused
        roster+gme ranking. Both were measured and both failed. Equal-weight RRF
        only draws level with the stronger leg (it mixes the weaker channel's
        ranking into every query), and the oracle-ceiling round showed the
        channels are positively correlated per query (+0.28..+0.55) with an
        observed ceiling BELOW what independence alone buys - there is no
        routable structure to learn. Pick the channel yourself; you know the
        query's family, and no classifier can infer it.

        desc_weight applies to scheme="img" only: img_vec and desc_vec share the
        FG-CLIP2 space and are fused by RANK (RRF), 0 = image only, 1 = desc only.
        The roster/gme channels are single-vector and ignore it.

        level="shot" (default) ranks individual captured views (returns pose +
        block + top visible assets + per-channel cosine); level="block" ranks
        whole sublevels by their aggregate vectors (returns block centre) and
        supports scheme="img" only, because roster/gme were never aggregated per
        block. top_k caps each list. Read-only over the build DB; needs the NB
        search server up (the editor only resolves its address, unless
        NEUROMAP_NB_URL is set). Build/encode state: atlas_build_status()."""
        sid = _next_id()
        if not query or not str(query).strip():
            return 'ERROR: query is empty (e.g. "山顶的巨大石雕神像").'
        lv = str(level or "shot").strip().lower()
        if lv not in ("shot", "block"):
            return (f"ERROR: level must be 'shot' or 'block'; got {level!r} "
                    "(no silent fallback).")
        sch = str(scheme or "gme").strip().lower()
        if sch not in ("img", "roster", "gme", "dual"):
            return (f"ERROR: scheme must be 'gme', 'roster', 'img' or 'dual'; "
                    f"got {scheme!r} (no silent fallback).")
        if lv == "block" and sch != "img":
            return (f"ERROR: scheme={sch!r} is per-shot only - roster_vec and "
                    "gme_vec were never aggregated per block. Use level='shot' "
                    "with this scheme, or level='block' with scheme='img'.")
        w = max(0.0, min(1.0, float(desc_weight)))
        k = max(1, int(top_k))
        path = _db_path(server)
        if not path.exists():
            served = _served_atlas(server)
            if served and not served.get("missing"):
                # The atlas moved to a server and this machine never built one.
                # Saying "run the pipeline" here would send someone off to
                # rebuild 5514 blocks that already exist twenty metres away.
                return (f"ERROR: 本机没有图集库（{path}）。"
                        f"云端 {served['base']} 上世界 {served['world']} 有 "
                        f"{served.get('shots')} 张机位，但 atlas_build_search "
                        "目前只能在本机库上跑——机位面板已经走云端，这个 MCP "
                        "工具还没有。请在构建机上执行，或先在本机建库。")
            return (f"ERROR: no build DB at {path}. Run the Vector Atlas "
                    "pipeline first (run_stage1 -> encode_stage2).")
        q = str(query).strip()

        want = ("roster", "gme") if sch == "dual" else (sch,)
        # per-channel query vectors, embedded by that channel's OWN tower
        qv: Dict[str, Tuple[List[float], str, Dict[str, Any]]] = {}
        errs: List[str] = []
        for name in want:
            tower = _SCHEMES[name]["tower"]
            try:
                qv[name] = _embed_for(server, tower, q, sid)
            # Deliberately NOT `except Exception`: a channel being unavailable
            # (NB down, no worker interpreter, bad endpoint) must degrade to a
            # reported skip, but a TypeError/AttributeError in this file is a BUG
            # and must not be disguised as "channel unavailable".
            # GmeUnavailable subclasses RuntimeError, so it is covered here.
            except (BridgeError, nb_client.NBError, OSError, ValueError,
                    ImportError, RuntimeError) as e:
                errs.append(f"{name}: {e}")
        if not qv:
            return ("ERROR: no requested channel could encode the query.\n  "
                    + "\n  ".join(errs)
                    + "\n  # scheme='img' needs only NB's FG-CLIP2 endpoint and "
                      "works on any build.")

        cols = ("shot_id, level_name, source, height_band, pose_x, pose_y, "
                "pose_z, yaw, pitch, fov, occluded, subjects, img_vec, "
                "desc_vec, model, roster_vec, roster_model, gme_vec, gme_model")
        try:
            with closing(_ro_conn(path)) as c:
                if lv == "shot":
                    have = {r[1] for r in c.execute("PRAGMA table_info(shots)")}
                    missing = [n for n in want
                               if _SCHEMES[n]["col"] not in have]
                    if missing:
                        return ("ERROR: this build DB has no "
                                + ", ".join(_SCHEMES[n]["col"] for n in missing)
                                + " column. Open the project once to run the "
                                  "schema migration, then ingest the vectors "
                                  "(vector_atlas/ingest_bench_vecs.py). "
                                  "scheme='img' works meanwhile.")
                    rows = [dict(r) for r in c.execute(
                        f"SELECT {cols} FROM shots WHERE img_vec IS NOT NULL "
                        "OR desc_vec IS NOT NULL OR roster_vec IS NOT NULL "
                        "OR gme_vec IS NOT NULL")]
                else:
                    # Block centres via the shared footprint policy - these feed
                    # the fly_to coordinates printed below, so a ballooned raw
                    # scan box would fly the camera to a point hundreds of metres
                    # off the tile it names.
                    rows = [dict(r) for r in c.execute(
                        "SELECT b.level_name, b.level_type, {},"
                        " b.agg_vec, b.desc_agg_vec FROM blocks b"
                        " WHERE b.agg_vec IS NOT NULL"
                        " OR b.desc_agg_vec IS NOT NULL"
                        .format(geom.select_sql(c, "b")))]
        except sqlite3.Error as e:
            return f"ERROR: reading {path.name}: {e}"

        if not rows:
            return vb.view_shell(
                sid, f"atlas_build_search({q!r}, level={lv!r})",
                ["  # no encoded " + lv + "s in the build DB - "
                 "run encode_stage2 (atlas_build_status for counts)"],
                kind="atlas")

        # ---- rank each requested channel independently (no fusion: see docstring)
        ranked: Dict[str, List[Tuple[Dict[str, Any], float]]] = {}
        drops: Dict[str, Dict[str, int]] = {}
        n_skip = 0
        if sch == "img":
            if lv == "shot":
                hits, n_skip = _search_shots(rows, qv["img"][0], k, w)
            else:
                hits, n_skip = _search_blocks(rows, qv["img"][0], k, w)
            ranked["img"] = [(r, r.get("_fused", r.get("_img", 0.0)))
                             for r in hits]
        else:
            for name, (vec, qstamp, _meta) in qv.items():
                s = _SCHEMES[name]
                top, nd = _rank_channel(rows, s["col"], s["model_col"], vec,
                                        qstamp, k)
                ranked[name] = top
                drops[name] = nd

        b = _Block(None)
        head: Dict[str, str] = {"query": q, "level": lv, "scheme": sch}
        for name in ranked:
            vec, qstamp, meta = qv.get(name, ([], "", {}))
            head[f"{name}.encoder"] = qstamp or "?"
            if meta.get("seconds") is not None:
                head[f"{name}.encode_s"] = f"{meta['seconds']:.2f}"
            head[f"{name}.hits"] = str(len(ranked[name]))
        if sch == "img":
            head["fusion"] = (f"RRF img {1.0-w:.0%}+desc {w:.0%}"
                              if any("_fused" in r for r, _ in ranked["img"])
                              else "image-only (no desc channel)")
        elif sch == "dual":
            head["fusion"] = "none - two independent rankings, compare by eye"
        b.add(sid, "matches", fdict(head))
        body = b.render()
        if errs:
            for e in errs:
                body.append(f"  # channel unavailable -> {e}")
        body.append("")

        if lv == "shot":
            for name in [n for n in ("roster", "gme", "img") if n in ranked]:
                s = _SCHEMES[name]
                cbk = _Block(f"[{name}] {s['label']} - {s['why']} (~)")
                for r, score in ranked[name]:
                    px = (r["pose_x"] or 0) / 100.0
                    py = (r["pose_y"] or 0) / 100.0
                    pz = (r["pose_z"] or 0) / 100.0
                    val: Dict[str, Any] = {
                        "block": r["level_name"],
                        "at": f"[{fnum(px)}, {fnum(py)}, {fnum(pz)}]m",
                        "yaw": fnum(r["yaw"] or 0.0), "src": r["source"]}
                    if name == "img":
                        if r.get("_img") is not None:
                            val["img"] = f"{r['_img']:.3f}"
                        if r.get("_desc") is not None:
                            val["desc"] = f"{r['_desc']:.3f}"
                    if r["occluded"]:
                        val["occluded"] = "1"
                    saw = _top_subjects(r.get("subjects"))
                    if saw:
                        val["saw"] = saw
                    cbk.add(r["shot_id"], "matches",
                            f"~{score:.5f} " + fdict(val))
                body.extend(cbk.render())
                nd = drops.get(name)
                if nd:
                    parts = []
                    if nd["no_vec"]:
                        parts.append(f"{nd['no_vec']} shot(s) this channel "
                                     "cannot answer (no vector)")
                    if nd["stamp"]:
                        parts.append(f"{nd['stamp']} with a DIFFERENT encoder "
                                     "stamp (skipped - comparing across "
                                     "encoder spaces would fabricate a score)")
                    if nd["dim"]:
                        parts.append(f"{nd['dim']} with a mismatched dim")
                    if parts:
                        body.append("  # " + "; ".join(parts))
                body.append("")
            if sch == "dual" and all(ranked.get(n) for n in ("roster", "gme")):
                a = {r["shot_id"] for r, _ in ranked["roster"]}
                bb = {r["shot_id"] for r, _ in ranked["gme"]}
                body.append(f"  # the two lists share {len(a & bb)} of {k} hits. "
                            "Low overlap is normal and informative: they rank by "
                            "different evidence (subject names vs whole-frame "
                            "look). Pick the list matching your query's kind.")
            first = next((ranked[n][0][0] for n in ("gme", "roster", "img")
                          if ranked.get(n)), None)
            if first is not None:
                body.append(
                    f"  # fly_to([{fnum((first['pose_x'] or 0)/100.0)}, "
                    f"{fnum((first['pose_y'] or 0)/100.0)}, "
                    f"{fnum((first['pose_z'] or 0)/100.0)}], "
                    f"bearing={fnum(first['yaw'] or 0.0)}) to stand where the "
                    "top hit was")
        else:
            cbk = _Block("blocks matching the query (aggregate cosine, ~)")
            for r, score in ranked["img"]:
                cx = (r["center_x"] or 0) / 100.0
                cy = (r["center_y"] or 0) / 100.0
                val = {"at": f"[{fnum(cx)}, {fnum(cy)}]m",
                       "type": r.get("level_type") or "?"}
                if r.get("_img") is not None:
                    val["agg"] = f"{r['_img']:.3f}"
                if r.get("_desc") is not None:
                    val["desc"] = f"{r['_desc']:.3f}"
                cbk.add(r["level_name"], "matches", f"~{score:.5f} " + fdict(val))
            body.extend(cbk.render())
            top = ranked["img"][0][0]
            body.append(
                f"  # fly_to([{fnum((top['center_x'] or 0)/100.0)}, "
                f"{fnum((top['center_y'] or 0)/100.0)}, 200.0]) toward block #1, "
                "then stream_tiles + describe_region to confirm on site")

        if n_skip:
            body.append(f"  # skipped {n_skip} vector(s) with a mismatched dim "
                        "(a different encoder wrote them - re-encode to compare)")
        body.append("  # atlas similarity is a LEAD (~), not ground truth - "
                    "the build may be stale vs the live level; confirm on site")
        note = _source_note(server, path)
        if note:
            body.append("  #" + note.replace("\nNOTE:", " NOTE:"))
        return vb.view_shell(sid,
                             f"atlas_build_search({q!r}, level={lv!r}, "
                             f"scheme={sch!r})",
                             body, source="atlas_build", kind="atlas")
