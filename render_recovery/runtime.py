import hashlib
import shutil
import subprocess
import tempfile
import uuid
from pathlib import Path

from .model import data_dir
from .windows_logon import NO_WINDOW


def ensure_runtime() -> Path:
    source = Path(__file__).parent / 'runtime'
    build = source / 'build-id.txt'
    if not build.is_file():
        raise ValueError('当前是源码目录，请安装包含后台管理程序的 Windows ZIP')
    marker = build.read_bytes()
    build_id = hashlib.sha256(marker).hexdigest()[:20]
    root = data_dir() / 'runtime'
    root.mkdir(parents=True, exist_ok=True)
    target = root / build_id
    manager = target / 'RenderRecoveryManager.exe'
    if not runtime_ready(target, marker):
        with tempfile.TemporaryDirectory(dir=root, prefix='install-') as staging:
            payload = Path(staging) / 'payload'
            shutil.copytree(source, payload)
            if target.exists() and not runtime_ready(target, marker):
                try:
                    target.rename(root / f'incomplete-{uuid.uuid4().hex}')
                except FileNotFoundError:
                    pass
            try:
                payload.rename(target)
            except OSError:
                if not runtime_ready(target, marker):
                    raise
    return manager


def runtime_ready(target, marker):
    build = target / 'build-id.txt'
    return (build.is_file() and build.read_bytes() == marker
            and (target / 'RenderRecoveryManager.exe').is_file()
            and (target / '_internal' / 'base_library.zip').is_file()
            and (target / 'worker' / 'render_recovery' / 'blender_worker.py').is_file())


def launch_manager(manager: Path | None = None, *, upgrade_for_shutdown=False, upgrade_for_queue=False) -> None:
    path = manager or ensure_runtime()
    command = [str(path), 'run']
    if upgrade_for_queue:
        command.append('--upgrade-for-queue')
    elif upgrade_for_shutdown:
        command.append('--upgrade-for-shutdown')
    subprocess.Popen(command, cwd=path.parent, creationflags=NO_WINDOW,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
