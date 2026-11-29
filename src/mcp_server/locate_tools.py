"""Locate / search MCP tools (v2.1 feedback: neuromap is a "you are here ->
what do you see" describe tool, but was missing the "what am I looking for ->
where is it" locate half).

    search_subjects - glob a subject name across every cached region -> where
                      it is (region, world coord, count), so a known (even
                      partial) asset name resolves to a position you can
                      fly_to. A Chinese literal ("红枫", "宝塔") also expands
                      through a seed alias table (translate_query) before
                      the glob.

search_subjects is PURE over the server's region cache (server._store): no
bridge round trip, no editor needed. It only knows regions you have already
describe_region'd - the output says how many were searched and nudges toward
scan_density / describe_region when nothing is cached yet.

Same contract as the other tools: cooked GSDL text out, `ERROR: ...` on
failure. search_core / translate_query are pure so the test suite can pin them.
"""

from __future__ import annotations

import fnmatch
import math
from typing import Any, Dict, List, Optional, Tuple

from gsdl import viewblocks as vb
from gsdl.clustering import snake_name
from gsdl.encoder import _Block, fdict, fnum
from gsdl.vocab import bearing_to_compass, dir_to_bearing

from mcp_server import nav_hints
from mcp_server.bridge import BridgeError

_counters = {"locate": 0}


def _next_id() -> str:
    _counters["locate"] += 1
    return f"L{_counters['locate']}"


# ------------------------------------------------------------------ NL aliases

# Seed concept -> asset-name-token table. Deliberately small and hand-filled
# (the report's own plan: "初期手工填后期自动挖"); unknown concepts fall through
# to the query's own ascii/pinyin tokens, so English and partial ids work with
# no table entry at all. Extend freely - each value is a list of substrings
# that get wrapped into *token* globs.
ALIASES: Dict[str, List[str]] = {
    "红枫": ["maple"],
    "枫": ["feng", "maple"],
    "宝塔": ["ta", "pagoda", "baota", "bell_tower"],
    "塔": ["ta", "pagoda"],
    "迎客松": ["yingkesong"],
    "松": ["song", "pine"],
    "树": ["tree", "shu", "mu"],
    "竹": ["zhu", "bamboo"],
    "水": ["water", "shui"],
    "河": ["he", "river", "water"],
    "湖": ["hu", "lake", "water"],
    "瀑布": ["pubu", "waterfall"],
    "草": ["grass", "cao"],
    "灌木": ["shrub", "guanmu", "cong"],
    "丛": ["cong", "shrub"],
    "石": ["rock", "shi", "stone", "yanshi"],
    "岩": ["rock", "yan", "escarp"],
    "崖": ["escarp", "ya", "cliff"],
    "山": ["mountain", "shan", "peak", "escarp"],
    "峰": ["peak"],
    "建筑": ["building", "jianzhu", "lou", "fang", "wu"],
    "房": ["fang", "house", "wu"],
    "楼": ["lou", "building"],
    "桥": ["qiao", "bridge"],
    "灯笼": ["denglong", "lantern"],
    "花": ["flower", "hua"],
    "红": ["hong", "red"],
    "牧童": ["mutong"],
}


def _wrap(token: str) -> str:
    """A bare token -> a case-insensitive substring glob; a token that already
    carries glob metachars is used as written."""
    return token if any(c in token for c in "*?[") else f"*{token}*"


def _alias_patterns(text: str) -> List[str]:
    """Chinese literal alias -> asset-name glob patterns (e.g. 红枫 ->
    *maple*), matched longest-key-first so multi-char aliases (红枫) win
    over their substrings (红/枫) - the same order translate_query uses.
    Empty when no ALIASES key is a substring of `text`. Lets search_subjects
    fold in the former `lookup` tool's one distinctive feature (the alias
    table) without disturbing its own explicit glob pattern."""
    pats: List[str] = []
    seen = set()
    for zh in sorted(ALIASES, key=len, reverse=True):
        if zh in text:
            for token in ALIASES[zh]:
                g = _wrap(token)
                if g not in seen:
                    seen.add(g)
                    pats.append(g)
    return pats


