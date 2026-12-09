# -*- mode: python ; coding: utf-8 -*-
from pathlib import Path

root = Path(SPECPATH).parent
analysis = Analysis(
    [str(root / 'cloud_storage/identity/main.py')],
    pathex=[str(root)], binaries=[],
    datas=[(str(root / 'cloud_storage/identity/web'), 'cloud_storage/identity/web')],
    hiddenimports=['uvicorn.logging','uvicorn.loops.auto','uvicorn.protocols.http.auto','win32crypt'],
    excludes=['PySide6'], noarchive=False,
)
archive = PYZ(analysis.pure)
executable = EXE(archive, analysis.scripts, [], exclude_binaries=True,
    name='CloudStorageIdentity', console=True, strip=False, upx=False)
collection = COLLECT(executable, analysis.binaries, analysis.datas,
    name='CloudStorageIdentity', strip=False, upx=False)
