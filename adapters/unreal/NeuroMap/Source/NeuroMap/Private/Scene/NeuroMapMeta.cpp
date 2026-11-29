// FNeuroMapMeta implementation. See NeuroMapMeta.h for the op contracts and
// docs/probe_contract.md for the wire schema.
//
// find       - class/name wildcard search over LOADED instances, distance
//              sorted. Instance enumeration mirrors FNeuroMapNav::Scan (same
//              foliage/ISM per-instance vs blueprint-aggregate rules) so a
//              find count agrees with scan_density / describe_region.
// actor_meta - per-mesh-ASSET aggregation (a blueprint's meshes are attributed
//              to their mesh assets, not the BP class): LOD count + bound +
//              material names + a best-effort dominant colour, plus the owning
//              sublevel(s) and any biome/season actor Tags.
//
// Colour is the one inferred value here: we pick the first material vector
// parameter whose name reads like a colour and report its RGB - honest as
// ESTIMATED, never presented as measured (a material may not expose colour as
// a parameter at all, in which case none is reported).

#include "Scene/NeuroMapMeta.h"
#include "NeuroMapCoreCompat.h"
#include "NeuroMap.h"
#include "Scene/NeuroMapProbe.h"

#include "Editor.h"
#include "EngineUtils.h"
#include "Engine/Level.h"
#include "Engine/StaticMesh.h"
#include "Engine/SkeletalMesh.h"
#include "Engine/World.h"
#include "Engine/WorldComposition.h"
#include "GameFramework/Actor.h"
#include "Components/MeshComponent.h"
#include "Components/StaticMeshComponent.h"
#include "Components/InstancedStaticMeshComponent.h"
#include "Components/SkeletalMeshComponent.h"
#include "InstancedFoliageActor.h"
#include "Materials/MaterialInterface.h"
#include "LevelEditorViewport.h"
#include "Misc/PackageName.h"
#include "HAL/PlatformTime.h"
#include "UObject/Package.h"
#include "Dom/JsonValue.h"

namespace NeuroMapMetaPrivate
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

    // A bare token matches as a case-insensitive substring; a token already
    // carrying wildcard metachars is used verbatim (both sides lowercased).
    static FString WildcardOf(const FString& Raw)
    {
        FString Low = Raw.ToLower();
        const bool bHasMeta = Low.Contains(TEXT("*")) || Low.Contains(TEXT("?"));
        return bHasMeta ? Low : FString::Printf(TEXT("*%s*"), *Low);
    }

    // Short name of the sublevel an actor lives in (persistent level = map name).
    static FString LevelShortName(const AActor* A)
    {
        if (!A) { return TEXT("?"); }
        const ULevel* Level = A->GetLevel();
        if (!Level || !Level->GetOutermost()) { return TEXT("?"); }
        return FPackageName::GetShortName(Level->GetOutermost()->GetName());
    }

    // Best-effort dominant colour: the first material vector parameter whose
    // name reads like a colour/tint/albedo. Heuristic (textures / node math are
    // not evaluated) - the caller reports it ESTIMATED. Returns false if the
    // material exposes no such parameter.
    static bool GuessMaterialColor(UMaterialInterface* Mat, FLinearColor& OutColor, FString& OutParam)
    {
        if (!Mat)
        {
            return false;
        }
        TArray<FMaterialParameterInfo> Infos;
        TArray<FGuid> Ids;
        Mat->GetAllVectorParameterInfo(Infos, Ids);
        // Most-specific keys first so "BaseColor" beats a stray "TintMask".
        static const TCHAR* Keys[] = {
            TEXT("basecolor"), TEXT("base_color"), TEXT("albedo"), TEXT("diffuse"),
            TEXT("color"), TEXT("colour"), TEXT("tint")
        };
        for (const TCHAR* Key : Keys)
        {
            for (const FMaterialParameterInfo& Info : Infos)
            {
                if (Info.Name.ToString().ToLower().Contains(Key))
                {
                    FLinearColor C;
                    if (Mat->GetVectorParameterValue(Info, C))  // FMaterialParameterInfo -> hashed
                    {
                        OutColor = C;
                        OutParam = Info.Name.ToString();
                        return true;
                    }
                }
            }
        }
        return false;
    }
}

