// FNeuroMapView: vision-extension ops (wire op=capture|rays|skyline).
//
// Same contract as FNeuroMapProbe: runs synchronously on the game thread,
// never throws, failures come back as {"status":"error","error":...}.
// Design note ("ground truth first"): these ops expose what the engine
// already knows - screenshots, line-trace hits, silhouette sweeps - so the
// Python side needs no vision model for in-scene questions.
//
//   capture  - viewport screenshot (or SceneCapture2D at a given pose)
//              -> PNG under Saved/NeuroMap/captures/ + camera parameters
//   rays     - origin + N unit directions -> line-trace hits with actor /
//              asset attribution (serves pixel-pick and view-mask grids)
//   skyline  - azimuth sweep, per column binary-search the horizon pitch
//              -> silhouette polyline with per-column attribution
//
// Known limitation (documented in probe_contract.md): rays/skyline see
// COLLISION geometry. Meshes with collision disabled (decorative foliage)
// are invisible to traces; landscape always traces.

#pragma once

#include "CoreMinimal.h"
#include "Dom/JsonObject.h"

class FNeuroMapView
{
public:
    static TSharedRef<FJsonObject> Capture(const TSharedPtr<FJsonObject>& RequestJson);
    static TSharedRef<FJsonObject> Rays(const TSharedPtr<FJsonObject>& RequestJson);
    static TSharedRef<FJsonObject> Skyline(const TSharedPtr<FJsonObject>& RequestJson);
};
