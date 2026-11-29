// FNeuroMapAerialOp implementation. Wire schema (docs/probe_contract.md):
//
//   {"query":{"op":"aerial_capture", "mode":"block"|"level"|"pos", ...}}
//
// mode=block:  "blocks":[[bx,by],...]                 (signed indices)
// mode=level:  "levels":["Heightmap_x0_y3_1_2_..._dixia", ...]
// mode=pos:    "positions":[[x,y,z]m,...] + "ortho_size_m"
// common:      "out_dir" (required), "depth" 0..3, "resolution" 2048,
//              "export_size" 0|512, "format" jpg|png, "sequenced" bool,
//              "load_tiles" bool, "light_boost" 10, "camera_z_m" 0=auto,
//              "show_flags" ["noFog",...], "merge_manifest" bool,
//              "bake_asset" bool (default false - opt in to also bake the Content basemap
//              texture the C++ panel reads, <WorldRoot>/Resource/Map/Block/<Block>)
//
// Returns {"status":"ok", "shots":[{name,path,block?,depth}], "errors":[...],
//          "warnings":[...], "tiles_loaded":N, "baked":[...], "seconds":F}.

#include "Scene/NeuroMapAerialOp.h"
#include "Scene/NeuroMapProbe.h"

#include "Capture/NeuroMapAerialCapture.h"

#include "HAL/PlatformTime.h"

namespace NeuroMapAerialOpPrivate
{
    constexpr double CmPerM = 100.0;

    static TSharedPtr<FJsonObject> Query(const TSharedPtr<FJsonObject>& RequestJson)
    {
        const TSharedPtr<FJsonObject>* Q = nullptr;
        if (RequestJson.IsValid()
            && RequestJson->TryGetObjectField(TEXT("query"), Q) && Q && Q->IsValid())
        {
            return *Q;
        }
        return nullptr;
    }

    static FString RequestId(const TSharedPtr<FJsonObject>& RequestJson)
    {
        FString Id;
        if (RequestJson.IsValid())
        {
            RequestJson->TryGetStringField(TEXT("request_id"), Id);
        }
        return Id;
    }
}

