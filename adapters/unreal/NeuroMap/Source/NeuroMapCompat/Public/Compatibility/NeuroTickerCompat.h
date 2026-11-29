// Copyright Epic Games, Inc. All Rights Reserved.

#pragma once

#include "CoreMinimal.h"
#include "Containers/Ticker.h"

// Keep the engine-version name change at the shared boundary. Callers should
// not spell FTicker/FTSTicker directly when code must compile on UE4 and UE5.
#if ENGINE_MAJOR_VERSION >= 5
using FNeuroTicker = FTSTicker;
using FNeuroTickerHandle = FTSTicker::FDelegateHandle;
#else
using FNeuroTicker = FTicker;
// UE4.27 exposes the ticker handle as the global delegate handle, not a nested type.
using FNeuroTickerHandle = FDelegateHandle;
#endif
