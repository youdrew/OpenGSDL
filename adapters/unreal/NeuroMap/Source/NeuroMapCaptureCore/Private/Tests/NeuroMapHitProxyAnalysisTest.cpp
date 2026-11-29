#if WITH_DEV_AUTOMATION_TESTS

#include "NeuroMapHitProxyAnalysis.h"

#include "EngineUtils.h"
#include "HitProxies.h"
#include "Misc/AutomationTest.h"

IMPLEMENT_SIMPLE_AUTOMATION_TEST(
    FNeuroMapHitProxyClassificationTest,
    "NeuroMap.CaptureCore.HitProxyClassification",
    EAutomationTestFlags::EditorContext |
        EAutomationTestFlags::EngineFilter)

bool FNeuroMapHitProxyClassificationTest::RunTest(
    const FString& Parameters)
{
    HHitProxy OtherProxy;
    HActor ActorWithoutOwner(nullptr, nullptr);

    TArray<HHitProxy*> Proxies;
    Proxies.Add(nullptr);
    Proxies.Add(&OtherProxy);
    Proxies.Add(&ActorWithoutOwner);

    const FNeuroMapHitProxyAnalysis Result =
        NeuroMapHitProxyAnalysis::AnalyzeProxyPointers(Proxies, 3, 1);

    TestEqual(TEXT("total pixels"), Result.TotalPixels, int64(3));
    TestEqual(TEXT("null pixels"), Result.NullPixels, int64(1));
    TestEqual(TEXT("other pixels"), Result.OtherProxyPixels, int64(2));
    TestEqual(TEXT("actor pixels"), Result.ActorPixels, int64(0));
    TestEqual(TEXT("instance pixels"), Result.InstancedPixels, int64(0));
    TestEqual(
        TEXT("classification is exhaustive"),
        Result.NullPixels +
            Result.OtherProxyPixels +
            Result.ActorPixels +
            Result.InstancedPixels,
        Result.TotalPixels);
    TestEqual(TEXT("mask pixel count"), Result.MaskPixels.Num(), 3);
    TestTrue(
        TEXT("null proxy is black"),
        Result.MaskPixels[0] == FColor::Black);
    TestTrue(
        TEXT("non-subject proxies are white"),
        Result.MaskPixels[1] == FColor::White &&
            Result.MaskPixels[2] == FColor::White);
    TestEqual(TEXT("no subjects"), Result.Subjects.Num(), 0);
    TestEqual(TEXT("no levels"), Result.Levels.Num(), 0);
    return true;
}

#endif
