// FNeuroMapNav implementation. See NeuroMapNav.h for the op contracts and
// docs/probe_contract.md for the wire schema.
//
// Instance enumeration mirrors FNeuroMapProbe::SampleInstances (same skips,
// same foliage/ISM per-instance vs blueprint-aggregate rules) so scan cell
// counts and describe_region counts agree on the same world state.
//
// Tile loading in FlyTo replicates FWorldTileModel::LoadLevel (WorldBrowser),
// which is what the Levels window runs when the user double-clicks a tile:
// preload the package with the StreamedLevelsOwningWorld guards, then
// SetShouldBeLoaded + FlushLevelStreaming, then make the level visible with
// the DontModify dirty mode (loading a tile must not dirty it).

#include "Scene/NeuroMapNav.h"
#include "NeuroMapCoreCompat.h"
#include "NeuroMap.h"
#include "NeuroMapCaptureQuality.h"
#include "Scene/NeuroMapProbe.h"

#include "Editor.h"
#include "EditorLevelUtils.h"
#include "EngineUtils.h"
#include "Engine/Level.h"
#include "Engine/LevelStreaming.h"
#include "Engine/LevelStreamingDynamic.h"
#include "Engine/StaticMesh.h"
#include "Engine/SkeletalMesh.h"
#include "Engine/World.h"
#include "Engine/WorldComposition.h"
#include "Engine/PostProcessVolume.h"
#include "GameFramework/Actor.h"
#include "Components/StaticMeshComponent.h"
#include "Components/InstancedStaticMeshComponent.h"
#include "Components/SkeletalMeshComponent.h"
#include "InstancedFoliageActor.h"
#include "LevelEditorViewport.h"
#include "Misc/PackageName.h"
#include "Misc/ScopeExit.h"
#include "Slate/SceneViewport.h"
#include "HAL/PlatformTime.h"
#include "UObject/GarbageCollection.h"
#include "UObject/Package.h"
#include "UObject/UObjectGlobals.h"
#include "Dom/JsonValue.h"

namespace NeuroMapNavPrivate
{
    constexpr double CmPerM = 100.0;

    static double R2(double V) { return FMath::RoundToDouble(V * 100.0) / 100.0; }
    static double R1(double V) { return FMath::RoundToDouble(V * 10.0) / 10.0; }
    static TSharedPtr<FJsonValue> Num(double V) { return MakeShared<FJsonValueNumber>(V); }

    static FString ShortNameFromPath(const FString& Path)
    {
        FString Out = Path;
        int32 Dot;
        if (Out.FindLastChar(TEXT('.'), Dot))
        {
            Out = Out.Mid(Dot + 1);
        }
        else
        {
            int32 Slash;
            if (Out.FindLastChar(TEXT('/'), Slash))
            {
                Out = Out.Mid(Slash + 1);
            }
        }
        return Out;
    }

    // UClass path -> short name, blueprint generated-class "_C" tail removed.
    // ONLY for UClass::GetPathName() paths: "_C" is equally a legal part of a
    // mesh ASSET name (SM_Shrub_C), and the two paths are indistinguishable by
    // shape - stripping it off an asset invents a name that resolves nowhere.
    // Full story in NeuroMapProbe.cpp.
    static FString ClassShortNameFromPath(const FString& ClassPath)
    {
        FString Out = ShortNameFromPath(ClassPath);
        Out.RemoveFromEnd(TEXT("_C"));
        return Out;
    }

    static FString RequestIdOf(const TSharedPtr<FJsonObject>& RequestJson)
    {
        FString Id;
        if (RequestJson.IsValid())
        {
            RequestJson->TryGetStringField(TEXT("request_id"), Id);
        }
        return Id;
    }

    static TSharedPtr<FJsonObject> QueryOf(const TSharedPtr<FJsonObject>& RequestJson)
    {
        const TSharedPtr<FJsonObject>* Q = nullptr;
        if (RequestJson.IsValid() && RequestJson->TryGetObjectField(TEXT("query"), Q) && Q->IsValid())
        {
            return *Q;
        }
        return nullptr;
    }

    static TSharedRef<FJsonObject> BaseResponse(const TSharedPtr<FJsonObject>& RequestJson, const TCHAR* Op)
    {
        TSharedRef<FJsonObject> R = MakeShared<FJsonObject>();
        R->SetNumberField(TEXT("schema_version"), 1);
        R->SetStringField(TEXT("status"), TEXT("ok"));
        R->SetStringField(TEXT("op"), Op);
        if (RequestJson.IsValid())
        {
            FString Id, RegionId;
            RequestJson->TryGetStringField(TEXT("request_id"), Id);
            RequestJson->TryGetStringField(TEXT("region_id"), RegionId);
            if (!Id.IsEmpty()) { R->SetStringField(TEXT("request_id"), Id); }
            if (!RegionId.IsEmpty()) { R->SetStringField(TEXT("region_id"), RegionId); }
        }
        return R;
    }

    static FLevelEditorViewportClient* PerspectiveViewport()
    {
        FLevelEditorViewportClient* Client = GCurrentLevelEditingViewportClient;
        if (Client && Client->IsPerspective())
        {
            return Client;
        }
        if (GEditor)
        {
            for (FLevelEditorViewportClient* C : GEditor->GetLevelViewportClients())
            {
                if (C && C->IsPerspective())
                {
                    return C;
                }
            }
        }
        return nullptr;
    }

    // World-space tile bounds, same formula UWorldComposition uses for its
    // distance queries (Info.Bounds shifted by absolute position - origin).
    static FBox TileWorldBounds(const UWorld* World, const FWorldCompositionTile& Tile)
    {
        const FIntPoint LevelPositionXY(Tile.Info.AbsolutePosition.X, Tile.Info.AbsolutePosition.Y);
        const FIntPoint WorldOriginXY(World->OriginLocation.X, World->OriginLocation.Y);
        const FIntPoint OffsetXY = LevelPositionXY - WorldOriginXY;
        return Tile.Info.Bounds.ShiftBy(FVector((double)OffsetXY.X, (double)OffsetXY.Y, 0.0));
    }

