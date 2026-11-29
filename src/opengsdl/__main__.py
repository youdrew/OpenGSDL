import argparse
import json
import os
from pathlib import Path

def main():
    parser = argparse.ArgumentParser(description='OpenGSDL MCP server (stdio)')
    parser.add_argument('--project', type=Path, help='UE project root; optional for offline tools')
    parser.add_argument('--data-dir', type=Path, help='Local state and region cache')
    parser.add_argument('--snapshot', type=Path, help='Preload a probe JSON or request/response fixture')
    parser.add_argument('--list-tools', action='store_true')
    args = parser.parse_args()
    if args.project: os.environ['NEUROMAP_PROJECT_DIR'] = str(args.project.resolve())
    if args.data_dir: os.environ['OPENGSDL_DATA_DIR'] = str(args.data_dir.resolve())
    from mcp_server import server
    if args.snapshot:
        raw = json.loads(args.snapshot.read_text(encoding='utf-8'))
        raw = raw.get('response', raw)
        snap = server.model.from_probe_json(raw)
        org = server.organize(snap)
        relations = server.compute_relations(snap, org)
        server._cache(snap.region_id, {'snapshot':snap,'org':org,'relset':relations,
                       'query':{},'text':server.enc.encode(snap,org=org,relset=relations)})
    if args.list_tools:
        import asyncio
        print(json.dumps([t.model_dump(mode='json',exclude_none=True)
                          for t in asyncio.run(server.mcp.list_tools())], ensure_ascii=False, indent=2))
    else:
        server.mcp.run()

if __name__ == '__main__': main()
