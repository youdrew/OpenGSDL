// FNeuroMapProbe: samples one world region and returns raw-but-bounded scene
// data as JSON. All cooking into GSDL text happens outside UE (Python encoder);
// this class only extracts. Wire units are METERS (UE cm / 100), documented in
// docs/probe_contract.md. Runs synchronously on the game thread.

#pragma once

#include "CoreMinimal.h"
#include "Dom/JsonObject.h"

class UWorld;

// Region query parsed from nm_request.json. Lengths in meters, world frame.
struct FNeuroMapQuery
{
    FString RequestId;
    FString RegionId;              // assigned by the MCP server (e.g. "R1"), echoed back

    // Spatial spec: either bbox, or anchor+radius (circle), or from_camera.
    bool bHasBBox = false;
    double X0 = 0, Y0 = 0, X1 = 0, Y1 = 0;
    bool bCircle = false;
    double AnchorX = 0, AnchorY = 0, Radius = 15.0;
    bool bFromCamera = false;      // anchor = editor viewport camera position

    bool bHasZ = false;            // optional vertical slab filter
    double Z0 = 0, Z1 = 0;

    int32 MaxInstances = 20000;    // hard cap; overflow -> deterministic subsample
    int32 TerrainGrid = 96;        // max terrain cells per side (<=256)
    bool bWantInstances = true;
    bool bWantTerrain = true;
    bool bWantViewpoint = false;

    // Parse from request json ("query" object). Returns false + error on bad input.
    bool Parse(const TSharedPtr<FJsonObject>& RequestJson, FString& OutError);
};

class FNeuroMapProbe
{
public:
    // Never throws; failures come back as {"status":"error","error":...}.
    // RequestJson is the full parsed nm_request.json. Dispatches on
    // query.op: probe (default) | capture | rays | skyline (FNeuroMapView).
    static TSharedRef<FJsonObject> Run(const TSharedPtr<FJsonObject>& RequestJson);

    // Shared by FNeuroMapView so every op fails the same way.
    static TSharedRef<FJsonObject> MakeError(const FString& RequestId, const FString& Message);

    // AI capability switches (console vars NeuroMap.AllowStreaming /
    // NeuroMap.AllowSelect, surfaced as checkboxes in the debug-panel drawer).
    // Read by the fly_to streaming gate + the select dispatch; written by the
    // drawer (and the ~ console). When off, the gated op is refused and the
    // JSON response tells the model the user has disabled it.
    static bool GetAllowStreaming();
    static bool GetAllowSelect();
    static bool GetAllowVlmCaption();
    static void SetAllowStreaming(bool bOn);
    static void SetAllowSelect(bool bOn);
    static void SetAllowVlmCaption(bool bOn);

private:
    static void SampleInstances(UWorld* World, const FNeuroMapQuery& Q, const TSharedRef<FJsonObject>& Response);
    static void SampleTerrain(UWorld* World, const FNeuroMapQuery& Q, const TSharedRef<FJsonObject>& Response);
    static void SampleViewpoint(const TSharedRef<FJsonObject>& Response);
};
