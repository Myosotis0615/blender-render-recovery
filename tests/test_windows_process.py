import os
import subprocess
import sys
import time

import pytest

from render_recovery.windows_process import manager_lock, stop_stale_worker

pytestmark = pytest.mark.skipif(os.name != 'nt', reason='Windows Job Objects')


def test_manager_exit_reaps_children(tmp_path):
    import ctypes as c

    ready = tmp_path / 'ready'
    marker = tmp_path / 'escaped'
    owner_code = '''
import sys, time
from pathlib import Path
from render_recovery.windows_process import manager_lock, start_owned_worker
root = Path(sys.argv[1])
with manager_lock(root / 'manager.lock') as locked:
    assert locked
    work = "import time, pathlib, sys; time.sleep(3); pathlib.Path(sys.argv[1]).touch()"
    child = start_owned_worker([sys.executable, '-c', work, str(root / 'escaped')], root / 'child.log', 'test-reaper')
    (root / 'ready').write_text(str(child.pid))
    time.sleep(30)
'''
    owner = subprocess.Popen([sys.executable, '-c', owner_code, str(tmp_path)])
    handle = None
    try:
        deadline = time.monotonic() + 5
        pid = ''
        while not pid:
            assert owner.poll() is None and time.monotonic() < deadline
            time.sleep(.03)
            if ready.exists():
                pid = ready.read_text()
        kernel = c.WinDLL('kernel32', use_last_error=True)
        kernel.OpenProcess.restype = c.c_void_p
        kernel.WaitForSingleObject.argtypes = [c.c_void_p, c.c_ulong]
        kernel.CloseHandle.argtypes = [c.c_void_p]
        handle = kernel.OpenProcess(0x100000, False, int(pid))
        assert handle
        with manager_lock(tmp_path / 'manager.lock') as locked:
            assert not locked
        owner.kill()
        owner.wait(timeout=5)
        assert kernel.WaitForSingleObject(handle, 5000) == 0
        with manager_lock(tmp_path / 'manager.lock') as locked:
            assert locked
            stop_stale_worker('test-reaper')
        assert not marker.exists()
    finally:
        if handle:
            kernel.CloseHandle(handle)
        if owner.poll() is None:
            owner.kill()
        owner.wait(timeout=5)