// ----------------------------------------------------------------------- find

TSharedRef<FJsonObject> FNeuroMapMeta::Find(const TSharedPtr<FJsonObject>& RequestJson)
{
    using namespace NeuroMapMetaPrivate;

    const double T0 = FPlatformTime::Seconds();
    const FString ReqId = RequestIdOf(RequestJson);
    TSharedPtr<FJsonObject> Q = QueryOf(RequestJson);
    if (!Q.IsValid())
    {
        return FNeuroMapProbe::MakeError(ReqId, TEXT("find: missing 'query' object"));
    }
    FString ClassPat;
    if (!Q->TryGetStringField(TEXT("class"), ClassPat) || ClassPat.IsEmpty())
    {
        return FNeuroMapProbe::MakeError(ReqId, TEXT("find: need 'class' (asset/class name or wildcard)"));
    }
    UWorld* World = GEditor ? GEditor->GetEditorWorldContext().World() : nullptr;
    if (!World)
    {
        return FNeuroMapProbe::MakeError(ReqId, TEXT("find: no editor world available"));
    }

    const FString Pat = WildcardOf(ClassPat);

    double RadiusM = 0.0, LimitF = 60.0;
    Q->TryGetNumberField(TEXT("radius"), RadiusM);
    Q->TryGetNumberField(TEXT("limit"), LimitF);
    const bool bBounded = RadiusM > 0.0;
    const double RadiusCm = RadiusM * CmPerM;
    // 5000 (was 500): find_anomalies' scene sweep wants EVERY loaded instance,
    // and 500 turned "whole scene" into "nearest sixth" on the demo map. A
    // full 5000-hit response is ~600 KB of local-disk JSON - cheap next to a
    // partial answer. Callers keep small answers by passing a small limit.
    const int32 Limit = FMath::Clamp((int32)LimitF, 1, 5000);

    // Anchor precedence: explicit anchor -> editor camera -> world origin.
    FVector AnchorCm = FVector::ZeroVector;
    bool bUsedCamera = false;
    const TArray<TSharedPtr<FJsonValue>>* AnchorArr = nullptr;
    bool bFromCameraReq = false;
    Q->TryGetBoolField(TEXT("from_camera"), bFromCameraReq);
    if (Q->TryGetArrayField(TEXT("anchor"), AnchorArr) && AnchorArr->Num() >= 2 && !bFromCameraReq)
    {
        AnchorCm.X = (*AnchorArr)[0]->AsNumber() * CmPerM;
        AnchorCm.Y = (*AnchorArr)[1]->AsNumber() * CmPerM;
    }
    else if (FLevelEditorViewportClient* Client = PerspectiveViewport())
    {
        AnchorCm = Client->GetViewLocation();
        bUsedCamera = true;
    }

    struct FFindHit
    {
        FString Short;
        FString ClassLabel;
        FVector PosCm;
        double DistM;
        FString Actor;   // unique owning-actor name (empty for ISM/foliage instances)
    };
    TArray<FFindHit> Hits;
    TMap<FString, int32> ByAsset;
    int32 TotalMatched = 0;

    // ActorName = the unique GetName() of the owning actor (so a caller can
    // select_actors([that]) to pin THIS exact instance); empty for ISM/foliage
    // instances, which are not actors.
    auto Consider = [&](const FVector& PosCm, const FString& Short, const FString& Label,
                        const FString& ActorName = FString())
    {
        // Haystack includes the unique actor name so an exact-instance pattern
        // ("SM_Skeleton_Pose_02_31") finds THAT instance - the hole that used
        // to force callers back to blind select+fly_to (skeleton hunt 07-18).
        const FString Hay = (Short + TEXT(" ") + Label + TEXT(" ") + ActorName).ToLower();
        if (!Hay.MatchesWildcard(Pat))
        {
            return;
        }
        const double DX = PosCm.X - AnchorCm.X, DY = PosCm.Y - AnchorCm.Y;
        const double DistM = FMath::Sqrt(DX * DX + DY * DY) / CmPerM;
        if (bBounded && FMath::Sqrt(DX * DX + DY * DY) > RadiusCm)
        {
            return;
        }
        TotalMatched++;
        ByAsset.FindOrAdd(Short)++;
        Hits.Add({ Short, Label, PosCm, DistM, ActorName });
    };

    // Same enumeration rules as FNeuroMapNav::Scan (per-instance foliage/ISM,
    // one aggregate row per blueprint actor) so counts stay consistent.
    for (TActorIterator<AActor> It(World); It; ++It)
    {
        AActor* A = *It;
        if (NeuroMapIsInvalid(A) || A->IsTemplate() || A->IsEditorOnly() || A->IsHiddenEd())
        {
            continue;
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
            const FString Label = bFoliageOwner ? TEXT("Foliage") : TEXT("ISM");
            const int32 N = ISMC->GetInstanceCount();
            for (int32 i = 0; i < N; ++i)
            {
                FTransform T;
                if (ISMC->GetInstanceTransform(i, T, /*bWorldSpace*/ true))
                {
                    Consider(T.GetLocation(), Short, Label);
                }
            }
        }
        if (bFoliageOwner)
        {
            continue;
        }

        const bool bIsBP = (A->GetClass()->ClassGeneratedBy != nullptr);
        if (bIsBP)
        {
            TInlineComponentArray<UStaticMeshComponent*> SMCs(A);
            TInlineComponentArray<USkeletalMeshComponent*> SkelMCs(A);
            bool bHasMesh = false;
            for (UStaticMeshComponent* C : SMCs)
            {
                if (C && !C->IsA<UInstancedStaticMeshComponent>() && !C->IsEditorOnly() && C->GetStaticMesh())
                {
                    bHasMesh = true;
                    break;
                }
            }
            if (!bHasMesh)
            {
                for (USkeletalMeshComponent* C : SkelMCs)
                {
                    if (C && !C->IsEditorOnly() && NeuroMapGetSkeletalMesh(C))
                    {
                        bHasMesh = true;
                        break;
                    }
                }
            }
            if (bHasMesh)
            {
                Consider(A->GetActorLocation(), ClassShortNameFromPath(A->GetClass()->GetPathName()),
                         TEXT("Blueprint"), A->GetName());
            }
        }
        else
        {
            TInlineComponentArray<UStaticMeshComponent*> SMCs(A);
            for (UStaticMeshComponent* C : SMCs)
            {
                if (!C || C->IsA<UInstancedStaticMeshComponent>() || C->IsEditorOnly() || !C->GetStaticMesh())
                {
                    continue;
                }
                Consider(C->Bounds.Origin, ShortNameFromPath(C->GetStaticMesh()->GetPathName()),
                         TEXT("StaticMesh"), A->GetName());
            }
            TInlineComponentArray<USkeletalMeshComponent*> SkelMCs(A);
            for (USkeletalMeshComponent* C : SkelMCs)
            {
                if (!C || C->IsEditorOnly() || !NeuroMapGetSkeletalMesh(C))
                {
                    continue;
                }
                Consider(C->Bounds.Origin, ShortNameFromPath(NeuroMapGetSkeletalMesh(C)->GetPathName()),
                         TEXT("SkeletalMesh"), A->GetName());
            }
        }
    }

    Hits.Sort([](const FFindHit& L, const FFindHit& R) { return L.DistM < R.DistM; });

    TArray<TSharedPtr<FJsonValue>> HitsArr;
    for (int32 i = 0; i < FMath::Min(Limit, Hits.Num()); ++i)
    {
        const FFindHit& H = Hits[i];
        TSharedRef<FJsonObject> Obj = MakeShared<FJsonObject>();
        Obj->SetStringField(TEXT("name"), H.Short);
        Obj->SetStringField(TEXT("class"), H.ClassLabel);
        if (!H.Actor.IsEmpty())
        {
            Obj->SetStringField(TEXT("actor"), H.Actor);
        }
        TArray<TSharedPtr<FJsonValue>> At;
        At.Add(Num(R2(H.PosCm.X / CmPerM)));
        At.Add(Num(R2(H.PosCm.Y / CmPerM)));
        At.Add(Num(R2(H.PosCm.Z / CmPerM)));
        Obj->SetArrayField(TEXT("at"), At);
        Obj->SetNumberField(TEXT("dist"), R1(H.DistM));
        HitsArr.Add(MakeShared<FJsonValueObject>(Obj));
    }

    TSharedRef<FJsonObject> ByAssetObj = MakeShared<FJsonObject>();
    for (const TPair<FString, int32>& P : ByAsset)
    {
        ByAssetObj->SetNumberField(P.Key, P.Value);
    }

    TSharedRef<FJsonObject> R = BaseResponse(RequestJson, TEXT("find"));
    R->SetStringField(TEXT("class"), ClassPat);
    R->SetBoolField(TEXT("from_camera"), bUsedCamera);
    {
        TArray<TSharedPtr<FJsonValue>> An;
        An.Add(Num(R2(AnchorCm.X / CmPerM)));
        An.Add(Num(R2(AnchorCm.Y / CmPerM)));
        R->SetArrayField(TEXT("anchor"), An);
    }
    if (bBounded)
    {
        R->SetNumberField(TEXT("radius"), R2(RadiusM));
    }
    R->SetNumberField(TEXT("total_matched"), TotalMatched);
    R->SetNumberField(TEXT("returned"), FMath::Min(Limit, Hits.Num()));
    R->SetObjectField(TEXT("by_asset"), ByAssetObj);
    R->SetArrayField(TEXT("hits"), HitsArr);
    R->SetNumberField(TEXT("find_ms"), R1((FPlatformTime::Seconds() - T0) * 1000.0));

    UE_LOG(LogNeuroMap, Log, TEXT("find: '%s' matched %d (returned %d) within %s"),
        *ClassPat, TotalMatched, FMath::Min(Limit, Hits.Num()),
        bBounded ? *FString::Printf(TEXT("%.0fm"), RadiusM) : TEXT("world"));
    return R;
}

