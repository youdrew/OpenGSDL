#pragma once

#include "CoreMinimal.h"

/** Pure projection contract for SCS_SceneDepth (linear view-axis depth, UE cm).
 *  Pixel centres and horizontal FOV match the standard perspective capture.
 *  The ray is deliberately NOT normalized: depth is forward-axis distance.
 */
namespace NeuroMapSurfaceProjection
{
    NEUROMAPCAPTURECORE_API bool Unproject(
        int32 PixelX, int32 PixelY, int32 Width, int32 Height,
        double LinearDepthCm, double HorizontalFovDegrees,
        const FVector& CameraRelativeCm, const FRotator& Rotation,
        const FVector& WorldOriginCm, FVector& OutAbsoluteCm,
        double MaxDepthCm = 20000000.0, double ProjectionAspect = 0.0);
}
