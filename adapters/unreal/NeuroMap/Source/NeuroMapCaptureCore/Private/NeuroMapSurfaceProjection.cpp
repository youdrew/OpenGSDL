#include "NeuroMapSurfaceProjection.h"

bool NeuroMapSurfaceProjection::Unproject(
    int32 PixelX, int32 PixelY, int32 Width, int32 Height,
    double LinearDepthCm, double HorizontalFovDegrees,
    const FVector& CameraRelativeCm, const FRotator& Rotation,
    const FVector& WorldOriginCm, FVector& OutAbsoluteCm, double MaxDepthCm, double ProjectionAspect)
{
    if (Width <= 0 || Height <= 0 || PixelX < 0 || PixelY < 0 ||
        PixelX >= Width || PixelY >= Height ||
        !FMath::IsFinite(LinearDepthCm) || LinearDepthCm <= 0.0 ||
        !FMath::IsFinite(MaxDepthCm) || LinearDepthCm >= MaxDepthCm ||
        !FMath::IsFinite(HorizontalFovDegrees) ||
        HorizontalFovDegrees <= 1.0 || HorizontalFovDegrees >= 179.0 ||
        CameraRelativeCm.ContainsNaN() || WorldOriginCm.ContainsNaN() || Rotation.ContainsNaN())
    {
        return false;
    }
    const double Aspect = ProjectionAspect == 0.0 ? double(Width) / Height : ProjectionAspect;
    if (!FMath::IsFinite(Aspect) || Aspect <= 0.0) { return false; }
    const double TanHalf = FMath::Tan(FMath::DegreesToRadians(HorizontalFovDegrees * 0.5));
    const double ScreenX = (2.0 * (PixelX + 0.5) / Width - 1.0) * TanHalf;
    const double ScreenY = (1.0 - 2.0 * (PixelY + 0.5) / Height) * TanHalf / Aspect;
    const FRotationMatrix Basis(Rotation);
    OutAbsoluteCm = WorldOriginCm + CameraRelativeCm +
        (Basis.GetScaledAxis(EAxis::X) + Basis.GetScaledAxis(EAxis::Y) * ScreenX +
         Basis.GetScaledAxis(EAxis::Z) * ScreenY) * LinearDepthCm;
    return !OutAbsoluteCm.ContainsNaN();
}
