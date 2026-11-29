#if WITH_DEV_AUTOMATION_TESTS
#include "NeuroMapSurfaceProjection.h"
#include "Misc/AutomationTest.h"

IMPLEMENT_SIMPLE_AUTOMATION_TEST(FNeuroMapSurfaceProjectionTest,
    "NeuroMap.CaptureCore.SurfaceProjection", EAutomationTestFlags::EditorContext | EAutomationTestFlags::EngineFilter)

bool FNeuroMapSurfaceProjectionTest::RunTest(const FString& Parameters)
{
    FVector Point;
    TestTrue(TEXT("centre on known X plane"), NeuroMapSurfaceProjection::Unproject(
        1, 1, 3, 3, 100.0, 90.0, FVector::ZeroVector, FRotator::ZeroRotator, FVector::ZeroVector, Point));
    TestTrue(TEXT("forward depth is X, not radial distance"), Point.Equals(FVector(100, 0, 0), 0.001f));
    NeuroMapSurfaceProjection::Unproject(2, 0, 3, 3, 100.0, 90.0,
        FVector::ZeroVector, FRotator::ZeroRotator, FVector::ZeroVector, Point);
    TestTrue(TEXT("off-centre depth stays on plane"), Point.Equals(FVector(100, 200.0 / 3.0, 200.0 / 3.0), 0.001f));
    NeuroMapSurfaceProjection::Unproject(3, 0, 4, 2, 100.0, 90.0,
        FVector::ZeroVector, FRotator::ZeroRotator, FVector::ZeroVector, Point);
    TestTrue(TEXT("non-square raster and pixel centres"), Point.Equals(FVector(100, 75, 25), 0.001f));
    NeuroMapSurfaceProjection::Unproject(3, 0, 4, 2, 100.0, 90.0,
        FVector::ZeroVector, FRotator::ZeroRotator, FVector::ZeroVector, Point, 20000000.0, 1.5);
    TestTrue(TEXT("source aspect survives rounded evidence dimensions"),
        Point.Equals(FVector(100, 75, 100.0 / 3.0), 0.001f));
    NeuroMapSurfaceProjection::Unproject(1, 1, 3, 3, 100.0, 90.0,
        FVector(10, 20, 30), FRotator(0, 90, 0), FVector(10000, -20000, 30000), Point);
    TestTrue(TEXT("yaw and origin rebasing give absolute centimetres"), Point.Equals(FVector(10010, -19880, 30030), 0.01f));
    // Slanted plane X + Y = 100. A radial-distance interpretation fails this.
    const double RayY = 2.0 / 3.0;
    NeuroMapSurfaceProjection::Unproject(2, 1, 3, 3, 100.0 / (1.0 + RayY), 90.0,
        FVector::ZeroVector, FRotator::ZeroRotator, FVector::ZeroVector, Point);
    TestTrue(TEXT("slanted-plane depth reconstruction"), FMath::IsNearlyEqual(Point.X + Point.Y, 100.0f, 0.001f));
    TestFalse(TEXT("zero depth invalid"), NeuroMapSurfaceProjection::Unproject(
        0, 0, 1, 1, 0.0, 90.0, FVector::ZeroVector, FRotator::ZeroRotator, FVector::ZeroVector, Point));
    TestFalse(TEXT("far clear depth invalid"), NeuroMapSurfaceProjection::Unproject(
        0, 0, 1, 1, 20000000.0, 90.0, FVector::ZeroVector, FRotator::ZeroRotator, FVector::ZeroVector, Point));
    TestFalse(TEXT("bad pixel invalid"), NeuroMapSurfaceProjection::Unproject(
        1, 0, 1, 1, 100.0, 90.0, FVector::ZeroVector, FRotator::ZeroRotator, FVector::ZeroVector, Point));
    return true;
}
#endif
