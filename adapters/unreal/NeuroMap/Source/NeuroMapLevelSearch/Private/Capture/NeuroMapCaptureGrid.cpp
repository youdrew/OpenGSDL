#include "Capture/NeuroMapCaptureGrid.h"

namespace
{

const int32 MaxSupportedDepth = 5;

/** LegacyEditor's quadrant order: left-top, right-top, right-bottom, left-bottom. */
void GenFourQuadrants(const FVector& Center, const FVector& Size,
                      TArray<TPair<FVector, FVector>>& OutFour)
{
    const FVector2D Offsets[4] = {
        FVector2D(-0.5, 0.5), FVector2D(0.5, 0.5),
        FVector2D(0.5, -0.5), FVector2D(-0.5, -0.5) };
    const FVector SubSize = Size * FVector(0.5, 0.5, 1.0);

    OutFour.Reserve(OutFour.Num() + 4); // APPEND: earlier parents' quadrants stay
    for (const FVector2D& Offset : Offsets)
    {
        OutFour.Emplace(
            Center + FVector(Offset.X * SubSize.X, Offset.Y * SubSize.Y, 0.0),
            SubSize);
    }
}

/** Row-major fill of one depth's grid (LegacyEditor GenSequencedBlocksByDepth). */
void GenSequencedDepth(const FVector& Center, const FVector& Size, int32 Depth,
                       TArray<TPair<FVector, FVector>>& OutUnits)
{
    const int32 SideLen = 1 << Depth;
    const int32 Count = SideLen * SideLen;
    OutUnits.Reset(Count);

    const FVector SubSize = Size / double(SideLen);
    // Top-left quadrant centre is the base; +X first, then +Y.
    const FVector Base = Center - (Size * 0.5) + (SubSize * 0.5);
    for (int32 I = 0; I < SideLen; ++I)
    {
        for (int32 J = 0; J < SideLen; ++J)
        {
            OutUnits.Emplace(
                FVector(Base.X + SubSize.X * I, Base.Y + SubSize.Y * J, Center.Z),
                SubSize);
        }
    }
}

TArray<FNeuroMapCaptureUnit> StampIndices(
    TArray<TArray<TPair<FVector, FVector>>>&& PerDepth)
{
    TArray<FNeuroMapCaptureUnit> Out;
    int32 Global = 0;
    for (int32 Depth = 0; Depth < PerDepth.Num(); ++Depth)
    {
        for (int32 Seq = 0; Seq < PerDepth[Depth].Num(); ++Seq)
        {
            FNeuroMapCaptureUnit Unit;
            Unit.CenterCm = PerDepth[Depth][Seq].Key;
            Unit.SizeCm = PerDepth[Depth][Seq].Value;
            Unit.Depth = Depth;
            Unit.SeqIndex = Seq;
            Unit.GlobalIndex = Global++;
            Out.Add(MoveTemp(Unit));
        }
    }
    return Out;
}

} // anonymous namespace

TArray<FNeuroMapCaptureUnit> NeuroMapCaptureGrid::GenAllSubUnits(
    const FVector& CenterCm, const FVector& SizeCm, int32 MaxDepth)
{
    MaxDepth = FMath::Clamp(MaxDepth, 0, MaxSupportedDepth);

    TArray<TArray<TPair<FVector, FVector>>> PerDepth;
    PerDepth.AddDefaulted();
    PerDepth[0].Emplace(CenterCm, SizeCm);
    for (int32 Depth = 1; Depth <= MaxDepth; ++Depth)
    {
        TArray<TPair<FVector, FVector>> Level;
        for (const TPair<FVector, FVector>& Parent : PerDepth[Depth - 1])
        {
            GenFourQuadrants(Parent.Key, Parent.Value, Level);
        }
        PerDepth.Add(MoveTemp(Level));
    }
    return StampIndices(MoveTemp(PerDepth));
}

TArray<FNeuroMapCaptureUnit> NeuroMapCaptureGrid::GenAllSubUnitsSequenced(
    const FVector& CenterCm, const FVector& SizeCm, int32 MaxDepth)
{
    MaxDepth = FMath::Clamp(MaxDepth, 0, MaxSupportedDepth);

    TArray<TArray<TPair<FVector, FVector>>> PerDepth;
    PerDepth.AddDefaulted();
    PerDepth[0].Emplace(CenterCm, SizeCm);
    for (int32 Depth = 1; Depth <= MaxDepth; ++Depth)
    {
        TArray<TPair<FVector, FVector>> Level;
        GenSequencedDepth(CenterCm, SizeCm, Depth, Level);
        PerDepth.Add(MoveTemp(Level));
    }
    return StampIndices(MoveTemp(PerDepth));
}