    // Enumerate one actor with the SAME instance rules as the probe. Component
    // transforms remain available while a classic Sublevel is temporarily
    // loaded but hidden.
    template <typename FSink>
    static int32 ForEachActorInstance(AActor* A, FSink&& Sink)
    {
        int32 Count = 0;
        if (NeuroMapIsInvalid(A) || A->IsTemplate() || A->IsEditorOnly() ||
            A->IsHiddenEd())
        {
            return Count;
        }
        const bool bFoliageOwner = A->IsA(AInstancedFoliageActor::StaticClass());

        TInlineComponentArray<UInstancedStaticMeshComponent*> ISMCs(A);
        for (UInstancedStaticMeshComponent* ISMC : ISMCs)
        {
            if (!ISMC || ISMC->IsEditorOnly() || !ISMC->GetStaticMesh())
            {
                continue;
            }
            const FString Short = ShortNameFromPath(ISMC->GetStaticMesh()->GetPathName());
            const int32 N = ISMC->GetInstanceCount();
            for (int32 i = 0; i < N; ++i)
            {
                FTransform T;
                if (ISMC->GetInstanceTransform(i, T, /*bWorldSpace*/ true))
                {
                    Sink(T.GetLocation(), Short, A->GetLevel());
                    Count++;
                }
            }
        }
        if (bFoliageOwner)
        {
            return Count;
        }

        const bool bIsBP = (A->GetClass()->ClassGeneratedBy != nullptr);
        if (bIsBP)
        {
            // Aggregate: one instance per blueprint actor (probe parity).
            TInlineComponentArray<UStaticMeshComponent*> SMCs(A);
            TInlineComponentArray<USkeletalMeshComponent*> SkelMCs(A);
            bool bHasMesh = false;
            for (UStaticMeshComponent* C : SMCs)
            {
                if (C && !C->IsA<UInstancedStaticMeshComponent>() &&
                    !C->IsEditorOnly() && C->GetStaticMesh())
                {
                    bHasMesh = true;
                }
            }
            for (USkeletalMeshComponent* C : SkelMCs)
            {
                if (C && !C->IsEditorOnly() && NeuroMapGetSkeletalMesh(C))
                {
                    bHasMesh = true;
                }
            }
            if (bHasMesh)
            {
                Sink(A->GetActorLocation(),
                     ClassShortNameFromPath(A->GetClass()->GetPathName()),
                     A->GetLevel());
                Count++;
            }
        }
        else
        {
            TInlineComponentArray<UStaticMeshComponent*> SMCs(A);
            for (UStaticMeshComponent* C : SMCs)
            {
                if (!C || C->IsA<UInstancedStaticMeshComponent>() ||
                    C->IsEditorOnly() || !C->GetStaticMesh())
                {
                    continue;
                }
                Sink(C->GetComponentLocation(),
                     ShortNameFromPath(C->GetStaticMesh()->GetPathName()),
                     A->GetLevel());
                Count++;
            }
            TInlineComponentArray<USkeletalMeshComponent*> SkelMCs(A);
            for (USkeletalMeshComponent* C : SkelMCs)
            {
                if (!C || C->IsEditorOnly() || !NeuroMapGetSkeletalMesh(C))
                {
                    continue;
                }
                Sink(C->GetComponentLocation(),
                     ShortNameFromPath(NeuroMapGetSkeletalMesh(C)->GetPathName()),
                     A->GetLevel());
                Count++;
            }
        }
        return Count;
    }

    // Enumerate all instances currently represented in the editor world.
    template <typename FSink>
    static int32 ForEachLoadedInstance(UWorld* World, FSink&& Sink)
    {
        int32 Count = 0;
        for (TActorIterator<AActor> It(World); It; ++It)
        {
            Count += ForEachActorInstance(*It, Sink);
        }
        return Count;
    }

    // Enumerate a loaded level directly rather than through TActorIterator.
    // Hidden classic Sublevels are therefore measurable without making them
    // visible or registering their components into the editor scene.
    template <typename FSink>
    static int32 ForEachLevelInstance(ULevel* Level, FSink&& Sink)
    {
        int32 Count = 0;
        if (!Level)
        {
            return Count;
        }
        for (AActor* A : Level->Actors)
        {
            Count += ForEachActorInstance(A, Sink);
        }
        return Count;
    }
}

// ----------------------------------------------------------------------- scan

