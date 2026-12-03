import json
import sys
from pathlib import Path

import bpy


def profile(project, scene_name, frames, include_paths=True):
    if not bpy.data.filepath or Path(bpy.data.filepath).resolve() != project:
        raise ValueError('Blender 未打开所选的 .blend 文件')
    scene = (bpy.data.scenes.get(scene_name) if scene_name else
             bpy.data.scenes.get(project.stem) or bpy.context.scene)
    if scene is None:
        raise ValueError(f'已保存的文件中不存在场景 {scene_name!r}')
    render = scene.render
    if not include_paths:
        return {'fields': {'overwrite_output': bool(render.use_overwrite)}, 'names': None}
    fmt = render.image_settings.file_format
    if fmt not in ('PNG', 'OPEN_EXR') or not render.save_output:
        raise ValueError('请在场景的输出属性中启用保存输出，并选择 PNG 或单层 OpenEXR')
    if render.use_multiview and render.image_settings.views_format != 'STEREO_3D':
        raise ValueError('请选择每帧输出单文件的视图设置')
    start, end, step = frames or (scene.frame_start, scene.frame_end, scene.frame_step)
    if not -1048574 <= start <= end <= 1048574 or step < 1:
        raise ValueError('请检查帧范围和步长')
    names = []
    parent = None
    for frame in range(start, end + 1, step):
        path = Path(bpy.path.abspath(render.frame_path(frame=frame)))
        if not path.is_absolute():
            path = project.parent / path
        if parent is None:
            parent = path.parent.resolve()
        elif path.parent != previous_parent and path.parent.resolve() != parent:
            raise ValueError('该场景把帧输出到多个目录，请为队列指定一个输出目录')
        previous_parent = path.parent
        names.append(path.name)
    fields = dict(scene=scene.name, frame_start=start, frame_end=end, frame_step=step,
                  output_dir=str(parent), output_prefix='', format=fmt, overwrite_output=bool(render.use_overwrite))
    return {'fields': fields, 'names': names}


if __name__ == '__main__':
    project, result, scene_name, frames, mode = sys.argv[sys.argv.index('--') + 1:]
    try:
        data = profile(Path(project), scene_name, json.loads(frames), include_paths=mode == 'paths')
    except (ValueError, OSError) as exc:
        data = {'error': str(exc)}
    Path(result).write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
