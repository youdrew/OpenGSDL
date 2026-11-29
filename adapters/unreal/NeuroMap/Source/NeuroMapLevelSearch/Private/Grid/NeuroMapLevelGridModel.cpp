#include "Grid/NeuroMapLevelGridModel.h"

namespace
{
    /** True when Str is non-empty and every character is an ASCII digit. */
    bool IsAllDigits(const FString& Str)
    {
        if (Str.IsEmpty())
        {
            return false;
        }
        for (const TCHAR Ch : Str)
        {
            if (Ch < TEXT('0') || Ch > TEXT('9'))
            {
                return false;
            }
        }
        return true;
    }
}

int32 FNeuroMapLevelGridModel::DecodeAxisIndex(const FString& Digits)
{
    if (!IsAllDigits(Digits))
    {
        return 0;
    }

    // Leading zero on a multi-digit run is LegacyEditor's stand-in for '-', because a
    // package name cannot contain a minus. "01" -> -1.
    if (Digits.Len() > 1 && Digits[0] == TEXT('0'))
    {
        return -FCString::Atoi(*Digits.RightChop(1));
    }
    return FCString::Atoi(*Digits);
}

FString FNeuroMapLevelGridModel::EncodeAxisIndex(int32 Value)
{
    if (Value < 0)
    {
        return FString::Printf(TEXT("0%d"), -Value);
    }
    return FString::FromInt(Value);
}

bool FNeuroMapLevelGridModel::ParseLevelName(const FString& LevelName, FNeuroMapLevelCoord& OutCoord, FString& OutPrefix)
{
    // Split from the right into: <Prefix>_x<BX>_y<BY> _ <I> _ <J>
    // Hand-rolled rather than FRegexMatcher: this runs once per level on a 5.5k
    // roster, and a regex here measured slower than the whole rest of Build().
    int32 SplitJ = INDEX_NONE;
    if (!LevelName.FindLastChar(TEXT('_'), SplitJ))
    {
        return false;
    }
    const FString JPart = LevelName.Mid(SplitJ + 1);
    const FString Head = LevelName.Left(SplitJ);

    int32 SplitI = INDEX_NONE;
    if (!Head.FindLastChar(TEXT('_'), SplitI))
    {
        return false;
    }
    const FString IPart = Head.Mid(SplitI + 1);
    const FString BlockPart = Head.Left(SplitI);

    if (!IsAllDigits(IPart) || !IsAllDigits(JPart))
    {
        return false;
    }

    // BlockPart must end in _x<digits>_y<digits>.
    int32 SplitY = INDEX_NONE;
    if (!BlockPart.FindLastChar(TEXT('_'), SplitY))
    {
        return false;
    }
    const FString YToken = BlockPart.Mid(SplitY + 1);
    const FString XHead = BlockPart.Left(SplitY);

    int32 SplitX = INDEX_NONE;
    if (!XHead.FindLastChar(TEXT('_'), SplitX))
    {
        return false;
    }
    const FString XToken = XHead.Mid(SplitX + 1);
    const FString PrefixPart = XHead.Left(SplitX);

    if (PrefixPart.IsEmpty())
    {
        return false;
    }
    if (XToken.Len() < 2 || XToken[0] != TEXT('x') || YToken.Len() < 2 || YToken[0] != TEXT('y'))
    {
        return false;
    }

    const FString XDigits = XToken.RightChop(1);
    const FString YDigits = YToken.RightChop(1);
    if (!IsAllDigits(XDigits) || !IsAllDigits(YDigits))
    {
        return false;
    }

    OutCoord.BlockX = DecodeAxisIndex(XDigits);
    OutCoord.BlockY = DecodeAxisIndex(YDigits);
    OutCoord.SubI = FCString::Atoi(*IPart);
    OutCoord.SubJ = FCString::Atoi(*JPart);
    OutPrefix = PrefixPart;
    return true;
}

