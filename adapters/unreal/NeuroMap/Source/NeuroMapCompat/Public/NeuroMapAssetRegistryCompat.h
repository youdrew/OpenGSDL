#pragma once

#include "NeuroMapCoreCompat.h"
#include "AssetRegistry/AssetData.h"
#include "AssetRegistry/ARFilter.h"
#include "AssetRegistry/AssetRegistryModule.h"

FORCEINLINE FString NeuroMapAssetObjectPathString(const FAssetData& Asset)
{
#if ENGINE_MAJOR_VERSION >= 5
    return Asset.GetObjectPathString();
#else
    return Asset.ObjectPath.ToString();
#endif
}

FORCEINLINE FName NeuroMapAssetClassName(const FAssetData& Asset)
{
#if ENGINE_MAJOR_VERSION >= 5
    return Asset.AssetClassPath.GetAssetName();
#else
    return Asset.AssetClass;
#endif
}

FORCEINLINE FAssetData NeuroMapGetAssetByObjectPath(
    IAssetRegistry& Registry, const FString& ObjectPath)
{
#if ENGINE_MAJOR_VERSION >= 5
    return Registry.GetAssetByObjectPath(FSoftObjectPath(ObjectPath));
#else
    return Registry.GetAssetByObjectPath(FName(*ObjectPath));
#endif
}

FORCEINLINE void NeuroMapFilterAddWorldClass(FARFilter& Filter)
{
#if ENGINE_MAJOR_VERSION >= 5
    Filter.ClassPaths.Add(UWorld::StaticClass()->GetClassPathName());
#else
    Filter.ClassNames.Add(UWorld::StaticClass()->GetFName());
#endif
}

FORCEINLINE bool NeuroMapGetAssetsByClass(
    IAssetRegistry& Registry, const UClass* AssetClass,
    TArray<FAssetData>& Assets, bool bSearchSubClasses)
{
#if ENGINE_MAJOR_VERSION >= 5
    return Registry.GetAssetsByClass(
        AssetClass->GetClassPathName(), Assets, bSearchSubClasses);
#else
    return Registry.GetAssetsByClass(
        AssetClass->GetFName(), Assets, bSearchSubClasses);
#endif
}
