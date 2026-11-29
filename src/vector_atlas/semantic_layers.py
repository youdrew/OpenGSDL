"""SVN-backed semantic layer documents and the editor's cloud bridge.

The working copy is a draft. Publication always reads repository URLs at one
explicit numeric revision, including Markdown, never files from the draft.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import io
import json
import math
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import tempfile
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET

MAX_DOCUMENT_BYTES = 4 * 1024 * 1024
MAX_SNAPSHOT_BYTES = 64 * 1024 * 1024
MAX_HISTORY_BYTES = 256 * 1024 * 1024
MAX_PUBLISH_BYTES = MAX_SNAPSHOT_BYTES + MAX_HISTORY_BYTES
MAX_IMAGE_BYTES = 20 * 1024 * 1024
IMAGE_PATH = re.compile(r"^/api/sem/images/[a-f0-9]{64}\.(png|jpg|webp)$")


class LayerError(ValueError):
    pass


class PendingUploadError(LayerError):
    def __init__(self, message: str, pending_uploads: list):
        super().__init__(message)
        self.pending_uploads = pending_uploads


def resolve_document_endpoint():
    from opengsdl import providers
    base = providers.endpoint('images')
    if not base:
        raise LayerError('provider_not_configured: images; set OPENGSDL_IMAGES_URL and optionally OPENGSDL_IMAGES_API_KEY')
    return base, providers.api_key('images')


def _service_failure(status: int | None = None) -> LayerError:
    if status is not None and 300 <= status < 400:
        message = "Semantic service redirects are not allowed; configure the final service address"
    elif status in (401, 403):
        message = "Semantic image authentication failed; check OPENGSDL_IMAGES_URL and OPENGSDL_IMAGES_API_KEY"
    elif status == 404:
        message = "Semantic service endpoint or image was not found; check the configured service, update its semantic API, or reimport the original image"
    elif status == 409:
        message = "Semantic service rejected conflicting content; refresh the committed layer revision and retry"
    elif status == 413:
        message = "Semantic service rejected content size; reduce the image or document size"
    elif status == 429:
        message = "Semantic service is busy; retry later"
    elif status is not None:
        message = "Semantic service request failed (HTTP %s); check service availability and API compatibility" % status
    else:
        message = "Cannot connect to the semantic service; check its configured address, network and TLS settings"
    return LayerError(message)


def _document_request(base: str, key: str, method: str, path: str,
                      payload: dict | None = None, params: dict | None = None,
                      timeout: float = 60) -> dict:
    url = base + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    headers = {"Accept": "application/json"}
    if key:
        headers["X-API-Key"] = key
    data = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        # Keep credentials and upload receipts on the configured endpoint;
        # this opener does not change any other client's urllib behavior.
        with urllib.request.build_opener(_NoRedirect()).open(request, timeout=timeout) as response:
            raw = response.read(MAX_PUBLISH_BYTES + 1)
        if len(raw) > MAX_PUBLISH_BYTES:
            raise LayerError("Semantic service response exceeds size limit")
        try:
            result = json.loads(raw)
        except ValueError:
            raise LayerError("Semantic service returned invalid JSON; check its API compatibility") from None
        if not isinstance(result, dict):
            raise LayerError("Semantic service returned an invalid response; check its API compatibility")
        return result
    except urllib.error.HTTPError as exc:
        raise _service_failure(exc.code) from None
    except (urllib.error.URLError, OSError):
        raise _service_failure() from None


def _pillow():
    try:
        from PIL import Image, UnidentifiedImageError
    except ImportError:
        raise LayerError("Image support requires Pillow; install the NeuroMap Python requirements in the configured Python environment") from None
    return Image, UnidentifiedImageError


def _uuid(value: Any, label: str) -> str:
    try:
        result = str(uuid.UUID(value))
    except (ValueError, TypeError, AttributeError):
        raise LayerError(label + " must be a UUID") from None
    if result != value.lower() or result == str(uuid.UUID(int=0)):
        raise LayerError(label + " must be a nonzero canonical UUID")
    return result


def _text(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        raise LayerError(label + " must be nonempty text")
    return value


def _finite(value: Any) -> bool:
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def document_path(value: Any, feature_uuid: str) -> str:
    # UUID filenames are the authoring default; accept safe existing paths
    # under regions/ without breaking documents written by external editors.
    if (not isinstance(value, str) or not value.startswith("regions/") or
            not value.lower().endswith(".md") or any(c in value for c in '\\:\x00\n\r*?"<>|') or
            any(part in ("", ".", "..") or part.endswith((" ", ".")) for part in value.split("/"))):
        raise LayerError("description_path must be a safe relative Markdown path under regions/")
    return value


def validate_layer(layer: Any, documents: Any | None = None) -> dict:
    """Validate without dropping extension fields or rewriting authored text."""
    if not isinstance(layer, dict) or type(layer.get("schema_version")) is not int or layer["schema_version"] not in (1, 2):
        raise LayerError("Unsupported layer schema_version (expected 1 or 2)")
    _uuid(layer.get("layer_uuid"), "layer_uuid")
    for key in ("name", "category", "map_key", "space_no"):
        _text(layer.get(key), key)
    if layer.get("coordinate_system") != "unreal_cm":
        raise LayerError("coordinate_system must be unreal_cm")
    if "history_path" in layer and layer["history_path"] != "history.json":
        raise LayerError("history_path must be history.json when present")
    if "display_color" in layer and (not isinstance(layer["display_color"], str) or
            not re.fullmatch(r"#[0-9A-Fa-f]{6}", layer["display_color"])):
        raise LayerError("display_color must be a #RRGGBB hexadecimal color when present")
    features = layer.get("features")
    if not isinstance(features, list) or len(features) > 20000:
        raise LayerError("features must be an array of at most 20000 entries")
    identities, paths, folded_paths = set(), set(), set()
    if layer["schema_version"] == 2:
        if layer.get("description_path") != "document.md":
            raise LayerError("Schema v2 requires the file description_path to be document.md")
        paths.add("document.md")
        folded_paths.add("document.md")
    vertices = 0
    shapes = 0
    for feature in features:
        if not isinstance(feature, dict):
            raise LayerError("Each feature must be an object")
        fid = _uuid(feature.get("uuid"), "feature.uuid")
        if fid in identities:
            raise LayerError("Duplicate feature UUID: " + fid)
        identities.add(fid)
        _text(feature.get("name"), "feature.name")
        if "summary" in feature and (not isinstance(feature["summary"], str) or "\x00" in feature["summary"]):
            raise LayerError("feature.summary must be text when present")
        if "display_color" in feature and (not isinstance(feature["display_color"], str) or
                not re.fullmatch(r"#[0-9A-Fa-f]{6}", feature["display_color"])):
            raise LayerError("feature.display_color must be a #RRGGBB hexadecimal color when present")
        path = document_path(feature.get("description_path"), fid)
        if path.casefold() in folded_paths:
            raise LayerError("Each feature requires its own Markdown document")
        paths.add(path)
        folded_paths.add(path.casefold())
        geometries = feature_geometries(feature, layer["schema_version"])
        if not isinstance(geometries, list) or len(geometries) > 100000:
            raise LayerError("feature.geometries must be an array of at most 100000 shapes")
        shapes += len(geometries)
        if shapes > 100000:
            raise LayerError("File has too many geometry shapes")
        shape_ids = set()
        for geom in geometries:
            if layer["schema_version"] == 2:
                if not isinstance(geom, dict):
                    raise LayerError("Each geometry must be an object")
                gid = _uuid(geom.get("uuid"), "geometry.uuid")
                if gid in shape_ids:
                    raise LayerError("Duplicate geometry UUID within a semantic layer")
                shape_ids.add(gid)
            vertices += validate_geometry(geom, allow_holes=layer["schema_version"] == 2)
            if vertices > 1000000:
                raise LayerError("Layer has too many vertices")
    if documents is not None:
        if not isinstance(documents, dict) or set(documents) != paths:
            raise LayerError("documents must match all referenced Markdown paths exactly")
        for path, text in documents.items():
            if not isinstance(text, str) or "\x00" in text or len(text.encode("utf-8")) > MAX_DOCUMENT_BYTES:
                raise LayerError("Markdown must be UTF-8 text of at most 4 MiB: " + path)
    try:
        size = len(json.dumps({"layer": layer, "documents": documents}, ensure_ascii=False, allow_nan=False).encode("utf-8"))
    except (TypeError, ValueError, UnicodeError):
        raise LayerError("Layer must contain finite UTF-8 JSON values") from None
    if size > MAX_SNAPSHOT_BYTES:
        raise LayerError("Layer snapshot exceeds 64 MiB")
    return layer


def feature_geometries(feature: dict, schema_version: int) -> list:
    """Read the version's authoritative geometry without rewriting its source."""
    return feature.get("geometries") if schema_version == 2 else [feature.get("geometry")]


def description_paths(layer: dict) -> list[str]:
    paths = [feature["description_path"] for feature in layer["features"]]
    if layer["schema_version"] == 2:
        paths.insert(0, layer["description_path"])
    return paths


