#include "NeuroMap.h"
#include "Bridge/NeuroMapBridge.h"
#include "HAL/IConsoleManager.h"
DEFINE_LOG_CATEGORY(LogNeuroMap);
static TAutoConsoleVariable<int32> AllowStreaming(TEXT("NeuroMap.AllowStreaming"),1,TEXT("Allow MCP level streaming"));
static TAutoConsoleVariable<int32> AllowSelect(TEXT("NeuroMap.AllowSelect"),1,TEXT("Allow MCP editor selection"));
static TAutoConsoleVariable<int32> AllowCaption(TEXT("NeuroMap.AllowVlmCaption"),0,TEXT("Enable optional caption provider"));
void FNeuroMapModule::StartupModule() { Bridge=MakeUnique<FNeuroMapBridge>(); Bridge->Start(); }
void FNeuroMapModule::ShutdownModule() { if(Bridge) { Bridge->Stop(); Bridge.Reset(); } }
IMPLEMENT_MODULE(FNeuroMapModule, NeuroMap)
