#pragma once

#include "CoreMinimal.h"

/**
 * The spatial model behind the WorldComposition map grid.
 *
 * WHAT THIS REPLICATES
 * --------------------
 * LegacyLevelEditor's WorldComposition widget draws the large world as a grid of
 * level tiles. That layout is not stored anywhere - it is DERIVED FROM THE LEVEL
 * NAME. A grid level is named
 *
 *     Heightmap_x<BX>_y<BY>_<I>_<J>
 *
 * where (BX, BY) is the block index and (I, J) the sub-index inside the block.
 * The engine-side truth for this is LegacyBlock (LegacyLevelEditor/LevelProxy/
 * LegacyBlock.h): a "block" is one World Composition tile (Heightmap_x0_y0) that is
 * further divided DivisionSize.X * DivisionSize.Y ways into the levels artists
 * actually edit. On this project that is 8x8, giving N blocks * 64 grid
 * levels.
 *
 * TWO ENCODINGS THAT WILL BITE YOU
 * --------------------------------
 * 1. A LEADING ZERO IS A MINUS SIGN. LegacyEditor cannot put '-' in a package name,
 *    so it writes negative axis indices with a leading '0': x01 means BX = -1,
 *    x0 means 0, x12 means 12, x012 means -12. See
 *    FRegexExtractorFIntPoint::ExtractBlockIndex (Util.cpp) for the read side and
 *    GetBlockIndexFromIntPoint for the write side. Read "x01" as 1 and every tile
 *    west of the origin lands in the wrong column.
 *
 * 2. THE SUB-INDEX IS (Y, X), NOT (X, Y). In LegacyBlock::GetSubLevelBoundingBox the
 *    offset is FVector(SubIndex.Y * Size, SubIndex.X * Size, 0) - so J (the
 *    second number in the name) moves you along world X, and I (the first) along
 *    world Y. Verified against LegacyEditor's own GetLevelPosAndSize2D over all
 *    grid levels.
 *
 * ORIENTATION - NOT NORTH-UP
 * --------------------------
 * The grid is NOT a north-up map, and trying to make it one is the bug this
 * comment exists to prevent. The convention below is the one the artists' own
 * tooling uses, and it is TRANSPOSED relative to a geographic map:
 *
 *     screen ROW    grows with BLOCK X, then with J   (the 4th name token)
 *     screen COLUMN grows with BLOCK Y, then with -I  (the 3rd token, reversed)
 *
 * so BX = min is the top row, BY = min the leftmost column: x0_y0 and x0_y1 sit
 * SIDE BY SIDE, not stacked. Mapped back through fact 2 above, screen-down is
 * world +X and screen-right is world -Y - i.e. the world rotated, which is why
 * "row must follow world Y" reasoning produces a plausible-looking but wrong
 * layout. Both halves of each axis agree (block-level and sub-level), which is
 * what makes neighbouring blocks abut instead of each block reading reversed.
 *
 * The reference implementation is the render_monitor SPA: layout.py documents the
 * name as _x{X}_y{Y}_{R}_{C} with R = row and C = col, store.py calls sub_ix the
 * "sublevel row index", and the SPA fills cells[iy][ix] then reads it back as
 * cells[iy][7 - ix] under "COLUMNS = parcel Y, ROWS = parcel X". Asserted against
 * that convention over the real roster by FNeuroMapLevelGridWorldOrderTest.
 *
 * WHY A MODEL AND NOT WIDGETS
 * ---------------------------
 * LegacyEditor nests UniformGridPanels (WorldComposition -> TopGridView of
 * WorldCompoeitionBlockItem -> BlockGrid of WorldCompositionLevelItem), which
 * means ~5200 live UMG widgets. It pays for that with machinery this module does
 * not need: TickGenSubItems / GenSubLevelsItemsStep / StepCount / FlagTickGenning
 * spread construction across ticks, and AllWidgets / InclusiveWidgets pool rows.
 * Here the grid is one painted Slate widget over this model, so there is nothing
 * to pool and nothing to amortise.
 *
 * This header is deliberately free of Slate AND of LegacyEditor: it is pure string ->
 * integer math, so the naming rules above are unit-testable without an editor.
 */

/** Where one level sits in LegacyEditor's block/sub-block naming scheme. */
struct NEUROMAPLEVELSEARCH_API FNeuroMapLevelCoord
{
    /** Block index, already decoded - so this really can be negative. */
    int32 BlockX = 0;
    int32 BlockY = 0;

    /** Sub-index inside the block. I is the world-Y axis, J the world-X axis. */
    int32 SubI = 0;
    int32 SubJ = 0;

