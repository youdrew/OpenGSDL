#include "NeuroMapHitProxyAnalysis.h"
#include "NeuroMapCoreCompat.h"
#include "NeuroMapLandscapeCompat.h"

#include "Components/InstancedStaticMeshComponent.h"
#include "Components/SkeletalMeshComponent.h"
#include "Components/StaticMeshComponent.h"
#include "Engine/Level.h"
#include "Engine/SkeletalMesh.h"
#include "Engine/StaticMesh.h"
#include "EngineUtils.h"
#include "HitProxies.h"
#include "Misc/PackageName.h"
#include "LandscapeComponent.h"       // ULandscapeComponent + GetWeightmapLayerAllocations
#include "LandscapeDataAccess.h"      // FLandscapeComponentDataInterface (height/weight texels)
#include "LandscapeLayerInfoObject.h" // ULandscapeLayerInfoObject::LayerName
#include "LandscapeProxy.h"           // ALandscapeProxy (IsA check on terrain pixels)

namespace
{
struct FSubjectKey
{
    AActor* Actor = nullptr;
    const UInstancedStaticMeshComponent* InstancedComponent = nullptr;
    // Landscape layer code under this PIXEL (e.g. "A_weight045"). Empty for
    // non-terrain. This SPLITS one LandscapeStreamingProxy actor into one
    // subject PER painted layer, so a shot's mask can carry grass / soil /
    // roadrock as separate subjects instead of a single opaque "terrain".
    // The code->semantic (grass/soil/...) translation happens downstream in
    // Python (vector_atlas.terrain_query, against the field team's layer
    // table) to keep this render-analysis layer free of asset-name parsing.
    FName LayerCode = NAME_None;

    bool operator==(const FSubjectKey& Other) const
    {
        return Actor == Other.Actor &&
            InstancedComponent == Other.InstancedComponent &&
            LayerCode == Other.LayerCode;
    }
};

FORCEINLINE uint32 GetTypeHash(const FSubjectKey& Subject)
{
    return HashCombine(
        HashCombine(
            PointerHash(Subject.Actor),
            PointerHash(Subject.InstancedComponent)),
        GetTypeHash(Subject.LayerCode));
}

struct FInstanceKey
{
    const UInstancedStaticMeshComponent* Component = nullptr;
    int32 InstanceIndex = INDEX_NONE;

    bool operator==(const FInstanceKey& Other) const
    {
        return Component == Other.Component &&
            InstanceIndex == Other.InstanceIndex;
    }
};

FORCEINLINE uint32 GetTypeHash(const FInstanceKey& Instance)
{
    return HashCombine(
        PointerHash(Instance.Component),
        ::GetTypeHash(Instance.InstanceIndex));
}

struct FSubjectAccumulator
{
    int64 PixelCount = 0;
    int32 MinX = MAX_int32;
    int32 MinY = MAX_int32;
    int32 MaxX = -1;
    int32 MaxY = -1;
    double SumX = 0.0;
    double SumY = 0.0;
    // ISM subjects only: per-visible-instance pixel count, so Finalize can pick
    // the dominant instance (most screen pixels) as the representative world
    // point instead of the component-wide bounds origin. Left empty for ordinary
    // actors and populated lazily, so non-ISM subjects pay nothing.
    TMap<int32, int32> InstancePixels;
};

struct FLevelAccumulator
{
    TSet<AActor*> Actors;
    TSet<const UInstancedStaticMeshComponent*> InstancedComponents;
    int64 PixelCount = 0;

