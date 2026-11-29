// FNeuroMapView implementation. See NeuroMapView.h for the op contracts and
// docs/probe_contract.md for the wire schema.

#include "Scene/NeuroMapView.h"
#include "NeuroMapCoreCompat.h"
#include "NeuroMapCaptureCompat.h"
#include "NeuroMap.h"
#include "Scene/NeuroMapProbe.h"
#include "NeuroMapHitProxyAnalysis.h"
#include "NeuroMapCaptureQuality.h"

#include "Editor.h"
#include "EngineUtils.h"
#include "LevelEditorViewport.h"
#include "UnrealClient.h"
#include "Engine/Level.h"
#include "Engine/World.h"
#include "Misc/PackageName.h"
#include "Engine/SceneCapture2D.h"
#include "Engine/TextureRenderTarget2D.h"
#include "Engine/StaticMesh.h"
#include "Engine/SkeletalMesh.h"
#include "Components/SceneCaptureComponent2D.h"
#include "Components/StaticMeshComponent.h"
#include "Components/InstancedStaticMeshComponent.h"
#include "Components/SkeletalMeshComponent.h"
#include "InstancedFoliageActor.h"
#include "LandscapeProxy.h"
#include "TextureResource.h"
#include "ImageUtils.h"
#include "Engine/Engine.h"
#include "Materials/Material.h"
#include "Engine/Selection.h"
#include "Engine/EngineBaseTypes.h"
#include "ShowFlags.h"
#include "CollisionQueryParams.h"
#include "DrawDebugHelpers.h"
#include "Slate/SceneViewport.h"
#include "Misc/FileHelper.h"
#include "Misc/Paths.h"
#include "HAL/FileManager.h"
#include "Dom/JsonValue.h"

namespace NeuroMapViewPrivate
{
    constexpr double CmPerM = 100.0;
    constexpr int32 MaxRayCount = 32768;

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

    static bool GetVec3Meters(const TSharedPtr<FJsonObject>& Obj, const TCHAR* Field, FVector& OutCm)
    {
        const TArray<TSharedPtr<FJsonValue>>* Arr = nullptr;
        if (Obj.IsValid() && Obj->TryGetArrayField(Field, Arr) && Arr->Num() >= 3)
        {
            OutCm = FVector(
                (*Arr)[0]->AsNumber() * CmPerM,
                (*Arr)[1]->AsNumber() * CmPerM,
                (*Arr)[2]->AsNumber() * CmPerM);
            return true;
        }
        return false;
    }

    // Hit attribution mirrors the probe's grouping so the Python side can map
    // hits back onto GSDL subjects (asset short name / blueprint short / terrain).
    static void DescribeHit(const FHitResult& Hit, const TSharedRef<FJsonObject>& Obj)
    {
        AActor* A = Hit.GetActor();
        UPrimitiveComponent* C = Hit.GetComponent();
        FString Short, ClassLabel;

        if (A && A->IsA<ALandscapeProxy>())
        {
            Short = TEXT("terrain");
            ClassLabel = TEXT("Landscape");
        }
        else if (UInstancedStaticMeshComponent* ISMC = Cast<UInstancedStaticMeshComponent>(C))
        {
            if (ISMC->GetStaticMesh())
            {
                Short = ShortNameFromPath(ISMC->GetStaticMesh()->GetPathName());
            }
            ClassLabel = (A && A->IsA(AInstancedFoliageActor::StaticClass())) ? TEXT("Foliage") : TEXT("ISM");
            if (Hit.Item >= 0)
            {
                Obj->SetNumberField(TEXT("item"), Hit.Item);
            }
        }
        else if (UStaticMeshComponent* SMC = Cast<UStaticMeshComponent>(C))
        {
            if (SMC->GetStaticMesh())
            {
                Short = ShortNameFromPath(SMC->GetStaticMesh()->GetPathName());
            }
            ClassLabel = (A && A->GetClass()->ClassGeneratedBy) ? TEXT("Blueprint") : TEXT("StaticMesh");
        }
        else if (USkeletalMeshComponent* SK = Cast<USkeletalMeshComponent>(C))
        {
            if (NeuroMapGetSkeletalMesh(SK))
            {
                Short = ShortNameFromPath(
                    NeuroMapGetSkeletalMesh(SK)->GetPathName());
            }
            ClassLabel = TEXT("SkeletalMesh");
        }
        else
        {
            ClassLabel = C ? C->GetClass()->GetName() : TEXT("unknown");
        }

        if (A)
        {
            Obj->SetStringField(TEXT("actor"), A->GetActorLabel());
            if (A->GetClass()->ClassGeneratedBy)
            {
                // aggregate name the probe uses for the whole blueprint actor
                Obj->SetStringField(TEXT("bp_short"), ClassShortNameFromPath(A->GetClass()->GetPathName()));
            }
        }
        if (Short.IsEmpty() && A)
        {
            Short = A->GetActorLabel();
        }
        Obj->SetStringField(TEXT("short"), Short);
        Obj->SetStringField(TEXT("class"), ClassLabel);
    }

    // ------------------------------------------------------------------ xray
    // See-through-walls capture: hide the geometry BETWEEN the camera and a
    // reveal target, film, restore. The target is the point the caller wants
    // to see (an enclosed chest); occluders are found by tracing camera->target
    // (bounds centre + 8 corners for robustness) and taking every blocking hit
    // in front of it. Landscape is never hidden (hiding a whole terrain proxy
    // is too blunt) and the target's own actors are kept.

    static FString OccluderName(AActor* A)
    {
        if (!A) { return TEXT("?"); }
        TInlineComponentArray<UStaticMeshComponent*> SMCs(A);
        for (UStaticMeshComponent* C : SMCs)
        {
            if (C && !C->IsA<UInstancedStaticMeshComponent>() && C->GetStaticMesh())
            {
                return ShortNameFromPath(C->GetStaticMesh()->GetPathName());
            }
        }
        return A->GetActorLabel();
    }

