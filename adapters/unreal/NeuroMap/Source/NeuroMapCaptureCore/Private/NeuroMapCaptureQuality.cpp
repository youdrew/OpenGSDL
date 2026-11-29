#include "NeuroMapCaptureQuality.h"
#include "NeuroMapCoreCompat.h"

#include "Components/DirectionalLightComponent.h"
#include "Components/ExponentialHeightFogComponent.h"
#include "Components/PostProcessComponent.h"
#include "Components/PrimitiveComponent.h"
#include "Components/SkyAtmosphereComponent.h"
#include "Components/SkyLightComponent.h"
#include "Engine/Level.h"
#include "Engine/PostProcessVolume.h"
#include "Engine/World.h"
#include "EngineUtils.h"
#include "GameFramework/Actor.h"
#include "HAL/IConsoleManager.h"
#include "MaterialShared.h"
#include "Materials/MaterialInterface.h"
#include "UObject/UObjectIterator.h"

namespace NeuroMapCapture
{
    // --- the one definition of the capture grass cull multiplier ------------
    // 8x the default cull radius clears the 252m overview corner shots without
    // forcing the whole map's grass. A live editor restores its own value
    // immediately after the shot via FScopedCaptureGrassCull.
    const float CaptureGrassCullDistanceScale = 8.0f;

    namespace
    {
        IConsoleVariable* GrassCullCVar()
        {
            // Landscape grass cull-distance multiplier (LandscapeGrass.cpp,
            // default 1.0, flagged ECVF_Scalability). Absent on a build with
            // no landscape grass, in which case every entry point no-ops.
            return IConsoleManager::Get().FindConsoleVariable(
                TEXT("grass.CullDistanceScale"));
        }

        // Set the float cvar through its string setter - the one Set overload
        // present across engine versions - with SetByCode so it outranks the
        // scalability groups (matches the commandlet's other capture cvars).
        void SetGrassCull(IConsoleVariable& CVar, float Value)
        {
            CVar.Set(*FString::SanitizeFloat(Value), ECVF_SetByCode);
        }
    }

    void ApplyCaptureGrassCull()
    {
        if (IConsoleVariable* CVar = GrassCullCVar())
        {
            SetGrassCull(*CVar, CaptureGrassCullDistanceScale);
        }
    }

    FScopedCaptureGrassCull::FScopedCaptureGrassCull()
    {
        if (IConsoleVariable* CVar = GrassCullCVar())
        {
            PreviousValue = CVar->GetFloat();
            bRestore = true;
            SetGrassCull(*CVar, CaptureGrassCullDistanceScale);
        }
    }

    FScopedCaptureGrassCull::~FScopedCaptureGrassCull()
    {
        if (bRestore)
        {
            if (IConsoleVariable* CVar = GrassCullCVar())
            {
                SetGrassCull(*CVar, PreviousValue);
            }
        }
    }

    // --- post-process carriers ---------------------------------------------
    namespace
    {
        // APostProcessVolume (an AVolume) and UPostProcessComponent (a
        // USceneComponent) both declare `uint32 bEnabled:1` but inherit it from
        // no common base, and a bitfield has no address - so the read/write
        // pair is spelled once here instead of at every call site.
        bool IsCarrierEnabled(const UObject* Obj)
        {
            if (const APostProcessVolume* V = Cast<APostProcessVolume>(Obj))
            {
                return V->bEnabled != 0;
            }
            if (const UPostProcessComponent* C = Cast<UPostProcessComponent>(Obj))
            {
                return C->bEnabled != 0;
            }
            return false;
        }

        // Restore/disable dispatcher for BOTH sweeps. UPostProcessComponent is
        // itself a USceneComponent, so it has to be matched before the generic
        // scene-component branch or a post-process carrier would be restored
        // through visibility and its bEnabled would stay false forever.
        void SetCarrierEnabled(UObject* Obj, bool bValue)
        {
            if (APostProcessVolume* V = Cast<APostProcessVolume>(Obj))
            {
                V->bEnabled = bValue;
            }
            else if (UPostProcessComponent* C = Cast<UPostProcessComponent>(Obj))
            {
                C->bEnabled = bValue;
            }
            else if (USceneComponent* S = Cast<USceneComponent>(Obj))
            {
                S->SetVisibility(bValue);
            }
        }

        bool IsCarrierUnbound(const UObject* Obj)
        {
            if (const APostProcessVolume* V = Cast<APostProcessVolume>(Obj))
            {
                return V->bUnbound != 0;
            }
            if (const UPostProcessComponent* C = Cast<UPostProcessComponent>(Obj))
            {
                return C->bUnbound != 0;
            }
            return false;
        }

        // One carrier: count it, and turn it off if it is on.
        void SweepCarrier(UObject* Obj, FPostProcessSweep& Out,
                          TMap<TWeakObjectPtr<UObject>, bool>* Saved)
        {
            if (!IsCarrierEnabled(Obj))
            {
                return;
            }
            if (Saved && !Saved->Contains(Obj))
            {
                Saved->Add(Obj, true);
            }
            SetCarrierEnabled(Obj, false);
            ++Out.Disabled;
            if (IsCarrierUnbound(Obj))
            {
                ++Out.Unbound;
                Out.UnboundNames.Add(Obj->GetName());
            }
        }
    }