def translate_query(query: str) -> List[str]:
    """Natural-language / Chinese concept -> asset-name glob patterns.

    Chinese aliases are matched longest-key-first (so 红枫 wins over 红 + 枫),
    then the query's own ascii/pinyin/id tokens are always added (English and
    partial asset ids need no table entry). Order-stable, de-duplicated."""
    raw = (query or "").strip()
    low = raw.lower()
    pats: List[str] = []
    seen = set()

    def _add(tok: str) -> None:
        g = _wrap(tok)
        if g not in seen:
            seen.add(g)
            pats.append(g)

    for zh in sorted(ALIASES, key=len, reverse=True):
        if zh in raw:
            for token in ALIASES[zh]:
                _add(token)
    # the query's own ASCII tokens (english / pinyin / partial ids); CJK is
    # alnum to str.isalnum() so gate on isascii() or it leaks in as a pattern
    ascii_core = "".join(ch if (ch.isascii() and (ch.isalnum() or ch in "_-"))
                         else " " for ch in low)
    for tok in ascii_core.split():
        if any(c.isalnum() for c in tok):
            _add(tok)
    if not pats:
        _add(low)
    return pats


# ---------------------------------------------------------------- search core

def _match(name: str, base: str, patterns: List[str]) -> bool:
    nl, bl = name.lower(), base.lower()
    return any(fnmatch.fnmatch(nl, p) or fnmatch.fnmatch(bl, p) for p in patterns)


_SPREAD_MIN_M = 10.0  # below this a cluster is effectively a point


def _attach_spread(h: Dict[str, Any], s: Any) -> None:
    """Flag a cluster whose members span more than a few meters. Its `at` is now
    a representative member (medoid), not the centroid - but the LLM should still
    know the thing is spread out, so a 2-member 200m 'cluster' is not read as a
    single object sitting at one point (v2.2 waterfall confusion)."""
    if getattr(s, "kind", None) == "cluster":
        sx, sy, _ = s.bound_size
        if max(sx, sy) >= _SPREAD_MIN_M:
            h["spread"] = (round(sx, 1), round(sy, 1))


def search_core(store: Dict[str, Any], patterns: List[str],
                near: Optional[List[float]] = None,
                limit: int = 40) -> Tuple[List[Dict[str, Any]], List[str]]:
    """Glob `patterns` over every cached region's subjects -> (hits, searched).

    hits: {name, region, at:(x,y,z), count, [dir, dist]} - one per (region,
    name), sorted by distance when `near` is given, else by count desc.
    searched: region ids visited (newest first). Pure over `store`."""
    pats = [p.lower() for p in patterns]
    hits: List[Dict[str, Any]] = []
    seen = set()
    searched: List[str] = []
    for rid in reversed(store):  # OrderedDict: newest last -> newest first
        entry = store[rid]
        searched.append(rid)
        org = entry.get("org")
        if org is None:
            continue
        for s in org.subjects:
            base = vb.base_name(s.name)
            if not _match(s.name, base, pats):
                continue
            key = (rid, s.name)
            if key in seen:
                continue
            seen.add(key)
            x, y, z = s.located_at
            h: Dict[str, Any] = {"name": s.name, "region": rid,
                                 "at": (x, y, z), "count": int(s.count)}
            _attach_spread(h, s)
            if near is not None and len(near) >= 2:
                dx, dy = x - float(near[0]), y - float(near[1])
                h["dist"] = math.hypot(dx, dy)
                h["dir"] = bearing_to_compass(dir_to_bearing(dx, dy))
            hits.append(h)
    if near is not None:
        hits.sort(key=lambda h: h.get("dist", float("inf")))
    else:
        hits.sort(key=lambda h: -h["count"])
    return hits[:limit], searched


