#include "Levels/NeuroMapLevelWorldIndex.h"

#include "Levels/NeuroMapWorldTileIndexCache.h"
#include "Editor.h"
#include "Engine/World.h"
#include "Engine/WorldComposition.h"
#include "Misc/PackageName.h"
#include "HAL/PlatformTime.h"

namespace NeuroMapLevelWorld
{
namespace
{

UWorld* GetEditorWorld()
{
    return GEditor ? GEditor->GetEditorWorldContext().World() : nullptr;
}

FWorldTileIndexCache& CurrentIndex()
{
    static FWorldTileIndexCache Index;
    return Index;
}

FWorldTileIndexCache& GetIndex()
{
    FWorldTileIndexCache& Index = CurrentIndex();
    Index.Update(GetEditorWorld(), FPlatformTime::Seconds());
    return Index;
}

} // namespace

bool FWorldTileIndexCache::MatchesPackages(UWorldComposition* Composition) const
{
    if (!Composition) return IndexedPackages.Num() == 0;
    const auto& Tiles = Composition->GetTilesList();
    if (Tiles.Num() != IndexedPackages.Num()) return false;
    for (int32 I = 0; I < Tiles.Num(); ++I)
        if (Tiles[I].PackageName != IndexedPackages[I]) return false;
    return true;
}

void FWorldTileIndexCache::Rebuild(UWorld* World, UWorldComposition* Composition)
{
    SourceWorld = World;
    SourceComposition = Composition;
    WorldPackage = World ? World->GetOutermost()->GetName() : FString();
    PackageRoot = WorldPackage.IsEmpty() ? FString()
        : FPackageName::GetLongPackagePath(WorldPackage) + TEXT("/");
    IndexedPackages.Reset();
    ShortToLong.Reset();
    if (Composition)
    {
        const auto& Tiles = Composition->GetTilesList();
        IndexedPackages.Reserve(Tiles.Num());
        ShortToLong.Reserve(Tiles.Num());
        for (const FWorldCompositionTile& Tile : Tiles)
        {
            IndexedPackages.Add(Tile.PackageName);
            const FString Long = Tile.PackageName.ToString();
            const FString Short = FPackageName::GetShortName(Long);
            if (!Short.IsEmpty())
            {
                ShortToLong.Add(Short, Long);
            }
        }
    }
    bInvalidated = false;
    ++Revision;
}

void FWorldTileIndexCache::Update(UWorld* World, double NowSeconds)
{
    UWorldComposition* Composition = World ? World->WorldComposition : nullptr;
    const FString Package = World ? World->GetOutermost()->GetName() : FString();
    const int32 TileCount = Composition ? Composition->GetTilesList().Num() : 0;
    bool bRebuild = bInvalidated || SourceWorld != TWeakObjectPtr<UWorld>(World)
        || SourceComposition != TWeakObjectPtr<UWorldComposition>(Composition)
        || WorldPackage != Package || IndexedPackages.Num() != TileCount;

    // UE4 Rescan() and GetTilesList() do not publish a package-list revision.
    // Compare actual names at most once per second on demand, so an unannounced
    // same-count replacement cannot stay cached forever. Explicit editor refresh
    // invalidates immediately, without waiting for this fallback validation.
    if (!bRebuild && NowSeconds >= NextValidationSeconds)
    {
        bRebuild = !MatchesPackages(Composition);
        NextValidationSeconds = NowSeconds + 1.0;
    }
    if (bRebuild)
    {
        Rebuild(World, Composition);
        NextValidationSeconds = NowSeconds + 1.0;
    }
}

void InvalidateCurrentWorldIndex()
{
    CurrentIndex().Invalidate();
}

uint64 GetCurrentWorldIndexRevision()
{
    return GetIndex().GetRevision();
}

const TMap<FString, FString>& GetCurrentWorldTileIndex()
{
    return GetIndex().GetTiles();
}

FString GetCurrentWorldPackageRoot()
{
    return GetIndex().GetPackageRoot();
}

FString GetCurrentWorldName()
{
    const FString Package = GetIndex().GetWorldPackage();
    return Package.IsEmpty() ? FString() : FPackageName::GetShortName(Package);
}

bool IsPackageInCurrentWorld(const FString& LongPackageName)
{
    const FString Root = GetIndex().GetPackageRoot();
    // Unknown world: claim everything rather than hide the whole lock table.
    // A wrong-but-visible lock is recoverable; an invisible one is not.
    return Root.IsEmpty() || LongPackageName.StartsWith(Root);
}

} // namespace NeuroMapLevelWorld
