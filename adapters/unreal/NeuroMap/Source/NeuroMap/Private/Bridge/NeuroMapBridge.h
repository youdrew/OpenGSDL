// FNeuroMapBridge: MVP transport (spec section 11). External MCP server writes
// Saved/NeuroMap/nm_request.json; we poll on a core ticker (~0.5 s), consume
// the file, run FNeuroMapProbe on the game thread, and write
// Saved/NeuroMap/nm_response.json (tmp + atomic rename). One request in
// flight at a time; the request file is deleted before processing so a crash
// cannot loop on the same input.

#pragma once

#include "CoreMinimal.h"
#include "Containers/Ticker.h"
#include "NeuroMapCoreCompat.h"

class FNeuroMapBridge
{
public:
    ~FNeuroMapBridge();

    void Start();
    void Stop();

    // Force one poll immediately (console command NeuroMap.Poll).
    void PollNow();

    FString GetStatusString() const;
    FString GetExchangeDir() const { return ExchangeDir; }

private:
    bool Tick(float DeltaTime);
    void ProcessPendingRequest();

    FNeuroMapTickerHandle TickerHandle;
    FString ExchangeDir;

    // Diagnostics for NeuroMap.Status.
    uint64 RequestsServed = 0;
    double LastRequestSeconds = 0.0;   // FPlatformTime seconds of last consumed request
    double LastProbeMs = 0.0;
    FString LastError;
    bool bStarted = false;
};
