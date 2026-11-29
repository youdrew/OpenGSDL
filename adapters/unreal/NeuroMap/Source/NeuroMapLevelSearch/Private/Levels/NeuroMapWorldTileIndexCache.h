#pragma once

#include "CoreMinimal.h"

class UWorld;
class UWorldComposition;

namespace NeuroMapLevelWorld
{

/** Editor-independent cache lifetime; tests can use disposable worlds. */
class FWorldTileIndexCache
{
public:
    void Invalidate() { bInvalidated = true; }
    void Update(UWorld* World, double NowSeconds);

    const TMap<FString, FString>& GetTiles() const { return ShortToLong; }
    const FString& GetWorldPackage() const { return WorldPackage; }
    const FString& GetPackageRoot() const { return PackageRoot; }
    uint64 GetRevision() const { return Revision; }

private:
    bool MatchesPackages(UWorldComposition* Composition) const;
    void Rebuild(UWorld* World, UWorldComposition* Composition);

    TWeakObjectPtr<UWorld> SourceWorld;
    TWeakObjectPtr<UWorldComposition> SourceComposition;
    FString WorldPackage;
    FString PackageRoot;
    TArray<FName> IndexedPackages;
    TMap<FString, FString> ShortToLong;
    double NextValidationSeconds = 0.0;
    uint64 Revision = 0;
    bool bInvalidated = true;
};

} // namespace NeuroMapLevelWorld
