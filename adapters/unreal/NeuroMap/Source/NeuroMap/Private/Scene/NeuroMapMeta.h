// FNeuroMapMeta: asset-metadata + class-search ops (wire op=find|actor_meta).
//
// Same contract as FNeuroMapProbe / FNeuroMapNav: runs synchronously on the
// game thread, never throws, failures come back as {"status":"error",...}.
// These answer the "what am I looking for -> where / what is it" half that the
// region probe (a "you are here -> what do you see" tool) cannot:
//
//   find       - find_by_class: every LOADED mesh instance whose asset short
//                name / class matches a wildcard, within an optional radius of
//                an anchor (or the editor camera), sorted by distance. Answers
//                "all pagodas within 1km of me". Live world query, not the
//                cached-region search that locate_tools does.
//   actor_meta - aggregate metadata for assets whose short name matches a
//                wildcard: LOD count + a best-effort dominant material colour
//                (an inferred readback, so honestly reported ESTIMATED) + which
//                sublevel(s) the instances live in (+ streaming distance under
//                World Composition) + any biome/season project TAGS (CLASSIFIED).
//                Answers "what LOD / colour / biome is tree_maple?".
//
// Honesty (mirrors the probe): both see LOADED content only - unstreamed tiles
// contribute nothing. Colour is a heuristic guess from a material vector
// parameter (a material can drive colour via textures / math we do not
// evaluate), hence estimated. biome/season come from actor Tags the PROJECT
// must set; absent when nothing is tagged (the tool says so, it does not guess).

#pragma once

#include "CoreMinimal.h"
#include "Dom/JsonObject.h"

class FNeuroMapMeta
{
public:
    static TSharedRef<FJsonObject> Find(const TSharedPtr<FJsonObject>& RequestJson);
    static TSharedRef<FJsonObject> ActorMeta(const TSharedPtr<FJsonObject>& RequestJson);
};
