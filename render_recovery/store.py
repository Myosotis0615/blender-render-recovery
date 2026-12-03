import json
import os
import sqlite3
import time
import uuid
from contextlib import contextmanager
from dataclasses import asdict, replace
from pathlib import Path

from .model import FORMATS, Attempt, Job, JobSpec, data_dir, file_digest, target_frames

SCHEMA = '''
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY, spec TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'queued',
    attempt_id TEXT, engine TEXT, current_frame INTEGER, pause_requested INTEGER DEFAULT 0,
    settings TEXT NOT NULL DEFAULT '{}', reason TEXT NOT NULL DEFAULT '',
    created REAL NOT NULL, started REAL
);
CREATE TABLE IF NOT EXISTS attempts (
    id TEXT PRIMARY KEY, job_id TEXT NOT NULL REFERENCES jobs(id), engine TEXT,
    frame INTEGER, persistent INTEGER NOT NULL DEFAULT 0, log_path TEXT NOT NULL,
    command TEXT NOT NULL DEFAULT '', error TEXT NOT NULL DEFAULT '',
    error_kind TEXT NOT NULL DEFAULT '', exit_code INTEGER, action TEXT NOT NULL DEFAULT '',
    last_published INTEGER, started_at REAL NOT NULL, ended_at REAL
);
CREATE INDEX IF NOT EXISTS attempt_job ON attempts(job_id);
CREATE TABLE IF NOT EXISTS frames (
    job_id TEXT NOT NULL REFERENCES jobs(id), frame INTEGER NOT NULL, path_key TEXT UNIQUE,
    digest TEXT, intent TEXT, intent_attempt TEXT REFERENCES attempts(id), previously_published INTEGER NOT NULL DEFAULT 0,
    verified INTEGER NOT NULL DEFAULT 0, seconds REAL, published_at REAL, PRIMARY KEY (job_id, frame)
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY, attempt_id TEXT NOT NULL REFERENCES attempts(id), type TEXT NOT NULL,
    payload TEXT NOT NULL, created REAL NOT NULL, ack INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS events_attempt ON events(attempt_id, ack, id);
CREATE TABLE IF NOT EXISTS retries (
    job_id TEXT NOT NULL REFERENCES jobs(id), frame_key TEXT NOT NULL,
    count INTEGER NOT NULL, original INTEGER NOT NULL, PRIMARY KEY (job_id, frame_key)
);
CREATE TABLE IF NOT EXISTS frame_outputs (
    job_id TEXT NOT NULL, frame INTEGER NOT NULL, name TEXT NOT NULL, PRIMARY KEY (job_id,frame),
    FOREIGN KEY (job_id,frame) REFERENCES frames(job_id,frame) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS task_actions (
    job_id TEXT PRIMARY KEY REFERENCES jobs(id), kind TEXT NOT NULL, payload TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS config (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS shutdown_jobs (job_id TEXT PRIMARY KEY REFERENCES jobs(id));
CREATE TRIGGER IF NOT EXISTS shutdown_on_submit AFTER INSERT ON jobs
    WHEN NEW.state='queued' AND EXISTS(SELECT 1 FROM config WHERE key='shutdown_after_queue'
        AND json_extract(value, '$.phase') IN ('armed','countdown','dispatching'))
BEGIN
    INSERT OR IGNORE INTO shutdown_jobs VALUES (NEW.id);
    UPDATE config SET value='{"phase":"armed"}' WHERE key='shutdown_after_queue';
END;
CREATE TRIGGER IF NOT EXISTS shutdown_on_resume AFTER UPDATE OF state ON jobs
    WHEN OLD.state!='queued' AND NEW.state='queued' AND EXISTS(SELECT 1 FROM config WHERE key='shutdown_after_queue'
        AND json_extract(value, '$.phase') IN ('armed','countdown','dispatching'))
BEGIN
    INSERT OR IGNORE INTO shutdown_jobs VALUES (NEW.id);
    UPDATE config SET value='{"phase":"armed"}' WHERE key='shutdown_after_queue';
END;
CREATE TRIGGER IF NOT EXISTS shutdown_on_profile_submit AFTER INSERT ON jobs
    WHEN NEW.state='queued_profile' AND EXISTS(SELECT 1 FROM config WHERE key='shutdown_after_queue'
        AND json_extract(value, '$.phase') IN ('armed','countdown','dispatching'))
BEGIN
    INSERT OR IGNORE INTO shutdown_jobs VALUES (NEW.id);
    UPDATE config SET value='{"phase":"armed"}' WHERE key='shutdown_after_queue';
END;
CREATE TRIGGER IF NOT EXISTS shutdown_on_profile_resume AFTER UPDATE OF state ON jobs
    WHEN OLD.state!='queued_profile' AND NEW.state='queued_profile' AND EXISTS(
        SELECT 1 FROM config WHERE key='shutdown_after_queue'
        AND json_extract(value, '$.phase') IN ('armed','countdown','dispatching'))
BEGIN
    INSERT OR IGNORE INTO shutdown_jobs VALUES (NEW.id);
    UPDATE config SET value='{"phase":"armed"}' WHERE key='shutdown_after_queue';
END;
CREATE TRIGGER IF NOT EXISTS shutdown_on_output_submit AFTER INSERT ON jobs
    WHEN NEW.state='queued_output' AND EXISTS(SELECT 1 FROM config WHERE key='shutdown_after_queue'
        AND json_extract(value, '$.phase') IN ('armed','countdown','dispatching'))
BEGIN
    INSERT OR IGNORE INTO shutdown_jobs VALUES (NEW.id);
    UPDATE config SET value='{"phase":"armed"}' WHERE key='shutdown_after_queue';
END;
CREATE TRIGGER IF NOT EXISTS shutdown_on_output_resume AFTER UPDATE OF state ON jobs
    WHEN OLD.state!='queued_output' AND NEW.state='queued_output' AND EXISTS(
        SELECT 1 FROM config WHERE key='shutdown_after_queue'
        AND json_extract(value, '$.phase') IN ('armed','countdown','dispatching'))
BEGIN
    INSERT OR IGNORE INTO shutdown_jobs VALUES (NEW.id);
    UPDATE config SET value='{"phase":"armed"}' WHERE key='shutdown_after_queue';
END;
CREATE TRIGGER IF NOT EXISTS shutdown_on_resume_sequence_submit AFTER INSERT ON jobs
    WHEN NEW.state='queued_resume' AND EXISTS(SELECT 1 FROM config WHERE key='shutdown_after_queue'
        AND json_extract(value, '$.phase') IN ('armed','countdown','dispatching'))
BEGIN
    INSERT OR IGNORE INTO shutdown_jobs VALUES (NEW.id);
    UPDATE config SET value='{"phase":"armed"}' WHERE key='shutdown_after_queue';
END;
CREATE TRIGGER IF NOT EXISTS shutdown_on_resume_sequence_requeue AFTER UPDATE OF state ON jobs
    WHEN OLD.state!='queued_resume' AND NEW.state='queued_resume' AND EXISTS(
        SELECT 1 FROM config WHERE key='shutdown_after_queue'
        AND json_extract(value, '$.phase') IN ('armed','countdown','dispatching'))
BEGIN
    INSERT OR IGNORE INTO shutdown_jobs VALUES (NEW.id);
    UPDATE config SET value='{"phase":"armed"}' WHERE key='shutdown_after_queue';
END;
CREATE TABLE IF NOT EXISTS outbox (
    job_id TEXT NOT NULL, event_key TEXT NOT NULL, payload TEXT NOT NULL,
    created REAL NOT NULL, next_at REAL NOT NULL, retries INTEGER NOT NULL DEFAULT 0,
    delivered REAL, last_error TEXT NOT NULL DEFAULT '', cancelled REAL, sending REAL,
    PRIMARY KEY (job_id, event_key)
);
'''