    // Reveal targets (cm) + the keep set (never hidden). Explicit xray_target
    // (+ optional xray_bound = full size in m) wins; otherwise the current
    // editor selection supplies both. Returns false = xray asked for but no
    // target resolvable (nothing selected, no explicit point).
    static bool GatherXrayTargets(const TSharedPtr<FJsonObject>& Q,
        TArray<FVector>& OutTargetsCm, TSet<AActor*>& OutKeep, FString& OutWhat)
    {
        auto AddBox = [&OutTargetsCm](const FVector& CenterCm, const FVector& ExtentCm)
        {
            OutTargetsCm.Add(CenterCm);
            if (!ExtentCm.IsNearlyZero())
            {
                for (int32 sx = -1; sx <= 1; sx += 2)
                for (int32 sy = -1; sy <= 1; sy += 2)
                for (int32 sz = -1; sz <= 1; sz += 2)
                {
                    OutTargetsCm.Add(CenterCm + FVector(sx * ExtentCm.X,
                                                        sy * ExtentCm.Y,
                                                        sz * ExtentCm.Z));
                }
            }
        };

        FVector TargetCm;
        if (GetVec3Meters(Q, TEXT("xray_target"), TargetCm))
        {
            FVector SizeCm = FVector::ZeroVector;
            GetVec3Meters(Q, TEXT("xray_bound"), SizeCm);   // full size -> half extent
            AddBox(TargetCm, SizeCm * 0.5);
            // resolve any keep-by-name actors (the reveal target itself)
            const TArray<TSharedPtr<FJsonValue>>* KeepArr = nullptr;
            if (Q->TryGetArrayField(TEXT("xray_keep"), KeepArr) && GEditor)
            {
                TSet<FString> Wanted;
                for (const TSharedPtr<FJsonValue>& V : *KeepArr)
                {
                    if (V.IsValid() && !V->AsString().IsEmpty())
                    {
                        Wanted.Add(V->AsString().ToLower());
                    }
                }
                if (Wanted.Num() > 0)
                {
                    if (UWorld* W = GEditor->GetEditorWorldContext().World())
                    {
                        for (TActorIterator<AActor> It(W); It; ++It)
                        {
                            if (*It && Wanted.Contains(It->GetName().ToLower()))
                            {
                                OutKeep.Add(*It);
                            }
                        }
                    }
                }
            }
            OutWhat = TEXT("point");
            return true;
        }

        // fall back to the editor selection: reveal what the user (or a prior
        // focus_on_asset / select_actors) is pointing at.
        if (GEditor)
        {
            for (FSelectionIterator It(GEditor->GetSelectedActorIterator()); It; ++It)
            {
                if (AActor* A = Cast<AActor>(*It))
                {
                    const FBox Box = A->GetComponentsBoundingBox(true, true);
                    if (Box.IsValid)
                    {
                        AddBox(Box.GetCenter(), Box.GetExtent());
                    }
                    else
                    {
                        OutTargetsCm.Add(A->GetActorLocation());
                    }
                    OutKeep.Add(A);
                }
            }
        }
        if (OutTargetsCm.Num() > 0)
        {
            OutWhat = TEXT("selection");
            return true;
        }
        return false;
    }

    // Strip the non-deterministic post effects for an encoding-grade frame.
    // Returns void; the caller saves EngineShowFlags first and restores it.
    static void ApplyCanonicalShowFlags(FEngineShowFlags& F)
    {
        F.SetFog(false);              // exponential height fog (the cave killer)
        F.SetVolumetricFog(false);
        F.SetBloom(false);
        F.SetDepthOfField(false);
        F.SetVignette(false);
        F.SetLensFlares(false);
        F.SetSceneColorFringe(false);
        F.SetGrain(false);
        F.SetMotionBlur(false);
        F.SetEyeAdaptation(false);   // lock exposure (no auto brighten/darken)
    }

    // Every blocking actor on the segments camera->targets, minus the keep set
    // and Landscape. bOutCapped = we stopped at MaxHide (more may exist).
    static void CollectOccluders(UWorld* World, const FVector& CamCm,
        const TArray<FVector>& TargetsCm, const TSet<AActor*>& Keep,
        int32 MaxHide, TArray<AActor*>& OutActors, bool& bOutCapped)
    {
        bOutCapped = false;
        FCollisionQueryParams P(TEXT("NeuroMapXray"), /*bTraceComplex*/ false);
        for (AActor* K : Keep) { if (K) { P.AddIgnoredActor(K); } }
        TSet<AActor*> Seen;
        for (const FVector& T : TargetsCm)
        {
            TArray<FHitResult> Hits;
            World->LineTraceMultiByChannel(Hits, CamCm, T, ECC_Visibility, P);
            for (const FHitResult& H : Hits)
            {
                AActor* A = H.GetActor();
                if (!A || Keep.Contains(A) || Seen.Contains(A)) { continue; }
                if (A->IsA<ALandscapeProxy>() || A->IsEditorOnly()) { continue; }
                Seen.Add(A);
                OutActors.Add(A);
                if (OutActors.Num() >= MaxHide) { bOutCapped = true; return; }
            }
        }
    }
}

// -------------------------------------------------------------------- capture

