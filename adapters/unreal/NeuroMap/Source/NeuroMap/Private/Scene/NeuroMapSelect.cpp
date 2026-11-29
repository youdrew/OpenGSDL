// FNeuroMapSelect implementation. See NeuroMapSelect.h for the op contracts
// and docs/probe_contract.md for the wire schema.
//
// Name resolution mirrors FNeuroMapMeta::Find's per-actor rules (blueprint ->
// class short name, plain actor -> first static/skeletal mesh short name,
// ISM/foliage -> component mesh short name) so "the thing find_by_class just
// returned" resolves here without re-spelling. Selection goes through
// GEditor->SelectActor so the World Outliner, the viewport outline and every
// editor listener see a normal user selection - nothing bespoke to undo.

#include "Scene/NeuroMapSelect.h"
#include "NeuroMapCoreCompat.h"
#include "NeuroMap.h"
#include "Scene/NeuroMapProbe.h"

#include "Editor.h"
#include "EngineUtils.h"
#include "Engine/World.h"
#include "Engine/Selection.h"
#include "Engine/StaticMesh.h"
#include "Engine/SkeletalMesh.h"
#include "GameFramework/Actor.h"
#include "Components/StaticMeshComponent.h"
#include "Components/InstancedStaticMeshComponent.h"
#include "Components/SkeletalMeshComponent.h"
#include "InstancedFoliageActor.h"
#include "LevelEditorViewport.h"
#include "Misc/PackageName.h"
#include "HAL/PlatformTime.h"
#include "CollisionQueryParams.h"
#include "UObject/Package.h"
#include "Dom/JsonValue.h"

namespace NeuroMapSelectPrivate
{
    constexpr double CmPerM = 100.0;
    constexpr int32 MaxCandidates = 64;   // los_ring: one ring, not a scan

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
            FString Id;
            RequestJson->TryGetStringField(TEXT("request_id"), Id);
            if (!Id.IsEmpty()) { R->SetStringField(TEXT("request_id"), Id); }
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

    static FString WildcardOf(const FString& Raw)
    {
        FString Low = Raw.ToLower();
        const bool bHasMeta = Low.Contains(TEXT("*")) || Low.Contains(TEXT("?"));
        return bHasMeta ? Low : FString::Printf(TEXT("*%s*"), *Low);
    }

    static FString LevelShortName(const AActor* A)
    {
        if (!A) { return TEXT("?"); }
        const ULevel* Level = A->GetLevel();
        if (!Level || !Level->GetOutermost()) { return TEXT("?"); }
        return FPackageName::GetShortName(Level->GetOutermost()->GetName());
    }

    static bool SkipActor(const AActor* A)
    {
        return NeuroMapIsInvalid(A) || A->IsTemplate() || A->IsEditorOnly() || A->IsHiddenEd();
    }

    // The actor's own asset identity: blueprint class short, else the first
    // static/skeletal mesh short. Same derivation as find so names round-trip.
    static void OwnAssetOf(AActor* A, FString& OutShort, FString& OutPath, FString& OutClassLabel)
    {
        OutShort.Reset();
        OutPath.Reset();
        OutClassLabel = A->GetClass()->GetName();
        if (A->GetClass()->ClassGeneratedBy != nullptr)
        {
            OutShort = ClassShortNameFromPath(A->GetClass()->GetPathName());
            OutPath = FPackageName::ObjectPathToPackageName(A->GetClass()->GetPathName());
            OutClassLabel = TEXT("Blueprint");
            return;
        }
        TInlineComponentArray<UStaticMeshComponent*> SMCs(A);
        for (UStaticMeshComponent* C : SMCs)
        {
            if (C && !C->IsA<UInstancedStaticMeshComponent>() && !C->IsEditorOnly() && C->GetStaticMesh())
            {
                OutShort = ShortNameFromPath(C->GetStaticMesh()->GetPathName());
                OutPath = FPackageName::ObjectPathToPackageName(C->GetStaticMesh()->GetPathName());
                OutClassLabel = TEXT("StaticMesh");
                return;
            }
        }
        TInlineComponentArray<USkeletalMeshComponent*> SkelMCs(A);
        for (USkeletalMeshComponent* C : SkelMCs)
        {
            if (C && !C->IsEditorOnly() && NeuroMapGetSkeletalMesh(C))
            {
                OutShort = ShortNameFromPath(NeuroMapGetSkeletalMesh(C)->GetPathName());
                OutPath = FPackageName::ObjectPathToPackageName(
                    NeuroMapGetSkeletalMesh(C)->GetPathName());
                OutClassLabel = TEXT("SkeletalMesh");
                return;
            }
        }
    }

