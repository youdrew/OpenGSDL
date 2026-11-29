// FNeuroMapProbe implementation. Pure extraction, no GSDL cooking here.
//
// Conventions (documented in docs/probe_contract.md):
//   * wire units are METERS (UE cm / 100); yaw in degrees [0..360)
//   * compass: N=+Y, E=+X; wire yaw stays RAW UE yaw - the Python encoder
//     converts to compass bearings via (90 - yaw) mod 360
//   * instance position = world AABB center XY + AABB bottom Z
//   * instance size = local mesh box size * abs(scale)  (object dims,
//     rotation independent); Blueprint aggregates use an actor-frame box
//   * terrain heights grid: rows advance +Y, cols advance +X, corner sampled

#include "Scene/NeuroMapProbe.h"
#include "NeuroMapCoreCompat.h"
#include "NeuroMapLandscapeCompat.h"
#include "NeuroMap.h"
#include "Scene/NeuroMapNav.h"
#include "Scene/NeuroMapView.h"
#include "Scene/NeuroMapMeta.h"
#include "Scene/NeuroMapSelect.h"
#include "Scene/NeuroMapAerialOp.h"
#include "Bridge/NeuroMapNeuro.h"

#include "Editor.h"
#include "EngineUtils.h"
#include "Engine/World.h"
#include "Engine/StaticMesh.h"
#include "Engine/SkeletalMesh.h"
#include "GameFramework/Actor.h"
#include "Components/StaticMeshComponent.h"
#include "Components/InstancedStaticMeshComponent.h"
#include "Components/SkeletalMeshComponent.h"
#include "InstancedFoliageActor.h"
#include "LandscapeProxy.h"
#include "LandscapeInfo.h"            // ULandscapeInfo::Layers (FLandscapeInfoLayerSettings)
#include "LandscapeLayerInfoObject.h" // ULandscapeLayerInfoObject::LayerName
#include "LandscapeComponent.h"       // ULandscapeComponent, FWeightmapLayerAllocationInfo
#include "LevelEditorViewport.h"
#include "Dom/JsonValue.h"
#include "Misc/DateTime.h"
#include "Misc/PackageName.h"
#include "HAL/PlatformTime.h"
#include "HAL/IConsoleManager.h"

// The two AI capability cvars (NeuroMap.AllowStreaming / .AllowSelect) are
// registered in FNeuroMapModule::StartupModule (see NeuroMap.cpp) the same way
// the NeuroMap.Status/.Poll/.Debug console commands are - registered there,
// read here (and in NeuroMapNav) by name via FindConsoleVariable, so this code
// never depends on the registration site or any FAutoConsoleVariable helper API.

namespace NeuroMapProbePrivate
{
    constexpr double CmPerM = 100.0;

    static double R2(double V) { return FMath::RoundToDouble(V * 100.0) / 100.0; }
    static double R1(double V) { return FMath::RoundToDouble(V * 10.0) / 10.0; }

    static TSharedPtr<FJsonValue> Num(double V) { return MakeShared<FJsonValueNumber>(V); }

    static TArray<TSharedPtr<FJsonValue>> Vec2(double A, double B)
    {
        TArray<TSharedPtr<FJsonValue>> Out;
        Out.Add(Num(A)); Out.Add(Num(B));
        return Out;
    }

    // One sampled instance. All values already in wire units (m / deg).
    struct FInstanceRow
    {
        double X, Y, ZBottom, Yaw, SX, SY, SZ;
    };

    // A loaded Landscape proxy intersecting the query region, with its world
    // bounds (cm). Shared by SampleTerrain (height grid) and CollectTerrainLayers
    // (layer roster) so both iterate the same proxies once.
    struct FProxyEntry
    {
        ALandscapeProxy* Proxy = nullptr;
        FBox Bounds; // world cm
    };

    // Forward decl: CollectTerrainLayers is defined later in this TU (outside
    // the namespace, after SampleTerrain) but belongs here logically. Declared
    // in-namespace so SampleTerrain's `using namespace NeuroMapProbePrivate`
    // resolves it without qualification.
    void CollectTerrainLayers(const TArray<FProxyEntry>& Proxies,
                              const TSharedRef<FJsonObject>& Terrain);

    struct FGroup
    {
        FString AssetPath;
        FString ShortName;
        FString ClassLabel;
        FVector MeshSizeM = FVector::ZeroVector; // unscaled local mesh size, meters
        int32 NTotal = 0;                        // true count before any subsampling
        TArray<FInstanceRow> Rows;
    };

    // Object path -> short name (tail after the last '.', else after the '/').
    //
    // The "_C" tail is deliberately NOT stripped here. UE names a blueprint's
    // generated class "<BP>_C", but "_C" is equally a legal part of a MESH ASSET
    // name - and the two paths are identical in shape:
    //     /Game/D/BP_Chest.BP_Chest_C     (class: the _C is UE's)
    //     /Game/D/SM_Shrub_C.SM_Shrub_C   (asset: the _C is the artist's)
    // so no test on the string can tell them apart. Stripping unconditionally
    // renamed such assets to something that exists nowhere: NeuroBrowser could
    // not resolve them, and viewport_gist silently dropped real placed geometry
    // out of the scene vector it bakes into the atlas. Only the CALLER knows
    // which kind of path it holds - a UClass path goes through the class variant.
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
    // ONLY for paths that came from UClass::GetPathName().
    static FString ClassShortNameFromPath(const FString& ClassPath)
    {
        FString Out = ShortNameFromPath(ClassPath);
        Out.RemoveFromEnd(TEXT("_C"));
        return Out;
    }
}

// ---------------------------------------------------------------- query parse

