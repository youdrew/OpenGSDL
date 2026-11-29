"""GSDL v0.1 reference implementation (L1) - encoder, parser, stats, callables.

Layering (spec: 20260705.GSDL-v0.1-Implementation-Spec):
  probe JSON (UE plugin, meters)  ->  model.Snapshot
  Snapshot -> clustering.organize -> encoder.encode -> GSDL text
  GSDL text -> parser.parse -> structured triples
  callables.* -> on-demand GSDL fragments from a cached Snapshot

Pure stdlib on purpose: importable inside UE's python, CI, or the MCP venv.
"""

from .precision import Rank, weakest, Q
from .model import Snapshot, Group, Instance, Terrain, RegionInfo, Viewpoint
from .encoder import encode, EncodeOptions
from .parser import parse, GsdlDoc, Triple
from .clustering import organize, Organization

__version__ = "1.2.0"
GSDL_VERSION = "v0.1"

__all__ = [
    "Rank", "weakest", "Q",
    "Snapshot", "Group", "Instance", "Terrain", "RegionInfo", "Viewpoint",
    "encode", "EncodeOptions",
    "parse", "GsdlDoc", "Triple",
    "organize", "Organization",
    "GSDL_VERSION",
]
