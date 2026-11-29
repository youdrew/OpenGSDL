"""Optional Shots source diagnostics; no product configuration discovery."""
from opengsdl import providers
ShotsServiceError = providers.ProviderError
def configured(): return providers.available('shots')
def base_url():
    providers.require('shots')
    return providers.endpoint('shots') or 'provider://shots'
def api_key(): return providers.api_key('shots')
def health(timeout=5): return providers.request('shots','GET','/api/health',timeout=timeout)
