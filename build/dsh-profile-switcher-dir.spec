# -*- mode: python ; coding: utf-8 -*-
import os
# 第 22 节：onedir 对照产物（只用于冷启动/杀软误拦评估，正式发布仍是 onefile）


a = Analysis(
    [os.path.join(SPECPATH, '..', 'switcher.py')],
    pathex=[],
    binaries=[],
    datas=[(os.path.join(SPECPATH, '..', 'assets'), 'assets')],
    hiddenimports=[
        'webview',
        'webview.platforms.winforms',
        'webview.platforms.edgechromium',
        'clr',
        'bottle',
        'proxy_tools',
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='dsh-profile-switcher',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=os.path.join(SPECPATH, '..', 'assets', 'app.ico'),
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name='dsh-profile-switcher',
)