def cook_locate_text(hits: List[Dict[str, Any]], searched: List[str],
                     lid: str, origin: str, patterns: List[str],
                     note: Optional[str] = None) -> str:
    b = _Block(None)
    for h in hits:
        x, y, z = h["at"]
        val = {"at": f"[{fnum(x)}, {fnum(y)}, {fnum(z)}]m", "count": str(h["count"])}
        if "height" in h:
            val["h"] = f"{fnum(h['height'])}m"
        if "cls" in h:
            val["class"] = h["cls"]
        if "spread" in h:
            sx, sy = h["spread"]
            val["spread"] = f"[{fnum(sx)}×{fnum(sy)}]m"
        if "dir" in h:
            val["dir"] = h["dir"]
        if "dist" in h:
            val["dist"] = f"{fnum(h['dist'])}m"
        b.add(h["name"], "in_region", f"{h['region']} " + fdict(val))
    body = b.render()
    if note:
        body.insert(0, f"  # {note}")
    if any("spread" in h for h in hits):
        body.append("  # spread:[a×b]m marks a scattered cluster - 'at' is a "
                    "representative member (medoid), not one object; expand / "
                    "verify_locate for the members")
    if not hits:
        body.append("  # no cached region matches - scan_density to find content, "
                    "fly_to + describe_region to load & describe it, then search again")
    else:
        tx, ty, tz = hits[0]["at"]
        body.append(f"  # fly_to([{fnum(tx)}, {fnum(ty)}, {fnum(tz)}], look_at=[{fnum(tx)}, "
                    f"{fnum(ty)}, {fnum(tz)}]) to go see the top hit ({hits[0]['name']})")
    body.append(f"  # patterns {patterns}; searched {len(searched)} cached region(s): "
                f"{', '.join(searched) or 'none'} (newest first)")
    return vb.view_shell(lid, origin, body, kind="locate")


# ---------------------------------------------------------------- verify locate

def verify_core(claimed: Dict[str, Any], probe_data: Dict[str, Any]) -> Dict[str, Any]:
    """Compare a cached `at` against a fresh probe of that exact spot. Pure so
    the test suite can pin the three verdicts. `claimed` = {name, base, at,
    radius, ...}; `probe_data` = a raw probe response (groups[], total_instances).
    Returns {verdict: PASS|MISMATCH, live_total, matched_count, nearest, others,
    reason}.

    Name match is on the SNAKE-normalized form: subject names were built with
    snake_name(mesh short) (which drops the bar before trailing digits, so
    `grass_tuft_03` -> `grass_tuft03`), but the live probe echoes the RAW
    mesh short with the bar. Comparing raw-vs-snaked made every foliage/decorative
    cluster read MISMATCH though the probe saw it (round-7 Bug 5.1: 3/4 subjects
    false-negative). Normalize both sides so the same asset compares equal."""
    base = snake_name(claimed.get("base") or claimed["name"])
    ax, ay = claimed["at"][0], claimed["at"][1]
    total = int(probe_data.get("total_instances", 0))
    matched_n, nearest = 0, None
    others: List[Tuple[str, int]] = []
    for g in probe_data.get("groups") or []:
        short = snake_name(str(g.get("short", "")))
        n = int(g.get("n", 0))
        if base and (base in short or short in base):
            matched_n += n
            for row in (g.get("instances") or []):
                if len(row) >= 2:
                    d = math.hypot(float(row[0]) - ax, float(row[1]) - ay)
                    nearest = d if nearest is None else min(nearest, d)
        else:
            others.append((short, n))
    others.sort(key=lambda t: -t[1])

    if total == 0:
        verdict = "MISMATCH"
        reason = ("nothing loaded at that point now - the tile likely streamed OUT "
                  "since you described it (stale cache), or the actor moved; "
                  "re-describe_region there to refresh")
    elif matched_n > 0:
        verdict = "PASS"
        reason = f"{matched_n} live instance(s) of the asset within {fnum(claimed.get('radius', 0))}m"
    else:
        top = ", ".join(f"{s}({n})" for s, n in others[:3]) or "unrelated geometry"
        verdict = "MISMATCH"
        reason = f"geometry is loaded there but no {claimed['name']!r} - found: {top}"
    return {"verdict": verdict, "live_total": total, "matched_count": matched_n,
            "nearest": nearest, "others": others[:5], "reason": reason}


def cook_verify_text(claimed: Dict[str, Any], result: Dict[str, Any],
                     vid: str, origin: str) -> str:
    b = _Block(None)
    ax, ay, az = claimed["at"]
    cval = {"region": claimed.get("region", "?"), "count": str(claimed.get("count", 0))}
    if claimed.get("spread"):
        sx, sy = claimed["spread"]
        cval["spread"] = f"[{fnum(sx)}×{fnum(sy)}]m"
    b.add(claimed["name"], "claimed_at",
          f"[{fnum(ax)}, {fnum(ay)}, {fnum(az)}]m " + fdict(cval), "from cache")
    pval = {"n": str(result["live_total"]), "match": str(result["matched_count"]),
            "radius": f"{fnum(claimed.get('radius', 0))}m"}
    if result.get("nearest") is not None:
        pval["nearest"] = f"{fnum(result['nearest'])}m"
    b.add(claimed["name"], "probe_found", fdict(pval), "live probe now")
    b.add(vid, "verdict", result["verdict"])
    body = b.render()
    body.append(f"  # {result['reason']}")
    if result["verdict"] == "MISMATCH":
        body.append("  # trust the live probe over the cache: scan_density / fly_to / "
                    "describe_region to relocate the asset before flying to it")
    return vb.view_shell(vid, origin, body, source="verify_locate", kind="verify")