    int32 SubjectCount() const
    {
        return Actors.Num() + InstancedComponents.Num();
    }
};

FString AssetShortOfActor(AActor* Actor)
{
    if (!Actor)
    {
        return TEXT("?");
    }
    if (Actor->GetClass() && Actor->GetClass()->ClassGeneratedBy)
    {
        FString Name = Actor->GetClass()->GetName();
        Name.RemoveFromEnd(TEXT("_C"));
        return Name;
    }
    TInlineComponentArray<UStaticMeshComponent*> StaticMeshes(Actor);
    for (UStaticMeshComponent* Component : StaticMeshes)
    {
        if (Component && Component->GetStaticMesh())
        {
            return Component->GetStaticMesh()->GetName();
        }
    }
    TInlineComponentArray<USkeletalMeshComponent*> SkeletalMeshes(Actor);
    for (USkeletalMeshComponent* Component : SkeletalMeshes)
    {
        if (NeuroMapGetSkeletalMesh(Component))
        {
            return NeuroMapGetSkeletalMesh(Component)->GetName();
        }
    }
    return Actor->GetClass()
        ? Actor->GetClass()->GetName()
        : FString(TEXT("?"));
}

// ---------------------------------------------------------------------------
// Terrain: which painted layer does THIS PIXEL stand on?
//
// A HitProxy pixel tells us the ULandscapeComponent it struck, nothing finer.
// A component is ~31 m across, so one label per component is not a terrain
// semantic at all: measured on Heightmap_x2_y3_4_5, its 64 components carry 11
// painted layers but collapse to 2 labels (A_weight045 x36, A_weight001 x28),
// and sampling the component centre agrees with its area-dominant layer 63/64
// times -- i.e. every per-component refinement is a no-op by construction.
//
// So we go per pixel.  The pixel's own camera ray is intersected with that
// component's heightfield (all in landscape LOCAL space, where XY is in quads
// and Z is the raw height unit, so no scale bookkeeping), and the weightmap is
// read where the ray lands.  Height and weight texels are decoded ONCE per
// component into plain arrays, so the per-pixel cost is a handful of array
// reads -- no texture locks in the hot loop.
//
// Sampling matches ULandscapeComponent::GetLayerWeightAtLocation exactly (same
// subsection-aware texel indexing, same bilinear height filter), which is the
// engine call whose output was verified against this data (per-point layer
// weights sum to 1.000).  Weights themselves are read nearest-texel: we only
// need the argmax, and a texel is ~0.5 m of world, so bilinear would only move
// the label inside a half-texel band at blend boundaries.
// ---------------------------------------------------------------------------

/** Decoded, ray-queryable copy of one terrain component. */
struct FTerrainComponentData
{
    bool bUsable = false;
    int32 ComponentSizeQuads = 0;
    int32 SubsectionSizeQuads = 0;
    int32 Stride = 0;                     // texels per row, subsections included
    FTransform ComponentToWorld;
    TArray<uint16> Heights;               // Stride*Stride raw landscape heights
    float LocalZMin = 0.0f;
    float LocalZMax = 0.0f;
    TArray<FName> LayerNames;
    TArray<TArray<uint8>> LayerWeights;   // parallel to LayerNames
    /** Whole-component argmax, used when a pixel's ray finds no surface. */
    FName AreaDominant = NAME_None;
};

/**
 * Vertex coordinate (0..ComponentSizeQuads) -> texel index along one axis.
 * Subsections duplicate their shared edge row, so this is not the identity;
 * it is lifted verbatim from GetLayerWeightAtLocation so our samples land on
 * the same texels the engine's own sampler would pick.
 */
FORCEINLINE int32 TerrainTexelIndex(
    int32 Vertex,
    int32 SubsectionSizeQuads,
    int32 Stride)
{
    return FMath::Min(
        ((Vertex / SubsectionSizeQuads) * (SubsectionSizeQuads + 1)) +
            (Vertex % SubsectionSizeQuads),
        Stride - 1);
}

/** Bilinear local height at local XY in quads. */
float TerrainHeightAtLocal(
    const FTerrainComponentData& Data,
    float LocalX,
    float LocalY)
{
    const float Hi = static_cast<float>(Data.ComponentSizeQuads);
    LocalX = FMath::Clamp(LocalX, 0.0f, Hi);
    LocalY = FMath::Clamp(LocalY, 0.0f, Hi);
    const int32 X1 = FMath::FloorToInt(LocalX);
    const int32 Y1 = FMath::FloorToInt(LocalY);
    const int32 X2 = FMath::CeilToInt(LocalX);
    const int32 Y2 = FMath::CeilToInt(LocalY);
    const int32 IX1 =
        TerrainTexelIndex(X1, Data.SubsectionSizeQuads, Data.Stride);
    const int32 IY1 =
        TerrainTexelIndex(Y1, Data.SubsectionSizeQuads, Data.Stride);
    const int32 IX2 =
        TerrainTexelIndex(X2, Data.SubsectionSizeQuads, Data.Stride);
    const int32 IY2 =
        TerrainTexelIndex(Y2, Data.SubsectionSizeQuads, Data.Stride);
    const float S11 = LandscapeDataAccess::GetLocalHeight(
        Data.Heights[IX1 + Data.Stride * IY1]);
    const float S21 = LandscapeDataAccess::GetLocalHeight(
        Data.Heights[IX2 + Data.Stride * IY1]);
    const float S12 = LandscapeDataAccess::GetLocalHeight(
        Data.Heights[IX1 + Data.Stride * IY2]);
    const float S22 = LandscapeDataAccess::GetLocalHeight(
        Data.Heights[IX2 + Data.Stride * IY2]);
    const float LerpX = FMath::Fractional(LocalX);
    const float LerpY = FMath::Fractional(LocalY);
    return FMath::Lerp(
        FMath::Lerp(S11, S21, LerpX),
        FMath::Lerp(S12, S22, LerpX),
        LerpY);
}

/** Nearest-texel argmax over the component's painted layers at local XY. */
FName TerrainLayerAtLocal(
    const FTerrainComponentData& Data,
    float LocalX,
    float LocalY)
{
    const float Hi = static_cast<float>(Data.ComponentSizeQuads);
    const int32 VX = FMath::RoundToInt(FMath::Clamp(LocalX, 0.0f, Hi));
    const int32 VY = FMath::RoundToInt(FMath::Clamp(LocalY, 0.0f, Hi));
    const int32 Index =
        TerrainTexelIndex(VX, Data.SubsectionSizeQuads, Data.Stride) +
        Data.Stride *
            TerrainTexelIndex(VY, Data.SubsectionSizeQuads, Data.Stride);

    FName Best = NAME_None;
    int32 BestWeight = -1;
    for (int32 Layer = 0; Layer < Data.LayerNames.Num(); ++Layer)
    {
        const TArray<uint8>& Weights = Data.LayerWeights[Layer];
        if (!Weights.IsValidIndex(Index))
        {
            continue;
        }
        const int32 Weight = Weights[Index];
        if (Weight > BestWeight)
        {
            BestWeight = Weight;
            Best = Data.LayerNames[Layer];
        }
    }
    return Best;
}

/**
 * Layer code emitted for a terrain pixel whose camera ray crosses a Water_*
 * proxy's surface BEFORE reaching the terrain bed. Water in this project is a
 * separate LandscapeStreamingProxy named Water_<tile> with a translucent PBR
 * material - and translucent primitives write no hit proxy (the user cannot
 * even mouse-pick the sea), so without this geometric override a flooded
 * pixel is labelled with whatever the bed under it is painted with (the
 * "sea reads as 土地+水坑+泥地" bug). Python (terrain_query.translate_mask_rows)
 * maps this code to 水体.
 */
static const FName WaterLayerCode(TEXT("water"));

/** Decode one component's height + weight texels. Never returns null.
 *
 * bHeightsOnly skips the weight layers entirely: a Water_* proxy's
 * components carry no painted layers, and a water-coverage ray query needs
 * only the heightfield. In that mode bUsable means "heights decoded". */
TUniquePtr<FTerrainComponentData> BuildTerrainComponentData(
    ULandscapeComponent* Component,
    bool bHeightsOnly = false)
{
    TUniquePtr<FTerrainComponentData> Data =
        MakeUnique<FTerrainComponentData>();
    if (!Component || Component->SubsectionSizeQuads <= 0 ||
        Component->NumSubsections <= 0 ||
        // The FLandscapeComponentDataInterface constructor dereferences the
        // heightmap unconditionally (the engine's own callers assume it is
        // there), so a component without one must not reach it.
        Component->GetHeightmap(/*InReturnEditingHeightmap=*/true) == nullptr)
    {
        return Data;
    }
    Data->ComponentSizeQuads = Component->ComponentSizeQuads;
    Data->SubsectionSizeQuads = Component->SubsectionSizeQuads;
    Data->Stride =
        (Component->SubsectionSizeQuads + 1) * Component->NumSubsections;
    Data->ComponentToWorld = Component->GetComponentTransform();
    const int32 Texels = Data->Stride * Data->Stride;

    // Same construction GetLayerWeightAtLocation uses (editing layer for the
    // heightmap, base weightmap for the weights), so heights and weights come
    // from the pass the engine itself would read.
    FLandscapeComponentDataInterface DataInterface(Component);

    if (!bHeightsOnly)
    {
    // Weights first: a component with no painted layer has nothing to label,
    // so it must not pay for a heightmap decode. A water proxy's components
    // are all like this.
    TArray<int64> AreaSums;
    for (const FWeightmapLayerAllocationInfo& Alloc :
         Component->GetWeightmapLayerAllocations())
    {
        if (!Alloc.IsAllocated() || !Alloc.LayerInfo ||
            NeuroMapLandscapeLayerName(Alloc.LayerInfo).IsNone())
        {
            continue;
        }
        TArray<uint8> Weights;
        if (!DataInterface.GetWeightmapTextureData(Alloc.LayerInfo, Weights) ||
            Weights.Num() < Texels)
        {
            continue;
        }
        int64 Sum = 0;
        for (int32 Index = 0; Index < Texels; ++Index)
        {
            Sum += Weights[Index];
        }
        Data->LayerNames.Add(NeuroMapLandscapeLayerName(Alloc.LayerInfo));
        Data->LayerWeights.Add(MoveTemp(Weights));
        AreaSums.Add(Sum);
    }
    if (Data->LayerNames.Num() == 0)
    {
        return Data;   // bUsable stays false
    }

    int64 BestSum = -1;
    for (int32 Layer = 0; Layer < AreaSums.Num(); ++Layer)
    {
        if (AreaSums[Layer] > BestSum)
        {
            BestSum = AreaSums[Layer];
            Data->AreaDominant = Data->LayerNames[Layer];
        }
    }
    Data->bUsable = true;
    }   // !bHeightsOnly

    TArray<FColor> HeightTexels;
    DataInterface.GetHeightmapTextureData(HeightTexels, /*bOkToFail=*/true);
    if (HeightTexels.Num() >= Texels)
    {
        Data->Heights.SetNumUninitialized(Texels);
        uint16 MinHeight = MAX_uint16;
        uint16 MaxHeight = 0;
        for (int32 Index = 0; Index < Texels; ++Index)
        {
            const FColor& Texel = HeightTexels[Index];
            const uint16 Height =
                static_cast<uint16>((Texel.R << 8) + Texel.G);
            Data->Heights[Index] = Height;
            MinHeight = FMath::Min(MinHeight, Height);
            MaxHeight = FMath::Max(MaxHeight, Height);
        }
        Data->LocalZMin = LandscapeDataAccess::GetLocalHeight(MinHeight);
        Data->LocalZMax = LandscapeDataAccess::GetLocalHeight(MaxHeight);
    }
    // else: no CPU-side height data (source art not resident). The layer list
    // above still gives the area-dominant fallback label.
    if (bHeightsOnly)
    {
        // A water component without CPU-side heights cannot answer ray
        // queries at all - mark it unusable so the caller skips it.
        Data->bUsable = Data->Heights.Num() >= Texels;
    }
    return Data;
}

/**
 * Per-Analyze-pass terrain resolver.
 *
 * Analyze() walks the proxy array twice (once to accumulate, once to paint the
 * mask) and both passes must agree on every pixel's label, so the first pass
 * records its answer in a one-byte-per-pixel index array that the second pass
 * replays.  One byte, not an FName, keeps the array affordable at the API's
 * 8192x8192 ceiling (67 MB rather than 500 MB of FNames).
 */
class FTerrainLayerSampler
{
public:
    FTerrainLayerSampler(
        const FNeuroMapCaptureView& InView,
        int32 InWidth,
        int32 InHeight,
        int32 NumPixels)
        : Width(FMath::Max(InWidth, 1))
        , Height(FMath::Max(InHeight, 1))
        , PixelCount(FMath::Max(NumPixels, 0))
        , bPerPixel(InView.bValid && InWidth > 0 && InHeight > 0)
        , ViewOrigin(InView.OriginCm)
    {
        const FRotationMatrix Basis(InView.Rotation);
        Forward = Basis.GetScaledAxis(EAxis::X);
        Right = Basis.GetScaledAxis(EAxis::Y);
        Up = Basis.GetScaledAxis(EAxis::Z);
        // FReversedZPerspectiveMatrix(HalfFovX, W, H, near) sets
        // YScale = XScale * W/H, so the vertical half-angle tangent is the
        // horizontal one scaled by H/W.  Same for the editor viewport, which
        // renders the full (unconstrained) viewport rect.
        TanHalfX = FMath::Tan(
            FMath::DegreesToRadians(
                FMath::Clamp(InView.HorizontalFovDeg, 1.0f, 175.0f) * 0.5f));
        TanHalfY = TanHalfX * static_cast<float>(Height) /
            static_cast<float>(Width);
    }

