#if WITH_DEV_AUTOMATION_TESTS

#include "Levels/NeuroMapWorldTileIndexCache.h"
#include "Engine/World.h"
#include "Engine/WorldComposition.h"
#include "Misc/AutomationTest.h"
#include "UObject/Package.h"

namespace
{
UWorld* MakeIndexTestWorld(const TCHAR* TilePackage)
{
    // No editor-world replacement, disk packages, actors or rendering resources.
    UWorld* World = NewObject<UWorld>(GetTransientPackage(), NAME_None, RF_Transient);
    World->WorldComposition = NewObject<UWorldComposition>(World, NAME_None, RF_Transient);
    FWorldCompositionTile Tile;
    Tile.PackageName = FName(TilePackage);
    World->WorldComposition->GetTilesList().Add(Tile);
    return World;
}
}

IMPLEMENT_SIMPLE_AUTOMATION_TEST(FNeuroMapWorldTileIndexTest,
    "NeuroMap.Levels.WorldTileIndex", EAutomationTestFlags::EditorContext | EAutomationTestFlags::EngineFilter)

bool FNeuroMapWorldTileIndexTest::RunTest(const FString& Parameters)
{
    using NeuroMapLevelWorld::FWorldTileIndexCache;
    FWorldTileIndexCache Index;
    UWorld* World = MakeIndexTestWorld(TEXT("/Game/IndexTest/Before/Tile"));
    Index.Update(World, 10.0);
    TestEqual(TEXT("initial package mapping"), Index.GetTiles().FindRef(TEXT("Tile")),
        FString(TEXT("/Game/IndexTest/Before/Tile")));
    const uint64 InitialRevision = Index.GetRevision();

    // A same-count, same-short-name replacement used to return the old package
    // indefinitely, even after the user clicked Refresh in NeuroMap.
    auto& Tiles = World->WorldComposition->GetTilesList();
    Tiles[0].PackageName = FName(TEXT("/Game/IndexTest/After/Tile"));
    Index.Invalidate();
    Index.Update(World, 10.1);
    TestEqual(TEXT("explicit refresh replaces the long package at the same count"),
        Index.GetTiles().FindRef(TEXT("Tile")), FString(TEXT("/Game/IndexTest/After/Tile")));
    TestTrue(TEXT("explicit refresh advances dependent cache revision"), Index.GetRevision() > InitialRevision);
    const uint64 RefreshedRevision = Index.GetRevision();

    // Rescan() also has callers outside NeuroMap and no universal changed event.
    Tiles[0].PackageName = FName(TEXT("/Game/IndexTest/Unannounced/RenamedTile"));
    Index.Update(World, 10.2);
    TestTrue(TEXT("fallback validation is throttled between refreshes"), Index.GetTiles().Contains(TEXT("Tile")));
    TestEqual(TEXT("throttled lookup leaves the cache revision alone"), Index.GetRevision(), RefreshedRevision);
    Index.Update(World, 11.1);
    TestFalse(TEXT("fallback removes stale short name"), Index.GetTiles().Contains(TEXT("Tile")));
    TestEqual(TEXT("fallback detects unannounced same-count rename"),
        Index.GetTiles().FindRef(TEXT("RenamedTile")), FString(TEXT("/Game/IndexTest/Unannounced/RenamedTile")));
    TestTrue(TEXT("detected package replacement advances dependent cache revision"), Index.GetRevision() > RefreshedRevision);
    const uint64 ValidatedRevision = Index.GetRevision();
    Index.Update(World, 12.1);
    TestEqual(TEXT("unchanged package validation does not invalidate dependent caches"),
        Index.GetRevision(), ValidatedRevision);

    FWorldCompositionTile Added;
    Added.PackageName = FName(TEXT("/Game/IndexTest/Added"));
    Tiles.Add(Added);
    Index.Update(World, 12.2);
    TestTrue(TEXT("count changes do not wait for fallback interval"), Index.GetTiles().Contains(TEXT("Added")));

    UWorld* OtherWorld = MakeIndexTestWorld(TEXT("/Game/IndexTest/Other"));
    OtherWorld->WorldComposition->GetTilesList().Add(Added);
    TestEqual(TEXT("fixture worlds deliberately have the same outer package"),
        World->GetOutermost(), OtherWorld->GetOutermost());
    Index.Update(OtherWorld, 12.3);
    TestTrue(TEXT("world object identity invalidates even at same package and count"), Index.GetTiles().Contains(TEXT("Other")));
    TestFalse(TEXT("new world does not retain prior world's names"), Index.GetTiles().Contains(TEXT("RenamedTile")));

    OtherWorld->WorldComposition = NewObject<UWorldComposition>(OtherWorld, NAME_None, RF_Transient);
    Added.PackageName = FName(TEXT("/Game/IndexTest/Recreated"));
    OtherWorld->WorldComposition->GetTilesList().Add(Added);
    Added.PackageName = FName(TEXT("/Game/IndexTest/RecreatedOther"));
    OtherWorld->WorldComposition->GetTilesList().Add(Added);
    Index.Update(OtherWorld, 12.4);
    TestTrue(TEXT("same-count composition replacement invalidates by object identity"),
        Index.GetTiles().Contains(TEXT("Recreated")));
    TestFalse(TEXT("replaced composition drops previous mappings"), Index.GetTiles().Contains(TEXT("Other")));

    Index.Update(nullptr, 12.5);
    TestEqual(TEXT("world close clears tile names"), Index.GetTiles().Num(), 0);
    TestTrue(TEXT("world close clears package root"), Index.GetPackageRoot().IsEmpty());
    return true;
}

#endif
