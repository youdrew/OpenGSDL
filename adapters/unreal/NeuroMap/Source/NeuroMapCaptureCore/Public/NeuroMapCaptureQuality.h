#pragma once

#include "CoreMinimal.h"

class UWorld;
class UPrimitiveComponent;

/**
 * Shared capture render-quality knobs.
 *
 * NeuroMap renders capture frames through TWO backends: the offline commandlet
 * (NeuroMapOfflineCaptureCommandlet) and the in-editor level viewport
 * (NeuroMapView). Any render setting that must look the SAME through both
 * backends belongs HERE, defined exactly once, so a change is made in a single
 * place and the two backends can never drift apart - a value tuned for one but
 * forgotten on the other is exactly the "fix the same bug twice" class of bug
 * this module exists to prevent.
 */
namespace NeuroMapCapture
{
    /**
     * Capture-time multiplier for landscape-grass cull distance.
     *
     * Landscape grass has its OWN cull radius (grass.CullDistanceScale x each
     * grass type's EndCullDistance). Neither Cinematic scalability nor
     * r.ViewDistanceScale extends it, so at the default 1.0 the distant ground
     * reads bare in the 252m corner-overview shots. Capture pays no interactive
     * frame budget, so the radius is pushed out. This is the ONE place the
     * value is defined; tune it here and both backends follow.
     */
    NEUROMAPCAPTURECORE_API extern const float CaptureGrassCullDistanceScale;

    /**
     * Set grass.CullDistanceScale to CaptureGrassCullDistanceScale with
     * SetByCode priority (so a Cinematic-scalability apply cannot pull it back
     * down). No-op when the cvar is absent. Intended for the throwaway
     * commandlet process, which exits after the sweep and so never restores.
     */
    NEUROMAPCAPTURECORE_API void ApplyCaptureGrassCull();

    /**
     * RAII form for the LIVE editor viewport: applies the capture grass cull on
     * construction and restores the artist's previous value on destruction, so
     * an in-editor capture leaves the running session exactly as it found it.
     * Declare one on the stack for the duration of a capture render.
     */
    struct NEUROMAPCAPTURECORE_API FScopedCaptureGrassCull
    {
        FScopedCaptureGrassCull();
        ~FScopedCaptureGrassCull();

        FScopedCaptureGrassCull(const FScopedCaptureGrassCull&) = delete;
        FScopedCaptureGrassCull& operator=(const FScopedCaptureGrassCull&) = delete;

    private:
        float PreviousValue = 1.0f;
        bool bRestore = false;
    };

    /** What one capture-time post-process sweep found and changed. */
    struct FPostProcessSweep
    {
        int32 Volumes = 0;      // APostProcessVolume actors seen in the world
        int32 Components = 0;   // UPostProcessComponent instances seen
        int32 Disabled = 0;     // of those, how many were on and got turned off
        int32 Unbound = 0;      // of THOSE, how many were infinite-extent
        /** Names of the unbound carriers, for the capture log. An unbound
         *  volume grades every pixel no matter where the camera stands, so it
         *  is the one worth naming when a shot comes out wrong. */
        TArray<FString> UnboundNames;
    };

    /**
     * Turn off every post-process carrier loaded in World and report what was
     * hit. Both backends call this so a capture is graded identically whether
     * it came from the commandlet or the live viewport.
     *
     * Covers APostProcessVolume AND UPostProcessComponent: they share no base
     * class that owns bEnabled, but they blend into the view through the same
     * IInterface_PostProcessVolume path, so covering only one leaves a hole.
     *
     * When OutSaved is given, each carrier's prior bEnabled is recorded there
     * (once - repeated sweeps de-dup) so RestoreCapturePostProcess can put the
     * world back exactly as it was. The live editor MUST pass it; the
     * throwaway commandlet process may pass nullptr.
     *
     * bEnabled is assigned directly - no Modify(), no PostEditChange - so a
     * sweep never dirties a package (same contract as the tile loader).
     */
    NEUROMAPCAPTURECORE_API FPostProcessSweep DisableCapturePostProcess(
        UWorld* World, TMap<TWeakObjectPtr<UObject>, bool>* OutSaved = nullptr);

    /** What one capture-time world-environment sweep found and changed. */
    struct FEnvironmentSweep
    {
        int32 SkyAtmospheres = 0;      // seen in STREAMED levels (not persistent)
        int32 HeightFogs = 0;
        int32 DirectionalLights = 0;
        int32 SkyLights = 0;
        int32 Hidden = 0;              // of those, how many were on and got hidden
        TArray<FString> HiddenNames;   // owning actor names, for the capture log
    };

    /**
     * Hide every world-environment actor that a STREAMED sublevel brought in,
     * leaving only the persistent level's lighting. Reported and restored the
     * same way as the post-process sweep.
     *
     * Covers sky atmosphere, exponential/atmospheric height fog, directional
     * lights and sky lights. These are all singleton-ish global environments:
     * the renderer keeps one of each, so a second copy arriving with a streamed
     * tile silently changes the whole frame - sun colour, sky, inscatter - for
     * every capture in that tile's neighbourhood while the tiles next door
     * render with the persistent lighting alone. Measured 2026-07-29 on WLarge_N:
     * the persistent map owns exactly one DirectionalLight + one SkyLight and
     * NO atmosphere or fog, but Heightmap_x2_y2_4_1 carries a SkyAtmosphere and
     * two ExponentialHeightFogs - so its 9-tile ring exported cold and blue
     * (mean luma 54-101) against 115-155 for the rest of the parcel, with the
     * seam landing exactly on the sublevel grid.
     *
     * Ownership is the discriminator, not class: an actor whose GetLevel() is
     * World->PersistentLevel is the map's intended lighting and is left alone.
     * That is what makes this safe to run unconditionally - it can only ever
     * remove environments the capture was not supposed to see.
     *
     * Switched off through component visibility (MarkRenderStateDirty, no
     * Modify), so a sweep never dirties a package.
     */
    NEUROMAPCAPTURECORE_API FEnvironmentSweep DisableCaptureWorldEnvironment(
        UWorld* World, TMap<TWeakObjectPtr<UObject>, bool>* OutSaved = nullptr);

    /** Restore everything recorded by either sweep above and empty the
     *  registry; each entry is put back the way it was switched off (volume
     *  bEnabled vs component visibility). Returns how many were restored -
     *  entries whose level was unloaded meanwhile are silently skipped. */
    NEUROMAPCAPTURECORE_API int32 RestoreCaptureOverrides(
        TMap<TWeakObjectPtr<UObject>, bool>& Saved);

    /**
     * Transparent-only primitives excluded from a hit-mask pass.
     *
     * UE4 hit proxies write depth and ids without alpha blending. A translucent
     * water plane would otherwise become an opaque occluder and claim pixels
     * whose beauty image shows the terrain or sky behind it. Mixed-material
     * primitives stay present so their opaque sections are not lost.
     */
    struct NEUROMAPCAPTURECORE_API FHitMaskTransparencySweep
    {
        int32 ActorCount = 0;
        TArray<TWeakObjectPtr<UPrimitiveComponent>> Primitives;

        void SetVisible(bool bVisible) const;
    };

    /** Cache the currently visible primitives whose material slots are all
     *  translucent. Call after the relevant levels are loaded, then hide only
     *  around the id pass and restore immediately afterwards. */
    NEUROMAPCAPTURECORE_API FHitMaskTransparencySweep
        FindHitMaskTransparentPrimitives(UWorld* World);
}