def validate_geometry(geom: Any, allow_holes: bool = False) -> int:
    if not isinstance(geom, dict) or geom.get("type") not in ("point", "path", "polygon", "sublevels"):
        raise LayerError("geometry.type must be point, path, polygon or sublevels")
    pts = geom.get("points")
    minimum = {"point": 1, "path": 2, "polygon": 3, "sublevels": 4}[geom["type"]]
    if not isinstance(pts, list) or len(pts) < minimum or len(pts) > 100000:
        raise LayerError("Invalid vertex count")
    if geom["type"] == "point" and len(pts) != 1:
        raise LayerError("A point must have exactly one vertex")
    if geom["type"] == "sublevels":
        names = geom.get("sublevels")
        if not isinstance(names, list) or len(pts) % 4 or len(names) != len(pts) // 4:
            raise LayerError("Sublevel geometry requires one name per four-vertex polygon")
        for name in names:
            _text(name, "geometry.sublevels entry")
        if len({name.lower() for name in names}) != len(names):
            raise LayerError("Sublevel names must be unique (case-insensitive)")
    holes = geom.get("holes", []) if allow_holes else []
    if not isinstance(holes, list) or len(holes) > 20000:
        raise LayerError("geometry.holes must be an array of polygon rings")
    if allow_holes and "holes" in geom and geom["type"] != "polygon":
        raise LayerError("Only polygon geometry supports holes")
    vertices = len(pts)
    for ring in [pts, *holes]:
        if not isinstance(ring, list) or len(ring) < (minimum if ring is pts else 3) or len(ring) > 100000:
            raise LayerError("Invalid polygon ring vertex count")
        if ring is not pts:
            vertices += len(ring)
        if vertices > 1000000:
            raise LayerError("Shape has too many vertices")
        for point in ring:
            if not isinstance(point, list) or len(point) != 3 or any(not _finite(n) for n in point):
                raise LayerError("Vertices must be finite [x,y,z] in Unreal centimetres")
    # Sublevels remain independent quads with no connecting edges.
    groups = [pts[i:i + 4] for i in range(0, len(pts), 4)] if geom["type"] == "sublevels" else [pts]
    for group in [*groups, *holes]:
        distinct_minimum = 3 if geom["type"] in ("polygon", "sublevels") else minimum
        if len({tuple(p[:2]) for p in group}) < distinct_minimum:
            raise LayerError("Shape has too few distinct XY vertices")
        if any(p[:2] == q[:2] for p, q in zip(group, group[1:])):
            raise LayerError("Shape has a zero-length segment")
        if geom["type"] in ("polygon", "sublevels"):
            area = sum(p[0] * q[1] - q[0] * p[1] for p, q in zip(group, group[1:] + group[:1]))
            if not _finite(area) or abs(area) < 1e-8:
                raise LayerError("Polygon has zero area")
            _validate_polygon(group)
    if holes:
        _validate_holes(pts, holes)
    zr = geom.get("z_range")
    if "unbounded_z" in geom and type(geom["unbounded_z"]) is not bool:
        raise LayerError("unbounded_z must be a boolean")
    if geom.get("unbounded_z") is True and zr is not None:
        raise LayerError("unbounded_z and z_range cannot both define height behavior")
    if zr is not None and (not isinstance(zr, list) or len(zr) != 2 or
            any(not _finite(n) for n in zr) or zr[0] > zr[1]):
        raise LayerError("z_range must be a finite [min,max]")
    return vertices


def _ring_contains(points, x, y):
    inside = False
    for a, b in zip(points, points[1:] + points[:1]):
        if (a[1] > y) != (b[1] > y) and x < (b[0] - a[0]) * (y - a[1]) / (b[1] - a[1]) + a[0]:
            inside = not inside
    return inside


def _validate_holes(outer, holes):
    """Reject outside, touching, overlapping or nested holes, independent of winding."""
    budget = 2000000
    def intersect(a, b, c, d):
        if (max(a[0], b[0]) < min(c[0], d[0]) or max(c[0], d[0]) < min(a[0], b[0]) or
                max(a[1], b[1]) < min(c[1], d[1]) or max(c[1], d[1]) < min(a[1], b[1])):
            return False
        cross = lambda p, q, r: (q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0])
        p, q, r, s = cross(a, b, c), cross(a, b, d), cross(c, d, a), cross(c, d, b)
        return (p <= 0 <= q or q <= 0 <= p) and (r <= 0 <= s or s <= 0 <= r)
    for index, hole in enumerate(holes):
        if not _ring_contains(outer, *hole[0][:2]):
            raise LayerError("Polygon hole must be strictly inside its outer ring")
        for other in [outer, *holes[:index]]:
            budget -= len(hole) * len(other)
            if budget < 0:
                raise LayerError("Polygon holes are too complex to validate; simplify their boundaries")
            if any(intersect(a, b, c, d) for a, b in zip(hole, hole[1:] + hole[:1])
                   for c, d in zip(other, other[1:] + other[:1])):
                raise LayerError("Polygon hole boundaries cannot intersect or touch")
            if other is not outer and (_ring_contains(other, *hole[0][:2]) or _ring_contains(hole, *other[0][:2])):
                raise LayerError("Polygon holes cannot overlap or contain each other")


def validate_history(history: Any, layer: dict) -> dict | None:
    """Validate complete retained saves; old layers may have no history yet."""
    if history is None:
        if "history_path" in layer:
            raise LayerError("Missing history.json snapshot required by this layer")
        return None
    if layer.get("history_path") != "history.json":
        raise LayerError("History requires layer.history_path=history.json")
    if (not isinstance(history, dict) or type(history.get("schema_version")) is not int or
            history["schema_version"] != 1 or
            _uuid(history.get("layer_uuid"), "history.layer_uuid") != _uuid(layer["layer_uuid"], "layer_uuid")):
        raise LayerError("Invalid history schema or layer UUID")
    entries = history.get("entries")
    if not isinstance(entries, list) or not 1 <= len(entries) <= 1000:
        raise LayerError("history.entries must contain between 1 and 1000 saved versions")
    seen = set()
    for entry in entries:
        if not isinstance(entry, dict):
            raise LayerError("History entry must be an object")
        eid = _uuid(entry.get("id"), "history.entry.id")
        if eid in seen:
            raise LayerError("Duplicate history entry UUID")
        seen.add(eid)
        for key in ("author", "operation", "saved_at"):
            _text(entry.get(key), "history.entry." + key)
        try:
            stamp = datetime.fromisoformat(entry["saved_at"].replace("Z", "+00:00"))
            if not entry["saved_at"].endswith("Z") or stamp.tzinfo is None or stamp.utcoffset() != timezone.utc.utcoffset(stamp):
                raise ValueError()
        except ValueError:
            raise LayerError("History saved_at must be a UTC ISO8601 timestamp") from None
        saved, documents = entry.get("layer"), entry.get("documents")
        if not isinstance(documents, dict):
            raise LayerError("History documents must contain the complete Markdown snapshot")
        validate_layer(saved, documents)
        if _uuid(saved["layer_uuid"], "history.layer_uuid") != _uuid(layer["layer_uuid"], "layer_uuid") or "history_path" in saved:
            raise LayerError("Historical snapshots must belong to this layer and cannot nest history")
    try:
        size = len(json.dumps(history, ensure_ascii=False, allow_nan=False).encode("utf-8"))
    except (TypeError, ValueError, UnicodeError):
        raise LayerError("History must contain finite UTF-8 JSON values") from None
    if size > MAX_HISTORY_BYTES:
        raise LayerError("History exceeds the 256 MiB publication limit; local versions are retained")
    return history


def load_history(folder: Path, layer: dict) -> dict | None:
    if "history_path" not in layer:
        return None
    target = folder / "history.json"
    if target.is_symlink() or not target.resolve().is_relative_to(folder.resolve()):
        raise LayerError("History escapes the layer folder")
    if target.stat().st_size > MAX_HISTORY_BYTES:
        raise LayerError("History exceeds the 256 MiB publication limit; local versions are retained")
    return validate_history(json.loads(target.read_text(encoding="utf-8-sig")), layer)


def _validate_polygon(points):
    def cross(a, b, c):
        return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])
    edges = []
    size = len(points)
    if points[0][:2] == points[-1][:2]:
        raise LayerError("Polygon closure is implicit; do not duplicate the final vertex")
    for i, (a, b) in enumerate(zip(points, points[1:] + points[:1])):
        edges.append((min(a[0], b[0]), max(a[0], b[0]), min(a[1], b[1]), max(a[1], b[1]), i, a, b))
    active = []
    checks = 0
    for edge in sorted(edges, key=lambda e: e[0]):
        active = [candidate for candidate in active if candidate[1] >= edge[0]]
        for other in active:
            checks += 1
            if checks > 2000000:
                raise LayerError("Polygon is too complex to validate; simplify its boundary")
            if (edge[2] > other[3] or edge[3] < other[2] or
                    abs(edge[4] - other[4]) in (1, size - 1)):
                continue
            a, b, c, d = edge[5], edge[6], other[5], other[6]
            c1, c2, c3, c4 = cross(a, b, c), cross(a, b, d), cross(c, d, a), cross(c, d, b)
            if ((c1 <= 0 <= c2 or c2 <= 0 <= c1) and
                    (c3 <= 0 <= c4 or c4 <= 0 <= c3)):
                raise LayerError("Polygon boundary intersects itself")
        active.append(edge)


