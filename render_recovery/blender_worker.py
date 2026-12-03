import errno
import sys
import time
from pathlib import Path

import bpy

# Blender runs this file as a script. The runtime includes these modules beside it.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from render_recovery.model import ENGINES, FORMATS, file_digest
from render_recovery.protocol import WorkerEvent, record_event
from render_recovery.store import JobStore


def wait_for_publication(store, event_id, attempt_id):
    while True:
        with store.connect() as conn:
            row = conn.execute('''SELECT events.ack FROM events JOIN jobs ON jobs.attempt_id=events.attempt_id
                WHERE events.id=? AND events.attempt_id=? AND jobs.state='running' ''',
                (event_id, attempt_id)).fetchone()
        if row is None or row['ack'] < 0:
            return False
        if row['ack']:
            return True
        time.sleep(.15)


def has_file_output(compositor):
    groups, visited = [compositor], set()
    while groups:
        group = groups.pop()
        if group.as_pointer() in visited:
            continue
        visited.add(group.as_pointer())
        for node in group.nodes:
            if node.mute:
                continue
            if node.bl_idname == 'CompositorNodeOutputFile':
                return True
            if node.type == 'GROUP' and node.node_tree:
                groups.append(node.node_tree)
    return False


def render(store: JobStore, attempt_id: str):
    attempt = store.get_attempt(attempt_id)
    job = store.get(attempt.job_id)
    spec = job.spec
    stage = attempt.stage_dir(spec)

    def report(event_type, **payload):
        return record_event(store, attempt_id, WorkerEvent(event_type, payload))

    phase = 'load'
    try:
        if not bpy.data.filepath or Path(bpy.data.filepath).resolve() != Path(spec.blend_path):
            raise ValueError('Blender 未加载指定的 .blend 文件')
        phase = 'configuration'
        if tuple(bpy.app.version) != spec.blender_version:
            raise ValueError(f'Blender 版本已改变：{spec.blender_version} → {tuple(bpy.app.version)}')
        phase = 'project'
        if file_digest(spec.blend_path) != spec.blend_sha256:
            raise ValueError('项目内容已改变，请重新提交')
        phase = 'configuration'
        scene = bpy.data.scenes.get(spec.scene)
        if scene is None:
            raise ValueError(f'已保存项目中没有场景 {spec.scene!r}')
        settings = scene.render
        engine = settings.engine
        if report('engine_ready', engine=engine, persistent=bool(settings.use_persistent_data)) is None:
            return
        if engine not in ENGINES:
            raise ValueError(f'当前引擎不受支持：{engine}')
        if not settings.save_output:
            raise ValueError('请在场景输出属性中启用 Save Output（保存输出）并保存项目')
        image_settings = settings.image_settings
        if image_settings.file_format != spec.format:
            image_settings.file_format = spec.format
        if settings.use_multiview and image_settings.views_format != 'STEREO_3D':
            raise ValueError('请使用单文件输出的视图格式或关闭多视图')
        if spec.format == 'OPEN_EXR' and image_settings.use_preview:
            raise ValueError('请关闭 OpenEXR 的 JPEG 预览输出')
        if engine == 'CYCLES':
            if job.settings.get('disable_persistent_data'):
                settings.use_persistent_data = False
            if job.settings.get('use_cpu') and spec.allow_cpu_fallback:
                scene.cycles.device = 'CPU'

        # File Output compositor nodes would write outside the transactional main sequence.
        compositor = scene.compositing_node_group
        if settings.use_compositing and compositor and has_file_output(compositor):
            raise ValueError('请停用合成器的文件输出节点，队列每帧管理一个主输出文件')

        phase = 'render'
        stage.mkdir(parents=True, exist_ok=True)
        with store.connect() as conn:
            frames = [row[0] for row in conn.execute('''SELECT frame FROM frames
                WHERE job_id=? AND verified=0 ORDER BY frame''', (job.id,))]
        settings.use_file_extension = True
        bpy.context.window.scene = scene
        for frame in frames:
            if report('frame_started', frame=frame) is None:
                return
            started = time.monotonic()
            path = stage / f'frame_{frame:04d}{FORMATS[spec.format]}'
            scene.frame_set(frame)
            settings.filepath = str(path)
            result = bpy.ops.render.render(write_still=True, scene=scene.name)
            if 'FINISHED' not in result or not path.is_file():
                raise RuntimeError('Blender 未生成预期的主输出图片')
            event_id = report('frame_staged', frame=frame, path=str(path), seconds=time.monotonic() - started)
            if not event_id or not wait_for_publication(store, event_id, attempt_id):
                return
    except Exception as exc:
        kind = 'disk' if isinstance(exc, OSError) and exc.errno in (errno.ENOSPC, errno.EDQUOT) else phase
        report('worker_error', kind=kind, message=f'{phase}: {exc}')
        raise


if __name__ == '__main__':
    db, attempt_id = sys.argv[sys.argv.index('--') + 1:]
    render(JobStore(Path(db)), attempt_id)
