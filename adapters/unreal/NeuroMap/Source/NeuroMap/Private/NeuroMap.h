#pragma once
#include "CoreMinimal.h"
#include "Modules/ModuleManager.h"
class FNeuroMapBridge;
DECLARE_LOG_CATEGORY_EXTERN(LogNeuroMap, Log, All);
class FNeuroMapModule : public IModuleInterface {
public:
 virtual void StartupModule() override;
 virtual void ShutdownModule() override;
private:
 TUniquePtr<FNeuroMapBridge> Bridge;
};