TSharedRef<FJsonObject> FNeuroMapNav::Scan(const TSharedPtr<FJsonObject>& RequestJson)
{
    using namespace NeuroMapNavPrivate;

    const double T0 = FPlatformTime::Seconds();
    const FString ReqId = RequestIdOf(RequestJson);
    TSharedPtr<FJsonObject> Q = QueryOf(RequestJson);
    if (!Q.IsValid())
    {
        return FNeuroMapProbe::MakeError(ReqId, TEXT("scan: missing 'query' object"));
    }
    UWorld* World = GEditor ? GEditor->GetEditorWorldContext().World() : nullptr;
    if (!World)
    {
        return FNeuroMapProbe::MakeError(ReqId, TEXT("scan: no editor world available"));
    }

    double CellM = 100.0, TopK = 5.0, MaxTiles = 24.0;
    bool bLoadSublevels = false;
    Q->TryGetNumberField(TEXT("cell"), CellM);
    Q->TryGetNumberField(TEXT("top_k"), TopK);
    Q->TryGetNumberField(TEXT("max_tiles"), MaxTiles);
    Q->TryGetBoolField(TEXT("load_sublevels"), bLoadSublevels);
    CellM = FMath::Clamp(CellM, 20.0, 5000.0);
    const int32 NTop = FMath::Clamp((int32)TopK, 1, 20);
    const int32 NMaxTiles = FMath::Clamp((int32)MaxTiles, 0, 128);

    // Reference point for tile distances: the editor camera when present.
    FVector CamCm = FVector::ZeroVector;
    bool bHasCam = false;
    if (FLevelEditorViewportClient* Client = PerspectiveViewport())
    {
        CamCm = Client->GetViewLocation();
        bHasCam = true;
    }

    // ---- density grid over loaded instances --------------------------------
    struct FCell
    {
        int32 N = 0;
        TMap<FString, int32> ByShort;
    };
    TMap<FIntPoint, FCell> Cells;
    const double CellCm = CellM * CmPerM;

    const int32 Total = ForEachLoadedInstance(World,
        [&](const FVector& PosCm, const FString& Short, const ULevel*)
        {
            const FIntPoint Key(FMath::FloorToInt(PosCm.X / CellCm),
                                FMath::FloorToInt(PosCm.Y / CellCm));
            FCell& C = Cells.FindOrAdd(Key);
            C.N++;
            C.ByShort.FindOrAdd(Short)++;
        });

    TArray<TPair<FIntPoint, const FCell*>> Sorted;
    Sorted.Reserve(Cells.Num());
    for (const TPair<FIntPoint, FCell>& Pair : Cells)
    {
        Sorted.Emplace(Pair.Key, &Pair.Value);
    }
    Sorted.Sort([](const TPair<FIntPoint, const FCell*>& L, const TPair<FIntPoint, const FCell*>& R)
    {
        return L.Value->N > R.Value->N;
    });

    TArray<TSharedPtr<FJsonValue>> CellsArr;
    for (int32 i = 0; i < FMath::Min(NTop, Sorted.Num()); ++i)
    {
        const FIntPoint& K = Sorted[i].Key;
        const FCell& C = *Sorted[i].Value;

        TSharedRef<FJsonObject> Obj = MakeShared<FJsonObject>();
        TArray<TSharedPtr<FJsonValue>> BB;
        BB.Add(Num(R2(K.X * CellM)));
        BB.Add(Num(R2(K.Y * CellM)));
        BB.Add(Num(R2((K.X + 1) * CellM)));
        BB.Add(Num(R2((K.Y + 1) * CellM)));
        Obj->SetArrayField(TEXT("bbox"), BB);
        {
            TArray<TSharedPtr<FJsonValue>> Center;
            Center.Add(Num(R2((K.X + 0.5) * CellM)));
            Center.Add(Num(R2((K.Y + 0.5) * CellM)));
            Obj->SetArrayField(TEXT("center"), Center);
        }
        Obj->SetNumberField(TEXT("n"), C.N);

        TArray<TPair<FString, int32>> Tops;
        for (const TPair<FString, int32>& P : C.ByShort)
        {
            Tops.Emplace(P.Key, P.Value);
        }
        Tops.Sort([](const TPair<FString, int32>& L, const TPair<FString, int32>& R)
        {
            return L.Value > R.Value;
        });
        TSharedRef<FJsonObject> TopObj = MakeShared<FJsonObject>();
        for (int32 t = 0; t < FMath::Min(3, Tops.Num()); ++t)
        {
            TopObj->SetNumberField(Tops[t].Key, Tops[t].Value);
        }
        Obj->SetObjectField(TEXT("top"), TopObj);
        CellsArr.Add(MakeShared<FJsonValueObject>(Obj));
    }

    // ---- sublevel / tile inventory ------------------------------------------
    TArray<TSharedPtr<FJsonValue>> TilesArr;
    int32 TilesTotal = 0, TilesLoaded = 0;
    const bool bWorldComposition = (World->WorldComposition != nullptr);

    if (bWorldComposition)
    {
        UWorldComposition::FTilesList& Tiles = World->WorldComposition->GetTilesList();
        TilesTotal = Tiles.Num();

        struct FTileRow
        {
            FString Name;
            FString Package;
            FBox BoundsCm;
            bool bLoaded;
            bool bVisible;
            double StreamDistM;
            double DistM; // 2D camera->bounds distance
        };
        TArray<FTileRow> Rows;
        Rows.Reserve(Tiles.Num());

        for (int32 i = 0; i < Tiles.Num(); ++i)
        {
            const FWorldCompositionTile& Tile = Tiles[i];
            FTileRow Row;
            Row.Name = FPackageName::GetShortName(Tile.PackageName);
            Row.Package = Tile.PackageName.ToString();
            Row.BoundsCm = TileWorldBounds(World, Tile);
            ULevelStreaming* LS = World->WorldComposition->TilesStreaming.IsValidIndex(i)
                ? World->WorldComposition->TilesStreaming[i] : nullptr;
            // In the editor the WorldBrowser owns a separate transient
            // streaming object; check both for a loaded level.
            ULevelStreaming* EditorLS = LS
                ? World->GetLevelStreamingForPackageName(LS->GetWorldAssetPackageFName()) : nullptr;
            Row.bLoaded = (LS && LS->IsLevelLoaded()) || (EditorLS && EditorLS->IsLevelLoaded());
            Row.bVisible = (LS && LS->IsLevelVisible()) ||
                (EditorLS && EditorLS->IsLevelVisible());
            if (Row.bLoaded)
            {
                TilesLoaded++;
            }
            Row.StreamDistM = (double)Tile.Info.Layer.StreamingDistance / CmPerM;
            FVector Ref = bHasCam ? CamCm : FVector::ZeroVector;
            Ref.Z = 0.0;
            FBox Flat = Row.BoundsCm;
            Flat.Min.Z = -1.0;
            Flat.Max.Z = 1.0;
            Row.DistM = FMath::Sqrt(Flat.ComputeSquaredDistanceToPoint(Ref)) / CmPerM;
            Rows.Add(MoveTemp(Row));
        }

        Rows.Sort([](const FTileRow& L, const FTileRow& R) { return L.DistM < R.DistM; });

        for (int32 i = 0; i < FMath::Min(NMaxTiles, Rows.Num()); ++i)
        {
            const FTileRow& Row = Rows[i];
            TSharedRef<FJsonObject> Obj = MakeShared<FJsonObject>();
            Obj->SetStringField(TEXT("name"), Row.Name);
            Obj->SetStringField(TEXT("package"), Row.Package);
            TArray<TSharedPtr<FJsonValue>> BB;
            BB.Add(Num(R2(Row.BoundsCm.Min.X / CmPerM)));
            BB.Add(Num(R2(Row.BoundsCm.Min.Y / CmPerM)));
            BB.Add(Num(R2(Row.BoundsCm.Max.X / CmPerM)));
            BB.Add(Num(R2(Row.BoundsCm.Max.Y / CmPerM)));
            Obj->SetArrayField(TEXT("bbox"), BB);
            {
                const FVector CenterCm = Row.BoundsCm.GetCenter();
                const FVector SizeCm = Row.BoundsCm.GetSize();
                TArray<TSharedPtr<FJsonValue>> Center;
                Center.Add(Num(R2(CenterCm.X / CmPerM)));
                Center.Add(Num(R2(CenterCm.Y / CmPerM)));
                Obj->SetArrayField(TEXT("center"), Center);
                TArray<TSharedPtr<FJsonValue>> Size;
                Size.Add(Num(R2(SizeCm.X / CmPerM)));
                Size.Add(Num(R2(SizeCm.Y / CmPerM)));
                Obj->SetArrayField(TEXT("size"), Size);
            }
            Obj->SetBoolField(TEXT("loaded"), Row.bLoaded);
            Obj->SetBoolField(TEXT("visible"), Row.bVisible);
            Obj->SetNumberField(TEXT("dist"), R1(Row.DistM));
            Obj->SetNumberField(TEXT("streaming_dist"), R1(Row.StreamDistM));
            TilesArr.Add(MakeShared<FJsonValueObject>(Obj));
        }
    }
    else
    {
        // Classic streaming levels have no authored World Composition bounds.
        // When requested, load hidden levels just long enough to measure their
        // mesh content directly, then restore both actual and desired state.
        struct FClassicState
        {
            ULevelStreaming* Streaming = nullptr;
            FString Name;
            FString Package;
            bool bLoaded = false;
            bool bVisible = false;
            bool bShouldLoad = false;
            bool bShouldVisible = false;
            bool bShouldVisibleInEditor = false;
            bool bLoadedForBounds = false;
        };
        TArray<FClassicState> States;
        States.Reserve(World->GetStreamingLevels().Num());
        for (ULevelStreaming* LS : World->GetStreamingLevels())
        {
            if (!LS)
            {
                continue;
            }
            FClassicState& State = States.AddDefaulted_GetRef();
            State.Streaming = LS;
            State.Package = LS->GetWorldAssetPackageName();
            State.Name = FPackageName::GetShortName(State.Package);
            State.bLoaded = LS->IsLevelLoaded();
            State.bVisible = LS->IsLevelVisible();
            State.bShouldLoad = LS->ShouldBeLoaded();
            State.bShouldVisible = LS->GetShouldBeVisibleFlag();
            State.bShouldVisibleInEditor = LS->GetShouldBeVisibleInEditor();
            if (State.bLoaded)
            {
                TilesLoaded++;
            }
        }
        TilesTotal = States.Num();

        ON_SCOPE_EXIT
        {
            if (!bLoadSublevels)
            {
                return;
            }

            // First restore the actual loaded/visible state synchronously.
            // Desired flags are restored afterwards without another flush, so
            // even an originally transitioning level is returned exactly.
            for (const FClassicState& State : States)
            {
                if (!State.Streaming)
                {
                    continue;
                }
                State.Streaming->SetShouldBeVisible(
                    State.bLoaded && State.bVisible);
                State.Streaming->SetShouldBeVisibleInEditor(
                    State.bLoaded && State.bVisible);
                State.Streaming->SetShouldBeLoaded(State.bLoaded);
            }
            World->FlushLevelStreaming(EFlushLevelStreamingType::Full);

            for (const FClassicState& State : States)
            {
                if (!State.Streaming)
                {
                    continue;
                }
                if (ULevel* Loaded = State.Streaming->GetLoadedLevel())
                {
                    if (Loaded->bIsVisible != State.bVisible)
                    {
                        UEditorLevelUtils::SetLevelVisibility(
                            Loaded, State.bVisible, /*bForceLayersVisible*/ false,
                            ELevelVisibilityDirtyMode::DontModify);
                    }
                }
                State.Streaming->SetShouldBeLoaded(State.bShouldLoad);
                State.Streaming->SetShouldBeVisible(State.bShouldVisible);
                State.Streaming->SetShouldBeVisibleInEditor(
                    State.bShouldVisibleInEditor);
            }
        };

        if (bLoadSublevels)
        {
            bool bNeedsFlush = false;
            for (FClassicState& State : States)
            {
                if (!State.bLoaded && State.Streaming)
                {
                    // Keep the temporary level out of the scene: direct actor
                    // enumeration below does not require editor visibility.
                    State.Streaming->SetShouldBeVisible(false);
                    State.Streaming->SetShouldBeVisibleInEditor(false);
                    State.Streaming->SetShouldBeLoaded(true);
                    State.bLoadedForBounds = true;
                    bNeedsFlush = true;
                }
            }
            if (bNeedsFlush)
            {
                World->FlushLevelStreaming(EFlushLevelStreamingType::Full);
            }
        }

        for (const FClassicState& State : States)
        {
            if (TilesArr.Num() >= NMaxTiles)
            {
                break;
            }

            // A Sublevel's useful XY footprint is the distribution of its
            // actor/instance origins, not the union of rendered mesh bounds.
            // Sky spheres and other environment shells can be tens of
            // kilometres wide while their owning level's real content is
            // compact; including those bounds would make pose planning leave
            // the actual scene entirely.
            FBox ContentBounds(ForceInit);
            int32 Instances = 0;
            if (State.Streaming && State.Streaming->GetLoadedLevel())
            {
                Instances = ForEachLevelInstance(
                    State.Streaming->GetLoadedLevel(),
                    [&](const FVector& Position, const FString&, const ULevel*)
                    {
                        ContentBounds += Position;
                    });
            }

            TSharedRef<FJsonObject> Obj = MakeShared<FJsonObject>();
            Obj->SetStringField(TEXT("name"), State.Name);
            Obj->SetStringField(TEXT("package"), State.Package);
            Obj->SetBoolField(TEXT("loaded"), State.bLoaded);
            Obj->SetBoolField(TEXT("visible"), State.bVisible);
            Obj->SetBoolField(TEXT("bounds_loaded"),
                State.bLoadedForBounds && State.Streaming &&
                State.Streaming->IsLevelLoaded());
            Obj->SetNumberField(TEXT("instances"), Instances);
            Obj->SetBoolField(TEXT("bounds_available"), ContentBounds.IsValid != 0);
            if (ContentBounds.IsValid)
            {
                TArray<TSharedPtr<FJsonValue>> BB;
                BB.Add(Num(R2(ContentBounds.Min.X / CmPerM)));
                BB.Add(Num(R2(ContentBounds.Min.Y / CmPerM)));
                BB.Add(Num(R2(ContentBounds.Max.X / CmPerM)));
                BB.Add(Num(R2(ContentBounds.Max.Y / CmPerM)));
                Obj->SetArrayField(TEXT("bbox"), BB);

                const FVector CenterCm = ContentBounds.GetCenter();
                const FVector SizeCm = ContentBounds.GetSize();
                TArray<TSharedPtr<FJsonValue>> Center;
                Center.Add(Num(R2(CenterCm.X / CmPerM)));
                Center.Add(Num(R2(CenterCm.Y / CmPerM)));
                Obj->SetArrayField(TEXT("center"), Center);
                TArray<TSharedPtr<FJsonValue>> Size;
                Size.Add(Num(R2(SizeCm.X / CmPerM)));
                Size.Add(Num(R2(SizeCm.Y / CmPerM)));
                Obj->SetArrayField(TEXT("size"), Size);
            }
            TilesArr.Add(MakeShared<FJsonValueObject>(Obj));
        }
    }

    TSharedRef<FJsonObject> R = BaseResponse(RequestJson, TEXT("scan"));
    if (bHasCam)
    {
        TArray<TSharedPtr<FJsonValue>> Pos;
        Pos.Add(Num(R2(CamCm.X / CmPerM)));
        Pos.Add(Num(R2(CamCm.Y / CmPerM)));
        Pos.Add(Num(R2(CamCm.Z / CmPerM)));
        R->SetArrayField(TEXT("camera_pos"), Pos);
    }
    R->SetNumberField(TEXT("cell"), R2(CellM));
    const FString MapPackage = World->PersistentLevel
        ? World->PersistentLevel->GetOutermost()->GetName()
        : World->GetOutermost()->GetName();
    R->SetStringField(TEXT("map_name"), FPackageName::GetShortName(MapPackage));
    R->SetStringField(TEXT("map_package"), MapPackage);
    R->SetNumberField(TEXT("total_instances"), Total);
    R->SetNumberField(TEXT("occupied_cells"), Cells.Num());
    R->SetArrayField(TEXT("cells"), CellsArr);
    R->SetBoolField(TEXT("world_composition"), bWorldComposition);
    R->SetNumberField(TEXT("tiles_total"), TilesTotal);
    R->SetNumberField(TEXT("tiles_loaded"), TilesLoaded);
    R->SetBoolField(TEXT("tiles_complete"), TilesArr.Num() == TilesTotal);
    R->SetNumberField(TEXT("tiles_truncated"),
        FMath::Max(0, TilesTotal - TilesArr.Num()));
    R->SetArrayField(TEXT("tiles"), TilesArr);
    R->SetNumberField(TEXT("scan_ms"), R1((FPlatformTime::Seconds() - T0) * 1000.0));

    UE_LOG(LogNeuroMap, Log, TEXT("scan: %d instances, %d cells, tiles %d/%d loaded"),
        Total, Cells.Num(), TilesLoaded, TilesTotal);
    return R;
}

