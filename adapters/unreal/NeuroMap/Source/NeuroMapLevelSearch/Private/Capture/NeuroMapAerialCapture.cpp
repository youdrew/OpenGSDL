// FNeuroMapAerialCapture - see the header for the port contract. The tile
// loading below replicates FWorldTileModel::LoadLevel (WorldBrowser), the same
// recipe the fly_to op runs: preload the package with the
// StreamedLevelsOwningWorld guards, SetShouldBeLoaded + FlushLevelStreaming,
// then SetLevelVisibility with DontModify so loading never dirties the tile.

#include "Capture/NeuroMapAerialCapture.h"
#include "Runtime/Launch/Resources/Version.h"

#include "Capture/NeuroMapCaptureGrid.h"
#include "Grid/NeuroMapLevelGridModel.h"
#include "Levels/NeuroMapLevelWorldIndex.h"

#include "Components/LightComponent.h"
#include "Components/SceneCaptureComponent2D.h"
#include "AssetRegistry/AssetRegistryModule.h"
#include "ContentStreaming.h"
#include "Dom/JsonObject.h"
#include "Editor.h"
#include "EditorLevelUtils.h"
#include "FileHelpers.h"
#include "HAL/IConsoleManager.h"
#include "Engine/DirectionalLight.h"
#include "Engine/Engine.h"
#include "Engine/Level.h"
#include "Engine/LevelBounds.h"
#include "Engine/LevelStreaming.h"
#include "Engine/LevelStreamingDynamic.h"
#include "Engine/SceneCapture2D.h"
#include "Engine/TextureRenderTarget2D.h"
#include "Engine/World.h"
#include "Engine/WorldComposition.h"
#include "HAL/FileManager.h"
#include "HAL/PlatformProcess.h"
#include "HAL/PlatformTime.h"
#include "IImageWrapper.h"
#include "IImageWrapperModule.h"
#include "Misc/FileHelper.h"
#include "Misc/Paths.h"
#include "Modules/ModuleManager.h"
#include "Serialization/JsonReader.h"
#include "Serialization/JsonSerializer.h"
#include "Serialization/JsonWriter.h"
#include "ShaderCompiler.h"
#include "ShowFlags.h"
#include "UObject/Package.h"

DEFINE_LOG_CATEGORY_STATIC(LogNeuroMapAerial, Log, All);

namespace NeuroMapAerialCapturePrivate
{

/** See NeuroMapAerialCapture::GetBasemapBakeRevision. Game-thread only. */
static int32 BasemapBakeRevision = 0;

/** World-space geometry of one block, derived from WorldComposition tiles. */
struct FBlockGeometry
{
    FVector CenterCm = FVector::ZeroVector;
    FVector SizeCm = FVector::ZeroVector;
    /** Highest content top seen across the block's tile bounds (Z only). */
    double ContentTopZCm = 0.0;
    bool bHasContentTop = false;
    int32 FoundTiles = 0;
    bool bValid = false;
};

/**
 * Capture must be read-only for content, but rendering freshly streamed
 * landscape tiles dirties their packages (MIC re-creation when shaders finish
 * compiling) and the light boost round-trips its own package. The game thread
 * is blocked for the whole capture, so no user edit can interleave: anything
 * dirty afterwards that was clean before is OUR side effect, and restoring
 * the pre-capture dirty set exactly is both safe and honest.
 */
struct FPackageDirtyGuard
{
    TSet<FName> PreDirty;
    /** Packages the capture WANTS dirty afterwards (e.g. a basemap texture we
     *  baked but could not save) - Restore leaves their dirty flag alone. */
    TSet<FName> KeepDirty;

    void Snapshot()
    {
        PreDirty.Reset();
        auto Collect = [this](const TArray<UPackage*>& Packages)
        {
            for (UPackage* P : Packages)
            {
                if (P) { PreDirty.Add(P->GetFName()); }
            }
        };
        TArray<UPackage*> Maps, Content;
        UEditorLoadingAndSavingUtils::GetDirtyMapPackages(Maps);
        UEditorLoadingAndSavingUtils::GetDirtyContentPackages(Content);
        Collect(Maps);
        Collect(Content);
    }

    void Restore()
    {
        auto Clean = [this](const TArray<UPackage*>& Packages)
        {
            for (UPackage* P : Packages)
            {
                if (P && !PreDirty.Contains(P->GetFName()) && !KeepDirty.Contains(P->GetFName()))
                {
                    P->SetDirtyFlag(false);
                }
            }
        };
        TArray<UPackage*> Maps, Content;
        UEditorLoadingAndSavingUtils::GetDirtyMapPackages(Maps);
        UEditorLoadingAndSavingUtils::GetDirtyContentPackages(Content);
        Clean(Maps);
        Clean(Content);
    }
};

/** The light boost is scoped: restore whatever we found, however little. */
struct FScopedLightBoost
{
    ADirectionalLight* Light = nullptr;
    float OldIntensity = 0.0f;

    void Apply(UWorld* World, float Intensity)
    {
        if (Intensity <= 0.0f || !World)
        {
            return;
        }
        // LegacyEditor scanned the persistent level only; scanning every loaded level
        // costs nothing and catches worlds whose sun rides in a streaming tile.
        for (ULevel* Level : World->GetLevels())
        {
            if (!Level)
            {
                continue;
            }
            for (AActor* Actor : Level->Actors)
            {
                ADirectionalLight* Candidate = Cast<ADirectionalLight>(Actor);
                if (Candidate && Candidate->GetLightComponent())
                {
                    Light = Candidate;
                    OldIntensity = Candidate->GetLightComponent()->Intensity;
                    Candidate->GetLightComponent()->SetIntensity(Intensity);
                    return;
                }
            }
        }
    }