    // Total instances across this actor's ISM components whose mesh matches Pat
    // (0 = no ISM match). Individual ISM instances are not actors and cannot be
    // selected one by one - the caller selects the owning actor and says so.
    static int32 IsmMatchCount(AActor* A, const FString& Pat, FString& OutShort, FString& OutPath)
    {
        int32 Count = 0;
        TInlineComponentArray<UInstancedStaticMeshComponent*> ISMCs(A);
        for (UInstancedStaticMeshComponent* C : ISMCs)
        {
            if (!C || C->IsEditorOnly() || !C->GetStaticMesh())
            {
                continue;
            }
            const FString Short = ShortNameFromPath(C->GetStaticMesh()->GetPathName());
            if (Short.ToLower().MatchesWildcard(Pat))
            {
                if (Count == 0)
                {
                    OutShort = Short;
                    OutPath = FPackageName::ObjectPathToPackageName(C->GetStaticMesh()->GetPathName());
                }
                Count += C->GetInstanceCount();
            }
        }
        return Count;
    }

    static TSharedRef<FJsonObject> ActorRecord(AActor* A, int32 IsmInstances,
                                               const FString& IsmShort, const FString& IsmPath)
    {
        TSharedRef<FJsonObject> Obj = MakeShared<FJsonObject>();
        Obj->SetStringField(TEXT("actor"), A->GetName());
        Obj->SetStringField(TEXT("label"), A->GetActorLabel());
        FString Short, Path, ClassLabel;
        OwnAssetOf(A, Short, Path, ClassLabel);
        if (IsmInstances > 0 && Short.IsEmpty())
        {
            Short = IsmShort;
            Path = IsmPath;
            ClassLabel = TEXT("ISM");
        }
        if (!Short.IsEmpty()) { Obj->SetStringField(TEXT("asset"), Short); }
        if (!Path.IsEmpty()) { Obj->SetStringField(TEXT("asset_path"), Path); }
        Obj->SetStringField(TEXT("class"), ClassLabel);
        Obj->SetStringField(TEXT("level"), LevelShortName(A));

        const FVector LocCm = A->GetActorLocation();
        TArray<TSharedPtr<FJsonValue>> At;
        At.Add(Num(R2(LocCm.X / CmPerM)));
        At.Add(Num(R2(LocCm.Y / CmPerM)));
        At.Add(Num(R2(LocCm.Z / CmPerM)));
        Obj->SetArrayField(TEXT("at"), At);

        // Per-instance world bounds (all components, colliding or not, children
        // included) - this is what the asset-level mesh bound of actor_meta
        // cannot give for blueprints/skeletal meshes ("camera distance is a
        // guess"). World-axis size, so framing math stays orientation-honest.
        const FBox Box = A->GetComponentsBoundingBox(/*bNonColliding*/ true, /*bIncludeFromChildActors*/ true);
        if (Box.IsValid)
        {
            const FVector SizeM = Box.GetSize() / CmPerM;
            const FVector CenterM = Box.GetCenter() / CmPerM;
            TArray<TSharedPtr<FJsonValue>> BoundArr, CenterArr;
            BoundArr.Add(Num(R2(SizeM.X)));
            BoundArr.Add(Num(R2(SizeM.Y)));
            BoundArr.Add(Num(R2(SizeM.Z)));
            CenterArr.Add(Num(R2(CenterM.X)));
            CenterArr.Add(Num(R2(CenterM.Y)));
            CenterArr.Add(Num(R2(CenterM.Z)));
            Obj->SetArrayField(TEXT("bound"), BoundArr);
            Obj->SetArrayField(TEXT("bound_center"), CenterArr);
        }
        if (IsmInstances > 0)
        {
            Obj->SetNumberField(TEXT("ism_instances"), IsmInstances);
        }
        return Obj;
    }
}

