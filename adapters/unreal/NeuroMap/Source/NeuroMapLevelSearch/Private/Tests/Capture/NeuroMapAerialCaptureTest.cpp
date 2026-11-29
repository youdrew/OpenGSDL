#if WITH_DEV_AUTOMATION_TESTS

#include "Capture/NeuroMapAerialCapture.h"
#include "Capture/NeuroMapCaptureGrid.h"

#include "Dom/JsonObject.h"
#include "Misc/AutomationTest.h"
#include "Misc/FileHelper.h"
#include "Misc/Paths.h"
#include "HAL/FileManager.h"
#include "Serialization/JsonReader.h"
#include "Serialization/JsonSerializer.h"

// The quadtree port (LegacyEditor LegacyCapturerUtilities) pins the unit counts, the
// quadrant order and the sequenced variant's row-major order - the exported
// file names are a consumer contract, so the orderings are load-bearing.

IMPLEMENT_SIMPLE_AUTOMATION_TEST(
    FNeuroMapCaptureGridCountsTest,
    "NeuroMap.LevelSearch.AerialCapture.GridCounts",
    EAutomationTestFlags::EditorContext | EAutomationTestFlags::EngineFilter)

bool FNeuroMapCaptureGridCountsTest::RunTest(const FString& Parameters)
{
    const FVector Center(0.0, 0.0, 0.0);
    const FVector Size(201600.0, 201600.0, 0.0);

    TestEqual(TEXT("depth 0 = root only"),
        NeuroMapCaptureGrid::GenAllSubUnits(Center, Size, 0).Num(), 1);
    TestEqual(TEXT("depth 1 = 1+4"),
        NeuroMapCaptureGrid::GenAllSubUnits(Center, Size, 1).Num(), 5);
    TestEqual(TEXT("depth 2 = 1+4+16"),
        NeuroMapCaptureGrid::GenAllSubUnits(Center, Size, 2).Num(), 21);
    TestEqual(TEXT("sequenced depth 2 has the same set size"),
        NeuroMapCaptureGrid::GenAllSubUnitsSequenced(Center, Size, 2).Num(), 21);
    // Clamped at 5: 1+4+16+64+256+1024.
    TestEqual(TEXT("depth clamps at 5"),
        NeuroMapCaptureGrid::GenAllSubUnits(Center, Size, 99).Num(), 1365);
    return true;
}

IMPLEMENT_SIMPLE_AUTOMATION_TEST(
    FNeuroMapCaptureGridGeometryTest,
    "NeuroMap.LevelSearch.AerialCapture.GridGeometry",
    EAutomationTestFlags::EditorContext | EAutomationTestFlags::EngineFilter)

bool FNeuroMapCaptureGridGeometryTest::RunTest(const FString& Parameters)
{
    const FVector Center(1000.0, -2000.0, 7.0);
    const FVector Size(4000.0, 4000.0, 0.0);

    const TArray<FNeuroMapCaptureUnit> Units =
        NeuroMapCaptureGrid::GenAllSubUnits(Center, Size, 1);
    TestEqual(TEXT("five units"), Units.Num(), 5);

    TestEqual(TEXT("root keeps the centre"), Units[0].CenterCm, Center);
    TestEqual(TEXT("root keeps the size"), Units[0].SizeCm, Size);
    TestEqual(TEXT("root depth"), Units[0].Depth, 0);

    // LegacyEditor's quadrant order: left-top, right-top, right-bottom, left-bottom,
    // each offset by a quarter of the parent size.
    const double Q = 1000.0;
    TestEqual(TEXT("depth1[0] left-top"),
        Units[1].CenterCm, Center + FVector(-Q, Q, 0.0));
    TestEqual(TEXT("depth1[1] right-top"),
        Units[2].CenterCm, Center + FVector(Q, Q, 0.0));
    TestEqual(TEXT("depth1[2] right-bottom"),
        Units[3].CenterCm, Center + FVector(Q, -Q, 0.0));
    TestEqual(TEXT("depth1[3] left-bottom"),
        Units[4].CenterCm, Center + FVector(-Q, -Q, 0.0));
    TestEqual(TEXT("depth1 size halves"),
        Units[1].SizeCm, Size * 0.5);
    TestEqual(TEXT("depth stamps"), Units[4].Depth, 1);
    TestEqual(TEXT("global indices run 0..N-1"), Units[4].GlobalIndex, 4);

    // The sequenced variant fills the depth grid X-outer then Y-inner from the
    // min corner (LegacyEditor GenSequencedBlocksByDepth: i walks X in the OUTER
    // loop, j walks Y inside). This is NOT the quadtree order.
    const TArray<FNeuroMapCaptureUnit> Seq =
        NeuroMapCaptureGrid::GenAllSubUnitsSequenced(Center, Size, 1);
    TestEqual(TEXT("sequenced[1] is the min corner, not left-top"),
        Seq[1].CenterCm, Center + FVector(-Q, -Q, 0.0));
    TestEqual(TEXT("sequenced[2] walks +Y inside the X column"),
        Seq[2].CenterCm, Center + FVector(-Q, Q, 0.0));
    TestEqual(TEXT("sequenced[3] then the next X column"),
        Seq[3].CenterCm, Center + FVector(Q, -Q, 0.0));
    TestEqual(TEXT("sequenced per-depth indices run 0..3"), Seq[4].SeqIndex, 3);
    return true;
}

