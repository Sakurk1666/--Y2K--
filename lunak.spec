# -*- mode: python ; coding: utf-8 -*-
"""
LUNAK 播放器打包脚本
    python -m PyInstaller --noconfirm lunak.spec

产物：dist/LUNAK播放器-网易云版.exe（单文件，含前端与 ffmpeg）
"""

block_cipher = None

a = Analysis(
    ['main.py'],
    pathex=[],
    binaries=[],
    datas=[
        ('web', 'web'),          # 前端单页 + 封面资源
        ('bin', 'bin'),          # ffmpeg.exe（APE/ALAC/WMA/AIFF 解码兜底）
    ],
    hiddenimports=[
        'app_core',
        'lrc_parser',
        'metadata',
        'native_dialog',
        'webview.platforms.edgechromium',
        'webview.platforms.winforms',
        'clr_loader',
        'pythonnet',
        'bottle',
        # 网易云接入
        'netease',
        'pycloudmusic',
        'aiohttp',
        'aiofiles',
        'qrcode',
        'PIL',
        'PIL.Image',
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['tkinter', 'playwright', 'imageio_ffmpeg', 'numpy', 'matplotlib'],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.zipfiles,
    a.datas,
    [],
    name='LUNAK播放器-网易云版',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,          # 无控制台窗口
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
