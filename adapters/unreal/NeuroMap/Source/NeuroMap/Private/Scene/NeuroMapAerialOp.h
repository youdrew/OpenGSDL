// FNeuroMapAerialOp: wire op "aerial_capture" - the aerial top-down capture
// (航拍图) exposed to the file bridge. JSON <-> FNeuroMapAerialCaptureRequest
// translation only; the engine lives in NeuroMapLevelSearch's
// Capture/NeuroMapAerialCapture. Same contract as FNeuroMapView: synchronous
// on the game thread, failures come back as {"status":"error","error":...}.
//
// Wire units are METERS (positions, ortho size, camera z); block indices are
// already-signed integers (x01 must be decoded to -1 by the SENDER).

#pragma once

#include "CoreMinimal.h"
#include "Dom/JsonObject.h"

class FNeuroMapAerialOp
{
public:
    static TSharedRef<FJsonObject> Capture(const TSharedPtr<FJsonObject>& RequestJson);
};
