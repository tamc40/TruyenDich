# -*- mode: python ; coding: utf-8 -*-
from PyInstaller.utils.hooks import collect_submodules
from PyInstaller.utils.hooks import collect_all

from pathlib import Path
import ssl

# Some Python distributions load a policy PEM in SSLContext.__new__. Keep the
# runtime's own file at its expected relative path; do not weaken TLS checking.
_ssl_policy = Path(ssl.__file__).parent / 'codex-rejected-cas.pem'

# Optional AI models (assets/models) are downloaded from Settings, not bundled.
_root = Path(SPECPATH).resolve()
_assets = _root / 'assets'
datas = [(str(p), 'assets' if p.is_file() else 'assets/' + p.name) for p in _assets.iterdir() if p.name not in ('models', 'gpu')]
_gpu = _assets / 'gpu'
datas += [(str(p), 'assets/gpu') for p in _gpu.iterdir() if p.is_file()]
_gpu_model = _gpu / 'models' / 'Hy-MT2-1.8B-Q6_K.gguf'
if (_gpu / 'runtime').is_dir() and _gpu_model.is_file():
    datas += [(str(_gpu / 'runtime'), 'assets/gpu/runtime'),
              (str(_gpu_model), 'assets/gpu/models')]
datas += [(str(_root / 'webui'), 'webui')]
if _ssl_policy.is_file():datas.append((str(_ssl_policy), '.'))
binaries = []
hiddenimports = ['PIL._tkinter_finder', 'detector', 'inpaint', 'models', 'mangaocr', 'importer', 'exporter']
tmp_ret = collect_all('pypdfium2')
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]
hiddenimports += collect_submodules('Crypto')
tmp_ret = collect_all('sacremoses')
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]

tmp_ret = collect_all('jieba')
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]
tmp_ret = collect_all('lingua')
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]
tmp_ret = collect_all('rapidocr_onnxruntime')
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]
tmp_ret = collect_all('ctranslate2')
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]
tmp_ret = collect_all('onnxruntime')
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]
tmp_ret = collect_all('opencc')
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]
tmp_ret = collect_all('webview')
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]
tmp_ret = collect_all('clr_loader')
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]
tmp_ret = collect_all('pythonnet')
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]


a = Analysis(
    [str(_root / 'app.py')],
    pathex=[],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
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
    name='TruyenDich',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=[str(_assets / 'icon.ico')],
    contents_directory='_runtime',
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name='TruyenDich',
)
