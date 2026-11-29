"""Open adapter for the existing NeuroBrowser-compatible semantic API.

Legacy base/api_key parameters remain for source compatibility. Routing and
authentication are now owned by opengsdl.providers, configured explicitly.
"""
from typing import Any, Dict, List, Optional, Tuple
from opengsdl import providers
NBError = providers.ProviderError
HEALTH_TIMEOUT_S = 5.0
SEARCH_TIMEOUT_S = 30.0
EMBED_TIMEOUT_S = 30.0
EMBED_IMAGE_TIMEOUT_S = 60.0
DESC_TIMEOUT_S = 10.0

def base_url():
    providers.require('semantic')
    return providers.endpoint('semantic') or 'provider://semantic'
def default_api_key(): return providers.api_key('semantic')
def resolve_endpoint(bridge=None, sid='', **kwargs): return base_url(), default_api_key()
def _fetch(path, params=None, timeout=30, base=None, api_key=None):
    return providers.request('semantic','GET',path,params=params,timeout=timeout)
def _post(path, body, timeout=30, base=None, api_key=None):
    return providers.request('semantic','POST',path,body=body,timeout=timeout)

def health(timeout: float = HEALTH_TIMEOUT_S,
           base: Optional[str] = None,
           api_key: Optional[str] = None) -> Dict[str, Any]:
    """GET /api/health - status + per-capability enabled/loaded report.

    Health and search use the same explicitly configured provider."""
    return _fetch("/api/health", timeout=timeout, base=base, api_key=api_key)


def search_desc(q: str, top_k: int,
                categories: Optional[List[str]] = None,
                asset_classes: Optional[List[str]] = None,
                timeout: float = SEARCH_TIMEOUT_S,
                base: Optional[str] = None,
                api_key: Optional[str] = None) -> List[Dict[str, Any]]:
    """GET /api/search/desc - BGE-M3 description-embedding cosine over the
    WHOLE NB library, best first. Rows carry asset_path / asset_name /
    category / subcategory / score / rank - but NO description text (that
    lives behind /api/asset/description, fetch per asset).

    ``base``/``api_key`` = the endpoint NeuroBrowser resolved (see
    resolve_endpoint); omit for the env/local default. 503 = the NB server was
    started without the 'desc' feature; the NBError carries its detail string.
    """
    data = _fetch("/api/search/desc",
                  {"q": q, "top_k": int(top_k), "category": categories,
                   "asset_class": asset_classes},
                  timeout=timeout, base=base, api_key=api_key)
    return list(data.get("results") or [])


def search_visual(q: str, top_k: int,
                   categories: Optional[List[str]] = None,
                   asset_classes: Optional[List[str]] = None,
                   path_prefixes: Optional[List[str]] = None,
                   timeout: float = SEARCH_TIMEOUT_S,
                   base: Optional[str] = None,
                   api_key: Optional[str] = None) -> List[Dict[str, Any]]:
    """GET /api/search/visual - FG-CLIP2 visual-embedding cosine over the
    NB library. Same row shape as search_desc (asset_path / asset_name /
    category / subcategory / score / rank)."""
    params: Dict[str, Any] = {"q": q, "top_k": int(top_k),
                               "category": categories,
                               "asset_class": asset_classes,
                               "path_prefix": path_prefixes}
    data = _fetch("/api/search/visual", params, timeout=timeout,
                  base=base, api_key=api_key)
    return list(data.get("results") or [])


