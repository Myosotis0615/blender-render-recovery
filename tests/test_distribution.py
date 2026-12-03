import os
import subprocess
import tomllib
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = tomllib.loads((ROOT / 'render_recovery' / 'blender_manifest.toml').read_text(encoding='utf-8'))
ARCHIVE = ROOT / 'dist' / f'blender-render-recovery-5.2-windows-{MANIFEST["version"]}.zip'


def test_extension_version_floor():
    assert MANIFEST['blender_version_min'] == '5.2.0'


@pytest.mark.skipif(os.name != 'nt', reason='Windows x64 distribution')
def test_zip_installs_without_system_python(blender, tmp_path):
    assert ARCHIVE.is_file(), '先运行 tools/build_windows.ps1 构建发布包'
    executable, root, env = blender
    with zipfile.ZipFile(ARCHIVE) as archive:
        entries = set(archive.namelist())
        assert {'blender_manifest.toml', '__init__.py', 'runtime/RenderRecoveryManager.exe',
                'runtime/worker/render_recovery/blender_worker.py'} <= entries
        assert any('runtime/_internal/python3' in name and name.endswith('.dll') for name in entries)
    result = subprocess.run([str(executable), '--factory-startup', '--command', 'extension', 'validate', str(ARCHIVE)],
                            capture_output=True, env=env, text=True, encoding='utf-8', errors='replace', timeout=45)
    assert result.returncode == 0, result.stdout + result.stderr
    repo = tmp_path / '扩展 仓库'
    repo.mkdir()
    result = subprocess.run([str(executable), '--command', 'extension', 'repo-add', '--directory', str(repo),
                             'render_recovery_test'], env=env, capture_output=True, text=True,
                            encoding='utf-8', errors='replace', timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr
    result = subprocess.run([str(executable), '--command', 'extension', 'install-file',
                             '--repo', 'render_recovery_test', str(ARCHIVE)], capture_output=True, env=env,
                            text=True, encoding='utf-8', errors='replace', timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr
    installed = repo / 'blender_render_recovery'
    assert (installed / 'runtime' / 'RenderRecoveryManager.exe').is_file(), result.stdout + result.stderr
    env = dict(env, BLENDER_RENDER_RECOVERY_HOME=str(tmp_path / '助手 数据'), PATH=str(Path(os.environ['SystemRoot']) / 'System32'))
    script = ROOT / 'tests' / 'blender' / 'panel_smoke.py'
    result = subprocess.run([str(executable), '--background', '--factory-startup', str(root / 'Cycles 测试.blend'),
                             '--python-exit-code', '8', '--python', str(script), '--', str(installed)],
                            env=env, timeout=120, capture_output=True, text=True, encoding='utf-8', errors='replace')
    assert result.returncode == 0, result.stdout + result.stderr
