"""Lossless Markdown image destination discovery for document import.

Only destination spans are changed. Fenced/inline code remains literal; ordinary
text, whitespace, titles, headings, lists and reference labels stay untouched.
"""
from __future__ import annotations

import re
from urllib.parse import unquote, urlsplit
from pathlib import Path
import os

from vector_atlas.semantic_layers import LayerError


def _code_mask(text):
    mask = bytearray(len(text))
    fence = None
    offset = 0
    for line in text.splitlines(keepends=True):
        # Container prefixes are part of Markdown, not the example's content.
        # Also mask indented source: attempting to upload an example path is
        # more disruptive than leaving a literal example unchanged.
        match = re.match(r"[ \t]*(?:>[ \t]*)*(?:(?:[-+*]|\d+[.)])[ \t]+)?(`{3,}|~{3,})", line)
        if fence:
            mask[offset:offset + len(line)] = b"\1" * len(line)
            if match and match[1][0] == fence[0] and len(match[1]) >= fence[1] and not line[match.end():].strip():
                fence = None
        elif match:
            fence = (match[1][0], len(match[1]))
            mask[offset:offset + len(line)] = b"\1" * len(line)
        elif re.match(r"(?: {4}|\t)", line):
            mask[offset:offset + len(line)] = b"\1" * len(line)
        offset += len(line)
    runs = [match for match in re.finditer(r"`+", text) if not mask[match.start()]]
    following, nearest = {}, {}
    for i in range(len(runs) - 1, -1, -1):
        width = len(runs[i][0])
        if width in nearest:
            following[i] = nearest[width]
        nearest[width] = i
    consumed = -1
    for i, match in enumerate(runs):
        if i <= consumed or i not in following:
            continue
        consumed = following[i]
        end = runs[consumed].end()
        mask[match.start():end] = b"\1" * (end - match.start())
    return mask


def _balanced(text, begin, opening, closing):
    depth, i = 1, begin + 1
    quote = None
    angle = False
    while i < len(text):
        if text[i] == "\\":
            i += 2
            continue
        if opening == "(":
            if quote:
                if text[i] == quote:
                    quote = None
                i += 1
                continue
            if angle:
                if text[i] == ">":
                    angle = False
                i += 1
                continue
            if text[i] == "<" and depth == 1 and not text[begin + 1:i].strip():
                angle = True
                i += 1
                continue
            if text[i] in ("'", '"') and i > begin + 1 and text[i - 1].isspace():
                quote = text[i]
                i += 1
                continue
        if text[i] == opening:
            depth += 1
        elif text[i] == closing:
            depth -= 1
            if not depth:
                return i
        i += 1
    return -1


def _destination(text, start, end):
    while start < end and text[start].isspace():
        start += 1
    while end > start and text[end - 1].isspace():
        end -= 1
    if start == end:
        return None
    if text[start] == "<":
        match = re.search(r"(?<!\\)>", text[start + 1:end])
        return (start + 1, start + 1 + match.start()) if match else None
    # Spaces in local paths are accepted. A quoted Markdown title is kept as
    # source text and excluded from the file path.
    title = re.search(r'''\s+(?:"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*')\s*$''', text[start:end])
    if title:
        end = start + title.start()
    return (start, end)


def destinations(text: str) -> list[tuple[int, int]]:
    mask = _code_mask(text)
    definitions = {}
    for match in re.finditer(r"(?m)^ {0,3}\[([^\]\n]+)\]:[ \t]*(.*)$", text):
        if mask[match.start()]:
            continue
        span = _destination(text, match.start(2), match.end(2))
        if span:
            definitions[" ".join(match[1].split()).casefold()] = span
    spans = set()
    i = 0
    while i < len(text) - 1:
        if text[i:i + 2] != "![" or mask[i] or (i and text[i - 1] == "\\"):
            i += 1
            continue
        alt_end = _balanced(text, i + 1, "[", "]")
        if alt_end < 0:
            i += 2
            continue
        next_char = alt_end + 1
        if text[next_char:next_char + 1] == "(":
            end = _balanced(text, next_char, "(", ")")
            if end >= 0:
                span = _destination(text, next_char + 1, end)
                if span:
                    spans.add(span)
                i = end + 1
                continue
        label = text[i + 2:alt_end]
        if text[next_char:next_char + 1] == "[":
            end = _balanced(text, next_char, "[", "]")
            if end >= 0:
                label = text[next_char + 1:end] or label
        span = definitions.get(" ".join(label.split()).casefold())
        if span:
            spans.add(span)
        i = alt_end + 1
    for match in re.finditer(r'''<img\b[^>]*?\bsrc\s*=\s*(["'])(.*?)\1[^>]*>''', text, re.IGNORECASE | re.DOTALL):
        if not mask[match.start()]:
            spans.add((match.start(2), match.end(2)))
    return sorted(spans)


def local_path(destination: str, parent: Path) -> Path:
    value = re.sub(r"\\([\\`*{}\[\]()#+.!<> _-])", r"\1", destination)
    if re.match(r"^[A-Za-z]:[\\/]", value):
        path = Path(unquote(value))
    else:
        parsed = urlsplit(value)
        if parsed.scheme and parsed.scheme != "file":
            raise LayerError("Document images must be local files or existing images on the configured cloud service")
        if parsed.netloc:
            raise LayerError("Network file shares are not supported for document import")
        decoded = unquote(parsed.path)
        if os.name == "nt" and re.match(r"^/[A-Za-z]:/", decoded):
            decoded = decoded[1:]
        path = Path(decoded)
    if str(path).startswith(("\\\\", "//")):
        raise LayerError("Network file shares are not supported for document import")
    result = (parent / path).resolve(strict=True) if not path.is_absolute() else path.resolve(strict=True)
    if not result.is_file():
        raise LayerError("Document image is not a regular image file")
    return result
