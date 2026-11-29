#pragma once

#include "NeuroMapCoreCompat.h"
#include "Components/SceneCaptureComponent.h"
#include "Components/ExponentialHeightFogComponent.h"
#include "ImageUtils.h"

FORCEINLINE void NeuroMapAppendShowFlagSetting(
    USceneCaptureComponent* Component,
    const FEngineShowFlagsSetting& Setting)
{
#if ENGINE_MAJOR_VERSION >= 5
    TArray<FEngineShowFlagsSetting> Settings =
        Component->GetShowFlagSettings();
    Settings.Add(Setting);
    Component->SetShowFlagSettings(Settings);
#else
    Component->ShowFlagSettings.Add(Setting);
#endif
}

FORCEINLINE void NeuroMapCompressImageArray(
    int32 Width, int32 Height, const TArray<FColor>& Pixels,
    TArray<uint8>& Compressed)
{
#if ENGINE_MAJOR_VERSION >= 5
    FImageUtils::ThumbnailCompressImageArray(
        Width, Height, Pixels, Compressed);
#else
    FImageUtils::CompressImageArray(Width, Height, Pixels, Compressed);
#endif
}

FORCEINLINE FLinearColor NeuroMapFogInscatteringColor(
    const UExponentialHeightFogComponent* Fog)
{
#if ENGINE_MAJOR_VERSION >= 5
    return Fog->FogInscatteringLuminance;
#else
    return Fog->FogInscatteringColor;
#endif
}

FORCEINLINE FLinearColor NeuroMapDirectionalInscatteringColor(
    const UExponentialHeightFogComponent* Fog)
{
#if ENGINE_MAJOR_VERSION >= 5
    return Fog->DirectionalInscatteringLuminance;
#else
    return Fog->DirectionalInscatteringColor;
#endif
}