def search_unified(q: str, top_k: int,
                    visual_weight: float = 1.0,
                    desc_weight: float = 0.0,
                    sql_weight: float = 0.0,
                    categories: Optional[List[str]] = None,
                    asset_classes: Optional[List[str]] = None,
                    path_prefixes: Optional[List[str]] = None,
                    timeout: float = SEARCH_TIMEOUT_S,
                    base: Optional[str] = None,
                    api_key: Optional[str] = None) -> Dict[str, Any]:
    """GET /api/search/unified - RRF-fused search across enabled capabilities.
    Returns the full response dict (results / capabilities_used /
    capabilities_failed / timing_ms). Weights control which capabilities run
    (0.0 = skip)."""
    params: Dict[str, Any] = {
        "q": q, "top_k": int(top_k),
        "visual_weight": visual_weight,
        "desc_weight": desc_weight,
        "sql_weight": sql_weight,
        "category": categories,
        "asset_class": asset_classes,
        "path_prefix": path_prefixes,
    }
    return _fetch("/api/search/unified", params, timeout=timeout,
                  base=base, api_key=api_key)


def embed_text(q: str,
               timeout: float = SEARCH_TIMEOUT_S,
               base: Optional[str] = None,
               api_key: Optional[str] = None) -> Dict[str, Any]:
    """GET /api/embed/text - FG-CLIP2 text-tower vector for a query string.
    Returns {vector, dim, model, index_prefix}. Same space as the image tower,
    so the vector can be cosined directly against Atlas cells."""
    return _fetch("/api/embed/text", {"q": q}, timeout=timeout,
                  base=base, api_key=api_key)


def embed_text_bgem3(q: str,
                     timeout: float = SEARCH_TIMEOUT_S,
                     base: Optional[str] = None,
                     api_key: Optional[str] = None) -> Dict[str, Any]:
    """GET /api/embed/text_bgem3 - BGE-M3 text-tower vector for a query string.
    Returns {vector, dim, model, index_prefix}, L2-normalised.

    This is the tower that encoded shots.roster_vec, and it is NOT interchangeable
    with embed_text() above: FG-CLIP2 and BGE-M3 are different spaces that happen
    to share the SAME width (1024), so mixing them raises no error and yields
    plausible-looking, meaningless cosines. Always gate on the returned
    model@index_prefix stamp, never on dim."""
    return _fetch("/api/embed/text_bgem3", {"q": q}, timeout=timeout,
                  base=base, api_key=api_key)


def embed_image_file(image_path: str,
                     timeout: float = SEARCH_TIMEOUT_S,
                     base: Optional[str] = None,
                     api_key: Optional[str] = None) -> Dict[str, Any]:
    """POST /api/embed/image - FG-CLIP2 image-tower vector for a PNG/JPG on
    disk (sent base64). The viewport_gist whole-image channel."""
    import base64
    with open(image_path, "rb") as f:
        b64 = base64.b64encode(f.read()).decode("ascii")
    return _post("/api/embed/image", {"image": b64}, timeout=timeout,
                 base=base, api_key=api_key)


def embed_aggregate(items: List[Dict[str, Any]],
                    timeout: float = SEARCH_TIMEOUT_S,
                    base: Optional[str] = None,
                    api_key: Optional[str] = None) -> Dict[str, Any]:
    """POST /api/embed/aggregate - weighted mean of NB's per-asset FG-CLIP2
    vectors. items = [{"name"|"path": ..., "weight": ...}]. Returns
    {vector?, resolved, missing, total_weight, dim, model, index_prefix} -
    `missing` names what the library could not resolve (index-rebuild gap)."""
    return _post("/api/embed/aggregate", {"items": items}, timeout=timeout,
                 base=base, api_key=api_key)


def asset_description(path: str,
                      timeout: float = DESC_TIMEOUT_S,
                      base: Optional[str] = None,
                      api_key: Optional[str] = None) -> Optional[str]:
    """GET /api/asset/description - the gemini/user description text for one
    asset path, or None when NB has none (404). Other failures raise.
    ``base``/``api_key`` = the resolved endpoint (see resolve_endpoint)."""
    try:
        data = _fetch("/api/asset/description", {"path": path},
                      timeout=timeout, base=base, api_key=api_key)
    except NBError as e:
        if "HTTP 404" in str(e):
            return None
        raise
    return data.get("description")