    /** First pass: decide this pixel's layer and remember it. */
    FName Resolve(const ULandscapeComponent* Component, int32 PixelIndex)
    {
        const FTerrainComponentData& Data = DataFor(Component);
        if (!Data.bUsable)
        {
            ++Unlabelled;
            return NAME_None;
        }
        FName Layer = NAME_None;
        float LocalX = 0.0f;
        float LocalY = 0.0f;
        if (bPerPixel && Data.Heights.Num() > 0 &&
            SolveLocalXY(Data, PixelIndex, LocalX, LocalY))
        {
            Layer = TerrainLayerAtLocal(Data, LocalX, LocalY);
            ++RaySolved;
            // Translucent water writes no hit proxy, so a flooded pixel lands
            // on the terrain BED. If a Water_* proxy's surface is in front of
            // the terrain hit along this ray, what the pixel SHOWS is water.
            if (WaterCoversPixel(Component, Data, PixelIndex, LocalX, LocalY))
            {
                Layer = WaterLayerCode;
                ++Water;
            }
        }
        else
        {
            Layer = Data.AreaDominant;
            ++AreaDominant;
        }
        Remember(PixelIndex, Layer);
        return Layer;
    }

    /** Second pass: replay the first pass's decision, no ray work. */
    FName Cached(int32 PixelIndex) const
    {
        if (!PixelLayer.IsValidIndex(PixelIndex))
        {
            return NAME_None;
        }
        const uint8 Slot = PixelLayer[PixelIndex];
        return Slot == 0 ? NAME_None : Codes[Slot - 1];
    }

