// FNeuroMapNeuro: cross-plugin config op (wire op=nb_endpoint).
//
// The ONE place NeuroMap's C++ reaches into the sibling NeuroBrowser plugin.
// NeuroMap's semantic tools (Python) call NeuroBrowser's search server over
// HTTP, but must not care whether that server is local or cloud - NeuroBrowser
// owns that routing (ServiceMode / cloud reachability, all in its C++). This op
// asks the editor "what is NeuroBrowser's active search endpoint right now?"
// and returns {base_url, api_key, mode} resolved by NeuroBrowser itself, so the
// Python side just calls whatever it is handed.
//
// This is why NeuroMap's module depends on NeuroBrowser (NeuroMap.Build.cs):
// the dependency is deliberate - understanding the scene semantically requires
// the asset semantics NeuroBrowser holds, so the coupling is a design statement,
// not an accident. Keep the NeuroBrowser include confined to NeuroMapNeuro.cpp.

#pragma once

#include "CoreMinimal.h"
#include "Dom/JsonObject.h"

class FNeuroMapNeuro
{
public:
	// Resolve NeuroBrowser's active search endpoint -> {status, op, base_url,
	// api_key, mode}. Never throws; failure comes back as {"status":"error"}.
	static TSharedRef<FJsonObject> Endpoint(const TSharedPtr<FJsonObject>& RequestJson);
};
