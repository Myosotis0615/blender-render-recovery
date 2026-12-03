import errno
import json
import os
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path

from .frames import pending_frames, publish_frame
from .model import Attempt, Job
from .protocol import worker_args
from .recovery_policy import CrashContext, classify_error, decide_recovery
from .store import JobStore
from .windows_process import start_owned_worker, stop_stale_worker

DEFAULT_RESERVE = 512 * 1024**2


@dataclass
class Running:
    attempt: Attempt
    handle: object
    parallel: bool


class Manager:
    def __init__(self, store: JobStore, worker_path: Path, worker_factory=None):
        self.store = store
        self.worker_path = worker_path.resolve()
        self.worker_factory = worker_factory
        self.active: dict[str, Running] = {}

    def recover_interrupted(self):
        for job in self.store.list_jobs():
            if job.state == 'running':
                stop_stale_worker(job.attempt_id)
                clear_staging(self.store.get_attempt(job.attempt_id), job)
                settings = {**job.settings}
                settings.setdefault('resume_existing', True)
                self.store.set_state(job.id, 'queued', '管理程序重启', attempt_id=job.attempt_id,
                                     action='manager_interrupted', settings=settings)

    def close(self):
        for running in self.active.values():
            running.handle.close()
        self.active.clear()

    @staticmethod
    def disk_free(job: Job):
        try:
            output = Path(job.spec.output_dir)
            probe = next(path for path in (output, *output.parents) if path.exists())
            return shutil.disk_usage(probe).free
        except (OSError, StopIteration):
            return 0

    def disk_ready(self, job: Job):
        return self.disk_free(job) >= DEFAULT_RESERVE

    def disk_pause(self, job, *, attempt_id=None, exit_code=None, hard_error=False,
                   reason='输出卷不可用或剩余空间少于 512 MiB'):
        threshold = max(DEFAULT_RESERVE, self.disk_free(job) + DEFAULT_RESERVE) if hard_error else DEFAULT_RESERVE
        self.store.set_state(job.id, 'paused_disk', reason, expected='queued' if not attempt_id else None,
                             attempt_id=attempt_id, action='wait_for_disk', exit_code=exit_code,
                             settings={**job.settings, 'exclusive': False, 'disk_resume_free': threshold},
                             event='paused_disk', revision=job.settings.get('revision', ''))

    def set_command(self, attempt_id, command):
        with self.store.connect(write=True) as conn:
            conn.execute("UPDATE attempts SET command=? WHERE id=? AND command=''", (command, attempt_id))

    def try_start(self, job):
        if not self.store.verify_project(job.id):
            return
        try:
            if not pending_frames(self.store, job.id) and self.store.complete(job.id, revision=job.settings.get('revision', '')):
                return
            if not self.disk_ready(job):
                self.disk_pause(job)
                return
            output = Path(job.spec.output_dir)
            output.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=output, prefix='.brr-write-check-'):
                pass
        except (OSError, StopIteration) as exc:
            if isinstance(exc, OSError) and disk_error(exc):
                self.disk_pause(job, reason=str(exc), hard_error=True)
            else:
                self.store.set_state(job.id, 'failed', f'无法访问输出目录：{exc}',
                                     expected='queued', event='failed', revision=job.settings.get('revision', ''))
            return
        try:
            attempt = self.store.claim(job.id, revision=job.settings.get('revision', ''))
        except ValueError:
            return
        argv = worker_args(job.spec, self.worker_path, self.store.path, attempt.id)
        try:
            if self.worker_factory:
                handle = self.worker_factory(argv, Path(attempt.log_path))
            else:
                handle = start_owned_worker(argv, Path(attempt.log_path), attempt.id)
        except OSError as exc:
            self.store.set_state(job.id, 'failed', f'启动 Blender 失败：{exc}', attempt_id=attempt.id,
                                 action='pause_failed', event='failed')
            return
        if self.active:
            for running in self.active.values():
                running.parallel = True
        self.active[job.id] = Running(attempt, handle, bool(self.active))

    def publish_events(self, running):
        attempt_id = running.attempt.id
        with self.store.connect() as conn:
            rows = list(conn.execute('''SELECT id,payload FROM events WHERE attempt_id=?
                AND type='frame_staged' AND ack=0 ORDER BY id''', (attempt_id,)))
        if not rows:
            return
        job = self.store.get(running.attempt.job_id)
        for row in rows:
            payload = json.loads(row['payload'])
            ack, kind, message = 1, '', ''
            try:
                publish_frame(self.store, attempt_id, payload['frame'], Path(payload['path']), payload['seconds'])
                if self.store.get(job.id).completed_frames < self.frame_count(job) and not self.disk_ready(job):
                    self.set_command(attempt_id, 'disk')
            except (OSError, ValueError) as exc:
                ack, message = -1, str(exc)
                if isinstance(exc, OSError) and disk_error(exc):
                    kind = 'disk'
                elif isinstance(exc, FileExistsError) or '输出已被占用' in message:
                    kind = 'output_conflict'
                else:
                    kind = 'publish'
            with self.store.connect(write=True) as conn:
                if kind:
                    conn.execute('UPDATE attempts SET error=?,error_kind=? WHERE id=?', (message, kind, attempt_id))
                conn.execute('UPDATE events SET ack=? WHERE id=?', (ack, row['id']))

    @staticmethod
    def frame_count(job):
        spec = job.spec
        return (spec.frame_end - spec.frame_start) // spec.frame_step + 1

    def finish(self, running, code):
        attempt = self.store.get_attempt(running.attempt.id)
        job = self.store.get(attempt.job_id)
        clear_staging(attempt, job)
        if self.store.apply_task_action(job.id, attempt.id, code):
            return
        arguments = {'attempt_id': attempt.id, 'exit_code': code}
        if not attempt.error and job.completed_frames == self.frame_count(job):
            if not pending_frames(self.store, job.id) and self.store.complete(job.id, attempt.id, code):
                return
        if job.pause_requested:
            self.store.set_state(job.id, 'paused_manual', '已手动暂停', action='paused_manual',
                                 settings={**job.settings, 'exclusive': False}, **arguments)
            return
        if attempt.error_kind == 'project':
            self.store.set_state(job.id, 'blocked_project_changed', '项目已发生变化，请重新提交',
                                 action='blocked_project_changed', **arguments)
            return
        if not self.store.verify_project(job.id, **arguments):
            return
        if not attempt.error and code == 0 and attempt.command in ('yield', 'manual'):
            self.store.set_state(job.id, 'queued', '已在帧边界让出资源', action=attempt.command, **arguments)
            return

        log = read_tail(Path(attempt.log_path))
        reason = attempt.error_kind
        if reason not in ('configuration', 'disk', 'output_conflict'):
            reason = classify_error(attempt.error + '\n' + log)
        hard_disk_error = reason == 'disk'
        if attempt.command == 'disk' or (reason == 'unknown' and not self.disk_ready(job)):
            reason = 'disk'
        count, original = self.store.retry_counts(job.id, attempt.frame)
        retry_limit = self.store.get_config('retry_limit')
        action = decide_recovery(CrashContext(attempt.engine, attempt.frame, reason, job.settings,
                                              count, original, running.parallel, bool(attempt.persistent),
                                              job.spec.allow_cpu_fallback, retry_limit))
        if action != 'wait_for_disk' and not self.store.get_config('auto_retry', True):
            action = 'pause_failed'
        error = attempt.error or log_summary(log) or f'Blender 提前退出，退出码 {code}'
        error_kind = attempt.error_kind or ('load' if not attempt.engine else 'render')
        if error_kind == 'load' and not attempt.error:
            error = f'Blender 加载或初始化失败：{error}'
        if action == 'wait_for_disk':
            self.disk_pause(job, reason=error, hard_error=hard_disk_error, **arguments)
            return
        settings = dict(job.settings)
        if action == 'run_alone':
            settings['exclusive'] = True
        elif action in ('disable_persistent_data', 'use_cpu'):
            settings[action] = True
        state = 'failed' if action == 'pause_failed' else 'queued'
        if state == 'failed':
            settings['exclusive'] = False
        with self.store.connect(write=True) as conn:
            conn.execute("UPDATE attempts SET error=?, error_kind=? WHERE id=? AND error=''",
                         (error, error_kind, attempt.id))
        self.store.set_state(job.id, state, error, action=action, settings=settings,
                             event='failed' if state == 'failed' else None,
                             retry=(attempt.frame, count + 1, original + (action == 'retry_original')), **arguments)

    def tick(self) -> None:
        actions = self.store.pending_actions()
        for job_id, running in list(self.active.items()):
            deleting = actions.get(job_id) == 'delete'
            if deleting:
                # Every unfinished image is still in the job's private staging directory.
                running.handle.terminate()
            else:
                self.publish_events(running)
            code = running.handle.poll()
            if code is None:
                continue
            # The process can exit after the first event read and before poll().
            if not deleting:
                self.publish_events(running)
            running.handle.close()
            del self.active[job_id]
            self.finish(running, code)

        for job_id in self.store.pending_actions():
            if job_id not in self.active:
                self.store.apply_task_action(job_id)
        self.store.promote_profiles()
        jobs = self.store.list_jobs()
        for job in jobs:
            if job.state == 'paused_disk' and self.disk_free(job) >= job.settings.get('disk_resume_free', DEFAULT_RESERVE):
                self.store.set_state(job.id, 'queued', expected='paused_disk',
                                     settings={**job.settings, 'disk_resume_free': DEFAULT_RESERVE},
                                     revision=job.settings.get('revision', ''))
        jobs = self.store.list_jobs()
        queued = [job for job in jobs if job.state == 'queued']
        exclusive = next((job for job in jobs if job.state in ('running', 'queued')
                          and job.settings.get('exclusive')), None)
        if exclusive:
            for job_id, running in self.active.items():
                if job_id != exclusive.id:
                    self.set_command(running.attempt.id, 'yield')
            if not self.active:
                self.try_start(exclusive)
            return
        available = max(1, min(16, int(self.store.get_config('concurrency', 1)))) - len(self.active)
        for job in queued:
            if available <= 0:
                break
            self.try_start(job)
            available -= job.id in self.active


def disk_error(error):
    return error.errno in (errno.ENOSPC, errno.EDQUOT) or getattr(error, 'winerror', None) in (39, 112)


def clear_staging(attempt, job):
    private = Path(job.spec.output_dir) / '.blender-render-recovery'
    stage = attempt.stage_dir(job.spec)
    try:
        if any(path.is_symlink() or path.is_junction() for path in (private, stage.parent, stage)):
            return
        for image in stage.glob('frame_*'):
            if image.suffix in ('.png', '.exr') and image.is_file() and not image.is_symlink():
                image.unlink()
        for directory in (stage, stage.parent, private):
            directory.rmdir()
    except OSError:
        pass


def read_tail(path):
    try:
        with path.open('rb') as log:
            log.seek(max(0, os.fstat(log.fileno()).st_size - 32768))
            return log.read().decode('utf-8', errors='replace')
    except OSError:
        return ''


def log_summary(log):
    lines = [line.strip() for line in log.splitlines() if line.strip() and line.strip() != 'Blender quit']
    matching = [line for line in lines if classify_error(line) != 'unknown' or 'error' in line.lower()]
    return '\n'.join((matching or lines)[-4:])[-1500:]