IMPLEMENT_SIMPLE_AUTOMATION_TEST(
    FNeuroMapAerialTileNamesTest,
    "NeuroMap.LevelSearch.AerialCapture.TileNames",
    EAutomationTestFlags::EditorContext | EAutomationTestFlags::EngineFilter)

bool FNeuroMapAerialTileNamesTest::RunTest(const FString& Parameters)
{
    const FIntPoint Division(8, 8);

    const TArray<FString> Own = NeuroMapAerialCapture::ExpandBlockTileNames(
        TEXT("Heightmap"), FIntPoint(0, 0), Division, false);
    TestEqual(TEXT("8x8 own tiles"), Own.Num(), 64);
    TestTrue(TEXT("first tile"), Own.Contains(TEXT("Heightmap_x0_y0_0_0")));
    TestTrue(TEXT("last tile"), Own.Contains(TEXT("Heightmap_x0_y0_7_7")));

    // Leading-zero negatives must survive the round trip into names, or every
    // block west/north of the origin photographs the wrong side of the map.
    const TArray<FString> Neg = NeuroMapAerialCapture::ExpandBlockTileNames(
        TEXT("Heightmap"), FIntPoint(-1, 7), Division, true);
    TestEqual(TEXT("64 own + 36 margin ring"), Neg.Num(), 100);
    TestTrue(TEXT("own tile of a negative block"),
        Neg.Contains(TEXT("Heightmap_x01_y7_3_4")));
    // Margin ring (LegacyEditor GetBlockMarginSubLevelNames semantics):
    TestTrue(TEXT("left neighbour edge row I=0"),
        Neg.Contains(TEXT("Heightmap_x01_y6_0_5")));
    TestTrue(TEXT("right neighbour edge row I=7"),
        Neg.Contains(TEXT("Heightmap_x01_y8_7_5")));
    TestTrue(TEXT("top neighbour edge column J=7"),
        Neg.Contains(TEXT("Heightmap_x02_y7_3_7")));
    TestTrue(TEXT("bottom neighbour edge column J=0"),
        Neg.Contains(TEXT("Heightmap_x0_y7_3_0")));
    TestTrue(TEXT("top-left corner tile"),
        Neg.Contains(TEXT("Heightmap_x02_y6_0_7")));
    TestTrue(TEXT("bottom-right corner tile"),
        Neg.Contains(TEXT("Heightmap_x0_y8_7_0")));
    TestFalse(TEXT("no neighbour interior tile leaks in"),
        Neg.Contains(TEXT("Heightmap_x01_y6_3_3")));
    return true;
}

IMPLEMENT_SIMPLE_AUTOMATION_TEST(
    FNeuroMapAerialManifestTest,
    "NeuroMap.LevelSearch.AerialCapture.ManifestMerge",
    EAutomationTestFlags::EditorContext | EAutomationTestFlags::EngineFilter)