// --------------------------------------------------------------------- fly_to

TSharedRef<FJsonObject> FNeuroMapNav::FlyTo(const TSharedPtr<FJsonObject>& RequestJson)
{
    using namespace NeuroMapNavPrivate;

    const double T0 = FPlatformTime::Seconds();
    const FString ReqId = RequestIdOf(RequestJson);
    TSharedPtr<FJsonObject> Q = QueryOf(RequestJson);
    if (!Q.IsValid())
    {
        return FNeuroMapProbe::MakeError(ReqId, TEXT("fly_to: missing 'query' object"));
    }
    UWorld* World = GEditor ? GEditor->GetEditorWorldContext().World() : nullptr;
    if (!World)
    {
        return FNeuroMapProbe::MakeError(ReqId, TEXT("fly_to: no editor world available"));
    }

    const TArray<TSharedPtr<FJsonValue>>* CoordArr = nullptr;
    if (!Q->TryGetArrayField(TEXT("coord"), CoordArr) || CoordArr->Num() < 3)
    {
        return FNeuroMapProbe::MakeError(ReqId, TEXT("fly_to: need coord=[x,y,z] (meters)"));
    }
    const FVector TargetCm(
        (*CoordArr)[0]->AsNumber() * CmPerM,
        (*CoordArr)[1]->AsNumber() * CmPerM,
        (*CoordArr)[2]->AsNumber() * CmPerM);

    FLevelEditorViewportClient* Client = PerspectiveViewport();
    if (!Client)
    {
        return FNeuroMapProbe::MakeError(ReqId, TEXT("fly_to: no perspective level viewport"));
    }

    Client->SetViewLocation(TargetCm);
    double NumField = 0.0;
    FRotator Rot = Client->GetViewRotation();
    if (Q->TryGetNumberField(TEXT("yaw"), NumField))     // raw UE yaw (wire convention)
    {
        Rot.Yaw = FRotator::ClampAxis(NumField);
    }
    if (Q->TryGetNumberField(TEXT("pitch"), NumField))
    {
        Rot.Pitch = FMath::Clamp(NumField, -89.0, 89.0);
    }
    Client->SetViewRotation(Rot);
    Client->Invalidate();

    // ---- optional: stream World Composition tiles around the target --------
    double LoadRadiusM = 500.0, MaxTiles = 8.0, BudgetS = 15.0;
    Q->TryGetNumberField(TEXT("load_radius"), LoadRadiusM);
    Q->TryGetNumberField(TEXT("max_tiles"), MaxTiles);
    Q->TryGetNumberField(TEXT("budget_s"), BudgetS);
    const int32 NMaxTiles = FMath::Clamp((int32)MaxTiles, 0, 64);
    BudgetS = FMath::Clamp(BudgetS, 1.0, 60.0);

    int32 TilesInRadius = 0, TilesAlready = 0, TilesLoadedNow = 0, TilesSkipped = 0;
    TArray<TSharedPtr<FJsonValue>> LoadedNames;
    const bool bWorldComposition = (World->WorldComposition != nullptr);

    // tile_names: load specific sublevels by short name (exact or prefix match
    // on GetShortName(PackageName), e.g. "Heightmap_x1_y3_7_7") instead of by
    // coordinate radius. Lets a caller that already knows the target's in_level
    // (from actor_meta) hit the right tile in a 5000-tile world rather than
    // blind radius sweeping (statue-search loop: 16 random tiles never hit it).
    // OPTIONAL request field added to the fly_to op - absent = radius mode, so
    // v1 callers are unchanged (field expansion, not a breaking bump).
    TArray<FString> WantedTileNames;
    const TArray<TSharedPtr<FJsonValue>>* TileNamesArr = nullptr;
    const bool bHasTileNames = Q->TryGetArrayField(TEXT("tile_names"), TileNamesArr);
    if (bHasTileNames && TileNamesArr)
    {
        for (const TSharedPtr<FJsonValue>& V : *TileNamesArr)
        {
            if (V.IsValid() && !V->AsString().IsEmpty())
            {
                WantedTileNames.Add(V->AsString());
            }
        }
    }

    const bool bStreamingRequested = (LoadRadiusM > 0.0 || bHasTileNames);
    const bool bStreamingAllowed = FNeuroMapProbe::GetAllowStreaming();
    if (bStreamingAllowed && bWorldComposition && NMaxTiles > 0 && bStreamingRequested)
    {
        // Stream-in runs LoadPackage + FlushLevelStreaming synchronously on the
        // game thread. If a tile's static mesh misses the DDC, its PostLoad pops
        // a SlowTask dialog (FStaticMeshStatusMessageContext), and that dialog
        // pumps Slate (FFeedbackContextEditor::StartSlowTask -> TickSlate). A
        // pending mouse event can then route to a UButton delegate and call
        // ProcessEvent while we are still mid-PostLoad (IsRoutingPostLoad),
        // which trips the fatal checkf in UObject::ProcessEvent ("Cannot call
        // UnrealScript while PostLoading objects"). Suppressing SlowTask dialogs
        // for this whole automated window (GIsSilent) closes the reentrancy:
        // MakeDialog() early-outs on !GIsSilent, so no dialog, no Slate pump.
        // Restored automatically when the scope unwinds.
        TGuardValue<bool> ScopedSilent(GIsSilent, true);

        UWorldComposition::FTilesList& Tiles = World->WorldComposition->GetTilesList();

        struct FCandidate
        {
            FName PackageName;
            double DistM;
        };
        TArray<FCandidate> Candidates;

        FVector Ref = TargetCm;
        Ref.Z = 0.0;
        for (int32 i = 0; i < Tiles.Num(); ++i)
        {
            const FWorldCompositionTile& Tile = Tiles[i];

            // candidate selection: by name (exact / prefix on the short package
            // name) when tile_names was given, else by coordinate radius. In
            // name mode a tile's distance is still computed (for the sort and
            // the report), it just no longer gates selection.
            double DistM = 0.0;
            if (bHasTileNames)
            {
                const FString ShortName = FPackageName::GetShortName(Tile.PackageName);
                bool bNameMatch = false;
                for (const FString& Want : WantedTileNames)
                {
                    if (ShortName.Equals(Want) || ShortName.StartsWith(Want))
                    {
                        bNameMatch = true;
                        break;
                    }
                }
                if (!bNameMatch)
                {
                    continue;
                }
                FBox Flat = TileWorldBounds(World, Tile);
                Flat.Min.Z = -1.0;
                Flat.Max.Z = 1.0;
                DistM = FMath::Sqrt(Flat.ComputeSquaredDistanceToPoint(Ref)) / CmPerM;
            }
            else
            {
                FBox Flat = TileWorldBounds(World, Tile);
                Flat.Min.Z = -1.0;
                Flat.Max.Z = 1.0;
                DistM = FMath::Sqrt(Flat.ComputeSquaredDistanceToPoint(Ref)) / CmPerM;
                if (DistM > LoadRadiusM)
                {
                    continue;
                }
            }
            TilesInRadius++;

            ULevelStreaming* EditorLS = World->GetLevelStreamingForPackageName(Tile.PackageName);
            ULevelStreaming* CompLS = World->WorldComposition->TilesStreaming.IsValidIndex(i)
                ? World->WorldComposition->TilesStreaming[i] : nullptr;
            if ((EditorLS && EditorLS->IsLevelLoaded()) || (CompLS && CompLS->IsLevelLoaded()))
            {
                TilesAlready++;
                continue;
            }
            Candidates.Add({ Tile.PackageName, DistM });
        }
        Candidates.Sort([](const FCandidate& L, const FCandidate& R) { return L.DistM < R.DistM; });

        TArray<ULevelStreaming*> Pending;
        for (const FCandidate& Cand : Candidates)
        {
            if (Pending.Num() >= NMaxTiles || (FPlatformTime::Seconds() - T0) > BudgetS)
            {
                TilesSkipped++;
                continue;
            }

            // WorldBrowser recipe (FWorldTileModel::LoadLevel): find/create the
            // transient editor streaming object, preload the package with the
            // owning-world guards, then let level streaming pick it up.
            ULevelStreaming* LS = nullptr;
            for (ULevelStreaming* Existing : World->GetStreamingLevels())
            {
                if (Existing && Existing->HasAnyFlags(RF_Transient) &&
                    Existing->GetWorldAssetPackageFName() == Cand.PackageName)
                {
                    LS = Existing;
                    break;
                }
            }
            if (!LS)
            {
                ULevelStreamingDynamic* NewLS = NewObject<ULevelStreamingDynamic>(World, NAME_None, RF_Transient);
                NewLS->SetWorldAssetByPackageName(Cand.PackageName);
                NewLS->LevelTransform = FTransform::Identity;
                NewLS->PackageNameToLoad = Cand.PackageName;
                World->AddStreamingLevel(NewLS);
                LS = NewLS;
            }
            if (LS->GetLoadedLevel() == nullptr)
            {
                ULevel::StreamedLevelsOwningWorld.Add(Cand.PackageName, World);
                UWorld::WorldTypePreLoadMap.FindOrAdd(Cand.PackageName) = World->WorldType;
                LoadPackage(nullptr, *Cand.PackageName.ToString(), LOAD_None);
                ULevel::StreamedLevelsOwningWorld.Remove(Cand.PackageName);
                UWorld::WorldTypePreLoadMap.Remove(Cand.PackageName);
            }
            LS->SetShouldBeLoaded(true);
            LS->SetShouldBeVisible(false);           // editor worlds use the editor flag
            LS->SetShouldBeVisibleInEditor(false);   // flipped after load, Levels-window style
            Pending.Add(LS);
        }

        if (Pending.Num() > 0)
        {
            World->FlushLevelStreaming();
            for (ULevelStreaming* LS : Pending)
            {
                ULevel* Loaded = LS->GetLoadedLevel();
                if (Loaded)
                {
                    // DontModify: loading a tile must not dirty it or spam undo.
                    UEditorLevelUtils::SetLevelVisibility(
                        Loaded, /*bShouldBeVisible*/ true, /*bForceLayersVisible*/ true,
                        ELevelVisibilityDirtyMode::DontModify);
                    TilesLoadedNow++;
                    LoadedNames.Add(MakeShared<FJsonValueString>(
                        FPackageName::GetShortName(LS->GetWorldAssetPackageFName())));
                }
            }
            Client->Invalidate();
        }
    }

    TSharedRef<FJsonObject> R = BaseResponse(RequestJson, TEXT("fly_to"));
    {
        TSharedRef<FJsonObject> Cam = MakeShared<FJsonObject>();
        TArray<TSharedPtr<FJsonValue>> Pos;
        Pos.Add(Num(R2(TargetCm.X / CmPerM)));
        Pos.Add(Num(R2(TargetCm.Y / CmPerM)));
        Pos.Add(Num(R2(TargetCm.Z / CmPerM)));
        Cam->SetArrayField(TEXT("pos"), Pos);
        Cam->SetNumberField(TEXT("yaw"), R1(FRotator::ClampAxis(Rot.Yaw)));
        Cam->SetNumberField(TEXT("pitch"), R1(Rot.Pitch));
        R->SetObjectField(TEXT("camera"), Cam);
    }
    R->SetBoolField(TEXT("world_composition"), bWorldComposition);
    R->SetNumberField(TEXT("tiles_in_radius"), TilesInRadius);
    R->SetNumberField(TEXT("tiles_already_loaded"), TilesAlready);
    R->SetNumberField(TEXT("tiles_loaded_now"), TilesLoadedNow);
    R->SetNumberField(TEXT("tiles_skipped"), TilesSkipped);
    R->SetArrayField(TEXT("loaded"), LoadedNames);
    if (!bStreamingAllowed && bStreamingRequested)
    {
        // fly_to navigation itself is always allowed, so the camera moved - but
        // the user has disabled tile streaming. Say so explicitly so the model
        // does not assume the target tile is now loaded into memory.
        R->SetStringField(TEXT("streaming"), TEXT("refused: user disabled tile streaming (NeuroMap.AllowStreaming=0). ")
            TEXT("用户不允许加载新地图区块，只能查已加载的瓦片；如需加载请在 NeuroMap Debug 面板勾选。"));
    }
    R->SetNumberField(TEXT("fly_ms"), R1((FPlatformTime::Seconds() - T0) * 1000.0));

    UE_LOG(LogNeuroMap, Log, TEXT("fly_to: [%.1f, %.1f, %.1f]m tiles now=%d already=%d skipped=%d"),
        TargetCm.X / CmPerM, TargetCm.Y / CmPerM, TargetCm.Z / CmPerM,
        TilesLoadedNow, TilesAlready, TilesSkipped);
    return R;
}

