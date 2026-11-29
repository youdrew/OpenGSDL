# -*- coding: utf-8 -*-
"""Client for the shots service's /api/sem/* map-layers API.

Transport is provided by the explicit OpenGSDL documents provider. Legacy
base/key arguments remain for source compatibility; provider configuration
owns routing and authentication. No product configuration is discovered.
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional

DEFAULT_TIMEOUT = 60.0
IMPORT_TIMEOUT = 300.0


class SemServiceError(RuntimeError):
    """Transport or server refusal, with the server's message when it gave one."""

    def __init__(self, message: str, http_status: Optional[int] = None):
        super().__init__(message)
        self.http_status = http_status


def resolve_base_url(explicit=''):
    from opengsdl import providers
    try:
        providers.require('documents')
        return providers.endpoint('documents') or 'provider://documents'
    except providers.ProviderError as exc:
        raise SemServiceError(str(exc), http_status=exc.http_status) from None


def resolve_api_key(explicit=''):
    from opengsdl import providers
    return providers.api_key('documents')


def _request(base, api_key, method, path, payload=None, params=None, timeout=60):
    from opengsdl import providers
    try:
        return providers.request('documents',method,path,params=params,body=payload,timeout=timeout)
    except providers.ProviderError as exc:
        raise SemServiceError(str(exc), http_status=exc.http_status) from None


def upsert_category(base: str, key: str, cat_id: str, name: str,
                    description: str = "", builtin: bool = False) -> Dict:
    return _request(base, key, "POST", "/api/sem/categories/upsert", {
        "cat_id": cat_id, "name": name, "description": description,
        "builtin": builtin})


def upsert_map(base: str, key: str, map_key: str, space_nos: str,
               display_name: str = "", notes: str = "") -> Dict:
    return _request(base, key, "POST", "/api/sem/maps/upsert", {
        "map_key": map_key, "space_nos": space_nos,
        "display_name": display_name, "notes": notes})


def import_table(base: str, key: str, table_meta: Dict[str, Any],
                 rows: List[Dict[str, Any]], version: int) -> Dict:
    """Whole-table replace (import-source tables only)."""
    return _request(base, key, "POST", "/api/sem/import", {
        "table": table_meta, "version": version, "rows": rows},
        timeout=IMPORT_TIMEOUT)


def upsert_rows(base: str, key: str, table_id: str,
                rows: List[Dict[str, Any]]) -> Dict:
    return _request(base, key, "POST", "/api/sem/rows/upsert",
                    {"table_id": table_id, "rows": rows})


def delete_rows(base: str, key: str, table_id: str,
                row_keys: List[str]) -> Dict:
    return _request(base, key, "POST", "/api/sem/rows/delete",
                    {"table_id": table_id, "row_keys": row_keys})


def query_point(base: str, key: str, map_key: str, x: float, y: float,
                z: Optional[float] = None, radius: float = 0.0) -> Dict:
    params = {"map_key": map_key, "x": str(x), "y": str(y),
              "radius": str(radius)}
    if z is not None:
        params["z"] = str(z)
    return _request(base, key, "GET", "/api/sem/query_point", params=params)


def list_tables(base: str, key: str, map_key: str = "") -> Dict:
    params = {"map_key": map_key} if map_key else None
    return _request(base, key, "GET", "/api/sem/tables", params=params)


def meta(base: str, key: str) -> Dict:
    return _request(base, key, "GET", "/api/sem/meta")
