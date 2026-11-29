#pragma once

#include "NeuroMapCoreCompat.h"
#include "LandscapeLayerInfoObject.h"

FORCEINLINE FName NeuroMapLandscapeLayerName(
    const ULandscapeLayerInfoObject* LayerInfo)
{
    if (!LayerInfo)
    {
        return NAME_None;
    }
#if ENGINE_MAJOR_VERSION > 5 || (ENGINE_MAJOR_VERSION == 5 && ENGINE_MINOR_VERSION >= 7)
    return LayerInfo->GetLayerName();
#else
    return LayerInfo->LayerName;
#endif
}