    bool IsPerPixel() const { return bPerPixel; }

    int64 RaySolved = 0;
    int64 AreaDominant = 0;
    int64 Unlabelled = 0;
    /** Subset of RaySolved re-labelled WaterLayerCode (water surface won). */
    int64 Water = 0;

private:
    const FTerrainComponentData& DataFor(const ULandscapeComponent* Component)
    {
        if (const TUniquePtr<FTerrainComponentData>* Found =
            Cache.Find(Component))
        {
            return *Found->Get();
        }
        // Decoding is a logically-readonly texel read; the engine's own
        // heightmap/weightmap accessors are simply not const-qualified.
        TUniquePtr<FTerrainComponentData> Data = BuildTerrainComponentData(
            const_cast<ULandscapeComponent*>(Component));
        return *Cache.Add(Component, MoveTemp(Data)).Get();
    }

    void Remember(int32 PixelIndex, FName Layer)
    {
        if (Layer.IsNone())
        {
            return;   // slot 0 already means "no layer"
        }
        if (PixelLayer.Num() == 0)
        {
            // Lazy: a frame with no terrain never pays for this array. It is
            // one byte per pixel (not an FName) so it stays affordable at the
            // API's 8192x8192 ceiling. It must be filled whether or not the
            // ray solve is active, because the mask pass replays it verbatim
            // -- otherwise a fallback label would colour differently than it
            // tallied.
            PixelLayer.SetNumZeroed(PixelCount);
        }
        if (!PixelLayer.IsValidIndex(PixelIndex))
        {
            return;
        }
        int32 Slot = INDEX_NONE;
        if (const int32* Found = CodeIndex.Find(Layer))
        {
            Slot = *Found;
        }
        else if (Codes.Num() < 255)   // slot 0 is reserved for "no layer"
        {
            Slot = Codes.Add(Layer);
            CodeIndex.Add(Layer, Slot);
        }
        else
        {
            return;   // pathological frame: leave it unsplit rather than lie
        }
        PixelLayer[PixelIndex] = static_cast<uint8>(Slot + 1);
    }

    /**
     * Intersect the pixel's camera ray with this component's heightfield.
     *
     * Everything happens in landscape local space: XY is in quads
     * (0..ComponentSizeQuads) and Z is the same unit GetLocalHeight returns,
     * so the ray and the heightfield are directly comparable with no scale
     * factors.  The ray is first clipped to the component's XY footprint and
     * its own min/max height slab, which usually leaves a very short segment;
     * we then step it (about one quad of XY travel per step) until the ray
     * drops below the surface and bisect that bracket.
     */
    bool SolveLocalXY(
        const FTerrainComponentData& Data,
        int32 PixelIndex,
        float& OutLocalX,
        float& OutLocalY) const
    {
        const FVector WorldDir = WorldRayDirForPixel(PixelIndex);

        const FVector Origin =
            Data.ComponentToWorld.InverseTransformPosition(ViewOrigin);
        const FVector Dir =
            Data.ComponentToWorld.InverseTransformVector(WorldDir);

        float TMin = 0.0f;
        float TMax = BIG_NUMBER;
        const float Hi = static_cast<float>(Data.ComponentSizeQuads);
        if (!ClipSlab(Origin.X, Dir.X, 0.0f, Hi, TMin, TMax) ||
            !ClipSlab(Origin.Y, Dir.Y, 0.0f, Hi, TMin, TMax) ||
            !ClipSlab(Origin.Z, Dir.Z, Data.LocalZMin - 1.0f,
                      Data.LocalZMax + 1.0f, TMin, TMax))
        {
            return false;
        }

        const FVector EnterPoint = Origin + Dir * TMin;
        if (EnterPoint.Z -
            TerrainHeightAtLocal(Data, EnterPoint.X, EnterPoint.Y) <= 0.0f)
        {
            // Camera is already at or under the surface where the ray enters
            // the component (steep terrain, or a camera inside the hill).
            OutLocalX = EnterPoint.X;
            OutLocalY = EnterPoint.Y;
            return true;
        }

        const float Span = TMax - TMin;
        const float XySpeed = FMath::Sqrt(Dir.X * Dir.X + Dir.Y * Dir.Y);
        const int32 Steps = (XySpeed > KINDA_SMALL_NUMBER)
            ? FMath::Clamp(FMath::CeilToInt(Span * XySpeed), 4, 96)
            : 8;
        float PrevT = TMin;
        for (int32 Step = 1; Step <= Steps; ++Step)
        {
            const float T = TMin + Span * (static_cast<float>(Step) / Steps);
            const FVector Point = Origin + Dir * T;
            const float Gap =
                Point.Z - TerrainHeightAtLocal(Data, Point.X, Point.Y);
            if (Gap <= 0.0f)
            {
                float Above = PrevT;
                float Below = T;
                for (int32 Iteration = 0; Iteration < 8; ++Iteration)
                {
                    const float Mid = 0.5f * (Above + Below);
                    const FVector MidPoint = Origin + Dir * Mid;
                    const float MidGap = MidPoint.Z -
                        TerrainHeightAtLocal(Data, MidPoint.X, MidPoint.Y);
                    if (MidGap > 0.0f) { Above = Mid; } else { Below = Mid; }
                }
                const FVector Hit = Origin + Dir * (0.5f * (Above + Below));
                OutLocalX = Hit.X;
                OutLocalY = Hit.Y;
                return true;
            }
            PrevT = T;
        }
        return false;
    }