bool FNeuroMapLevelGridModel::FindBaseGridLevelName(
    const FString& SpecialLevelName, FString& OutBaseLevelName)
{
    OutBaseLevelName.Reset();
    int32 Cut = SpecialLevelName.Len();
    while (Cut > 0)
    {
        const FString Candidate = SpecialLevelName.Left(Cut);
        FNeuroMapLevelCoord Coord;
        FString Prefix;
        if (ParseLevelName(Candidate, Coord, Prefix))
        {
            OutBaseLevelName = Candidate;
            return true;
        }

        const int32 Previous = SpecialLevelName.Find(
            TEXT("_"), ESearchCase::CaseSensitive, ESearchDir::FromEnd, Cut - 1);
        if (Previous == INDEX_NONE)
        {
            break;
        }
        Cut = Previous;
    }
    return false;
}

bool FNeuroMapLevelGridModel::ParseBlockPrefix(
    const FString& LevelName, int32& OutBlockX, int32& OutBlockY)
{
    const int32 XToken = LevelName.Find(TEXT("_x"), ESearchCase::IgnoreCase);
    if (XToken == INDEX_NONE)
    {
        return false;
    }
    const int32 YToken = LevelName.Find(
        TEXT("_y"), ESearchCase::IgnoreCase, ESearchDir::FromStart, XToken + 2);
    if (YToken == INDEX_NONE)
    {
        return false;
    }

    int32 XEnd = YToken;
    int32 YEnd = LevelName.Find(
        TEXT("_"), ESearchCase::CaseSensitive, ESearchDir::FromStart, YToken + 2);
    if (YEnd == INDEX_NONE)
    {
        YEnd = LevelName.Len();
    }

    const FString XDigits = LevelName.Mid(XToken + 2, XEnd - (XToken + 2));
    const FString YDigits = LevelName.Mid(YToken + 2, YEnd - (YToken + 2));
    if (!IsAllDigits(XDigits) || !IsAllDigits(YDigits))
    {
        return false;
    }

    OutBlockX = DecodeAxisIndex(XDigits);
    OutBlockY = DecodeAxisIndex(YDigits);
    return true;
}

FString FNeuroMapLevelGridModel::MakeLevelName(const FString& InPrefix, const FNeuroMapLevelCoord& Coord)
{
    return FString::Printf(TEXT("%s_x%s_y%s_%d_%d"),
        *InPrefix,
        *EncodeAxisIndex(Coord.BlockX),
        *EncodeAxisIndex(Coord.BlockY),
        Coord.SubI,
        Coord.SubJ);
}

FIntPoint FNeuroMapLevelGridModel::EstimateNominalWorldTileSize(
    const TMap<FString, FIntPoint>& SurfaceTilePositions,
    int32 DefaultTileSizeCm)
{
    TArray<int32> WorldXSteps;
    TArray<int32> WorldYSteps;
    for (const TPair<FString, FIntPoint>& Pair : SurfaceTilePositions)
    {
        FNeuroMapLevelCoord Coord;
        FString Prefix;
        if (!ParseLevelName(Pair.Key, Coord, Prefix))
        {
            continue;
        }

        FNeuroMapLevelCoord Neighbour = Coord;
        ++Neighbour.SubJ;
        if (const FIntPoint* Position = SurfaceTilePositions.Find(
                MakeLevelName(Prefix, Neighbour)))
        {
            const int32 Step = FMath::Abs(Position->X - Pair.Value.X);
            if (Step > 100)
            {
                WorldXSteps.Add(Step);
            }
        }

        Neighbour = Coord;
        ++Neighbour.SubI;
        if (const FIntPoint* Position = SurfaceTilePositions.Find(
                MakeLevelName(Prefix, Neighbour)))
        {
            const int32 Step = FMath::Abs(Position->Y - Pair.Value.Y);
            if (Step > 100)
            {
                WorldYSteps.Add(Step);
            }
        }
    }

    const auto MedianStep = [](TArray<int32>& Steps) -> int32
    {
        if (Steps.Num() == 0)
        {
            return 0;
        }
        Steps.Sort();
        return Steps[Steps.Num() / 2];
    };

    int32 SurfaceSizeX = MedianStep(WorldXSteps);
    int32 SurfaceSizeY = MedianStep(WorldYSteps);
    if (SurfaceSizeX <= 0)
    {
        SurfaceSizeX = SurfaceSizeY > 0 ? SurfaceSizeY : DefaultTileSizeCm;
    }
    if (SurfaceSizeY <= 0)
    {
        SurfaceSizeY = SurfaceSizeX > 0 ? SurfaceSizeX : DefaultTileSizeCm;
    }
    return FIntPoint(SurfaceSizeX, SurfaceSizeY);
}

