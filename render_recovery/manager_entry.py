import argparse
import json
import logging
import os
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from datetime import UTC, datetime
from pathlib import Path
from threading import Event

from .manager import Manager
from .model import SHUTDOWN_ACTIVE
from .notifications import SmtpConfig, deliver_due_notifications, recover_outbox
from .power import ShutdownMonitor, read_status, shutdown_status
from .store import JobStore
from .windows_process import manager_lock, process_running


def manager_alive(store, *, confirm_process=False):
    heartbeat = store.get_config('heartbeat', {})
    return time.time() - heartbeat.get('time', 0) < 15 and (
        not confirm_process or process_running(heartbeat.get('pid')))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='Blender Render Recovery background manager')
    parser.add_argument('command', choices=['run', 'status', 'stop'], nargs='?', default='run')
    parser.add_argument('--db', type=Path)
    parser.add_argument('--upgrade-for-shutdown', action='store_true')
    parser.add_argument('--upgrade-for-queue', action='store_true')
    args = parser.parse_args(argv)
    store = JobStore(args.db)
    if args.command == 'status':
        alive = manager_alive(store)
        if sys.stdout is not None:
            print('running' if alive else 'stopped')
        return 0 if alive else 1
    if args.command == 'stop':
        store.set_config('stop_token', uuid.uuid4().hex)
        return 0

    logging.basicConfig(filename=store.path.parent / 'manager.log', encoding='utf-8',
                        level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    if args.upgrade_for_shutdown or args.upgrade_for_queue:
        return run_after_older_manager(store, require_queue=args.upgrade_for_queue)
    with manager_lock(store.path.parent / 'manager.lock') as locked:
        if not locked:
            return 0
        return run_manager(store, store.get_config('stop_token'))


def run_after_older_manager(store, *, require_queue=False):
    def upgrade_needed():
        return require_queue or shutdown_status(store)['phase'] in SHUTDOWN_ACTIVE

    # A 1.1 manager started by its own upgrader can still hold upgrade.lock.
    upgrade_lock = 'queue-upgrade.lock' if require_queue else 'upgrade.lock'
    with ExitStack() as owner, ExitStack() as handoff:
        if not handoff.enter_context(manager_lock(store.path.parent / upgrade_lock)):
            return 0
        stop_token = store.get_config('stop_token')
        stop_requested = False
        while upgrade_needed() or stop_requested:
            if store.get_config('stop_token') != stop_token:
                return 0
            with ExitStack() as candidate:
                if candidate.enter_context(manager_lock(store.path.parent / 'manager.lock')):
                    owner.enter_context(candidate.pop_all())
                    break
            heartbeat = store.get_config('heartbeat', {})
            if heartbeat.get('resume_and_outbox_supported' if require_queue else 'shutdown_supported'):
                return 0
            if not stop_requested and heartbeat.get('pid') and manager_alive(store):
                with store.connect(write=True) as conn:
                    row = conn.execute("SELECT value FROM config WHERE key='stop_token'").fetchone()
                    if ((json.loads(row[0]) if row else None) != stop_token or
                            (not require_queue and read_status(conn)['phase'] not in SHUTDOWN_ACTIVE)):
                        return 0
                    # Queue operations require new semantics. Restart the old manager via its
                    # existing stop signal and let recovery retain every published frame.
                    busy = not require_queue and conn.execute(
                        "SELECT 1 FROM jobs WHERE state IN ('running','queued') LIMIT 1").fetchone()
                    if not busy:
                        stop_token = uuid.uuid4().hex
                        conn.execute('INSERT OR REPLACE INTO config VALUES (?, ?)',
                                     ('stop_token', json.dumps(stop_token)))
                        stop_requested = True
            time.sleep(1)
        else:
            return 0
        # Drop the handoff mutex while keeping exclusive ownership of the manager.
        handoff.close()
        return run_manager(store, stop_token)


def run_manager(store, stop_token):
    if store.get_config('stop_token') != stop_token:
        return 0
    worker = (Path(sys.executable).parent / 'worker' / 'render_recovery' / 'blender_worker.py'
              if getattr(sys, 'frozen', False) else Path(__file__).with_name('blender_worker.py'))
    manager = Manager(store, worker)
    power = ShutdownMonitor(store)
    mail_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix='smtp')
    stop_mail = Event()
    future = None
    last_heartbeat, last_mail = 0, 0
    try:
        if not worker.is_file():
            raise FileNotFoundError(worker)
        manager.recover_interrupted()
        recover_outbox(store)
        logging.info('Manager started (PID %s)', os.getpid())
        while stop_token == store.get_config('stop_token'):
            now = time.monotonic()
            if now - last_heartbeat >= 2:
                store.set_config('heartbeat', {'pid': os.getpid(), 'time': time.time(), 'shutdown_supported': True,
                                               'queue_edit_supported': True, 'existing_output_supported': True,
                                               'retry_control_supported': True, 'resume_and_outbox_supported': True})
                last_heartbeat = now
            manager.tick()
            if future is not None and future.done():
                try:
                    future.result()
                except Exception:
                    logging.exception('SMTP delivery loop failed')
                future = None
            if future is None and now - last_mail >= 3:
                last_mail = now
                smtp = store.get_config('smtp')
                if smtp and smtp.get('enabled') and store.get_config('smtp_online', True):
                    future = mail_worker.submit(deliver_due_notifications, store, SmtpConfig(**smtp), datetime.now(UTC),
                                                stop_mail)
            power.tick(time.monotonic())
            time.sleep(.3 if manager.active else .75)
    except Exception:
        logging.exception('Manager stopped unexpectedly')
        return 2
    finally:
        manager.close()
        store.set_config('heartbeat', {})
        stop_mail.set()
        mail_worker.shutdown(wait=True, cancel_futures=True)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
