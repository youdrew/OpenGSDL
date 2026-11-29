#pragma once

#include "CoreMinimal.h"

/**
 * Aerial top-down capture (航拍图) - NeuroMap's native port of
 * LegacyLevelEditor's LegacyMapCapturer (ALegacyMapCapturer + LegacyCapturer).
 *
 * WHY NATIVE AND NOT A LEGACY EDITOR CALL
 * ---------------------------------
 * LegacyEditor's LegacyCapturer is welded to LegacyStreamingManager (world base position,
 * the Blocks table, margin loading, Content-asset writes). NeuroMap already owns
 * every piece natively: block-name math (NeuroMapLevelGridModel), tile world
 * geometry (WorldComposition AbsolutePosition), the synchronous tile-loading
 * recipe (the fly_to op's WorldBrowser pattern) and SceneCapture mechanics
 * (NeuroMapView). Porting keeps the 8777 basemap pipeline working on machines
 * and worlds where LegacyLevelEditor holds no pre-captured textures.
 *
 * THREE MODES (exactly one input set per request)
 *   1. BlockIndices  - one World Composition block (Heightmap_xX_yY), its
 *      8x8 tiles plus a one-tile margin ring streamed in first so the block's
 *      edges do not render black. Depth 0 writes one <Block>.jpg; deeper
 *      captures write the quadtree into <Block>/Block_i.<ext> (LegacyEditor's file
 *      contract, so Sunshine-side consumers keep working).
 *   2. LevelNames    - non-grid levels (special/underground maps), framed by
 *      the level's LevelBounds actor; appends LevelCaptureInfo.json (LegacyEditor's
 *      schema) so the panel's special-map overlay can locate the shots.
 *   3. Positions     - arbitrary world positions with an explicit ortho size.
 *
 * THREADING: everything runs synchronously on the game thread (tile streaming
 * and CaptureScene both require it). One Capture() call is one request; the
 * 8777 panel drives multi-block progress by calling once per block.
 */

/** What to capture. Exactly one of the three arrays may be non-empty. */
struct NEUROMAPLEVELSEARCH_API FNeuroMapAerialCaptureRequest
{
    /** Mode 1: block indices (already signed - x01 is -1 BEFORE it gets here). */
    TArray<FIntPoint> BlockIndices;

    /** Mode 2: non-grid level short names (special / underground maps). */
    TArray<FString> LevelNames;

    /** Mode 3: world-space positions (cm), paired with OrthoSizeCm. */
    TArray<FVector> Positions;
    int32 OrthoSizeCm = 0;

    /** Grid level name prefix; the project's convention is "Heightmap". */
    FString LevelPrefix = TEXT("Heightmap");

    /** Per-block tile split; 8x8 on this project (LegacyEditor BlockSubLevelNum). */
    FIntPoint Division = FIntPoint(8, 8);

    /** Quadtree depth: 0 = one shot of the whole region, 1 = +4, 2 = +16. */
    int32 Depth = 0;

    /** Render-target edge in pixels (square). */
    int32 CaptureResolution = 2048;

    /** >0: box-downsample to this edge before encoding (basemaps use 512). */
    int32 ExportSize = 0;

    /** jpg (default, IImageWrapper) or png (Kismet ExportRenderTarget). */
    FString ImageFormat = TEXT("jpg");

    /** JPEG quality 1-100. */
    int32 JpegQuality = 85;

    /** Output directory. Mode 1 depth 0 writes <OutDir>/<Block>.<ext> directly. */
    FString OutDir;

    /** Also write Sequenced/Depth_d_Block_k.<ext> alongside Block_i (LegacyEditor variant). */
    bool bSequencedNames = false;

    /** Mode 1: stream the block's tiles + margin ring in before shooting. */
    bool bLoadTiles = true;

    /** Merge results into a basemaps manifest.json sitting in OutDir. */
    bool bMergeBasemapManifest = false;

