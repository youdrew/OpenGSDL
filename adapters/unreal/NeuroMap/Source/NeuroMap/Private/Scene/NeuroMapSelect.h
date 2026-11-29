// FNeuroMapSelect: deixis ops (wire op=select|los_ring) - the "pointing"
// half of the 2D<->3D loop that perception ops cannot do.
//
// Same contract as FNeuroMapProbe / FNeuroMapNav / FNeuroMapMeta: synchronous
// on the game thread, never throws, failures come back as
// {"status":"error","error":...}.
//
//   select   - resolve actor references (exact actor name -> exact outliner
//              label -> asset-short-name wildcard, nearest to an optional
//              `at` anchor) and optionally apply them to the editor selection
//              (World Outliner highlight + viewport outline). apply=false is
//              a pure resolver: it returns per-INSTANCE world bounds
//              (GetComponentsBoundingBox - works for Blueprints and skeletal
//              meshes where the asset-level mesh bound of actor_meta comes
//              back empty). names omitted = report the CURRENT selection
//              (the user's pointing finger, read back for the AI).
//   los_ring - line-of-sight probe: trace from a target point to each of a
//              batch of candidate camera positions (target's own actors
//              ignored) and report per candidate whether the segment is
//              clear, how far it stays clear, and what blocks it. One wire
//              round trip for a whole ring of candidates; the caller
//              (focus_on_asset) picks a clear direction / pulls the camera
//              in, instead of framing blind and embedding the camera in a
//              wall (treasure-chest loop: 3 blind framings, 3 black shots).
//
// Honesty note: select mutates editor state (the user's selection). It is
// the first op allowed to do so; the contract keeps it reversible (append /
// re-select) and the response always reports the resulting selection so
// nothing changes silently. los_ring is read-only.

#pragma once

#include "CoreMinimal.h"
#include "Dom/JsonObject.h"

class FNeuroMapSelect
{
public:
    static TSharedRef<FJsonObject> Select(const TSharedPtr<FJsonObject>& RequestJson);
    static TSharedRef<FJsonObject> LosRing(const TSharedPtr<FJsonObject>& RequestJson);
};
