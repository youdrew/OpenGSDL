#pragma once

#include "NeuroMapCoreCompat.h"
#include "LegacyScreenPercentageDriver.h"
#include "SceneTypes.h"
#include "SceneView.h"
#include "Engine/World.h"
#if ENGINE_MAJOR_VERSION >= 5
#include "GameTime.h"
#endif

FORCEINLINE FSceneViewFamily::ConstructionValues& NeuroMapSetViewFamilyTime(
    FSceneViewFamily::ConstructionValues& Values,
    double CurrentWorldTime, float DeltaWorldTime, double CurrentRealTime)
{
#if ENGINE_MAJOR_VERSION >= 5
    return Values.SetTime(FGameTime::CreateDilated(
        CurrentRealTime, DeltaWorldTime, CurrentWorldTime, DeltaWorldTime));
#else
    return Values.SetWorldTimes(
        static_cast<float>(CurrentWorldTime), DeltaWorldTime,
        static_cast<float>(CurrentRealTime));
#endif
}

FORCEINLINE FLegacyScreenPercentageDriver* NeuroMapMakeScreenPercentageDriver(
    const FSceneViewFamily& Family, float ResolutionFraction)
{
#if ENGINE_MAJOR_VERSION >= 5
    return new FLegacyScreenPercentageDriver(Family, ResolutionFraction);
#else
    return new FLegacyScreenPercentageDriver(
        Family, ResolutionFraction, false);
#endif
}

FORCEINLINE void NeuroMapAllocateViewState(
    FSceneViewStateReference& ViewState, ERHIFeatureLevel::Type FeatureLevel)
{
#if ENGINE_MAJOR_VERSION >= 5
    ViewState.Allocate(FeatureLevel);
#else
    ViewState.Allocate();
#endif
}

FORCEINLINE ERHIFeatureLevel::Type NeuroMapWorldFeatureLevel(
    const UWorld* World)
{
#if ENGINE_MAJOR_VERSION >= 5
    return World->GetFeatureLevel();
#else
    return World->FeatureLevel;
#endif
}
