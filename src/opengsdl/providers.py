"""Explicit, opt-in providers. No product config files or implicit endpoints."""
from __future__ import annotations
import importlib
import json
import os
from typing import Protocol, Any
import urllib.request
import urllib.parse
import urllib.error

class ProviderError(RuntimeError):
    def __init__(self, message, http_status=None):
        super().__init__(message)
        self.http_status = http_status

class ProviderNotConfigured(ProviderError):
    pass

class Provider(Protocol):
    def request(self, method: str, path: str, *, params: dict | None = None,
                body: dict | None = None) -> dict[str, Any]: ...

class UnconfiguredProvider:
    def __init__(self, name): self.name = name
    def request(self, method, path, *, params=None, body=None):
        raise ProviderNotConfigured(f'provider_not_configured: {self.name}; configure OPENGSDL_PROVIDER_FACTORY or OPENGSDL_{self.name.upper()}_URL')

_providers = {}
_loaded_factory = None

def install(name: str, provider: Provider):
    _providers[name] = provider

def endpoint(name):
    url = os.environ.get(f'OPENGSDL_{name.upper()}_URL', '').rstrip('/')
    if not url and name in ('semantic', 'shots'):
        url = os.environ.get('NEUROMAP_NB_URL' if name == 'semantic' else 'NEUROMAP_SHOTS_URL', '').rstrip('/')
    if url:
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ProviderError('Provider URL must be an HTTP(S) base URL without embedded credentials, query or fragment')
    return url

def api_key(name):
    return os.environ.get(f'OPENGSDL_{name.upper()}_API_KEY', '')

def _load_factory():
    global _loaded_factory
    spec = os.environ.get('OPENGSDL_PROVIDER_FACTORY', '')
    if spec and spec != _loaded_factory:
        module, factory = spec.split(':', 1)
        registry = getattr(importlib.import_module(module), factory)()
        _providers.update(registry)
        _loaded_factory = spec

def available(name):
    _load_factory()
    if name in _providers:
        return not isinstance(_providers[name], UnconfiguredProvider)
    return bool(endpoint(name))

def require(name):
    if not available(name):
        UnconfiguredProvider(name).request('GET', '/')

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None

def request(name, method, path, *, params=None, body=None, timeout=30):
    _load_factory()
    if name in _providers:
        result = _providers[name].request(method, path, params=params, body=body)
        if not isinstance(result, dict):
            raise ProviderError(f'{name} provider must return a JSON object')
        return result
    require(name)
    if not path.startswith('/') or path.startswith('//'):
        raise ProviderError('Provider path must be relative to its configured endpoint')
    url = endpoint(name) + path
    if params:
        values = {k: v for k, v in params.items() if v is not None}
        url += ('&' if '?' in url else '?') + urllib.parse.urlencode(values, doseq=True)
    headers = {'Accept': 'application/json', 'X-Client': 'OpenGSDL'}
    if api_key(name): headers['X-API-Key'] = api_key(name)
    if name == 'shots':
        uid = os.environ.get('OPENGSDL_SHOTS_UID', '')
        if uid: headers['X-Neuro-Uid'] = uid
    data = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode('utf-8')
        headers['Content-Type'] = 'application/json'
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.build_opener(_NoRedirect()).open(req, timeout=timeout) as response:
            result = json.load(response)
        if not isinstance(result, dict): raise ValueError('expected JSON object')
        return result
    except urllib.error.HTTPError as exc:
        # Keep status distinctions (notably unlabelled assets vs unavailable
        # backends), without exposing the response body or request credentials.
        status = exc.code
        exc.close()
        raise ProviderError(f'{name} provider HTTP {status}', http_status=status) from None
    except (OSError, ValueError, urllib.error.URLError) as exc:
        # Do not echo headers, keys, request bodies or backend error pages.
        raise ProviderError(f'{name} provider request failed ({type(exc).__name__})') from None
