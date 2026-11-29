"""Recover an UNMODIFIED upstream snapshot into a new directory.

Usage: python scripts/extract_runtime.py SOURCE_GIT_REPOSITORY NEW_OUTPUT_DIR
This is provenance/recovery tooling, not a generator for the adapted runtime.
It intentionally refuses to overwrite an existing checkout or directory.
"""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('source', type=Path)
parser.add_argument('output', type=Path)
args = parser.parse_args()
REPO = args.source.resolve()
ROOT = args.output.resolve()
if ROOT.exists():
    parser.error('output must be a new directory; adapted sources must not be overwritten')
BASE = json.loads((Path(__file__).resolve().parents[1] / 'spec/BASELINE.json').read_text())
REV = BASE['git_head']

def git(*args):
    return subprocess.check_output(['git', *args], cwd=REPO)

def matches(data, digest):
    return any(hashlib.sha256(v).hexdigest() == digest for v in
               (data, data.replace(b'\r\n', b'\n').replace(b'\n', b'\r\n')))

paths = git('ls-tree', '-r', '--name-only', REV, 'Plugins/NeuroMap').decode().splitlines()
manifest = []
for path in paths:
    rel = path.removeprefix('Plugins/NeuroMap/')
    target = None
    if rel.startswith(('Python/gsdl/', 'Python/mcp_server/')) and rel.endswith('.py'):
        target = ROOT / 'src' / rel.removeprefix('Python/')
    elif rel.startswith('Python/vector_atlas/') and rel.split('/')[-1] in {
        '__init__.py','geom.py','store.py','local_semantics.py','semantic_layers.py',
        'semantic_documents.py','semantic_geometry.py','capture_artifacts.py','terrain_query.py',
        'sem_client.py','shots_client.py'}:
        target = ROOT / 'src' / rel.removeprefix('Python/')
    elif rel.startswith('Source/NeuroMapCaptureCore/') or rel.startswith('Source/NeuroMapCompat/'):
        target = ROOT / 'adapters/unreal/NeuroMap' / rel
    elif rel.startswith(('Source/NeuroMap/Private/Scene/','Source/NeuroMap/Private/Bridge/')):
        target = ROOT / 'adapters/unreal/NeuroMap' / rel
    elif rel.startswith('Source/NeuroMapLevelSearch/') and any('/'+s+'/' in rel for s in ('Capture','Grid','Levels')) and not Path(rel).name.startswith('SNeuro'):
        target = ROOT / 'adapters/unreal/NeuroMap' / rel
    elif rel.startswith('Python/tests/') and Path(rel).name in {
        'test_gsdl.py','test_vision.py','test_opening.py','test_locate_verify.py',
        'test_meta_tools.py','test_region_query.py','test_query_sandbox.py','test_nav_debug.py',
        'test_gist_atlas.py'}:
        target = ROOT / 'tests/upstream' / Path(rel).name
    if target is None:
        continue
    data = git('show', REV + ':' + path)
    selected = REV
    digest = BASE['files'].get(rel)
    if digest and not matches(data, digest):
        found = False
        revisions = git('log','--all','--format=%H','--',path).decode().splitlines()
        for revision in revisions:
            candidate = git('show', revision + ':' + path)
            if matches(candidate, digest):
                data, selected, found = candidate, revision, True
                break
        if not found:
            candidate = (REPO/path).read_bytes()
            if matches(candidate, digest):
                data, selected = candidate, 'working-tree-baseline-match'
            else:
                print('Uncommitted snapshot unavailable; using recorded commit:', rel)
                selected = REV + ' (working-tree snapshot unavailable)'
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data.replace(b'\r\n', b'\n'))
    manifest.append({'source':path,'revision':selected,'target':target.relative_to(ROOT).as_posix(),
                     'original_sha256':hashlib.sha256(data).hexdigest()})
(ROOT/'spec').mkdir(parents=True, exist_ok=True)
(ROOT/'spec/EXTRACTION.json').write_text(json.dumps({'date':'2026-11-19','files':manifest},indent=2)+'\n')
print('Extracted',len(manifest),'source files')
