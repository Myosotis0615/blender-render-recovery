import ctypes as c
import os
import subprocess
import sys
import time
from contextlib import contextmanager
from ctypes import wintypes as w
from pathlib import Path


@contextmanager
def manager_lock(path: Path):
    import msvcrt

    with path.open('a+b') as file:
        file.seek(0)
        try:
            msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            yield False
            return
        try:
            yield True
        finally:
            file.seek(0)
            msvcrt.locking(file.fileno(), msvcrt.LK_UNLCK, 1)


class BasicLimits(c.Structure):
    _fields_ = [('process_time', c.c_longlong), ('job_time', c.c_longlong), ('flags', w.DWORD),
                ('min_working_set', c.c_size_t), ('max_working_set', c.c_size_t),
                ('active_process_limit', w.DWORD), ('affinity', c.c_size_t),
                ('priority', w.DWORD), ('scheduling_class', w.DWORD)]


class ExtendedLimits(c.Structure):
    _fields_ = [('basic', BasicLimits), ('io_counters', c.c_ulonglong * 6),
                ('process_memory', c.c_size_t), ('job_memory', c.c_size_t),
                ('peak_process_memory', c.c_size_t), ('peak_job_memory', c.c_size_t)]


class BasicAccounting(c.Structure):
    _fields_ = [('times', c.c_longlong * 4), ('page_faults', w.DWORD), ('total_processes', w.DWORD),
                ('active_processes', w.DWORD), ('terminated_processes', w.DWORD)]


class StartupInfo(c.Structure):
    _fields_ = [('cb', w.DWORD), ('reserved', w.LPWSTR), ('desktop', w.LPWSTR), ('title', w.LPWSTR),
                ('x', w.DWORD), ('y', w.DWORD), ('x_size', w.DWORD), ('y_size', w.DWORD),
                ('x_count_chars', w.DWORD), ('y_count_chars', w.DWORD), ('fill_attribute', w.DWORD),
                ('flags', w.DWORD), ('show_window', w.WORD), ('reserved_size', w.WORD),
                ('reserved_data', c.c_void_p), ('stdin', w.HANDLE), ('stdout', w.HANDLE), ('stderr', w.HANDLE)]


class StartupInfoEx(c.Structure):
    _fields_ = [('startup', StartupInfo), ('attributes', c.c_void_p)]


class ProcessInfo(c.Structure):
    _fields_ = [('process', w.HANDLE), ('thread', w.HANDLE), ('process_id', w.DWORD), ('thread_id', w.DWORD)]


if os.name == 'nt':
    kernel = c.WinDLL('kernel32', use_last_error=True)

    def bind(name, result, *args):
        function = getattr(kernel, name)
        function.restype, function.argtypes = result, args
        return function

    create_job = bind('CreateJobObjectW', w.HANDLE, c.c_void_p, w.LPCWSTR)
    open_job = bind('OpenJobObjectW', w.HANDLE, w.DWORD, w.BOOL, w.LPCWSTR)
    open_process = bind('OpenProcess', w.HANDLE, w.DWORD, w.BOOL, w.DWORD)
    close_handle = bind('CloseHandle', w.BOOL, w.HANDLE)
    set_job_info = bind('SetInformationJobObject', w.BOOL, w.HANDLE, c.c_int, c.c_void_p, w.DWORD)
    get_job_info = bind('QueryInformationJobObject', w.BOOL, w.HANDLE, c.c_int, c.c_void_p, w.DWORD, c.c_void_p)
    terminate_job = bind('TerminateJobObject', w.BOOL, w.HANDLE, w.UINT)
    init_attributes = bind('InitializeProcThreadAttributeList', w.BOOL,
                           c.c_void_p, w.DWORD, w.DWORD, c.POINTER(c.c_size_t))
    update_attributes = bind('UpdateProcThreadAttribute', w.BOOL, c.c_void_p, w.DWORD,
                             c.c_size_t, c.c_void_p, c.c_size_t, c.c_void_p, c.c_void_p)
    delete_attributes = bind('DeleteProcThreadAttributeList', None, c.c_void_p)
    create_process = bind('CreateProcessW', w.BOOL, w.LPCWSTR, w.LPWSTR, c.c_void_p, c.c_void_p,
                          w.BOOL, w.DWORD, c.c_void_p, w.LPCWSTR, c.POINTER(StartupInfoEx), c.POINTER(ProcessInfo))
    wait_for_process = bind('WaitForSingleObject', w.DWORD, w.HANDLE, w.DWORD)
    get_exit_code = bind('GetExitCodeProcess', w.BOOL, w.HANDLE, c.POINTER(w.DWORD))
    dll_directory = bind('SetDllDirectoryW', w.BOOL, w.LPCWSTR)