bool FNeuroMapAerialManifestTest::RunTest(const FString& Parameters)
{
    const FString Dir = FPaths::Combine(
        FPaths::ProjectIntermediateDir(), TEXT("NeuroMapAerialManifestTest"));
    IFileManager::Get().DeleteDirectory(*Dir, false, true);
    IFileManager::Get().MakeDirectory(*Dir, true);

    // Seed a manifest the way basemap_export leaves one.
    {
        TSharedRef<FJsonObject> Root = MakeShared<FJsonObject>();
        Root->SetStringField(TEXT("world"), TEXT("W9K_Test"));
        Root->SetStringField(TEXT("exported_at"), TEXT("2026-01-01 00:00:00"));
        Root->SetNumberField(TEXT("size"), 512);
        TSharedRef<FJsonObject> Maps = MakeShared<FJsonObject>();
        Maps->SetStringField(TEXT("Heightmap_x0_y0"), TEXT("Heightmap_x0_y0.jpg"));
        Root->SetObjectField(TEXT("maps"), Maps);
        TArray<TSharedPtr<FJsonValue>> Missing;
        Missing.Add(MakeShared<FJsonValueString>(TEXT("Heightmap_x0_y1")));
        Missing.Add(MakeShared<FJsonValueString>(TEXT("Heightmap_x0_y2")));
        Root->SetArrayField(TEXT("missing"), Missing);
        FString Text;
        const TSharedRef<TJsonWriter<>> W = TJsonWriterFactory<>::Create(&Text);
        FJsonSerializer::Serialize(Root, W);
        FFileHelper::SaveStringToFile(Text,
            *FPaths::Combine(Dir, TEXT("manifest.json")));
    }

    TArray<FNeuroMapAerialShot> Shots;
    {
        FNeuroMapAerialShot A;
        A.Name = TEXT("Heightmap_x0_y1");
        A.FilePath = FPaths::Combine(Dir, TEXT("Heightmap_x0_y1.jpg"));
        A.Block = FIntPoint(0, 1);
        A.bHasBlock = true;
        A.Depth = 0;
        Shots.Add(A);
        // A quadtree child and a non-block shot must NOT enter the manifest.
        FNeuroMapAerialShot B;
        B.Name = TEXT("Block_3");
        B.FilePath = FPaths::Combine(Dir, TEXT("Block_3.jpg"));
        B.Block = FIntPoint(0, 1);
        B.bHasBlock = true;
        B.Depth = 1;
        Shots.Add(B);
        FNeuroMapAerialShot C;
        C.Name = TEXT("FGDDG_dixia");
        C.FilePath = FPaths::Combine(Dir, TEXT("FGDDG_dixia.jpg"));
        C.Depth = 0;
        Shots.Add(C);
    }

    TestTrue(TEXT("merge reports success"),
        NeuroMapAerialCapture::MergeBasemapManifest(Dir, Shots, TEXT("neuromap_aerial")));

    FString Text;
    TestTrue(TEXT("manifest readable"),
        FFileHelper::LoadFileToString(Text, *FPaths::Combine(Dir, TEXT("manifest.json"))));
    TSharedPtr<FJsonObject> Root;
    const TSharedRef<TJsonReader<>> Reader = TJsonReaderFactory<>::Create(Text);
    TestTrue(TEXT("manifest parses"),
        FJsonSerializer::Deserialize(Reader, Root) && Root.IsValid());

    const TSharedPtr<FJsonObject>* Maps = nullptr;
    TestTrue(TEXT("maps present"), Root->TryGetObjectField(TEXT("maps"), Maps) && Maps);
    if (Maps && Maps->IsValid())
    {
        FString File;
        TestTrue(TEXT("pre-existing entry survives"),
            (*Maps)->TryGetStringField(TEXT("Heightmap_x0_y0"), File));
        TestTrue(TEXT("new block merged"),
            (*Maps)->TryGetStringField(TEXT("Heightmap_x0_y1"), File)
            && File == TEXT("Heightmap_x0_y1.jpg"));
        TestFalse(TEXT("quadtree child never enters maps"),
            (*Maps)->TryGetStringField(TEXT("Block_3"), File));
        TestFalse(TEXT("non-block shot never enters maps"),
            (*Maps)->TryGetStringField(TEXT("FGDDG_dixia"), File));
    }

    const TSharedPtr<FJsonObject>* Sources = nullptr;
    TestTrue(TEXT("sources present"),
        Root->TryGetObjectField(TEXT("sources"), Sources) && Sources);
    if (Sources && Sources->IsValid())
    {
        FString Src;
        TestTrue(TEXT("source stamped"),
            (*Sources)->TryGetStringField(TEXT("Heightmap_x0_y1"), Src)
            && Src == TEXT("neuromap_aerial"));
    }

    const TArray<TSharedPtr<FJsonValue>>* Missing = nullptr;
    TestTrue(TEXT("missing present"),
        Root->TryGetArrayField(TEXT("missing"), Missing) && Missing);
    if (Missing)
    {
        TestEqual(TEXT("captured block leaves missing"), Missing->Num(), 1);
        TestEqual(TEXT("other missing entry kept"),
            (*Missing)[0]->AsString(), FString(TEXT("Heightmap_x0_y2")));
    }
    TestEqual(TEXT("world field preserved"),
        Root->GetStringField(TEXT("world")), FString(TEXT("W9K_Test")));
    TestEqual(TEXT("size field preserved"),
        (int32)Root->GetNumberField(TEXT("size")), 512);

    IFileManager::Get().DeleteDirectory(*Dir, false, true);
    return true;
}

#endif // WITH_DEV_AUTOMATION_TESTS