bool FNeuroMapQuery::Parse(const TSharedPtr<FJsonObject>& RequestJson, FString& OutError)
{
    if (!RequestJson.IsValid())
    {
        OutError = TEXT("request json invalid");
        return false;
    }
    RequestJson->TryGetStringField(TEXT("request_id"), RequestId);
    RequestJson->TryGetStringField(TEXT("region_id"), RegionId);

    const TSharedPtr<FJsonObject>* QueryObj = nullptr;
    if (!RequestJson->TryGetObjectField(TEXT("query"), QueryObj) || !QueryObj->IsValid())
    {
        OutError = TEXT("missing 'query' object");
        return false;
    }
    const TSharedPtr<FJsonObject>& Q = *QueryObj;

    const TArray<TSharedPtr<FJsonValue>>* Arr = nullptr;
    if (Q->TryGetArrayField(TEXT("bbox"), Arr) && Arr->Num() >= 4)
    {
        bHasBBox = true;
        X0 = (*Arr)[0]->AsNumber();
        Y0 = (*Arr)[1]->AsNumber();
        X1 = (*Arr)[2]->AsNumber();
        Y1 = (*Arr)[3]->AsNumber();
        if (X1 < X0) { Swap(X0, X1); }
        if (Y1 < Y0) { Swap(Y0, Y1); }
    }
    if (Q->TryGetArrayField(TEXT("anchor"), Arr) && Arr->Num() >= 2)
    {
        bCircle = true;
        AnchorX = (*Arr)[0]->AsNumber();
        AnchorY = (*Arr)[1]->AsNumber();
    }
    double NumField = 0.0;
    if (Q->TryGetNumberField(TEXT("radius"), NumField)) { Radius = FMath::Clamp(NumField, 0.5, 2000.0); }
    Q->TryGetBoolField(TEXT("from_camera"), bFromCamera);

    if (Q->TryGetArrayField(TEXT("zrange"), Arr) && Arr->Num() >= 2)
    {
        bHasZ = true;
        Z0 = (*Arr)[0]->AsNumber();
        Z1 = (*Arr)[1]->AsNumber();
        if (Z1 < Z0) { Swap(Z0, Z1); }
    }

    if (Q->TryGetNumberField(TEXT("max_instances"), NumField))
    {
        MaxInstances = FMath::Clamp((int32)NumField, 100, 200000);
    }
    if (Q->TryGetNumberField(TEXT("terrain_grid"), NumField))
    {
        TerrainGrid = FMath::Clamp((int32)NumField, 8, 256);
    }

    if (Q->TryGetArrayField(TEXT("include"), Arr))
    {
        bWantInstances = false;
        bWantTerrain = false;
        bWantViewpoint = false;
        for (const TSharedPtr<FJsonValue>& V : *Arr)
        {
            const FString S = V->AsString();
            if (S == TEXT("instances")) { bWantInstances = true; }
            else if (S == TEXT("terrain")) { bWantTerrain = true; }
            else if (S == TEXT("viewpoint")) { bWantViewpoint = true; }
        }
    }

    if (!bHasBBox && !bCircle && !bFromCamera)
    {
        OutError = TEXT("query needs one of: bbox, anchor(+radius), from_camera");
        return false;
    }
    return true;
}

// ------------------------------------------------------------------ probe run

TSharedRef<FJsonObject> FNeuroMapProbe::MakeError(const FString& RequestId, const FString& Message)
{
    TSharedRef<FJsonObject> R = MakeShared<FJsonObject>();
    R->SetNumberField(TEXT("schema_version"), 1);
    R->SetStringField(TEXT("status"), TEXT("error"));
    R->SetStringField(TEXT("error"), Message);
    if (!RequestId.IsEmpty())
    {
        R->SetStringField(TEXT("request_id"), RequestId);
    }
    UE_LOG(LogNeuroMap, Warning, TEXT("probe error: %s"), *Message);
    return R;
}

// Looked up by name (registered in FNeuroMapModule::StartupModule). If a cvar
// is somehow not registered yet, default to "allow" so read-only flows keep
// working - the worst case is the op runs, never a deadlock.
bool FNeuroMapProbe::GetAllowStreaming()
{
    if (IConsoleVariable* V = IConsoleManager::Get().FindConsoleVariable(TEXT("NeuroMap.AllowStreaming")))
    {
        return V->GetInt() != 0;
    }
    return true;
}
bool FNeuroMapProbe::GetAllowSelect()
{
    if (IConsoleVariable* V = IConsoleManager::Get().FindConsoleVariable(TEXT("NeuroMap.AllowSelect")))
    {
        return V->GetInt() != 0;
    }
    return true;
}
void FNeuroMapProbe::SetAllowStreaming(bool bOn)
{
    if (IConsoleVariable* V = IConsoleManager::Get().FindConsoleVariable(TEXT("NeuroMap.AllowStreaming")))
    {
        V->Set(bOn ? TEXT("1") : TEXT("0"), ECVF_SetByConsole);
    }
}
void FNeuroMapProbe::SetAllowSelect(bool bOn)
{
    if (IConsoleVariable* V = IConsoleManager::Get().FindConsoleVariable(TEXT("NeuroMap.AllowSelect")))
    {
        V->Set(bOn ? TEXT("1") : TEXT("0"), ECVF_SetByConsole);
    }
}
bool FNeuroMapProbe::GetAllowVlmCaption()
{
    if (IConsoleVariable* V = IConsoleManager::Get().FindConsoleVariable(TEXT("NeuroMap.AllowVlmCaption")))
    {
        return V->GetInt() != 0;
    }
    return true;
}
void FNeuroMapProbe::SetAllowVlmCaption(bool bOn)
{
    if (IConsoleVariable* V = IConsoleManager::Get().FindConsoleVariable(TEXT("NeuroMap.AllowVlmCaption")))
    {
        V->Set(bOn ? TEXT("1") : TEXT("0"), ECVF_SetByConsole);
    }
}