    ~FScopedLightBoost()
    {
        if (Light && Light->GetLightComponent())
        {
            Light->GetLightComponent()->SetIntensity(OldIntensity);
        }
    }
};

/** LegacyEditor's default show-flag set for map captures, plus locked exposure. */
void ApplyDefaultShowFlags(USceneCaptureComponent2D* SC)
{
    // Fog/SkyLighting off is LegacyEditor parity (ALegacyMapCapturer ctor).
    // EyeAdaptation is deliberately LEFT ON (also LegacyEditor parity): pinning it
    // off fixes exposure at 1.0, which reads ~2 stops dark on this project's
    // sea-heavy blocks (verified on WLarge_N x5_y8, 2026-10-14). Auto-exposure
    // is what brings LegacyEditor's basemaps to their familiar brightness; the
    // per-block exposure variance it introduces is accepted, as it was in
    // every LegacyEditor basemap shipped so far.
    static const TCHAR* Off[] = {
        TEXT("Fog"), TEXT("SkyLighting") };
    for (const TCHAR* Name : Off)
    {
        const int32 Index = SC->ShowFlags.FindIndexByName(Name);
        if (Index != INDEX_NONE)
        {
            SC->ShowFlags.SetSingleFlag(Index, false);
        }
    }
}

/** LegacyEditor TryUpdateSceneCapturerShowFlags semantics: "noFog" off, "Fog" on. */
void ApplyShowFlagSwitches(USceneCaptureComponent2D* SC, const TArray<FString>& Switches)
{
    for (const FString& Switch : Switches)
    {
        FString Name = Switch;
        bool bEnable = true;
        if (Switch.StartsWith(TEXT("no")))
        {
            Name = Switch.RightChop(2);
            bEnable = false;
        }
        const int32 Index = SC->ShowFlags.FindIndexByName(*Name);
        if (Index != INDEX_NONE)
        {
            SC->ShowFlags.SetSingleFlag(Index, bEnable);
        }
    }
}

/**
 * One ortho shot: position the (already configured) capturer, capture, read
 * the pixels back, optionally box-downsample, encode, write. The capturer is
 * reused across the whole request exactly like LegacyEditor's ALegacyMapCapturer.
 */
bool ShootToFile(ASceneCapture2D* Capturer, const FVector& CameraPosCm,
                 const FRotator& Rotation, int32 OrthoWidthCm,
                 int32 CaptureResolution, int32 ExportSize,
                 const FString& ImageFormat, int32 JpegQuality,
                 const FString& FilePath, FString& OutError)
{
    USceneCaptureComponent2D* SC = Capturer->GetCaptureComponent2D();
    if (!SC)
    {
        OutError = TEXT("capturer has no SceneCaptureComponent2D");
        return false;
    }

    UTextureRenderTarget2D* RT = SC->TextureTarget;
    if (!RT || RT->SizeX != CaptureResolution || RT->SizeY != CaptureResolution)
    {
        // LegacyEditor parity (ALegacyMapCapturer::SetupRenderTarget default):
        // RTF_RGBA8_SRGB. Paired with SCS_FinalColorHDR the tonemapper's
        // sRGB encode lands in the RT - this is the exact combo that baked
        // LegacyEditor's basemaps. (RTF_RGBA8 + FinalColorLDR reads ~2 stops
        // dark; RTF_RGBA8 + bForceLinearGamma=true writes linear pixels.)
        RT = NewObject<UTextureRenderTarget2D>(GetTransientPackage());
        RT->RenderTargetFormat = RTF_RGBA8_SRGB;
        RT->bForceLinearGamma = false;
        RT->InitAutoFormat(CaptureResolution, CaptureResolution);
        RT->UpdateResourceImmediate(true);
        SC->TextureTarget = RT;
    }

    Capturer->SetActorLocation(CameraPosCm);
    Capturer->SetActorRotation(Rotation);
    SC->OrthoWidth = OrthoWidthCm;
    SC->CaptureScene();

    FTextureRenderTargetResource* Resource = RT->GameThread_GetRenderTargetResource();
    TArray<FColor> Pixels;
    if (!Resource || !Resource->ReadPixels(Pixels))
    {
        OutError = TEXT("render target readback failed");
        return false;
    }

    int32 Width = CaptureResolution;
    int32 Height = CaptureResolution;
    if (ExportSize > 0 && ExportSize < CaptureResolution)
    {
        // Box filter: the capture resolution is an integral supersample of the
        // export size in every flow we ship (2048 -> 512 is 4x4).
        const int32 Kernel = CaptureResolution / ExportSize;
        TArray<FColor> Small;
        Small.SetNumUninitialized(ExportSize * ExportSize);
        for (int32 Y = 0; Y < ExportSize; ++Y)
        {
            for (int32 X = 0; X < ExportSize; ++X)
            {
                uint32 SumR = 0, SumG = 0, SumB = 0, SumA = 0;
                for (int32 KY = 0; KY < Kernel; ++KY)
                {
                    for (int32 KX = 0; KX < Kernel; ++KX)
                    {
                        const FColor& P = Pixels[(Y * Kernel + KY) * CaptureResolution + (X * Kernel + KX)];
                        SumR += P.R; SumG += P.G; SumB += P.B; SumA += P.A;
                    }
                }
                const uint32 Area = Kernel * Kernel;
                FColor& Out = Small[Y * ExportSize + X];
                Out.R = SumR / Area; Out.G = SumG / Area;
                Out.B = SumB / Area; Out.A = SumA / Area;
            }
        }
        Pixels = MoveTemp(Small);
        Width = ExportSize;
        Height = ExportSize;
    }

    IImageWrapperModule& WrapperModule =
        FModuleManager::Get().LoadModuleChecked<IImageWrapperModule>(TEXT("ImageWrapper"));
    const EImageFormat Format = ImageFormat.Equals(TEXT("png"), ESearchCase::IgnoreCase)
        ? EImageFormat::PNG : EImageFormat::JPEG;
    TSharedPtr<IImageWrapper> Wrapper = WrapperModule.CreateImageWrapper(Format);
    if (!Wrapper.IsValid()
        || !Wrapper->SetRaw(Pixels.GetData(), Pixels.GetAllocatedSize(),
            Width, Height, ERGBFormat::BGRA, 8))
    {
        OutError = TEXT("image wrapper rejected the raw pixels");
        return false;
    }

    const FString Dir = FPaths::GetPath(FilePath);
    if (!FPaths::DirectoryExists(Dir))
    {
        IFileManager::Get().MakeDirectory(*Dir, /*Tree*/ true);
    }
    const TArray64<uint8>& Compressed = Wrapper->GetCompressed(Format == EImageFormat::JPEG ? JpegQuality : 0);
    if (!FFileHelper::SaveArrayToFile(Compressed, *FilePath))
    {
        OutError = FString::Printf(TEXT("cannot write %s"), *FilePath);
        return false;
    }
    return true;
}

/**
 * Bake the just-shot RT into the block's Content basemap texture -
 * ALegacyMapCapturer::ExportToAsset semantics, minus LegacyEditor: the texture
 * lives at <WorldRoot>/Resource/Map/Block/<Block> (LegacyEditor
 * GetBlockBaseTexturePath with its default Resource-folder fallback), the
 * existing texture is updated IN PLACE (cached Slate brushes keep pointing at
 * the same object and pick up the new pixels), and the package save is
 * targeted at this one package - NOT LegacyEditor's SaveDirtyPackages(everything),
 * which would also persist the freshly streamed tiles' render-state dirt.
 * Returns the baked package name on success (even if the disk save failed -
 * the in-memory texture is already what the panel shows).
 */
FString BakeBlockBasemapAsset(UTextureRenderTarget2D* RT, const FString& BlockName,
                              TArray<FString>& OutWarnings)
{
    if (!RT)
    {
        return FString();
    }
    const FString WorldRoot = NeuroMapLevelWorld::GetCurrentWorldPackageRoot();
    if (WorldRoot.IsEmpty())
    {
        OutWarnings.Add(TEXT("bake skipped: no current world package root"));
        return FString();
    }
    const FString PackageName =
        FPaths::Combine(WorldRoot, TEXT("Resource"), TEXT("Map"), TEXT("Block"), BlockName);

    UPackage* Package = LoadPackage(nullptr, *PackageName, LOAD_None);
    if (!Package)
    {
        Package = CreatePackage(*PackageName);
    }
    if (!Package)
    {
        OutWarnings.Add(FString::Printf(TEXT("%s: cannot create package %s"),
            *BlockName, *PackageName));
        return FString();
    }
    Package->FullyLoad();

    UTexture2D* Texture = FindObject<UTexture2D>(Package, *BlockName);
    if (!Texture)
    {
        Texture = RT->ConstructTexture2D(Package, *BlockName,
            RF_Public | RF_Standalone | RF_Transactional,
            CTF_Default | CTF_SRGB | CTF_AllowMips, nullptr);
        if (Texture)
        {
            FAssetRegistryModule::AssetCreated(Texture);
        }
    }
    else
    {
        // LegacyEditor's format switch: our RT is RTF_RGBA8_SRGB -> PF_B8G8R8A8.
        ETextureSourceFormat SourceFormat = TSF_Invalid;
        switch (RT->GetFormat())
        {
        case PF_B8G8R8A8:   SourceFormat = TSF_BGRA8;    break;
        case PF_FloatRGBA:  SourceFormat = TSF_RGBA16F;  break;
        default: break;
        }
        if (SourceFormat == TSF_Invalid)
        {
            OutWarnings.Add(FString::Printf(
                TEXT("%s: bake skipped, unsupported RT pixel format %d"),
                *BlockName, (int32)RT->GetFormat()));
            return FString();
        }
#if ENGINE_MAJOR_VERSION > 5 || (ENGINE_MAJOR_VERSION == 5 && ENGINE_MINOR_VERSION >= 4)
        // UpdateTexture2D is deprecated since 5.4; UpdateTexture derives the
        // source format from the RT itself (same BGRA8 / RGBA16F mapping).
        if (!RT->UpdateTexture(Texture))
        {
            OutWarnings.Add(FString::Printf(TEXT("%s: bake skipped, UpdateTexture failed"), *BlockName));
            return FString();
        }
#else
        RT->UpdateTexture2D(Texture, SourceFormat);
#endif
    }
    if (!Texture)
    {
        OutWarnings.Add(FString::Printf(TEXT("%s: ConstructTexture2D failed"), *BlockName));
        return FString();
    }
    Texture->SRGB = true;
    Texture->MipGenSettings = TMGS_FromTextureGroup;
    Texture->PostEditChange();
    Texture->MarkPackageDirty();

    // Targeted save: just this texture package, no prompts. A read-only file
    // (SVN not checked out) fails here with the in-memory update intact - the
    // panel already shows the new pixels, and the caller keeps the package
    // dirty so the user can Ctrl+S later.
    const bool bSaved = UEditorLoadingAndSavingUtils::SavePackages({ Package }, false);
    if (!bSaved)
    {
        OutWarnings.Add(FString::Printf(
            TEXT("%s: baked in memory but package save failed (read-only? SVN 未签出?)"),
            *BlockName));
    }
    return Package->GetFName().ToString();
}

/** The WorldBrowser tile-loading recipe, minus fly_to's distance bookkeeping. */
int32 LoadTilesSynchronously(UWorld* World, const TArray<FName>& PackageNames,
                             TArray<FString>& OutWarnings)
{
    if (!World || PackageNames.Num() == 0)
    {
        return 0;
    }
    // Suppress SlowTask dialogs for the whole automated window: a DDC-missing
    // mesh pops one mid-PostLoad, the dialog pumps Slate, and a queued mouse
    // event can then reenter ProcessEvent while IsRoutingPostLoad (fatal).
    TGuardValue<bool> ScopedSilent(GIsSilent, true);

    TArray<ULevelStreaming*> Pending;
    TSet<ULevelStreaming*> NotLoadedBefore;
    for (const FName& PackageName : PackageNames)
    {
        ULevelStreaming* LS = nullptr;
        for (ULevelStreaming* Existing : World->GetStreamingLevels())
        {
            if (Existing && Existing->HasAnyFlags(RF_Transient)
                && Existing->GetWorldAssetPackageFName() == PackageName)
            {
                LS = Existing;
                break;
            }
        }
        if (!LS)
        {
            ULevelStreamingDynamic* NewLS = NewObject<ULevelStreamingDynamic>(World, NAME_None, RF_Transient);
            NewLS->SetWorldAssetByPackageName(PackageName);
            NewLS->LevelTransform = FTransform::Identity;
            NewLS->PackageNameToLoad = PackageName;
            World->AddStreamingLevel(NewLS);
            LS = NewLS;
        }
        if (LS->GetLoadedLevel() == nullptr)
        {
            NotLoadedBefore.Add(LS);
            ULevel::StreamedLevelsOwningWorld.Add(PackageName, World);
            UWorld::WorldTypePreLoadMap.FindOrAdd(PackageName) = World->WorldType;
            UPackage* Package = LoadPackage(nullptr, *PackageName.ToString(), LOAD_None);
            ULevel::StreamedLevelsOwningWorld.Remove(PackageName);
            UWorld::WorldTypePreLoadMap.Remove(PackageName);
            if (!Package)
            {
                OutWarnings.Add(FString::Printf(
                    TEXT("tile package failed to load: %s"), *PackageName.ToString()));
                continue;
            }
        }
        LS->SetShouldBeLoaded(true);
        LS->SetShouldBeVisible(false);
        LS->SetShouldBeVisibleInEditor(false);
        Pending.Add(LS);
    }

    if (Pending.Num() == 0)
    {
        return 0;
    }
    World->FlushLevelStreaming();
    // Count only tiles this call actually brought in - honest sweep telemetry
    // (re-shooting a loaded block must not report 100 fresh loads).
    int32 Loaded = 0;
    for (ULevelStreaming* LS : Pending)
    {
        if (ULevel* Level = LS->GetLoadedLevel())
        {
            UEditorLevelUtils::SetLevelVisibility(
                Level, true, true, ELevelVisibilityDirtyMode::DontModify);
            if (NotLoadedBefore.Contains(LS))
            {
                ++Loaded;
            }
        }
    }
    return Loaded;
}

/**
 * Block world rect from the naming grid: any tile's AbsolutePosition minus its
 * (J, I) cell offset gives the block's min corner (I rides world Y, J rides
 * world X - see NeuroMapLevelGridModel's header). Unioning every found tile's
 * derived block rect keeps worlds with MISSING tiles (a half-authored block)
 * framed like full ones, and follows worlds whose blocks do not start at x0_y0.
 */
FBlockGeometry ComputeBlockGeometry(UWorld* World, const FString& Prefix,
                                    const FIntPoint& BlockIndex, const FIntPoint& Division)
{
    FBlockGeometry Out;
    if (!World || !World->WorldComposition)
    {
        return Out;
    }

    // Nominal cell size from every surface tile in the world (the panel's
    // recipe): robust on sparse blocks, follows worlds with a non-252 m tile.
    TMap<FString, FIntPoint> SurfaceTilePositions;
    const UWorldComposition::FTilesList& Tiles = World->WorldComposition->GetTilesList();
    for (const FWorldCompositionTile& Tile : Tiles)
    {
        const FString ShortName = FPackageName::GetShortName(Tile.PackageName);
        FNeuroMapLevelCoord Coord;
        FString NamePrefix;
        if (FNeuroMapLevelGridModel::ParseLevelName(ShortName, Coord, NamePrefix))
        {
            SurfaceTilePositions.Add(ShortName,
                FIntPoint(Tile.Info.AbsolutePosition.X, Tile.Info.AbsolutePosition.Y));
        }
    }
    const FIntPoint CellSizeCm = FNeuroMapLevelGridModel::EstimateNominalWorldTileSize(
        SurfaceTilePositions, 25200);

    const FIntPoint WorldOriginXY(World->OriginLocation.X, World->OriginLocation.Y);
    FBox2D Rect(ForceInit);
    for (const FWorldCompositionTile& Tile : Tiles)
    {
        const FString ShortName = FPackageName::GetShortName(Tile.PackageName);
        FNeuroMapLevelCoord Coord;
        FString NamePrefix;
        if (!FNeuroMapLevelGridModel::ParseLevelName(ShortName, Coord, NamePrefix)
            || NamePrefix != Prefix
            || Coord.BlockX != BlockIndex.X || Coord.BlockY != BlockIndex.Y)
        {
            continue;
        }
        const FVector2D TileMinCm(
            Tile.Info.AbsolutePosition.X - WorldOriginXY.X,
            Tile.Info.AbsolutePosition.Y - WorldOriginXY.Y);
        // This tile's presence pins the block's min corner regardless of how
        // many sibling tiles were never authored.
        const FVector2D DerivedBlockMin(
            TileMinCm.X - Coord.SubJ * CellSizeCm.X,
            TileMinCm.Y - Coord.SubI * CellSizeCm.Y);
        const FVector2D DerivedBlockMax(
            DerivedBlockMin.X + Division.X * CellSizeCm.X,
            DerivedBlockMin.Y + Division.Y * CellSizeCm.Y);
        Rect += DerivedBlockMin;
        Rect += DerivedBlockMax;

        if (Tile.Info.Bounds.IsValid)
        {
            const double TopZ = Tile.Info.Bounds.Max.Z;
            if (!Out.bHasContentTop || TopZ > Out.ContentTopZCm)
            {
                Out.ContentTopZCm = TopZ;
                Out.bHasContentTop = true;
            }
        }
        ++Out.FoundTiles;
    }

    if (Out.FoundTiles > 0 && Rect.bIsValid)
    {
        const FVector2D Center = (Rect.Min + Rect.Max) * 0.5;
        const FVector2D Size = Rect.Max - Rect.Min;
        Out.CenterCm = FVector(Center.X, Center.Y, 0.0);
        Out.SizeCm = FVector(Size.X, Size.Y, 0.0);
        Out.bValid = true;
    }
    return Out;
}

/** LegacyEditor parity: pitch -90 straight down, roll 180 (the basemap orientation). */
const FRotator CaptureRotation(-90.0f, 0.0f, 180.0f);

/**
 * LegacyEditor WaitShaderCompile, widened to the interactive editor: freshly
 * streamed landscape tiles photograph GREY while their materials are still
 * compiling, and a basemap written that way stays wrong until someone
 * recaptures the block - so the queue gets drained here, not just in
 * commandlets. The 120 s ceiling keeps a wedged compiler from hanging the
 * editor; every tick of progress resets it via the outer loop.
 */
void WaitForShaders(float SettleSeconds)
{
    if (GShaderCompilingManager)
    {
        const double Deadline = FPlatformTime::Seconds() + 120.0;
        while (GShaderCompilingManager->IsCompiling()
               && FPlatformTime::Seconds() < Deadline)
        {
            GShaderCompilingManager->ProcessAsyncResults(false, false);
            FPlatformProcess::Sleep(0.5f);
        }
        GShaderCompilingManager->ProcessAsyncResults(false, false);
    }
    // Drain whatever texture-streaming requests the load already queued. The
    // streamer only learns our capture view AFTER the first shot, so a perfect
    // first frame is not guaranteed - the 8777 sweep pattern (loop over
    // blocks) self-heals: neighbouring blocks re-shoot shared margin tiles warm.
    IStreamingManager::Get().BlockTillAllRequestsFinished(120.0f);
    FlushRenderingCommands();
    if (SettleSeconds > 0.0f)
    {
        FPlatformProcess::Sleep(SettleSeconds);
    }
}

/**
 * LevelCaptureInfo.json - LegacyEditor's schema (level_capture_infos array with
 * LevelBoxCenter.X style flat fields), load-merge-dedupe by LevelName so
 * repeat captures of one level keep a single, latest, entry.
 */
void AppendLevelCaptureInfos(const FString& OutDir,
                             const TArray<TSharedPtr<FJsonObject>>& NewInfos,
                             TArray<FString>& OutWarnings)
{
    const FString JsonPath = FPaths::Combine(OutDir, TEXT("LevelCaptureInfo.json"));

    TMap<FString, TSharedPtr<FJsonObject>> ByName;
    FString ExistingText;
    if (FFileHelper::LoadFileToString(ExistingText, *JsonPath))
    {
        TSharedPtr<FJsonObject> Root;
        const TSharedRef<TJsonReader<>> Reader = TJsonReaderFactory<>::Create(ExistingText);
        if (FJsonSerializer::Deserialize(Reader, Root) && Root.IsValid())
        {
            const TArray<TSharedPtr<FJsonValue>>* Infos = nullptr;
            if (Root->TryGetArrayField(TEXT("level_capture_infos"), Infos) && Infos)
            {
                for (const TSharedPtr<FJsonValue>& Value : *Infos)
                {
                    if (!Value.IsValid() || Value->Type != EJson::Object)
                    {
                        continue;
                    }
                    const TSharedPtr<FJsonObject>& Obj = Value->AsObject();
                    FString Name;
                    if (Obj->TryGetStringField(TEXT("LevelName"), Name) && !Name.IsEmpty())
                    {
                        ByName.Add(Name, Obj);
                    }
                }
            }
        }
    }
    for (const TSharedPtr<FJsonObject>& Info : NewInfos)
    {
        FString Name;
        if (Info->TryGetStringField(TEXT("LevelName"), Name) && !Name.IsEmpty())
        {
            ByName.Add(Name, Info); // newest wins
        }
    }

    TSharedRef<FJsonObject> Root = MakeShared<FJsonObject>();
    TArray<TSharedPtr<FJsonValue>> Infos;
    for (const TPair<FString, TSharedPtr<FJsonObject>>& Pair : ByName)
    {
        Infos.Add(MakeShared<FJsonValueObject>(Pair.Value));
    }
    Root->SetArrayField(TEXT("level_capture_infos"), Infos);

    FString OutText;
    const TSharedRef<TJsonWriter<>> Writer = TJsonWriterFactory<>::Create(&OutText);
    if (!FJsonSerializer::Serialize(Root, Writer)
        || !FFileHelper::SaveStringToFile(OutText, *JsonPath))
    {
        OutWarnings.Add(FString::Printf(TEXT("cannot write %s"), *JsonPath));
    }
}

} // namespace NeuroMapAerialCapturePrivate

