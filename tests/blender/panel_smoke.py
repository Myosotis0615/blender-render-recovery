import importlib.util
import ctypes
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import bpy

installed = Path(sys.argv[sys.argv.index('--') + 1])
spec = importlib.util.spec_from_file_location('blender_render_recovery', installed / '__init__.py',
                                              submodule_search_locations=[str(installed)])
extension = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = extension
spec.loader.exec_module(extension)
extension.register()
from blender_render_recovery import panel


def wait_for(predicate, seconds=65):
    deadline = time.monotonic() + seconds
    while not predicate():
        assert time.monotonic() < deadline
        time.sleep(.1)


def wait_complete(job_id):
    def done():
        job = panel.queue().get(job_id)
        assert job.state != 'failed', job
        return job.state == 'completed'

    wait_for(done)


def terminate_manager(pid):
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
    kernel.OpenProcess.restype = ctypes.c_void_p
    kernel.TerminateProcess.argtypes = [ctypes.c_void_p, ctypes.c_uint]
    kernel.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
    kernel.CloseHandle.argtypes = [ctypes.c_void_p]
    handle = kernel.OpenProcess(0x100001, False, pid)
    assert handle
    try:
        assert kernel.TerminateProcess(handle, 21)
        assert kernel.WaitForSingleObject(handle, 5000) == 0
    finally:
        kernel.CloseHandle(handle)