def load_layer(folder: Path) -> tuple[dict, dict]:
    folder = folder.resolve()
    layer = json.loads((folder / "layer.json").read_text(encoding="utf-8-sig"))
    validate_layer(layer)
    documents = {}
    for relative in description_paths(layer):
        target = (folder / relative).resolve()
        if not target.is_relative_to(folder) or target.is_symlink():
            raise LayerError("Description escapes the layer folder")
        documents[relative] = target.read_text(encoding="utf-8-sig")
    validate_layer(layer, documents)
    return layer, documents


def _svn(executable: str, *args: str, cwd: Path | None = None) -> bytes:
    completed = subprocess.run([executable, *args, "--non-interactive"], cwd=cwd, capture_output=True, timeout=120)
    if completed.returncode:
        # Avoid returning command output: repository URLs can contain credentials.
        raise LayerError("SVN " + args[0] + " failed; verify repository access and revision")
    return completed.stdout


def committed_snapshot(folder: Path, revision: int | None = None, svn: str = "svn") -> dict:
    # Bundled Windows SVN 1.9 uses narrow argv: a Chinese absolute pathname
    # becomes '?'. CreateProcess's working-directory argument is Unicode-safe;
    # use an ASCII relative target, then SVN's percent-encoded repository URLs.
    info = ET.fromstring(_svn(svn, "info", "--xml", ".@", cwd=folder.resolve()))
    entry = info.find("entry")
    if entry is None:
        raise LayerError("Layer directory must be versioned in SVN")
    url = entry.findtext("url", "")
    repository = entry.find("repository")
    if repository is None:
        raise LayerError("Missing SVN repository identity")
    root = repository.findtext("root", "")
    repo_uuid = repository.findtext("uuid", "")
    if revision is None:
        # Resolve a fixed revision first. Every later operation pins both the
        # operative and peg revision to it, including directory history.
        head = ET.fromstring(_svn(svn, "info", "--xml", "-r", "HEAD", url + "@HEAD"))
        revision = int(head.find("entry").attrib["revision"])
    if type(revision) is not int or revision < 1:
        raise LayerError("revision must be a positive committed revision")
    rev = str(revision)
    fixed_url = url.rstrip("/") + "@" + rev
    properties = ET.fromstring(_svn(svn, "proplist", "--xml", "--recursive", "-r", rev, fixed_url))
    if any(prop.attrib.get("name") == "svn:special" for prop in properties.iter("property")):
        raise LayerError("Semantic snapshots cannot contain SVN symbolic links")
    layer = json.loads(_svn(svn, "cat", "-r", rev, url.rstrip("/") + "/layer.json@" + rev).decode("utf-8-sig"))
    validate_layer(layer)
    documents = {}
    for path in description_paths(layer):
        documents[path] = _svn(svn, "cat", "-r", rev, url.rstrip("/") + "/" + urllib.parse.quote(path, safe="/") + "@" + rev).decode("utf-8-sig")
    validate_layer(layer, documents)
    history = ET.fromstring(_svn(svn, "log", "--xml", "-l", "1", "-r", rev + ":1", fixed_url)).find("logentry")
    source = {"repository_uuid": repo_uuid, "repository_root": root,
              "layer_path": urllib.parse.unquote(url[len(root):]).strip("/"),
              "revision": revision, "author": history.findtext("author", "") if history is not None else "",
              "date": history.findtext("date", "") if history is not None else "",
              "last_changed_revision": int(history.attrib["revision"]) if history is not None else revision}
    snapshot = {"layer": layer, "documents": documents, "source": source}
    if "history_path" in layer:
        retained = json.loads(_svn(svn, "cat", "-r", rev, url.rstrip("/") + "/history.json@" + rev).decode("utf-8-sig"))
        snapshot["history"] = validate_history(retained, layer)
    return snapshot


def require_committed_uploads(folder: Path, snapshot: dict, svn: str = "svn") -> None:
    """Do not consume a local draft's leases when publishing an older snapshot."""
    message = ("Pending image uploads require a clean working copy matching the committed snapshot; "
               "save and commit this layer before syncing")
    layer, documents = load_layer(folder)
    # SVN may translate configured EOL styles between repository and working
    # copy; that must not make a clean, committed document appear different.
    normalize = lambda value: value.replace("\r\n", "\n").replace("\r", "\n")
    if (layer != snapshot["layer"] or set(documents) != set(snapshot["documents"]) or
            any(normalize(text) != normalize(snapshot["documents"][path]) for path, text in documents.items())):
        raise LayerError(message)
    if load_history(folder, layer) != snapshot.get("history"):
        raise LayerError(message)
    status = ET.fromstring(_svn(svn, "status", "--xml", "--verbose", "--no-ignore", "--ignore-externals", ".@", cwd=folder.resolve()))
    entries = list(status.iter("wc-status"))
    if not entries or any(
            entry.attrib.get("item") != "normal" or entry.attrib.get("props") not in ("none", "normal") or
            entry.attrib.get("switched") == "true" or entry.attrib.get("tree-conflicted") == "true" or
            entry.attrib.get("wc-locked") == "true" for entry in entries):
        raise LayerError(message)


def image_kind(data: bytes) -> tuple[str, str]:
    if not data or len(data) > MAX_IMAGE_BYTES:
        raise LayerError("Image must be nonempty and no larger than 20 MiB")
    # Decode validation rejects truncated or arbitrary files with magic bytes.
    Image, UnidentifiedImageError = _pillow()
    try:
        with Image.open(io.BytesIO(data)) as im:
            fmt = im.format
            if im.width * im.height > 40000000:
                raise LayerError("Image exceeds 40 megapixels")
            im.verify()
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError):
        raise LayerError("Invalid image") from None
    kinds = {"PNG": ("png", "image/png"), "JPEG": ("jpg", "image/jpeg"), "WEBP": ("webp", "image/webp")}
    if fmt not in kinds:
        raise LayerError("Only PNG, JPEG and WebP images are supported")
    try:
        with Image.open(io.BytesIO(data)) as im:
            im.load()  # JPEG verify() checks headers, not truncated pixel data.
    except (OSError, ValueError):
        raise LayerError("Image pixel data is incomplete or invalid") from None
    return kinds[fmt]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise _service_failure(code)


def _image_request(url: str, key: str, data: bytes | None = None, upload_token: str = "") -> bytes:
    headers = {"X-API-Key": key} if key else {}
    if upload_token:
        headers["X-Neuro-Upload-Token"] = upload_token
    if data is not None:
        headers["Content-Type"] = image_kind(data)[1]
    request = urllib.request.Request(url, data=data, headers=headers)
    try:
        with urllib.request.build_opener(_NoRedirect()).open(request, timeout=60) as response:
            result = response.read(MAX_IMAGE_BYTES + 1)
            if len(result) > MAX_IMAGE_BYTES:
                raise LayerError("Image response exceeds size limit")
            return result
    except urllib.error.HTTPError as exc:
        raise _service_failure(exc.code) from None
    except (urllib.error.URLError, OSError):
        raise _service_failure() from None


def upload_image(path: Path, base: str, key: str) -> dict:
    with path.open("rb") as source:
        data = source.read(MAX_IMAGE_BYTES + 1)
    return _upload_image_bytes(data, base, key)


def _upload_image_bytes(data: bytes, base: str, key: str) -> dict:
    extension, _ = image_kind(data)
    token = secrets.token_hex(32)
    receipt = {"url": base + "/api/sem/images/" + hashlib.sha256(data).hexdigest() + "." + extension, "cleanup_token": token}
    try:
        result = json.loads(_image_request(base + "/api/sem/images", key, data, token))
    except (LayerError, ValueError, OSError) as exc:
        detail = "; " + str(exc) if isinstance(exc, LayerError) else ""
        raise PendingUploadError("Image upload was not confirmed; retain the receipt to retry cleanup" + detail, [receipt]) from exc
    relative = result.get("url", "") if isinstance(result, dict) else ""
    if (not isinstance(result, dict) or not result.get("ok") or not isinstance(relative, str) or
            not IMAGE_PATH.fullmatch(relative) or result.get("cleanup_token") != token or base + relative != receipt["url"]):
        raise PendingUploadError("Image service does not support safe upload receipts; update the cloud service", [receipt])
    result["url"] = base + relative
    result["pending_uploads"] = [receipt]
    return result


def trusted_image_name(url: str, base: str) -> str:
    target = urllib.parse.urlsplit(url)
    configured = urllib.parse.urlsplit(base)
    prefix = configured.path.rstrip("/")
    if ((target.scheme, target.netloc) != (configured.scheme, configured.netloc) or
            target.query or target.fragment or target.username or
            not target.path.startswith(prefix + "/") or
            not IMAGE_PATH.fullmatch(target.path[len(prefix):])):
        raise LayerError("Image must be an immutable resource on the configured shots service")
    return target.path.rsplit("/", 1)[-1]


def verified_image(url: str, base: str, key: str) -> tuple[bytes, str]:
    name = trusted_image_name(url, base)
    data = _image_request(url, key)
    ext, _ = image_kind(data)
    digest = hashlib.sha256(data).hexdigest()
    if name != digest + "." + ext:
        raise LayerError("Image content does not match its immutable reference")
    return data, ext


def preview_png(data: bytes, max_dimension: int = 1600) -> bytes:
    if not 64 <= max_dimension <= 4096:
        raise LayerError("max_dimension must be between 64 and 4096")
    Image, _ = _pillow()
    preview = io.BytesIO()
    with Image.open(io.BytesIO(data)) as im:
        im.draft("RGB", (max_dimension, max_dimension))
        im.thumbnail((max_dimension, max_dimension))
        im.convert("RGBA").save(preview, format="PNG")
    return preview.getvalue()


