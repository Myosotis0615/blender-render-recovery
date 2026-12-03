import hashlib
import os
import shutil
import sys
import tomllib
import zipfile
from importlib import metadata
from pathlib import Path

root = Path(__file__).resolve().parents[1]
payload, blender = map(Path, sys.argv[1:])
extension = root / 'render_recovery'
version = tomllib.loads((extension / 'blender_manifest.toml').read_text(encoding='utf-8'))['version']
destination = root / 'dist' / f'blender-render-recovery-5.2-windows-{version}.zip'
licenses = payload / 'licenses'
licenses.mkdir()
for name in ('Pillow', 'OpenEXR', 'numpy', 'PyInstaller'):
    package = metadata.distribution(name)
    for path in package.files or ():
        if '.dist-info' not in str(path) or not any(part.lower().startswith(('license', 'copying'))
                                                   for part in path.parts[1:]):
            continue
        full_path = package.locate_file(path)
        if full_path.is_file():
            target = licenses / name / Path(*path.parts[1:])
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(full_path, target)
python_license = Path(sys.base_prefix) / 'LICENSE.txt'
if python_license.is_file():
    shutil.copyfile(python_license, licenses / 'Python-LICENSE.txt')

modules = sorted(extension.glob('*.py'))
digest = hashlib.sha256()
for base, paths in ((extension, [*modules, extension / 'blender_manifest.toml']),
                    (payload, sorted(p for p in payload.rglob('*') if p.is_file()))):
    for path in paths:
        digest.update(path.relative_to(base).as_posix().encode('utf-8') + b'\x00')
        with path.open('rb') as file:
            digest.update(hashlib.file_digest(file, 'sha256').digest())
(payload / 'build-id.txt').write_text(digest.hexdigest(), encoding='ascii')
destination.parent.mkdir(exist_ok=True)
staged_zip = destination.with_suffix('.zip.tmp')
with zipfile.ZipFile(staged_zip, 'w', zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
    for path in [*modules, extension / 'blender_manifest.toml']:
        archive.write(path, path.name)
    archive.write(root / 'README.md', 'README.md')
    archive.write(root / 'docs' / '使用教程.md', 'docs/使用教程.md')
    archive.write(blender.parent / 'license' / 'spdx' / 'GPL-3.0-or-later.txt', 'LICENSE.txt')
    for path in payload.rglob('*'):
        if path.is_file():
            archive.write(path, (Path('runtime') / path.relative_to(payload)).as_posix())
    for name in ('__init__.py', 'blender_worker.py', 'model.py', 'protocol.py', 'store.py'):
        archive.write(extension / name, f'runtime/worker/render_recovery/{name}')
os.replace(staged_zip, destination)
print(destination.relative_to(root).as_posix())