bool FNeuroMapLevelGridModel::FindSurfaceTileAtPosition(
    const TMap<FString, FIntPoint>& SurfaceTileMinCm,
    const FIntPoint& TileSizeCm,
    const FVector2D& WorldPointCm,
    FString& OutLevelName)
{
    OutLevelName.Reset();
    if (TileSizeCm.X <= 0 || TileSizeCm.Y <= 0
        || !FMath::IsFinite(WorldPointCm.X) || !FMath::IsFinite(WorldPointCm.Y))
    {
        return false;
    }

    bool bFound = false;
    for (const TPair<FString, FIntPoint>& Pair : SurfaceTileMinCm)
    {
        FNeuroMapLevelCoord Coord;
        FString TilePrefix;
        if (!ParseLevelName(Pair.Key, Coord, TilePrefix))
        {
            continue;
        }

        // Half-open on both axes so two abutting tiles never both claim the
        // shared edge. Compared in double: the tile mins are integer cm and the
        // sum min + size must not round before the edge test.
        const double MinX = Pair.Value.X;
        const double MinY = Pair.Value.Y;
        if (WorldPointCm.X < MinX || WorldPointCm.X >= MinX + TileSizeCm.X
            || WorldPointCm.Y < MinY || WorldPointCm.Y >= MinY + TileSizeCm.Y)
        {
            continue;
        }
        if (!bFound || Pair.Key < OutLevelName)
        {
            OutLevelName = Pair.Key;
            bFound = true;
        }
    }
    return bFound;
}

bool FNeuroMapLevelGridModel::IsUsableSpecialWorldBounds(
    const FVector2D& WorldMinCm,
    const FVector2D& WorldMaxCm)
{
    if (!FMath::IsFinite(WorldMinCm.X) || !FMath::IsFinite(WorldMinCm.Y)
        || !FMath::IsFinite(WorldMaxCm.X) || !FMath::IsFinite(WorldMaxCm.Y)
        || WorldMaxCm.X <= WorldMinCm.X || WorldMaxCm.Y <= WorldMinCm.Y)
    {
        return false;
    }

    // Keep bootstrap consistent with vector_atlas.level_markers: a scene box
    // may span at most one 2,016 m parcel. Only the exact failed-lookup box is
    // a sentinel; a real scene can legitimately be centred at the origin.
    constexpr float MaxSceneSizeCm = 201600.0f;
    const FVector2D Size = WorldMaxCm - WorldMinCm;
    const FVector2D Centre = (WorldMinCm + WorldMaxCm) * 0.5f;
    return Size.X <= MaxSceneSizeCm && Size.Y <= MaxSceneSizeCm
        && !(Centre.X == 0.0f && Centre.Y == 0.0f
             && Size.X == 1000.0f && Size.Y == 1000.0f);
}

FVector2D FNeuroMapLevelGridModel::ProjectWorldPointToCell(
    const FVector2D& WorldPointCm,
    const FVector2D& WorldMinCm,
    const FVector2D& WorldMaxCm)
{
    const FVector2D Size = WorldMaxCm - WorldMinCm;
    if (Size.X <= 1.0f || Size.Y <= 1.0f)
    {
        return FVector2D(0.5f, 0.5f);
    }

    const float RowFraction = FMath::Clamp(
        (WorldPointCm.X - WorldMinCm.X) / Size.X, 0.001f, 0.999f);
    const float ColFraction = FMath::Clamp(
        1.0f - (WorldPointCm.Y - WorldMinCm.Y) / Size.Y, 0.001f, 0.999f);
    return FVector2D(ColFraction, RowFraction);
}

