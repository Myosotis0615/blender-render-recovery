from pathlib import Path

root = Path(SPECPATH).parent
analysis = Analysis(
    [str(root / 'tools' / 'run_manager.py')],
    pathex=[str(root)],
    binaries=[],
    datas=[],
    hiddenimports=['PIL.PngImagePlugin', 'OpenEXR', 'numpy'],
    excludes=['tkinter', 'pytest'],
)
pyz = PYZ(analysis.pure)
exe = EXE(pyz, analysis.scripts, [], exclude_binaries=True, name='RenderRecoveryManager',
          console=False, upx=False)
app = COLLECT(exe, analysis.binaries, analysis.datas, strip=False, upx=False,
              name='RenderRecoveryManager')
