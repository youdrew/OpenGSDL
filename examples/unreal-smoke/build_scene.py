"""UE startup script for the dedicated OpenGSDLRenderTest project only."""
import json
from pathlib import Path
import time
import traceback
import unreal

ROOT = Path(unreal.Paths.project_dir()).resolve()
if not (ROOT / 'OpenGSDLRenderTest.uproject').exists():
    raise RuntimeError('Run only in the dedicated OpenGSDLRenderTest project')


def build():
    editor = unreal.get_editor_subsystem(unreal.LevelEditorSubsystem)
    actors = unreal.get_editor_subsystem(unreal.EditorActorSubsystem)
    assert editor.new_level('/Game/OpenGSDLTest/MaskScene')
    definitions = [
        ('GroundFloor', 'Cube', (200, 0, -30), (20, 14, 0.5)),
        ('CubeOccluder', 'Cube', (0, 0, 150), (1.4, 2.8, 3.0)),
        ('ConeOccluded', 'Cone', (300, 0, 120), (1.2, 1.2, 2.4)),
        ('SphereVisible', 'Sphere', (0, -300, 80), (1.6, 1.6, 1.6)),
        ('CylinderVisible', 'Cylinder', (0, 300, 100), (1, 1, 2)),
    ]
    records = []
    for label, mesh_name, position, scale in definitions:
        actor = actors.spawn_actor_from_class(unreal.StaticMeshActor, unreal.Vector(*position))
        actor.set_actor_label(label)
        actor.static_mesh_component.set_static_mesh(unreal.load_asset('/Engine/BasicShapes/' + mesh_name))
        actor.set_actor_scale3d(unreal.Vector(*scale))
        records.append({'label':label, 'actor':actor.get_name(), 'mesh':mesh_name,
                        'position_cm':position, 'scale':scale})
    light = actors.spawn_actor_from_class(unreal.DirectionalLight, unreal.Vector(0, 0, 500),
                                         unreal.Rotator(pitch=-40, yaw=-30, roll=0))
    light.set_actor_label('TestSun')
    unreal.get_editor_subsystem(unreal.UnrealEditorSubsystem).set_level_viewport_camera_info(
        unreal.Vector(-800, 0, 250), unreal.Rotator(pitch=-7, yaw=0, roll=0))
    actors.clear_actor_selection_set()
    assert editor.save_current_level()
    return records


try:
    RECORDS = build()
    STARTED = time.monotonic()
    def tick(_delta):
        if (ROOT / 'stop-test').exists():
            unreal.unregister_slate_post_tick_callback(HANDLE)
            unreal.SystemLibrary.quit_editor()
        elif time.monotonic() - STARTED >= 15 and not (ROOT / 'scene-ready.json').exists():
            (ROOT / 'scene-ready.json').write_text(json.dumps({'actors':RECORDS}), encoding='utf-8')
            unreal.log('OpenGSDL real rendering test scene ready')
    HANDLE = unreal.register_slate_post_tick_callback(tick)
except Exception:
    (ROOT / 'scene-error.txt').write_text(traceback.format_exc(), encoding='utf-8')
    raise