TSharedRef<FJsonObject> FNeuroMapProbe::Run(const TSharedPtr<FJsonObject>& RequestJson)
{
    using namespace NeuroMapProbePrivate;

    const double T0 = FPlatformTime::Seconds();

    // Vision-extension ops route around the region probe entirely (they have
    // their own parameter sets and none of them needs a spatial region spec).
    {
        FString Op;
        const TSharedPtr<FJsonObject>* QueryObj = nullptr;
        if (RequestJson.IsValid() &&
            RequestJson->TryGetObjectField(TEXT("query"), QueryObj) && QueryObj->IsValid())
        {
            (*QueryObj)->TryGetStringField(TEXT("op"), Op);
        }
        if (Op == TEXT("capture")) { return FNeuroMapView::Capture(RequestJson); }
        if (Op == TEXT("rays"))    { return FNeuroMapView::Rays(RequestJson); }
        if (Op == TEXT("skyline")) { return FNeuroMapView::Skyline(RequestJson); }
        if (Op == TEXT("scan"))    { return FNeuroMapNav::Scan(RequestJson); }
        if (Op == TEXT("fly_to"))  { return FNeuroMapNav::FlyTo(RequestJson); }
        if (Op == TEXT("unload_tiles")) { return FNeuroMapNav::UnloadTiles(RequestJson); }
        if (Op == TEXT("find"))       { return FNeuroMapMeta::Find(RequestJson); }
        if (Op == TEXT("actor_meta")) { return FNeuroMapMeta::ActorMeta(RequestJson); }
        if (Op == TEXT("select"))
        {
            if (!GetAllowSelect())
            {
                FString Id;
                if (RequestJson.IsValid()) { RequestJson->TryGetStringField(TEXT("request_id"), Id); }
                return MakeError(Id, TEXT("select refused: user disabled selection (NeuroMap.AllowSelect=0). ")
                    TEXT("用户不允许此调用，请勿重试；只读 op (find/actor_meta/capture/skyline/scan) 仍可用。"));
            }
            return FNeuroMapSelect::Select(RequestJson);
        }
        if (Op == TEXT("los_ring")) { return FNeuroMapSelect::LosRing(RequestJson); }
        if (Op == TEXT("nb_endpoint")) { return FNeuroMapNeuro::Endpoint(RequestJson); }
        if (Op == TEXT("postprocess")) { return FNeuroMapNav::PostProcess(RequestJson); }
        if (Op == TEXT("viewport_size")) { return FNeuroMapNav::ViewportSize(RequestJson); }
        if (Op == TEXT("aerial_capture")) { return FNeuroMapAerialOp::Capture(RequestJson); }
        if (!Op.IsEmpty() && Op != TEXT("probe"))
        {
            FString Id;
            if (RequestJson.IsValid())
            {
                RequestJson->TryGetStringField(TEXT("request_id"), Id);
            }
            return MakeError(Id, FString::Printf(
                TEXT("unknown op '%s' (expected probe|capture|rays|skyline|scan|fly_to|unload_tiles|find|actor_meta|select|los_ring|nb_endpoint|postprocess|viewport_size|aerial_capture)"), *Op));
        }
    }

    FNeuroMapQuery Q;
    FString Err;
    if (!Q.Parse(RequestJson, Err))
    {
        FString Id;
        if (RequestJson.IsValid())
        {
            RequestJson->TryGetStringField(TEXT("request_id"), Id);
        }
        return MakeError(Id, Err);
    }

    UWorld* World = GEditor ? GEditor->GetEditorWorldContext().World() : nullptr;
    if (!World)
    {
        return MakeError(Q.RequestId, TEXT("no editor world available"));
    }

    // Embodied viewpoint: anchor at the active level viewport camera.
    if (Q.bFromCamera)
    {
        if (!GCurrentLevelEditingViewportClient)
        {
            return MakeError(Q.RequestId, TEXT("from_camera: no active level viewport"));
        }
        const FVector Loc = GCurrentLevelEditingViewportClient->GetViewLocation();
        Q.AnchorX = Loc.X / CmPerM;
        Q.AnchorY = Loc.Y / CmPerM;
        Q.bCircle = true;
        Q.bWantViewpoint = true;
    }
    if (Q.bCircle && !Q.bHasBBox)
    {
        Q.X0 = Q.AnchorX - Q.Radius;
        Q.X1 = Q.AnchorX + Q.Radius;
        Q.Y0 = Q.AnchorY - Q.Radius;
        Q.Y1 = Q.AnchorY + Q.Radius;
        Q.bHasBBox = true;
    }

    TSharedRef<FJsonObject> Response = MakeShared<FJsonObject>();
    Response->SetNumberField(TEXT("schema_version"), 1);
    Response->SetStringField(TEXT("status"), TEXT("ok"));
    Response->SetStringField(TEXT("request_id"), Q.RequestId);
    Response->SetStringField(TEXT("region_id"), Q.RegionId.IsEmpty() ? TEXT("R1") : Q.RegionId);
    Response->SetStringField(TEXT("plugin_version"), TEXT("1.2.0"));
    Response->SetStringField(TEXT("probe_utc"), FDateTime::UtcNow().ToIso8601());

    {
        TSharedRef<FJsonObject> WorldObj = MakeShared<FJsonObject>();
        FString MapName = World->GetMapName();
        MapName.RemoveFromStart(World->StreamingLevelsPrefix);
        WorldObj->SetStringField(TEXT("map"), MapName);
        WorldObj->SetStringField(TEXT("units"), TEXT("m"));
        // Wire yaw stays raw UE yaw; the encoder converts to compass bearings
        // under the map convention N=+Y, E=+X (bearing = (90 - yaw) mod 360).
        WorldObj->SetStringField(TEXT("compass"), TEXT("N=+Y,E=+X,wire_yaw=ue_raw"));
        Response->SetObjectField(TEXT("world"), WorldObj);
    }

    {
        TSharedRef<FJsonObject> RegionObj = MakeShared<FJsonObject>();
        TArray<TSharedPtr<FJsonValue>> BB;
        BB.Add(Num(R2(Q.X0))); BB.Add(Num(R2(Q.Y0)));
        BB.Add(Num(R2(Q.X1))); BB.Add(Num(R2(Q.Y1)));
        RegionObj->SetArrayField(TEXT("bbox"), BB);
        RegionObj->SetStringField(TEXT("shape"), Q.bCircle ? TEXT("circle") : TEXT("rect"));
        if (Q.bCircle)
        {
            RegionObj->SetArrayField(TEXT("anchor"), Vec2(R2(Q.AnchorX), R2(Q.AnchorY)));
            RegionObj->SetNumberField(TEXT("radius"), R2(Q.Radius));
            RegionObj->SetNumberField(TEXT("area_m2"), R2(PI * Q.Radius * Q.Radius));
        }
        else
        {
            RegionObj->SetNumberField(TEXT("area_m2"), R2((Q.X1 - Q.X0) * (Q.Y1 - Q.Y0)));
        }
        if (Q.bHasZ)
        {
            RegionObj->SetArrayField(TEXT("zrange"), Vec2(R2(Q.Z0), R2(Q.Z1)));
        }
        Response->SetObjectField(TEXT("region"), RegionObj);
    }

    if (Q.bWantInstances)
    {
        SampleInstances(World, Q, Response);
    }
    if (Q.bWantTerrain)
    {
        SampleTerrain(World, Q, Response);
    }
    if (Q.bWantViewpoint)
    {
        SampleViewpoint(Response);
    }

    {
        TSharedRef<FJsonObject> Timings = MakeShared<FJsonObject>();
        Timings->SetNumberField(TEXT("probe_ms"), R1((FPlatformTime::Seconds() - T0) * 1000.0));
        Response->SetObjectField(TEXT("timings"), Timings);
    }
    return Response;
}