TSharedRef<FJsonObject> FNeuroMapAerialOp::Capture(const TSharedPtr<FJsonObject>& RequestJson)
{
    using namespace NeuroMapAerialOpPrivate;
    const double T0 = FPlatformTime::Seconds();

    const TSharedPtr<FJsonObject> Q = Query(RequestJson);
    if (!Q.IsValid())
    {
        return FNeuroMapProbe::MakeError(RequestId(RequestJson),
            TEXT("aerial_capture: missing query object"));
    }

    FNeuroMapAerialCaptureRequest Req;

    // -------------------------------------------------------------- mode input
    const FString Mode = Q->GetStringField(TEXT("mode"));
    if (Mode == TEXT("block"))
    {
        const TArray<TSharedPtr<FJsonValue>>* Blocks = nullptr;
        if (Q->TryGetArrayField(TEXT("blocks"), Blocks) && Blocks)
        {
            for (const TSharedPtr<FJsonValue>& V : *Blocks)
            {
                const TArray<TSharedPtr<FJsonValue>>* Pair = nullptr;
                if (V.IsValid() && V->TryGetArray(Pair) && Pair && Pair->Num() == 2)
                {
                    Req.BlockIndices.Add(FIntPoint(
                        (int32)(*Pair)[0]->AsNumber(), (int32)(*Pair)[1]->AsNumber()));
                }
            }
        }
        if (Req.BlockIndices.Num() == 0)
        {
            return FNeuroMapProbe::MakeError(RequestId(RequestJson),
                TEXT("aerial_capture: mode=block needs blocks:[[bx,by],...]"));
        }
    }
    else if (Mode == TEXT("level"))
    {
        const TArray<TSharedPtr<FJsonValue>>* Levels = nullptr;
        if (Q->TryGetArrayField(TEXT("levels"), Levels) && Levels)
        {
            for (const TSharedPtr<FJsonValue>& V : *Levels)
            {
                if (V.IsValid() && !V->AsString().IsEmpty())
                {
                    Req.LevelNames.Add(V->AsString());
                }
            }
        }
        if (Req.LevelNames.Num() == 0)
        {
            return FNeuroMapProbe::MakeError(RequestId(RequestJson),
                TEXT("aerial_capture: mode=level needs levels:[name,...]"));
        }
    }
    else if (Mode == TEXT("pos"))
    {
        const TArray<TSharedPtr<FJsonValue>>* Positions = nullptr;
        if (Q->TryGetArrayField(TEXT("positions"), Positions) && Positions)
        {
            for (const TSharedPtr<FJsonValue>& V : *Positions)
            {
                const TArray<TSharedPtr<FJsonValue>>* Arr = nullptr;
                if (V.IsValid() && V->TryGetArray(Arr) && Arr && Arr->Num() >= 2)
                {
                    const double Z = Arr->Num() >= 3 ? (*Arr)[2]->AsNumber() : 0.0;
                    Req.Positions.Add(FVector(
                        (*Arr)[0]->AsNumber() * CmPerM,
                        (*Arr)[1]->AsNumber() * CmPerM, Z * CmPerM));
                }
            }
        }
        double OrthoM = 0.0;
        Q->TryGetNumberField(TEXT("ortho_size_m"), OrthoM);
        Req.OrthoSizeCm = FMath::RoundToInt(OrthoM * CmPerM);
        if (Req.Positions.Num() == 0 || Req.OrthoSizeCm <= 0)
        {
            return FNeuroMapProbe::MakeError(RequestId(RequestJson),
                TEXT("aerial_capture: mode=pos needs positions:[[x,y,z]m,...] and ortho_size_m"));
        }
    }
    else
    {
        return FNeuroMapProbe::MakeError(RequestId(RequestJson),
            FString::Printf(TEXT("aerial_capture: unknown mode '%s' (block|level|pos)"), *Mode));
    }

    // -------------------------------------------------------------- parameters
    if (!Q->TryGetStringField(TEXT("out_dir"), Req.OutDir) || Req.OutDir.IsEmpty())
    {
        return FNeuroMapProbe::MakeError(RequestId(RequestJson),
            TEXT("aerial_capture: out_dir is required"));
    }
    Q->TryGetStringField(TEXT("prefix"), Req.LevelPrefix);
    Q->TryGetNumberField(TEXT("depth"), Req.Depth);
    Q->TryGetNumberField(TEXT("resolution"), Req.CaptureResolution);
    Q->TryGetNumberField(TEXT("export_size"), Req.ExportSize);
    Q->TryGetStringField(TEXT("format"), Req.ImageFormat);
    Q->TryGetNumberField(TEXT("jpeg_quality"), Req.JpegQuality);
    Q->TryGetBoolField(TEXT("sequenced"), Req.bSequencedNames);
    Q->TryGetBoolField(TEXT("load_tiles"), Req.bLoadTiles);
    Q->TryGetBoolField(TEXT("merge_manifest"), Req.bMergeBasemapManifest);
    Q->TryGetBoolField(TEXT("bake_asset"), Req.bBakeContentAsset);
    double LightBoost = 10.0;
    if (Q->TryGetNumberField(TEXT("light_boost"), LightBoost))
    {
        Req.DirectionalLightBoost = (float)LightBoost;
    }
    double CameraZM = 0.0;
    if (Q->TryGetNumberField(TEXT("camera_z_m"), CameraZM) && CameraZM > 0.0)
    {
        Req.CameraZCm = CameraZM * CmPerM;
    }
    const TArray<TSharedPtr<FJsonValue>>* ShowFlags = nullptr;
    if (Q->TryGetArrayField(TEXT("show_flags"), ShowFlags) && ShowFlags)
    {
        for (const TSharedPtr<FJsonValue>& V : *ShowFlags)
        {
            if (V.IsValid() && !V->AsString().IsEmpty())
            {
                Req.ShowFlagSwitches.Add(V->AsString());
            }
        }
    }

    // An aerial capture is always an explicit capture job (8777 button, panel
    // menu, MCP tool) - it streams tiles by design, so it does not consult the
    // AI-only NeuroMap.AllowStreaming gate (same rationale as fly_to's
    // required_streaming flag).
    const FNeuroMapAerialCaptureResult Result = NeuroMapAerialCapture::Capture(Req);

    // --------------------------------------------------------------- response
    TSharedRef<FJsonObject> R = MakeShared<FJsonObject>();
    R->SetStringField(TEXT("request_id"), RequestId(RequestJson));
    R->SetStringField(TEXT("op"), TEXT("aerial_capture"));
    R->SetStringField(TEXT("status"),
        Result.Errors.Num() == 0 ? TEXT("ok") : (Result.Shots.Num() > 0 ? TEXT("partial") : TEXT("error")));

    TArray<TSharedPtr<FJsonValue>> Shots;
    for (const FNeuroMapAerialShot& Shot : Result.Shots)
    {
        TSharedRef<FJsonObject> S = MakeShared<FJsonObject>();
        S->SetStringField(TEXT("name"), Shot.Name);
        S->SetStringField(TEXT("path"), Shot.FilePath);
        if (Shot.bHasBlock)
        {
            TArray<TSharedPtr<FJsonValue>> B;
            B.Add(MakeShared<FJsonValueNumber>(Shot.Block.X));
            B.Add(MakeShared<FJsonValueNumber>(Shot.Block.Y));
            S->SetArrayField(TEXT("block"), B);
        }
        S->SetNumberField(TEXT("depth"), Shot.Depth);
        Shots.Add(MakeShared<FJsonValueObject>(S));
    }
    R->SetArrayField(TEXT("shots"), Shots);

    TArray<TSharedPtr<FJsonValue>> Errors;
    for (const FString& E : Result.Errors) { Errors.Add(MakeShared<FJsonValueString>(E)); }
    R->SetArrayField(TEXT("errors"), Errors);
    TArray<TSharedPtr<FJsonValue>> Warnings;
    for (const FString& W : Result.Warnings) { Warnings.Add(MakeShared<FJsonValueString>(W)); }
    R->SetArrayField(TEXT("warnings"), Warnings);

    R->SetNumberField(TEXT("tiles_loaded"), Result.TilesLoaded);
    TArray<TSharedPtr<FJsonValue>> Baked;
    for (const FString& B : Result.BakedAssets) { Baked.Add(MakeShared<FJsonValueString>(B)); }
    R->SetArrayField(TEXT("baked"), Baked);
    R->SetNumberField(TEXT("seconds"),
        FMath::RoundToDouble((FPlatformTime::Seconds() - T0) * 10.0) / 10.0);
    return R;
}
