import json
import subprocess
import tempfile
from pathlib import Path

from .windows_logon import NO_WINDOW


def read_profile(blender: str, project: Path, scene: str, frames=None, *, env=None, include_paths=True):
    """Get the on-disk scene and the exact sequence paths Blender will generate."""
    project = project.resolve(strict=True)
    with tempfile.TemporaryDirectory(prefix='brr-profile-') as directory:
        result_path = Path(directory) / 'profile.json'
        script = Path(__file__).with_name('blender_profile.py')
        command = [blender, '--background', '--factory-startup', '--disable-autoexec', str(project),
                   '--python-exit-code', '17', '--python', str(script), '--', str(project),
                   str(result_path), scene, json.dumps(frames), 'paths' if include_paths else 'policy']
        try:
            subprocess.run(command, capture_output=True, creationflags=NO_WINDOW, env=env, timeout=120, check=True)
        except subprocess.CalledProcessError as exc:
            log = (exc.stderr or exc.stdout).decode('utf-8', errors='replace').strip()
            raise ValueError(f'无法读取已保存的项目设置：{log[-450:]}') from exc
        with result_path.open(encoding='utf-8') as file:
            result = json.load(file)
        if 'error' in result:
            raise ValueError(result['error'])
        return result['fields'], result['names']