    bool operator==(const FNeuroMapLevelCoord& Other) const
    {
        return BlockX == Other.BlockX && BlockY == Other.BlockY
            && SubI == Other.SubI && SubJ == Other.SubJ;
    }
};

/** One occupied grid cell: a level plus its screen-space row/column. */
struct NEUROMAPLEVELSEARCH_API FNeuroMapGridCell
{
    FString LevelName;
    FNeuroMapLevelCoord Coord;

    /** Row 0 is the lowest BlockX, Col 0 the lowest BlockY - see ORIENTATION. */
    int32 Row = 0;
    int32 Col = 0;
};

/**
 * A built grid: the cell rectangle, plus lookups both ways (name <-> row/col).
 *
 * Build() is total - it never rejects a roster. Names that do not parse are not
 * errors: this world holds 394 of them (underground levels like
 * Heightmap_x0_y3_1_2_msd05_zxn_dixia, plus standalone ones like FGDDG_dixia).
 * They have no grid position and are collected into ExtraLevels, mirroring the
 * separate "other levels" panel LegacyEditor keeps for them
 * (panel_otherlevels_root / OtherLevelInfo). Dropping them silently would hide
 * 7% of the world.
 */
class NEUROMAPLEVELSEARCH_API FNeuroMapLevelGridModel
{
public:
    /**
     * Decode one axis index. Leading zero means negative (see header notes):
     * "0" -> 0, "01" -> -1, "12" -> 12, "012" -> -12.
     */
    static int32 DecodeAxisIndex(const FString& Digits);

    /** Inverse of DecodeAxisIndex: -1 -> "01", 0 -> "0", 12 -> "12". */
    static FString EncodeAxisIndex(int32 Value);

    /**
     * Parse "<Prefix>_x<BX>_y<BY>_<I>_<J>" exactly.
     *
     * Anchored at both ends on purpose. LegacyEditor's own ExtractLevelName is
     * UNanchored, so it happily matches the Heightmap_x0_y3_1_2 prefix of
     * Heightmap_x0_y3_1_2_msd05_zxn_dixia and would place an underground level
     * on top of the surface tile that owns that cell. We require a full match and
     * route the rest to ExtraLevels instead.
     */
    static bool ParseLevelName(const FString& LevelName, FNeuroMapLevelCoord& OutCoord, FString& OutPrefix);

    /**
     * Longest grid-name prefix of a tagged/special level. For example
     * Heightmap_x0_y3_1_2_msd05_zxn_dixia -> Heightmap_x0_y3_1_2.
     */
    static bool FindBaseGridLevelName(const FString& SpecialLevelName, FString& OutBaseLevelName);

    /** Extract the _x<BX>_y<BY> block prefix from an arbitrary special name. */
    static bool ParseBlockPrefix(const FString& LevelName, int32& OutBlockX, int32& OutBlockY);

    /** Compose a grid level name back from its parts. */
    static FString MakeLevelName(const FString& Prefix, const FNeuroMapLevelCoord& Coord);

    /**
     * Infer the nominal world-space cell size from adjacent named tile offsets.
     * Content bounds are deliberately not an input; they are not the tile grid.
     */
    static FIntPoint EstimateNominalWorldTileSize(
        const TMap<FString, FIntPoint>& SurfaceTilePositions,
        int32 DefaultTileSizeCm = 25200);

    /**
     * Which surface tile owns a world XY point? Pure geometry over the same
     * nominal rectangles the map draws: [min, min + TileSizeCm) per tile, where
     * min is the tile's WorldComposition AbsolutePosition in editor space.
     *
     * Only names ParseLevelName accepts take part, so tagged version scenes,
     * _DIFF levels and underground/standalone levels - whose rectangles overlap
     * the ground tile they hang off - can never be returned. Replaces the
     * reflective call to LegacyEditor's GetBlockAndLevelNameByPos for the position
     * converter's "load the ground tile" option.
     *
     * Deliberately strict: a point outside every tile (a hole in a half-authored
     * block, or off the edge of the world) returns false instead of snapping to
     * the nearest edge tile, because loading a tile the camera is not above is
     * a surprise. If several prefixes share a rectangle the lexicographically
     * smallest name wins, so the answer never depends on TMap iteration order.
     */
    static bool FindSurfaceTileAtPosition(
        const TMap<FString, FIntPoint>& SurfaceTileMinCm,
        const FIntPoint& TileSizeCm,
        const FVector2D& WorldPointCm,
        FString& OutLevelName);

