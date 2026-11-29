"""Small semantic-provider extension example; not the current MCP wire format."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict, dataclass
import json
from pathlib import Path
from typing import Any, Protocol, Sequence


@dataclass(frozen=True)
class AssetSemantics:
    asset_path: str
    label: str
    category: str
    tags: tuple[str, ...]
    description: str
    source: str = "authored_metadata"


class ProviderNotConfigured(RuntimeError):
    code = "provider_not_configured"


class SemanticProvider(Protocol):
    def describe(self, asset_path: str) -> AssetSemantics | None:
        """None means this asset has no label, not that the provider is missing."""
        ...

    def search(self, query: str, *, limit: int = 10,
               categories: Sequence[str] | None = None) -> list[AssetSemantics]:
        """Search library metadata; matches do not prove scene presence."""
        ...


class YourSemanticProvider:
    """Replace these methods with your own metadata, model or service."""
    def describe(self, asset_path: str) -> AssetSemantics | None:
        raise ProviderNotConfigured("Implement SemanticProvider.describe or configure a provider.")

    def search(self, query: str, *, limit: int = 10,
               categories: Sequence[str] | None = None) -> list[AssetSemantics]:
        raise ProviderNotConfigured("Implement SemanticProvider.search or configure a provider.")


class FileMetadataProvider:
    """Literal lookup of authored labels/tags/descriptions; no model or network."""
    def __init__(self, records: Sequence[AssetSemantics]):
        self.records: dict[str, AssetSemantics] = {}
        for record in records:
            if not record.asset_path or not record.label:
                raise ValueError("asset_path and label must be nonempty")
            if record.asset_path in self.records:
                raise ValueError("Duplicate asset identity: " + record.asset_path)
            self.records[record.asset_path] = record

    @classmethod
    def from_json(cls, path: Path) -> FileMetadataProvider:
        data = json.loads(path.read_text(encoding="utf-8"))
        if data.get("format") != "opengsdl-semantic-example-v1":
            raise ValueError("Unknown example metadata format")
        records = []
        for item in data["assets"]:
            for field in ("asset_path", "label", "category", "description"):
                if not isinstance(item[field], str):
                    raise ValueError(field + " must be a string")
            if not isinstance(item["tags"], list) or any(not isinstance(tag, str) for tag in item["tags"]):
                raise ValueError("tags must be an array of strings")
            records.append(AssetSemantics(
                item["asset_path"], item["label"], item["category"],
                tuple(item["tags"]), item["description"]))
        return cls(records)

    def describe(self, asset_path: str) -> AssetSemantics | None:
        # The scene adapter supplies a resolved identity. Never join by basename.
        return self.records.get(asset_path)

    def search(self, query: str, *, limit: int = 10,
               categories: Sequence[str] | None = None) -> list[AssetSemantics]:
        needle = query.strip().casefold()
        if not needle:
            raise ValueError("query must not be empty")
        if type(limit) is not int or limit < 1:
            raise ValueError("limit must be a positive integer")
        selected = []
        for record in sorted(self.records.values(), key=lambda value: value.asset_path):
            if categories and record.category not in categories:
                continue
            fields = (record.asset_path, record.label, record.category,
                      record.description, *record.tags)
            if any(needle in value.casefold() for value in fields):
                selected.append(record)
        return selected[:limit]


def enrich_observation(provider: SemanticProvider, asset_path: str,
                       observation: dict[str, Any]) -> dict[str, Any]:
    """Demo envelope: semantic labels never overwrite the measured observation."""
    result = {"asset_path": asset_path, "observation": deepcopy(observation)}
    try:
        record = provider.describe(asset_path)
    except ProviderNotConfigured as exc:
        return {**result, "semantic_status": exc.code, "semantics": None,
                "message": str(exc)}
    if record is not None and record.asset_path != asset_path:
        raise ValueError("Provider returned semantics for a different asset")
    return {**result, "semantic_status": "available" if record else "unlabelled",
            "semantics": asdict(record) if record else None}