try:
    store = panel.queue()
    panel.refresh()
    label, enabled, _ = panel.background_start_status(panel._snapshot)
    assert enabled and '未运行' in label
    assert bpy.ops.brr.service(action='start') == {'FINISHED'}
    wait_for(lambda: panel.manager_alive(store), 15)
    panel.refresh()
    label, enabled, _ = panel.background_start_status(panel._snapshot)
    assert not enabled and '运行中' in label
    assert panel._snapshot['logon'] is False
    assert panel._snapshot['auto_retry'] is True
    assert hasattr(bpy.types, 'BRR_PT_feedback') and '/396233103?' in panel.BILIBILI_PROFILE
    bpy.context.window_manager.brr.retry_limit = 2
    assert bpy.ops.brr.service(action='retry_limit') == {'FINISHED'}
    assert store.get_config('retry_limit') == 2
    assert bpy.ops.brr.service(action='retry_default') == {'FINISHED'}
    assert store.get_config('retry_limit') is None
    panel.queue_test(store)
    panel.refresh()
    item = panel._snapshot['mail'][0]
    assert bpy.ops.brr.smtp(action='cancel', job_id=item['job_id'], event_key=item['event_key']) == {'FINISHED'}
    panel.queue_test(store)
    panel.queue_test(store)
    assert bpy.ops.brr.smtp(action='cancel_all') == {'FINISHED'}
    panel.refresh()
    assert not panel._snapshot['mail'] and panel._snapshot['test']['cancelled']
    assert bpy.ops.brr.service(action='auto_retry') == {'FINISHED'}
    panel.refresh()
    assert panel._snapshot['auto_retry'] is False
    assert bpy.ops.brr.service(action='auto_retry') == {'FINISHED'}
    panel.refresh()
    assert panel._snapshot['auto_retry'] is True
    assert bpy.ops.brr.service(action='arm_shutdown') == {'FINISHED'}
    assert panel.shutdown_status(store)['phase'] == 'armed'
    assert bpy.ops.brr.service(action='cancel_shutdown') == {'FINISHED'}
    assert panel.shutdown_status(store)['phase'] == 'off'
    pg = bpy.context.window_manager.brr
    pg.custom = True
    assert bpy.ops.brr.from_scene() == {'FINISHED'}
    pg.output = str(Path(os.environ['BLENDER_RENDER_RECOVERY_HOME']) / '测试 输出')
    pg.first, pg.last = 1, 3
    cycles_output = Path(pg.output)
    assert bpy.ops.brr.submit() == {'FINISHED'}
    job_id = panel._submission.result(timeout=30)
    assert bpy.ops.brr.job_action(action='pause', job_id=job_id) == {'FINISHED'}
    wait_for(lambda: store.get(job_id).state == 'paused_manual', 30)
    panel.refresh()
    pg.concurrency = 2
    assert bpy.ops.brr.service(action='concurrency') == {'FINISHED'}
    pg.project = str(Path(bpy.data.filepath).with_name('Eevee 测试.blend'))
    pg.output = str(cycles_output.with_name('Eevee 输出'))
    pg.fmt = 'OPEN_EXR'
    assert bpy.ops.brr.submit() == {'FINISHED'}
    eevee = panel._submission.result(timeout=30)
    assert bpy.ops.brr.job_action(action='resume', job_id=job_id) == {'FINISHED'}
    wait_complete(job_id)
    wait_complete(eevee)
    assert len(list(cycles_output.glob('frame_*.png'))) == 3
    assert len(list(Path(pg.output).glob('frame_*.exr'))) == 3
    cycles_attempt, eevee_attempt = store.history(job_id)[0], store.history(eevee)[0]
    assert cycles_attempt.engine == 'CYCLES' and eevee_attempt.engine == 'BLENDER_EEVEE'
    assert max(cycles_attempt.started_at, eevee_attempt.started_at) < min(cycles_attempt.ended_at, eevee_attempt.ended_at)

    panel.refresh()
    assert bpy.ops.brr.from_scene() == {'FINISHED'}
    pg.output, pg.first, pg.last = str(cycles_output.with_name('重启续渲')), 1, 12
    assert bpy.ops.brr.submit() == {'FINISHED'}
    interrupted = panel._submission.result(timeout=30)
    wait_for(lambda: 0 < store.get(interrupted).completed_frames < 12)
    first = Path(pg.output) / 'frame_0001.png'
    original_mtime = first.stat().st_mtime_ns
    terminate_manager(store.get_config('heartbeat')['pid'])
    panel.refresh()
    assert panel.background_start_status(panel._snapshot)[1]
    assert bpy.ops.brr.service(action='start') == {'FINISHED'}
    wait_complete(interrupted)
    assert first.stat().st_mtime_ns == original_mtime
    assert len(list(Path(pg.output).glob('frame_*.png'))) == 12
    assert [item.action for item in store.history(interrupted)] == ['completed', 'manager_interrupted']

    panel.refresh()
    pg.custom, pg.scene = False, ''
    pg.project = str(Path(bpy.data.filepath).with_name('保存设置.blend'))
    pg.first, pg.last, pg.step, pg.fmt = 1, 250, 1, 'OPEN_EXR'
    existing_output = Path(pg.project).parent / '序列 输出'
    existing_output.mkdir()
    reused = existing_output / '镜头_003_成品'
    shutil.copyfile(cycles_output / 'frame_0001.png', reused)
    reuse_time = reused.stat().st_mtime_ns
    repaired = existing_output / '镜头_005_成品'
    repaired.write_bytes(b'incomplete image')
    assert bpy.ops.brr.submit() == {'FINISHED'}
    inherited = panel._submission.result(timeout=30)
    wait_complete(inherited)
    task = store.get(inherited)
    assert task.spec.scene == '已保存的场景' and task.spec.format == 'PNG'
    assert (task.spec.frame_start, task.spec.frame_end, task.spec.frame_step) == (3, 9, 2)
    files = sorted(Path(task.spec.output_dir).glob('镜头_*_成品'))
    assert [path.name for path in files] == ['镜头_003_成品', '镜头_005_成品', '镜头_007_成品', '镜头_009_成品']
    assert reused.stat().st_mtime_ns == reuse_time
    assert repaired.read_bytes().startswith(b'\x89PNG\r\n\x1a\n')
    panel.refresh()
    assert any(row.name == inherited and row.label == '保存设置.blend' for row in pg.queue_rows)
    assert bpy.ops.brr.submit() == {'FINISHED'}
    repeat = panel._submission.result(timeout=30)
    wait_complete(repeat)
    assert repeat != inherited and not store.history(repeat)
    panel.refresh()
    assert bpy.ops.brr.edit_job(job_id=inherited, scene=task.spec.scene, first=3, last=7, step=2,
                                saved_output=True) == {'FINISHED'}
    assert panel._submission.result(timeout=30) == inherited
    assert store.get(inherited).completed_frames == 3
    assert bpy.ops.brr.job_action(action='delete', job_id=inherited) == {'FINISHED'}
    assert all(job.id != inherited for job in store.list_jobs()) and all(path.is_file() for path in files)

    panel.refresh()
    pg.custom = True
    assert bpy.ops.brr.from_scene() == {'FINISHED'}
    pg.output = str(cycles_output.with_name('调整中运行任务'))
    pg.first, pg.last, pg.step = 1, 80, 1
    assert bpy.ops.brr.submit() == {'FINISHED'}
    live = panel._submission.result(timeout=30)
    wait_for(lambda: store.get(live).state == 'running' and store.get(live).completed_frames >= 1)
    preserved = Path(pg.output) / 'frame_0001.png'
    saved_time = preserved.stat().st_mtime_ns
    panel.refresh()
    assert bpy.ops.brr.edit_job(job_id=live, scene='Scene', first=1, last=80, step=2, fmt='PNG',
                                output=pg.output, prefix='frame_') == {'FINISHED'}
    assert panel._submission.result(timeout=30) == live
    wait_for(lambda: store.get(live).spec.frame_step == 2 and store.get(live).state == 'running')
    assert preserved.stat().st_mtime_ns == saved_time
    assert bpy.ops.brr.job_action(action='delete', job_id=live) == {'FINISHED'}
    wait_for(lambda: all(job.id != live for job in store.list_jobs()))
    assert preserved.is_file() and store.history(live)[0].action == 'delete'

    panel.refresh()
    assert bpy.ops.brr.from_scene() == {'FINISHED'}
    pg.output = str(cycles_output)
    pg.first, pg.last = 1, 3
    previous = (cycles_output / 'frame_0001.png').stat().st_mtime_ns
    (cycles_output / 'frame_0002.png').unlink()
    assert not pg.restart_from_beginning
    assert bpy.ops.brr.submit() == {'FINISHED'}
    resumed = panel._submission.result(timeout=30)
    wait_complete(resumed)
    assert store.history(resumed)[0].last_published == 2
    assert (cycles_output / 'frame_0001.png').stat().st_mtime_ns == previous
    panel.refresh()
    pg.restart_from_beginning = True
    assert bpy.ops.brr.submit() == {'FINISHED'}
    overwritten = panel._submission.result(timeout=30)
    wait_complete(overwritten)
    assert store.history(overwritten)[0].last_published == 3
    assert (cycles_output / 'frame_0001.png').stat().st_mtime_ns != previous
    print('Installed extension completed real renders and verified saved-project defaults, table rows, edit and delete.')
finally:
    exe = panel.ensure_runtime()
    flags = subprocess.CREATE_NO_WINDOW
    subprocess.run([str(exe), 'stop'], creationflags=flags, check=True, timeout=15)
    extension.unregister()
    assert not hasattr(bpy.types.WindowManager, 'brr')
