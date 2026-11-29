#include "Bridge/NeuroMapNeuro.h"
#include "Scene/NeuroMapProbe.h"
TSharedRef<FJsonObject> FNeuroMapNeuro::Endpoint(const TSharedPtr<FJsonObject>& RequestJson) {
 FString Id; if(RequestJson.IsValid()) RequestJson->TryGetStringField(TEXT("request_id"),Id);
 return FNeuroMapProbe::MakeError(Id,TEXT("provider_not_configured: configure the semantic provider in the OpenGSDL Python process"));
}
