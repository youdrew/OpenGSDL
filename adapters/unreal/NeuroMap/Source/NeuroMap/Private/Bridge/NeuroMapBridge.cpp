// FNeuroMapBridge implementation. File protocol (MVP transport, spec sec 11):
//
//   MCP server                          UE editor (this)
//   ----------                          ----------------
//   write nm_request.json.tmp
//   rename -> nm_request.json
//                                       ticker (~0.1 s): file exists?
//                                       read + DELETE request file
//                                       FNeuroMapProbe::Run (game thread)
//                                       write nm_response.json.tmp   (thread pool)
//                                       rename -> nm_response.json   (thread pool)
//   poll response, match request_id
//
// The rename dance keeps both sides from ever reading a half-written file.

#include "Bridge/NeuroMapBridge.h"
#include "NeuroMap.h"
#include "Scene/NeuroMapProbe.h"

#include "Async/Async.h"
#include "Misc/FileHelper.h"
#include "Misc/Paths.h"
#include "HAL/FileManager.h"
#include "HAL/PlatformTime.h"
#include "Dom/JsonObject.h"
#include "Serialization/JsonReader.h"
#include "Serialization/JsonSerializer.h"
#include "Serialization/JsonWriter.h"

namespace NeuroMapBridgePrivate
{
    const TCHAR* RequestFileName = TEXT("nm_request.json");
    const TCHAR* ResponseFileName = TEXT("nm_response.json");
    // 0.1 s (was 0.5): telemetry over 3210 wire ops showed a MEDIAN C++ cost
    // of 3.8 ms while end-to-end tool latency sat at 300-600 ms - nearly all
    // of it spent waiting for this ticker to notice the request file. The
    // idle cost is one FileExists stat per tick, far below measurement noise.
    const float PollIntervalSeconds = 0.1f;
}

FNeuroMapBridge::~FNeuroMapBridge()
{
    Stop();
}

void FNeuroMapBridge::Start()
{
    if (bStarted)
    {
        return;
    }
    ExchangeDir = FPaths::Combine(FPaths::ProjectSavedDir(), TEXT("NeuroMap"));
    IFileManager::Get().MakeDirectory(*ExchangeDir, /*Tree*/ true);

    TickerHandle = FNeuroMapTicker::GetCoreTicker().AddTicker(
        FTickerDelegate::CreateRaw(this, &FNeuroMapBridge::Tick),
        NeuroMapBridgePrivate::PollIntervalSeconds);
    bStarted = true;

    UE_LOG(LogNeuroMap, Log, TEXT("bridge started, exchange dir: %s"), *FPaths::ConvertRelativePathToFull(ExchangeDir));
}

void FNeuroMapBridge::Stop()
{
    if (!bStarted)
    {
        return;
    }
    FNeuroMapTicker::GetCoreTicker().RemoveTicker(TickerHandle);
    TickerHandle.Reset();
    bStarted = false;
}

bool FNeuroMapBridge::Tick(float /*DeltaTime*/)
{
    ProcessPendingRequest();
    return true; // keep ticking
}

void FNeuroMapBridge::PollNow()
{
    ProcessPendingRequest();
}

void FNeuroMapBridge::ProcessPendingRequest()
{
    using namespace NeuroMapBridgePrivate;

    const FString RequestPath = FPaths::Combine(ExchangeDir, RequestFileName);
    if (!FPaths::FileExists(RequestPath))
    {
        return;
    }

    FString RequestText;
    if (!FFileHelper::LoadFileToString(RequestText, *RequestPath))
    {
        // Writer may still hold the file for a moment; retry next tick.
        return;
    }
    // Consume before processing so a crash cannot re-trigger on the same input.
    IFileManager::Get().Delete(*RequestPath, /*RequireExists*/ false, /*EvenReadOnly*/ true);

    LastRequestSeconds = FPlatformTime::Seconds();

    TSharedPtr<FJsonObject> RequestJson;
    {
        TSharedRef<TJsonReader<>> Reader = TJsonReaderFactory<>::Create(RequestText);
        FJsonSerializer::Deserialize(Reader, RequestJson); // failure -> null, probe reports it
    }

    const double T0 = FPlatformTime::Seconds();
    TSharedRef<FJsonObject> Response = FNeuroMapProbe::Run(RequestJson);
    LastProbeMs = (FPlatformTime::Seconds() - T0) * 1000.0;

    // Stamp the current AI-capability mode into every response so the model
    // knows what is allowed before it tries a gated op (the drawer checkboxes /
    // ~ console can flip these at any time). Read alongside status/region_id
    // below; harmless to ops that ignore it.
    Response->SetStringField(TEXT("neuromap_mode"),
        FString::Printf(TEXT("streaming=%s select=%s caption=%s"),
            FNeuroMapProbe::GetAllowStreaming()  ? TEXT("on") : TEXT("off"),
            FNeuroMapProbe::GetAllowSelect()     ? TEXT("on") : TEXT("off"),
            FNeuroMapProbe::GetAllowVlmCaption() ? TEXT("on") : TEXT("off")));

    FString ResponseText;
    {
        TSharedRef<TJsonWriter<>> Writer = TJsonWriterFactory<>::Create(&ResponseText);
        FJsonSerializer::Serialize(Response, Writer);
    }

    const FString ResponsePath = FPaths::Combine(ExchangeDir, ResponseFileName);
    const FString TmpPath = ResponsePath + TEXT(".tmp");

    RequestsServed++;
    LastError.Reset();

    FString Status, RegionId;
    Response->TryGetStringField(TEXT("status"), Status);
    Response->TryGetStringField(TEXT("region_id"), RegionId);
    UE_LOG(LogNeuroMap, Log, TEXT("served request #%llu region=%s status=%s probe=%.1f ms bytes=%d"),
        RequestsServed, *RegionId, *Status, LastProbeMs, ResponseText.Len());

    // Disk IO off the game thread: a big response (p90 ~68 KB, max ~450 KB)
    // plus a Defender scan can stall for tens of ms on top of the gather work
    // above. Protocol keeps ordering safe - the consumer polls for THIS file
    // and only then sends its next request - and tmp+rename stays atomic for
    // the reader. Errors are logged from the worker; LastError is game-thread
    // state and intentionally not touched there.
    Async(EAsyncExecution::ThreadPool,
        [ResponseText = MoveTemp(ResponseText), ResponsePath, TmpPath]()
        {
            if (!FFileHelper::SaveStringToFile(ResponseText, *TmpPath,
                    FFileHelper::EEncodingOptions::ForceUTF8WithoutBOM))
            {
                UE_LOG(LogNeuroMap, Error, TEXT("cannot write response tmp file"));
                return;
            }
            if (!IFileManager::Get().Move(*ResponsePath, *TmpPath, /*Replace*/ true, /*EvenIfReadOnly*/ true))
            {
                UE_LOG(LogNeuroMap, Error, TEXT("cannot rename response tmp into place"));
            }
        });
}

FString FNeuroMapBridge::GetStatusString() const
{
    return FString::Printf(
        TEXT("NeuroMap bridge: %s | dir=%s | served=%llu | last_probe=%.1f ms | last_error=%s"),
        bStarted ? TEXT("polling (0.1 s)") : TEXT("stopped"),
        *FPaths::ConvertRelativePathToFull(ExchangeDir),
        RequestsServed,
        LastProbeMs,
        LastError.IsEmpty() ? TEXT("none") : *LastError);
}
