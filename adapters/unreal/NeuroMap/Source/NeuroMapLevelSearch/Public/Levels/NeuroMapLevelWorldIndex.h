// Which world are we actually talking about?
//
// Sublevel SHORT names are not unique in this project: "Heightmap_x0_y1_4_0"
// exists eleven times over (WLarge_N, WLarge_m, WLarge_low_m, WMedium, W4K_A, a
// Prototype folder, ...). Every one of them is a different file with its own
// collaboration lock. Resolving a short name with SearchForPackageOnDisk
// therefore picks an ARBITRARY world, and keying the lock table by short name
// collapses eleven worlds into one entry, last writer winning.
//
// Together those two produced a genuinely baffling symptom: locking a tile
// succeeded, and unlocking the same tile came back "被他人占有，持有者：<你自己>"
// - because the lock had been taken on one world's file and the unlock sent
// against another's, while the holder shown was read out of the collapsed table.
//
// The editor already knows the answer without touching the disk: the current
// world's WorldComposition lists every tile with its full package name. This
// header exposes that list, plus the world's package directory for the cases
// where a level is not a composition tile (extra sublevels, the persistent map).

#pragma once

#include "CoreMinimal.h"

namespace NeuroMapLevelWorld
{

/**
 * Short name -> long package name for the CURRENT editor world's tiles.
 *
 * Empty when there is no world or it has no WorldComposition (a plain level),
 * in which case callers must fall back to their previous behaviour rather than
 * treat "not a tile" as "does not exist".
 *
 * World/composition identity and tile-count changes rebuild immediately.
 * Explicit refresh uses InvalidateCurrentWorldIndex(); unannounced same-count
 * package replacements are detected by an exact name comparison at most once
 * per second on demand. Normal repeated calls do not scan the tile list.
 */
NEUROMAPLEVELSEARCH_API const TMap<FString, FString>& GetCurrentWorldTileIndex();

/** Force the next read to rebuild after a world rescan or explicit UI refresh. */
NEUROMAPLEVELSEARCH_API void InvalidateCurrentWorldIndex();

/** Validate the cache and return its revision for dependent metadata/path caches. */
NEUROMAPLEVELSEARCH_API uint64 GetCurrentWorldIndexRevision();

/**
 * The current world's package directory with a trailing slash, e.g.
 * "/Game/PreviewMap/WLarge_N/", or empty when unknown.
 *
 * Used to decide whether a package name from the server belongs to the world
 * on screen. A prefix test rather than tile membership on purpose: sublevels
 * that are not composition tiles still belong to this world.
 */
NEUROMAPLEVELSEARCH_API FString GetCurrentWorldPackageRoot();

/**
 * Short name of the world the editor has open, e.g. "WLarge_N". Empty when no
 * world is loaded.
 *
 * This is the KEY the atlas data is filed under. The project has seven big
 * worlds (WLarge_N / WMedium / W4K_A / W4K_B / W4K_C / W2K_A / W2K_B)
 * and they all name their tiles Heightmap_xN_yN_I_J, so a short level name is
 * only unique WITHIN a world - "Heightmap_x1_y2_3_4" names a different tile in
 * every one of them. Anything that stores per-level data keyed by short name
 * (the build DB, its shots, the panel roster) therefore has to be scoped by
 * this, or the worlds silently overwrite each other.
 */
NEUROMAPLEVELSEARCH_API FString GetCurrentWorldName();

/** True when Package belongs to the current world (or the world is unknown). */
NEUROMAPLEVELSEARCH_API bool IsPackageInCurrentWorld(const FString& LongPackageName);

} // namespace NeuroMapLevelWorld
