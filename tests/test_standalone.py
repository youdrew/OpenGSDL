"""Exercise the installed distribution over real MCP stdio in a clean cwd."""
import asyncio
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

ROOT = Path(__file__).resolve().parents[1]

class StandaloneTests(unittest.IsolatedAsyncioTestCase):
    async def test_installed_mcp_without_project_or_product_plugins(self):
        env = {k:v for k,v in os.environ.items() if not k.startswith(('NEUROMAP_','OPENGSDL_','SIDECAR_')) and k != 'PYTHONPATH'}
        fixture = ROOT/'conformance/fixtures/office.exchange.json'
        raw = json.loads(fixture.read_text(encoding='utf-8'))['response']
        catalog = json.loads((ROOT/'schemas/mcp-tools.json').read_text(encoding='utf-8'))
        with tempfile.TemporaryDirectory(prefix='opengsdl-isolated-') as directory:
            params = StdioServerParameters(command=sys.executable,
                args=['-m','opengsdl','--data-dir',directory,'--snapshot',str(fixture)],
                env=env,cwd=directory)
            async with stdio_client(params) as (read,write):
                async with ClientSession(read,write) as session:
                    await session.initialize()
                    actual = {t.name:t.model_dump(mode='json',exclude_none=True) for t in (await session.list_tools()).tools}
                    self.assertEqual(set(actual),{t['name'] for t in catalog['tools']})
                    for expected in catalog['tools']:
                        for field in ('inputSchema','outputSchema'):
                            self.assertEqual(actual[expected['name']].get(field),expected.get(field),(expected['name'],field))
                    async def call(name,args):
                        result = await session.call_tool(name,args)
                        return result, '\n'.join(getattr(c,'text','') for c in result.content)
                    result,text = await call('describe_region',{'region_id':raw['region_id']})
                    self.assertFalse(result.isError,text)
                    self.assertIn('@gsdl',text)
                    result,text = await call('query',{'script':'len(regions)'})
                    self.assertFalse(result.isError,text)
                    self.assertIn('1',text)
                    result,text = await call('persist_regions',{})
                    self.assertIn('persisted 1',text)
                    result,text = await call('load_regions',{})
                    self.assertIn('loaded 1',text)
                    result,text = await call('capture_view',{})
                    self.assertIn('adapter_not_configured',text)
                    result,text = await call('aerial_capture',{'block_names':['Heightmap_x01_y7'],'out_dir':directory})
                    self.assertIn('adapter_not_configured',text)
                    result,text = await call('semantic_search',{'query':'宝箱','scope':'library'})
                    self.assertIn('provider_not_configured',text)
                    result,text = await call('shot_pile_clear',{'pile_id':'nonexistent','world':'demo'})
                    self.assertIn('provider_not_configured',text)
                    self.assertNotIn('deleted:',text)

    async def test_replaceable_semantic_provider_is_used_by_real_tool(self):
        env = {k:v for k,v in os.environ.items() if not k.startswith(('NEUROMAP_','OPENGSDL_','SIDECAR_')) and k != 'PYTHONPATH'}
        env.update(OPENGSDL_PROVIDER_FACTORY='opengsdl.example_provider:create',
                   OPENGSDL_METADATA_FILE=str(ROOT/'examples/semantic-provider/assets.json'))
        with tempfile.TemporaryDirectory(prefix='opengsdl-provider-') as directory:
            params = StdioServerParameters(command=sys.executable,args=['-m','opengsdl','--data-dir',directory],env=env,cwd=directory)
            async with stdio_client(params) as (read,write):
                async with ClientSession(read,write) as session:
                    await session.initialize()
                    result = await session.call_tool('semantic_search',{'query':'宝箱','scope':'library'})
                    text = '\n'.join(getattr(c,'text','') for c in result.content)
                    self.assertFalse(result.isError,text)
                    self.assertIn('SM_Chest',text)
                    self.assertNotIn('ERROR:',text)
                    result = await session.call_tool('semantic_search',{'query':'宝箱','scope':'world'})
                    text = '\n'.join(getattr(c,'text','') for c in result.content)
                    self.assertIn('capability_not_supported',text)

if __name__ == '__main__': unittest.main()
