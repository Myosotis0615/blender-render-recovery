from dataclasses import replace
from contextlib import contextmanager
from pathlib import Path
import time
from unittest.mock import Mock

from render_recovery.model import JobSpec, file_digest
from render_recovery.power import ShutdownMonitor, arm_shutdown, cancel_shutdown, request_windows_shutdown, shutdown_status
from render_recovery.store import JobStore


def setup(tmp_path):
    path = tmp_path / 'project.blend'
    path.write_bytes(b'project')
    spec = JobSpec(str(path), file_digest(path), str(path), (5, 2, 2), 'Scene', 1, 1, 1,
                   str(tmp_path / 'frames'), 'main_', 'PNG', False)
    store = JobStore(tmp_path / 'queue.sqlite')
    shutdown = Mock()
    monitor = ShutdownMonitor(store, shutdown=shutdown)
    return store, spec, monitor, shutdown


def completed(store, job_id):
    assert not store.complete(job_id)
    with store.connect(write=True) as conn:
        conn.execute('UPDATE frames SET verified=1 WHERE job_id=?', (job_id,))
    assert store.complete(job_id)


def test_empty_and_unarmed_queues_do_not_trigger(tmp_path):
    store, spec, monitor, shutdown = setup(tmp_path)
    old = store.submit(spec)
    completed(store, old)
    monitor.tick(0)
    arm_shutdown(store)
    monitor.tick(0)
    monitor.tick(120)
    shutdown.assert_not_called()
    assert shutdown_status(store)['phase'] == 'armed'


def test_full_batch_completion_triggers_once(tmp_path):
    store, spec, monitor, shutdown = setup(tmp_path)
    first = store.submit(spec)
    arm_shutdown(store)
    second = store.submit(replace(spec, output_prefix='next_'))
    completed(store, first)
    store.request_pause(second)
    monitor.tick(0)
    monitor.tick(60)
    shutdown.assert_not_called()
    store.request_resume(second)
    completed(store, second)
    monitor.tick(100)
    monitor.tick(159.9)
    shutdown.assert_not_called()
    monitor.tick(160)
    monitor.tick(220)
    shutdown.assert_called_once_with()
    assert shutdown_status(store)['phase'] == 'requested'


def test_new_work_resets_countdown_and_cancel_clears_it(tmp_path):
    store, spec, monitor, shutdown = setup(tmp_path)
    arm_shutdown(store)
    completed(store, store.submit(spec))
    monitor.tick(0)
    completed(store, store.submit(replace(spec, output_prefix='extra_')))
    monitor.tick(55)
    monitor.tick(60)
    shutdown.assert_not_called()
    assert shutdown_status(store)['phase'] == 'countdown'
    assert cancel_shutdown(store)
    monitor.tick(120)
    shutdown.assert_not_called()


def test_failed_batch_member_blocks_and_restart_restarts_countdown(tmp_path):
    store, spec, monitor, shutdown = setup(tmp_path)
    unrelated = store.submit(replace(spec, output_prefix='old_'))
    store.set_state(unrelated, 'failed')
    job_id = store.submit(spec)
    arm_shutdown(store)
    store.set_state(job_id, 'failed')
    monitor.tick(0)
    monitor.tick(60)
    shutdown.assert_not_called()
    store.request_resume(job_id)
    completed(store, job_id)
    monitor.tick(60)
    monitor = ShutdownMonitor(store, shutdown=shutdown)
    monitor.tick(110)
    monitor.tick(120)
    shutdown.assert_not_called()
    monitor.tick(170)
    shutdown.assert_called_once()


def test_shutdown_error_is_reported_and_not_retried(tmp_path):
    store, spec, monitor, shutdown = setup(tmp_path)
    shutdown.side_effect = OSError('access denied')
    arm_shutdown(store)
    completed(store, store.submit(spec))
    monitor.tick(0)
    monitor.tick(60)
    monitor.tick(120)
    shutdown.assert_called_once_with()
    assert shutdown_status(store) == {'phase': 'error', 'message': 'access denied'}


def test_new_job_during_final_handoff_prevents_shutdown(tmp_path, monkeypatch):
    store, spec, monitor, shutdown = setup(tmp_path)
    arm_shutdown(store)
    completed(store, store.submit(spec))
    monitor.tick(0)
    dispatch = monitor.dispatch

    def submit_before_dispatch():
        store.submit(replace(spec, output_prefix='last_minute_'))
        dispatch()

    monkeypatch.setattr(monitor, 'dispatch', submit_before_dispatch)
    monitor.tick(60)
    shutdown.assert_not_called()
    assert shutdown_status(store)['phase'] == 'armed'


def test_edit_during_final_handoff_prevents_shutdown(tmp_path, monkeypatch):
    store, spec, monitor, shutdown = setup(tmp_path)
    arm_shutdown(store)
    job_id = store.submit(spec)
    completed(store, job_id)
    monitor.tick(0)
    dispatch = monitor.dispatch

    def edit_before_dispatch():
        store.request_edit(job_id, replace(spec, frame_end=4))
        dispatch()

    monkeypatch.setattr(monitor, 'dispatch', edit_before_dispatch)
    monitor.tick(60)
    shutdown.assert_not_called()
    assert shutdown_status(store)['phase'] == 'armed'


def test_waiting_for_disk_at_arming_prevents_shutdown(tmp_path):
    store, spec, monitor, shutdown = setup(tmp_path)
    store.set_state(store.submit(spec), 'paused_disk')
    current = store.submit(replace(spec, output_prefix='new_'))
    arm_shutdown(store)
    completed(store, current)
    monitor.tick(0)
    monitor.tick(60)
    shutdown.assert_not_called()


def test_restart_does_not_repeat_unconfirmed_windows_request(tmp_path, monkeypatch):
    store, spec, monitor, shutdown = setup(tmp_path)
    arm_shutdown(store)
    completed(store, store.submit(spec))
    monkeypatch.setattr(monitor, 'dispatch', lambda: None)
    monitor.tick(0)
    monitor.tick(60)
    assert shutdown_status(store)['phase'] == 'dispatching'
    recovered = ShutdownMonitor(store, shutdown=shutdown)
    recovered.tick(120)
    shutdown.assert_not_called()
    assert shutdown_status(store)['phase'] == 'error'


def test_upgrade_does_not_restart_after_external_stop(tmp_path, monkeypatch):
    from render_recovery import manager_entry

    store, _, _, _ = setup(tmp_path)
    arm_shutdown(store)
    store.set_config('heartbeat', {'pid': 111, 'time': time.time()})
    stopped = False

    @contextmanager
    def manager_lock(path):
        yield path.name == 'upgrade.lock' or stopped

    def uninstall(_):
        nonlocal stopped
        assert store.get_config('stop_token')
        cancel_shutdown(store)
        store.set_config('stop_token', 'uninstalled')
        stopped = True

    launch = Mock()
    monkeypatch.setattr(manager_entry, 'manager_lock', manager_lock)
    monkeypatch.setattr(manager_entry.time, 'sleep', uninstall)
    monkeypatch.setattr(manager_entry, 'run_manager', launch)
    assert manager_entry.run_after_older_manager(store) == 0
    launch.assert_not_called()


def test_windows_shutdown_uses_local_nonforce_command(monkeypatch):
    monkeypatch.setenv('SystemRoot', 'C:/Windows')
    command = Mock()
    monkeypatch.setattr('render_recovery.power.subprocess.run', command)
    request_windows_shutdown()
    assert Path(command.call_args.args[0][0]).name == 'shutdown.exe'
    assert command.call_args.args[0][1:] == ['/s', '/t', '0']