void FNeuroMapLevelGridModel::Reset()
{
    Rows = 0;
    Cols = 0;
    DivisionSize = FIntPoint(1, 1);
    MinBlockX = 0;
    MinBlockY = 0;
    Prefix.Reset();
    Cells.Reset();
    ExtraLevels.Reset();
    CellGrid.Reset();
    NameToCell.Reset();
}

int32 FNeuroMapLevelGridModel::RowOf(const FNeuroMapLevelCoord& Coord) const
{
    // Rows run along BlockX, then along J - both ascending, so the two halves
    // agree and consecutive blocks abut. See the header's ORIENTATION note for
    // why this is NOT the world-Y axis.
    return (Coord.BlockX - MinBlockX) * GetRowsPerBlock() + Coord.SubJ;
}

int32 FNeuroMapLevelGridModel::ColOf(const FNeuroMapLevelCoord& Coord) const
{
    // Columns run along BlockY ascending but along I DESCENDING. The reversal is
    // load-bearing: I ascends toward world +Y while BlockY ascends toward world
    // -Y, so without it every block would read mirrored against its neighbours.
    const int32 ColsPerBlock = GetColsPerBlock();
    const int32 ReversedI = (ColsPerBlock - 1) - Coord.SubI;
    return (Coord.BlockY - MinBlockY) * ColsPerBlock + ReversedI;
}

void FNeuroMapLevelGridModel::Build(const TArray<FString>& LevelNames, FIntPoint InDivisionSize)
{
    Reset();

    // Pass 1: parse, and learn the real extents before committing to a layout.
    struct FParsed
    {
        FString Name;
        FNeuroMapLevelCoord Coord;
    };
    TArray<FParsed> Parsed;
    Parsed.Reserve(LevelNames.Num());

    bool bAny = false;
    int32 MaxBlockX = 0;
    int32 MaxBlockY = 0;
    int32 MaxSubI = 0;
    int32 MaxSubJ = 0;

    for (const FString& Name : LevelNames)
    {
        FNeuroMapLevelCoord Coord;
        FString ThisPrefix;
        if (!ParseLevelName(Name, Coord, ThisPrefix))
        {
            ExtraLevels.Add(Name);
            continue;
        }

        if (Prefix.IsEmpty())
        {
            Prefix = ThisPrefix;
        }
        else if (Prefix != ThisPrefix)
        {
            // A second naming family would need its own grid; there is exactly one
            // ("Heightmap") in this world. Park the outsider rather than letting it
            // collide with a real cell.
            ExtraLevels.Add(Name);
            continue;
        }

        if (!bAny)
        {
            MinBlockX = MaxBlockX = Coord.BlockX;
            MinBlockY = MaxBlockY = Coord.BlockY;
            bAny = true;
        }
        else
        {
            MinBlockX = FMath::Min(MinBlockX, Coord.BlockX);
            MaxBlockX = FMath::Max(MaxBlockX, Coord.BlockX);
            MinBlockY = FMath::Min(MinBlockY, Coord.BlockY);
            MaxBlockY = FMath::Max(MaxBlockY, Coord.BlockY);
        }
        MaxSubI = FMath::Max(MaxSubI, Coord.SubI);
        MaxSubJ = FMath::Max(MaxSubJ, Coord.SubJ);

        Parsed.Add({ Name, Coord });
    }

    if (!bAny)
    {
        return;
    }

    // Treat LegacyEditor's DivisionSize as a lower bound only. If the roster shows a
    // sub-index past it, widen - a clipped grid loses tiles with no diagnostic,
    // which is far worse than a slightly too generous one.
    DivisionSize.X = FMath::Max(FMath::Max(InDivisionSize.X, 1), MaxSubJ + 1);
    DivisionSize.Y = FMath::Max(FMath::Max(InDivisionSize.Y, 1), MaxSubI + 1);

    Rows = (MaxBlockX - MinBlockX + 1) * GetRowsPerBlock();
    Cols = (MaxBlockY - MinBlockY + 1) * GetColsPerBlock();

    CellGrid.Init(INDEX_NONE, Rows * Cols);
    Cells.Reserve(Parsed.Num());
    NameToCell.Reserve(Parsed.Num());

    // Pass 2: place. Row/col are only computable now that DivisionSize is final.
    for (const FParsed& P : Parsed)
    {
        FNeuroMapGridCell Cell;
        Cell.LevelName = P.Name;
        Cell.Coord = P.Coord;
        Cell.Row = RowOf(P.Coord);
        Cell.Col = ColOf(P.Coord);

        if (Cell.Row < 0 || Cell.Row >= Rows || Cell.Col < 0 || Cell.Col >= Cols)
        {
            ExtraLevels.Add(P.Name);
            continue;
        }

        const int32 Flat = Cell.Row * Cols + Cell.Col;
        if (CellGrid[Flat] != INDEX_NONE)
        {
            // Two levels claiming one cell means the naming scheme was violated.
            // Keep the first and park the duplicate; overwriting would make one
            // level silently unreachable from the grid.
            ExtraLevels.Add(P.Name);
            continue;
        }

        const int32 Index = Cells.Add(MoveTemp(Cell));
        CellGrid[Flat] = Index;
        NameToCell.Add(Cells[Index].LevelName, Index);
    }
}