    FPostProcessSweep DisableCapturePostProcess(
        UWorld* World, TMap<TWeakObjectPtr<UObject>, bool>* OutSaved)
    {
        FPostProcessSweep Out;
        if (!World)
        {
            return Out;
        }

        for (TActorIterator<APostProcessVolume> It(World); It; ++It)
        {
            APostProcessVolume* Volume = *It;
            if (!Volume)
            {
                continue;
            }
            ++Out.Volumes;
            SweepCarrier(Volume, Out, OutSaved);
        }

        // Components are not actors, so the actor iterator above cannot see
        // them; a UPostProcessComponent bolted onto any actor grades the view
        // exactly like a volume does (and can be unbound too).
        for (TObjectIterator<UPostProcessComponent> It; It; ++It)
        {
            UPostProcessComponent* Comp = *It;
            if (NeuroMapIsInvalid(Comp) || Comp->HasAnyFlags(RF_ClassDefaultObject)
                || Comp->GetWorld() != World)
            {
                continue;
            }
            ++Out.Components;
            SweepCarrier(Comp, Out, OutSaved);
        }

        return Out;
    }

    // --- world environment owned by streamed sublevels ----------------------
    namespace
    {
        // The persistent level's lighting is the map's intent and stays. Only
        // what a streamed tile dragged in gets hidden.
        bool IsFromStreamedLevel(const UActorComponent* Comp, const UWorld* World)
        {
            const AActor* Owner = Comp ? Comp->GetOwner() : nullptr;
            if (!Owner || !World)
            {
                return false;
            }
            const ULevel* Level = Owner->GetLevel();
            return Level && Level != World->PersistentLevel;
        }

        template <typename TComp>
        void SweepEnvironment(UWorld* World, int32& OutSeen,
                              FEnvironmentSweep& Out,
                              TMap<TWeakObjectPtr<UObject>, bool>* Saved)
        {
            for (TObjectIterator<TComp> It; It; ++It)
            {
                TComp* Comp = *It;
                if (NeuroMapIsInvalid(Comp) || Comp->HasAnyFlags(RF_ClassDefaultObject)
                    || Comp->GetWorld() != World)
                {
                    continue;
                }
                if (!IsFromStreamedLevel(Comp, World))
                {
                    continue;
                }
                ++OutSeen;
                if (!Comp->GetVisibleFlag())
                {
                    continue;               // already off - nothing to restore
                }
                if (Saved && !Saved->Contains(Comp))
                {
                    Saved->Add(Comp, true);
                }
                Comp->SetVisibility(false);
                ++Out.Hidden;
                const AActor* Owner = Comp->GetOwner();
                Out.HiddenNames.Add(Owner ? Owner->GetName() : Comp->GetName());
            }
        }
    }

    FEnvironmentSweep DisableCaptureWorldEnvironment(
        UWorld* World, TMap<TWeakObjectPtr<UObject>, bool>* OutSaved)
    {
        FEnvironmentSweep Out;
        if (!World)
        {
            return Out;
        }
        SweepEnvironment<USkyAtmosphereComponent>(
            World, Out.SkyAtmospheres, Out, OutSaved);
        SweepEnvironment<UExponentialHeightFogComponent>(
            World, Out.HeightFogs, Out, OutSaved);
        SweepEnvironment<UDirectionalLightComponent>(
            World, Out.DirectionalLights, Out, OutSaved);
        SweepEnvironment<USkyLightComponent>(
            World, Out.SkyLights, Out, OutSaved);
        return Out;
    }

    int32 RestoreCaptureOverrides(TMap<TWeakObjectPtr<UObject>, bool>& Saved)
    {
        int32 Restored = 0;
        for (const TPair<TWeakObjectPtr<UObject>, bool>& Pair : Saved)
        {
            if (UObject* Obj = Pair.Key.Get())
            {
                SetCarrierEnabled(Obj, Pair.Value);
                ++Restored;
            }
        }
        Saved.Empty();
        return Restored;
    }

    FHitMaskTransparencySweep FindHitMaskTransparentPrimitives(UWorld* World)
    {
        FHitMaskTransparencySweep Out;
        if (!World)
        {
            return Out;
        }

        TSet<TWeakObjectPtr<AActor>> Owners;
        for (TObjectIterator<UPrimitiveComponent> It; It; ++It)
        {
            UPrimitiveComponent* Component = *It;
            if (NeuroMapIsInvalid(Component) || Component->HasAnyFlags(RF_ClassDefaultObject)
                || Component->GetWorld() != World
                || !Component->IsRegistered() || !Component->IsVisible())
            {
                continue;
            }

            bool bHasTranslucentMaterial = false;
            bool bHasOpaqueMaterial = false;
            for (int32 MaterialIndex = 0;
                 MaterialIndex < Component->GetNumMaterials(); ++MaterialIndex)
            {
                const UMaterialInterface* Material =
                    Component->GetMaterial(MaterialIndex);
                if (Material
                    && IsTranslucentBlendMode(Material->GetBlendMode()))
                {
                    bHasTranslucentMaterial = true;
                }
                else
                {
                    bHasOpaqueMaterial = true;
                }
            }
            if (bHasTranslucentMaterial && !bHasOpaqueMaterial)
            {
                Out.Primitives.Add(Component);
                if (AActor* Owner = Component->GetOwner())
                {
                    Owners.Add(Owner);
                }
            }
        }
        Out.ActorCount = Owners.Num();
        return Out;
    }

    void FHitMaskTransparencySweep::SetVisible(bool bVisible) const
    {
        for (const TWeakObjectPtr<UPrimitiveComponent>& Weak : Primitives)
        {
            if (UPrimitiveComponent* Component = Weak.Get())
            {
                Component->SetVisibility(bVisible, false);
            }
        }
    }
}