// ----------------------------------------------------------------- actor_meta

TSharedRef<FJsonObject> FNeuroMapMeta::ActorMeta(const TSharedPtr<FJsonObject>& RequestJson)
{
    using namespace NeuroMapMetaPrivate;

    const double T0 = FPlatformTime::Seconds();
    const FString ReqId = RequestIdOf(RequestJson);
    TSharedPtr<FJsonObject> Q = QueryOf(RequestJson);
    if (!Q.IsValid())
    {
        return FNeuroMapProbe::MakeError(ReqId, TEXT("actor_meta: missing 'query' object"));
    }
    FString NamePat;
    if (!Q->TryGetStringField(TEXT("name"), NamePat) || NamePat.IsEmpty())
    {
        return FNeuroMapProbe::MakeError(ReqId, TEXT("actor_meta: need 'name' (asset name or wildcard)"));
    }
    UWorld* World = GEditor ? GEditor->GetEditorWorldContext().World() : nullptr;
    if (!World)
    {
        return FNeuroMapProbe::MakeError(ReqId, TEXT("actor_meta: no editor world available"));
    }

    const FString Pat = WildcardOf(NamePat);
    double LimitF = 40.0;
    Q->TryGetNumberField(TEXT("limit"), LimitF);
    const int32 Limit = FMath::Clamp((int32)LimitF, 1, 200);

    // World Composition streaming distance by tile package (empty otherwise).
    TMap<FName, double> StreamByPackage;
    if (World->WorldComposition)
    {
        for (const FWorldCompositionTile& Tile : World->WorldComposition->GetTilesList())
        {
            StreamByPackage.Add(Tile.PackageName, (double)Tile.Info.Layer.StreamingDistance / CmPerM);
        }
    }

    struct FAssetAcc
    {
        FString AssetPath, Short, ClassLabel;
        int32 Count = 0;
        int32 LodCount = -1;
        FVector BoundM = FVector::ZeroVector;
        TSet<FString> Materials;
        bool bHasColor = false;
        FLinearColor Color = FLinearColor::Black;
        FString ColorParam;
    };
    struct FLevelAcc
    {
        int32 Count = 0;
        bool bHasStream = false;
        double StreamDistM = 0.0;
    };

    TMap<FString, FAssetAcc> Assets;
    TMap<FString, FLevelAcc> Levels;
    TSet<FString> Tags;
    int32 MatchInstances = 0;

    auto NoteLevelAndTags = [&](AActor* Owner, int32 N)
    {
        const FString Lvl = LevelShortName(Owner);
        FLevelAcc& L = Levels.FindOrAdd(Lvl);
        L.Count += N;
        if (!L.bHasStream && Owner && Owner->GetLevel() && Owner->GetLevel()->GetOutermost())
        {
            const FName Pkg = Owner->GetLevel()->GetOutermost()->GetFName();
            if (const double* S = StreamByPackage.Find(Pkg))
            {
                L.bHasStream = true;
                L.StreamDistM = *S;
            }
        }
        if (Owner)
        {
            for (const FName& Tag : Owner->Tags)
            {
                Tags.Add(Tag.ToString());
            }
        }
    };

    auto Record = [&](const FString& AssetPath, const FString& Short, const FString& Label,
                      UStaticMesh* Mesh, UMeshComponent* Comp, AActor* Owner, int32 N)
    {
        FAssetAcc& Acc = Assets.FindOrAdd(AssetPath);
        if (Acc.Count == 0)
        {
            Acc.AssetPath = AssetPath;
            Acc.Short = Short;
            Acc.ClassLabel = Label;
            if (Mesh)
            {
                Acc.LodCount = Mesh->GetNumLODs();
                Acc.BoundM = Mesh->GetBoundingBox().GetSize() / CmPerM;
            }
        }
        Acc.Count += N;
        MatchInstances += N;
        if (Comp)
        {
            const int32 NumMat = Comp->GetNumMaterials();
            for (int32 m = 0; m < NumMat; ++m)
            {
                UMaterialInterface* Mat = Comp->GetMaterial(m);
                if (!Mat)
                {
                    continue;
                }
                Acc.Materials.Add(Mat->GetName());
                if (!Acc.bHasColor)
                {
                    FLinearColor C;
                    FString ParamName;
                    if (GuessMaterialColor(Mat, C, ParamName))
                    {
                        Acc.bHasColor = true;
                        Acc.Color = C;
                        Acc.ColorParam = ParamName;
                    }
                }
            }
        }
        NoteLevelAndTags(Owner, N);
    };

    // Per-mesh-ASSET iteration: unlike find (which mirrors scan's blueprint
    // aggregate), here a blueprint's meshes are attributed to their mesh assets
    // so "what LOD is tree_maple" resolves regardless of how it was placed.
    for (TActorIterator<AActor> It(World); It; ++It)
    {
        AActor* A = *It;
        if (NeuroMapIsInvalid(A) || A->IsTemplate() || A->IsEditorOnly() || A->IsHiddenEd())
        {
            continue;
        }
        const bool bFoliageOwner = A->IsA(AInstancedFoliageActor::StaticClass());

        TInlineComponentArray<UInstancedStaticMeshComponent*> ISMCs(A);
        for (UInstancedStaticMeshComponent* ISMC : ISMCs)
        {
            if (!ISMC || ISMC->IsEditorOnly() || !ISMC->GetStaticMesh())
            {
                continue;
            }
            UStaticMesh* Mesh = ISMC->GetStaticMesh();
            const FString Short = ShortNameFromPath(Mesh->GetPathName());
            if (!Short.ToLower().MatchesWildcard(Pat))
            {
                continue;
            }
            Record(Mesh->GetPathName(), Short, bFoliageOwner ? TEXT("Foliage") : TEXT("ISM"),
                   Mesh, ISMC, A, FMath::Max(1, ISMC->GetInstanceCount()));
        }
        if (bFoliageOwner)
        {
            continue;
        }

        TInlineComponentArray<UStaticMeshComponent*> SMCs(A);
        const bool bIsBP = (A->GetClass()->ClassGeneratedBy != nullptr);
        for (UStaticMeshComponent* C : SMCs)
        {
            if (!C || C->IsA<UInstancedStaticMeshComponent>() || C->IsEditorOnly() || !C->GetStaticMesh())
            {
                continue;
            }
            UStaticMesh* Mesh = C->GetStaticMesh();
            const FString Short = ShortNameFromPath(Mesh->GetPathName());
            if (!Short.ToLower().MatchesWildcard(Pat))
            {
                continue;
            }
            Record(Mesh->GetPathName(), Short, bIsBP ? TEXT("Blueprint") : TEXT("StaticMesh"),
                   Mesh, C, A, 1);
        }
        TInlineComponentArray<USkeletalMeshComponent*> SkelMCs(A);
        for (USkeletalMeshComponent* C : SkelMCs)
        {
            if (!C || C->IsEditorOnly() || !NeuroMapGetSkeletalMesh(C))
            {
                continue;
            }
            const FString Short = ShortNameFromPath(NeuroMapGetSkeletalMesh(C)->GetPathName());
            if (!Short.ToLower().MatchesWildcard(Pat))
            {
                continue;
            }
            // Skeletal: no UStaticMesh, so LOD/bound stay unknown; colour and
            // materials still come from the component.
            Record(NeuroMapGetSkeletalMesh(C)->GetPathName(), Short, TEXT("SkeletalMesh"),
                   nullptr, C, A, 1);
        }
    }

    // ---- assets (sorted by instance count) ----------------------------------
    TArray<const FAssetAcc*> AssetList;
    for (const TPair<FString, FAssetAcc>& P : Assets)
    {
        AssetList.Add(&P.Value);
    }
    AssetList.Sort([](const FAssetAcc& L, const FAssetAcc& R) { return L.Count > R.Count; });

    TArray<TSharedPtr<FJsonValue>> AssetsArr;
    for (int32 i = 0; i < FMath::Min(Limit, AssetList.Num()); ++i)
    {
        const FAssetAcc& Acc = *AssetList[i];
        TSharedRef<FJsonObject> Obj = MakeShared<FJsonObject>();
        Obj->SetStringField(TEXT("asset"), Acc.Short);
        Obj->SetStringField(TEXT("asset_path"), Acc.AssetPath);
        Obj->SetStringField(TEXT("class"), Acc.ClassLabel);
        Obj->SetNumberField(TEXT("count"), Acc.Count);
        if (Acc.LodCount >= 0)
        {
            Obj->SetNumberField(TEXT("lod_count"), Acc.LodCount);
            TArray<TSharedPtr<FJsonValue>> Bnd;
            Bnd.Add(Num(R2(Acc.BoundM.X)));
            Bnd.Add(Num(R2(Acc.BoundM.Y)));
            Bnd.Add(Num(R2(Acc.BoundM.Z)));
            Obj->SetArrayField(TEXT("bound"), Bnd);
        }
        if (Acc.Materials.Num() > 0)
        {
            TArray<TSharedPtr<FJsonValue>> Mats;
            for (const FString& M : Acc.Materials)
            {
                Mats.Add(MakeShared<FJsonValueString>(M));
            }
            Obj->SetArrayField(TEXT("materials"), Mats);
        }
        if (Acc.bHasColor)
        {
            TSharedRef<FJsonObject> Col = MakeShared<FJsonObject>();
            TArray<TSharedPtr<FJsonValue>> RGB;
            RGB.Add(Num(R2(Acc.Color.R)));
            RGB.Add(Num(R2(Acc.Color.G)));
            RGB.Add(Num(R2(Acc.Color.B)));
            Col->SetArrayField(TEXT("rgb"), RGB);
            const FColor C8 = Acc.Color.ToFColor(/*bSRGB*/ true);
            Col->SetStringField(TEXT("hex"),
                FString::Printf(TEXT("#%02X%02X%02X"), C8.R, C8.G, C8.B));
            Col->SetStringField(TEXT("param"), Acc.ColorParam);
            Obj->SetObjectField(TEXT("color"), Col);
        }
        AssetsArr.Add(MakeShared<FJsonValueObject>(Obj));
    }

    // ---- levels (sorted by instance count) ----------------------------------
    TArray<TPair<FString, FLevelAcc>> LevelList;
    LevelList.Reserve(Levels.Num());
    for (const TPair<FString, FLevelAcc>& P : Levels)
    {
        LevelList.Add(P);
    }
    LevelList.Sort([](const TPair<FString, FLevelAcc>& L, const TPair<FString, FLevelAcc>& R)
    {
        return L.Value.Count > R.Value.Count;
    });
    TArray<TSharedPtr<FJsonValue>> LevelsArr;
    for (const TPair<FString, FLevelAcc>& P : LevelList)
    {
        TSharedRef<FJsonObject> Obj = MakeShared<FJsonObject>();
        Obj->SetStringField(TEXT("name"), P.Key);
        Obj->SetNumberField(TEXT("count"), P.Value.Count);
        if (P.Value.bHasStream)
        {
            Obj->SetNumberField(TEXT("streaming_dist"), R1(P.Value.StreamDistM));
        }
        LevelsArr.Add(MakeShared<FJsonValueObject>(Obj));
    }

    // ---- tags + parsed biome/season -----------------------------------------
    TArray<TSharedPtr<FJsonValue>> TagsArr;
    FString Biome, Season;
    for (const FString& Tag : Tags)
    {
        TagsArr.Add(MakeShared<FJsonValueString>(Tag));
        const FString Low = Tag.ToLower();
        FString Key, Val;
        if (Low.Split(TEXT(":"), &Key, &Val) || Low.Split(TEXT("="), &Key, &Val))
        {
            Key.TrimStartAndEndInline();
            Val.TrimStartAndEndInline();
            if (Key == TEXT("biome") && Biome.IsEmpty()) { Biome = Val; }
            else if (Key == TEXT("season") && Season.IsEmpty()) { Season = Val; }
        }
    }

    TSharedRef<FJsonObject> R = BaseResponse(RequestJson, TEXT("actor_meta"));
    R->SetStringField(TEXT("name"), NamePat);
    R->SetNumberField(TEXT("match_instances"), MatchInstances);
    R->SetNumberField(TEXT("asset_count"), Assets.Num());
    R->SetArrayField(TEXT("assets"), AssetsArr);
    R->SetArrayField(TEXT("levels"), LevelsArr);
    R->SetArrayField(TEXT("tags"), TagsArr);
    if (!Biome.IsEmpty()) { R->SetStringField(TEXT("biome"), Biome); }
    if (!Season.IsEmpty()) { R->SetStringField(TEXT("season"), Season); }
    R->SetNumberField(TEXT("meta_ms"), R1((FPlatformTime::Seconds() - T0) * 1000.0));

    UE_LOG(LogNeuroMap, Log, TEXT("actor_meta: '%s' -> %d asset(s), %d instance(s), %d level(s), %d tag(s)"),
        *NamePat, Assets.Num(), MatchInstances, Levels.Num(), Tags.Num());
    return R;
}
