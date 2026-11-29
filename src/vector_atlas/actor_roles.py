# -*- coding: utf-8 -*-
"""Actor role classification for hit-proxy mask subjects.

Mirrors ``terrain_query.translate_mask_rows``: a small hand-edited CSV
(``actor_roles.csv``) maps a name substring to a ``role``, applied IN PLACE to
subject rows during ``capture_artifacts.normalize_subject_rows``. That makes
every ingest path (editor capture, commandlet, offline pipeline) tag roles at
the one place none can bypass -- the same reason terrain naming lives there.

The role that matters today is ``environment::*`` -- VISIBLE backdrop (sky
domes, cloud domes), not scene content. A sky dome is the one environment
actor that DOES reach the mask: it has a StaticMeshComponent (so the render-time
atmosphere/fog sweep does not hide it) and it is parented to a map-wide Sublevel,
so without a role its 20-30% of every frame is attributed to that Sublevel --
the "fake underground layer" bug (sceneeye-sky-sphere-fake-underground).
``ownership.resolve`` subtracts ``environment::*`` subjects from level
attribution; this module only supplies the tag.

Lights / fog / atmosphere / post-process / wind have no primitive and never
reach the mask, so they are deliberately not listed here.
"""
from __future__ import annotations

import csv
from pathlib import Path
from typing import Any, Dict, Iterable, Mapping, Optional

HERE = Path(__file__).resolve().parent
ROLES_CSV = HERE / "actor_roles.csv"

# Any role under the "environment" namespace is backdrop, not content.
# ownership.py inlines this prefix check (rather than importing this module) to
# stay zero-dependency -- if the namespace ever changes, update both together.
ENVIRONMENT_PREFIX = "environment"

_ROLES: Optional[Dict[str, str]] = None


def is_environment(row: Mapping[str, Any]) -> bool:
    """True if a subject row carries an ``environment::*`` role."""
    return str(row.get("role") or "").startswith(ENVIRONMENT_PREFIX)


def load_actor_roles() -> Dict[str, str]:
    """pattern (lowercase substring) -> role, from actor_roles.csv.

    Cached as a module singleton after the first call. A missing or unreadable
    CSV is not fatal: an empty table is returned, no row is tagged, and
    ownership attribution stays exactly as it was before roles existed."""
    global _ROLES
    if _ROLES is not None:
        return _ROLES
    out: Dict[str, str] = {}
    if ROLES_CSV.is_file():
        with ROLES_CSV.open(encoding="utf-8-sig", newline="") as f:
            for r in csv.reader(f):
                if not r or (r[0] or "").startswith("#"):
                    continue
                pattern = (r[0] or "").strip().lower()
                role = (r[1] or "").strip() if len(r) > 1 else ""
                if not pattern or not role:
                    continue
                out[pattern] = role
    _ROLES = out
    return out


def translate_actor_roles(rows: Iterable[Mapping[str, Any]]) -> int:
    """Tag each subject row with a ``role`` by substring-matching
    ``asset + " " + actor`` (lowercased). Idempotent. Returns rows tagged.

    Unlike terrain translation this does NOT rewrite ``asset``: a sky dome is a
    real visible thing and its mesh name stays meaningful; we only add the
    ``role`` that ownership uses to subtract it from level attribution."""
    table = load_actor_roles()
    if not table:
        return 0
    n = 0
    for row in rows:
        if not isinstance(row, dict):
            continue
        if row.get("role"):
            continue
        label = "{} {}".format(
            row.get("asset") or "", row.get("actor") or ""
        ).lower()
        for pattern, role in table.items():
            if pattern in label:
                row["role"] = role
                n += 1
                break
    return n


__all__ = [
    "ROLES_CSV",
    "ENVIRONMENT_PREFIX",
    "is_environment",
    "load_actor_roles",
    "translate_actor_roles",
]
