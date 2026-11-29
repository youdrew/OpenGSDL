#pragma once

#include "CoreMinimal.h"

/**
 * Quadtree subdivision for the aerial top-down capture (航拍图).
 *
 * WHAT THIS REPLICATES
 * --------------------
 * LegacyLevelEditor's LegacyCapturerUtilities (FCapturerUnit + GenAllSubUnits
 * [InSequenced]): one capture region (centre + size) recursively quartered on
 * the XY plane down to a requested depth, producing 1 + 4 + 16 + ... units.
 * This port keeps the geometry and the two orderings bit-identical - the
 * exported file names (Block_i / Depth_d_Block_k) are a consumer contract of
 * the Sunshine-side map pipeline this feature interoperates with.
 *
 * Like NeuroMapLevelGridModel, this header is pure FVector math: no Slate, no
 * engine globals, no LegacyEditor - unit-testable headlessly.
 */

/** One capture unit: a square ortho shot waiting to happen. */
struct NEUROMAPLEVELSEARCH_API FNeuroMapCaptureUnit
{
    /** World-space centre of the shot (camera XY; Z is the caller's concern). */
    FVector CenterCm = FVector::ZeroVector;

    /** World-space extent; X/Y carry the ortho square, Z rides along unchanged. */
    FVector SizeCm = FVector::ZeroVector;

    /** Quadtree depth: 0 = the root region, 1 = its four quadrants, ... */
    int32 Depth = 0;

    /** Row-major index inside this depth (the k in Depth_d_Block_k). */
    int32 SeqIndex = 0;

    /** Index in the flattened 0..N-1 output array (the i in Block_i). */
    int32 GlobalIndex = 0;
};

namespace NeuroMapCaptureGrid
{

/**
 * All units from depth 0 to MaxDepth inclusive, in LegacyEditor's BFS order:
 * [0] root, [1..4] depth-1 quadrants (left-top, right-top, right-bottom,
 * left-bottom), then each depth's quadrants parented by the previous depth's
 * order. MaxDepth <= 0 yields just the root; depths above 5 are clamped
 * (LegacyEditor's own commandlet documents 5 as the practical ceiling).
 */
NEUROMAPLEVELSEARCH_API TArray<FNeuroMapCaptureUnit> GenAllSubUnits(
    const FVector& CenterCm, const FVector& SizeCm, int32 MaxDepth);

/**
 * The same unit SET as GenAllSubUnits, but each depth's units are laid out
 * row-major (top-left origin, +X first then +Y) instead of quadtree order -
 * LegacyEditor's "Sequenced" naming variant for the Depth_d_Block_k files.
 */
NEUROMAPLEVELSEARCH_API TArray<FNeuroMapCaptureUnit> GenAllSubUnitsSequenced(
    const FVector& CenterCm, const FVector& SizeCm, int32 MaxDepth);

} // namespace NeuroMapCaptureGrid