// ------------------------------------------------------------------ instances

void FNeuroMapProbe::SampleInstances(UWorld* World, const FNeuroMapQuery& Q, const TSharedRef<FJsonObject>& Response)
{
    using namespace NeuroMapProbePrivate;

    const double X0cm = Q.X0 * CmPerM, Y0cm = Q.Y0 * CmPerM;
    const double X1cm = Q.X1 * CmPerM, Y1cm = Q.Y1 * CmPerM;
    const double RadiusCmSq = (Q.Radius * CmPerM) * (Q.Radius * CmPerM);
    const double AnchorXcm = Q.AnchorX * CmPerM, AnchorYcm = Q.AnchorY * CmPerM;
    const double RegionArea2D = (X1cm - X0cm) * (Y1cm - Y0cm);

    auto InRegion2D = [&](double Xcm, double Ycm) -> bool
    {
        if (Xcm < X0cm || Xcm > X1cm || Ycm < Y0cm || Ycm > Y1cm)
        {
            return false;
        }
        if (Q.bCircle)
        {
            const double DX = Xcm - AnchorXcm, DY = Ycm - AnchorYcm;
            return (DX * DX + DY * DY) <= RadiusCmSq;
        }
        return true;
    };

    auto PassZ = [&](double ZMinCm, double ZMaxCm) -> bool
    {
        if (!Q.bHasZ)
        {
            return true;
        }
        return (ZMaxCm >= Q.Z0 * CmPerM) && (ZMinCm <= Q.Z1 * CmPerM);
    };

    TMap<FString, FGroup> Groups;
    int32 TotalRows = 0;
    int32 SkippedShells = 0;
    double ObsMinZ = TNumericLimits<double>::Max();
    double ObsMaxZ = -TNumericLimits<double>::Max();

    // WorldBox in cm; MeshSizeCm = unscaled local dims; ScaledSizeCm = object dims.
    auto AddRow = [&](const FString& AssetPath, const FString& ClassLabel,
                      const FVector& MeshSizeCm, const FBox& WorldBox,
                      double YawDeg, const FVector& ScaledSizeCm)
    {
        const FVector Center = WorldBox.GetCenter();
        if (!InRegion2D(Center.X, Center.Y) || !PassZ(WorldBox.Min.Z, WorldBox.Max.Z))
        {
            return;
        }
        // Environment shells (sky spheres, ocean planes): their AABB swallows
        // the whole region and their footprint dwarfs it. Not scene content.
        const double BoxArea = (double)(WorldBox.Max.X - WorldBox.Min.X) * (double)(WorldBox.Max.Y - WorldBox.Min.Y);
        const bool bCoversRegion =
            WorldBox.Min.X <= X0cm && WorldBox.Max.X >= X1cm &&
            WorldBox.Min.Y <= Y0cm && WorldBox.Max.Y >= Y1cm;
        if (bCoversRegion && BoxArea > RegionArea2D * 4.0)
        {
            SkippedShells++;
            return;
        }

        const FString Key = ClassLabel + TEXT("|") + AssetPath;
        FGroup* G = Groups.Find(Key);
        if (!G)
        {
            FGroup NewG;
            NewG.AssetPath = AssetPath;
            // ClassLabel is the caller's own record of WHAT it passed: only the
            // blueprint branch hands AddRow a UClass path, every other call site
            // passes a mesh asset path. So it is the exact "_C" discriminator.
            NewG.ShortName = (ClassLabel == TEXT("Blueprint"))
                ? ClassShortNameFromPath(AssetPath)
                : ShortNameFromPath(AssetPath);
            NewG.ClassLabel = ClassLabel;
            NewG.MeshSizeM = MeshSizeCm / CmPerM;
            G = &Groups.Add(Key, NewG);
        }
        G->NTotal++;
        TotalRows++;

        FInstanceRow Row;
        Row.X = R2(Center.X / CmPerM);
        Row.Y = R2(Center.Y / CmPerM);
        Row.ZBottom = R2(WorldBox.Min.Z / CmPerM);
        Row.Yaw = R1(FRotator::ClampAxis(YawDeg));
        Row.SX = R2(ScaledSizeCm.X / CmPerM);
        Row.SY = R2(ScaledSizeCm.Y / CmPerM);
        Row.SZ = R2(ScaledSizeCm.Z / CmPerM);
        G->Rows.Add(Row);

        ObsMinZ = FMath::Min(ObsMinZ, (double)WorldBox.Min.Z / CmPerM);
        ObsMaxZ = FMath::Max(ObsMaxZ, (double)WorldBox.Max.Z / CmPerM);
    };

    for (TActorIterator<AActor> It(World); It; ++It)
    {
        AActor* A = *It;
        if (NeuroMapIsInvalid(A) || A->IsTemplate() || A->IsEditorOnly())
        {
            continue;
        }
        if (A->IsHiddenEd())
        {
            continue;
        }

        const bool bFoliageOwner = A->IsA(AInstancedFoliageActor::StaticClass());

        // Pass 1: instanced meshes (foliage / ISM / HISM), always per-instance.
        TInlineComponentArray<UInstancedStaticMeshComponent*> ISMCs(A);
        for (UInstancedStaticMeshComponent* ISMC : ISMCs)
        {
            if (!ISMC || ISMC->IsEditorOnly() || !ISMC->GetStaticMesh())
            {
                continue;
            }
            UStaticMesh* Mesh = ISMC->GetStaticMesh();
            const FBox LocalBox = Mesh->GetBoundingBox();
            const FString AssetPath = Mesh->GetPathName();
            const FString Label = bFoliageOwner ? TEXT("Foliage") : TEXT("ISM");
            const int32 N = ISMC->GetInstanceCount();
            for (int32 i = 0; i < N; ++i)
            {
                FTransform T;
                if (!ISMC->GetInstanceTransform(i, T, /*bWorldSpace*/ true))
                {
                    continue;
                }
                const FBox WorldBox = LocalBox.TransformBy(T);
                const FVector ScaledSize = LocalBox.GetSize() * T.GetScale3D().GetAbs();
                AddRow(AssetPath, Label, LocalBox.GetSize(), WorldBox, T.Rotator().Yaw, ScaledSize);
            }
        }
        if (bFoliageOwner)
        {
            continue;
        }

        const bool bIsBP = (A->GetClass()->ClassGeneratedBy != nullptr);

        TInlineComponentArray<UStaticMeshComponent*> SMCs(A);
        TInlineComponentArray<USkeletalMeshComponent*> SkelMCs(A);

        if (bIsBP)
        {
            // One aggregate instance per blueprint actor: a lamp BP with three
            // meshes reads as one object. ISMCs inside the BP were already
            // emitted per-instance above and are excluded here.
            FBox Combined(ForceInit);
            int32 ValidComps = 0;
            for (UStaticMeshComponent* C : SMCs)
            {
                if (!C || C->IsA<UInstancedStaticMeshComponent>() || C->IsEditorOnly() || !C->GetStaticMesh())
                {
                    continue;
                }
                Combined += C->Bounds.GetBox();
                ValidComps++;
            }
            for (USkeletalMeshComponent* C : SkelMCs)
            {
                if (!C || C->IsEditorOnly() || !NeuroMapGetSkeletalMesh(C))
                {
                    continue;
                }
                Combined += C->Bounds.GetBox();
                ValidComps++;
            }
            if (ValidComps > 0 && Combined.IsValid)
            {
                // Approximate object dims: world corners into actor frame.
                const FTransform ActorT = A->GetActorTransform();
                FBox LocalApprox(ForceInit);
                for (int32 c = 0; c < 8; ++c)
                {
                    const FVector Corner(
                        (c & 1) ? Combined.Max.X : Combined.Min.X,
                        (c & 2) ? Combined.Max.Y : Combined.Min.Y,
                        (c & 4) ? Combined.Max.Z : Combined.Min.Z);
                    LocalApprox += ActorT.InverseTransformPosition(Corner);
                }
                const FVector LocalSize = LocalApprox.GetSize() * ActorT.GetScale3D().GetAbs();
                AddRow(A->GetClass()->GetPathName(), TEXT("Blueprint"),
                       LocalSize, Combined, A->GetActorRotation().Yaw, LocalSize);
            }
        }
        else
        {
            for (UStaticMeshComponent* C : SMCs)
            {
                if (!C || C->IsA<UInstancedStaticMeshComponent>() || C->IsEditorOnly() || !C->GetStaticMesh())
                {
                    continue;
                }
                UStaticMesh* Mesh = C->GetStaticMesh();
                const FBox LocalBox = Mesh->GetBoundingBox();
                const FTransform T = C->GetComponentTransform();
                const FVector ScaledSize = LocalBox.GetSize() * T.GetScale3D().GetAbs();
                AddRow(Mesh->GetPathName(), TEXT("StaticMesh"),
                       LocalBox.GetSize(), C->Bounds.GetBox(), T.Rotator().Yaw, ScaledSize);
            }
            for (USkeletalMeshComponent* C : SkelMCs)
            {
                if (!C || C->IsEditorOnly() || !NeuroMapGetSkeletalMesh(C))
                {
                    continue;
                }
                const FBox WorldBox = C->Bounds.GetBox();
                AddRow(NeuroMapGetSkeletalMesh(C)->GetPathName(), TEXT("SkeletalMesh"),
                       WorldBox.GetSize(), WorldBox,
                       C->GetComponentTransform().Rotator().Yaw, WorldBox.GetSize());
            }
        }
    }

    // Cap: deterministic stride subsample per group; NTotal stays truthful so
    // count stays a measured quantity while pose-derived stats degrade to "~".
    double SampleFraction = 1.0;
    bool bTruncated = false;
    if (TotalRows > Q.MaxInstances)
    {
        bTruncated = true;
        SampleFraction = (double)Q.MaxInstances / (double)TotalRows;
        for (TPair<FString, FGroup>& Pair : Groups)
        {
            TArray<FInstanceRow>& Rows = Pair.Value.Rows;
            const int32 TargetN = FMath::Max(1, (int32)FMath::RoundToInt(Rows.Num() * SampleFraction));
            if (TargetN >= Rows.Num())
            {
                continue;
            }
            TArray<FInstanceRow> Kept;
            Kept.Reserve(TargetN);
            const double Stride = (double)Rows.Num() / (double)TargetN;
            for (int32 k = 0; k < TargetN; ++k)
            {
                Kept.Add(Rows[FMath::Min((int32)(k * Stride), Rows.Num() - 1)]);
            }
            Rows = MoveTemp(Kept);
        }
    }

    // Sort groups by true count, largest first.
    TArray<const FGroup*> Sorted;
    Sorted.Reserve(Groups.Num());
    for (const TPair<FString, FGroup>& Pair : Groups)
    {
        Sorted.Add(&Pair.Value);
    }
    Sorted.Sort([](const FGroup& L, const FGroup& R) { return L.NTotal > R.NTotal; });

    TArray<TSharedPtr<FJsonValue>> GroupsArr;
    for (const FGroup* G : Sorted)
    {
        TSharedRef<FJsonObject> GObj = MakeShared<FJsonObject>();
        GObj->SetStringField(TEXT("asset"), G->AssetPath);
        GObj->SetStringField(TEXT("short"), G->ShortName);
        GObj->SetStringField(TEXT("class"), G->ClassLabel);
        {
            TArray<TSharedPtr<FJsonValue>> MS;
            MS.Add(Num(R2(G->MeshSizeM.X)));
            MS.Add(Num(R2(G->MeshSizeM.Y)));
            MS.Add(Num(R2(G->MeshSizeM.Z)));
            GObj->SetArrayField(TEXT("mesh_size"), MS);
        }
        GObj->SetNumberField(TEXT("n"), G->NTotal);
        TArray<TSharedPtr<FJsonValue>> RowsArr;
        RowsArr.Reserve(G->Rows.Num());
        for (const FInstanceRow& Row : G->Rows)
        {
            TArray<TSharedPtr<FJsonValue>> R;
            R.Add(Num(Row.X)); R.Add(Num(Row.Y)); R.Add(Num(Row.ZBottom));
            R.Add(Num(Row.Yaw));
            R.Add(Num(Row.SX)); R.Add(Num(Row.SY)); R.Add(Num(Row.SZ));
            RowsArr.Add(MakeShared<FJsonValueArray>(R));
        }
        GObj->SetArrayField(TEXT("instances"), RowsArr);
        GroupsArr.Add(MakeShared<FJsonValueObject>(GObj));
    }

    Response->SetNumberField(TEXT("total_instances"), TotalRows);
    Response->SetBoolField(TEXT("truncated"), bTruncated);
    Response->SetNumberField(TEXT("sample_fraction"), SampleFraction);
    if (SkippedShells > 0)
    {
        Response->SetNumberField(TEXT("skipped_shells"), SkippedShells);
    }
    if (TotalRows > 0)
    {
        Response->SetArrayField(TEXT("z_observed"), NeuroMapProbePrivate::Vec2(R2(ObsMinZ), R2(ObsMaxZ)));
    }
    Response->SetArrayField(TEXT("groups"), GroupsArr);
}