// --------------------------------------------------------------- unload_tiles
//
// The inverse of fly_to's streaming half. fly_to only ever ADDS tiles, so an
// automated sweep that shoots 100 blocks ends up holding 100 neighbourhoods
// (~900 tiles) at once and the editor dies long before the queue drains. The
// Vector Atlas collector releases each batch here, which is the editor's
// equivalent of the offline commandlet exiting between batches.
//
// Safety, in order - the user's own work must be untouchable:
//   1. candidates are ONLY the transient streaming levels the wire itself
//      created (fly_to's RF_Transient loaders). A Sublevel the user added in
//      the Levels window is reported as skipped_foreign and left alone, no
//      matter what the request asked for.
//   2. a dirty package (unsaved edits) is skipped - unloading would discard it.
//   3. the editor's current level is skipped (UE forbids unloading it).
//   4. hide the way the load path shows: DontModify, so unloading never
//      dirties a tile.
//   5. GC last. Without it the packages stay resident and nothing is freed -
//      the flush alone only detaches them from the world.
TSharedRef<FJsonObject> FNeuroMapNav::UnloadTiles(const TSharedPtr<FJsonObject>& RequestJson)
{
    using namespace NeuroMapNavPrivate;

    const double T0 = FPlatformTime::Seconds();
    const FString ReqId = RequestIdOf(RequestJson);
    TSharedPtr<FJsonObject> Q = QueryOf(RequestJson);
    if (!Q.IsValid())
    {
        return FNeuroMapProbe::MakeError(ReqId, TEXT("unload_tiles: missing 'query' object"));
    }
    UWorld* World = GEditor ? GEditor->GetEditorWorldContext().World() : nullptr;
    if (!World)
    {
        return FNeuroMapProbe::MakeError(ReqId, TEXT("unload_tiles: no editor world available"));
    }
    const TArray<TSharedPtr<FJsonValue>>* NamesArr = nullptr;
    if (!Q->TryGetArrayField(TEXT("tile_names"), NamesArr) || !NamesArr)
    {
        return FNeuroMapProbe::MakeError(ReqId,
            TEXT("unload_tiles: need tile_names=[...] (short sublevel names)"));
    }
    TSet<FString> Wanted;
    for (const TSharedPtr<FJsonValue>& V : *NamesArr)
    {
        FString S;
        if (V.IsValid() && V->TryGetString(S) && !S.IsEmpty())
        {
            Wanted.Add(S);
        }
    }
    bool bCollectGarbage = true;
    Q->TryGetBoolField(TEXT("gc"), bCollectGarbage);

    const double MemBeforeMb =
        (double)FPlatformMemory::GetStats().UsedPhysical / (1024.0 * 1024.0);
    ULevel* CurrentLevel = World->GetCurrentLevel();
    TArray<TSharedPtr<FJsonValue>> UnloadedNames, SkippedDirty, SkippedForeign,
                                   SkippedCurrentLevel;
    TArray<ULevelStreaming*> Doomed;

    for (ULevelStreaming* LS : World->GetStreamingLevels())
    {
        if (!LS)
        {
            continue;
        }
        const FString Short = FPackageName::GetShortName(LS->GetWorldAssetPackageName());
        if (!Wanted.Contains(Short))
        {
            continue;
        }
        if (!LS->HasAnyFlags(RF_Transient))
        {
            SkippedForeign.Add(MakeShared<FJsonValueString>(Short));
            continue;
        }
        ULevel* Loaded = LS->GetLoadedLevel();
        if (Loaded)
        {
            UPackage* Pkg = Loaded->GetOutermost();
            // 这两条以前合并报成 skipped_dirty，害得调用方无法分辨也无法处置：
            // 「当前关卡」不脏，只是 UE 禁止卸载它，换一个当前关卡就能卸；
            // 「包脏了」才是内容问题。R12-09 实测本工程的脏几乎全来自引擎自己
            // （ALandscapeProxy::FixupSharedData 比对父 Landscape 的共享 LOD
            // 属性不符即写回并 MarkPackageDirty，全程无日志），不是用户的编辑。
            if (Loaded == CurrentLevel)
            {
                SkippedCurrentLevel.Add(MakeShared<FJsonValueString>(Short));
                continue;
            }
            if (Pkg && Pkg->IsDirty())
            {
                SkippedDirty.Add(MakeShared<FJsonValueString>(Short));
                continue;
            }
            UEditorLevelUtils::SetLevelVisibility(
                Loaded, /*bShouldBeVisible*/ false, /*bForceLayersVisible*/ false,
                ELevelVisibilityDirtyMode::DontModify);
        }
        LS->SetShouldBeVisible(false);
        LS->SetShouldBeVisibleInEditor(false);
        LS->SetShouldBeLoaded(false);
        Doomed.Add(LS);
        UnloadedNames.Add(MakeShared<FJsonValueString>(Short));
    }

    if (Doomed.Num() > 0)
    {
        // Same silent-slow-task guard the load path uses: flushing can pump
        // Slate through a PostLoad dialog and re-enter UObject::ProcessEvent.
        TGuardValue<bool> ScopedSilent(GIsSilent, true);
        World->FlushLevelStreaming(EFlushLevelStreamingType::Full);
        for (ULevelStreaming* LS : Doomed)
        {
            World->RemoveStreamingLevel(LS);
        }
        if (bCollectGarbage)
        {
            CollectGarbage(GARBAGE_COLLECTION_KEEPFLAGS, /*bPerformFullPurge*/ true);
        }
        if (FLevelEditorViewportClient* Client = PerspectiveViewport())
        {
            Client->Invalidate();
        }
    }

    const double MemAfterMb =
        (double)FPlatformMemory::GetStats().UsedPhysical / (1024.0 * 1024.0);
    TSharedRef<FJsonObject> R = BaseResponse(RequestJson, TEXT("unload_tiles"));
    R->SetNumberField(TEXT("requested"), Wanted.Num());
    R->SetArrayField(TEXT("unloaded"), UnloadedNames);
    R->SetArrayField(TEXT("skipped_dirty"), SkippedDirty);
    R->SetArrayField(TEXT("skipped_current_level"), SkippedCurrentLevel);
    R->SetArrayField(TEXT("skipped_foreign"), SkippedForeign);
    R->SetBoolField(TEXT("gc"), bCollectGarbage && Doomed.Num() > 0);
    R->SetNumberField(TEXT("freed_mb"), R1(FMath::Max(0.0, MemBeforeMb - MemAfterMb)));
    R->SetNumberField(TEXT("unload_ms"), R1((FPlatformTime::Seconds() - T0) * 1000.0));

    UE_LOG(LogNeuroMap, Log,
        TEXT("unload_tiles: %d/%d released (%d dirty, %d current-level, %d foreign), freed %.0f MB"),
        UnloadedNames.Num(), Wanted.Num(), SkippedDirty.Num(),
        SkippedCurrentLevel.Num(), SkippedForeign.Num(),
        FMath::Max(0.0, MemBeforeMb - MemAfterMb));
    return R;
}

