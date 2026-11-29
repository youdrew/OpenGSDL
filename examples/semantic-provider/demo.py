"""Run a semantic lookup over authored metadata and synthetic mask observations."""
import argparse
from dataclasses import asdict
import json
from pathlib import Path

from provider import FileMetadataProvider, ProviderNotConfigured, YourSemanticProvider, enrich_observation


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--provider", choices=("file", "unconfigured"), default="file")
    parser.add_argument("--query", default="宝箱")
    args = parser.parse_args()
    provider = (FileMetadataProvider.from_json(Path(__file__).with_name("assets.json"))
                if args.provider == "file" else YourSemanticProvider())
    try:
        hits = provider.search(args.query)
        search = {"status": "ok", "scope": "library",
                  "match_method": "literal_authored_metadata",
                  "results": [asdict(hit) for hit in hits]}
    except ProviderNotConfigured as exc:
        search = {"status": exc.code, "message": str(exc)}
    # Self-authored input; this script does not run UE or capture a real mask.
    sample = {"actor": "ExampleChest_01", "px": 1200, "px_total": 10000,
              "evidence": "synthetic_mask_fixture"}
    enriched = enrich_observation(provider, "/Example/Props/SM_Chest", sample)
    print(json.dumps({"search": search, "visible_object": enriched}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
