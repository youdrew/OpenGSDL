"""Real MCP -> UE viewport -> HitProxy -> PNG/query integration check.

Run against the dedicated project created with examples/unreal-smoke/build_scene.py.
This requires a running editor with a real RHI; NullRHI is not sufficient.
"""
import argparse
import asyncio
import base64
from collections import Counter
import json
import os
from pathlib import Path
import sys

from PIL import Image, ImageChops, ImageStat
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp_server.bridge import FileBridge


async def check(project, output):
    output.mkdir(parents=True, exist_ok=True)
    ready = json.loads((project/'scene-ready.json').read_text(encoding='utf-8'))
    actor_ids = {row['label']: row['actor'] for row in ready['actors']}
    bridge = FileBridge(project, timeout=60)
    pinned = bridge.request({'op':'viewport_size', 'width':1024, 'height':768}, 'gpu-setup')
    assert pinned['status'] == 'ok', pinned
    env = {k:v for k,v in os.environ.items() if not k.startswith(('NEUROMAP_', 'OPENGSDL_', 'SIDECAR_')) and k != 'PYTHONPATH'}
    params = StdioServerParameters(command=sys.executable, args=['-m','opengsdl','--project',str(project)], env=env, cwd=str(output))
    report = {'actors': actor_ids, 'calls': [], 'captures': []}

    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()

            async def call(name, args, label):
                result = await session.call_tool(name, args)
                text = '\n'.join(getattr(block,'text','') for block in result.content)
                (output/(label+'.txt')).write_text(text, encoding='utf-8')
                images = []
                for block in result.content:
                    if block.type == 'image':
                        path = output/(label+'-returned-'+str(len(images))+'.jpg')
                        path.write_bytes(base64.b64decode(block.data))
                        images.append(str(path))
                report['calls'].append({'tool':name, 'arguments':args, 'label':label, 'images':images})
                assert not result.isError and 'ERROR:' not in text, text
                return text, images

            async def capture(label, **options):
                text, images = await call('capture_view', {'width':1024, 'with_image':True, 'max_dim':1024,
                    'canonical':True, 'view_mode':'unlit', **options}, label)
                raw = json.loads((project/'Saved/NeuroMap/nm_response.json').read_text(encoding='utf-8'))
                (output/(label+'-wire.json')).write_text(json.dumps(raw,ensure_ascii=False,indent=2), encoding='utf-8')
                assert raw.get('source') == 'viewport', raw
                assert images, 'MCP did not return an image'
                mask = raw.get('hitmask') or {}
                assert mask.get('image') and mask.get('actors'), mask
                with Image.open(raw['image_path']) as shot, Image.open(mask['image']) as encoded:
                    assert shot.format == encoded.format == 'PNG', (shot.format,encoded.format)
                    assert shot.size == encoded.size == (1024,768), (shot.size,encoded.size)
                    assert max(ImageStat.Stat(shot.convert('RGB')).stddev) > 5, 'Blank screenshot'
                    rgb = encoded.convert('RGB')
                    counts = Counter(rgb.getdata())
                    rows = {row['actor']:row for row in mask['actors']}
                    for row in rows.values():
                        color = row['color']
                        if isinstance(color,str): color = tuple(bytes.fromhex(color.lstrip('#')))
                        else: color = tuple(color[:3])
                        assert counts[color] == row['px'], (row,counts[color])
                    assert mask['px_total'] == 1024*768
                    report['captures'].append({'label':label, 'image':raw['image_path'], 'mask':mask['image'],
                        'size':shot.size, 'pixels_by_actor':{k:v['px'] for k,v in rows.items()}, 'returned_images':images})
                    return raw, rows, rgb.copy()

            await call('fly_to', {'coord':[-8,0,2.5], 'look_at':[0,0,1.5]}, 'front-camera')
            await call('describe_region', {'anchor':[0,0,1], 'radius':30}, 'scene')
            raw, rows, mask_image = await capture('front', annotate='off')
            for label in ('CubeOccluder','SphereVisible','CylinderVisible','GroundFloor'):
                assert actor_ids[label] in rows, (label,rows)
            assert actor_ids['ConeOccluded'] not in rows, 'Occluded cone unexpectedly has visible pixels'

            sphere = rows[actor_ids['SphereVisible']]
            color = sphere['color']
            color = tuple(bytes.fromhex(color.lstrip('#'))) if isinstance(color,str) else tuple(color[:3])
            # Pick an actual interior mask pixel, not a projected AABB centre.
            pixels = list(mask_image.getdata())
            index = next(i for i,pixel in enumerate(pixels) if pixel == color)
            x,y = index%mask_image.width, index//mask_image.width
            before = (project/'Saved/NeuroMap/nm_response.json').read_bytes()
            picked,_ = await call('query_view', {'view':'V1','x':x,'y':y}, 'pick-sphere')
            assert 'Sphere' in picked, picked
            assert (project/'Saved/NeuroMap/nm_response.json').read_bytes() == before, 'Mask query unexpectedly used a live raycast'
            boxed,_ = await call('query_view', {'view':'V1','box':[0,0,1024,768]}, 'whole-mask')
            assert '786432 pixels' in boxed and 'hit-proxy mask' in boxed, boxed
            _, preview_images = await call('query_view', {'view':'V1','with_image':True}, 'mask-preview')
            assert preview_images, 'Full-frame mask preview was not returned over MCP'

            layout,_,_ = await capture('layout', annotate='layout')
            assert Path(layout['image_path']).with_name(Path(layout['image_path']).stem+'_layout.png').is_file()
            focused,_,_ = await capture('focus', annotate='focus', targets=['SphereVisible'])
            assert focused.get('selected'), 'Selection/focus path did not select the sphere'
            assert Path(focused['image_path']).with_name(Path(focused['image_path']).stem+'_annotated.png').is_file()
            lit,_,_ = await capture('lit', annotate='off', view_mode='lit')
            wire,_,_ = await capture('wireframe', annotate='off', view_mode='wireframe')
            restored,_,_ = await capture('lit-restored', annotate='off', view_mode='lit')
            with Image.open(raw['image_path']) as unlit_image, Image.open(lit['image_path']) as lit_image, Image.open(wire['image_path']) as wire_image:
                delta = ImageStat.Stat(ImageChops.difference(unlit_image.convert('RGB'),lit_image.convert('RGB'))).mean
                assert max(delta) > 5, ('Unlit mode still looks like Lit',delta)
                wire_delta = ImageStat.Stat(ImageChops.difference(wire_image.convert('RGB'),lit_image.convert('RGB'))).mean
                assert max(wire_delta) > 5, ('Wireframe mode still looks like Lit',wire_delta)
                report['render_mode_mean_channel_differences'] = {'unlit_vs_lit':delta, 'wire_vs_lit':wire_delta}
            with Image.open(lit['image_path']) as before, Image.open(restored['image_path']) as after:
                restored_delta = ImageStat.Stat(ImageChops.difference(before.convert('RGB'),after.convert('RGB'))).mean
                assert max(restored_delta) < 5, ('Viewport mode was not restored',restored_delta)
                report['render_mode_mean_channel_differences']['lit_restoration'] = restored_delta

            await call('fly_to', {'coord':[3,-8,2.5], 'look_at':[3,0,1.2]}, 'side-camera')
            _, side_rows, _ = await capture('side', annotate='off')
            assert actor_ids['ConeOccluded'] in side_rows, 'Cone did not become visible from the side'
            report['passed'] = True
            (output/'report.json').write_text(json.dumps(report,ensure_ascii=False,indent=2), encoding='utf-8')
            print(json.dumps(report,ensure_ascii=False,indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('project', type=Path)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    assert (args.project/'OpenGSDLRenderTest.uproject').is_file(), 'Dedicated smoke-test project required'
    asyncio.run(check(args.project.resolve(), args.output.resolve()))


if __name__ == '__main__': main()