    /**
     * Bootstrap counterpart of vector_atlas.level_markers' raw scene-box rule:
     * finite positive dimensions, at most one 2,016 m parcel on both axes, and
     * not the exact (0,0) centre / 1,000 cm square failed-lookup placeholder.
     */
    static bool IsUsableSpecialWorldBounds(
        const FVector2D& WorldMinCm,
        const FVector2D& WorldMaxCm);

    /**
     * Project a world XY into one cell using the tool's rotated orientation.
     * Result.X is screen-column fraction (world -Y), Result.Y is row fraction
     * (world +X), clamped just inside the cell edge.
     */
    static FVector2D ProjectWorldPointToCell(
        const FVector2D& WorldPointCm,
        const FVector2D& WorldMinCm,
        const FVector2D& WorldMaxCm);

    /**
     * Build the grid from a roster.
     *
     * DivisionSize comes from LegacyEditor (GetDivisionSize, 8x8 here). It is only a
     * hint: the real extent is widened to whatever the roster actually contains,
     * so a stale or zeroed DivisionSize cannot silently clip tiles out of view.
     */
    void Build(const TArray<FString>& LevelNames, FIntPoint InDivisionSize);

    void Reset();

    int32 NumRows() const { return Rows; }
    int32 NumCols() const { return Cols; }

    /**
     * Mirrors LegacyEditor's FIntPoint, so the component names follow the SUB-INDEX,
     * not the screen: .X counts distinct J values, .Y counts distinct I values.
     * Because rows run along J and columns along I (see ORIENTATION), .X is the
     * per-block ROW count and .Y the per-block COLUMN count - use the two
     * accessors below rather than reading .X/.Y at a call site.
     */
    FIntPoint GetDivisionSize() const { return DivisionSize; }

    /** Rows contributed by one block (= number of distinct J values). */
    int32 GetRowsPerBlock() const { return DivisionSize.X; }

    /** Columns contributed by one block (= number of distinct I values). */
    int32 GetColsPerBlock() const { return DivisionSize.Y; }

    /**
     * The block coordinate the grid's row/column 0 belongs to. Block indices do
     * NOT start at zero on every world - W2K_A's blocks run x3..x5, W4K_B's
     * y2..y3 - so a row index alone cannot be turned back into the xN_yN a level
     * is actually named after without these. RowOf/ColOf subtract them; anything
     * that labels a block has to add them back.
     */
    int32 GetMinBlockX() const { return MinBlockX; }
    int32 GetMinBlockY() const { return MinBlockY; }

    /** Occupied cells only, row-major. Never contains ExtraLevels entries. */
    const TArray<FNeuroMapGridCell>& GetCells() const { return Cells; }

    /** Levels with no grid position (underground / standalone). */
    const TArray<FString>& GetExtraLevels() const { return ExtraLevels; }

    /** Null when that cell is empty or out of range. */
    const FNeuroMapGridCell* CellAt(int32 Row, int32 Col) const;

    /** Null when the name is unknown or has no grid position. */
    const FNeuroMapGridCell* FindCell(const FString& LevelName) const;

    /** Append occupied cells from one World Composition block in model order. */
    void AppendBlockSelection(const FNeuroMapGridCell& Cell,
                              TArray<FString>& InOutNames,
                              TSet<FString>& InOutSeen) const;

    /** Append an inclusive grid rectangle, optionally expanded to whole blocks. */
    void AppendRangeSelection(const FNeuroMapGridCell& Anchor,
                              const FNeuroMapGridCell& Current,
                              bool bWholeBlocks,
                              TArray<FString>& InOutNames,
                              TSet<FString>& InOutSeen) const;

    /** Screen row/col for a coord, independent of whether it is occupied. */
    int32 RowOf(const FNeuroMapLevelCoord& Coord) const;
    int32 ColOf(const FNeuroMapLevelCoord& Coord) const;

    /** The name prefix seen in the roster ("Heightmap"). Empty if none parsed. */
    const FString& GetPrefix() const { return Prefix; }

private:
    int32 Rows = 0;
    int32 Cols = 0;
    FIntPoint DivisionSize = FIntPoint(1, 1);

    /** Block index extents, needed to bring negative indices to a 0 base. */
    int32 MinBlockX = 0;
    int32 MinBlockY = 0;

    FString Prefix;

    TArray<FNeuroMapGridCell> Cells;
    TArray<FString> ExtraLevels;

    /** Row * Cols + Col -> index into Cells, INDEX_NONE when empty. */
    TArray<int32> CellGrid;

    TMap<FString, int32> NameToCell;
};