def fetch_image(url: str, output: Path, base: str, key: str, max_dimension: int = 1600) -> dict:
    data, ext = verified_image(url, base, key)
    if output.suffix.lower() == ".png":
        # UE 4.27's native ImageWrapper has no WebP decoder. Only the local
        # preview is normalized; the content-addressed cloud source is intact.
        data = preview_png(data, max_dimension)
    output.parent.mkdir(parents=True, exist_ok=True)
    temp = output.with_name(output.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        temp.write_bytes(data)
        os.replace(temp, output)
    finally:
        temp.unlink(missing_ok=True)
    return {"ok": True, "path": str(output.resolve())}


def read_upload_manifest(path: Path | None, base: str) -> list:
    if path is None:
        return []
    raw = json.loads(path.read_text(encoding="utf-8-sig"))
    receipts = raw.get("pending_uploads") if isinstance(raw, dict) else raw
    validate_upload_receipts(receipts, base)
    return receipts


def validate_upload_receipts(receipts: list, base: str):
    if not isinstance(receipts, list) or len(receipts) > 10000:
        raise LayerError("pending_uploads must be an array of at most 10000 receipts")
    for receipt in receipts:
        if (not isinstance(receipt, dict) or not isinstance(receipt.get("url"), str) or
                not re.fullmatch(r"[a-f0-9]{64}", str(receipt.get("cleanup_token", "")))):
            raise LayerError("Invalid pending upload receipt")
        trusted_image_name(receipt["url"], base)


def release_uploads(receipts: list, base: str, key: str) -> dict:
    validate_upload_receipts(receipts, base)
    if not receipts:
        return {"ok": True, "released": 0, "removed": 0, "cleanup_pending": False}
    return _document_request(base, key, "POST", "/api/sem/images/release", {"pending_uploads": receipts})


def prepare_document(path: Path, base: str = "", key: str = "") -> dict:
    """Return the full document with uploaded image destinations; never edit it."""
    from vector_atlas import semantic_documents
    with path.open("rb") as source:
        raw = source.read(MAX_DOCUMENT_BYTES + 1)
    if len(raw) > MAX_DOCUMENT_BYTES:
        raise LayerError("Markdown exceeds 4 MiB")
    markdown = raw.decode("utf-8-sig")
    if "\x00" in markdown:
        raise LayerError("Markdown must be UTF-8 text")
    spans = semantic_documents.destinations(markdown)
    if spans and not base:
        base, key = resolve_document_endpoint()
    targets, local, remote = {}, {}, set()
    # Preflight all paths and image data before issuing the first upload.
    for start, end in spans:
        destination = markdown[start:end]
        if destination.startswith(("http://", "https://")):
            trusted_image_name(destination, base)
            remote.add(destination)
            targets[(start, end)] = destination
            continue
        image = semantic_documents.local_path(destination, path.resolve().parent)
        with image.open("rb") as source:
            image_kind(source.read(MAX_IMAGE_BYTES + 1))
        local[(start, end)] = image
    receipts, uploaded = [], {}
    try:
        for span, image in local.items():
            if image not in uploaded:
                result = upload_image(image, base, key)
                uploaded[image] = result["url"]
                receipts.extend(result["pending_uploads"])
            targets[span] = uploaded[image]
        for url in sorted(remote):
            # The source layer may remove its last reference while this new
            # draft is still being edited. Acquire an independent lease for
            # the identical immutable bytes instead of borrowing that lifetime.
            data, _ = verified_image(url, base, key)
            result = _upload_image_bytes(data, base, key)
            receipts.extend(result["pending_uploads"])
        for (start, end), url in sorted(targets.items(), reverse=True):
            markdown = markdown[:start] + url + markdown[end:]
        if len(markdown.encode("utf-8")) > MAX_DOCUMENT_BYTES:
            raise LayerError("Rewritten Markdown exceeds 4 MiB")
        return {"ok": True, "markdown": markdown, "pending_uploads": receipts,
                "uploaded": len(uploaded) + len(remote)}
    except (LayerError, OSError, ValueError, RuntimeError) as exc:
        if isinstance(exc, PendingUploadError):
            receipts.extend(exc.pending_uploads)
        try:
            release_uploads(receipts, base, key)
            remaining = []
        except (LayerError, OSError, ValueError, RuntimeError):
            remaining = receipts
        detail = "; " + str(exc) if isinstance(exc, LayerError) else ""
        raise PendingUploadError("Document import failed; original Markdown was not changed" + detail, remaining) from exc


def convert_rows(table: dict, rows: list, map_key: str, space_no: str, category: str) -> tuple[dict, dict]:
    """Convert one Sunshine sem table, retaining original payload and z range.

    Never updates region_geom/region_level cloud tables or RegionIndex rules.
    Unlocated rows remain in source metadata instead of inventing coordinates.
    """
    if table.get("map_scope") not in (None, "", "global", map_key, space_no):
        raise LayerError("Source table scope does not match the explicitly selected map/space")
    seed = "neuromap-sunshine:" + map_key + ":" + space_no + ":" + table["table_id"]
    lid = str(uuid.uuid5(uuid.NAMESPACE_URL, seed))
    layer = {"schema_version": 1, "layer_uuid": lid,
             "name": table.get("name") or table["table_id"], "category": category,
             "map_key": map_key, "space_no": space_no, "coordinate_system": "unreal_cm",
             "source": {"kind": "sunshine", "table": table, "unlocated_rows": []}, "features": []}
    docs = {}
    for row in rows:
        geom = row.get("geom")
        if not geom:
            layer["source"]["unlocated_rows"].append(row)
            continue
        fid = str(uuid.uuid5(uuid.UUID(lid), str(row["row_key"])))
        payload = row.get("payload") or {}
        name = str(payload.get("name") or row["row_key"])
        zr = geom.get("z")
        points = geom["points"]
        if geom["type"] == "polygon" and len(points) > 1 and points[0] == points[-1]:
            points = points[:-1]  # New contract closes polygons implicitly.
        geometry = {"type": geom["type"], "points": [[p[0], p[1], zr[0] if zr else 0] for p in points]}
        if zr is not None:
            geometry["z_range"] = zr
        else:
            geometry["unbounded_z"] = True
        path = "regions/" + fid + ".md"
        layer["features"].append({"uuid": fid, "name": name, "geometry": geometry,
                                  "description_path": path, "source": {"row_key": row["row_key"], "payload": payload}})
        docs[path] = "# " + name + "\n\n## 功能描述\n\n\n## 设计语义\n\n\n## 原画参考\n\n\n## 导入来源\n\n```json\n" + json.dumps(payload, ensure_ascii=False, indent=2) + "\n```\n"
    validate_layer(layer, docs)
    return layer, docs


def _write_new_layer(output: Path, layer: dict, documents: dict) -> None:
    """Publish a complete draft directory without exposing half-written files."""
    validate_layer(layer, documents)
    if output.exists():
        raise LayerError("Conversion output already exists; edited layers are never overwritten")
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".neuromap-import-", dir=output.parent) as temporary:
        staged = Path(temporary) / "layer"
        staged.mkdir()
        for path, text in documents.items():
            target = staged / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
        (staged / "layer.json").write_text(json.dumps(layer, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        if output.exists():
            raise LayerError("Conversion output was created concurrently; no files overwritten")
        staged.rename(output)


# --------------------------------------------------------------------------
# Sunshine 地图分区 -> 可编辑语义图层（regions-v2）
#
# 与 v1（整表转换：1 个几何层 + 3 个中心点层）的区别：按 Sunshine 自己的
# 三级语义拆层——一级/二级/三级区域各自成层（要素 = 该级命名的区域多边形），
# 未被任何级别命名的注册分区进「未命名分区」层。成员资格镜像
# region_query._add_geom_row 的运行时口径（注册过滤 is_client==1 且
# !is_hide 且无 cave、region_group 组归并、linked_space 二级按 space 过滤），
# 但三级**不做** level_name 显示过滤——层级归属按配置表结构，不按显示规则。
#
# 再导入（xlsx 设计表更新后）merge-new 语义：
#   * 已存在的图层只补新增 gid（要素 UUID 确定性生成，幂等）；
#   * 用户改过的要素（几何/名称/文档）一律不动；
#   * 源端消失的 gid 打 source.stale 标记而不是删除（复活则自动摘掉）；
#   * 用户删过的 gid 由 .neuromap-import.json 台账保证不再被补回。
# --------------------------------------------------------------------------

# (level_key, 图层名, 语义表 id, 级别号)；unnamed 没有对应语义表
REGION_LAYER_SPECS = (
    ("l1", "一级区域", "region_level_1", 1),
    ("l2", "二级区域", "region_level_2", 2),
    ("l3", "三级区域", "region_level_3", 3),
    ("unnamed", "未命名分区", None, 0),
)

# 各层默认色（sRGB）：一层金、二层蓝、三层紫、未命名灰
REGION_LAYER_COLORS = {"l1": "#F2C14E", "l2": "#4EA1F2",
                       "l3": "#8E6BF0", "unnamed": "#9AA3AD"}

# 导入台账（每图层一份，不进 layer.json）：记录导入交付过的全部 gid，
# 用户之后删除的要素据此不会在再导入时复活。
REGION_IMPORT_STATE = ".neuromap-import.json"


def _region_doc(name: str, source: dict) -> str:
    return ("# " + name + "\n\n## 功能描述\n\n\n## 设计语义\n\n\n## 原画参考\n\n\n"
            "## 导入来源\n\n```json\n" + json.dumps(source, ensure_ascii=False, indent=2) + "\n```\n")


def _region_feature(layer_uuid: str, geometry_id: str, gid: int, name: str,
                    level: int, geom_row: dict, level_payload: dict | None,
                    member_rids: list, version: int) -> tuple[dict, str, str]:
    """一个逻辑区域 -> 图层要素 + Markdown 文档。要素 UUID 由 (图层, gid) 确定性生成。"""
    fid = str(uuid.uuid5(uuid.UUID(layer_uuid), "gid:" + str(gid)))
    geom = geom_row.get("geom") or {}
    raw_points = [list(p) for p in (geom.get("points") or [])]
    # 设计表偶发相邻重复点（零长度段，几何上是无操作）：去重以免校验拒绝整个图层。
    points = []
    for point in raw_points:
        if not points or point != points[-1]:
            points.append(point)
    if len(points) > 1 and points[0] == points[-1]:
        points = points[:-1]  # 契约：多边形闭合是隐式的，不重复末点
    zr = geom.get("z")
    geometry = {"type": "polygon",
                "points": [[p[0], p[1], zr[0] if zr else 0] for p in points]}
    if zr is not None:
        geometry["z_range"] = zr
    else:
        geometry["unbounded_z"] = True
    source = {"table": geometry_id, "row_key": str(gid), "rid": gid,
              "level": level, "member_rids": list(member_rids), "version": version,
              "payload": geom_row.get("payload") or {}}
    if level_payload:
        source["region_row"] = level_payload
    doc_path = "regions/" + fid + ".md"
    feature = {"uuid": fid, "name": name, "geometry": geometry,
               "description_path": doc_path, "source": source}
    return feature, doc_path, _region_doc(name, source)


def _require_import_editable(folder: Path, svn: str | None = None) -> None:
    """Reimport may edit plain drafts, but cannot bypass working-copy locks."""
    folder = folder.resolve()
    if not any((ancestor / ".svn").exists() for ancestor in (folder, *folder.parents)):
        return
    executable = svn or os.environ.get("NEUROMAP_SVN", "svn")
    message = "Existing region layer was preserved: cannot verify its SVN edit permission; check working-copy state, repository access and the SVN executable"
    try:
        status = ET.fromstring(_svn(executable, "status", "--xml", "--verbose", "--depth", "empty",
                                   "--ignore-externals", "layer.json@", cwd=folder))
        entries = list(status.iter("entry"))
        if not entries:
            # A file inside an unversioned directory has no status entry; only
            # SVN's explicit classification of that exact directory grants a
            # local draft. An absent/failed response never grants editing.
            parent_status = ET.fromstring(_svn(executable, "status", "--xml", "--verbose", "--depth", "empty",
                                              "--ignore-externals", ".@", cwd=folder))
            parents = list(parent_status.iter("entry"))
            parent = parents[0].find("wc-status") if len(parents) == 1 and parents[0].attrib.get("path") == "." else None
            if (parent is not None and parent.attrib.get("item") == "unversioned" and
                    parent.attrib.get("props") in ("none", "normal") and
                    not any(parent.attrib.get(flag) == "true" for flag in ("tree-conflicted", "switched", "wc-locked"))):
                return
        if len(entries) != 1 or entries[0].attrib.get("path") != "layer.json":
            raise LayerError(message)
        state = entries[0].find("wc-status")
        if (state is None or state.attrib.get("props") == "conflicted" or
                any(state.attrib.get(flag) == "true" for flag in ("tree-conflicted", "switched", "wc-locked"))):
            raise LayerError(message)
        item = state.attrib.get("item")
        if item in ("unversioned", "added"):
            return  # New local draft: there is no repository manifest to lock.
        if item not in ("normal", "modified"):
            raise LayerError(message)
        local = ET.fromstring(_svn(executable, "info", "--xml", "layer.json@", cwd=folder)).find("entry")
        if local is None or local.find("wc-info") is None or local.findtext("wc-info/schedule") != "normal":
            raise LayerError(message)
        remote = ET.fromstring(_svn(executable, "info", "--xml", "--revision", "HEAD", "layer.json@", cwd=folder)).find("entry")
        if remote is None:
            raise LayerError(message)
        local_token = local.findtext("lock/token", "")
        remote_lock = remote.find("lock")
        if remote_lock is not None and (not local_token or local_token != remote_lock.findtext("token", "")):
            raise LayerError("Existing region layer was preserved: it is locked by another working copy; acquire its SVN lock before reimporting")
        whole = ET.fromstring(_svn(executable, "status", "--xml", "--verbose", "--depth", "infinity",
                                  "--ignore-externals", ".@", cwd=folder))
        for state in whole.iter("wc-status"):
            if (state.attrib.get("item") not in ("normal", "modified", "added", "unversioned", "ignored", "none") or
                    state.attrib.get("props") == "conflicted" or
                    any(state.attrib.get(flag) == "true" for flag in ("tree-conflicted", "switched", "wc-locked"))):
                raise LayerError(message)
    except LayerError as exc:
        if str(exc).startswith("Existing region layer was preserved:"):
            raise
        raise LayerError(message) from None
    except (OSError, ValueError, ET.ParseError, subprocess.SubprocessError):
        raise LayerError(message) from None


def _import_fingerprints(folder: Path) -> dict[str, str | None]:
    """Track the complete local draft, independently of SVN permissions."""
    manifest = (folder / "layer.json").read_bytes()
    layer = json.loads(manifest.decode("utf-8-sig"))
    validate_layer(layer)
    paths = [*description_paths(layer), "history.json", REGION_IMPORT_STATE]
    result = {"layer.json": hashlib.sha256(manifest).hexdigest()}
    for relative in paths:
        target = folder / relative
        if not target.resolve().is_relative_to(folder.resolve()):
            raise LayerError("Description escapes the layer folder")
        result[relative] = hashlib.sha256(target.read_bytes()).hexdigest() if target.exists() else None
    return result


def _merge_region_layer(folder: Path, fresh: dict, fresh_docs: dict, version: int, svn: str | None = None,
                        *, local_authoring: bool = False) -> dict:
    """再导入合并：只补新增 gid；源端消失的打 stale；其余一律不动。

    先写新文档、再原子换 layer.json、最后落台账——任何一步失败都留下可
    重入状态（确定性 UUID + 存在即跳过）。
    """
    original_files = _import_fingerprints(folder)
    layer, documents = load_layer(folder)  # 完整校验 + 现有文档全文
    original_paths = set(documents)
    state_path = folder / REGION_IMPORT_STATE
    try:
        state = json.loads(state_path.read_text(encoding="utf-8-sig")) if state_path.exists() else {}
    except (ValueError, OSError):
        raise LayerError("导入台账损坏，请修复或删除后重试：" + state_path.name) from None
    ever = {str(v) for v in state.get("added_rids", [])}
    present = {}
    for feature in layer["features"]:
        source = feature.get("source") or {}
        rid = source.get("rid", source.get("row_key"))
        if rid is not None:
            present[str(rid)] = feature
    ever |= set(present)  # 台账引入前的老图层：现有要素视同已交付
    fresh_by_gid = {str(f["source"]["rid"]): f for f in fresh["features"]}
    added = 0
    for gid, feature in fresh_by_gid.items():
        if gid in present or gid in ever:
            continue
        if (folder / feature["description_path"]).exists():
            continue  # 文档路径撞车（确定性 fid 下不该发生）：宁可跳过不可覆盖
        if layer["schema_version"] == 2:
            # Only newly imported semantics need conversion. Existing edited
            # shapes, holes, names, colors, UUIDs and documents stay untouched.
            feature = dict(feature)
            feature["geometries"] = [{**feature.pop("geometry"), "uuid": feature["uuid"]}]
        layer["features"].append(feature)
        documents[feature["description_path"]] = fresh_docs[feature["description_path"]]
        ever.add(gid)
        added += 1
    stale = revived = 0
    for gid, feature in present.items():
        source = feature.setdefault("source", {})
        if gid not in fresh_by_gid:
            if not source.get("stale"):
                source["stale"] = True
                stale += 1
        elif source.pop("stale", None) is not None:
            revived += 1
    source = layer.setdefault("source", {})
    source["version"] = version
    for field in ("fingerprint", "design_rev", "design_root", "unlocated_rows"):
        if isinstance(fresh.get("source"), dict) and field in fresh["source"]:
            source[field] = fresh["source"][field]
    validate_layer(layer, documents)
    if not local_authoring:
        _require_import_editable(folder, svn)

    def require_unchanged():
        try:
            unchanged = _import_fingerprints(folder) == original_files
        except (OSError, ValueError):
            unchanged = False
        if not unchanged:
            raise LayerError("Existing region file changed during import; local edits were preserved. Refresh and retry")

    require_unchanged()
    temp = folder / ("layer.json." + uuid.uuid4().hex + ".tmp")
    created = {}
    published = False
    try:
        temp.write_text(json.dumps(layer, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        for path_text in documents.keys() - original_paths:
            target = folder / path_text
            target.parent.mkdir(parents=True, exist_ok=True)
            data = documents[path_text].encode("utf-8")
            try:
                with target.open("xb") as output:
                    created[target] = data
                    output.write(data)
            except FileExistsError:
                raise LayerError("Import document was created concurrently; no existing document was overwritten") from None
        require_unchanged()
        os.replace(temp, folder / "layer.json")
        published = True
    finally:
        temp.unlink(missing_ok=True)
        if not published:
            for target, data in created.items():
                # Remove only this attempt's complete unpublished documents;
                # a concurrent edit always belongs to its editor.
                if target.exists() and target.read_bytes() == data:
                    target.unlink()
    state_path.write_text(json.dumps({"added_rids": sorted(ever)}, ensure_ascii=False, indent=2) + "\n",
                          encoding="utf-8")
    return {"added": added, "stale": stale, "revived": revived, "features": len(layer["features"])}


def import_cloud_regions(root: Path, map_key: str, space_no: str, base: str, key: str, svn: str | None = None,
                         *, local_authoring: bool = False) -> dict:
    """云端 Sunshine 分区 -> 可编辑语义图层草稿（三级各一层 + 未命名层）。

    首次导入创建图层；再次导入走 merge-new（见 _merge_region_layer）。
    不写云端、不提交 SVN——产物只是本地草稿。
    local_authoring 由 Slate 显式启用，只跳过 SVN 检查；保留磁盘并发检查。
    """
    _text(map_key, "map_key")
    _text(space_no, "space_no")

    def catalog():
        result = _document_request(base, key, "GET", "/api/sem/tables", params={"map_key": map_key})
        return {t["table_id"]: t for t in result.get("tables", [])
                if t.get("cat_id") == "map_region" and t.get("source") == "import"}
    before = catalog()
    geometry_id = "region_geom_" + space_no
    if geometry_id not in before or before[geometry_id].get("map_scope") != space_no:
        raise LayerError("No Sunshine geometry layer exists for the explicit map/space")
    ids = [geometry_id] + ["region_level_" + str(n) for n in (1, 2, 3) if "region_level_" + str(n) in before]
    rows = {}
    for tid in ids:
        rows[tid] = _document_request(base, key, "GET", "/api/sem/rows", params={"table_id": tid, "limit": "200001"}).get("rows", [])
        if len(rows[tid]) != before[tid].get("rows"):
            raise LayerError("Source row counts changed or exceeded the import limit; retry after the cloud import finishes")
    after = catalog()
    if any(tid not in after or any(before[tid].get(k) != after[tid].get(k) for k in ("version", "updated_at", "rows")) for tid in ids):
        raise LayerError("Sunshine source changed during download; retry after the cloud import finishes")
    versions = {before[tid].get("version") for tid in ids}
    if len(versions) > 1:
        raise LayerError("Sunshine geometry and hierarchy versions differ; finish source import before converting")
    version = before[geometry_id].get("version")
    return _import_region_layers(root, map_key, space_no, geometry_id, rows, version, svn,
                                 local_authoring=local_authoring)


def _import_region_layers(root: Path, map_key: str, space_no: str, geometry_id: str, rows: dict,
                          version: int, svn: str | None = None, *, local_authoring: bool = False,
                          uuid_suffix: str = "", extra_source: dict | None = None) -> dict:
    """rows（{table_id: [row]}）-> 四个可编辑分区图层；云端与本地设计表通路共用。

    uuid_suffix 非空时各层获得新身份（另存为语义：UUID 种子与图层名都带后缀）；
    extra_source 并入各层 layer.json 的 source（本地通路的指纹/设计表版本等）。
    """
    category = "地图分区"

    # 注册过滤 + 组归并（与 region_query._add_geom_row 同语义；组内后来者
    # 胜出当代表多边形，与 8777 区域图层一致）
    geom_by_gid = {}
    members = {}
    for row in rows[geometry_id]:
        payload = row.get("payload") or {}
        if payload.get("is_client") != 1 or payload.get("is_hide") in (1, "1") or payload.get("cave"):
            continue
        if len((row.get("geom") or {}).get("points") or []) < 3:
            continue
        try:
            rid = int(str(payload.get("id")).strip())
            gid = int(str(payload.get("group")).strip()) if payload.get("group") is not None else rid
        except (TypeError, ValueError):
            continue
        geom_by_gid[gid] = row
        members.setdefault(gid, []).append(rid)

    # 级别归属（配置表结构语义：linked_space 二级按 space 过滤；三级不按
    # level_name 显示过滤——那是运行时规则，不是层级归属规则）
    def level_map(tid, level):
        out = {}
        for row in rows.get(tid, []):
            payload = row.get("payload") or {}
            try:
                rid = int(str(payload.get("ins_region_id")).strip())
            except (TypeError, ValueError):
                continue
            if level == 2 and payload.get("linked_space_no") and str(payload["linked_space_no"]) != space_no:
                continue
            out[rid] = payload
        return out
    levels = {"l1": level_map("region_level_1", 1),
              "l2": level_map("region_level_2", 2),
              "l3": level_map("region_level_3", 3)}
    l1_by_no = {p.get("no"): p for p in levels["l1"].values()}
    l2_by_no = {p.get("no"): p for p in levels["l2"].values()}

    def path_for(level, payload):
        name = str(payload.get("name") or "")
        if level == 1:
            return name
        if level == 2:
            up = l1_by_no.get(payload.get("belong_first")) or {}
            return "/".join(x for x in (str(up.get("name") or ""), name) if x)
        mid = l2_by_no.get(payload.get("belong_second")) or {}
        up = l1_by_no.get(mid.get("belong_first")) or {}
        return "/".join(x for x in (str(up.get("name") or ""), str(mid.get("name") or ""), name) if x)

    named = set(levels["l1"]) | set(levels["l2"]) | set(levels["l3"])
    plans = {"l1": [], "l2": [], "l3": [], "unnamed": []}
    unlocated = {"l1": [], "l2": [], "l3": []}
    for key, level in (("l1", 1), ("l2", 2), ("l3", 3)):
        for gid, payload in levels[key].items():
            if gid in geom_by_gid:
                plans[key].append((gid, payload))
            else:
                unlocated[key].append({"row_key": str(payload.get("no")), "ins_region_id": gid,
                                       "name": payload.get("name") or "",
                                       "reason": "no registered geometry"})
    for gid in geom_by_gid:
        if gid not in named:
            plans["unnamed"].append((gid, None))
    for key in plans:
        plans[key].sort(key=lambda item: item[0])  # 确定性输出，diff 友好

    # 识别已有图层（重命名/移动过的也算；UUID 是唯一身份）
    root = root.resolve()
    existing = {}
    if root.exists():
        for path in root.rglob("layer.json"):
            try:
                existing[_uuid(json.loads(path.read_text(encoding="utf-8-sig")).get("layer_uuid"), "layer_uuid")] = path.parent
            except (ValueError, OSError):
                raise LayerError("Existing semantic directory contains an unreadable layer; repair it before importing") from None
    results = []
    imported = merged = added_total = stale_total = 0
    for key, label, table_id, level in REGION_LAYER_SPECS:
        lid = str(uuid.uuid5(uuid.NAMESPACE_URL,
                             "neuromap-sunshine:" + map_key + ":" + space_no + ":regions:" + key +
                             ((":" + uuid_suffix) if uuid_suffix else "")))
        features, documents = [], {}
        for gid, payload in plans[key]:
            name = (str(payload.get("name") or "") if payload else "") \
                or str((geom_by_gid[gid].get("payload") or {}).get("name") or "") \
                or "未命名 " + str(gid)
            feature, doc_path, doc = _region_feature(
                lid, geometry_id, gid, name, level, geom_by_gid[gid], payload,
                members.get(gid, []), version)
            feature["display_color"] = REGION_LAYER_COLORS[key]
            if payload:
                feature["source"]["name_path"] = path_for(level, payload)
            # 逐要素校验：源数据里的退化多边形（自交等）只跳过该行，不拖垮整个导入。
            try:
                validate_layer({"schema_version": 1, "layer_uuid": lid, "name": label,
                                "category": category, "map_key": map_key, "space_no": space_no,
                                "coordinate_system": "unreal_cm", "features": [feature]},
                               {doc_path: doc})
            except LayerError as exc:
                unlocated.setdefault(key, []).append(
                    {"row_key": str(gid), "payload": geom_by_gid[gid].get("payload") or {},
                     "skipped": str(exc)})
                continue
            features.append(feature)
            documents[doc_path] = doc
        source = {"kind": "sunshine", "importer": "regions-v2", "level": key,
                  "geometry_table": geometry_id, "level_table": table_id,
                  "version": version,
                  "unlocated_rows": unlocated.get(key, [])}
        if extra_source:
            source.update(extra_source)
        layer = {"schema_version": 1, "layer_uuid": lid,
                 "name": label + (("·" + uuid_suffix) if uuid_suffix else ""),
                 "category": category,
                 "map_key": map_key, "space_no": space_no, "coordinate_system": "unreal_cm",
                 "source": source,
                 "features": features}
        if lid in existing:
            outcome = _merge_region_layer(existing[lid], layer, documents, version, svn,
                                          local_authoring=local_authoring)
            merged += 1
            added_total += outcome["added"]
            stale_total += outcome["stale"]
            results.append({"layer_uuid": lid, "name": layer["name"], "path": str(existing[lid]),
                            "merged": True, **outcome})
            continue
        if not features:
            continue  # 空层不创建；将来源端出现该级区域时会按新层创建
        destination = root / category / ("sunshine_" + key + "_" + lid[:8])
        if destination.exists():
            raise LayerError("Import destination already exists with a different identity; no files overwritten")
        _write_new_layer(destination, layer, documents)
        (destination / REGION_IMPORT_STATE).write_text(
            json.dumps({"added_rids": [str(g) for g, _ in plans[key]]}, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8")
        imported += 1
        results.append({"layer_uuid": lid, "name": layer["name"], "path": str(destination),
                        "merged": False, "added": len(features), "stale": 0, "revived": 0,
                        "features": len(features)})
    return {"ok": True, "imported": imported, "merged": merged,
            "added": added_total, "stale": stale_total,
            "layers": results, "source_version": version, "drafts_only": True,
            "message": ("分区图层已就绪：新建 %d 层、再导入合并 %d 层（新增 %d 要素、"
                        "源端已删除并标记 stale %d 要素）。"
                        % (imported, merged, added_total, stale_total)) +
                        ("已写入本地草稿；版本管理请在外部客户端处理。" if local_authoring else "保存并提交 SVN 后共享。")}


# --------------------------------------------------------------------------
# 本地 LegacyEditor 设计表 -> 语义图层（regions-v2 的本机通路，不经云端服务）
#
# 数据流：design_root 下的 Excel（region_import 解析）-> 与云端通路相同的
# rows 结构 -> _import_region_layers 建层/合并。分享走用户对图层目录显式
# SVN 提交；本通路只写本地草稿，不接触网络服务。
# --------------------------------------------------------------------------

def _resolve_design_root(design_root: Path) -> Path:
    """用户可能选到 project_trunk 根目录：自动下探一层 design。"""
    design_root = design_root.resolve()
    if (design_root / "DesignTables").is_dir():
        return design_root
    nested = design_root / "design"
    if (nested / "DesignTables").is_dir():
        return nested
    raise LayerError("设计表目录下找不到 DesignTables（应选 <project_trunk>/design 或其上一层）：" + str(design_root))


def _space_folder_name(design_root: Path, space_no: str) -> str:
    """space_no -> 副本目录名：内置表优先，否则扫描「InstanceData」目录的 '<space>_' 前缀。"""
    from vector_atlas import region_import
    try:
        sp = int(str(space_no).strip())
    except (TypeError, ValueError):
        raise LayerError("space_no 必须是数字：" + str(space_no)) from None
    base = design_root.joinpath(*region_import.COPY_DATA)
    folder = region_import.DEFAULT_SPACES.get(sp)
    if folder and (base / folder).is_dir():
        return folder
    prefix = str(sp) + "_"
    matches = sorted(p.name for p in base.iterdir() if p.is_dir() and p.name.startswith(prefix)) if base.is_dir() else []
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise LayerError("InstanceData目录下找不到 %s_ 前缀的场景目录：%s" % (sp, base))
    raise LayerError("space %s 有多个候选场景目录，无法判定：%s" % (sp, "、".join(matches)))


def _find_svn(svn: str | None = None) -> str | None:
    """svn 可执行：参数 > NEUROMAP_SVN > PATH > TortoiseSVN 默认安装位置。"""
    candidates = []
    if svn:
        candidates.append(svn)
    env = os.environ.get("NEUROMAP_SVN")
    if env and env not in candidates:
        candidates.append(env)
    candidates.extend(["svn", r"C:\Program Files\TortoiseSVN\bin\svn.exe"])
    for candidate in candidates:
        try:
            probe = subprocess.run([candidate, "--version", "--quiet"], capture_output=True, timeout=15)
            if probe.returncode == 0:
                return candidate
        except (OSError, subprocess.SubprocessError):
            continue
    return None


def check_design_freshness(design_root: Path, folder: str, svn: str | None = None) -> dict:
    """对两个关键路径跑 svn status -u：RegionConfig所在目录 + 目标副本目录。

    返回 {'is_working_copy': bool, 'stale': [...], 'modified': [...], 'warnings': [...],
    'revision': int|None}。stale = 服务器有更新（<repos> 元素）；modified = 本地未提交改动。
    新鲜度是提示不是闸门：任何失败只进 warnings，不阻断导入。
    """
    from vector_atlas import region_import
    result = {"is_working_copy": False, "stale": [], "modified": [], "warnings": [], "revision": None}
    executable = _find_svn(svn)
    if not executable:
        result["warnings"].append("找不到 svn 可执行文件，无法核对设计表是否最新（可用 NEUROMAP_SVN 指定）")
        return result
    try:
        info = ET.fromstring(_svn(executable, "info", "--xml", ".", cwd=design_root))
        entry = info.find("entry")
        if entry is None:
            raise LayerError("no entry")
        result["is_working_copy"] = True
        rev = entry.attrib.get("revision")
        result["revision"] = int(rev) if rev and rev.isdigit() else None
    except LayerError:
        result["warnings"].append("该目录不是 SVN 工作副本，无法与服务器核对版本；将按当前文件内容导入")
        return result
    # svn status 的 XML 里 <wc-status> 带 <repos> 子元素 = 远端有更新。
    # 中文路径安全：cwd 用 Unicode 目录、target 用 "."，argv 不拼中文（SVN 1.9 窄 argv 坑）。
    checks = [(design_root / region_import.REGION_CONFIG[0] / region_import.REGION_CONFIG[1],
               lambda name: name.endswith(region_import.REGION_CONFIG[2])),
              (design_root.joinpath(*region_import.COPY_DATA) / folder,
               lambda name: "ins_region" in name and name.endswith((".xlsx", ".xls")))]
    for directory, wanted in checks:
        if not directory.is_dir():
            result["warnings"].append("目录不存在，跳过新鲜度检查：" + str(directory))
            continue
        try:
            status = ET.fromstring(_svn(executable, "status", "-u", "--xml", "--ignore-externals", ".", cwd=directory))
        except LayerError:
            result["warnings"].append("无法连接 SVN 服务器核对更新（%s）；将按当前文件内容导入" % directory.name)
            continue
        for entry in status.iter("entry"):
            name = os.path.basename(entry.attrib.get("path", "").replace("/", os.sep))
            if not wanted(name):
                continue
            state = entry.find("wc-status")
            if state is None:
                continue
            if state.find("repos") is not None:
                result["stale"].append(name)
            if state.attrib.get("item") in ("modified", "conflicted", "replaced"):
                result["modified"].append(name)
    return result


def parse_local_region_rows(design_root: Path, space_no: str) -> tuple[dict, dict]:
    """解析本地设计表为云端通路同款的 rows 结构。返回 (rows, 解析摘要)。"""
    from vector_atlas import region_import
    folder = _space_folder_name(design_root, space_no)
    sp = int(str(space_no).strip())
    stats = region_import.Stats()
    regions = region_import.merge_space(sp, folder, str(design_root), stats)
    sem = region_import.parse_semantics(str(design_root), stats)
    rows = {"region_geom_" + str(sp): [region_import._region_row(r) for r in regions.values()]}
    for lv, tid in (("l1", "region_level_1"), ("l2", "region_level_2"), ("l3", "region_level_3")):
        rows[tid] = [{"row_key": str(r["no"]), "payload": r, "geom": region_import._level_geom(r)}
                     for r in sem[lv]]
    st = stats.per_space.get(sp, {})
    summary = {"space_folder": folder,
               "counts": {tid: len(trows) for tid, trows in rows.items()},
               "parse": {"files": st.get("files", 0), "files_failed": st.get("files_failed", []),
                         "rows_total": st.get("rows_total", 0), "rows_skip0": st.get("rows_skip0", 0),
                         "conflicts": st.get("conflicts", 0), "unique_ids": st.get("unique_ids", 0),
                         "poly_parse_errors": st.get("poly_parse_errors", 0),
                         "with_poly": st.get("with_poly", 0), "without_poly": st.get("without_poly", 0)},
               "warnings": list(stats.warnings)}
    return rows, summary


def _rows_fingerprint(rows: dict) -> str:
    """规范化内容指纹：表 + row_key + 名称 + 语义挂接 + 顶点 + 高度范围。"""
    items = []
    for tid in sorted(rows):
        for row in rows[tid]:
            payload = row.get("payload") or {}
            geom = row.get("geom") or {}
            items.append([tid, str(row.get("row_key")),
                          str(payload.get("name") or ""), str(payload.get("ins_region_id") or ""),
                          geom.get("points"), geom.get("z")])
    blob = json.dumps(items, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _existing_region_fingerprint(root: Path, map_key: str, space_no: str) -> str | None:
    """现有正式分区图层（无 save-as 后缀）记录的源数据指纹；找不到/未记录返回 None。"""
    for key, _label, _table_id, _level in REGION_LAYER_SPECS:
        lid = str(uuid.uuid5(uuid.NAMESPACE_URL,
                             "neuromap-sunshine:" + map_key + ":" + space_no + ":regions:" + key))
        folder = None
        if root.exists():
            for path in root.rglob("layer.json"):
                try:
                    candidate = json.loads(path.read_text(encoding="utf-8-sig"))
                except (ValueError, OSError):
                    continue
                if str(candidate.get("layer_uuid", "")).lower() == lid:
                    folder = candidate
                    break
        if folder is not None:
            fingerprint = (folder.get("source") or {}).get("fingerprint")
            if isinstance(fingerprint, str) and fingerprint:
                return fingerprint
    return None


def import_local_regions(root: Path, map_key: str, space_no: str, design_root: Path,
                         *, save_as: str = "", svn: str | None = None,
                         local_authoring: bool = False, check_only: bool = False) -> dict:
    """本地 LegacyEditor 设计表 -> 可编辑语义图层草稿（不接触云端）。

    save_as 非空 = 另存为带后缀的新图层身份（原图层不动）；空 = 合并到现有图层
    （merge-new：只补新增、源端消失打 stale、用户编辑不动、台账防复活）。
    check_only = 只解析与预检（新鲜度 + 指纹对比），不写任何文件。
    """
    _text(map_key, "map_key")
    _text(space_no, "space_no")
    if save_as and not re.fullmatch(r"[0-9A-Za-z_一-鿿（）()\-]{1,32}", save_as):
        raise LayerError("另存为后缀只能是中英文、数字、括号、短横线与下划线（1-32 字）")
    design_root = _resolve_design_root(Path(design_root))
    freshness = check_design_freshness(design_root, _space_folder_name(design_root, space_no), svn)
    rows, summary = parse_local_region_rows(design_root, space_no)
    fingerprint = _rows_fingerprint(rows)
    previous = _existing_region_fingerprint(Path(root), map_key, space_no)
    report = {"fingerprint": fingerprint, "previous_fingerprint": previous,
              "changed": (None if previous is None else fingerprint != previous),
              "freshness": freshness, **summary}
    if check_only:
        return {"ok": True, "check_only": True, "drafts_only": True, **report}
    version = int(time.time())
    extra_source = {"fingerprint": fingerprint, "design_root": str(design_root)}
    if freshness.get("revision") is not None:
        extra_source["design_rev"] = freshness["revision"]
    result = _import_region_layers(Path(root), map_key, space_no, "region_geom_" + str(int(space_no)),
                                   rows, version, svn, local_authoring=local_authoring,
                                   uuid_suffix=save_as, extra_source=extra_source)
    result.update(report)
    warnings = list(freshness.get("warnings") or [])
    if freshness.get("stale"):
        warnings.append("服务器上有 %d 个分区相关文件比本地新（建议先 svn update）：%s"
                        % (len(freshness["stale"]), "、".join(freshness["stale"][:8])))
    if freshness.get("modified"):
        warnings.append("本地有 %d 个未提交修改：%s"
                        % (len(freshness["modified"]), "、".join(freshness["modified"][:8])))
    if warnings:
        result["message"] += "\n注意：" + "；".join(warnings)
    return result


def require_history_service(base: str, key: str, require_v2: bool = False):
    """Old services may silently discard history and reclaim its images."""
    message = ("无法确认云端支持图层历史及历史图片保留，请先更新服务器并检查连接和凭据。"
               "尚未发布；本地及 SVN 已保存，图片上传凭据保留，可稍后重试。")
    try:
        supported = _document_request(base, key, "GET", "/api/sem/capabilities")
    except (RuntimeError, OSError, ValueError):
        raise LayerError(message) from None
    if (not isinstance(supported, dict) or supported.get("ok") is not True or
            type(supported.get("history_schema_version")) is not int or supported["history_schema_version"] != 1 or
            type(supported.get("history_limit")) is not int or supported["history_limit"] < 1000 or
            supported.get("image_retention") != "current_and_history"):
        raise LayerError(message)
    versions = supported.get("semantic_schema_versions", [])
    versions = {value for value in versions if type(value) is int} if isinstance(versions, list) else set()
    if require_v2 and (not {1, 2}.issubset(versions) or
                      supported.get("compound_geometries") is not True or supported.get("file_markdown") is not True):
        raise LayerError("云端尚未确认支持语义文件 v2（复合图形、孔洞和文件文档）；请先更新服务器。尚未发布，上传凭据保留。")


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="command", required=True)
    sync = sub.add_parser("sync")
    sync.add_argument("--layer", type=Path, required=True)
    sync.add_argument("--revision", type=int)
    sync.add_argument("--svn", default=os.environ.get("NEUROMAP_SVN", "svn"))
    sync.add_argument("--uploads-manifest", type=Path)
    upload = sub.add_parser("upload-image")
    upload.add_argument("--file", type=Path, required=True)
    prepare = sub.add_parser("prepare-document")
    prepare.add_argument("--file", type=Path, required=True)
    release = sub.add_parser("release-uploads")
    release.add_argument("--manifest", type=Path, required=True)
    fetch = sub.add_parser("fetch-image")
    fetch.add_argument("--url", required=True)
    fetch.add_argument("--output", type=Path, required=True)
    fetch.add_argument("--max-dimension", type=int, default=1600)
    validate = sub.add_parser("validate")
    validate.add_argument("--layer", type=Path, required=True)
    convert = sub.add_parser("convert-sunshine")
    convert.add_argument("--input", type=Path, required=True, help="JSON with table and rows from existing sem import")
    convert.add_argument("--output", type=Path, required=True)
    convert.add_argument("--map-key", required=True)
    convert.add_argument("--space-no", required=True)
    convert.add_argument("--category", default="地图分区")
    cloud_import = sub.add_parser("import-cloud-regions")
    cloud_import.add_argument("--root", type=Path, required=True)
    cloud_import.add_argument("--map-key", required=True)
    cloud_import.add_argument("--space-no", required=True)
    cloud_import.add_argument("--svn", default=os.environ.get("NEUROMAP_SVN", "svn"))
    cloud_import.add_argument("--local-authoring", action="store_true",
                              help="Edit local drafts without checking SVN; external clients manage version control")
    local_import = sub.add_parser("import-local-regions",
                                  help="从本地 LegacyEditor 设计表（project_trunk/design）导入分区，不经云端")
    local_import.add_argument("--root", type=Path, required=True)
    local_import.add_argument("--map-key", required=True)
    local_import.add_argument("--space-no", required=True)
    local_import.add_argument("--design-root", type=Path, required=True,
                              help="LegacyEditor 设计表根目录（<project_trunk>/design 或其上一层）")
    local_import.add_argument("--save-as", default="",
                              help="非空时另存为带此后缀的新图层副本，原图层不动")
    local_import.add_argument("--check-only", action="store_true",
                              help="只解析与预检（SVN 新鲜度 + 内容指纹对比），不写任何文件")
    local_import.add_argument("--svn", default=os.environ.get("NEUROMAP_SVN", "svn"))
    local_import.add_argument("--local-authoring", action="store_true",
                              help="Edit local drafts without checking SVN; external clients manage version control")
    args = ap.parse_args(argv)
    try:
        if args.command == "validate":
            layer, docs = load_layer(args.layer)
            result = {"ok": True, "layer_uuid": layer["layer_uuid"], "features": len(layer["features"])}
        elif args.command == "convert-sunshine":
            raw = json.loads(args.input.read_text(encoding="utf-8-sig"))
            layer, docs = convert_rows(raw["table"], raw["rows"], args.map_key, args.space_no, args.category)
            _write_new_layer(args.output, layer, docs)
            result = {"ok": True, "layer_uuid": layer["layer_uuid"], "features": len(docs)}
        elif args.command == "prepare-document":
            result = prepare_document(args.file)
        elif args.command == "import-local-regions":
            # 本机通路：不 resolve 云端端点，全程离线（svn 新鲜度检查除外）。
            result = import_local_regions(args.root, args.map_key, args.space_no, args.design_root,
                                          save_as=args.save_as, svn=args.svn,
                                          local_authoring=args.local_authoring, check_only=args.check_only)
        else:
            base, key = resolve_document_endpoint()
            if args.command == "sync":
                snapshot = committed_snapshot(args.layer, args.revision, args.svn)
                snapshot["pending_uploads"] = read_upload_manifest(args.uploads_manifest, base)
                if snapshot["pending_uploads"]:
                    require_committed_uploads(args.layer, snapshot, args.svn)
                v2 = snapshot["layer"]["schema_version"] == 2 or any(
                    entry["layer"]["schema_version"] == 2 for entry in snapshot.get("history", {}).get("entries", []))
                if "history" in snapshot or "history_path" in snapshot["layer"] or v2:
                    require_history_service(base, key, require_v2=True) if v2 else require_history_service(base, key)
                result = _document_request(base, key, "POST", "/api/sem/layers/publish", snapshot, timeout=300)
            elif args.command == "upload-image":
                result = upload_image(args.file, base, key)
            elif args.command == "release-uploads":
                result = release_uploads(read_upload_manifest(args.manifest, base), base, key)
            elif args.command == "import-cloud-regions":
                result = import_cloud_regions(args.root, args.map_key, args.space_no, base, key, args.svn,
                                              local_authoring=args.local_authoring)
            else:
                result = fetch_image(args.url, args.output, base, key, args.max_dimension)
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except (LayerError, OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as exc:
        # LayerError contains deliberately credential-free diagnostics.
        message = str(exc) if isinstance(exc, LayerError) else "Semantic operation failed; verify inputs and service availability"
        result = {"ok": False, "error": message}
        if isinstance(exc, PendingUploadError):
            result["pending_uploads"] = exc.pending_uploads
        print(json.dumps(result, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    sys.exit(main())