TSharedRef<FJsonObject> FNeuroMapView::Capture(const TSharedPtr<FJsonObject>& RequestJson)
{
    using namespace NeuroMapViewPrivate;

    const FString ReqId = RequestIdOf(RequestJson);
    TSharedPtr<FJsonObject> Q = QueryOf(RequestJson);
    if (!Q.IsValid())
    {
        return FNeuroMapProbe::MakeError(ReqId, TEXT("capture: missing 'query' object"));
    }
    UWorld* World = GEditor ? GEditor->GetEditorWorldContext().World() : nullptr;
    if (!World)
    {
        return FNeuroMapProbe::MakeError(ReqId, TEXT("capture: no editor world available"));
    }

    TArray<FColor> Bitmap;
    int32 W = 0, H = 0;
    FVector CamPosCm = FVector::ZeroVector;
    FRotator CamRot = FRotator::ZeroRotator;
    double FovH = 90.0;
    FString Source;

    // ---- hitmask (spike): per-pixel actor identity from the editor's own ----
    // click-selection buffer (hit proxies). Read-only: no component flags, no
    // project settings, no material assets touched. Off by default; measures
    // whether mask-based layout annotation (true visible silhouettes plus
    // per-actor pixel areas) is feasible, and what a full-frame readback costs.
    bool bHitMask = false;
    Q->TryGetBoolField(TEXT("hitmask"), bHitMask);
    TSharedPtr<FJsonObject> HitMaskJson;   // filled on the viewport path only
    TArray<FColor> HitMaskBmp;             // id-colour image (W*H) when probed

    // ---- outline (v1.5): keep the editor selection outline in the shot -----
    // Game view (below) deliberately drops it; a focus shot asks for it back -
    // the engine outline IS the target highlight (occlusion-correct, the same
    // silhouette clicking an actor draws). Viewport path only; a transient
    // scene capture never renders editor outlines.
    bool bOutline = false;
    Q->TryGetBoolField(TEXT("outline"), bOutline);

    // ---- xray: hide what's between the camera and the reveal target -------
    bool bXray = false;
    Q->TryGetBoolField(TEXT("xray"), bXray);
    int32 XrayMax = 64;
    double XrayNum = 0.0;
    if (Q->TryGetNumberField(TEXT("xray_max"), XrayNum))
    {
        XrayMax = FMath::Clamp((int32)XrayNum, 1, 256);
    }
    TArray<FVector> XrayTargets;
    TSet<AActor*> XrayKeep;
    FString XrayWhat;
    const bool bXrayReady = bXray && GatherXrayTargets(Q, XrayTargets, XrayKeep, XrayWhat);
    TArray<FString> XrayHidden;   // occluder names, for the response
    bool bXrayCapped = false;

    // ---- canonical: encoding-grade shot (drop atmospherics + lock exposure) --
    // Fog / volumetric / bloom / DoF / vignette / lens flare / motion blur push
    // the pixels around per-frame, and auto-exposure makes the same spot look
    // different depending on where you just looked - poison for a CLIP/atlas
    // embedding, and the reason a dark cave reads pitch black. canonical=true
    // strips them for one shot (viewport path; restored after).
    bool bCanonical = false;
    Q->TryGetBoolField(TEXT("canonical"), bCanonical);

    // ---- flush_debug: drop persistent debug lines before the shot ---------
    // SetGameView hides editor gizmos but NOT persistent debug-line-batcher
    // draws (DrawDebugCamera etc.) - those render in game view too, so a shots
    // panel left with its show-cameras toggle on bakes camera wireframes
    // straight into the encoded frame. The Vector Atlas collector sets this so
    // every shot flushes them right before the readback (same synchronous op,
    // so a Slate panel cannot redraw between the flush and the grab). Off for
    // interactive captures - a caller that drew debug viz to SEE it keeps it.
    // NOTE: this DESTROYS the world's persistent debug lines (they cannot be
    // restored); the panel's show-cameras gizmos are gone after a capture run.
    bool bFlushDebug = false;
    Q->TryGetBoolField(TEXT("flush_debug"), bFlushDebug);

    // ---- view_mode: lit (default) / unlit / wireframe ---------------------
    // The dark-cave rescue channels (capture-view-modes proposal, L2): unlit
    // reads mesh base colour with zero light dependence, wireframe reads pure
    // topology. Unknown modes are a hard error (validation-consistency rule -
    // no silent fallback to lit). Both non-lit modes imply canonical: post
    // effects on top of a diagnostic pass would just re-poison the frame.
    FString ViewMode = TEXT("lit");
    Q->TryGetStringField(TEXT("view_mode"), ViewMode);
    ViewMode = ViewMode.ToLower();
    const bool bModeUnlit = ViewMode == TEXT("unlit");
    const bool bModeWire = ViewMode == TEXT("wireframe");
    if (!bModeUnlit && !bModeWire && ViewMode != TEXT("lit"))
    {
        return FNeuroMapProbe::MakeError(ReqId, FString::Printf(
            TEXT("capture: view_mode must be one of [lit, unlit, wireframe]; got '%s'"), *ViewMode));
    }
    if (bModeUnlit || bModeWire)
    {
        bCanonical = true;
    }

    const TArray<TSharedPtr<FJsonValue>>* PoseArr = nullptr;
    const bool bPose = Q->TryGetArrayField(TEXT("pose"), PoseArr) && PoseArr->Num() >= 5;

    // Push landscape-grass cull distance out for this capture, exactly as the
    // offline commandlet does, so distant ground is not bare in overview shots.
    // The value is single-sourced in NeuroMapCaptureCore (shared by both
    // capture backends); the scope restores the artist's live viewport value on
    // every return below, covering the transient SceneCapture2D (bPose) path
    // and the level-viewport path alike.
    const NeuroMapCapture::FScopedCaptureGrassCull GrassCullScope;

    if (bPose)
    {
        // Detached capture at an arbitrary pose: transient SceneCapture2D.
        CamPosCm = FVector(
            (*PoseArr)[0]->AsNumber() * CmPerM,
            (*PoseArr)[1]->AsNumber() * CmPerM,
            (*PoseArr)[2]->AsNumber() * CmPerM);
        double Roll = 0.0;
        Q->TryGetNumberField(TEXT("roll"), Roll);
        CamRot = FRotator((*PoseArr)[4]->AsNumber(), (*PoseArr)[3]->AsNumber(), Roll);

        double NumField = 1280.0;
        Q->TryGetNumberField(TEXT("width"), NumField);
        W = FMath::Clamp((int32)NumField, 320, 3840);
        NumField = W * 9.0 / 16.0;
        Q->TryGetNumberField(TEXT("height"), NumField);
        H = FMath::Clamp((int32)NumField, 180, 2160);
        if (Q->TryGetNumberField(TEXT("fov"), NumField))
        {
            FovH = FMath::Clamp(NumField, 5.0, 170.0);
        }

        FActorSpawnParameters SP;
        SP.ObjectFlags |= RF_Transient;
        ASceneCapture2D* Cap = World->SpawnActor<ASceneCapture2D>(CamPosCm, CamRot, SP);
        if (!Cap)
        {
            return FNeuroMapProbe::MakeError(ReqId, TEXT("capture: cannot spawn SceneCapture2D"));
        }
        USceneCaptureComponent2D* SC = Cap->GetCaptureComponent2D();
        UTextureRenderTarget2D* RT = NewObject<UTextureRenderTarget2D>(GetTransientPackage());
        RT->ClearColor = FLinearColor::Black;
        RT->InitCustomFormat(W, H, PF_B8G8R8A8, /*bForceLinearGamma*/ false);
        RT->UpdateResourceImmediate(true);
        SC->TextureTarget = RT;
        SC->FOVAngle = (float)FovH;
        SC->CaptureSource = SCS_FinalColorLDR;
        SC->bCaptureEveryFrame = false;
        SC->bCaptureOnMovement = false;
        if (bXrayReady)
        {
            // scene-capture path: the component's own HiddenActors list excludes
            // the occluders from THIS render only - zero global editor mutation.
            TArray<AActor*> Occ;
            CollectOccluders(World, CamPosCm, XrayTargets, XrayKeep, XrayMax, Occ, bXrayCapped);
            SC->HiddenActors = Occ;   // honored in the default legacy capture mode
            for (AActor* A : Occ) { XrayHidden.Add(OccluderName(A)); }
        }
        if (bCanonical)
        {
            // scene-capture canonical: strip the atmospherics/exposure on the
            // component itself (local to this render). This is the encoding path
            // Atlas / gist should use for reproducible embeddings.
            static const TCHAR* Off[] = {
                TEXT("Fog"), TEXT("VolumetricFog"),
                TEXT("Bloom"), TEXT("DepthOfField"), TEXT("Vignette"),
                TEXT("LensFlares"), TEXT("SceneColorFringe"), TEXT("Grain"),
                TEXT("MotionBlur"), TEXT("EyeAdaptation") };
            for (const TCHAR* Name : Off)
            {
                FEngineShowFlagsSetting S;
                S.ShowFlagName = Name;
                S.Enabled = false;
                NeuroMapAppendShowFlagSetting(SC, S);
            }
        }
        if (bModeUnlit || bModeWire)
        {
            // scene-capture path is best-effort for the diagnostic modes: the
            // component honors show-flag overrides but not the full editor
            // view-mode plumbing. The viewport path is the reference.
            FEngineShowFlagsSetting S;
            S.ShowFlagName = bModeWire ? TEXT("Wireframe") : TEXT("Lighting");
            S.Enabled = bModeWire;
            NeuroMapAppendShowFlagSetting(SC, S);
        }
        SC->CaptureScene();

        FTextureRenderTargetResource* Res = RT->GameThread_GetRenderTargetResource();
        const bool bOK = Res && Res->ReadPixels(Bitmap);
        Cap->Destroy();
        if (!bOK || Bitmap.Num() != W * H)
        {
            return FNeuroMapProbe::MakeError(ReqId, TEXT("capture: scene capture readback failed"));
        }
        Source = TEXT("scene_capture");
    }
    else
    {
        // What the user sees: the active level viewport, exact camera included.
        FLevelEditorViewportClient* Client = GCurrentLevelEditingViewportClient;
        if (!Client || !Client->Viewport)
        {
            return FNeuroMapProbe::MakeError(ReqId,
                TEXT("capture: no active level viewport (click a level viewport once, or pass pose=[x,y,z,yaw,pitch])"));
        }
        FViewport* VP = Client->Viewport;

        // Exact render size, re-asserted PER SHOT (batch sweeps only). The
        // sweep-level viewport_size pin proved insufficient alone: when the
        // CURRENT viewport changes mid-sweep (the user clicks another pane),
        // later shots read an unpinned viewport at its widget size - three
        // blocks of 1457x317 strips slipped through exactly that way. A batch
        // caller therefore sends width+height with EVERY shot and we re-pin
        // the viewport this shot actually reads when its size disagrees.
        // Contract: BOTH fields must be present - the interactive MCP layer
        // (vision_tools.raw_capture) sends width WITHOUT height on this path,
        // and that must stay a no-op so interactive captures never resize the
        // user's viewport. Released by viewport_size restore (all viewports).
        {
            double ReqW = 0.0, ReqH = 0.0;
            Q->TryGetNumberField(TEXT("width"), ReqW);
            Q->TryGetNumberField(TEXT("height"), ReqH);
            if (ReqW >= 16.0 && ReqH >= 16.0 && ReqW <= 8192.0 && ReqH <= 8192.0)
            {
                const FIntPoint Want((int32)ReqW, (int32)ReqH);
                if (VP->GetSizeXY() != Want)
                {
                    // level editor viewports are Slate FSceneViewports by
                    // construction (see FNeuroMapNav::ViewportSize)
                    static_cast<FSceneViewport*>(VP)->SetFixedViewportSize(
                        (uint32)Want.X, (uint32)Want.Y);
                }
            }
        }

        // Game view for the shot (the editor's G key): billboard icons,
        // gizmos, the grid and canvas overlays all drop out, so the image -
        // and the proxy pass below, which runs while game view is still on -
        // show the scene the way the game renders it. SetGameView is a swap
        // (the user's editor show flags survive in LastEngineShowFlags) and
        // is ALWAYS toggled back below, before any return.
        const bool bWasGameView = Client->IsInGameView();
        if (!bWasGameView)
        {
            Client->SetGameView(true);
        }

        // xray + canonical both temporarily mutate the viewport for one frame,
        // then ALWAYS restore (before any early return) so the editor is never
        // left changed. xray hides camera->target occluders; canonical strips
        // atmospherics/exposure.
        TArray<AActor*> Occ;
        TArray<bool> PrevHidden;
        if (bXrayReady)
        {
            CollectOccluders(World, Client->GetViewLocation(), XrayTargets,
                             XrayKeep, XrayMax, Occ, bXrayCapped);
            PrevHidden.Reserve(Occ.Num());
            for (AActor* A : Occ)
            {
                PrevHidden.Add(A->IsTemporarilyHiddenInEditor());
                A->SetIsTemporarilyHiddenInEditor(true);
                XrayHidden.Add(OccluderName(A));
            }
        }
        const FEngineShowFlags SavedFlags = Client->EngineShowFlags;
        const EViewModeIndex SavedPerspectiveMode = Client->GetPerspViewMode();
        const EViewModeIndex SavedOrthoMode = Client->GetOrthoViewMode();
        const bool bMutateFlags = bCanonical || bModeUnlit || bModeWire || bXrayReady || bOutline;
        if (bXrayReady || bOutline)
        {
            // game view kills the selection outline; xray shots keep it so
            // the revealed target stays framed, and focus shots request it
            // explicitly (wire `outline`) - the engine outline IS the focus
            // highlight. Restored with the rest of SavedFlags below.
            Client->EngineShowFlags.SetSelectionOutline(true);
        }
        if (bCanonical)
        {
            ApplyCanonicalShowFlags(Client->EngineShowFlags);
        }
        if (bModeUnlit)
        {
            // The render family also reads GetViewMode(); flags alone leave
            // the renderer in Lit mode. Preserve both viewport modes/params.
            Client->SetViewModes(VMI_Unlit, VMI_Unlit);
        }
        else if (bModeWire)
        {
            Client->SetViewModes(VMI_Wireframe, VMI_Wireframe);
#if ENGINE_MAJOR_VERSION >= 5
            // UE5 can defer diagnostic material shaders until first use.
            // A synchronous capture cannot return their black fallback frame.
            if (GEngine && GEngine->WireframeMaterial)
            {
                GEngine->WireframeMaterial->EnsureIsComplete();
            }
#endif
        }

        // wipe persistent debug lines (camera gizmos etc.) so they never end
        // up baked into an encoding shot; see the flush_debug comment above.
        if (bFlushDebug)
        {
            FlushPersistentDebugLines(World);
        }
        VP->Draw(); // make sure the frame is fresh even with realtime off
        const bool bRead = VP->ReadPixels(Bitmap) && Bitmap.Num() != 0;

        if (bModeUnlit || bModeWire)
        {
            Client->SetViewModes(SavedPerspectiveMode, SavedOrthoMode);
        }
        if (bMutateFlags) { Client->EngineShowFlags = SavedFlags; }
        for (int32 i = 0; i < Occ.Num(); ++i)     // restore before any return
        {
            Occ[i]->SetIsTemporarilyHiddenInEditor(PrevHidden[i]);
        }

        if (!bRead)
        {
            if (!bWasGameView) { Client->SetGameView(false); }
            VP->Draw();                           // leave the viewport correct
            return FNeuroMapProbe::MakeError(ReqId, TEXT("capture: viewport ReadPixels failed"));
        }
        const FIntPoint Size = VP->GetSizeXY();
        W = Size.X;
        H = Size.Y;
        CamPosCm = Client->GetViewLocation();
        CamRot = Client->GetViewRotation();
        FovH = Client->ViewFOV;
        Source = TEXT("viewport");

        if (bHitMask && bXrayReady)
        {
            // The occluders hidden for the xray shot are already restored by
            // this point, so a proxy pass would not match the image. Skip and
            // say so rather than return a mask that contradicts the pixels.
            HitMaskJson = MakeShared<FJsonObject>();
            HitMaskJson->SetStringField(TEXT("note"),
                TEXT("hitmask skipped: not supported together with xray (the "
                     "proxy pass runs after occluders are restored)"));
        }
        else if (bHitMask)
        {
            // One extra scene pass with the hit-testing canvas (simple shaders,
            // engine-managed), then a CPU walk over one proxy pointer per pixel.
            // This buffer is what editor click-selection resolves against, so it
            // honors masked-material cutouts and real occlusion - engine truth,
            // per pixel, including per-instance foliage identity.
            // Editor billboard sprites (light bulbs etc.) are clickable too and
            // would silently charge their screen area to light actors (measured
            // in the spike: dozens of bulb icons polluting a cave frame), so the
            // proxy pass runs with sprites/widgets hidden. Purely translucent
            // primitives are also hidden for this pass only: UE hit proxies do
            // not alpha-blend, so a water plane would otherwise become an
            // opaque id/depth occluder and claim terrain or sky pixels that are
            // visible in the beauty image. Everything is restored immediately
            // and the proxy cache is invalidated again so editor clicking is
            // unaffected.
            const double T0 = FPlatformTime::Seconds();
            const FEngineShowFlags MaskSavedFlags = Client->EngineShowFlags;
            const NeuroMapCapture::FHitMaskTransparencySweep HitMaskTransparency =
                NeuroMapCapture::FindHitMaskTransparentPrimitives(World);
            Client->EngineShowFlags.SetBillboardSprites(false);
            Client->EngineShowFlags.SetModeWidgets(false);
            HitMaskTransparency.SetVisible(false);
            World->SendAllEndOfFrameUpdates();
            VP->InvalidateHitProxy();
            TArray<HHitProxy*> Proxies;
            VP->GetHitProxyMap(FIntRect(0, 0, Size.X, Size.Y), Proxies);
            HitMaskTransparency.SetVisible(true);
            World->SendAllEndOfFrameUpdates();
            Client->EngineShowFlags = MaskSavedFlags;
            VP->InvalidateHitProxy();
            const double T1 = FPlatformTime::Seconds();

            // Terrain pixels need the camera: the proxy only names the
            // landscape COMPONENT (~31 m), so without a ray to intersect with
            // the heightfield a whole tile's painted layers collapse to two or
            // three labels. CamPosCm/CamRot/FovH were read from this same
            // client above, so the ray matches the pixels exactly.
            FNeuroMapCaptureView MaskView;
            MaskView.OriginCm = CamPosCm;
            MaskView.Rotation = CamRot;
            MaskView.HorizontalFovDeg = FovH;
            MaskView.bValid = true;

            const FNeuroMapHitProxyAnalysis Analysis =
                NeuroMapHitProxyAnalysis::AnalyzeProxyPointers(
                    Proxies, Size.X, Size.Y, MaskView);
            HitMaskBmp = Analysis.MaskPixels;
            const double T2 = FPlatformTime::Seconds();

            TArray<TSharedPtr<FJsonValue>> LevelStats;
            LevelStats.Reserve(Analysis.Levels.Num());
            for (const FNeuroMapCaptureLevel& Level : Analysis.Levels)
            {
                TSharedRef<FJsonObject> LevelRow = MakeShared<FJsonObject>();
                LevelRow->SetStringField(TEXT("level"), Level.LevelName);
                LevelRow->SetNumberField(TEXT("actors"), Level.SubjectCount);
                LevelRow->SetNumberField(TEXT("px"), (double)Level.PixelCount);
                LevelRow->SetNumberField(TEXT("frac"), Level.Fraction);
                LevelStats.Add(MakeShared<FJsonValueObject>(LevelRow));
            }

            const int32 RowCap = 1500;   // ~90 KB of JSON worst-case; a frame
                                         // with more distinct actors than this
                                         // is dominated by its top rows anyway
            TArray<TSharedPtr<FJsonValue>> Rows;
            int32 Listed = 0;
            for (const FNeuroMapCaptureSubject& Subject : Analysis.Subjects)
            {
                if (Listed++ >= RowCap) { break; }
                TSharedRef<FJsonObject> Row = MakeShared<FJsonObject>();
                Row->SetStringField(TEXT("actor"), Subject.ActorName);
                Row->SetStringField(TEXT("asset"), Subject.AssetName);
                if (!Subject.LevelName.IsEmpty())
                {
                    Row->SetStringField(TEXT("level"), Subject.LevelName);
                }
                Row->SetNumberField(TEXT("px"), (double)Subject.PixelCount);
                TArray<TSharedPtr<FJsonValue>> Box;
                Box.Add(Num((double)Subject.PixelBounds.Min.X));
                Box.Add(Num((double)Subject.PixelBounds.Min.Y));
                Box.Add(Num((double)Subject.PixelBounds.Max.X));
                Box.Add(Num((double)Subject.PixelBounds.Max.Y));
                Row->SetArrayField(TEXT("box"), Box);
                TArray<TSharedPtr<FJsonValue>> Ctr;
                Ctr.Add(Num(R1(Subject.PixelCentroid.X)));
                Ctr.Add(Num(R1(Subject.PixelCentroid.Y)));
                Row->SetArrayField(TEXT("c"), Ctr);
                TArray<TSharedPtr<FJsonValue>> P3;
                P3.Add(Num(R2(Subject.PositionCm.X / CmPerM)));
                P3.Add(Num(R2(Subject.PositionCm.Y / CmPerM)));
                P3.Add(Num(R2(Subject.PositionCm.Z / CmPerM)));
                Row->SetArrayField(TEXT("pos"), P3);
                if (Subject.DistCm >= 0.0)
                {
                    Row->SetNumberField(TEXT("dist"), R2(Subject.DistCm / CmPerM));
                }
                Row->SetStringField(TEXT("color"), Subject.ColourHex);
                Rows.Add(MakeShared<FJsonValueObject>(Row));
            }
            HitMaskJson = MakeShared<FJsonObject>();
            HitMaskJson->SetNumberField(TEXT("ms_proxy_pass"), R1((T1 - T0) * 1000.0));
            HitMaskJson->SetNumberField(TEXT("ms_cpu"), R1((T2 - T1) * 1000.0));
            HitMaskJson->SetNumberField(TEXT("px_total"), (double)Analysis.TotalPixels);
            HitMaskJson->SetNumberField(TEXT("px_actor"), (double)Analysis.ActorPixels);
            HitMaskJson->SetNumberField(TEXT("px_ism_instance"), (double)Analysis.InstancedPixels);
            HitMaskJson->SetNumberField(TEXT("px_null"), (double)Analysis.NullPixels);
            HitMaskJson->SetNumberField(TEXT("px_other_proxy"), (double)Analysis.OtherProxyPixels);
            HitMaskJson->SetNumberField(
                TEXT("transparent_primitives_excluded"),
                (double)HitMaskTransparency.Primitives.Num());
            HitMaskJson->SetNumberField(
                TEXT("transparent_actors_excluded"),
                (double)HitMaskTransparency.ActorCount);
            // Terrain accounting: px_terrain_ray are pixels whose own camera
            // ray hit the landscape heightfield (true per-pixel layer);
            // px_terrain_area fell back to the component's area-dominant layer
            // (~31 m coarse -- should be near zero, anything else means the
            // ray solve is not reaching the surface); px_terrain_unlabelled
            // are components with no painted layer at all, which is a fact
            // about the content (water proxies) and not a failure.
            if (Analysis.TerrainPixels > 0)
            {
                HitMaskJson->SetNumberField(TEXT("px_terrain"), (double)Analysis.TerrainPixels);
                HitMaskJson->SetNumberField(TEXT("px_terrain_ray"), (double)Analysis.TerrainRaySolved);
                HitMaskJson->SetNumberField(TEXT("px_terrain_area"), (double)Analysis.TerrainAreaDominant);
                HitMaskJson->SetNumberField(TEXT("px_terrain_unlabelled"), (double)Analysis.TerrainUnlabelled);
                // Of the ray-solved pixels, how many showed a Water_* proxy's
                // surface (labelled "water", not the painted bed).
                HitMaskJson->SetNumberField(TEXT("px_terrain_water"), (double)Analysis.TerrainWater);
            }
            HitMaskJson->SetNumberField(TEXT("actors_distinct"), (double)Analysis.Subjects.Num());
            HitMaskJson->SetNumberField(
                TEXT("ism_instances_distinct"),
                (double)Analysis.DistinctInstanceCount);
            HitMaskJson->SetBoolField(TEXT("level_stats_complete"), true);
            HitMaskJson->SetArrayField(TEXT("level_stats"), LevelStats);
            if (Analysis.Subjects.Num() > RowCap)
            {
                HitMaskJson->SetNumberField(
                    TEXT("actors_truncated"),
                    (double)(Analysis.Subjects.Num() - RowCap));
            }
            HitMaskJson->SetArrayField(TEXT("actors"), Rows);
        }

        // shot + proxy pass done: hand the viewport back exactly as the user
        // had it (the editor flags return via the SetGameView swap) and leave
        // one fresh editor-view frame on screen.
        if (!bWasGameView) { Client->SetGameView(false); }
        VP->Draw();
    }

    for (FColor& Px : Bitmap)
    {
        Px.A = 255; // ReadPixels alpha carries scene data; opaque for PNG
    }
    TArray<uint8> Png;
    NeuroMapCompressImageArray(W, H, Bitmap, Png);

    FString Name = TEXT("view");
    Q->TryGetStringField(TEXT("image_name"), Name);
    FString Safe;
    for (int32 i = 0; i < Name.Len(); ++i)
    {
        const TCHAR Ch = Name[i];
        Safe.AppendChar((FChar::IsAlnum(Ch) || Ch == TEXT('_') || Ch == TEXT('-')) ? Ch : TEXT('_'));
    }
    if (Safe.IsEmpty())
    {
        Safe = TEXT("view");
    }

    const FString Dir = FPaths::Combine(FPaths::ProjectSavedDir(), TEXT("NeuroMap"), TEXT("captures"));
    IFileManager::Get().MakeDirectory(*Dir, /*Tree*/ true);
    const FString ImagePath = FPaths::ConvertRelativePathToFull(FPaths::Combine(Dir, Safe + TEXT(".png")));
    if (!FFileHelper::SaveArrayToFile(Png, *ImagePath))
    {
        return FNeuroMapProbe::MakeError(ReqId, TEXT("capture: cannot write png"));
    }

    TSharedRef<FJsonObject> R = BaseResponse(RequestJson, TEXT("capture"));
    R->SetStringField(TEXT("image_path"), ImagePath);
    R->SetStringField(TEXT("source"), Source);
    if (HitMaskJson.IsValid())
    {
        if (HitMaskBmp.Num() == W * H && W > 0)
        {
            TArray<uint8> MaskPng;
            NeuroMapCompressImageArray(W, H, HitMaskBmp, MaskPng);
            const FString MaskPath = ImagePath.LeftChop(4) + TEXT("_hitmask.png");
            if (FFileHelper::SaveArrayToFile(MaskPng, *MaskPath))
            {
                HitMaskJson->SetStringField(TEXT("image"), MaskPath);
            }
        }
        R->SetObjectField(TEXT("hitmask"), HitMaskJson);
    }
    {
        TSharedRef<FJsonObject> Cam = MakeShared<FJsonObject>();
        TArray<TSharedPtr<FJsonValue>> Pos;
        Pos.Add(Num(R2(CamPosCm.X / CmPerM)));
        Pos.Add(Num(R2(CamPosCm.Y / CmPerM)));
        Pos.Add(Num(R2(CamPosCm.Z / CmPerM)));
        Cam->SetArrayField(TEXT("pos"), Pos);
        Cam->SetNumberField(TEXT("yaw"), R1(FRotator::ClampAxis(CamRot.Yaw)));
        Cam->SetNumberField(TEXT("pitch"), R1(CamRot.Pitch));
        Cam->SetNumberField(TEXT("fov_h"), R1(FovH));
        Cam->SetNumberField(TEXT("width"), W);
        Cam->SetNumberField(TEXT("height"), H);
        R->SetObjectField(TEXT("camera"), Cam);
    }
    if (bCanonical)
    {
        R->SetBoolField(TEXT("canonical"), true);
    }
    if (bModeUnlit || bModeWire)
    {
        R->SetStringField(TEXT("view_mode"), ViewMode);
        if (bPose)
        {
            R->SetStringField(TEXT("view_mode_note"),
                TEXT("scene-capture path honors show-flag overrides only (best-effort); "
                     "the active-viewport path is the reference for unlit/wireframe"));
        }
    }
    // Current editor selection = the deixis pointer. The annotator uses it to
    // give the focused actor visual priority (annotated-overlap proposal N1).
    if (GEditor)
    {
        TArray<TSharedPtr<FJsonValue>> Sel;
        int32 SelCount = 0;
        for (FSelectionIterator It(GEditor->GetSelectedActorIterator()); It; ++It)
        {
            AActor* A = Cast<AActor>(*It);
            if (!A) { continue; }
            ++SelCount;
            if (Sel.Num() < 16)
            {
                Sel.Add(MakeShared<FJsonValueString>(A->GetActorLabel()));
                const FString AssetShort = OccluderName(A);
                if (!AssetShort.IsEmpty() && AssetShort != A->GetActorLabel() && Sel.Num() < 16)
                {
                    Sel.Add(MakeShared<FJsonValueString>(AssetShort));
                }
            }
        }
        if (SelCount > 0)
        {
            R->SetArrayField(TEXT("selected"), Sel);
            R->SetNumberField(TEXT("selected_count"), SelCount);
        }
    }
    if (bXray)
    {
        R->SetBoolField(TEXT("xray"), true);
        if (!bXrayReady)
        {
            R->SetStringField(TEXT("xray_note"),
                TEXT("no reveal target - select an actor (or focus_on_asset it) "
                     "first, or pass xray_target=[x,y,z]"));
        }
        else
        {
            R->SetStringField(TEXT("xray_target"), XrayWhat);
            R->SetNumberField(TEXT("xray_hidden_count"), XrayHidden.Num());
            if (bXrayCapped) { R->SetBoolField(TEXT("xray_capped"), true); }
            TArray<TSharedPtr<FJsonValue>> Names;
            for (const FString& N : XrayHidden) { Names.Add(MakeShared<FJsonValueString>(N)); }
            R->SetArrayField(TEXT("xray_hidden"), Names);
        }
    }
    UE_LOG(LogNeuroMap, Log, TEXT("capture: %dx%d (%s)%s -> %s"), W, H, *Source,
        bXrayReady ? *FString::Printf(TEXT(" xray[-%d]"), XrayHidden.Num()) : TEXT(""),
        *ImagePath);
    return R;
}