// -------------------------------------------------------------------- terrain

void FNeuroMapProbe::SampleTerrain(UWorld* World, const FNeuroMapQuery& Q, const TSharedRef<FJsonObject>& Response)
{
    using namespace NeuroMapProbePrivate;

    TSharedRef<FJsonObject> Terrain = MakeShared<FJsonObject>();

    TArray<FProxyEntry> Proxies;

    const double X0cm = Q.X0 * CmPerM, Y0cm = Q.Y0 * CmPerM;
    const double X1cm = Q.X1 * CmPerM, Y1cm = Q.Y1 * CmPerM;

    for (TActorIterator<ALandscapeProxy> It(World); It; ++It)
    {
        ALandscapeProxy* P = *It;
        if (NeuroMapIsInvalid(P))
        {
            continue;
        }
        const FBox B = P->GetComponentsBoundingBox(true);
        if (B.Max.X < X0cm || B.Min.X > X1cm || B.Max.Y < Y0cm || B.Min.Y > Y1cm)
        {
            continue;
        }
        Proxies.Add({ P, B });
    }

    if (Proxies.Num() == 0)
    {
        Terrain->SetBoolField(TEXT("present"), false);
        Response->SetObjectField(TEXT("terrain"), Terrain);
        return;
    }

    const double W = Q.X1 - Q.X0;
    const double H = Q.Y1 - Q.Y0;
    const double Cell = FMath::Max(FMath::Max(W, H) / (double)Q.TerrainGrid, 0.25);
    const int32 NCols = FMath::Clamp((int32)FMath::FloorToInt(W / Cell) + 1, 2, Q.TerrainGrid + 1);
    const int32 NRows = FMath::Clamp((int32)FMath::FloorToInt(H / Cell) + 1, 2, Q.TerrainGrid + 1);

    double ZMin = TNumericLimits<double>::Max();
    double ZMax = -TNumericLimits<double>::Max();
    int32 ValidCount = 0;

    TArray<TSharedPtr<FJsonValue>> RowsArr;
    RowsArr.Reserve(NRows);
    for (int32 r = 0; r < NRows; ++r)
    {
        const double Ycm = (Q.Y0 + r * Cell) * CmPerM;
        TArray<TSharedPtr<FJsonValue>> ColArr;
        ColArr.Reserve(NCols);
        for (int32 c = 0; c < NCols; ++c)
        {
            const double Xcm = (Q.X0 + c * Cell) * CmPerM;
            bool bGot = false;
            for (const FProxyEntry& E : Proxies)
            {
                if (Xcm < E.Bounds.Min.X || Xcm > E.Bounds.Max.X ||
                    Ycm < E.Bounds.Min.Y || Ycm > E.Bounds.Max.Y)
                {
                    continue;
                }
                const TOptional<float> Height = E.Proxy->GetHeightAtLocation(FVector(Xcm, Ycm, 0.0f));
                if (Height.IsSet())
                {
                    const double Hm = R2(Height.GetValue() / CmPerM);
                    ColArr.Add(Num(Hm));
                    ZMin = FMath::Min(ZMin, Hm);
                    ZMax = FMath::Max(ZMax, Hm);
                    ValidCount++;
                    bGot = true;
                    break;
                }
            }
            if (!bGot)
            {
                ColArr.Add(MakeShared<FJsonValueNull>());
            }
        }
        RowsArr.Add(MakeShared<FJsonValueArray>(ColArr));
    }

    Terrain->SetBoolField(TEXT("present"), true);
    Terrain->SetArrayField(TEXT("origin"), Vec2(R2(Q.X0), R2(Q.Y0)));
    Terrain->SetNumberField(TEXT("cell"), R2(Cell));
    Terrain->SetNumberField(TEXT("ncols"), NCols);
    Terrain->SetNumberField(TEXT("nrows"), NRows);
    Terrain->SetArrayField(TEXT("heights"), RowsArr);
    if (ValidCount > 0)
    {
        Terrain->SetNumberField(TEXT("z_min"), ZMin);
        Terrain->SetNumberField(TEXT("z_max"), ZMax);
    }
    Terrain->SetNumberField(TEXT("valid_fraction"), R2((double)ValidCount / (double)(NCols * NRows)));

    // Per-pixel terrain SEMANTICS (2026-08-05): the heightmap above only says
    // "is this terrain and how high". What the artist actually painted (grass /
    // snow / rock / sand / water ...) lives in the Landscape LAYERS -- named
    // weightmaps the artist brushed per-tile. A shot's terrain meaning is the
    // *distribution* of these layers across its frame, NOT a single label, so
    // we expose the layer roster + per-proxy component-level allocation here.
    // The Python side / hitproxy analysis turns this into per-shot subjects the
    // same way mesh actors already become subjects (one per layer, with pixel
    // share). See the terrain-layer notes in research/vector-atlas-benchmark.
    //
    // Why C++ and not the aapf Python bridge: LegacyEditor's Python bindings do not
    // expose ALandscapeProxy::GetLandscapeInfo(), so the layer roster is simply
    // unreachable from Python (verified 2026-08-05 on Heightmap_x2_y3_4_5).
    // C++ reaches it directly via the stock UE4.27 Landscape API that
    // LandscapeProxy.h / LandscapeInfo.h ship.
    CollectTerrainLayers(Proxies, Terrain);

    Response->SetObjectField(TEXT("terrain"), Terrain);
}

