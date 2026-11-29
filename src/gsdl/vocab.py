"""GSDL v0.1 predicate vocabulary + inherent ranks (spec sections 4 & 5.3).

Tiers:
  backbone  - the v0.1 predicate table (spec 4.1)
  aux       - predicates the v0.1 reference sample / stat functions use
              (spec section 9 is the normative sample: offset, height_at,
              footprint_share, vertical_layers, yaw_entropy, plus the stat
              function names of section 8 that surface as stats-block
              predicates)
  reserved  - syntax carriers (callable, pattern_match)

Anything not registered here is treated as project enrichment (spec 4.4):
parsed fine, rank defaults to classified, never breaks the backbone.
"""

from __future__ import annotations

from .precision import Rank

BACKBONE = "backbone"
AUX = "aux"
RESERVED = "reserved"
ENRICHMENT = "enrichment"


class P:
    """Predicate descriptor."""

    __slots__ = ("name", "inherent", "tier", "category")

    def __init__(self, name: str, inherent: str, tier: str, category: str):
        self.name = name
        self.inherent = inherent
        self.tier = tier
        self.category = category

    def __repr__(self) -> str:  # pragma: no cover
        return f"P({self.name}, {self.inherent}, {self.tier})"


_DEFS = [
    # --- existence / type (spec 4.1) ---
    P("is_a",         Rank.CLASSIFIED, BACKBONE, "type"),
    P("role",         Rank.CLASSIFIED, BACKBONE, "type"),
    P("instance_of",  Rank.MEASURED,   BACKBONE, "type"),      # asset path is a probe fact
    # --- position / geometry ---
    P("located_at",   Rank.MEASURED,   BACKBONE, "geometry"),
    P("bound",        Rank.MEASURED,   BACKBONE, "geometry"),
    P("pose",         Rank.MEASURED,   BACKBONE, "geometry"),
    # --- spatial relations (threshold judgments -> inherently classified,
    #     consistent with the one-way valve and the sample's bare lines) ---
    P("on",           Rank.CLASSIFIED, BACKBONE, "relation"),
    P("near",         Rank.CLASSIFIED, BACKBONE, "relation"),
    P("surrounds",    Rank.CLASSIFIED, BACKBONE, "relation"),
    P("facing",       Rank.MEASURED,   BACKBONE, "relation"),  # angle measured; 8-dir label marks #
    P("of",           Rank.CLASSIFIED, BACKBONE, "relation"),
    P("attached_to",  Rank.CLASSIFIED, BACKBONE, "relation"),
    # Declarative carrier only: geometry must not invent functional/portal
    # connectivity from AABB contact.  Keeping it registered preserves parser
    # compatibility without promising that compute_relations cooks it.
    P("connected_to", Rank.CLASSIFIED, AUX,      "relation"),
    P("contains",     Rank.MEASURED,   BACKBONE, "relation"),  # deterministic membership test
    # --- on-demand pair spatial profile (AABB proxy, not mesh topology) ---
    P("aabb_topology",       Rank.CLASSIFIED, AUX, "spatial"),
    P("center_offset",       Rank.MEASURED,   AUX, "spatial"),
    P("surface_gap",         Rank.MEASURED,   AUX, "spatial"),
    P("shape_profile",       Rank.CLASSIFIED, AUX, "spatial"),
    P("relative_orientation", Rank.CLASSIFIED, AUX, "spatial"),
    # --- comparison ---
    P("larger_than",  Rank.CLASSIFIED, BACKBONE, "compare"),
    P("similar_to",   Rank.CLASSIFIED, BACKBONE, "compare"),
    # --- statistics ---
    P("density",      Rank.MEASURED,   BACKBONE, "stat"),
    P("count",        Rank.MEASURED,   BACKBONE, "stat"),
    P("entropy",      Rank.MEASURED,   BACKBONE, "stat"),
    # --- meta ---
    P("summary",      Rank.CLASSIFIED, BACKBONE, "meta"),
    P("salience",     Rank.ESTIMATED,  BACKBONE, "meta"),

    # --- aux: used by the normative v0.1 sample / stat functions (sec 8, 9) ---
    P("offset",           Rank.MEASURED,   AUX, "geometry"),
    P("height_at",        Rank.MEASURED,   AUX, "geometry"),
    P("footprint",        Rank.MEASURED,   AUX, "stat"),
    P("footprint_share",  Rank.CLASSIFIED, AUX, "stat"),
    P("vertical_layers",  Rank.CLASSIFIED, AUX, "stat"),
    P("yaw_entropy",      Rank.MEASURED,   AUX, "stat"),
    P("size_dist",        Rank.CLASSIFIED, AUX, "stat"),
    P("evenness",         Rank.MEASURED,   AUX, "stat"),
    P("clustering",       Rank.MEASURED,   AUX, "stat"),
    P("range",            Rank.MEASURED,   AUX, "geometry"),   # terrain height range

    # --- compare-predicate family beyond the 4.1 table (returned by the
    #     compare() callable, spec sec 8; smaller/denser/sparser are the
    #     inverse readings) ---
    P("smaller_than", Rank.CLASSIFIED, AUX, "compare"),
    P("denser_than",  Rank.CLASSIFIED, AUX, "compare"),
    P("sparser_than", Rank.CLASSIFIED, AUX, "compare"),

    # --- vision extension (v0.2 proposal; emitted via the enrichment door,
    #     spec 4.4, but registered here so their inherent ranks are honest:
    #     engine readbacks = measured, projections/model outputs = ~/# ) ---
    P("ridge_line",   Rank.CLASSIFIED, "vision", "terrain-form"),  # feature extraction = #
    P("valley_line",  Rank.CLASSIFIED, "vision", "terrain-form"),
    P("peak_at",      Rank.CLASSIFIED, "vision", "terrain-form"),
    P("saddle_at",    Rank.CLASSIFIED, "vision", "terrain-form"),
    P("camera_at",    Rank.MEASURED,   "vision", "view"),          # viewport fact
    P("image",        Rank.MEASURED,   "vision", "view"),
    P("sees",         Rank.ESTIMATED,  "vision", "view"),          # projection, no occlusion
    P("sees_far",     Rank.ESTIMATED,  "vision", "view"),          # distant/small, same projection
    P("focus",        Rank.ESTIMATED,  "vision", "view"),          # WHICH subject is measured
    #   (editor selection); its box/cov stay ~ (same AABB projection as sees)
    P("ground",       Rank.MEASURED,   "vision", "view"),          # painted surface under the
    #   pixels: per-pixel layer resolve, occlusion applied - never a projection
    P("hits",         Rank.MEASURED,   "vision", "view"),          # line-trace ground truth
    P("overlaps",     Rank.ESTIMATED,  "vision", "view"),          # AABB fallback, no collision
    P("coverage",     Rank.MEASURED,   "vision", "view"),          # ray-grid sample
    P("occluded",     Rank.ESTIMATED,  "vision", "view"),          # expected-vs-actual estimate
    P("skyline",      Rank.CLASSIFIED, "vision", "view"),          # silhouette extraction = #
    P("deviates",     Rank.CLASSIFIED, "vision", "view"),

    # --- navigation / wayfinding (scan_density, fly_to; same enrichment door) ---
    P("dense_at",     Rank.MEASURED,   "nav", "scan"),             # loaded-instance counting
    P("tile",         Rank.MEASURED,   "nav", "scan"),             # sublevel inventory fact
    P("sublevels",    Rank.MEASURED,   "nav", "scan"),
    P("grid",         Rank.MEASURED,   "nav", "scan"),
    P("total",        Rank.MEASURED,   "nav", "scan"),
    P("tiles",        Rank.MEASURED,   "nav", "fly"),              # load bookkeeping

    # --- locate / search (search_subjects, lookup; find X by name/concept) ---
    P("in_region",    Rank.MEASURED,   "locate", "search"),        # which cached region holds a hit
    P("spread",       Rank.MEASURED,   "locate", "search"),        # cluster envelope xy (not a point)
    P("claimed_at",   Rank.MEASURED,   "locate", "verify"),        # cached located_at under test
    P("probe_found",  Rank.MEASURED,   "locate", "verify"),        # live probe count at that point
    P("verdict",      Rank.CLASSIFIED, "locate", "verify"),        # PASS / MISMATCH judgment

    # --- meta / asset (find_by_class, actor_meta; live-world class search +
    #     per-asset metadata). Ranks stay honest to their source: geometry /
    #     engine readbacks are measured; the material colour is an inferred
    #     guess (~); biome/season are project TAGS, i.e. classified (#). ---
    P("found_at",     Rank.MEASURED,   "meta", "find"),            # live-world hit position
    P("lod_count",    Rank.MEASURED,   "meta", "asset"),           # UStaticMesh::GetNumLODs
    P("in_level",     Rank.MEASURED,   "meta", "asset"),           # which sublevel holds it
    P("materials",    Rank.MEASURED,   "meta", "asset"),           # material slot names
    P("color",        Rank.ESTIMATED,  "meta", "asset"),           # best-effort material param guess
    P("biome",        Rank.CLASSIFIED, "meta", "asset"),           # project tag (absent unless set)
    P("season",       Rank.CLASSIFIED, "meta", "asset"),           # project tag (absent unless set)

    # --- semantic handoff (region_assets_summary; neuromap × NeuroBrowser) ---
    P("inventory",    Rank.MEASURED,   "semantic", "assets"),      # unique-asset rollup for NB lookup
    P("matches",      Rank.ESTIMATED,  "semantic", "search"),      # NB embedding cosine = an estimate

    # --- probe honesty carriers ---
    P("truncated",    Rank.MEASURED,   "meta", "probe"),           # cap hit is a fact
    P("sampled",      Rank.ESTIMATED,  "meta", "probe"),           # sampled-fraction aspect

    # --- reserved syntax carriers ---
    P("callable",       Rank.MEASURED,   RESERVED, "meta"),
    P("pattern_match",  Rank.CLASSIFIED, RESERVED, "meta"),   # L4b, empty in v0.1 (O7)
]

