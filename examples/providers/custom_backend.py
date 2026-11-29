"""Install this module in your environment, then configure:

OPENGSDL_PROVIDER_FACTORY=custom_backend:create

Implement request() against your database, SDK or HTTP client. Leave unsupported
capabilities as explicit errors. See docs/ADAPTERS.md for the payload contracts.
"""
from opengsdl.providers import ProviderError, UnconfiguredProvider


class YourSemanticBackend:
    def request(self, method, path, *, params=None, body=None):
        # Implement /api/search/unified and /api/asset/description first.
        # Then add only the embedding towers you actually support.
        raise ProviderError('capability_not_supported: implement your semantic backend')


def create():
    return {
        'semantic': YourSemanticBackend(),
        'shots': UnconfiguredProvider('shots'),
        'documents': UnconfiguredProvider('documents'),
        'gme': UnconfiguredProvider('gme'),
        'roster': UnconfiguredProvider('roster'),
    }