def _find_subject(store, name: str, region: Optional[str] = None):
    """(Subject, rid) for a cached subject by exact name; newest region first."""
    if region and region in store:
        org = store[region].get("org")
        if org is not None and name in org.by_name:
            return org.by_name[name], region
    for rid in reversed(store):
        org = store[rid].get("org")
        if org is not None and name in org.by_name:
            return org.by_name[name], rid
    return None, None


# ---------------------------------------------------------------- registration

def _default_near(server) -> Optional[List[float]]:
    """Fall back to the most recent captured view's camera so hits come with a
    dir/dist to 'where I last looked' when the caller gives no anchor."""
    try:
        from mcp_server import vision_tools as vt
        latest = vt._latest(vt._views)
        if latest is not None:
            return list(latest[1]["camera"].pos)
    except Exception:
        pass
    return None


def register(mcp, server) -> None:
    """server: the mcp_server.server module (owns the region cache _store)."""

    @mcp.tool()
    def search_subjects(name_pattern: str, near: Optional[List[float]] = None,
                        limit: int = 40) -> str:
        """Find WHERE a subject is by (partial) name, across every region you
        have described. name_pattern is a glob over asset names - `*maple*`,
        `escarp_*`, or a bare word (auto-wrapped to a substring match); a
        Chinese literal ("红枫", "宝塔", ...) also expands through a small
        seed alias table. Returns each hit's region, world coord [x,y,z]m and
        count; pass near=[x,y(,z)] (defaults to your last captured view) to
        sort by distance and add a compass dir. Only searches CACHED regions -
        if nothing matches, run scan_density / describe_region to load
        content first."""
        try:
            if not name_pattern or not str(name_pattern).strip():
                return "ERROR: name_pattern is empty (e.g. \"*maple*\")."
            raw = str(name_pattern).strip()
            try:            # R12-05 改动 6b：调用方写的查询词 -> 尺寸意图判据
                nav_hints.note_intent(raw)
            except (AttributeError, TypeError, ValueError):
                pass
            patterns = [_wrap(raw)]
            for g in _alias_patterns(raw):
                if g not in patterns:
                    patterns.append(g)
            anchor = list(near) if near else _default_near(server)
            hits, searched = search_core(server._store, patterns, anchor, int(limit))
            lid = _next_id()
            note = (f"{len(hits)} hit(s) for {patterns[0]!r} in {len(searched)} "
                    f"cached region(s)")
            return cook_locate_text(hits, searched, lid,
                                    f"search_subjects({name_pattern!r}) -> {lid}",
                                    patterns, note)
        except (ValueError, KeyError) as e:
            return f"ERROR: {e}"

    @mcp.tool()
    def filter_subjects(region: Optional[str] = None,
                        asset_class: Optional[str] = None,
                        name_pattern: Optional[str] = None,
                        min_height: Optional[float] = None,
                        max_height: Optional[float] = None,
                        min_count: Optional[int] = None,
                        near: Optional[List[float]] = None,
                        limit: int = 60) -> str:
        """Filter subjects in ONE cached region by structural attributes:
        asset_class (StaticMesh/Foliage/ISM/Blueprint/...), name_pattern (glob),
        height band min_height..max_height (meters, from the subject's bound),
        min_count. E.g. "trees over 3m" = name_pattern="*tree*" + min_height=3.
        Defaults to the newest region. (Colour / season / biome filters need UE
        asset metadata that is not exposed yet - use name_pattern meanwhile.)"""
        try:
            if region:
                rid, entry = region, server._store.get(region)
            elif server._store:
                rid = next(reversed(server._store))
                entry = server._store[rid]
            else:
                return "ERROR: no cached region; call describe_region first."
            if entry is None:
                return (f"ERROR: region {region!r} not cached "
                        f"(cached: {', '.join(server._store) or 'none'}).")
            pat = _wrap(str(name_pattern).strip()).lower() if name_pattern else None
            acl = asset_class.lower() if asset_class else None
            anchor = list(near) if near else _default_near(server)
            hits: List[Dict[str, Any]] = []
            for s in entry["org"].subjects:
                if acl and (s.group is None or acl not in s.group.cls.lower()):
                    continue
                if pat and not (fnmatch.fnmatch(s.name.lower(), pat)
                                or fnmatch.fnmatch(vb.base_name(s.name).lower(), pat)):
                    continue
                hgt = s.bound_size[2]
                if min_height is not None and hgt < float(min_height):
                    continue
                if max_height is not None and hgt > float(max_height):
                    continue
                if min_count is not None and s.count < int(min_count):
                    continue
                x, y, z = s.located_at
                h: Dict[str, Any] = {"name": s.name, "region": rid, "at": (x, y, z),
                                     "count": int(s.count), "height": hgt,
                                     "cls": s.group.cls if s.group else "?"}
                _attach_spread(h, s)
                if anchor is not None and len(anchor) >= 2:
                    dx, dy = x - float(anchor[0]), y - float(anchor[1])
                    h["dist"] = math.hypot(dx, dy)
                    h["dir"] = bearing_to_compass(dir_to_bearing(dx, dy))
                hits.append(h)
            hits.sort(key=lambda h: (h.get("dist", 0.0)) if anchor else -h["count"])
            hits = hits[:int(limit)]
            crit = {k: v for k, v in (("class", asset_class), ("name", name_pattern),
                    ("min_h", min_height), ("max_h", max_height), ("min_n", min_count))
                    if v is not None}
            lid = _next_id()
            note = f"filter {crit} in {rid}: {len(hits)} match"
            return cook_locate_text(hits, [rid], lid,
                                    f"filter_subjects({crit}) -> {lid}", [str(crit)], note)
        except (ValueError, KeyError) as e:
            return f"ERROR: {e}"

    @mcp.tool()
    def verify_locate(name: str, region: Optional[str] = None,
                      radius: Optional[float] = None) -> str:
        """Cross-check where the cache SAYS a subject is against a LIVE probe of
        that exact spot. Answers "is <name> actually there right now?" - catches
        the two ways a cached location misleads: a dispersed cluster whose
        centroid fell in empty space (now reported as a representative member),
        and a World Composition tile that has streamed OUT since you described it
        (stale snapshot). Returns PASS (asset is live at the point) or MISMATCH
        (nothing / different assets there, with why + what to do). `radius`
        defaults to cover the cluster's spread. Needs the editor (it probes)."""
        try:
            s, rid = _find_subject(server._store, str(name), region)
            if s is None:
                return (f"ERROR: {name!r} not found in any cached region; "
                        f"describe_region / search_subjects first "
                        f"(cached: {', '.join(server._store) or 'none'}).")
            ax, ay, az = s.located_at
            spread = None
            if getattr(s, "kind", None) == "cluster":
                bx, by, _ = s.bound_size
                if max(bx, by) >= _SPREAD_MIN_M:
                    spread = (round(bx, 1), round(by, 1))
            if radius is not None:
                rad = float(radius)
            elif spread is not None:
                # cover the cluster's own half-extent + a small buffer. Was hard-
                # capped at 60m, so a 418m-spread field probed only 60m (round-7
                # Bug 5.2: radius 7x too small). `at` is the medoid - a real member
                # - so even a tight radius hits the asset at ~0m; the wider radius
                # just lets the live count reflect how much of the cluster is still
                # there. Bounded at 300m so a km-wide field stays a cheap probe.
                rad = min(max(5.0, max(spread) / 2.0 + 5.0), 300.0)
            else:
                rad = 6.0
            probe = server._bridge.request(
                {"anchor": [ax, ay], "radius": rad, "max_instances": 4000}, f"{rid}v")
            if probe.get("status") != "ok":
                return f"ERROR: {probe.get('error', 'verify probe failed')}"
            claimed = {"name": s.name, "base": vb.base_name(s.name), "at": (ax, ay, az),
                       "count": int(s.count), "region": rid, "spread": spread, "radius": rad}
            result = verify_core(claimed, probe)
            vid = _next_id()
            return cook_verify_text(claimed, result, vid,
                                    f"verify_locate({name!r}) -> {vid}")
        except (BridgeError, ValueError, KeyError) as e:
            return f"ERROR: {e}"
