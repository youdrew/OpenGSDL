#if WITH_DEV_AUTOMATION_TESTS

#include "NeuroMapCaptureCompat.h"
#include "IImageWrapper.h"
#include "IImageWrapperModule.h"
#include "Misc/AutomationTest.h"
#include "Modules/ModuleManager.h"

IMPLEMENT_SIMPLE_AUTOMATION_TEST(
    FNeuroMapPngPixelIdentityTest,
    "NeuroMap.Capture.PNGPixelIdentity",
    EAutomationTestFlags::EditorContext | EAutomationTestFlags::EngineFilter)

bool FNeuroMapPngPixelIdentityTest::RunTest(const FString& Parameters)
{
    const TArray<FColor> Pixels = {
        FColor(71, 140, 24), FColor(98, 148, 174),
        FColor(201, 179, 165), FColor(176, 198, 159),
        FColor::Black, FColor::White,
        FColor(1, 2, 3), FColor(253, 254, 255)};
    TArray<uint8> Encoded;
    NeuroMapCompressImageArray(4, 2, Pixels, Encoded);
    const uint8 Signature[] = {137, 80, 78, 71, 13, 10, 26, 10};
    if (!TestTrue(TEXT("PNG signature, never JPEG"), Encoded.Num() >= 8 &&
        FMemory::Memcmp(Encoded.GetData(), Signature, 8) == 0))
    {
        return false;
    }
    IImageWrapperModule& Module = FModuleManager::LoadModuleChecked<IImageWrapperModule>(TEXT("ImageWrapper"));
    TSharedPtr<IImageWrapper> Decoder = Module.CreateImageWrapper(EImageFormat::PNG);
    if (!TestTrue(TEXT("PNG decodes"), Decoder->SetCompressed(Encoded.GetData(), Encoded.Num())))
    {
        return false;
    }
    TArray<uint8> Decoded;
    if (!TestTrue(TEXT("BGRA readback"), Decoder->GetRaw(ERGBFormat::BGRA, 8, Decoded)))
    {
        return false;
    }
    TestTrue(TEXT("decoded dimensions"), Decoder->GetWidth() == 4 && Decoder->GetHeight() == 2);
    TestTrue(TEXT("every channel survives losslessly"),
        Decoded.Num() == Pixels.Num() * sizeof(FColor) &&
        FMemory::Memcmp(Decoded.GetData(), Pixels.GetData(), Decoded.Num()) == 0);
    return true;
}

#endif