    /** Slab clip of Origin+t*Dir against [Lo, Hi]; narrows TMin/TMax. */
    static bool ClipSlab(
        float Origin,
        float Dir,
        float Lo,
        float Hi,
        float& TMin,
        float& TMax)
    {
        if (FMath::Abs(Dir) < SMALL_NUMBER)
        {
            return Origin >= Lo && Origin <= Hi;
        }
        float Near = (Lo - Origin) / Dir;
        float Far = (Hi - Origin) / Dir;
        if (Near > Far) { Swap(Near, Far); }
        TMin = FMath::Max(TMin, Near);
        TMax = FMath::Min(TMax, Far);
        return TMax > TMin;
    }

    /** The pixel's world-space ray direction (unnormalised; the origin is
     *  always ViewOrigin). Shared by the terrain solve and the water test so
     *  both follow the same ray. */
    FVector WorldRayDirForPixel(int32 PixelIndex) const
    {
        const int32 PixelX = PixelIndex % Width;
        const int32 PixelY = PixelIndex / Width;
        const float NdcX =
            (2.0f * (PixelX + 0.5f) / static_cast<float>(Width)) - 1.0f;
        const float NdcY =
            1.0f - (2.0f * (PixelY + 0.5f) / static_cast<float>(Height));
        return Forward + Right * (NdcX * TanHalfX) + Up * (NdcY * TanHalfY);
    }

    /** Forward ray vs world AABB - the cheap reject before a water solve. */
    static bool RayHitsBox(
        const FVector& Origin, const FVector& Dir, const FBox& Box)
    {
        float TMin = 0.0f;
        float TMax = BIG_NUMBER;
        return ClipSlab(Origin.X, Dir.X, Box.Min.X, Box.Max.X, TMin, TMax) &&
               ClipSlab(Origin.Y, Dir.Y, Box.Min.Y, Box.Max.Y, TMin, TMax) &&
               ClipSlab(Origin.Z, Dir.Z, Box.Min.Z, Box.Max.Z, TMin, TMax);
    }

    /**
     * Collect every loaded Water_* proxy's surface (once per frame). These
     * proxies render the sea/lakes but write no hit proxy (translucent), so
     * they never appear in the pixel array; testing their heightfields
     * directly is the only way a flooded pixel can say "water".
     */
    void EnsureWaterScanned(const ULandscapeComponent* AnyComponent)
    {
        if (bWaterScanned)
        {
            return;
        }
        bWaterScanned = true;
        UWorld* World = AnyComponent ? AnyComponent->GetWorld() : nullptr;
        if (!World)
        {
            return;
        }
        for (TActorIterator<ALandscapeProxy> It(World); It; ++It)
        {
            ALandscapeProxy* Proxy = *It;
            if (!Proxy || Proxy->IsHiddenEd() ||
                !Proxy->GetName().StartsWith(TEXT("Water_")))
            {
                continue;   // the project's terrain-water naming convention
            }
            TInlineComponentArray<ULandscapeComponent*> Comps(Proxy);
            for (ULandscapeComponent* Comp : Comps)
            {
                if (!Comp || !Comp->IsVisible())
                {
                    continue;
                }
                FWaterBody Body;
                Body.Surface = BuildTerrainComponentData(
                    Comp, /*bHeightsOnly=*/true);
                if (!Body.Surface->bUsable)
                {
                    continue;
                }
                Body.WorldBounds = Comp->Bounds.GetBox();
                WaterBodies.Add(MoveTemp(Body));
            }
        }
    }

    /**
     * True when this pixel's ray crosses a water surface before the terrain
     * hit at (LocalX, LocalY). Only called for ray-solved terrain pixels:
     * without the terrain hit there is no distance to beat, and a degraded
     * (area-dominant) frame keeps its honest fallback label instead.
     */
    bool WaterCoversPixel(
        const ULandscapeComponent* TerrainComponent,
        const FTerrainComponentData& TerrainData,
        int32 PixelIndex,
        float LocalX,
        float LocalY)
    {
        EnsureWaterScanned(TerrainComponent);
        if (WaterBodies.Num() == 0)
        {
            return false;
        }
        const float TerrainZ = TerrainHeightAtLocal(TerrainData, LocalX, LocalY);
        const FVector TerrainHit =
            TerrainData.ComponentToWorld.TransformPosition(
                FVector(LocalX, LocalY, TerrainZ));
        const double TerrainDistSq = (TerrainHit - ViewOrigin).SizeSquared();
        const FVector Dir = WorldRayDirForPixel(PixelIndex);
        for (const FWaterBody& Body : WaterBodies)
        {
            if (!RayHitsBox(ViewOrigin, Dir, Body.WorldBounds))
            {
                continue;
            }
            float WaterX = 0.0f;
            float WaterY = 0.0f;
            if (!SolveLocalXY(*Body.Surface, PixelIndex, WaterX, WaterY))
            {
                continue;
            }
            const float WaterZ =
                TerrainHeightAtLocal(*Body.Surface, WaterX, WaterY);
            const FVector WaterHit =
                Body.Surface->ComponentToWorld.TransformPosition(
                    FVector(WaterX, WaterY, WaterZ));
            if ((WaterHit - ViewOrigin).SizeSquared() < TerrainDistSq)
            {
                return true;
            }
        }
        return false;
    }

