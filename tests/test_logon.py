import xml.etree.ElementTree as ET
from dataclasses import replace

from render_recovery.model import JobSpec, file_digest
from render_recovery.protocol import worker_args
from render_recovery.store import JobStore
from render_recovery.windows_logon import TASK_NS, task_definition, task_name


def sample(tmp_path):
    project = tmp_path / '项目 样例.blend'
    project.write_bytes(b'example')
    return JobSpec(str(project), file_digest(project), str(project), (5, 2, 2), '场景', 1, 2, 1,
                   str(tmp_path / '最终 输出'), '画面_', 'PNG', False)


def test_logon_targets_current_user(tmp_path):
    sid = 'S-1-5-21-11-22-33-1001'
    expected = tmp_path / '渲染 助手.exe'
    task = ET.fromstring(task_definition(sid, expected))
    ns = {'t': TASK_NS}
    assert task.findtext('t:Triggers/t:LogonTrigger/t:UserId', namespaces=ns) == sid
    assert task.findtext('t:Principals/t:Principal/t:UserId', namespaces=ns) == sid
    assert task.findtext('t:Principals/t:Principal/t:LogonType', namespaces=ns) == 'InteractiveToken'
    assert task.findtext('t:Actions/t:Exec/t:Command', namespaces=ns) == str(expected)
    assert sid in task_name(sid)


def test_manual_pause_survives_restart(tmp_path):
    from render_recovery.manager import Manager

    store = JobStore(tmp_path / 'queue.sqlite')
    job = store.submit(sample(tmp_path))
    store.claim(job)
    store.request_pause(job)
    store = JobStore(store.path)
    Manager(store, tmp_path / 'blender_worker.py').recover_interrupted()
    assert store.get(job).state == 'paused_manual'
    store.request_resume(job)
    assert store.get(job).state == 'queued_resume'
    store.promote_profiles()
    assert store.get(job).state == 'queued'


def test_paths_with_spaces_and_unicode(tmp_path):
    spec = replace(sample(tmp_path), blender_path=str(tmp_path / '渲染 程序' / 'blender.exe'))
    worker, db = tmp_path / '渲染 入口.py', tmp_path / '队列 文件.sqlite'
    argv = worker_args(spec, worker, db, 'attempt')
    assert argv[0] == spec.blender_path
    assert spec.blend_path in argv and str(worker) in argv and str(db) in argv