// ----------------------------------------------------------------------- rays

TSharedRef<FJsonObject> FNeuroMapView::Rays(const TSharedPtr<FJsonObject>& RequestJson)
{
    using namespace NeuroMapViewPrivate;

    const FString ReqId = RequestIdOf(RequestJson);
    TSharedPtr<FJsonObject> Q = QueryOf(RequestJson);
    if (!Q.IsValid())
    {
        return FNeuroMapProbe::MakeError(ReqId, TEXT("rays: missing 'query' object"));
    }
    UWorld* World = GEditor ? GEditor->GetEditorWorldContext().World() : nullptr;
    if (!World)
    {
        return FNeuroMapProbe::MakeError(ReqId, TEXT("rays: no editor world available"));
    }

    FVector OriginCm;
    const bool bSingleOrigin = GetVec3Meters(Q, TEXT("origin"), OriginCm);
    // Batch mode: origins=[[x,y,z],...] fires the SAME dirs from every origin
    // and returns distances only ({origin, dists:[m|null,...]} rows aligned
    // with dirs). One wire round trip per candidate GRID instead of per point
    // (the enclosure/cavity search needs volume coverage, not attribution);
    // single-origin mode keeps the full per-hit rows with who/pos.
    const TArray<TSharedPtr<FJsonValue>>* OriginsArr = nullptr;
    const bool bBatch = Q->TryGetArrayField(TEXT("origins"), OriginsArr)
        && OriginsArr->Num() > 0;
    if (!bSingleOrigin && !bBatch)
    {
        return FNeuroMapProbe::MakeError(ReqId,
            TEXT("rays: need origin=[x,y,z] or origins=[[x,y,z],...] (meters)"));
    }
    const TArray<TSharedPtr<FJsonValue>>* DirsArr = nullptr;
    if (!Q->TryGetArrayField(TEXT("dirs"), DirsArr) || DirsArr->Num() == 0)
    {
        return FNeuroMapProbe::MakeError(ReqId, TEXT("rays: need dirs=[[dx,dy,dz],...]"));
    }
    const int64 TotalRays = (int64)DirsArr->Num() * (int64)(bBatch ? OriginsArr->Num() : 1);
    if (TotalRays > MaxRayCount)
    {
        return FNeuroMapProbe::MakeError(ReqId,
            FString::Printf(TEXT("rays: %lld rays (%d dir(s) x %d origin(s)) exceeds cap %d"),
                (long long)TotalRays, DirsArr->Num(),
                bBatch ? OriginsArr->Num() : 1, MaxRayCount));
    }
    double MaxDistM = 2000.0;
    Q->TryGetNumberField(TEXT("max_dist"), MaxDistM);
    const double MaxDistCm = FMath::Clamp(MaxDistM, 1.0, 100000.0) * CmPerM;

    FCollisionQueryParams Params(TEXT("NeuroMapRays"), /*bTraceComplex*/ true);

    if (bBatch)
    {
        TArray<FVector> Dirs;
        Dirs.Reserve(DirsArr->Num());
        for (const TSharedPtr<FJsonValue>& DV : *DirsArr)
        {
            const TArray<TSharedPtr<FJsonValue>>* D = nullptr;
            FVector Dir = FVector::ZeroVector;
            if (DV.IsValid() && DV->TryGetArray(D) && (*D).Num() >= 3)
            {
                Dir = FVector((*D)[0]->AsNumber(), (*D)[1]->AsNumber(),
                              (*D)[2]->AsNumber()).GetSafeNormal();
            }
            Dirs.Add(Dir);   // malformed/zero dir stays zero -> null dist row
        }
        TArray<TSharedPtr<FJsonValue>> Results;
        Results.Reserve(OriginsArr->Num());
        for (int32 oi = 0; oi < OriginsArr->Num(); ++oi)
        {
            const TArray<TSharedPtr<FJsonValue>>* OV = nullptr;
            if (!(*OriginsArr)[oi].IsValid() || !(*OriginsArr)[oi]->TryGetArray(OV)
                || (*OV).Num() < 3)
            {
                return FNeuroMapProbe::MakeError(ReqId,
                    FString::Printf(TEXT("rays: origins[%d] is not [x,y,z] (meters)"), oi));
            }
            const FVector OCm(
                (*OV)[0]->AsNumber() * CmPerM,
                (*OV)[1]->AsNumber() * CmPerM,
                (*OV)[2]->AsNumber() * CmPerM);
            TSharedRef<FJsonObject> Row = MakeShared<FJsonObject>();
            {
                TArray<TSharedPtr<FJsonValue>> P;
                P.Add(Num(R2(OCm.X / CmPerM)));
                P.Add(Num(R2(OCm.Y / CmPerM)));
                P.Add(Num(R2(OCm.Z / CmPerM)));
                Row->SetArrayField(TEXT("origin"), P);
            }
            TArray<TSharedPtr<FJsonValue>> Dists;
            Dists.Reserve(Dirs.Num());
            for (const FVector& Dir : Dirs)
            {
                FHitResult Hit;
                const bool bHit = !Dir.IsNearlyZero() && World->LineTraceSingleByChannel(
                    Hit, OCm, OCm + Dir * MaxDistCm, ECC_Visibility, Params);
                Dists.Add(bHit ? Num(R2(Hit.Distance / CmPerM))
                               : TSharedPtr<FJsonValue>(MakeShared<FJsonValueNull>()));
            }
            Row->SetArrayField(TEXT("dists"), Dists);
            Results.Add(MakeShared<FJsonValueObject>(Row));
        }
        TSharedRef<FJsonObject> R = BaseResponse(RequestJson, TEXT("rays"));
        R->SetNumberField(TEXT("n"), (double)TotalRays);
        R->SetArrayField(TEXT("results"), Results);
        return R;
    }
    TArray<TSharedPtr<FJsonValue>> Hits;
    Hits.Reserve(DirsArr->Num());

    for (const TSharedPtr<FJsonValue>& DV : *DirsArr)
    {
        TSharedRef<FJsonObject> O = MakeShared<FJsonObject>();
        const TArray<TSharedPtr<FJsonValue>>* D = nullptr;
        FVector Dir = FVector::ZeroVector;
        if (DV.IsValid() && DV->TryGetArray(D) && (*D).Num() >= 3)
        {
            Dir = FVector((*D)[0]->AsNumber(), (*D)[1]->AsNumber(), (*D)[2]->AsNumber()).GetSafeNormal();
        }
        FHitResult Hit;
        bool bHit = false;
        if (!Dir.IsNearlyZero())
        {
            bHit = World->LineTraceSingleByChannel(
                Hit, OriginCm, OriginCm + Dir * MaxDistCm, ECC_Visibility, Params);
        }
        O->SetBoolField(TEXT("hit"), bHit);
        if (bHit)
        {
            TArray<TSharedPtr<FJsonValue>> P;
            P.Add(Num(R2(Hit.ImpactPoint.X / CmPerM)));
            P.Add(Num(R2(Hit.ImpactPoint.Y / CmPerM)));
            P.Add(Num(R2(Hit.ImpactPoint.Z / CmPerM)));
            O->SetArrayField(TEXT("pos"), P);
            O->SetNumberField(TEXT("dist"), R2(Hit.Distance / CmPerM));
            DescribeHit(Hit, O);
        }
        Hits.Add(MakeShared<FJsonValueObject>(O));
    }

    TSharedRef<FJsonObject> R = BaseResponse(RequestJson, TEXT("rays"));
    R->SetNumberField(TEXT("n"), Hits.Num());
    R->SetArrayField(TEXT("hits"), Hits);
    return R;
}

