from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from render_recovery.manager import Manager
from render_recovery.model import JobSpec, file_digest
from render_recovery.recovery_policy import CrashContext, decide_recovery
from render_recovery.store import JobStore


@pytest.mark.parametrize('changes, action', [
    ({'parallel': True}, 'run_alone'),
    ({}, 'disable_persistent_data'),
    ({'settings': {'disable_persistent_data': True}}, 'use_cpu'),
    ({'engine': 'BLENDER_EEVEE'}, 'retry_original'),
    ({'reason': 'unknown', 'original': 1}, 'pause_failed'),
    ({'reason': 'disk'}, 'wait_for_disk'),
    ({'reason': 'configuration'}, 'pause_failed'),
])
def test_recovery_rules(changes, action):
    context = CrashContext('CYCLES', 2, 'gpu_memory', {}, 0, 0, False, True, True)
    assert decide_recovery(replace(context, **changes)) == action


class FakeWorker:
    code = None

    def poll(self):
        return self.code

    def close(self):
        pass


def setup(tmp_path, monkeypatch):
    root = tmp_path
    store = JobStore(root / 'queue.sqlite')
    source = root / 'project.blend'
    source.write_bytes(b'project')
    spec = JobSpec(str(source), file_digest(source), str(source), (5, 2, 2), 'Scene', 1, 2, 1,
                   str(root / 'outputs'), 'a_', 'PNG', False)
    manager = Manager(store, Path('blender_worker.py'), worker_factory=lambda argv, log: FakeWorker())
    space = SimpleNamespace(free=2**40)
    monkeypatch.setattr('render_recovery.manager.shutil.disk_usage', lambda path: space)
    return manager, store, spec, space


def test_low_disk_is_resumed(tmp_path, monkeypatch):
    manager, store, spec, space = setup(tmp_path, monkeypatch)
    first = store.submit(spec)
    second = store.submit(replace(spec, output_prefix='b_'))
    space.free = 2
    manager.tick()
    assert store.get(first).state == store.get(second).state == 'paused_disk'
    store.request_pause(second)
    space.free = 2**40
    manager.tick()
    assert store.get(first).state == 'running'
    assert store.get(second).state == 'paused_manual'


def test_capacity_and_release(tmp_path, monkeypatch):
    manager, store, spec, _ = setup(tmp_path, monkeypatch)
    store.set_config('concurrency', 2)
    first = store.submit(spec)
    second = store.submit(replace(spec, output_prefix='b_'))
    manager.tick()
    assert set(manager.active) == {first, second}
    first_worker = manager.active[first]
    log = Path(first_worker.attempt.log_path)
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text('CUDA out of memory')
    first_worker.handle.code = 1
    manager.tick()
    assert list(manager.active) == [second]
    assert store.get_attempt(manager.active[second].attempt.id).command == 'yield'
    manager.active[second].handle.code = 0
    manager.tick()
    assert list(manager.active) == [first]
    store.request_pause(first)
    manager.active[first].handle.code = 0
    manager.tick()
    assert list(manager.active) == [second]
    assert store.get(first).state == 'paused_manual'


def test_real_disk_error_waits_for_space_increase(tmp_path, monkeypatch):
    manager, store, spec, space = setup(tmp_path, monkeypatch)
    job_id = store.submit(spec)
    manager.tick()
    running = manager.active[job_id]
    with store.connect(write=True) as conn:
        conn.execute("UPDATE attempts SET error_kind='disk', error='disk full' WHERE id=?", (running.attempt.id,))
    running.handle.code = 1
    manager.tick()
    assert store.get(job_id).state == 'paused_disk'
    assert job_id not in manager.active
    space.free += 1024**3
    manager.tick()
    assert store.get(job_id).state == 'running'


def test_old_disk_check_does_not_pause_updated_job(tmp_path, monkeypatch):
    manager, store, spec, _ = setup(tmp_path, monkeypatch)
    job_id = store.submit(spec)

    def replace_output(job):
        store.request_edit(job.id, replace(spec, output_dir=str(tmp_path / 'corrected')))
        return False

    monkeypatch.setattr(manager, 'disk_ready', replace_output)
    manager.tick()
    job = store.get(job_id)
    assert job.state == 'queued' and job.spec.output_dir.endswith('corrected')


@pytest.mark.parametrize('enabled', [True, False])
def test_automatic_retry_restarts_only_when_enabled(tmp_path, monkeypatch, enabled):
    manager, store, spec, _ = setup(tmp_path, monkeypatch)
    if not enabled:
        store.set_config('auto_retry', False)
    job_id = store.submit(spec)
    manager.tick()
    initial = manager.active[job_id]
    initial.handle.code = 1
    manager.tick()
    if enabled:
        assert manager.active[job_id].attempt.id != initial.attempt.id
        manager.active[job_id].handle.code = 1
        manager.tick()
    assert job_id not in manager.active and store.get(job_id).state == 'failed'


@pytest.mark.parametrize('limit', [0, 2])
def test_configured_retry_limit_controls_number_of_restarts(tmp_path, monkeypatch, limit):
    manager, store, spec, _ = setup(tmp_path, monkeypatch)
    store.set_config('retry_limit', limit)
    job_id = store.submit(spec)
    manager.tick()
    for _ in range(limit + 1):
        manager.active[job_id].handle.code = 1
        manager.tick()
    assert job_id not in manager.active and store.get(job_id).state == 'failed'
    assert len(store.history(job_id)) == limit + 1
