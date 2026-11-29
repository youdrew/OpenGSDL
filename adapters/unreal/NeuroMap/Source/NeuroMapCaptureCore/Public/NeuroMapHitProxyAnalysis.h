#pragma once

#include "CoreMinimal.h"

class HHitProxy;

/**
 * The camera that rendered the HitProxy frame.
 *
 * Terrain is why this exists.  A HitProxy pixel only says WHICH
 * ULandscapeComponent it struck, and one component spans ~31 m, so labelling
 * terrain per component collapses a whole tile's painted layers into two or
 * three (measured on Heightmap_x2_y3_4_5: 11 painted layers -> 2 surviving
 * labels).  With the camera we can shoot each pixel's own ray at that
 * component's heightfield and read the weightmap where the ray actually lands,
 * which is per-pixel granularity for the cost of a cached array lookup.
 *
 * Leave bValid false and terrain falls back to each component's
 * area-dominant layer -- coarse, but never wrong about what is painted there.
 */
struct NEUROMAPCAPTURECORE_API FNeuroMapCaptureView
{
    FVector OriginCm = FVector::ZeroVector;
    FRotator Rotation = FRotator::ZeroRotator;
    /** Horizontal FOV, degrees (FEditorViewportClient::ViewFOV / pose FovH). */
    float HorizontalFovDeg = 90.0f;
    bool bValid = false;
};

/**
 * One visible actor/instanced-mesh subject after HitProxy pixels have been
 * aggregated.  ISM/HISM instances are grouped by component (one foliage
 * type), while ordinary actors are grouped by actor identity.
 */
struct NEUROMAPCAPTURECORE_API FNeuroMapCaptureSubject
{
    FString ActorName;
    FString AssetName;
    FString LevelName;
    FString ColourHex;
    FColor Colour = FColor::Black;
    int64 PixelCount = 0;
    FIntRect PixelBounds = FIntRect(0, 0, 0, 0);
    FVector2D PixelCentroid = FVector2D::ZeroVector;
    FVector PositionCm = FVector::ZeroVector;
    /** Euclidean distance from the capture camera (View.OriginCm) to this
     *  subject's representative point, in centimetres. -1 when no camera View
     *  was supplied (the standalone diagnostic hitmask probe runs without one).
     *  For ISM subjects the point is the dominant visible instance, not the
     *  component bounds origin, so a sprawling foliage component reports where
     *  it actually appears in frame. */
    double DistCm = -1.0;
};

/** Complete, row-cap-independent ownership aggregate for one visible level. */
struct NEUROMAPCAPTURECORE_API FNeuroMapCaptureLevel
{
    FString LevelName;
    int32 SubjectCount = 0;
    int64 PixelCount = 0;
    double Fraction = 0.0;
};

/**
 * Backend-neutral result of one HitProxy frame analysis.
 *
 * MaskPixels uses black for no proxy, white for a non-actor proxy, and a
 * deterministic collision-free colour for every actor/ISM subject.
 */
struct NEUROMAPCAPTURECORE_API FNeuroMapHitProxyAnalysis
{
    int32 Width = 0;
    int32 Height = 0;
    int64 TotalPixels = 0;
    int64 NullPixels = 0;
    int64 OtherProxyPixels = 0;
    int64 ActorPixels = 0;
    int64 InstancedPixels = 0;
    int32 DistinctInstanceCount = 0;
    /**
     * How terrain pixels won their layer label, so a degraded frame is visible
     * instead of silent.  RaySolved + AreaDominant + Unlabelled == TerrainPixels.
     *   RaySolved    the pixel's own ray hit the heightfield -- true per-pixel.
     *   AreaDominant the ray found no surface; labelled with the component's
     *                area-dominant layer (~31 m coarse). Should be near zero;
     *                if it is not, the view info or the height data is wrong.
     *   Unlabelled   the component has no painted layer at all, so there is
     *                nothing to report. This is a property of the content (a
     *                water proxy's components are like this), NOT a failure.
     * TerrainWater is the SUBSET of RaySolved where the camera ray crossed a
     * Water_* proxy's surface before the terrain hit: the pixel shows water,
     * not the painted bed beneath it. These pixels carry the layer code
     * "water" instead of a weightmap layer.
     */
    int64 TerrainPixels = 0;
    int64 TerrainRaySolved = 0;
    int64 TerrainAreaDominant = 0;
    int64 TerrainUnlabelled = 0;
    int64 TerrainWater = 0;
    TArray<FColor> MaskPixels;
    TArray<FNeuroMapCaptureSubject> Subjects;
    TArray<FNeuroMapCaptureLevel> Levels;
};

namespace NeuroMapHitProxyAnalysis
{
    /**
     * Analyze the pointer map returned by FViewport::GetHitProxyMap.
     * The caller retains ownership of the proxies.
     *
     * Pass the rendering camera in View to get per-pixel terrain layers; the
     * default (bValid=false) keeps terrain at per-component granularity.
     */
    NEUROMAPCAPTURECORE_API FNeuroMapHitProxyAnalysis AnalyzeProxyPointers(
        const TArray<HHitProxy*>& Proxies,
        int32 Width,
        int32 Height,
        const FNeuroMapCaptureView& View = FNeuroMapCaptureView());

    /**
     * Decode and analyze a render-target HitProxy ID buffer.  This is the
     * commandlet adapter for the same analysis used by editor viewports.
     */
    NEUROMAPCAPTURECORE_API FNeuroMapHitProxyAnalysis AnalyzeProxyIds(
        const TArray<FColor>& ProxyIds,
        int32 Width,
        int32 Height,
        const FNeuroMapCaptureView& View = FNeuroMapCaptureView());
}
