import json
import time
from dataclasses import dataclass
from pathlib import Path

from .model import JobSpec
from .store import JobStore


@dataclass(frozen=True)
class WorkerEvent:
    type: str
    payload: dict


def worker_args(spec: JobSpec, worker_path: Path, db_path: Path, attempt_id: str) -> list[str]:
    return [spec.blender_path, '--background', spec.blend_path, '--python-exit-code', '17',
            '--python', str(worker_path), '--', str(db_path), attempt_id]


def report_event(db_path: Path, attempt_id: str, event: WorkerEvent) -> int | None:
    return record_event(JobStore(db_path), attempt_id, event)


def record_event(store: JobStore, attempt_id: str, event: WorkerEvent) -> int | None:
    payload = event.payload
    with store.connect(write=True) as conn:
        current = conn.execute('''SELECT jobs.id, jobs.engine, jobs.pause_requested, attempts.command
            FROM jobs JOIN attempts ON attempts.id=jobs.attempt_id
            WHERE jobs.state='running' AND attempts.id=?''', (attempt_id,)).fetchone()
        if current is None:
            return None
        if event.type == 'engine_ready':
            engine = payload['engine']
            if current['engine'] and engine != current['engine']:
                raise ValueError(f'实际渲染引擎已改变：{current["engine"]} → {engine}')
            conn.execute('UPDATE jobs SET engine=? WHERE id=?', (engine, current['id']))
            conn.execute('UPDATE attempts SET engine=?, persistent=? WHERE id=?',
                         (engine, payload['persistent'], attempt_id))
        elif event.type == 'frame_started':
            if current['pause_requested']:
                conn.execute("UPDATE attempts SET command='manual' WHERE id=? AND command=''", (attempt_id,))
                return None
            if current['command']:
                return None
            conn.execute('UPDATE jobs SET current_frame=? WHERE id=?', (payload['frame'], current['id']))
            conn.execute('UPDATE attempts SET frame=? WHERE id=?', (payload['frame'], attempt_id))
        elif event.type == 'worker_error':
            conn.execute('UPDATE attempts SET error=?, error_kind=? WHERE id=?',
                         (payload['message'], payload['kind'], attempt_id))
        elif event.type != 'frame_staged':
            raise ValueError(f'未知渲染事件：{event.type}')
        return conn.execute('INSERT INTO events (attempt_id,type,payload,created) VALUES (?, ?, ?, ?)',
                            (attempt_id, event.type, json.dumps(payload, ensure_ascii=False), time.time())).lastrowid