// ------------------------------------------------------------- name expansion

TArray<FString> NeuroMapAerialCapture::ExpandBlockTileNames(
    const FString& Prefix, const FIntPoint& BlockIndex, const FIntPoint& Division,
    bool bIncludeMarginRing)
{
    using FModel = FNeuroMapLevelGridModel;

    auto BlockName = [&Prefix](int32 X, int32 Y)
    {
        return FString::Printf(TEXT("%s_x%s_y%s"), *Prefix,
            *FModel::EncodeAxisIndex(X), *FModel::EncodeAxisIndex(Y));
    };
    auto TileName = [&BlockName](int32 X, int32 Y, int32 I, int32 J)
    {
        return FString::Printf(TEXT("%s_%d_%d"), *BlockName(X, Y), I, J);
    };

    TArray<FString> Names;
    for (int32 I = 0; I < Division.X; ++I)
    {
        for (int32 J = 0; J < Division.Y; ++J)
        {
            Names.Add(TileName(BlockIndex.X, BlockIndex.Y, I, J));
        }
    }

    if (bIncludeMarginRing)
    {
        // LegacyEditor GetBlockMarginSubLevelNames: the four edge rows/columns of
        // the four side neighbours plus the four diagonal corner tiles, so the
        // block's rim never photographs black.
        for (int32 J = 0; J < Division.Y; ++J)
        {
            Names.Add(TileName(BlockIndex.X, BlockIndex.Y - 1, 0, J));
            Names.Add(TileName(BlockIndex.X, BlockIndex.Y + 1, Division.X - 1, J));
        }
        for (int32 I = 0; I < Division.X; ++I)
        {
            Names.Add(TileName(BlockIndex.X - 1, BlockIndex.Y, I, Division.Y - 1));
            Names.Add(TileName(BlockIndex.X + 1, BlockIndex.Y, I, 0));
        }
        Names.Add(TileName(BlockIndex.X - 1, BlockIndex.Y - 1, 0, Division.Y - 1));
        Names.Add(TileName(BlockIndex.X + 1, BlockIndex.Y - 1, 0, 0));
        Names.Add(TileName(BlockIndex.X - 1, BlockIndex.Y + 1, Division.X - 1, Division.Y - 1));
        Names.Add(TileName(BlockIndex.X + 1, BlockIndex.Y + 1, Division.X - 1, 0));
    }
    return Names;
}