JOB_SQL = '''SELECT jobs.*, COALESCE(attempts.log_path, '') AS log_path,
    (SELECT count(*) FROM frames WHERE job_id=jobs.id AND verified=1) AS completed_frames,
    (SELECT avg(seconds) FROM (SELECT seconds FROM frames WHERE job_id=jobs.id AND verified=1
      AND seconds IS NOT NULL ORDER BY published_at DESC LIMIT 5)) AS seconds_per_frame
    FROM jobs LEFT JOIN attempts ON attempts.id=jobs.attempt_id'''


class JobStore:
    def __init__(self, path: Path | None = None):
        self.path = Path(path or data_dir() / 'queue.sqlite3').resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as conn:
            conn.execute('PRAGMA journal_mode=WAL')
            conn.executescript(SCHEMA)
        with self.connect(write=True) as conn:
            columns = {row['name'] for row in conn.execute('PRAGMA table_info(outbox)')}
            for name in ('cancelled', 'sending'):
                if name not in columns:
                    conn.execute(f'ALTER TABLE outbox ADD COLUMN {name} REAL')

    @contextmanager
    def connect(self, *, write=False):
        conn = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute('PRAGMA foreign_keys=ON')
            if write:
                conn.execute('BEGIN IMMEDIATE')
            yield conn
            if write:
                conn.commit()
        finally:
            conn.close()

    @staticmethod
    def prepare_spec(spec: JobSpec):
        if spec.format not in FORMATS:
            raise ValueError('请选择 PNG 或单层 OpenEXR')
        if not spec.scene or not spec.output_dir or not spec.blend_path or not spec.blender_path:
            raise ValueError('项目、Blender、场景和输出目录均为必填项')
        if any(c in '<>:"/\\|?*' or ord(c) < 32 for c in spec.output_prefix):
            raise ValueError('输出前缀包含无效字符')
        source = Path(spec.blend_path).resolve(strict=True)
        if source.suffix.lower() != '.blend' or file_digest(source) != spec.blend_sha256:
            raise ValueError('请选择已保存且未被修改的 .blend 项目')
        output = Path(spec.output_dir).resolve()
        output.mkdir(parents=True, exist_ok=True)
        return replace(spec, blend_path=str(source), output_dir=str(output),
                       blender_path=str(Path(spec.blender_path).resolve(strict=True)))

    @staticmethod
    def frame_paths(spec, names):
        frames = target_frames(spec)
        if names is None:
            return [(frame, spec.output_path(frame)) for frame in frames]
        if len(names) != len(frames) or any(not name or name in ('.', '..') or Path(name).name != name
                                          or (os.name == 'nt' and name.endswith((' ', '.')))
                                          or any(c in '<>:"/\\|?*' or ord(c) < 32 for c in name) for name in names):
            raise ValueError('保存文件中的成品名称无效')
        return [(frame, Path(spec.output_dir) / name) for frame, name in zip(frames, names)]

    def submit(self, spec: JobSpec, names=None, *, overwrite=None, resume_existing=None) -> str:
        spec = self.prepare_spec(spec)
        job_id = uuid.uuid4().hex
        paths = self.frame_paths(spec, names)
        settings = {'overwrite_output': bool(overwrite)} if overwrite is not None else {}
        if resume_existing is not None:
            settings['resume_existing'] = bool(resume_existing)
        state = queue_state(settings, names is not None)
        try:
            with self.connect(write=True) as conn:
                self.release_completed_paths(conn)
                conn.execute('INSERT INTO jobs (id, spec, created, state, settings) VALUES (?, ?, ?, ?, ?)',
                             (job_id, json.dumps(asdict(spec), ensure_ascii=False), time.time(),
                              state, json.dumps(settings)))
                conn.executemany('INSERT INTO frames (job_id, frame, path_key) VALUES (?, ?, ?)',
                                 ((job_id, frame, os.path.normcase(str(path))) for frame, path in paths))
                if names is not None:
                    conn.executemany('INSERT INTO frame_outputs VALUES (?, ?, ?)',
                                     ((job_id, frame, path.name) for frame, path in paths))
        except sqlite3.IntegrityError as exc:
            raise ValueError('输出序列已由其他任务占用，请使用不同的目录或文件名前缀') from exc
        return job_id

    @staticmethod
    def release_completed_paths(conn):
        # Older queues retained reservations for completed tasks.
        conn.execute('''UPDATE frames SET path_key=NULL WHERE path_key IS NOT NULL AND
                        job_id IN (SELECT id FROM jobs WHERE state='completed')''')

    @staticmethod
    def _job(row) -> Job:
        values = dict(row)
        spec = json.loads(values.pop('spec'))
        spec['blender_version'] = tuple(spec['blender_version'])
        return Job(spec=JobSpec(**spec), **{**values, 'settings': json.loads(values['settings'])})

    def get(self, job_id: str) -> Job:
        with self.connect() as conn:
            row = conn.execute(JOB_SQL + ' WHERE jobs.id=?', (job_id,)).fetchone()
        if row is None:
            raise ValueError('找不到渲染任务')
        return self._job(row)

    def list_jobs(self) -> list[Job]:
        with self.connect() as conn:
            return [self._job(row) for row in conn.execute(JOB_SQL + " WHERE jobs.state!='deleted' ORDER BY jobs.created")]

    def claim(self, job_id: str, *, revision=None) -> Attempt:
        attempt_id = uuid.uuid4().hex
        log = self.path.parent / 'logs' / job_id / f'{attempt_id}.log'
        with self.connect(write=True) as conn:
            changed = conn.execute('''UPDATE jobs SET state='running', attempt_id=?,
                started=coalesce(started, ?), reason='' WHERE id=? AND state='queued'
                AND (? IS NULL OR coalesce(json_extract(settings,'$.revision'),'')=?)''',
                (attempt_id, time.time(), job_id, revision, revision)).rowcount
            if not changed:
                raise ValueError('任务当前无法领取')
            conn.execute('INSERT INTO attempts (id, job_id, log_path, started_at) VALUES (?, ?, ?, ?)',
                         (attempt_id, job_id, str(log), time.time()))
        return self.get_attempt(attempt_id)

    def get_attempt(self, attempt_id: str) -> Attempt:
        with self.connect() as conn:
            row = conn.execute('SELECT * FROM attempts WHERE id=?', (attempt_id,)).fetchone()
        if row is None:
            raise ValueError('找不到渲染尝试')
        return Attempt(**dict(row))

    def history(self, job_id: str, limit=5) -> list[Attempt]:
        with self.connect() as conn:
            return [Attempt(**dict(row)) for row in conn.execute(
                'SELECT * FROM attempts WHERE job_id=? ORDER BY rowid DESC LIMIT ?', (job_id, limit))]

    def verify_project(self, job_id: str, *, attempt_id=None, exit_code=None) -> bool:
        job = self.get(job_id)
        try:
            matches = file_digest(job.spec.blend_path) == job.spec.blend_sha256
        except OSError:
            matches = False
        if not matches:
            self.set_state(job_id, 'blocked_project_changed', '项目已修改、移动或无法读取，请重新提交',
                           expected='queued' if attempt_id is None else None, attempt_id=attempt_id,
                           exit_code=exit_code, action='blocked_project_changed', revision=job.settings.get('revision', ''))
        return matches

    def request_pause(self, job_id: str) -> None:
        with self.connect(write=True) as conn:
            conn.execute('''UPDATE jobs SET pause_requested=1,
                state=CASE WHEN state='running' THEN state ELSE 'paused_manual' END
                WHERE id=? AND state IN ('queued','queued_profile','queued_output','queued_resume','running','paused_disk')''',
                (job_id,))

    def request_resume(self, job_id: str, *, require_current=False, overwrite=None) -> None:
        with self.connect(write=True) as conn:
            if conn.execute('SELECT 1 FROM task_actions WHERE job_id=?', (job_id,)).fetchone():
                raise ValueError('请等待正在处理的任务调整或删除')
            row = conn.execute('SELECT state,settings FROM jobs WHERE id=?', (job_id,)).fetchone()
            state = row['state']
            if state == 'blocked_project_changed':
                raise ValueError('原项目已改变，请用新的输出前缀重新提交')
            if state in ('paused_manual', 'paused_disk', 'failed'):
                profile = conn.execute('SELECT 1 FROM frame_outputs WHERE job_id=? LIMIT 1', (job_id,)).fetchone()
                settings = json.loads(row['settings'])
                if overwrite is not None:
                    settings['overwrite_output'] = bool(overwrite)
                if require_current:
                    settings.setdefault('resume_existing', True)
                queued = queue_state(settings, bool(profile))
                conn.execute("UPDATE jobs SET state=?, pause_requested=0, reason='', settings=? WHERE id=?",
                             (queued, json.dumps(settings), job_id))
            if state == 'failed':
                conn.execute('DELETE FROM retries WHERE job_id=?', (job_id,))
            if state == 'running':
                conn.execute('UPDATE jobs SET pause_requested=0 WHERE id=?', (job_id,))

    def pending_actions(self):
        with self.connect() as conn:
            return dict(conn.execute('SELECT job_id,kind FROM task_actions').fetchall())

    def needs_queue_upgrade(self):
        with self.connect() as conn:
            return bool(conn.execute("SELECT 1 FROM jobs WHERE state IN ('queued_profile','queued_output','queued_resume') UNION ALL "
                                     'SELECT 1 FROM task_actions LIMIT 1').fetchone())

    def promote_profiles(self):
        with self.connect(write=True) as conn:
            conn.execute("UPDATE jobs SET state='queued' WHERE state IN ('queued_profile','queued_output','queued_resume')")

    def profile_output(self, job_id):
        with self.connect() as conn:
            row = conn.execute('SELECT name FROM frame_outputs WHERE job_id=? ORDER BY frame LIMIT 1',
                               (job_id,)).fetchone()
            return row[0] if row else ''

    def request_edit(self, job_id, spec, names=None, *, overwrite=None):
        spec = self.prepare_spec(spec)
        self.frame_paths(spec, names)
        with self.connect(write=True) as conn:
            row = conn.execute(JOB_SQL + ' WHERE jobs.id=?', (job_id,)).fetchone()
            if not row or row['state'] == 'deleted':
                raise ValueError('找不到任务')
            state = row['state']
            pending = conn.execute('SELECT kind,payload FROM task_actions WHERE job_id=?', (job_id,)).fetchone()
            if pending and pending['kind'] == 'delete':
                raise ValueError('该任务正在删除')
            resume = (json.loads(pending['payload'])['resume'] if pending else
                      state in ('queued', 'queued_profile', 'queued_output', 'queued_resume', 'running', 'paused_disk')
                      and not row['pause_requested'])
            overwrite = json.loads(row['settings']).get('overwrite_output') if overwrite is None else bool(overwrite)
            payload = dict(spec=asdict(spec), names=names, resume=resume, overwrite_output=overwrite)
            if state == 'running':
                conn.execute('INSERT OR REPLACE INTO task_actions VALUES (?, ?, ?)',
                             (job_id, 'edit', json.dumps(payload, ensure_ascii=False)))
                conn.execute('UPDATE jobs SET pause_requested=1 WHERE id=?', (job_id,))
            else:
                try:
                    self._edit_job(conn, self._job(row), payload)
                except sqlite3.IntegrityError as exc:
                    raise ValueError('输出序列已由其他任务占用') from exc
                conn.execute('DELETE FROM task_actions WHERE job_id=?', (job_id,))
            conn.execute('''UPDATE config SET value='{"phase":"armed"}' WHERE key='shutdown_after_queue'
                            AND json_extract(value,'$.phase') IN ('countdown','dispatching')''')

    def request_delete(self, job_id):
        with self.connect(write=True) as conn:
            row = conn.execute('SELECT state FROM jobs WHERE id=?', (job_id,)).fetchone()
            if not row or row[0] == 'deleted':
                return
            conn.execute("INSERT OR REPLACE INTO task_actions (job_id,kind) VALUES (?, 'delete')", (job_id,))
            conn.execute('UPDATE jobs SET pause_requested=1 WHERE id=?', (job_id,))
            if row[0] != 'running':
                self._delete_job(conn, job_id)

    @staticmethod
    def _delete_job(conn, job_id):
        conn.execute("UPDATE jobs SET state='deleted' WHERE id=?", (job_id,))
        conn.execute('UPDATE frames SET path_key=NULL WHERE job_id=?', (job_id,))
        conn.execute('''UPDATE outbox SET cancelled=?,next_at=9e15 WHERE job_id=? AND delivered IS NULL
                        AND cancelled IS NULL''', (time.time(), job_id))
        if conn.execute('DELETE FROM shutdown_jobs WHERE job_id=?', (job_id,)).rowcount:
            conn.execute('''UPDATE config SET value='{"phase":"armed"}' WHERE key='shutdown_after_queue'
                            AND json_extract(value,'$.phase') IN ('countdown','dispatching')''')
        conn.execute('DELETE FROM task_actions WHERE job_id=?', (job_id,))

    def apply_task_action(self, job_id, attempt_id=None, code=None):
        with self.connect(write=True) as conn:
            action = conn.execute('SELECT * FROM task_actions WHERE job_id=?', (job_id,)).fetchone()
            if not action:
                return False
            row = conn.execute(JOB_SQL + ' WHERE jobs.id=?', (job_id,)).fetchone()
            if row['state'] == 'running' and (attempt_id is None or row['attempt_id'] != attempt_id):
                return False
            if attempt_id:
                conn.execute('UPDATE attempts SET action=?,exit_code=?,ended_at=? WHERE id=?',
                             (action['kind'], code, time.time(), attempt_id))
            if action['kind'] == 'delete':
                self._delete_job(conn, job_id)
                return True
            conn.execute('SAVEPOINT edit_task')
            try:
                self._edit_job(conn, self._job(row), json.loads(action['payload']))
            except (ValueError, OSError, sqlite3.IntegrityError) as exc:
                conn.execute('ROLLBACK TO edit_task')
                error = (ValueError('输出序列已由其他任务占用') if isinstance(exc, sqlite3.IntegrityError) else exc)
                conn.execute("UPDATE jobs SET state='paused_manual',reason=? WHERE id=?", (str(error), job_id))
            conn.execute('RELEASE edit_task')
            conn.execute('DELETE FROM task_actions WHERE job_id=?', (job_id,))
        return True

    def _edit_job(self, conn, job, payload):
        values = payload['spec']
        values['blender_version'] = tuple(values['blender_version'])
        spec = JobSpec(**values)
        names = payload['names']
        paths = self.frame_paths(spec, names)
        self.release_completed_paths(conn)
        same_source = (job.spec.blend_path, job.spec.blend_sha256, job.spec.scene, job.spec.format,
                       job.spec.blender_path, job.spec.blender_version) == (
                       spec.blend_path, spec.blend_sha256, spec.scene, spec.format, spec.blender_path, spec.blender_version)
        old = {row['frame']: row for row in conn.execute('''SELECT frames.*,frame_outputs.name FROM frames
                LEFT JOIN frame_outputs USING(job_id,frame) WHERE frames.job_id=?''', (job.id,))}
        old_keys = {frame: os.path.normcase(str(Path(job.spec.output_dir) / row['name']
                    if row['name'] else job.spec.output_path(frame))) for frame, row in old.items()}
        overlaps_old_output = not same_source and bool(set(old_keys.values()).intersection(
            os.path.normcase(str(path)) for _, path in paths))
        frames = []
        for frame, path in paths:
            key = os.path.normcase(str(path))
            prev = old.get(frame)
            if not same_source or old_keys.get(frame) != key:
                prev = None
            evidence = (tuple(prev[name] for name in ('digest','intent','intent_attempt','previously_published',
                                                        'verified','seconds','published_at')) if prev else
                        (None, None, None, 0, 0, None, None))
            frames.append((job.id, frame, key, *evidence))
        conn.execute('DELETE FROM frames WHERE job_id=?', (job.id,))
        conn.executemany('''INSERT INTO frames (job_id,frame,path_key,digest,intent,intent_attempt,
                         previously_published,verified,seconds,published_at) VALUES (?,?,?,?,?,?,?,?,?,?)''', frames)
        if names is not None:
            conn.executemany('INSERT INTO frame_outputs VALUES (?, ?, ?)',
                             ((job.id, frame, path.name) for frame, path in paths))
        settings = {'revision': uuid.uuid4().hex}
        if payload.get('overwrite_output') is not None:
            settings['overwrite_output'] = payload['overwrite_output']
        if 'resume_existing' in job.settings:
            settings['resume_existing'] = job.settings['resume_existing']
        if overlaps_old_output:
            settings['resume_existing'] = False
        queued = queue_state(settings, names is not None)
        state = queued if payload['resume'] else 'paused_manual'
        conn.execute('''UPDATE jobs SET spec=?,state=?,pause_requested=?,settings=?,engine=?,current_frame=NULL,
                     reason='' WHERE id=?''', (json.dumps(asdict(spec), ensure_ascii=False), state,
                     int(state == 'paused_manual'), json.dumps(settings),
                     job.engine if same_source else None, job.id))
        conn.execute('DELETE FROM retries WHERE job_id=?', (job.id,))

    def set_state(self, job_id: str, state: str, reason='', *, attempt_id=None, action='',
                  exit_code=None, settings=None, event=None, retry=None, expected=None, revision=None) -> bool:
        with self.connect(write=True) as conn:
            job = conn.execute(JOB_SQL + ' WHERE jobs.id=?', (job_id,)).fetchone()
            if (attempt_id is not None and (job['attempt_id'] != attempt_id or job['state'] != 'running')) or (
                    expected is not None and job['state'] != expected) or (
                    revision is not None and json.loads(job['settings']).get('revision', '') != revision):
                return False
            if state in ('queued', 'paused_disk') and job['pause_requested']:
                state, event = 'paused_manual', None
            conn.execute('''UPDATE jobs SET state=?, reason=?, settings=coalesce(?, settings)
                WHERE id=?''', (state, reason, json.dumps(settings) if settings is not None else None, job_id))
            if attempt_id:
                conn.execute('UPDATE attempts SET action=?, exit_code=?, ended_at=? WHERE id=?',
                             (action, exit_code, time.time(), attempt_id))
            if retry is not None:
                frame, count, original = retry
                conn.execute('INSERT OR REPLACE INTO retries VALUES (?, ?, ?, ?)',
                             (job_id, str(frame), count, original))
            if event:
                self.insert_notification(conn, job, f'{event}-{uuid.uuid4().hex}', state, reason)
        return True

    def retry_counts(self, job_id: str, frame: int | None) -> tuple[int, int]:
        with self.connect() as conn:
            row = conn.execute('SELECT count, original FROM retries WHERE job_id=? AND frame_key=?',
                               (job_id, str(frame))).fetchone()
        return tuple(row) if row else (0, 0)

    def complete(self, job_id: str, attempt_id=None, exit_code=None, *, revision=None) -> bool:
        with self.connect(write=True) as conn:
            job = conn.execute(JOB_SQL + ' WHERE jobs.id=?', (job_id,)).fetchone()
            expected = 'running' if attempt_id else 'queued'
            if job['state'] != expected or (attempt_id and job['attempt_id'] != attempt_id):
                return False
            settings = json.loads(job['settings'])
            if revision is not None and settings.get('revision', '') != revision:
                return False
            if conn.execute('SELECT 1 FROM frames WHERE job_id=? AND verified=0', (job_id,)).fetchone():
                return False
            if attempt_id:
                conn.execute('UPDATE attempts SET exit_code=?, action=?, ended_at=? WHERE id=?',
                             (exit_code, 'completed', time.time(), attempt_id))
            conn.execute("UPDATE jobs SET state='completed', reason='', pause_requested=0 WHERE id=?", (job_id,))
            conn.execute('UPDATE frames SET path_key=NULL WHERE job_id=?', (job_id,))
            completion_id = settings.get('revision')
            self.insert_notification(conn, job, f'completed-{completion_id}' if completion_id else 'completed', 'completed', '')
        return True

    @staticmethod
    def insert_notification(conn, job, key, state, reason):
        config = conn.execute("SELECT value FROM config WHERE key='smtp'").fetchone()
        if not config or not json.loads(config[0]).get('enabled'):
            return
        now = time.time()
        payload = {'spec': json.loads(job['spec']), 'state': state, 'reason': reason,
                   'frame': job['current_frame'], 'log': job['log_path'],
                   'seconds': now - (job['started'] or now)}
        conn.execute('''INSERT OR IGNORE INTO outbox (job_id,event_key,payload,created,next_at)
            VALUES (?, ?, ?, ?, ?)''', (job['id'], key, json.dumps(payload, ensure_ascii=False), now, now))

    def mark_published(self, attempt_id, frame, digest, seconds):
        with self.connect(write=True) as conn:
            published = conn.execute('''UPDATE frames SET digest=?, intent=NULL, intent_attempt=NULL,
                previously_published=1, verified=1, seconds=?, published_at=? WHERE frame=? AND intent=? AND job_id=(
                SELECT id FROM jobs WHERE attempt_id=? AND state='running')''',
                (digest, seconds, time.time(), frame, digest, attempt_id)).rowcount
            if published:
                conn.execute('UPDATE attempts SET last_published=? WHERE id=?', (frame, attempt_id))

    def get_config(self, key, default=None):
        with self.connect() as conn:
            row = conn.execute('SELECT value FROM config WHERE key=?', (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def set_config(self, key, value):
        with self.connect(write=True) as conn:
            conn.execute('INSERT OR REPLACE INTO config VALUES (?, ?)', (key, json.dumps(value)))


def queue_state(settings, has_profile):
    if 'resume_existing' in settings:
        return 'queued_resume'
    if 'overwrite_output' in settings:
        return 'queued_output'
    return 'queued_profile' if has_profile else 'queued'