// ---------------------------------------------------------------- postprocess
//
// Toggle every LOADED post-process carrier in the editor world. The Vector
// Atlas collector calls enable=false AFTER preloading each block's 3x3
// neighbourhood (so it catches carriers that streamed in WITH the new tiles)
// and enable=true once at sweep end. Why: artist-placed volumes carry per-tile
// colour grading / LUT that makes an encoded frame's STYLE jump between
// neighbouring sublevels, poisoning cross-block cosine. Disabling them gives
// every shot the same base look; per-view auto-exposure still meters normally
// (this is NOT canonical's global exposure lock, which the user rejected).
//
// The sweep itself lives in NeuroMapCaptureCore so the offline commandlet runs
// the IDENTICAL rule (see NeuroMapCapture::DisableCapturePostProcess); this op
// only owns the editor-session registry that makes the change reversible.
// Carriers include UPostProcessComponent, not just APostProcessVolume - both
// blend through the same renderer path, and an "Infinite Extent (Unbound)" one
// of either kind grades the whole world from wherever it happens to be loaded.

TSharedRef<FJsonObject> FNeuroMapNav::PostProcess(const TSharedPtr<FJsonObject>& RequestJson)
{
    using namespace NeuroMapNavPrivate;

    // Registry of the carriers we disabled + their prior bEnabled, so a later
    // enable=true restores exactly what we changed and nothing else. A
    // function-local static persists for the whole editor session and survives
    // the collector's repeated per-block disable calls (which de-dup here).
    static TMap<TWeakObjectPtr<UObject>, bool> Saved;

    const FString ReqId = RequestIdOf(RequestJson);
    TSharedPtr<FJsonObject> Q = QueryOf(RequestJson);
    if (!Q.IsValid())
    {
        return FNeuroMapProbe::MakeError(ReqId, TEXT("postprocess: missing 'query' object"));
    }
    UWorld* World = GEditor ? GEditor->GetEditorWorldContext().World() : nullptr;
    if (!World)
    {
        return FNeuroMapProbe::MakeError(ReqId, TEXT("postprocess: no editor world available"));
    }

    bool bEnable = false;
    Q->TryGetBoolField(TEXT("enable"), bEnable);

    // Also hide the sky atmosphere / height fog / extra sun+skylight that a
    // STREAMED sublevel dragged in, leaving the persistent map's lighting as
    // the only environment - the offline commandlet applies the identical rule
    // (disable_streamed_environment). Same op because it is the same moment in
    // the sweep (right after a block's neighbourhood is preloaded) and the same
    // registry restores both; a separate op would be a second thing to forget.
    bool bEnvironment = true;
    Q->TryGetBoolField(TEXT("environment"), bEnvironment);

    int32 Total = 0, Changed = 0, Unbound = 0, EnvHidden = 0;
    TArray<FString> UnboundNames;
    if (bEnable)
    {
        Changed = NeuroMapCapture::RestoreCaptureOverrides(Saved);
        for (TActorIterator<APostProcessVolume> It(World); It; ++It) { Total++; }
    }
    else
    {
        // Shared sweep: disables every currently-enabled carrier and records its
        // prior state ONCE (de-dup across per-block calls). Direct field
        // assignment does NOT dirty the package (no Modify / PostEditChange),
        // matching the DontModify tile-load contract - loading + prepping a tile
        // must not mark it dirty.
        const NeuroMapCapture::FPostProcessSweep Sweep =
            NeuroMapCapture::DisableCapturePostProcess(World, &Saved);
        Total = Sweep.Volumes + Sweep.Components;
        Changed = Sweep.Disabled;
        Unbound = Sweep.Unbound;
        UnboundNames = Sweep.UnboundNames;
        if (bEnvironment)
        {
            const NeuroMapCapture::FEnvironmentSweep Env =
                NeuroMapCapture::DisableCaptureWorldEnvironment(World, &Saved);
            EnvHidden = Env.Hidden;
            Changed += Env.Hidden;
        }
    }

    // bEnabled is read by the renderer next draw; nudge the viewport.
    if (FLevelEditorViewportClient* Client = PerspectiveViewport())
    {
        Client->Invalidate();
    }

    TSharedRef<FJsonObject> R = BaseResponse(RequestJson, TEXT("postprocess"));
    R->SetBoolField(TEXT("enable"), bEnable);
    R->SetNumberField(TEXT("total"), Total);
    R->SetNumberField(bEnable ? TEXT("restored") : TEXT("disabled"), Changed);
    R->SetNumberField(TEXT("tracked"), Saved.Num());
    // Unbound carriers are worth naming back to the caller: they grade every
    // shot in the sweep from wherever they sit, so a black frame points here.
    R->SetNumberField(TEXT("unbound"), Unbound);
    if (UnboundNames.Num())
    {
        TArray<TSharedPtr<FJsonValue>> Names;
        for (const FString& N : UnboundNames)
        {
            Names.Add(MakeShared<FJsonValueString>(N));
        }
        R->SetArrayField(TEXT("unbound_names"), Names);
    }
    R->SetNumberField(TEXT("environment_hidden"), EnvHidden);
    UE_LOG(LogNeuroMap, Log,
        TEXT("postprocess: enable=%d changed=%d total=%d tracked=%d unbound=%d env_hidden=%d"),
        bEnable ? 1 : 0, Changed, Total, Saved.Num(), Unbound, EnvHidden);
    return R;
}

