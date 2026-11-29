"""Compatibility policy for MCP image results.

Multimodal clients want a standard MCP image block. Text-only models routed
through Claude Code cannot accept that block: the next model request fails
before the model can hand the saved screenshot to an auxiliary vision tool.
`NEUROMAP_MCP_IMAGE_MODE=path` keeps the same capture and GSDL evidence but
returns only its explicit local path. The default remains the original inline
image behavior.
"""

from __future__ import annotations

import os
from typing import Any


_VALID_MODES = {"inline", "path"}


def mode() -> str:
    value = (os.environ.get("NEUROMAP_MCP_IMAGE_MODE") or "inline").strip().lower()
    if value not in _VALID_MODES:
        raise ValueError(
            "NEUROMAP_MCP_IMAGE_MODE must be one of [inline, path]; "
            f"got {value!r} (no silent fallback)."
        )
    return value


def result(text: str, image_path: str, max_dim: int, image_quality: int,
           image_class: Any) -> Any:
    """Return text plus an inline MCP image, or an explicit path-only handoff."""

    if mode() == "path":
        return (
            text
            + "\n# image_handoff: MCP image attachment suppressed for a text-only client; "
            + f"inspect {image_path!r} with the configured vision tool."
        )
    if image_class is None:
        return text

    # Import lazily to avoid making this policy module part of viewkit's import
    # graph and to preserve the existing optional-Pillow behavior.
    from mcp_server import viewkit

    wire = viewkit.wire_jpeg_bytes(
        image_path, max_dim=int(max_dim), quality=int(image_quality)
    )
    return [
        text,
        image_class(data=wire, format="jpeg")
        if wire is not None
        else image_class(path=image_path),
    ]
