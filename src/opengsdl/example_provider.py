"""Executable authored-metadata provider for the existing semantic API."""
import json
import os
from pathlib import Path
from .providers import ProviderError

class MetadataProvider:
    def __init__(self, path):
        data = json.loads(Path(path).read_text(encoding='utf-8'))
        if data.get('format') != 'opengsdl-semantic-example-v1':
            raise ValueError('Expected opengsdl-semantic-example-v1 metadata')
        self.assets = {row['asset_path']: row for row in data['assets']}
        if len(self.assets) != len(data['assets']):
            raise ValueError('Duplicate asset identity')

    def request(self, method, path, *, params=None, body=None):
        params = params or {}
        if method != 'GET':
            raise ProviderError('capability_not_supported: metadata provider has no embedding or write capability')
        if path == '/api/health':
            return {'ok':True,'capabilities':['metadata'],'provider':'authored-metadata'}
        if path == '/api/asset/description':
            return {'description':self.assets.get(params.get('path'),{}).get('description')}
        if path == '/api/search/unified':
            q = str(params.get('q','')).strip().casefold()
            if not q: raise ProviderError('query is empty')
            categories = params.get('category') or []
            prefixes = params.get('path_prefix') or []
            if params.get('asset_class'):
                raise ProviderError('capability_not_supported: example metadata has no asset_class field')
            hits = []
            for asset, row in sorted(self.assets.items()):
                if categories and row.get('category') not in categories: continue
                if prefixes and not any(asset.startswith(prefix) for prefix in prefixes): continue
                values = [asset,row.get('label',''),row.get('category',''),row.get('description',''),*row.get('tags',[])]
                if any(q in str(v).casefold() for v in values):
                    hits.append({'asset_path':asset,'asset_name':asset.rsplit('/',1)[-1],
                                 'rank':len(hits)+1,'category':row.get('category',''),
                                 'description':row.get('description',''),'sources':['authored_metadata']})
            return {'results':hits[:int(params.get('top_k',10))],
                    'capabilities_used':['authored_metadata'],'capabilities_failed':[],
                    'warnings':['Literal authored-metadata search; no vector model; library matches do not prove scene presence.']}
        raise ProviderError('capability_not_supported: ' + path)

def create():
    path = os.environ.get('OPENGSDL_METADATA_FILE')
    if not path: raise ProviderError('Set OPENGSDL_METADATA_FILE to your authored asset labels')
    return {'semantic':MetadataProvider(path)}