PREDICATES = {p.name: p for p in _DEFS}


def lookup(name: str) -> P:
    """Resolve a predicate; unknown names come back as enrichment (spec 4.4)."""
    p = PREDICATES.get(name)
    if p is not None:
        return p
    return P(name, Rank.CLASSIFIED, ENRICHMENT, "enrichment")


def inherent_rank(name: str) -> str:
    return lookup(name).inherent


# 8-way compass. Convention (probe contract + normative sample): N=+Y, E=+X
# (map/math convention; the sample's chair sits at -Y of the desk and reads
# dir=S). UE yaw 0 faces +X = east, so bearing = (90 - yaw) % 360.
# GSDL text always speaks in bearings (yaw=0deg means facing N).
COMPASS_8 = ["N", "NE", "E", "SE", "S", "SW", "W", "NW"]


def bearing_to_compass(bearing_deg: float) -> str:
    idx = int(round((bearing_deg % 360.0) / 45.0)) % 8
    return COMPASS_8[idx]


def yaw_to_bearing(ue_yaw_deg: float) -> float:
    """UE yaw (0=+X, counterclockwise-in-math-terms) -> compass bearing."""
    return (90.0 - ue_yaw_deg) % 360.0


def dir_to_bearing(dx: float, dy: float) -> float:
    """World-plane direction (x=East, y=North) -> compass bearing."""
    import math
    return math.degrees(math.atan2(dx, dy)) % 360.0
