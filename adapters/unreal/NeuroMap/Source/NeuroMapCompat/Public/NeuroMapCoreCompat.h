#pragma once

// Header-only UE4.27/UE5 compatibility used by every NeuroMap module.  Keep
// version selection here so feature code continues to execute the equivalent
// engine API on both branches.

#include "CoreMinimal.h"
#include "Compatibility/NeuroTickerCompat.h"
#include "Components/SkeletalMeshComponent.h"
#include "Runtime/Launch/Resources/Version.h"

// Preserve NeuroMap's public compatibility facade while centralizing the
// engine-version ticker split in NeuroCore.
using FNeuroMapTicker = FNeuroTicker;
using FNeuroMapTickerHandle = FNeuroTickerHandle;

template <typename ArrayType>
FORCEINLINE void NeuroMapRemoveAtNoShrink(
    ArrayType& Array, int32 Index, int32 Count = 1)
{
#if ENGINE_MAJOR_VERSION >= 5
    Array.RemoveAt(Index, Count, EAllowShrinking::No);
#else
    Array.RemoveAt(Index, Count, false);
#endif
}

FORCEINLINE bool NeuroMapIsInvalid(const UObject* Object)
{
#if ENGINE_MAJOR_VERSION >= 5
    return !IsValid(Object);
#else
    return Object == nullptr || Object->IsPendingKill();
#endif
}

FORCEINLINE void NeuroMapMarkForGarbage(UObject* Object)
{
    if (!Object)
    {
        return;
    }
#if ENGINE_MAJOR_VERSION >= 5
    Object->MarkAsGarbage();
#else
    Object->MarkPendingKill();
#endif
}

FORCEINLINE USkeletalMesh* NeuroMapGetSkeletalMesh(
    const USkeletalMeshComponent* Component)
{
    if (!Component)
    {
        return nullptr;
    }
#if ENGINE_MAJOR_VERSION >= 5
    return Component->GetSkeletalMeshAsset();
#else
    return Component->SkeletalMesh;
#endif
}
