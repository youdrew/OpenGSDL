// FNeuroMapNav: navigation / wayfinding ops (wire op=scan|fly_to).
//
// Same contract as FNeuroMapProbe: synchronous on the game thread, never
// throws, failures come back as {"status":"error","error":...}.
//
//   scan    - bucket every LOADED instance into an XY navigation-density grid
//             and return the persistent map identity plus the authoritative
//             streaming-Sublevel roster. World Composition supplies authored
//             bounds; classic streaming levels supply mesh-content bounds and
//             instance counts. query.load_sublevels can temporarily load
//             classic levels for measurement and restores editor state.
//   fly_to  - move the editor viewport camera to a world coordinate (and
//             optionally load World Composition tiles around the target the
//             same way the Levels window does), so scan -> fly_to ->
//             describe_region works with no human in the loop.
//   unload_tiles - the inverse of fly_to's streaming half: hand named tiles
//             back to the engine (hide -> SetShouldBeLoaded(false) -> flush ->
//             optional GC) so a long automated sweep cannot pile every visited
//             neighbourhood into memory. ONLY touches transient streaming
//             levels the wire itself created, and never a dirty or currently-
//             edited level, so the user's own work is untouchable.
//   postprocess - toggle every LOADED APostProcessVolume in the editor world.
//             enable=false disables them all (recording prior state); enable=
//             true restores. Used by the Vector Atlas collector to strip the
//             per-tile colour-grading that makes encoded frames' STYLE jump
//             between neighbouring sublevels (per-view auto-exposure untouched).
//   viewport_size - pin the active perspective viewport's RENDER resolution to
//             an exact width x height regardless of the Slate widget's on-screen
//             size (restore=true releases it). Used by the Vector Atlas
//             collector so shot resolution/aspect no longer depend on how the
//             user's editor panels squeeze the viewport; the on-screen widget
//             just scales the presented image, and eye adaptation keeps
//             converging at the pinned size (still the viewport path, NOT the
//             cold offscreen renderer).
//
// Honesty note (mirrors the probe): scan counts what is in memory. Unloaded
// tiles contribute 0 to cells; they appear only in the `tiles` list.

#pragma once

#include "CoreMinimal.h"
#include "Dom/JsonObject.h"

class FNeuroMapNav
{
public:
    static TSharedRef<FJsonObject> Scan(const TSharedPtr<FJsonObject>& RequestJson);
    static TSharedRef<FJsonObject> FlyTo(const TSharedPtr<FJsonObject>& RequestJson);
    static TSharedRef<FJsonObject> UnloadTiles(const TSharedPtr<FJsonObject>& RequestJson);
    static TSharedRef<FJsonObject> PostProcess(const TSharedPtr<FJsonObject>& RequestJson);
    static TSharedRef<FJsonObject> ViewportSize(const TSharedPtr<FJsonObject>& RequestJson);
};
