"""GSDL v0.1 parser: text -> structured triples (spec sections 3-5).

Grammar (line oriented):
    @key[:] value                          header, before the first region
    region(<k=v, ...>) {                   region open
    }                                      region close
    <subj> <pred> <object> [k=v ...].      triple (may carry @ yaw=... suffix)
    <subj> callable [                      callable block until matching ]
    # ...                                  comment (also allowed trailing)

Precision symbols: `~x` estimated, `#x` classified, `{...}#` classified
composite; bare values resolve to the predicate's inherent rank (vocab.py).
Unknown predicates parse fine and resolve to classified enrichment (4.4).

Comment disambiguation: `#` only starts a comment when preceded by
whitespace/line-start AND followed by whitespace or end of line, so `#N`
(classified label) and `{...}#.` (composite mark) survive.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set, Tuple

from .precision import Rank
from .vocab import PREDICATES, lookup

_NUM_RE = re.compile(
    r"^([-+]?\d+(?:\.\d+)?)(°|m²|m|/m²|%)?(?:\(±(\d+(?:\.\d+)?)\))?$"
)
_CALL_RE = re.compile(r"^([a-zA-Z_][\w.]*)\((.*)\)$")
_COMMENT_RE = re.compile(r"(?:(?<=\s)|^)#(?=\s|$)")


@dataclass
class Triple:
    subject: str
    predicate: str
    object_raw: str
    value: Any
    rank: str
    explicit_mark: Optional[str] = None       # "~" | "#" | None
    modifiers: Dict[str, Any] = field(default_factory=dict)
    comment: str = ""
    region: str = ""
    enrichment: bool = False
    line_no: int = 0


@dataclass
class CallableEntry:
    raw: str
    fn: str
    kwargs: Dict[str, str]


@dataclass
class GsdlRegion:
    id: str
    args: Dict[str, Any]
    bbox: Optional[List[Tuple[float, float]]]  # [(x0,x1),(y0,y1),(z0,z1)]
    triples: List[Triple] = field(default_factory=list)
    callables: List[CallableEntry] = field(default_factory=list)

    def find(self, subject: Optional[str] = None, predicate: Optional[str] = None) -> List[Triple]:
        out = self.triples
        if subject is not None:
            out = [t for t in out if t.subject == subject]
        if predicate is not None:
            out = [t for t in out if t.predicate == predicate]
        return out


@dataclass
class GsdlDoc:
    header: Dict[str, str]
    regions: List[GsdlRegion]
    enrichment_predicates: Set[str]
    errors: List[str]

    @property
    def version(self) -> str:
        return self.header.get("gsdl", self.header.get("gsql", ""))

    def region(self, rid: str) -> Optional[GsdlRegion]:
        for r in self.regions:
            if r.id == rid:
                return r
        return None


class GsdlParseError(ValueError):
    pass


# ------------------------------------------------------------- lexing bits

def _strip_comment(line: str) -> Tuple[str, str]:
    m = _COMMENT_RE.search(line)
    if not m:
        return line.rstrip(), ""
    return line[: m.start()].rstrip(), line[m.start() + 1:].strip()


def split_top(s: str, sep: str = ",") -> List[str]:
    """Split on `sep` at bracket/quote depth zero."""
    out: List[str] = []
    depth = 0
    quote = False
    cur = []
    for ch in s:
        if quote:
            cur.append(ch)
            if ch == '"':
                quote = False
            continue
        if ch == '"':
            quote = True
            cur.append(ch)
        elif ch in "([{":
            depth += 1
            cur.append(ch)
        elif ch in ")]}":
            depth -= 1
            cur.append(ch)
        elif ch == sep and depth == 0:
            out.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
    tail = "".join(cur).strip()
    if tail:
        out.append(tail)
    return out


def _split_ws_top(s: str) -> List[str]:
    """Whitespace split at depth zero (brackets/quotes bind)."""
    out: List[str] = []
    depth = 0
    quote = False
    cur = []
    for ch in s:
        if quote:
            cur.append(ch)
            if ch == '"':
                quote = False
            continue
        if ch == '"':
            quote = True
            cur.append(ch)
        elif ch in "([{":
            depth += 1
            cur.append(ch)
        elif ch in ")]}":
            depth -= 1
            cur.append(ch)
        elif ch.isspace() and depth == 0:
            if cur:
                out.append("".join(cur))
                cur = []
        else:
            cur.append(ch)
    if cur:
        out.append("".join(cur))
    return out


# ------------------------------------------------------------ value parsing

def parse_value(raw: str) -> Any:
    """Parse one GSDL object expression into python values."""
    s = raw.strip()
    if not s:
        return s

    # quoted string
    if s.startswith('"') and s.endswith('"') and len(s) >= 2:
        return s[1:-1]

    # dict {k:v, ...}
    if s.startswith("{") and s.endswith("}"):
        body = s[1:-1].strip()
        d: Dict[str, Any] = {}
        if body:
            for part in split_top(body):
                if ":" in part:
                    k, v = part.split(":", 1)
                    d[k.strip()] = parse_value(v.strip())
                else:
                    d[part.strip()] = True
        return d

    # bracketed: vector / dims / range list
    if s.startswith("["):
        m = re.match(r"^\[(.*)\](m|°)?$", s)
        if m:
            body, unit = m.group(1), m.group(2) or ""
            if "×" in body or (("x" in body) and re.search(r"\dx\d", body)):
                parts = re.split(r"×|(?<=\d)x(?=\d)", body)
                return {"dims": [parse_value(p.strip()) for p in parts], "unit": unit}
            items = split_top(body)
            if any(".." in it for it in items):
                ranges = []
                for it in items:
                    if ".." in it:
                        lo, hi = it.split("..", 1)
                        ranges.append((_number(lo), _number(hi)))
                    else:
                        ranges.append((_number(it), _number(it)))
                return {"ranges": ranges, "unit": unit}
            return {"vec": [parse_value(p.strip()) for p in items], "unit": unit}

    # kwargs-only parens: (dir=S, d=0.4m)
    if s.startswith("(") and s.endswith(")"):
        return {"kwargs": _parse_kwargs(s[1:-1])}

    # call form: quantile(p50=14°, p90=27°) / sector(S, r=[..])
    m = _CALL_RE.match(s)
    if m and not _NUM_RE.match(s):
        fn, body = m.group(1), m.group(2)
        kwargs = _parse_kwargs(body)
        return {"fn": fn, "kwargs": kwargs}

    # number with unit / uncertainty
    m = _NUM_RE.match(s)
    if m:
        val = float(m.group(1))
        out: Dict[str, Any] = {"num": val}
        if m.group(2):
            out["unit"] = m.group(2)
        if m.group(3):
            out["pm"] = float(m.group(3))
        if len(out) == 1:
            return val
        return out

    return s  # bare identifier / label


def _number(s: str) -> float:
    m = _NUM_RE.match(s.strip())
    if not m:
        raise GsdlParseError(f"expected number, got {s!r}")
    return float(m.group(1))


def _parse_kwargs(body: str) -> Dict[str, Any]:
    kwargs: Dict[str, Any] = {}
    if not body.strip():
        return kwargs
    pos = 0
    for part in split_top(body):
        if "=" in part:
            k, v = part.split("=", 1)
            kwargs[k.strip()] = parse_value(v.strip())
        else:
            kwargs[f"arg{pos}"] = parse_value(part.strip())
            pos += 1
    return kwargs


# ----------------------------------------------------------------- parsing

def parse(text: str) -> GsdlDoc:
    header: Dict[str, str] = {}
    regions: List[GsdlRegion] = []
    enrichment: Set[str] = set()
    errors: List[str] = []

    current: Optional[GsdlRegion] = None
    callable_subject: Optional[str] = None

    for line_no, raw_line in enumerate(text.splitlines(), start=1):
        code, comment = _strip_comment(raw_line)
        code = code.strip()
        if not code:
            continue

        # ---- callable block body ----
        if callable_subject is not None and current is not None:
            if code == "]":
                callable_subject = None
                continue
            entry_raw = code.rstrip(".")
            m = _CALL_RE.match(entry_raw)
            if m:
                current.callables.append(CallableEntry(
                    raw=entry_raw, fn=m.group(1),
                    kwargs={k: _kw_str(v) for k, v in _parse_kwargs(m.group(2)).items()},
                ))
            else:
                errors.append(f"line {line_no}: bad callable entry: {code!r}")
            continue

        # ---- header ----
        if code.startswith("@") and current is None:
            body = code[1:]
            if ":" in body:
                k, v = body.split(":", 1)
                header[k.strip()] = v.strip()
            else:
                parts = body.split(None, 1)
                header[parts[0]] = parts[1] if len(parts) > 1 else ""
            continue

        # ---- region open/close ----
        m = re.match(r"^region\((.*)\)\s*\{$", code)
        if m:
            args: Dict[str, Any] = {}
            for part in split_top(m.group(1)):
                if "=" in part:
                    k, v = part.split("=", 1)
                    args[k.strip()] = parse_value(v.strip())
            bbox = None
            bv = args.get("bbox")
            if isinstance(bv, dict) and "ranges" in bv:
                bbox = bv["ranges"]
            current = GsdlRegion(id=str(args.get("id", f"R{len(regions) + 1}")),
                                 args=args, bbox=bbox)
            regions.append(current)
            continue
        if code == "}":
            current = None
            continue

        # ---- callable open ----
        m = re.match(r"^(\S+)\s+callable\s+\[$", code)
        if m and current is not None:
            callable_subject = m.group(1)
            continue

        # ---- triple ----
        if current is None:
            errors.append(f"line {line_no}: statement outside region: {code!r}")
            continue
        if not code.endswith("."):
            errors.append(f"line {line_no}: triple missing terminal '.': {code!r}")
            continue

        tokens = _split_ws_top(code[:-1].strip())
        if len(tokens) < 3:
            errors.append(f"line {line_no}: not a <s> <p> <o> triple: {code!r}")
            continue
        subject, predicate = tokens[0], tokens[1]
        rest_tokens = tokens[2:]

        # trailing bare modifiers: via=door1 (kwargs-object stays the object)
        modifiers: Dict[str, Any] = {}
        obj_tokens: List[str] = []
        for tok in rest_tokens:
            if obj_tokens and "=" in tok and re.match(r"^\w+=", tok) and not tok.startswith("("):
                k, v = tok.split("=", 1)
                modifiers[k] = parse_value(v)
            else:
                obj_tokens.append(tok)

        # `@ yaw=0°` suffix -> modifiers
        obj_str = " ".join(obj_tokens)
        if " @ " in obj_str:
            obj_str, mod_str = obj_str.split(" @ ", 1)
            for part in split_top(mod_str, sep=","):
                if "=" in part:
                    k, v = part.split("=", 1)
                    modifiers[k.strip()] = parse_value(v.strip())
        obj_str = obj_str.strip()

        # precision symbols
        explicit: Optional[str] = None
        if obj_str.endswith("#") and obj_str.startswith("{"):
            explicit = "#"
            obj_str = obj_str[:-1]
        elif obj_str.startswith("~"):
            explicit = "~"
            obj_str = obj_str[1:]
        elif obj_str.startswith("#") and len(obj_str) > 1:
            explicit = "#"
            obj_str = obj_str[1:]

        p = lookup(predicate)
        is_enrich = p.tier == "enrichment"
        if is_enrich:
            enrichment.add(predicate)
        rank = {"~": Rank.ESTIMATED, "#": Rank.CLASSIFIED}.get(explicit, p.inherent)

        value = parse_value(obj_str)
        if isinstance(value, dict) and "kwargs" in value:
            modifiers.update(value["kwargs"])

        current.triples.append(Triple(
            subject=subject, predicate=predicate,
            object_raw=obj_str, value=value, rank=rank,
            explicit_mark=explicit, modifiers=modifiers,
            comment=comment, region=current.id,
            enrichment=is_enrich, line_no=line_no,
        ))

    return GsdlDoc(header=header, regions=regions,
                   enrichment_predicates=enrichment, errors=errors)


def _kw_str(v: Any) -> str:
    if isinstance(v, float):
        return f"{v:g}"
    if isinstance(v, dict) and "num" in v:
        return f"{v['num']:g}"
    return str(v)


__all__ = [
    "parse", "parse_value", "split_top",
    "GsdlDoc", "GsdlRegion", "Triple", "CallableEntry", "GsdlParseError",
    "PREDICATES",
]