    /**
     * Mode 1, depth-0 shot only: also bake the shot into the block's Content
     * basemap texture (<WorldRoot>/Resource/Map/Block/<Block>, LegacyEditor's
     * GetBlockBaseTexture path). This is what the C++ Shots panel's map grid
     * actually displays - without it a fresh capture only updates the 8777
     * panel's JPG. Existing textures are updated IN PLACE (cached panel
     * brushes pick up the new pixels on the next grid revision bump), then
     * the texture package is saved (targeted single-package save, NOT
     * LegacyEditor's save-everything-dirty). OFF by default: it creates and
     * saves a texture package inside the host project's Content, so callers
     * must opt in explicitly with "bake_asset": true.
     */
    bool bBakeContentAsset = false;

    /** >0: scoped DirectionalLight intensity boost for the capture (restored after). */
    float DirectionalLightBoost = 10.0f;

    /** LegacyEditor-style show-flag switches: "noFog" disables, "Fog" enables. */
    TArray<FString> ShowFlagSwitches;

    /** 0 = auto (max(content top Z + 100 m, 500 m)); else absolute camera Z (cm). */
    double CameraZCm = 0.0;

    /** Settle time after streaming before the first shot (cold-shader warm-up). */
    float SettleSeconds = 1.0f;

    /**
     * Progress callback, invoked BEFORE each unit shot with (done, total, label).
     * Return false to cancel the rest of the request (partial results stand).
     */
    TFunction<bool(int32, int32, const FString&)> Progress;
};

struct NEUROMAPLEVELSEARCH_API FNeuroMapAerialShot
{
    /** File stem without extension ("Heightmap_x0_y0", "Block_3", a level name). */
    FString Name;
    FString FilePath;
    /** Mode 1: the owning block (valid flag separates it from mode 2/3 shots). */
    FIntPoint Block = FIntPoint::ZeroValue;
    bool bHasBlock = false;
    int32 Depth = 0;
};

struct NEUROMAPLEVELSEARCH_API FNeuroMapAerialCaptureResult
{
    TArray<FNeuroMapAerialShot> Shots;
    TArray<FString> Errors;
    TArray<FString> Warnings;

    /** Tiles this request streamed in (never tiles that were already loaded). */
    int32 TilesLoaded = 0;

    /** Content packages baked by bBakeContentAsset (package paths, for reporting). */
    TArray<FString> BakedAssets;

    bool Ok() const { return Errors.Num() == 0 && Shots.Num() > 0; }
};

namespace NeuroMapAerialCapture
{

/**
 * Run one capture request. The current editor world is resolved internally;
 * without a World Composition world mode 1 fails with an explicit error.
 */
NEUROMAPLEVELSEARCH_API FNeuroMapAerialCaptureResult Capture(
    const FNeuroMapAerialCaptureRequest& Request);

/**
 * Merge captured basemap files into <Dir>/manifest.json: maps[block] = file,
 * sources[block] = Source, captured names leave missing[], exported_at refreshes.
 * Other manifest fields (size, failed, skipped_names) are preserved untouched.
 * Safe on a missing/corrupt manifest (a fresh skeleton is written).
 */
NEUROMAPLEVELSEARCH_API bool MergeBasemapManifest(
    const FString& Dir,
    const TArray<FNeuroMapAerialShot>& Shots,
    const FString& Source);

/**
 * Expand one block into its own Division.X*Division.Y tile names plus the
 * one-tile margin ring of the eight neighbouring blocks (LegacyEditor
 * GetBlockMarginSubLevelNames semantics: shared edges, four corners).
 * Pure name math - existence filtering against the world is the caller's job.
 */
NEUROMAPLEVELSEARCH_API TArray<FString> ExpandBlockTileNames(
    const FString& Prefix, const FIntPoint& BlockIndex, const FIntPoint& Division,
    bool bIncludeMarginRing);

/**
 * Monotonic counter bumped on every successful content-asset bake. The Shots
 * panel folds this into its grid snapshot's BaseMapRevision so cached block
 * brushes are dropped and re-fetched (via LegacyEditor GetBaseTexture, which then
 * returns the SAME texture object we just updated in place).
 */
NEUROMAPLEVELSEARCH_API int32 GetBasemapBakeRevision();

} // namespace NeuroMapAerialCapture
