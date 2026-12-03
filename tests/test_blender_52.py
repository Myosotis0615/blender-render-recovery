import json
import subprocess
import time
from pathlib import Path

import pytest

from render_recovery.frames import publish_frame
from render_recovery.model import JobSpec, file_digest
from render_recovery.protocol import worker_args
from render_recovery.store import JobStore

WORKER = Path(__file__).resolve().parents[1] / 'render_recovery' / 'blender_worker.py'


def launch(blender, tmp_path, name='Cycles 测试', fmt='PNG'):
    executable, root, env = blender
    version = tuple(map(int, (root / 'version.txt').read_text().split('.')))
    blend = root / f'{name}.blend'
    store = JobStore(tmp_path / 'queue.sqlite3')
    spec = JobSpec(str(blend), file_digest(blend), str(executable), version, 'Scene', 1, 3, 1,
                   str(tmp_path / '输出 项目'), 'image_', fmt, False)
    job_id = store.submit(spec)
    attempt = store.claim(job_id)
    log = tmp_path / 'blender.log'
    with log.open('wb') as out:
        process = subprocess.Popen(worker_args(spec, WORKER, store.path, attempt.id),
                                   env=env, stdout=out, stderr=subprocess.STDOUT)
    return store, job_id, attempt, process, log


def observe(store, attempt, process, log, *, crash=False):
    deadline = time.monotonic() + 90
    events = []
    last = 0
    try:
        while time.monotonic() < deadline:
            with store.connect() as conn:
                rows = list(conn.execute('SELECT * FROM events WHERE attempt_id=? AND id>? ORDER BY id',
                                         (attempt.id, last)))
            for row in rows:
                kind, payload = row['type'], json.loads(row['payload'])
                events.append((kind, payload))
                last = row['id']
                if crash and kind == 'frame_started' and payload['frame'] == 2:
                    process.kill()
                    return events
                if kind == 'frame_staged':
                    publish_frame(store, attempt.id, payload['frame'], Path(payload['path']), payload['seconds'])
                    with store.connect(write=True) as conn:
                        conn.execute('UPDATE events SET ack=1 WHERE id=?', (last,))
            if process.poll() is not None and not rows:
                return events
            time.sleep(.05)
        pytest.fail(log.read_text(errors='replace'))
    finally:
        if process.poll() is None:
            process.kill()
        process.wait(timeout=10)


@pytest.mark.parametrize('name,fmt,engine', [('Cycles 测试', 'PNG', 'CYCLES'),
                                           ('Eevee 测试', 'OPEN_EXR', 'BLENDER_EEVEE')])
def test_records_engine_before_frame(blender, tmp_path, name, fmt, engine):
    store, job_id, attempt, process, log = launch(blender, tmp_path, name, fmt)
    events = observe(store, attempt, process, log)
    assert process.returncode == 0, log.read_text(errors='replace')
    assert [e[0] for e in events[:2]] == ['engine_ready', 'frame_started']
    assert events[0][1]['engine'] == engine
    assert store.get(job_id).completed_frames == 3


def test_crash_preserves_started_frame(blender, tmp_path):
    store, job_id, attempt, process, log = launch(blender, tmp_path)
    observe(store, attempt, process, log, crash=True)
    job = JobStore(store.path).get(job_id)
    assert job.current_frame == 2 and job.completed_frames == 1


def test_disabled_render_output_is_reported(blender, tmp_path):
    store, job_id, attempt, process, log = launch(blender, tmp_path, 'disabled')
    events = observe(store, attempt, process, log)
    assert [e[0] for e in events] == ['engine_ready', 'worker_error'], log.read_text(errors='replace')
    assert events[-1][1]['kind'] == 'configuration'


def test_nested_file_outputs_are_detected_before_render(blender, tmp_path):
    store, job_id, attempt, process, log = launch(blender, tmp_path, 'nested')
    events = observe(store, attempt, process, log)
    assert [e[0] for e in events] == ['engine_ready', 'worker_error'], log.read_text(errors='replace')
    assert '文件输出节点' in events[-1][1]['message']
