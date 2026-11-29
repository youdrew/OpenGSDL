"""The GSDL language card: a compact, self-contained reading guide served to
consumer LLMs via the `gsdl_help` MCP tool. Keep it under ~120 lines - it is
meant to be cheap to inline into a downstream context."""

LANGUAGE_CARD = """\
# GSDL v0.1 reading guide (for LLM consumers)

GSDL describes a 3D scene region as SPO triples: `<subject> <predicate> <object>.`
It is a cooked *description*, not a data dump: counts, stats and relations were
computed by a probe from ground-truth scene data (no vision involved).

## Document shape
```
@gsql v0.1              # schema version
@project: <name>
@asset_classes: [...]   # instance kinds present (StaticMesh, Foliage, ...)
@enrichment: []         # project-side semantic add-ons ([] = pure backbone)
@frame: m               # all lengths in meters; angles in degrees
region(id=R1, bbox=[x0..x1, y0..y1, z0..z1]m) {
  # -- <themed block> --
  <subject> <predicate> <object>.   # aligned columns, one fact per line
}
```

## Frame & compass
Map convention: N=+Y, E=+X. All yaw values in GSDL text are compass bearings
(0°=N, 90°=E, clockwise); `facing #N` = toward +Y.
`located_at [x, y, z]m` = a point that actually sits on the subject: the object
footprint center for one instance, or a cluster's REPRESENTATIVE member (the
member nearest the centroid) - so fly_to / describe_region(anchor=) there
lands on real geometry. A cluster's spread is in `bound`; a dispersed cluster's centroid is
NOT reported (it can fall in empty space between members).
`bound [a×b×c]m` = object dims along its local axes (cluster: envelope AABB).

## Precision marks (3 ranks)
- no mark  -> measured by the probe (exact), or the predicate's natural rank
- `~0.88`  -> estimated (encoder inference; may carry `(±0.1)`)
- `#N` / `{...}#` -> classified: a qualitative judgment or bucket
Natural ranks you may assume when unmarked: located_at/bound/pose/count are
measured; salience is estimated; role/is_a/summary and all spatial relation
verdicts (on/near/of/attached_to/surrounds) are classified judgments.
Derived values inherit the WEAKEST input rank; any bucketing makes it `#`.

## Core predicates
contains, count            inventory of the region
located_at, bound, pose    geometry (pose = position @ yaw in one line)
on, near, of, attached_to  spatial relations (`of` = belongs to that anchor)
offset (dir=SE, d=2.0m)    where it sits relative to its `of` anchor
facing #N                  8-way orientation label
surrounds, connected_to    ring / topology relations
role anchor, salience ~x   visual importance (salience in [0,1], >0.8 anchor)
larger_than, similar_to    size comparisons (by=+62% modifier when useful)
density, yaw_entropy,      region stats: density = count/area (/m2);
evenness, clustering       yaw_entropy 0=aligned 1=scattered; evenness
                           (clark-evans) <1 clustered; clustering (hopkins)
                           >0.5 clustered
footprint_share {a:0.62}#  share of region floor area by subject
vertical_layers {...}#     floor / elevated / wall occupancy counts
size_dist {S:5, M:1}#      size buckets by max dim: S<1m<=M<3m<=L
summary "..."              one-line digest (read this first)
wall.N/S/E/W, terrain, me  implicit subjects: region walls, ground, viewpoint

## Clusters & LoD
Big scenes aggregate: `pine_c1 is_a cluster` + `count 200` + envelope `bound`.
LoD0=summary only; LoD1=+inventory/stats; LoD2=+geometry/relations/terrain;
LoD3=+per-instance `pose` lines (`pine_c1.3` = member 3 of pine_c1).

## Deep dives (call as MCP tools)
expand(target=<id>, into=instances|subclusters|stats)
compare(A=<id>, B=<id>, on=size|count|density|salience|yaw_entropy|height)
relation_trace(from=<id>, via=<predicate|any>, depth=N)
breakdown(R=<region>, by=asset_class|size_class|layer)
Results come from the same snapshot as the description - safe to combine.

## Vision blocks (extension; same rank rules)
Terrain form (inside terrain block):
  ridge_line/valley_line [[x,y,z],...]m#   crest/trench polylines (top-down form)
  peak_at/saddle_at [x,y,z]m#              with prominence in the comment
View blocks use a `view(id=V1, region=R1)` shell:
  V1 camera_at [x,y,z]m @ yaw=..° pitch=..° fov=..°    (yaw = compass bearing)
  V1 image "path" (WxH)                     PNG on disk; annotated copy has
                                            subject labels drawn in
  V1 sees pine_c1 {dir,dist,screen,cov}~    projected, occlusion NOT applied
  V1 sees_far pagoda01 {dir,dist,...}~      distant/small but in frame (one
                                            entry per asset guaranteed)
  pixel[x,y] hits pine_c1.17 at [..]m       line-trace ground truth (measured)
  pixel[x,y] overlaps water01 ~{dist:..}    AABB fallback: ray hit no collision
                                            but pierced a known box AHEAD; a
                                            ray into open sky stays `nothing`
  V1 coverage {a:12%, terrain:40%, sky:..}  ray-grid mask share (measured*)
  V1 occluded pine_c3 ~0.8                  expected-vs-actual estimate
  V1 skyline [[bearing,elev],...]deg#       silhouette; skyline_of = who forms it
  *rays see COLLISION geometry only - no-collision decorative meshes read as sky
Vision tools: capture_view (screenshot+labels), query_view (point/box ->
actor; no args -> whole-frame id mask+coverage), skyline (silhouette;
ref="img.png" compares against a reference image, baseline ~).

## Wayfinding (big worlds)
`scan(id=S1)` blocks: `S1 total N` (LOADED instances only), `S1 dense_at
{bbox, n, top}` (densest cells), `S1 tile <name> {bbox, loaded, dist}` (World
Composition tiles - unloaded ones count 0 until streamed in). Tools:
scan_density (where is the content), fly_to (move editor camera there and
stream tiles). fly_to(coord, look_at=[x,y,z]) flies AND aims the camera at a
point (or bearing=/pitch= to steer by hand) - so you actually SEE the target,
no trig required. A region text may carry `R truncated {arrays_sampled:~x%}`:
counts stay exact, per-instance attribute splits ride the sample (their sums
do NOT reach the region count - that is honest, not a bug).

## Locate (find X by name / concept)
`locate(id=L1)` blocks answer "where is X?" over the regions you have already
described: `<name> in_region R3 {at:[x,y,z]m, count, dir, dist}`. Tools:
search_subjects(name_pattern="*maple*") globs asset names (a known Chinese
literal like "红枫" also expands via a small alias table); for open-ended
concepts use semantic_search instead. filter_subjects(region, name_pattern,
min_height, asset_class) filters one region by structure. All search CACHED regions only - a "no match" note means
scan_density / describe_region that area first. The top hit comes with a ready
`fly_to(..., look_at=...)`. A hit may carry `spread:[a×b]m` = a scattered
cluster whose `at` is a representative member, not one object.
verify_locate(name) cross-checks a cached `at` against a LIVE probe of that spot
-> `verify(id=Vf1)` block with `verdict PASS` (asset is live there) or
`MISMATCH` (nothing / other assets - the tile streamed out or the cache is
stale). Run it before trusting an `at` you are about to fly to in a streaming
world.

## Meta (LIVE world: find by class, per-asset facts)
Unlike locate (cached regions), these query the loaded editor world directly.
`find(id=N1)` blocks list hits: `<name> found_at [x,y,z]m {class, dist}` -
find_by_class(asset_class="*pagoda*", radius=1000, from_camera=true) returns
every LOADED matching instance nearest-first with a ready fly_to.
`asset(id=M1)` blocks answer "what is this asset?": `<asset> lod_count N
{class, count, bound}`, `materials {...}`, `color ~[r,g,b] {hex, param}`,
`<asset> in_level <sublevel> {count, streams_at}`, and `M biome #<x>` /
`M season #<x>`. Tool: actor_meta(name="tree_maple"). Marks are honest:
found_at / lod_count / in_level are measured; colour is a best-effort material-
parameter guess (~); biome/season are project TAGS (#), simply absent when the
project set none (never inferred). Both see LOADED content only.

## Semantic handoff (asset inventory -> external semantic index)
`region_assets_summary(region)` -> `assets(id=A1)` block: the region's UNIQUE
assets ranked by count (`<asset> count N {class, path}`) + a by-class rollup
(`A1 contains <class> {assets, instances}`) + a `# names:` line. The asset names
are the mesh identifiers an external semantic index (e.g. NeuroBrowser) looks up
by - feed them out for category / scene_tags, then synthesise a scene summary.
neuromap stays ground-truth geometry; it runs no model.

`semantic_search("宝箱")` -> `semantic(id=SEM1)` block: the reverse direction -
NeuroBrowser ranks its asset library against a natural-language query, neuromap
joins that ranking to the LOADED scene and live-locates the top matches
(`<asset> matches ~score {count, match}` then `found_at [x,y,z]m {dist, live}`).
`matches` is an embedding estimate (~); `found_at` / `count` are measured. The
vectors never leave NeuroBrowser; neuromap contributes placement ground truth.

## Session / planning tools (no new blocks to read)
tag_region / list_regions / compare_regions name, list, and compare the
regions you cached (compare_regions(on=["diff"]) lists added/removed/moved);
persist_regions / load_regions survive an MCP restart. tool_info(tool) /
nm_status() / debug_log_sample are self-check helpers. All read the same
snapshots - safe to mix.

## Scripted queries (query flavours with no named tool)
query(script) runs a small READ-ONLY Python script over the same cached
snapshots (regions[rid].snapshot/.org/.relset, gsdl.*, helpers.*); the last
expression is the result. Custom filters, cross-region set ops, ad-hoc
rollups - write 3 lines instead of wishing for a new tool. Sandboxed (no
import / file / probe / mutation; loops capped). query("help") prints the
full scope + examples. The named cache tools above are presets of this layer.

Unknown predicates (e.g. `@project:threat_level`) are project enrichment:
treat as classified hints, ignore if irrelevant.

## Getting these tools into your tool set (harness contract, not GSDL)
If your harness defers MCP tools behind a search step, note two things:
- `select:` needs the FULLY-QUALIFIED name. `select:scan_density` is rejected
  as "no matching deferred tools found"; write
  `select:mcp__neuromap__scan_density` (comma-separate several in ONE call:
  `select:mcp__neuromap__scan_density,mcp__neuromap__stream_tiles`).
- A keyword search ranks by how many query words a tool's description matches
  and breaks ties alphabetically, so a bare `neuromap` returns the same short
  prefix every time. Search the TASK words instead ("floating clipping
  placement outlier", "cave opening entrance width", "count instances by
  name"), or name the tool you want directly.
"""