// --------------------------------------------------------------------- select

TSharedRef<FJsonObject> FNeuroMapSelect::Select(const TSharedPtr<FJsonObject>& RequestJson)
{
    using namespace NeuroMapSelectPrivate;

    const double T0 = FPlatformTime::Seconds();
    const FString ReqId = RequestIdOf(RequestJson);
    TSharedPtr<FJsonObject> Q = QueryOf(RequestJson);
    if (!Q.IsValid())
    {
        return FNeuroMapProbe::MakeError(ReqId, TEXT("select: missing 'query' object"));
    }
    if (!GEditor)
    {
        return FNeuroMapProbe::MakeError(ReqId, TEXT("select: no editor available"));
    }
    UWorld* World = GEditor->GetEditorWorldContext().World();
    if (!World)
    {
        return FNeuroMapProbe::MakeError(ReqId, TEXT("select: no editor world available"));
    }

    bool bApply = true;
    Q->TryGetBoolField(TEXT("apply"), bApply);
    bool bAppend = false;
    Q->TryGetBoolField(TEXT("append"), bAppend);
    double LimitF = 1.0;
    Q->TryGetNumberField(TEXT("limit"), LimitF);
    const int32 Limit = FMath::Clamp((int32)LimitF, 1, 100);

    // ---- mode: read back the CURRENT selection (names field absent) --------
    const TArray<TSharedPtr<FJsonValue>>* NamesArr = nullptr;
    const bool bHasNames = Q->TryGetArrayField(TEXT("names"), NamesArr);
    if (!bHasNames)
    {
        TArray<TSharedPtr<FJsonValue>> Records;
        for (FSelectionIterator It(GEditor->GetSelectedActorIterator()); It; ++It)
        {
            if (AActor* A = Cast<AActor>(*It))
            {
                Records.Add(MakeShared<FJsonValueObject>(ActorRecord(A, 0, FString(), FString())));
                if (Records.Num() >= 100) { break; }
            }
        }
        TSharedRef<FJsonObject> R = BaseResponse(RequestJson, TEXT("select"));
        R->SetStringField(TEXT("mode"), TEXT("current"));
        R->SetArrayField(TEXT("actors"), Records);
        R->SetNumberField(TEXT("selection_total"), GEditor->GetSelectedActorCount());
        R->SetNumberField(TEXT("select_ms"), R1((FPlatformTime::Seconds() - T0) * 1000.0));
        return R;
    }

    // ---- resolve each requested token ---------------------------------------
    struct FToken
    {
        FString Raw;
        FString Lower;
        FString Pat;                       // wildcard form for asset-short match
        AActor* ExactName = nullptr;       // tier 1: actor GetName()
        TArray<TPair<AActor*, double>> ByLabel;   // tier 2: outliner label
        TArray<TTuple<AActor*, double, int32, FString, FString>> ByAsset; // tier 3 (+ism)
    };
    TArray<FToken> Tokens;
    for (const TSharedPtr<FJsonValue>& V : *NamesArr)
    {
        const FString S = V.IsValid() ? V->AsString() : FString();
        if (!S.TrimStartAndEnd().IsEmpty())
        {
            FToken T;
            T.Raw = S.TrimStartAndEnd();
            T.Lower = T.Raw.ToLower();
            T.Pat = WildcardOf(T.Raw);
            Tokens.Add(MoveTemp(T));
        }
    }

    // Disambiguation anchor: explicit at=[x,y,z] beats the editor camera.
    // When `at` is given it is AUTHORITATIVE (the caller is pinning a specific
    // instance by position) - a coincidental exact-label match must not win
    // over a nearer asset-name match. Without `at`, the tier order stands and
    // the camera is the tie-breaker.
    FVector AnchorCm = FVector::ZeroVector;
    bool bHasAt = false;
    const TArray<TSharedPtr<FJsonValue>>* AtArr = nullptr;
    if (Q->TryGetArrayField(TEXT("at"), AtArr) && AtArr->Num() >= 3)
    {
        AnchorCm = FVector(
            (*AtArr)[0]->AsNumber() * CmPerM,
            (*AtArr)[1]->AsNumber() * CmPerM,
            (*AtArr)[2]->AsNumber() * CmPerM);
        bHasAt = true;
    }
    else if (FLevelEditorViewportClient* Client = PerspectiveViewport())
    {
        AnchorCm = Client->GetViewLocation();
    }

    if (Tokens.Num() > 0)
    {
        for (TActorIterator<AActor> It(World); It; ++It)
        {
            AActor* A = *It;
            if (SkipActor(A))
            {
                continue;
            }
            const FString NameLow = A->GetName().ToLower();
            const FString LabelLow = A->GetActorLabel().ToLower();
            const double DistCm = FVector::Dist(A->GetActorLocation(), AnchorCm);

            FString OwnShort, OwnPath, OwnClass;
            bool bOwnComputed = false;

            for (FToken& T : Tokens)
            {
                if (!T.ExactName && NameLow == T.Lower)
                {
                    T.ExactName = A;
                    continue;
                }
                if (LabelLow == T.Lower)
                {
                    T.ByLabel.Add(TPair<AActor*, double>(A, DistCm));
                    continue;
                }
                if (!bOwnComputed)
                {
                    OwnAssetOf(A, OwnShort, OwnPath, OwnClass);
                    bOwnComputed = true;
                }
                if (!OwnShort.IsEmpty() && OwnShort.ToLower().MatchesWildcard(T.Pat))
                {
                    T.ByAsset.Add(MakeTuple(A, DistCm, 0, FString(), FString()));
                    continue;
                }
                FString IsmShort, IsmPath;
                const int32 IsmN = IsmMatchCount(A, T.Pat, IsmShort, IsmPath);
                if (IsmN > 0)
                {
                    T.ByAsset.Add(MakeTuple(A, DistCm, IsmN, IsmShort, IsmPath));
                }
            }
        }
    }

    // Pick winners per token. Exact actor name (unique) always wins. Then:
    //   at given  -> `at` is authoritative: merge label + asset candidates and
    //                take the nearest to `at` (a coincidental label match no
    //                longer beats a nearer asset-name instance - the pin-bug).
    //   no at     -> tier order: label (nearest camera) else asset (nearest).
    using FCand = TTuple<AActor*, double, int32, FString, FString>; // actor,dist,ism,ismShort,ismPath
    TArray<AActor*> Chosen;
    TMap<AActor*, TPair<int32, TPair<FString, FString>>> IsmInfo;
    TArray<TSharedPtr<FJsonValue>> NotFound;
    auto TakeCand = [&](const FCand& C)
    {
        AActor* A = C.Get<0>();
        Chosen.AddUnique(A);
        if (C.Get<2>() > 0)
        {
            IsmInfo.Add(A, TPair<int32, TPair<FString, FString>>(
                C.Get<2>(), TPair<FString, FString>(C.Get<3>(), C.Get<4>())));
        }
    };
    for (FToken& T : Tokens)
    {
        int32 Added = 0;
        if (T.ExactName)
        {
            Chosen.AddUnique(T.ExactName);
            Added++;
        }
        else if (bHasAt)
        {
            TArray<FCand> Merged = T.ByAsset;
            for (const TPair<AActor*, double>& L : T.ByLabel)
            {
                Merged.Add(MakeTuple(L.Key, L.Value, 0, FString(), FString()));
            }
            Merged.Sort([](const FCand& L, const FCand& R) { return L.Get<1>() < R.Get<1>(); });
            TSet<AActor*> Seen;
            for (const FCand& C : Merged)
            {
                if (Seen.Contains(C.Get<0>())) { continue; }
                Seen.Add(C.Get<0>());
                TakeCand(C);
                if (++Added >= Limit) { break; }
            }
        }
        else if (T.ByLabel.Num() > 0)
        {
            T.ByLabel.Sort([](const TPair<AActor*, double>& L, const TPair<AActor*, double>& R)
                { return L.Value < R.Value; });
            for (int32 i = 0; i < FMath::Min(Limit, T.ByLabel.Num()); ++i)
            {
                Chosen.AddUnique(T.ByLabel[i].Key);
                Added++;
            }
        }
        else if (T.ByAsset.Num() > 0)
        {
            T.ByAsset.Sort([](const FCand& L, const FCand& R) { return L.Get<1>() < R.Get<1>(); });
            for (int32 i = 0; i < FMath::Min(Limit, T.ByAsset.Num()); ++i)
            {
                TakeCand(T.ByAsset[i]);
                Added++;
            }
        }
        if (Added == 0)
        {
            NotFound.Add(MakeShared<FJsonValueString>(T.Raw));
        }
    }

    // ---- apply to the editor selection --------------------------------------
    if (bApply)
    {
        if (!bAppend)
        {
            GEditor->SelectNone(/*bNoteSelectionChange*/ false, /*bDeselectBSPSurfs*/ true,
                                /*WarnAboutManyActors*/ false);
        }
        for (AActor* A : Chosen)
        {
            GEditor->SelectActor(A, /*bInSelected*/ true, /*bNotify*/ false,
                                 /*bSelectEvenIfHidden*/ true);
        }
        GEditor->NoteSelectionChange();
    }

    TArray<TSharedPtr<FJsonValue>> Records;
    for (AActor* A : Chosen)
    {
        int32 IsmN = 0;
        FString IsmShort, IsmPath;
        if (const TPair<int32, TPair<FString, FString>>* Info = IsmInfo.Find(A))
        {
            IsmN = Info->Key;
            IsmShort = Info->Value.Key;
            IsmPath = Info->Value.Value;
        }
        Records.Add(MakeShared<FJsonValueObject>(ActorRecord(A, IsmN, IsmShort, IsmPath)));
    }

    TSharedRef<FJsonObject> R = BaseResponse(RequestJson, TEXT("select"));
    R->SetStringField(TEXT("mode"), bApply ? TEXT("applied") : TEXT("resolved"));
    R->SetBoolField(TEXT("append"), bAppend);
    R->SetArrayField(TEXT("actors"), Records);
    if (NotFound.Num() > 0)
    {
        R->SetArrayField(TEXT("not_found"), NotFound);
    }
    R->SetNumberField(TEXT("selection_total"), GEditor->GetSelectedActorCount());
    R->SetNumberField(TEXT("select_ms"), R1((FPlatformTime::Seconds() - T0) * 1000.0));

    UE_LOG(LogNeuroMap, Log, TEXT("select: %d token(s) -> %d actor(s), %d not found (%s)"),
        Tokens.Num(), Chosen.Num(), NotFound.Num(), bApply ? TEXT("applied") : TEXT("resolved"));
    return R;
}

