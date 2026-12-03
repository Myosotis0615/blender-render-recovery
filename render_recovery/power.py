import json
import logging
import subprocess
import time

from .model import SHUTDOWN_ACTIVE, SHUTDOWN_KEY
from .windows_logon import NO_WINDOW, system_exe

SHUTDOWN_DELAY = 60


def shutdown_status(store):
    return store.get_config(SHUTDOWN_KEY, {'phase': 'off'})


def read_status(conn):
    row = conn.execute('SELECT value FROM config WHERE key=?', (SHUTDOWN_KEY,)).fetchone()
    return json.loads(row[0]) if row else {'phase': 'off'}


def write_status(conn, phase, **fields):
    conn.execute('INSERT OR REPLACE INTO config VALUES (?, ?)',
                 (SHUTDOWN_KEY, json.dumps({'phase': phase, **fields}, ensure_ascii=False)))


def arm_shutdown(store):
    with store.connect(write=True) as conn:
        if read_status(conn)['phase'] in SHUTDOWN_ACTIVE:
            return False
        conn.execute('DELETE FROM shutdown_jobs')
        conn.execute("INSERT INTO shutdown_jobs SELECT id FROM jobs "
                     "WHERE state IN ('queued','queued_profile','queued_output','queued_resume','running','paused_disk')")
        write_status(conn, 'armed')
        return True


def cancel_shutdown(store):
    with store.connect(write=True) as conn:
        if read_status(conn)['phase'] not in SHUTDOWN_ACTIVE:
            return False
        write_status(conn, 'off')
        conn.execute('DELETE FROM shutdown_jobs')
        return True


def request_windows_shutdown():
    # A positive Windows timeout implies forced application closure. The manager owns the countdown.
    subprocess.run([system_exe('shutdown'), '/s', '/t', '0'], creationflags=NO_WINDOW,
                   check=True, capture_output=True, timeout=5)


class ShutdownMonitor:
    def __init__(self, store, shutdown=request_windows_shutdown):
        self.store = store
        self.shutdown = shutdown
        self.expires = None
        if shutdown_status(store)['phase'] == 'dispatching':
            with store.connect(write=True) as conn:
                if read_status(conn)['phase'] == 'dispatching':
                    write_status(conn, 'error', message='后台在提交关机请求时中断，请确认电脑状态后重新启用')
                    conn.execute('DELETE FROM shutdown_jobs')

    def tick(self, now):
        if shutdown_status(self.store)['phase'] not in SHUTDOWN_ACTIVE:
            self.expires = None
            return
        with self.store.connect(write=True) as conn:
            state = read_status(conn)['phase']
            if state not in SHUTDOWN_ACTIVE:
                self.expires = None
                return
            ready = conn.execute('''SELECT EXISTS(SELECT 1 FROM shutdown_jobs)
                AND NOT EXISTS(SELECT 1 FROM shutdown_jobs JOIN jobs ON jobs.id=shutdown_jobs.job_id
                               WHERE jobs.state!='completed')
                AND NOT EXISTS(SELECT 1 FROM task_actions)
                AND NOT EXISTS(SELECT 1 FROM jobs WHERE state IN ('queued','queued_profile','queued_output','queued_resume','running'))''').fetchone()[0]
            if not ready:
                self.expires = None
                if state == 'countdown':
                    write_status(conn, 'armed')
                return
            if state != 'countdown' or self.expires is None:
                self.expires = now + SHUTDOWN_DELAY
                write_status(conn, 'countdown', deadline=time.time() + SHUTDOWN_DELAY)
                return
            if now < self.expires:
                return
            write_status(conn, 'dispatching')
        self.expires = None
        self.dispatch()

    def dispatch(self):
        # A submission or cancellation can revoke dispatch until the final write lock is acquired.
        # Persist dispatching first so a crash after the external call cannot repeat it on restart.
        with self.store.connect(write=True) as conn:
            if read_status(conn)['phase'] != 'dispatching':
                return
            try:
                self.shutdown()
            except (OSError, subprocess.SubprocessError) as exc:
                logging.exception('Could not request Windows shutdown')
                detail = getattr(exc, 'stderr', b'') or b''
                write_status(conn, 'error', message=detail.decode('oem', errors='replace').strip() or str(exc))
            else:
                write_status(conn, 'requested')
            conn.execute('DELETE FROM shutdown_jobs')


def windows_restart_on_blue_screen():
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r'SYSTEM\CurrentControlSet\Control\CrashControl') as key:
            value, value_type = winreg.QueryValueEx(key, 'AutoReboot')
            return bool(value) if value_type == winreg.REG_DWORD else None
    except OSError:
        return None