// --------------------------------------------------------------- viewport_size
//
// Pin the active perspective viewport's RENDER resolution to an exact size,
// independent of how big the Slate widget happens to be on screen. This is
// FSceneViewport::SetFixedViewportSize: the render target is reallocated at the
// requested size and the widget merely scales the presented image, so a docked
// layout that squeezes the viewport to a 841x206 strip no longer produces strip
// shots. Eye adaptation lives in the viewport's view state and keeps converging
// at the pinned size - this stays the "converged exposure" viewport path, NOT
// the cold offscreen renderer. restore=true releases the pin (size follows the
// widget again). The Vector Atlas collector pins once per sweep and restores at
// sweep end; an orphaned pin (collector killed hard) clears on editor restart
// or via a manual {op:"viewport_size", restore:true}.

TSharedRef<FJsonObject> FNeuroMapNav::ViewportSize(const TSharedPtr<FJsonObject>& RequestJson)
{
    using namespace NeuroMapNavPrivate;

    const FString ReqId = RequestIdOf(RequestJson);
    TSharedPtr<FJsonObject> Q = QueryOf(RequestJson);
    if (!Q.IsValid())
    {
        return FNeuroMapProbe::MakeError(ReqId, TEXT("viewport_size: missing 'query' object"));
    }
    FLevelEditorViewportClient* Client = PerspectiveViewport();
    if (!Client || !Client->Viewport)
    {
        return FNeuroMapProbe::MakeError(ReqId, TEXT("viewport_size: no perspective level viewport"));
    }
    // Level editor viewports are Slate scene viewports by construction
    // (SLevelViewport owns an FSceneViewport, which is what FViewportClient's
    // Viewport points at); FViewport has no RTTI, so the cast is how engine
    // code itself reaches the Slate-side API.
    FSceneViewport* SceneVP = static_cast<FSceneViewport*>(Client->Viewport);

    bool bRestore = false;
    Q->TryGetBoolField(TEXT("restore"), bRestore);
    double WNum = 0.0, HNum = 0.0;
    Q->TryGetNumberField(TEXT("width"), WNum);
    Q->TryGetNumberField(TEXT("height"), HNum);
    const int32 W = (int32)WNum;
    const int32 H = (int32)HNum;
    if (!bRestore && (W < 16 || H < 16 || W > 8192 || H > 8192))
    {
        return FNeuroMapProbe::MakeError(ReqId,
            TEXT("viewport_size: need width/height in [16, 8192], or restore=true"));
    }

    if (bRestore)
    {
        // Release EVERY perspective level viewport, not just the current one:
        // a mid-sweep current-viewport switch (plus the capture op's per-shot
        // re-pin) can leave a pin on a pane that is no longer current - a
        // current-only restore would orphan it until editor restart.
        if (GEditor)
        {
            for (FLevelEditorViewportClient* C : GEditor->GetLevelViewportClients())
            {
                if (C && C->IsPerspective() && C->Viewport)
                {
                    static_cast<FSceneViewport*>(C->Viewport)->SetFixedViewportSize(0, 0);
                }
            }
        }
        else
        {
            SceneVP->SetFixedViewportSize(0, 0);
        }
    }
    else
    {
        SceneVP->SetFixedViewportSize((uint32)W, (uint32)H);
    }
    Client->Invalidate();

    TSharedRef<FJsonObject> R = BaseResponse(RequestJson, TEXT("viewport_size"));
    R->SetBoolField(TEXT("fixed"), !bRestore);
    if (!bRestore)
    {
        R->SetNumberField(TEXT("width"), W);
        R->SetNumberField(TEXT("height"), H);
    }
    const FIntPoint Now = Client->Viewport->GetSizeXY();
    TArray<TSharedPtr<FJsonValue>> NowArr;
    NowArr.Add(Num(Now.X));
    NowArr.Add(Num(Now.Y));
    R->SetArrayField(TEXT("actual"), NowArr);
    UE_LOG(LogNeuroMap, Log, TEXT("viewport_size: %s %dx%d (actual %dx%d)"),
        bRestore ? TEXT("restore") : TEXT("pin"), W, H, Now.X, Now.Y);
    return R;
}
