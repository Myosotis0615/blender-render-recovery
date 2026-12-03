import os
import subprocess
from pathlib import Path

import pytest


@pytest.fixture(scope='session')
def blender(tmp_path_factory):
    executable = Path(os.environ.get('TEST_BLENDER_52',
                      'C:/Program Files/Blender Foundation/Blender 5.2/blender.exe'))
    if not executable.is_file():
        pytest.skip('需要 Blender 5.2 Windows 可执行文件')
    root = tmp_path_factory.mktemp('Blender 52')
    env = dict(os.environ, BLENDER_USER_RESOURCES=str(root / 'resources'))
    (root / 'resources').mkdir()
    subprocess.run([str(executable), '-b', '--factory-startup', '--python-exit-code', '7',
                    '--python', str(Path(__file__).parent / 'blender' / 'make_fixtures.py'), '--', str(root)],
                   env=env, check=True, capture_output=True, timeout=120)
    return executable, root, env