def process_running(pid):
    if not pid:
        return False
    handle = open_process(0x00100000, False, pid)  # SYNCHRONIZE
    if not handle:
        return c.get_last_error() == 5  # Access denied: rely on the recent heartbeat.
    try:
        return wait_for_process(handle, 0) == 258  # WAIT_TIMEOUT
    finally:
        close_handle(handle)


def checked(result):
    if not result:
        raise c.WinError(c.get_last_error())
    return result


def job_name(attempt_id):
    return f'Global\\BlenderRenderRecovery-{attempt_id}' if attempt_id else None


class WorkerHandle:
    def __init__(self, job, process, pid):
        self.job, self.process, self.pid = job, process, pid

    def poll(self):
        state = wait_for_process(self.process, 0)
        if state == 258:  # WAIT_TIMEOUT
            return None
        if state != 0:  # WAIT_OBJECT_0
            raise c.WinError(c.get_last_error())
        code = w.DWORD()
        checked(get_exit_code(self.process, c.byref(code)))
        return code.value

    def close(self):
        if self.job:
            close_handle(self.job)
            self.job = None
        if self.process:
            close_handle(self.process)
            self.process = None

    def terminate(self):
        if self.poll() is None:
            checked(terminate_job(self.job, 1))


def start_owned_worker(argv: list[str], log_path: Path, attempt_id=None) -> WorkerHandle:
    import msvcrt

    log_path.parent.mkdir(parents=True, exist_ok=True)
    job = checked(create_job(None, job_name(attempt_id)))
    try:
        limits = ExtendedLimits()
        limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        checked(set_job_info(job, 9, c.byref(limits), c.sizeof(limits)))
        size = c.c_size_t()
        init_attributes(None, 2, 0, c.byref(size))
        attributes = c.create_string_buffer(size.value)
        checked(init_attributes(attributes, 2, 0, c.byref(size)))
        try:
            with log_path.open('ab', buffering=0) as log, open(os.devnull, 'rb', buffering=0) as null:
                stdin = msvcrt.get_osfhandle(null.fileno())
                stdout = msvcrt.get_osfhandle(log.fileno())
                os.set_handle_inheritable(stdin, True)
                os.set_handle_inheritable(stdout, True)
                handles = (w.HANDLE * 2)(stdin, stdout)
                jobs = (w.HANDLE * 1)(job)
                checked(update_attributes(attributes, 0, 0x20002, handles, c.sizeof(handles), None, None))
                checked(update_attributes(attributes, 0, 0x2000D, jobs, c.sizeof(jobs), None, None))
                startup = StartupInfoEx()
                startup.startup.cb = c.sizeof(startup)
                startup.startup.flags = 0x100  # STARTF_USESTDHANDLES
                startup.startup.stdin, startup.startup.stdout, startup.startup.stderr = stdin, stdout, stdout
                startup.attributes = c.cast(attributes, c.c_void_p)
                process = ProcessInfo()
                command = c.create_unicode_buffer(subprocess.list2cmdline(argv))
                flags = 0x80000 | 0x8000000  # EXTENDED_STARTUPINFO_PRESENT | CREATE_NO_WINDOW
                # A frozen manager must not put its own DLLs on Blender's search path.
                frozen = getattr(sys, 'frozen', False)
                if frozen:
                    checked(dll_directory(None))
                try:
                    checked(create_process(argv[0], command, None, None, True, flags, None, None,
                                           c.byref(startup), c.byref(process)))
                finally:
                    if frozen:
                        dll_directory(str(sys._MEIPASS))
                close_handle(process.thread)
                return WorkerHandle(job, process.process, process.process_id)
        finally:
            delete_attributes(attributes)
    except BaseException:
        close_handle(job)
        raise


def stop_stale_worker(attempt_id: str) -> None:
    job = open_job(0x0004 | 0x0008, False, job_name(attempt_id))  # QUERY | TERMINATE
    if not job:
        if c.get_last_error() == 2:  # ERROR_FILE_NOT_FOUND: the previous handle was already closed
            return
        checked(job)
    try:
        checked(terminate_job(job, 1))
        deadline = time.monotonic() + 10
        accounting = BasicAccounting()
        while True:
            checked(get_job_info(job, 1, c.byref(accounting), c.sizeof(accounting), None))
            if accounting.active_processes == 0:
                return
            if time.monotonic() >= deadline:
                raise TimeoutError(f'遗留的 Blender 进程仍未退出：{attempt_id}')
            time.sleep(.05)
    finally:
        close_handle(job)