// ------------------------------------------------------------------- manifest

bool NeuroMapAerialCapture::MergeBasemapManifest(
    const FString& Dir,
    const TArray<FNeuroMapAerialShot>& Shots,
    const FString& Source)
{
    // Only the depth-0 block shots are basemap material; quadtree children and
    // level/position shots never enter the panel's block-keyed manifest.
    TMap<FString, FString> NewEntries;
    for (const FNeuroMapAerialShot& Shot : Shots)
    {
        if (Shot.bHasBlock && Shot.Depth == 0 && !Shot.FilePath.IsEmpty())
        {
            NewEntries.Add(Shot.Name, FPaths::GetCleanFilename(Shot.FilePath));
        }
    }
    if (NewEntries.Num() == 0)
    {
        return true;
    }

    const FString ManifestPath = FPaths::Combine(Dir, TEXT("manifest.json"));
    TSharedPtr<FJsonObject> Root = MakeShared<FJsonObject>();
    FString Existing;
    if (FFileHelper::LoadFileToString(Existing, *ManifestPath))
    {
        const TSharedRef<TJsonReader<>> Reader = TJsonReaderFactory<>::Create(Existing);
        if (!FJsonSerializer::Deserialize(Reader, Root) || !Root.IsValid())
        {
            Root = MakeShared<FJsonObject>();
        }
    }

    const TSharedPtr<FJsonObject>* MapsPtr = nullptr;
    TSharedPtr<FJsonObject> Maps;
    if (Root->TryGetObjectField(TEXT("maps"), MapsPtr) && MapsPtr && MapsPtr->IsValid())
    {
        Maps = *MapsPtr; // keep existing entries
    }
    else
    {
        Maps = MakeShared<FJsonObject>();
    }
    const TSharedPtr<FJsonObject>* SourcesPtr = nullptr;
    TSharedPtr<FJsonObject> Sources;
    if (Root->TryGetObjectField(TEXT("sources"), SourcesPtr) && SourcesPtr && SourcesPtr->IsValid())
    {
        Sources = *SourcesPtr;
    }
    else
    {
        Sources = MakeShared<FJsonObject>();
    }

    for (const TPair<FString, FString>& Entry : NewEntries)
    {
        Maps->SetStringField(Entry.Key, Entry.Value);
        Sources->SetStringField(Entry.Key, Source);
    }

    // missing[] = old missing minus anything that now has a map. The roster
    // lives on the Python side, so new gaps are not recomputed here - the next
    // basemap_export run rewrites the field authoritatively.
    const TArray<TSharedPtr<FJsonValue>>* MissingArr = nullptr;
    TArray<TSharedPtr<FJsonValue>> Missing;
    if (Root->TryGetArrayField(TEXT("missing"), MissingArr) && MissingArr)
    {
        for (const TSharedPtr<FJsonValue>& Value : *MissingArr)
        {
            const FString Name = Value.IsValid() ? Value->AsString() : FString();
            if (!Name.IsEmpty() && !Maps->HasField(Name))
            {
                Missing.Add(Value);
            }
        }
    }

    Root->SetObjectField(TEXT("maps"), Maps);
    Root->SetObjectField(TEXT("sources"), Sources);
    Root->SetArrayField(TEXT("missing"), Missing);
    if (!Root->HasField(TEXT("size")))
    {
        Root->SetNumberField(TEXT("size"), 512);
    }
    Root->SetStringField(TEXT("exported_at"),
        FDateTime::Now().ToString(TEXT("%Y-%m-%d %H:%M:%S")));

    FString OutText;
    const TSharedRef<TJsonWriter<>> Writer = TJsonWriterFactory<>::Create(&OutText);
    if (!FJsonSerializer::Serialize(Root.ToSharedRef(), Writer))
    {
        return false;
    }
    return FFileHelper::SaveStringToFile(OutText, *ManifestPath);
}