    /** One loaded Water_* proxy component's ray-queryable surface. */
    struct FWaterBody
    {
        TUniquePtr<FTerrainComponentData> Surface;   // heights only
        FBox WorldBounds = FBox(ForceInit);
    };
    TArray<FWaterBody> WaterBodies;
    bool bWaterScanned = false;

    int32 Width = 1;
    int32 Height = 1;
    int32 PixelCount = 0;
    bool bPerPixel = false;
    FVector ViewOrigin = FVector::ZeroVector;
    FVector Forward = FVector::ForwardVector;
    FVector Right = FVector::RightVector;
    FVector Up = FVector::UpVector;
    float TanHalfX = 1.0f;
    float TanHalfY = 1.0f;
    TMap<const ULandscapeComponent*, TUniquePtr<FTerrainComponentData>> Cache;
    TArray<uint8> PixelLayer;
    TArray<FName> Codes;
    TMap<FName, int32> CodeIndex;
};

/** The ULandscapeComponent behind a terrain pixel, or null for non-terrain. */
const ULandscapeComponent* TerrainComponentOfProxy(HHitProxy* Proxy)
{
    HActor* ActorProxy = HitProxyCast<HActor>(Proxy);
    if (!ActorProxy || !ActorProxy->Actor || !ActorProxy->PrimComponent ||
        !ActorProxy->Actor->IsA<ALandscapeProxy>())
    {
        return nullptr;
    }
    return Cast<ULandscapeComponent>(ActorProxy->PrimComponent);
}

FSubjectKey SubjectFromProxy(HHitProxy* Proxy, const FTerrainLayerSampler* Sampler, int32 PixelIndex)
{
    FSubjectKey Subject;
    if (HInstancedStaticMeshInstance* Instance =
        HitProxyCast<HInstancedStaticMeshInstance>(Proxy))
    {
        Subject.InstancedComponent = Instance->Component;
        Subject.Actor = Instance->Component
            ? Instance->Component->GetOwner()
            : nullptr;
    }
    else if (HActor* ActorProxy = HitProxyCast<HActor>(Proxy))
    {
        Subject.Actor = ActorProxy->Actor;
        // Terrain pixels: replay the layer the first pass resolved for this
        // exact pixel, so the mask colours and the subject tally cannot drift
        // apart (re-running the ray solve here would also double its cost).
        if (Sampler && TerrainComponentOfProxy(Proxy))
        {
            Subject.LayerCode = Sampler->Cached(PixelIndex);
        }
    }
    return Subject;
}

FString SubjectAsset(const FSubjectKey& Subject)
{
    // Terrain split by painted layer: emit a stable "terrain::<code>" token so
    // downstream Python (vector_atlas.terrain_query) can map the code to a
    // semantic (grass/soil/...) WITHOUT re-reading any asset. A terrain pixel
    // whose component had no allocated layer still falls through to the actor
    // class name ("LandscapeStreamingProxy") -- that is the real "unknown
    // terrain" case, distinct from a known layer.
    if (Subject.LayerCode != NAME_None)
    {
        return FString::Printf(TEXT("terrain::%s"), *Subject.LayerCode.ToString());
    }
    if (Subject.InstancedComponent)
    {
        if (const UStaticMesh* Mesh =
            Subject.InstancedComponent->GetStaticMesh())
        {
            return Mesh->GetName();
        }
    }
    return AssetShortOfActor(Subject.Actor);
}

FString SubjectColourKey(const FSubjectKey& Subject)
{
    const FString ActorName =
        Subject.Actor ? Subject.Actor->GetName() : FString(TEXT("?"));
    // Instanced foliage is keyed by actor + mesh asset; terrain is keyed by
    // actor + layer code (multiple layers share one LandscapeStreamingProxy
    // actor, so the layer code MUST be in the palette key or every terrain
    // layer collapses to one colour); ordinary actors key on actor alone.
    if (Subject.InstancedComponent)
    {
        return ActorName + TEXT("|") + SubjectAsset(Subject);
    }
    if (Subject.LayerCode != NAME_None)
    {
        return ActorName + TEXT("|") + Subject.LayerCode.ToString();
    }
    return ActorName;
}

FString LevelNameOf(const AActor* Actor)
{
    const ULevel* Level = Actor ? Actor->GetLevel() : nullptr;
    return Level
        ? FPackageName::GetShortName(Level->GetOutermost()->GetName())
        : FString();
}

FNeuroMapHitProxyAnalysis Analyze(
    const TArray<HHitProxy*>& Proxies,
    int32 Width,
    int32 Height,
    const FNeuroMapCaptureView& View)
{
    FNeuroMapHitProxyAnalysis Result;
    Result.Width = Width;
    Result.Height = Height;
    Result.TotalPixels = Proxies.Num();

    FTerrainLayerSampler TerrainSampler(View, Width, Height, Proxies.Num());

    TMap<FSubjectKey, FSubjectAccumulator> BySubject;
    TMap<const ULevel*, FLevelAccumulator> ByLevel;
    TSet<FInstanceKey> SeenInstances;

    const int32 SafeWidth = FMath::Max(Width, 1);
    for (int32 PixelIndex = 0; PixelIndex < Proxies.Num(); ++PixelIndex)
    {
        HHitProxy* Proxy = Proxies[PixelIndex];
        if (!Proxy)
        {
            ++Result.NullPixels;
            continue;
        }

        FSubjectKey Subject;
        // ISM instance index under THIS pixel, or INDEX_NONE for ordinary
        // actors / terrain. Carried past the resolution block so the subject
        // accumulator can tally per-instance pixels and Finalize can pick the
        // dominant visible instance as the representative world point.
        int32 PixelInstanceIdx = INDEX_NONE;
        if (HInstancedStaticMeshInstance* Instance =
            HitProxyCast<HInstancedStaticMeshInstance>(Proxy))
        {
            Subject.InstancedComponent = Instance->Component;
            Subject.Actor = Instance->Component
                ? Instance->Component->GetOwner()
                : nullptr;
            if (!Subject.Actor)
            {
                ++Result.OtherProxyPixels;
                continue;
            }
            ++Result.InstancedPixels;
            PixelInstanceIdx = Instance->InstanceIndex;
            SeenInstances.Add({Instance->Component, Instance->InstanceIndex});
        }
        else if (HActor* ActorProxy = HitProxyCast<HActor>(Proxy))
        {
            Subject.Actor = ActorProxy->Actor;
            if (!Subject.Actor)
            {
                ++Result.OtherProxyPixels;
                continue;
            }
            // Terrain: resolve the painted layer under THIS pixel (see
            // FTerrainLayerSampler). The second mask pass replays the answer
            // recorded here, so both passes group terrain pixels identically.
            if (const ULandscapeComponent* LandC =
                TerrainComponentOfProxy(Proxy))
            {
                ++Result.TerrainPixels;
                Subject.LayerCode = TerrainSampler.Resolve(LandC, PixelIndex);
            }
            ++Result.ActorPixels;
        }
        else
        {
            ++Result.OtherProxyPixels;
            continue;
        }

        if (const ULevel* Level = Subject.Actor->GetLevel())
        {
            FLevelAccumulator& LevelAcc = ByLevel.FindOrAdd(Level);
            ++LevelAcc.PixelCount;
            if (Subject.InstancedComponent)
            {
                LevelAcc.InstancedComponents.Add(
                    Subject.InstancedComponent);
            }
            else
            {
                LevelAcc.Actors.Add(Subject.Actor);
            }
        }

        FSubjectAccumulator& SubjectAcc = BySubject.FindOrAdd(Subject);
        ++SubjectAcc.PixelCount;
        if (PixelInstanceIdx != INDEX_NONE)
        {
            ++SubjectAcc.InstancePixels.FindOrAdd(PixelInstanceIdx);
        }
        const int32 X = PixelIndex % SafeWidth;
        const int32 Y = PixelIndex / SafeWidth;
        SubjectAcc.MinX = FMath::Min(SubjectAcc.MinX, X);
        SubjectAcc.MinY = FMath::Min(SubjectAcc.MinY, Y);
        SubjectAcc.MaxX = FMath::Max(SubjectAcc.MaxX, X);
        SubjectAcc.MaxY = FMath::Max(SubjectAcc.MaxY, Y);
        SubjectAcc.SumX += X;
        SubjectAcc.SumY += Y;
    }
    checkSlow(
        Result.NullPixels +
        Result.OtherProxyPixels +
        Result.ActorPixels +
        Result.InstancedPixels ==
        Result.TotalPixels);
    Result.DistinctInstanceCount = SeenInstances.Num();
    Result.TerrainRaySolved = TerrainSampler.RaySolved;
    Result.TerrainAreaDominant = TerrainSampler.AreaDominant;
    Result.TerrainUnlabelled = TerrainSampler.Unlabelled;
    Result.TerrainWater = TerrainSampler.Water;

    // Assign colours in subject-key order, probing on collision.  This makes
    // Editor and Commandlet masks identical without relying on TMap order.
    TArray<FSubjectKey> PaletteOrder;
    BySubject.GenerateKeyArray(PaletteOrder);
    PaletteOrder.Sort([](const FSubjectKey& Left, const FSubjectKey& Right)
    {
        return SubjectColourKey(Left) < SubjectColourKey(Right);
    });

    constexpr uint32 PaletteSide = 224; // RGB components 16..239
    constexpr uint32 PaletteSpace =
        PaletteSide * PaletteSide * PaletteSide;
    TSet<uint32> UsedColours;
    TMap<FSubjectKey, FColor> Palette;
    Palette.Reserve(PaletteOrder.Num());
    for (const FSubjectKey& Subject : PaletteOrder)
    {
        uint32 Code =
            FCrc::StrCrc32(*SubjectColourKey(Subject)) % PaletteSpace;
        while (UsedColours.Contains(Code))
        {
            Code = (Code + 1) % PaletteSpace;
        }
        UsedColours.Add(Code);
        const uint32 Red = Code % PaletteSide;
        const uint32 Green = (Code / PaletteSide) % PaletteSide;
        const uint32 Blue =
            (Code / (PaletteSide * PaletteSide)) % PaletteSide;
        Palette.Add(Subject, FColor(
            static_cast<uint8>(16 + Red),
            static_cast<uint8>(16 + Green),
            static_cast<uint8>(16 + Blue),
            255));
    }

    // Decode the already-owned proxy pointer array a second time instead of
    // retaining one FSubjectKey per pixel.  At the API's 8192x8192 ceiling a
    // per-pixel key array costs roughly 1 GiB; this baseline-style second pass
    // keeps mask construction O(subjects) memory with identical colours.
    Result.MaskPixels.SetNumUninitialized(Proxies.Num());
    for (int32 PixelIndex = 0; PixelIndex < Proxies.Num(); ++PixelIndex)
    {
        const FSubjectKey Subject =
            SubjectFromProxy(Proxies[PixelIndex], &TerrainSampler, PixelIndex);
        Result.MaskPixels[PixelIndex] = Subject.Actor
            ? Palette.FindRef(Subject)
            : (Proxies[PixelIndex] ? FColor::White : FColor::Black);
    }

    Result.Subjects.Reserve(BySubject.Num());
    for (const TPair<FSubjectKey, FSubjectAccumulator>& Pair : BySubject)
    {
        const FSubjectKey& Key = Pair.Key;
        const FSubjectAccumulator& Acc = Pair.Value;
        FNeuroMapCaptureSubject Subject;
        Subject.ActorName =
            Key.Actor ? Key.Actor->GetName() : FString(TEXT("?"));
        Subject.AssetName = SubjectAsset(Key);
        Subject.LevelName = LevelNameOf(Key.Actor);
        Subject.Colour = Palette.FindRef(Key);
        Subject.ColourHex = FString::Printf(
            TEXT("#%02X%02X%02X"),
            Subject.Colour.R,
            Subject.Colour.G,
            Subject.Colour.B);
        Subject.PixelCount = Acc.PixelCount;
        Subject.PixelBounds =
            FIntRect(Acc.MinX, Acc.MinY, Acc.MaxX, Acc.MaxY);
        Subject.PixelCentroid = Acc.PixelCount > 0
            ? FVector2D(
                Acc.SumX / static_cast<double>(Acc.PixelCount),
                Acc.SumY / static_cast<double>(Acc.PixelCount))
            : FVector2D::ZeroVector;
        if (Key.InstancedComponent)
        {
            // Foliage/ISM: a component's bounds span every instance across the
            // whole level, so a wide foliage type would otherwise report its
            // bounds centre, tens of metres from the fronds actually in frame.
            // Use the instance that owns the most visible pixels in THIS frame
            // as the representative point; fall back to the bounds origin only
            // when no instance was tallied.
            int32 DominantIdx = INDEX_NONE;
            int32 DominantPx = 0;
            for (const TPair<int32, int32>& Ip : Acc.InstancePixels)
            {
                if (Ip.Value > DominantPx)
                {
                    DominantPx = Ip.Value;
                    DominantIdx = Ip.Key;
                }
            }
            FTransform InstanceTr;
            Subject.PositionCm = (DominantIdx != INDEX_NONE &&
                Key.InstancedComponent->GetInstanceTransform(
                    DominantIdx, InstanceTr, /*bWorldSpace=*/true))
                ? InstanceTr.GetTranslation()
                : Key.InstancedComponent->Bounds.Origin;
        }
        else
        {
            Subject.PositionCm = Key.Actor
                ? Key.Actor->GetActorLocation()
                : FVector::ZeroVector;
        }
        // Euclidean distance from the capture camera to the representative
        // point. Only meaningful when a camera View was supplied; the standalone
        // diagnostic hitmask probe runs without one and leaves DistCm at -1.
        Subject.DistCm = View.bValid
            ? (Subject.PositionCm - View.OriginCm).Size()
            : -1.0;
        Result.Subjects.Add(MoveTemp(Subject));
    }
    Result.Subjects.Sort([](
        const FNeuroMapCaptureSubject& Left,
        const FNeuroMapCaptureSubject& Right)
    {
        if (Left.PixelCount != Right.PixelCount)
        {
            return Left.PixelCount > Right.PixelCount;
        }
        const int32 Folded =
            Left.ColourHex.Compare(Right.ColourHex, ESearchCase::IgnoreCase);
        return Folded == 0
            ? Left.ColourHex < Right.ColourHex
            : Folded < 0;
    });

    TArray<const ULevel*> VisibleLevels;
    ByLevel.GenerateKeyArray(VisibleLevels);
    VisibleLevels.Sort([](const ULevel& Left, const ULevel& Right)
    {
        const FString LeftName =
            FPackageName::GetShortName(Left.GetOutermost()->GetName());
        const FString RightName =
            FPackageName::GetShortName(Right.GetOutermost()->GetName());
        const int32 Folded =
            LeftName.Compare(RightName, ESearchCase::IgnoreCase);
        return Folded == 0 ? LeftName < RightName : Folded < 0;
    });
    Result.Levels.Reserve(VisibleLevels.Num());
    for (const ULevel* Level : VisibleLevels)
    {
        const FLevelAccumulator& Acc = ByLevel.FindChecked(Level);
        FNeuroMapCaptureLevel LevelResult;
        LevelResult.LevelName =
            FPackageName::GetShortName(Level->GetOutermost()->GetName());
        LevelResult.SubjectCount = Acc.SubjectCount();
        LevelResult.PixelCount = Acc.PixelCount;
        LevelResult.Fraction = Result.TotalPixels > 0
            ? static_cast<double>(Acc.PixelCount) /
                static_cast<double>(Result.TotalPixels)
            : 0.0;
        Result.Levels.Add(MoveTemp(LevelResult));
    }

    return Result;
}
}

FNeuroMapHitProxyAnalysis NeuroMapHitProxyAnalysis::AnalyzeProxyPointers(
    const TArray<HHitProxy*>& Proxies,
    int32 Width,
    int32 Height,
    const FNeuroMapCaptureView& View)
{
    return Analyze(Proxies, Width, Height, View);
}

FNeuroMapHitProxyAnalysis NeuroMapHitProxyAnalysis::AnalyzeProxyIds(
    const TArray<FColor>& ProxyIds,
    int32 Width,
    int32 Height,
    const FNeuroMapCaptureView& View)
{
    TArray<HHitProxy*> Proxies;
    Proxies.Reserve(ProxyIds.Num());
    for (const FColor& ProxyId : ProxyIds)
    {
        Proxies.Add(GetHitProxyById(FHitProxyId(ProxyId)));
    }
    return Analyze(Proxies, Width, Height, View);
}