// ---------------------------------------------------------------- terrain layers
//
// Extract the artist-defined Landscape layer roster for each loaded
// ALandscapeProxy in the query region and attach it as terrain.layers.
//
// Data path (stock UE4.27, confirmed against
//   Engine/Source/Runtime/Landscape/Classes/LandscapeInfo.h):
//   ALandscapeProxy::GetLandscapeInfo()  -> ULandscapeInfo*
//   ULandscapeInfo::Layers               -> TArray<FLandscapeInfoLayerSettings>
//   FLandscapeInfoLayerSettings::GetLayerName() / .LayerName  -> FName
//   ULandscapeInfo::ForAllLandscapeComponents(Fn)
//   ULandscapeComponent::GetWeightmapLayerAllocations() -> per-component which
//       layer is painted into which weightmap texture channel (ground truth for
//       "is this layer even present on this component").
//
// Output shape (terrain.layers):
//   [
//     { "proxy": "<actor name>", "class": "LandscapeStreamingProxy",
//       "material": "<material path or null>",
//       "components": <int>,
//       "layer_names": ["Grass","Rock",...],          // union for this proxy
//       "layers": [ { "name":"Grass", "components": <int painted> }, ... ]
//     }, ...
//   ]
// A layer with components==0 means the layer exists in the material but no
// component in THIS proxy carries painted weight for it -- useful to tell
// "defined but unused here" from "not defined at all".
void NeuroMapProbePrivate::CollectTerrainLayers(
    const TArray<FProxyEntry>& Proxies,
    const TSharedRef<FJsonObject>& Terrain)
{

    TArray<TSharedPtr<FJsonValue>> ProxiesArr;
    for (const auto& E : Proxies)
    {
        ALandscapeProxy* P = E.Proxy;
        if (!P)
        {
            continue;
        }

        TSharedRef<FJsonObject> PObj = MakeShared<FJsonObject>();
        PObj->SetStringField(TEXT("proxy"), P->GetName());
        PObj->SetStringField(TEXT("class"), P->GetClass()->GetName());

        // The landscape material (artist-facing; per-tile on WLarge_N, e.g.
        // /Game/PreviewMap/WLarge_N/LandMat/.../Mat_x2_y3_4_5). NULL when the
        // proxy has no material assigned -- still worth reporting so the
        // consumer can tell "terrain with no material" from "no terrain".
        if (UMaterialInterface* Mat = P->GetLandscapeMaterial())
        {
            PObj->SetStringField(TEXT("material"), Mat->GetPathName());
        }
        else
        {
            PObj->SetBoolField(TEXT("material_none"), true);
        }

        ULandscapeInfo* Info = P->GetLandscapeInfo();
        if (!Info)
        {
            // Streaming proxies freshly loaded may not have their info wired
            // up yet (CreateLandscapeInfo has not run). Report the gap
            // explicitly rather than emitting an empty layer list that reads
            // as "this terrain has no layers".
            PObj->SetBoolField(TEXT("info_unavailable"), true);
            PObj->SetArrayField(TEXT("layer_names"), TArray<TSharedPtr<FJsonValue>>());
            PObj->SetArrayField(TEXT("layers"), TArray<TSharedPtr<FJsonValue>>());
            ProxiesArr.Add(MakeShared<FJsonValueObject>(PObj));
            continue;
        }

        // 1) The authoritative layer roster: every layer the artist defined
        //    for this landscape, in material order. FLandscapeInfoLayerSettings
        //    is WITH_EDITORONLY_DATA, but GetLayerName() is a plain
        //    LANDSCAPE_API accessor that works in editor builds (which is the
        //    only place this probe runs).
        TArray<FString> LayerNames;
        TMap<FString, int32> PaintedComponentCount;
        for (const FLandscapeInfoLayerSettings& S : Info->Layers)
        {
            const FName LN = S.GetLayerName();
            if (LN.IsNone())
            {
                continue;
            }
            const FString NameStr = LN.ToString();
            LayerNames.AddUnique(NameStr);
            PaintedComponentCount.Add(NameStr, 0);
        }

        // 2) Per-component allocation: which layers actually carry painted
        //    weight on each ULandscapeComponent. This is the ground truth that
        //    lets a consumer say "this component is grass+rock, that one is
        //    pure snow" without sampling the weightmap pixel by pixel.
        int32 ComponentCount = 0;
        Info->ForAllLandscapeComponents([&](ULandscapeComponent* Comp)
        {
            if (!Comp)
            {
                return;
            }
            ++ComponentCount;
            for (const FWeightmapLayerAllocationInfo& Alloc :
                 Comp->GetWeightmapLayerAllocations())
            {
                if (!Alloc.IsAllocated() || !Alloc.LayerInfo)
                {
                    continue;
                }
                const FName LN = NeuroMapLandscapeLayerName(Alloc.LayerInfo);
                if (LN.IsNone())
                {
                    continue;
                }
                const FString NameStr = LN.ToString();
                if (int32* Cnt = PaintedComponentCount.Find(NameStr))
                {
                    ++*Cnt;
                }
                else
                {
                    // A painted layer not in Info->Layers (e.g. a layer added
                    // after the info cached its roster). Record it so the
                    // union stays truthful.
                    LayerNames.AddUnique(NameStr);
                    PaintedComponentCount.Add(NameStr, 1);
                }
            }
        });
        PObj->SetNumberField(TEXT("components"), ComponentCount);

        // layer_names: stable union, sorted for determinism (TArray::AddUnique
        // preserves first-seen order, which is material order -- keep that, it
        // matches how the artist stacked them).
        TArray<TSharedPtr<FJsonValue>> NamesArr;
        for (const FString& N : LayerNames)
        {
            NamesArr.Add(MakeShared<FJsonValueString>(N));
        }
        PObj->SetArrayField(TEXT("layer_names"), NamesArr);

        // layers: per-layer painted-component count (component-level granularity
        // ~63m; per-pixel weightmap sampling is a follow-on once this proves
        // its worth in retrieval -- see terrain-layers-design.md §4).
        TArray<TSharedPtr<FJsonValue>> LayersArr;
        for (const FString& N : LayerNames)
        {
            TSharedRef<FJsonObject> LObj = MakeShared<FJsonObject>();
            LObj->SetStringField(TEXT("name"), N);
            const int32* Cnt = PaintedComponentCount.Find(N);
            LObj->SetNumberField(TEXT("components"), Cnt ? *Cnt : 0);
            LayersArr.Add(MakeShared<FJsonValueObject>(LObj));
        }
        PObj->SetArrayField(TEXT("layers"), LayersArr);

        ProxiesArr.Add(MakeShared<FJsonValueObject>(PObj));
    }

    Terrain->SetArrayField(TEXT("layers"), ProxiesArr);
}

// ------------------------------------------------------------------ viewpoint

void FNeuroMapProbe::SampleViewpoint(const TSharedRef<FJsonObject>& Response)
{
    using namespace NeuroMapProbePrivate;

    if (!GCurrentLevelEditingViewportClient)
    {
        return;
    }
    const FVector Loc = GCurrentLevelEditingViewportClient->GetViewLocation();
    const FRotator Rot = GCurrentLevelEditingViewportClient->GetViewRotation();

    TSharedRef<FJsonObject> VP = MakeShared<FJsonObject>();
    TArray<TSharedPtr<FJsonValue>> Pos;
    Pos.Add(Num(R2(Loc.X / CmPerM)));
    Pos.Add(Num(R2(Loc.Y / CmPerM)));
    Pos.Add(Num(R2(Loc.Z / CmPerM)));
    VP->SetArrayField(TEXT("pos"), Pos);
    VP->SetNumberField(TEXT("yaw"), R1(FRotator::ClampAxis(Rot.Yaw)));
    VP->SetNumberField(TEXT("pitch"), R1(Rot.Pitch));
    Response->SetObjectField(TEXT("viewpoint"), VP);
}