// -------------------------------------------------------------------- skyline

TSharedRef<FJsonObject> FNeuroMapView::Skyline(const TSharedPtr<FJsonObject>& RequestJson)
{
    using namespace NeuroMapViewPrivate;

    const FString ReqId = RequestIdOf(RequestJson);
    TSharedPtr<FJsonObject> Q = QueryOf(RequestJson);
    if (!Q.IsValid())
    {
        return FNeuroMapProbe::MakeError(ReqId, TEXT("skyline: missing 'query' object"));
    }
    UWorld* World = GEditor ? GEditor->GetEditorWorldContext().World() : nullptr;
    if (!World)
    {
        return FNeuroMapProbe::MakeError(ReqId, TEXT("skyline: no editor world available"));
    }

    FVector OriginCm;
    if (!GetVec3Meters(Q, TEXT("origin"), OriginCm))
    {
        if (!GCurrentLevelEditingViewportClient)
        {
            return FNeuroMapProbe::MakeError(ReqId,
                TEXT("skyline: no origin given and no active level viewport"));
        }
        OriginCm = GCurrentLevelEditingViewportClient->GetViewLocation();
    }

    double AzStart = 0.0, AzSpan = 360.0, Columns = 120.0;
    double PitchMin = -20.0, PitchMax = 45.0, MaxDistM = 20000.0;
    Q->TryGetNumberField(TEXT("az_start"), AzStart);       // UE yaw degrees (wire convention)
    Q->TryGetNumberField(TEXT("az_span"), AzSpan);
    Q->TryGetNumberField(TEXT("columns"), Columns);
    Q->TryGetNumberField(TEXT("pitch_min"), PitchMin);
    Q->TryGetNumberField(TEXT("pitch_max"), PitchMax);
    Q->TryGetNumberField(TEXT("max_dist"), MaxDistM);

    const int32 NCols = FMath::Clamp((int32)Columns, 8, 720);
    AzSpan = FMath::Clamp(AzSpan, 5.0, 360.0);
    PitchMin = FMath::Clamp(PitchMin, -85.0, 84.0);
    PitchMax = FMath::Clamp(PitchMax, PitchMin + 1.0, 85.0);
    const double MaxDistCm = FMath::Clamp(MaxDistM, 100.0, 100000.0) * CmPerM;
    const double CoarseStep = 1.5;

    FCollisionQueryParams Params(TEXT("NeuroMapSkyline"), /*bTraceComplex*/ true);

    auto TraceAt = [&](double Az, double Pitch, FHitResult& OutHit) -> bool
    {
        const FVector Dir = FRotator(Pitch, Az, 0.0).Vector();
        return World->LineTraceSingleByChannel(
            OutHit, OriginCm, OriginCm + Dir * MaxDistCm, ECC_Visibility, Params);
    };

    TArray<TSharedPtr<FJsonValue>> Cols;
    Cols.Reserve(NCols);
    int32 TraceCount = 0;

    for (int32 i = 0; i < NCols; ++i)
    {
        const double Az = FRotator::ClampAxis(AzStart + AzSpan * ((double)i + 0.5) / (double)NCols);
        TSharedRef<FJsonObject> ColObj = MakeShared<FJsonObject>();
        ColObj->SetNumberField(TEXT("az"), R1(Az));

        // coarse scan from the top down: find the first hitting pitch
        double HitPitch = PitchMax + 1.0;
        FHitResult BestHit;
        bool bClamped = false;
        {
            double P = PitchMax;
            bool bFound = false;
            while (P >= PitchMin - 1e-9)
            {
                FHitResult Hit;
                TraceCount++;
                if (TraceAt(Az, P, Hit))
                {
                    HitPitch = P;
                    BestHit = Hit;
                    bFound = true;
                    bClamped = (P >= PitchMax - 1e-9);
                    break;
                }
                P -= CoarseStep;
            }
            if (!bFound)
            {
                ColObj->SetField(TEXT("elev"), MakeShared<FJsonValueNull>());
                Cols.Add(MakeShared<FJsonValueObject>(ColObj));
                continue; // open sky down to pitch_min (cliff edge / void)
            }
        }

        // binary refine between the last miss (above) and the first hit (below)
        if (!bClamped)
        {
            double Lo = HitPitch;                      // hits
            double Hi = FMath::Min(HitPitch + CoarseStep, PitchMax); // missed
            for (int32 Iter = 0; Iter < 8; ++Iter)
            {
                const double Mid = (Lo + Hi) * 0.5;
                FHitResult Hit;
                TraceCount++;
                if (TraceAt(Az, Mid, Hit))
                {
                    Lo = Mid;
                    BestHit = Hit;
                }
                else
                {
                    Hi = Mid;
                }
            }
            HitPitch = Lo;
        }

        ColObj->SetNumberField(TEXT("elev"), R1(HitPitch));
        ColObj->SetNumberField(TEXT("dist"), R2(BestHit.Distance / CmPerM));
        if (bClamped)
        {
            ColObj->SetBoolField(TEXT("clamped"), true);
        }
        {
            // attribution: what forms the silhouette in this column
            TSharedRef<FJsonObject> Who = MakeShared<FJsonObject>();
            DescribeHit(BestHit, Who);
            FString Short;
            Who->TryGetStringField(TEXT("short"), Short);
            FString BpShort;
            if (Who->TryGetStringField(TEXT("bp_short"), BpShort) && !BpShort.IsEmpty())
            {
                Short = BpShort;
            }
            ColObj->SetStringField(TEXT("who"), Short);
        }
        Cols.Add(MakeShared<FJsonValueObject>(ColObj));
    }

    TSharedRef<FJsonObject> R = BaseResponse(RequestJson, TEXT("skyline"));
    {
        TArray<TSharedPtr<FJsonValue>> Pos;
        Pos.Add(Num(R2(OriginCm.X / CmPerM)));
        Pos.Add(Num(R2(OriginCm.Y / CmPerM)));
        Pos.Add(Num(R2(OriginCm.Z / CmPerM)));
        R->SetArrayField(TEXT("origin"), Pos);
    }
    R->SetNumberField(TEXT("az_start"), R1(AzStart));
    R->SetNumberField(TEXT("az_span"), R1(AzSpan));
    R->SetNumberField(TEXT("pitch_min"), R1(PitchMin));
    R->SetNumberField(TEXT("pitch_max"), R1(PitchMax));
    R->SetNumberField(TEXT("traces"), TraceCount);
    R->SetArrayField(TEXT("columns"), Cols);
    return R;
}