const FNeuroMapGridCell* FNeuroMapLevelGridModel::CellAt(int32 Row, int32 Col) const
{
    if (Row < 0 || Row >= Rows || Col < 0 || Col >= Cols)
    {
        return nullptr;
    }
    const int32 Index = CellGrid[Row * Cols + Col];
    return Index == INDEX_NONE ? nullptr : &Cells[Index];
}

const FNeuroMapGridCell* FNeuroMapLevelGridModel::FindCell(const FString& LevelName) const
{
    const int32* Index = NameToCell.Find(LevelName);
    return Index ? &Cells[*Index] : nullptr;
}

void FNeuroMapLevelGridModel::AppendBlockSelection(
    const FNeuroMapGridCell& Cell,
    TArray<FString>& InOutNames,
    TSet<FString>& InOutSeen) const
{
    for (const FNeuroMapGridCell& Candidate : Cells)
    {
        if (Candidate.Coord.BlockX == Cell.Coord.BlockX &&
            Candidate.Coord.BlockY == Cell.Coord.BlockY &&
            !InOutSeen.Contains(Candidate.LevelName))
        {
            InOutSeen.Add(Candidate.LevelName);
            InOutNames.Add(Candidate.LevelName);
        }
    }
}

void FNeuroMapLevelGridModel::AppendRangeSelection(
    const FNeuroMapGridCell& Anchor,
    const FNeuroMapGridCell& Current,
    bool bWholeBlocks,
    TArray<FString>& InOutNames,
    TSet<FString>& InOutSeen) const
{
    int32 MinCol = FMath::Min(Anchor.Col, Current.Col);
    int32 MaxCol = FMath::Max(Anchor.Col, Current.Col);
    int32 MinRow = FMath::Min(Anchor.Row, Current.Row);
    int32 MaxRow = FMath::Max(Anchor.Row, Current.Row);

    if (bWholeBlocks)
    {
        const int32 ColsPerBlock = FMath::Max(1, GetColsPerBlock());
        const int32 RowsPerBlock = FMath::Max(1, GetRowsPerBlock());
        MinCol = (MinCol / ColsPerBlock) * ColsPerBlock;
        MaxCol = ((MaxCol / ColsPerBlock) + 1) * ColsPerBlock - 1;
        MinRow = (MinRow / RowsPerBlock) * RowsPerBlock;
        MaxRow = ((MaxRow / RowsPerBlock) + 1) * RowsPerBlock - 1;
    }

    for (int32 Row = MinRow; Row <= MaxRow; ++Row)
    {
        for (int32 Col = MinCol; Col <= MaxCol; ++Col)
        {
            if (const FNeuroMapGridCell* Cell = CellAt(Row, Col))
            {
                if (!InOutSeen.Contains(Cell->LevelName))
                {
                    InOutSeen.Add(Cell->LevelName);
                    InOutNames.Add(Cell->LevelName);
                }
            }
        }
    }
}