// ------------------------------------------------------------------- los_ring

TSharedRef<FJsonObject> FNeuroMapSelect::LosRing(const TSharedPtr<FJsonObject>& RequestJson)
{
    using namespace NeuroMapSelectPrivate;

    const double T0 = FPlatformTime::Seconds();
    const FString ReqId = RequestIdOf(RequestJson);
    TSharedPtr<FJsonObject> Q = QueryOf(RequestJson);
    if (!Q.IsValid())
    {
        return FNeuroMapProbe::MakeError(ReqId, TEXT("los_ring: missing 'query' object"));
    }
    UWorld* World = GEditor ? GEditor->GetEditorWorldContext().World() : nullptr;
    if (!World)
    {
        return FNeuroMapProbe::MakeError(ReqId, TEXT("los_ring: no editor world available"));
    }

    const TArray<TSharedPtr<FJsonValue>>* TargetArr = nullptr;
    if (!Q->TryGetArrayField(TEXT("target"), TargetArr) || TargetArr->Num() < 3)
    {
        return FNeuroMapProbe::MakeError(ReqId, TEXT("los_ring: need target=[x,y,z] (meters)"));
    }
    const FVector TargetCm(
        (*TargetArr)[0]->AsNumber() * CmPerM,
        (*TargetArr)[1]->AsNumber() * CmPerM,
        (*TargetArr)[2]->AsNumber() * CmPerM);

    const TArray<TSharedPtr<FJsonValue>>* CandArr = nullptr;
    if (!Q->TryGetArrayField(TEXT("candidates"), CandArr) || CandArr->Num() == 0)
    {
        return FNeuroMapProbe::MakeError(ReqId, TEXT("los_ring: need candidates=[[x,y,z],...] (meters)"));
    }

    // Optional multi-sample mode (v1.1): probe the target's bound corners as
    // well as its centre, so "centre peeks through a slit" no longer reads as
    // a clear view of the whole mesh. samples<=1 or no usable bound keeps the
    // classic single centre ray (bit-compatible with v1).
    double SamplesF = 1.0;
    Q->TryGetNumberField(TEXT("samples"), SamplesF);
    FVector HalfCm = FVector::ZeroVector;
    const TArray<TSharedPtr<FJsonValue>>* BoundArr = nullptr;
    if (Q->TryGetArrayField(TEXT("bound"), BoundArr) && BoundArr->Num() >= 3)
    {
        // 0.9 shrink keeps corner rays just inside the envelope so they do not
        // graze co-planar neighbours (floor under the feet, wall behind).
        HalfCm = FVector(
            (*BoundArr)[0]->AsNumber() * CmPerM * 0.5 * 0.9,
            (*BoundArr)[1]->AsNumber() * CmPerM * 0.5 * 0.9,
            (*BoundArr)[2]->AsNumber() * CmPerM * 0.5 * 0.9);
    }
    TArray<FVector> SamplePts;
    SamplePts.Add(TargetCm);   // centre ray FIRST: clear_dist keeps its v1 meaning
    if (SamplesF > 1.0 && !HalfCm.IsNearlyZero())
    {
        for (int32 sx = -1; sx <= 1; sx += 2)
        {
            for (int32 sy = -1; sy <= 1; sy += 2)
            {
                for (int32 sz = -1; sz <= 1; sz += 2)
                {
                    SamplePts.Add(TargetCm + FVector(sx * HalfCm.X, sy * HalfCm.Y, sz * HalfCm.Z));
                }
            }
        }
    }

    // Actors the trace must not count as blockers (the target itself, usually).
    FCollisionQueryParams Params(TEXT("NeuroMapLosRing"), /*bTraceComplex*/ false);
    const TArray<TSharedPtr<FJsonValue>>* IgnoreArr = nullptr;
    if (Q->TryGetArrayField(TEXT("ignore"), IgnoreArr) && IgnoreArr->Num() > 0)
    {
        TSet<FString> Wanted;
        for (const TSharedPtr<FJsonValue>& V : *IgnoreArr)
        {
            if (V.IsValid() && !V->AsString().IsEmpty())
            {
                Wanted.Add(V->AsString().ToLower());
            }
        }
        if (Wanted.Num() > 0)
        {
            for (TActorIterator<AActor> It(World); It; ++It)
            {
                AActor* A = *It;
                if (A && Wanted.Contains(A->GetName().ToLower()))
                {
                    Params.AddIgnoredActor(A);
                }
            }
        }
    }

    TArray<TSharedPtr<FJsonValue>> Results;
    int32 ClearCount = 0;
    const int32 N = FMath::Min(CandArr->Num(), MaxCandidates);
    for (int32 i = 0; i < N; ++i)
    {
        const TArray<TSharedPtr<FJsonValue>>* P = nullptr;
        if (!(*CandArr)[i].IsValid() || !(*CandArr)[i]->TryGetArray(P) || P->Num() < 3)
        {
            continue;
        }
        const FVector CandCm(
            (*P)[0]->AsNumber() * CmPerM,
            (*P)[1]->AsNumber() * CmPerM,
            (*P)[2]->AsNumber() * CmPerM);
        const double SegM = FVector::Dist(TargetCm, CandCm) / CmPerM;

        auto BlockerOf = [](const FHitResult& Hit, FString& OutName, FString& OutActor)
        {
            OutName = TEXT("?");
            if (UPrimitiveComponent* Comp = Hit.GetComponent())
            {
                if (UStaticMeshComponent* SMC = Cast<UStaticMeshComponent>(Comp))
                {
                    if (SMC->GetStaticMesh())
                    {
                        OutName = ShortNameFromPath(SMC->GetStaticMesh()->GetPathName());
                    }
                }
            }
            if (Hit.GetActor())
            {
                if (OutName == TEXT("?"))
                {
                    OutName = Hit.GetActor()->GetActorLabel();
                }
                OutActor = Hit.GetActor()->GetName();
            }
        };

        int32 RaysClear = 0;
        double CenterClearDistM = SegM;
        TMap<FString, int32> BlockVotes;       // blocker name -> blocked-ray count
        TMap<FString, FString> BlockActors;    // blocker name -> actor GetName
        for (int32 s = 0; s < SamplePts.Num(); ++s)
        {
            FHitResult Hit;
            const bool bHit = World->LineTraceSingleByChannel(
                Hit, SamplePts[s], CandCm, ECC_Visibility, Params);
            if (!bHit)
            {
                RaysClear++;
                continue;
            }
            FString BName, BActor;
            BlockerOf(Hit, BName, BActor);
            BlockVotes.FindOrAdd(BName)++;
            if (!BActor.IsEmpty() && !BlockActors.Contains(BName))
            {
                BlockActors.Add(BName, BActor);
            }
            if (s == 0)   // centre ray owns clear_dist (the pull-in budget)
            {
                CenterClearDistM = (double)Hit.Distance / CmPerM;
            }
        }
        const bool bAllClear = (RaysClear == SamplePts.Num());

        TSharedRef<FJsonObject> Obj = MakeShared<FJsonObject>();
        Obj->SetNumberField(TEXT("i"), i);
        Obj->SetNumberField(TEXT("dist"), R2(SegM));
        Obj->SetBoolField(TEXT("clear"), bAllClear);
        Obj->SetNumberField(TEXT("clear_dist"), R2(CenterClearDistM));
        if (SamplePts.Num() > 1)
        {
            Obj->SetNumberField(TEXT("clear_frac"),
                                R2((double)RaysClear / (double)SamplePts.Num()));
            Obj->SetNumberField(TEXT("rays"), SamplePts.Num());
        }
        if (bAllClear)
        {
            ClearCount++;
        }
        else
        {
            FString TopName;
            int32 TopVotes = 0;
            for (const TPair<FString, int32>& V : BlockVotes)
            {
                if (V.Value > TopVotes)
                {
                    TopName = V.Key;
                    TopVotes = V.Value;
                }
            }
            Obj->SetStringField(TEXT("blocker"), TopName.IsEmpty() ? TEXT("?") : TopName);
            if (const FString* BA = BlockActors.Find(TopName))
            {
                Obj->SetStringField(TEXT("blocker_actor"), *BA);
            }
        }
        Results.Add(MakeShared<FJsonValueObject>(Obj));
    }

    TSharedRef<FJsonObject> R = BaseResponse(RequestJson, TEXT("los_ring"));
    {
        TArray<TSharedPtr<FJsonValue>> Tg;
        Tg.Add(Num(R2(TargetCm.X / CmPerM)));
        Tg.Add(Num(R2(TargetCm.Y / CmPerM)));
        Tg.Add(Num(R2(TargetCm.Z / CmPerM)));
        R->SetArrayField(TEXT("target"), Tg);
    }
    R->SetNumberField(TEXT("candidates"), Results.Num());
    R->SetNumberField(TEXT("clear_count"), ClearCount);
    R->SetNumberField(TEXT("samples"), SamplePts.Num());
    R->SetArrayField(TEXT("results"), Results);
    R->SetNumberField(TEXT("los_ms"), R1((FPlatformTime::Seconds() - T0) * 1000.0));

    UE_LOG(LogNeuroMap, Log, TEXT("los_ring: %d candidate(s), %d clear"), Results.Num(), ClearCount);
    return R;
}
