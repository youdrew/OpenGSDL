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
    // Thumbnail compression may choose JPEG. Hit-mask colours are identities,
    // so even a one-channel rounding change breaks pixel-to-actor lookup.
    TArray64<uint8> Png;
    FImageUtils::PNGCompressImageArray(
        Width, Height,
        TArrayView64<const FColor>(Pixels.GetData(), Pixels.Num()), Png);
    Compressed.Reset();
    Compressed.Append(Png.GetData(), static_cast<int32>(Png.Num()));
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