// --------------------------------------------------------------------- engine

int32 NeuroMapAerialCapture::GetBasemapBakeRevision()
{
    return NeuroMapAerialCapturePrivate::BasemapBakeRevision;
}

FNeuroMapAerialCaptureResult NeuroMapAerialCapture::Capture(
    const FNeuroMapAerialCaptureRequest& Request)
{
    using namespace NeuroMapAerialCapturePrivate;

    FNeuroMapAerialCaptureResult Result;
    const double T0 = FPlatformTime::Seconds();

    UWorld* World = GEditor ? GEditor->GetEditorWorldContext().World() : nullptr;
    if (!World)
    {
        Result.Errors.Add(TEXT("no editor world"));
        return Result;
    }

    const int32 ModeCount = (Request.BlockIndices.Num() > 0 ? 1 : 0)
        + (Request.LevelNames.Num() > 0 ? 1 : 0)
        + (Request.Positions.Num() > 0 ? 1 : 0);
    if (ModeCount != 1)
    {
        Result.Errors.Add(TEXT("exactly one of BlockIndices / LevelNames / Positions may be set"));
        return Result;
    }
    if (Request.OutDir.IsEmpty())
    {
        Result.Errors.Add(TEXT("OutDir is empty"));
        return Result;
    }
    if (Request.Positions.Num() > 0 && Request.OrthoSizeCm <= 0)
    {
        Result.Errors.Add(TEXT("Positions mode needs OrthoSizeCm > 0"));
        return Result;
    }

    // One transient capturer for the whole request (LegacyEditor's reuse pattern).
    FActorSpawnParameters SpawnParams;
    SpawnParams.ObjectFlags |= RF_Transient;
    ASceneCapture2D* Capturer = World->SpawnActor<ASceneCapture2D>(
        FVector::ZeroVector, CaptureRotation, SpawnParams);
    if (!Capturer)
    {
        Result.Errors.Add(TEXT("cannot spawn ASceneCapture2D"));
        return Result;
    }
    struct FCapturerGuard
    {
        ASceneCapture2D* Actor;
        ~FCapturerGuard() { if (Actor) { Actor->Destroy(); } }
    } Guard { Capturer };

    USceneCaptureComponent2D* SC = Capturer->GetCaptureComponent2D();
    SC->ProjectionType = ECameraProjectionMode::Orthographic;
    // LegacyEditor parity (ALegacyMapCapturer ctor / CaptureOrtho default):
    // SCS_FinalColorHDR. Verified 2026-10-14 on WLarge_N x5_y8: FinalColorLDR
    // produced an image ~2 stops darker than LegacyEditor's baked basemap of the
    // same block; HDR + RTF_RGBA8_SRGB reproduces LegacyEditor's brightness.
    SC->CaptureSource = ESceneCaptureSource::SCS_FinalColorHDR;
    SC->bCaptureEveryFrame = false;
    SC->bCaptureOnMovement = false;
    ApplyDefaultShowFlags(SC);
    ApplyShowFlagSwitches(SC, Request.ShowFlagSwitches);

    // Everything from here on may dirty packages as a side effect of loading
    // and rendering; the guard's destructor puts the dirty set back exactly.
    FPackageDirtyGuard DirtyGuard;
    DirtyGuard.Snapshot();
    struct FRestoreOnExit { FPackageDirtyGuard& G; ~FRestoreOnExit() { G.Restore(); } } RestoreOnExit { DirtyGuard };

    // DIAGNOSTIC: "aerial_dirtywatch 1" arms a persistent watcher that logs
    // every package whose dirty state flips (during AND after the capture -
    // the marking we are hunting is deferred past Capture()'s return).
    static TAutoConsoleVariable<int32> CVarAerialDirtyWatch(
        TEXT("aerial_dirtywatch"), 0,
        TEXT("Log every package dirty-state flip (LogNeuroMapAerial, dirty-mark)."));
    static FDelegateHandle DirtyWatchHandle;
    if (CVarAerialDirtyWatch.GetValueOnGameThread() != 0 && !DirtyWatchHandle.IsValid())
    {
        DirtyWatchHandle = UPackage::PackageDirtyStateChangedEvent.AddLambda(
            [](UPackage* Pkg)
            {
                if (Pkg)
                {
                    UE_LOG(LogNeuroMapAerial, Warning, TEXT("dirty-mark: %s"), *Pkg->GetName());
                }
            });
    }
    else if (CVarAerialDirtyWatch.GetValueOnGameThread() == 0 && DirtyWatchHandle.IsValid())
    {
        UPackage::PackageDirtyStateChangedEvent.Remove(DirtyWatchHandle);
        DirtyWatchHandle.Reset();
    }

    FScopedLightBoost LightBoost;
    LightBoost.Apply(World, Request.DirectionalLightBoost);

    // Total unit count for the progress callback: per target, the quadtree sum.
    const int32 UnitsPerTarget =
        NeuroMapCaptureGrid::GenAllSubUnits(FVector::ZeroVector, FVector::OneVector, Request.Depth).Num();
    const int32 TargetCount = Request.BlockIndices.Num() + Request.LevelNames.Num()
        + Request.Positions.Num();
    const int32 TotalUnits = UnitsPerTarget * TargetCount;
    int32 DoneUnits = 0;
    bool bCancelled = false;

    auto ReportProgress = [&](const FString& Label) -> bool
    {
        if (Request.Progress && !Request.Progress(DoneUnits, TotalUnits, Label))
        {
            bCancelled = true;
            return false;
        }
        return true;
    };

    // ------------------------------------------------------------- mode: block
    for (const FIntPoint& BlockIndex : Request.BlockIndices)
    {
        if (bCancelled)
        {
            break;
        }
        const FString BlockName = FString::Printf(TEXT("%s_x%s_y%s"),
            *Request.LevelPrefix,
            *FNeuroMapLevelGridModel::EncodeAxisIndex(BlockIndex.X),
            *FNeuroMapLevelGridModel::EncodeAxisIndex(BlockIndex.Y));

        if (Request.bLoadTiles)
        {
            const TArray<FString> TileNames = ExpandBlockTileNames(
                Request.LevelPrefix, BlockIndex, Request.Division, /*ring*/ true);
            const TMap<FString, FString>& TileIndex =
                NeuroMapLevelWorld::GetCurrentWorldTileIndex();
            TArray<FName> PackageNames;
            int32 Missing = 0;
            for (const FString& Name : TileNames)
            {
                if (const FString* Package = TileIndex.Find(Name))
                {
                    PackageNames.Add(FName(**Package));
                }
                else
                {
                    ++Missing;
                }
            }
            if (Missing > 0)
            {
                Result.Warnings.Add(FString::Printf(
                    TEXT("%s: %d tiles do not exist in this world"), *BlockName, Missing));
            }
            Result.TilesLoaded += LoadTilesSynchronously(World, PackageNames, Result.Warnings);
            WaitForShaders(Request.SettleSeconds);
        }

        const FBlockGeometry Geometry =
            ComputeBlockGeometry(World, Request.LevelPrefix, BlockIndex, Request.Division);
        if (!Geometry.bValid)
        {
            Result.Errors.Add(FString::Printf(
                TEXT("%s: no tiles found in the world composition roster"), *BlockName));
            continue;
        }

        const double CameraZ = Request.CameraZCm > 0.0
            ? Request.CameraZCm
            : FMath::Max(50000.0, (Geometry.bHasContentTop ? Geometry.ContentTopZCm : 0.0) + 10000.0);

        const TArray<FNeuroMapCaptureUnit> Units = Request.bSequencedNames
            ? NeuroMapCaptureGrid::GenAllSubUnitsSequenced(Geometry.CenterCm, Geometry.SizeCm, Request.Depth)
            : NeuroMapCaptureGrid::GenAllSubUnits(Geometry.CenterCm, Geometry.SizeCm, Request.Depth);

        // Depth 0 = the basemap convention (<OutDir>/<Block>.<ext>); deeper
        // captures get LegacyEditor's per-block folder so the quadtree files never
        // pollute the basemap glob.
        const FString Ext = Request.ImageFormat.Equals(TEXT("png"), ESearchCase::IgnoreCase)
            ? TEXT("png") : TEXT("jpg");
        const FString UnitDir = Request.Depth > 0
            ? FPaths::Combine(Request.OutDir, BlockName) : Request.OutDir;

        for (const FNeuroMapCaptureUnit& Unit : Units)
        {
            if (!ReportProgress(FString::Printf(TEXT("%s [%d/%d]"),
                    *BlockName, Unit.GlobalIndex + 1, Units.Num())))
            {
                break;
            }
            const bool bRootOnly = (Request.Depth == 0);
            const FString Stem = bRootOnly
                ? BlockName
                : FString::Printf(TEXT("Block_%d"), Unit.GlobalIndex);
            const FString FilePath = FPaths::Combine(UnitDir, Stem + TEXT(".") + Ext);

            FString Error;
            if (ShootToFile(Capturer,
                    FVector(Unit.CenterCm.X, Unit.CenterCm.Y, CameraZ),
                    CaptureRotation, FMath::RoundToInt(Unit.SizeCm.X),
                    Request.CaptureResolution, Request.ExportSize,
                    Request.ImageFormat, Request.JpegQuality, FilePath, Error))
            {
                FNeuroMapAerialShot Shot;
                Shot.Name = bRootOnly ? BlockName : Stem;
                Shot.FilePath = FilePath;
                Shot.Block = BlockIndex;
                Shot.bHasBlock = true;
                Shot.Depth = Unit.Depth;
                Result.Shots.Add(MoveTemp(Shot));

                // The C++ Shots panel reads block basemaps from the Content
                // asset (LegacyEditor GetBaseTexture), NOT from the JPG we just
                // wrote - baking is what makes a fresh capture show up there.
                if (bRootOnly && Request.bBakeContentAsset)
                {
                    const FString BakedPackage = BakeBlockBasemapAsset(
                        SC->TextureTarget, BlockName, Result.Warnings);
                    if (!BakedPackage.IsEmpty())
                    {
                        Result.BakedAssets.Add(BakedPackage);
                        DirtyGuard.KeepDirty.Add(FName(*BakedPackage));
                        ++BasemapBakeRevision;
                    }
                }

                if (!bRootOnly && Request.bSequencedNames)
                {
                    const FString SeqStem = FString::Printf(
                        TEXT("Depth_%d_Block_%d"), Unit.Depth, Unit.SeqIndex + 1);
                    const FString SeqPath = FPaths::Combine(
                        UnitDir, TEXT("Sequenced"), SeqStem + TEXT(".") + Ext);
                    FString SeqError;
                    ShootToFile(Capturer,
                        FVector(Unit.CenterCm.X, Unit.CenterCm.Y, CameraZ),
                        CaptureRotation, FMath::RoundToInt(Unit.SizeCm.X),
                        Request.CaptureResolution, Request.ExportSize,
                        Request.ImageFormat, Request.JpegQuality, SeqPath, SeqError);
                }
            }
            else
            {
                Result.Errors.Add(FString::Printf(TEXT("%s: %s"), *Stem, *Error));
            }
            ++DoneUnits;
        }
    }

    // ------------------------------------------------------------- mode: level
    if (!bCancelled && Request.LevelNames.Num() > 0)
    {
        TArray<TSharedPtr<FJsonObject>> CaptureInfos;
        const FString Ext = Request.ImageFormat.Equals(TEXT("png"), ESearchCase::IgnoreCase)
            ? TEXT("png") : TEXT("jpg");
        const TMap<FString, FString>& TileIndex =
            NeuroMapLevelWorld::GetCurrentWorldTileIndex();

        for (const FString& LevelName : Request.LevelNames)
        {
            if (bCancelled)
            {
                break;
            }
            if (Request.bLoadTiles)
            {
                TArray<FName> PackageNames;
                if (const FString* Package = TileIndex.Find(LevelName))
                {
                    PackageNames.Add(FName(**Package));
                }
                else
                {
                    // Non-tile levels (FGDDG_dixia style) resolve through the
                    // world's package directory instead of the tile index.
                    const FString Root = NeuroMapLevelWorld::GetCurrentWorldPackageRoot();
                    if (!Root.IsEmpty())
                    {
                        PackageNames.Add(FName(*FString::Printf(
                            TEXT("%s%s.%s"), *Root, *LevelName, *LevelName)));
                    }
                }
                Result.TilesLoaded += LoadTilesSynchronously(World, PackageNames, Result.Warnings);
                WaitForShaders(Request.SettleSeconds);
            }

            ULevel* Level = nullptr;
            for (ULevel* Candidate : World->GetLevels())
            {
                if (Candidate
                    && FPackageName::GetShortName(Candidate->GetOutermost()->GetName()) == LevelName)
                {
                    Level = Candidate;
                    break;
                }
            }
            if (!Level)
            {
                Result.Errors.Add(FString::Printf(
                    TEXT("%s: level is not loaded (and could not be loaded)"), *LevelName));
                continue;
            }

            ALevelBounds* BoundsActor = Level->LevelBoundsActor.Get();
            if (!BoundsActor)
            {
                Result.Warnings.Add(FString::Printf(
                    TEXT("%s: no LevelBounds actor, skipped"), *LevelName));
                continue;
            }
            const FBox Box = BoundsActor->GetComponentsBoundingBox();
            if (!Box.IsValid)
            {
                Result.Warnings.Add(FString::Printf(
                    TEXT("%s: empty LevelBounds, skipped"), *LevelName));
                continue;
            }

            const FVector Center = Box.GetCenter();
            const FVector Extent = Box.GetExtent();
            const int32 OrthoWidth = FMath::RoundToInt(
                FMath::Max(Extent.X, Extent.Y) * 2.0);
            const double CameraZ = Request.CameraZCm > 0.0
                ? Request.CameraZCm : (Box.Max.Z + 10000.0);

            if (!ReportProgress(LevelName))
            {
                break;
            }
            const FString FilePath = FPaths::Combine(
                Request.OutDir, LevelName + TEXT(".") + Ext);
            FString Error;
            if (ShootToFile(Capturer, FVector(Center.X, Center.Y, CameraZ),
                    CaptureRotation, OrthoWidth, Request.CaptureResolution,
                    Request.ExportSize, Request.ImageFormat, Request.JpegQuality,
                    FilePath, Error))
            {
                FNeuroMapAerialShot Shot;
                Shot.Name = LevelName;
                Shot.FilePath = FilePath;
                Shot.Depth = 0;
                Result.Shots.Add(MoveTemp(Shot));

                TSharedPtr<FJsonObject> Info = MakeShared<FJsonObject>();
                Info->SetStringField(TEXT("LevelName"), LevelName);
                Info->SetNumberField(TEXT("LevelBoxCenter.X"), Center.X);
                Info->SetNumberField(TEXT("LevelBoxCenter.Y"), Center.Y);
                Info->SetNumberField(TEXT("LevelBoxCenter.Z"), Center.Z);
                Info->SetNumberField(TEXT("LevelBoxSize.X"), Extent.X * 2.0);
                Info->SetNumberField(TEXT("LevelBoxSize.Y"), Extent.Y * 2.0);
                Info->SetNumberField(TEXT("LevelBoxSize.Z"), Extent.Z * 2.0);
                Info->SetNumberField(TEXT("CapturePos.X"), Center.X);
                Info->SetNumberField(TEXT("CapturePos.Y"), Center.Y);
                Info->SetNumberField(TEXT("CapturePos.Z"), CameraZ);
                Info->SetNumberField(TEXT("CaptureOrthoWidth"), OrthoWidth);
                CaptureInfos.Add(Info);
            }
            else
            {
                Result.Errors.Add(FString::Printf(TEXT("%s: %s"), *LevelName, *Error));
            }
            ++DoneUnits;
        }

        if (CaptureInfos.Num() > 0)
        {
            AppendLevelCaptureInfos(Request.OutDir, CaptureInfos, Result.Warnings);
        }
    }

    // --------------------------------------------------------------- mode: pos
    if (!bCancelled && Request.Positions.Num() > 0)
    {
        const FString Ext = Request.ImageFormat.Equals(TEXT("png"), ESearchCase::IgnoreCase)
            ? TEXT("png") : TEXT("jpg");
        for (const FVector& Pos : Request.Positions)
        {
            if (bCancelled)
            {
                break;
            }
            const TArray<FNeuroMapCaptureUnit> Units = Request.bSequencedNames
                ? NeuroMapCaptureGrid::GenAllSubUnitsSequenced(Pos, FVector(Request.OrthoSizeCm), Request.Depth)
                : NeuroMapCaptureGrid::GenAllSubUnits(Pos, FVector(Request.OrthoSizeCm), Request.Depth);
            const double CameraZ = Request.CameraZCm > 0.0 ? Request.CameraZCm : 50000.0;

            for (const FNeuroMapCaptureUnit& Unit : Units)
            {
                if (!ReportProgress(TEXT("position")))
                {
                    break;
                }
                const FString Stem = FString::Printf(TEXT("Block_%d"), Unit.GlobalIndex);
                const FString FilePath = FPaths::Combine(Request.OutDir, Stem + TEXT(".") + Ext);
                FString Error;
                if (ShootToFile(Capturer,
                        FVector(Unit.CenterCm.X, Unit.CenterCm.Y, CameraZ),
                        CaptureRotation, FMath::RoundToInt(Unit.SizeCm.X),
                        Request.CaptureResolution, Request.ExportSize,
                        Request.ImageFormat, Request.JpegQuality, FilePath, Error))
                {
                    FNeuroMapAerialShot Shot;
                    Shot.Name = Stem;
                    Shot.FilePath = FilePath;
                    Shot.Depth = Unit.Depth;
                    Result.Shots.Add(MoveTemp(Shot));
                }
                else
                {
                    Result.Errors.Add(FString::Printf(TEXT("%s: %s"), *Stem, *Error));
                }
                ++DoneUnits;
            }
        }
    }

    if (Request.bMergeBasemapManifest)
    {
        if (!MergeBasemapManifest(Request.OutDir, Result.Shots, TEXT("neuromap_aerial")))
        {
            Result.Warnings.Add(TEXT("basemap manifest merge failed"));
        }
    }

    if (bCancelled)
    {
        Result.Warnings.Add(TEXT("cancelled by progress callback"));
    }
    UE_LOG(LogNeuroMapAerial, Log,
        TEXT("aerial capture: %d shots, %d errors, %d tiles loaded, %.1fs"),
        Result.Shots.Num(), Result.Errors.Num(), Result.TilesLoaded,
        FPlatformTime::Seconds() - T0);
    return Result;
}
