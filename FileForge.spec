# -*- mode: python ; coding: utf-8 -*-
#
# onefile exe 는 실행할 때마다 번들 전체를 임시폴더에 푼다.
# 담긴 용량과 파일 개수가 그대로 시작 시간이 되므로, 실행에 쓰이지 않는 것은 담지 않는다.
# 기능이 하나라도 빠지면 안 되므로, 확실히 안 쓰는 것만 걸러낸다.
#
# PDF·이미지·COM 부품은 켤 때마다 풀리지 않도록 따로 zip 으로 묶어 exe 끝에 붙인다.
# 프로그램이 처음 필요할 때 한 번만 풀어 쓴다(소스의 mount_libs).
#
import hashlib
import importlib.util
import marshal
import os
import re
import shutil
import struct
import zipfile
from PyInstaller.utils.hooks import collect_all
from PyInstaller.utils.win32.versioninfo import (
    FixedFileInfo, StringFileInfo, StringStruct, StringTable, VarFileInfo, VarStruct, VSVersionInfo)

# 버전은 소스의 APP_VERSION 한 곳에만 적는다
with open('파일명일괄변경_윈도우용.pyw', encoding='utf-8') as f:
    VERSION = re.search(r'^APP_VERSION = "(\d+(?:\.\d+){0,3})"', f.read(), re.M).group(1)
_nums = tuple(([int(n) for n in VERSION.split('.')] + [0, 0, 0])[:4])
# 탐색기에서 exe 의 속성 > 자세히 에 보이는 값
VERSION_INFO = VSVersionInfo(
    ffi=FixedFileInfo(filevers=_nums, prodvers=_nums),
    kids=[
        StringFileInfo([StringTable('041204B0', [      # 한국어, 유니코드
            StringStruct('FileDescription', 'FileForge v' + VERSION),
            StringStruct('FileVersion', VERSION),
            StringStruct('ProductName', 'FileForge'),
            StringStruct('ProductVersion', VERSION),
            StringStruct('OriginalFilename', 'FileForge.exe'),
        ])]),
        VarFileInfo([VarStruct('Translation', [0x0412, 1200])]),
    ])

# HEIC 읽기: pi-heif 가 있으면 그걸 쓴다. pillow-heif 와 읽은 결과는 같고,
# 저장용 인코더(libx265, 21MB)가 빠져 있어 훨씬 가볍다.
try:
    import pi_heif                     # noqa: F401
    HEIF_PKG = 'pi_heif'
except ImportError:
    HEIF_PKG = 'pillow_heif'

datas = []
binaries = []
hiddenimports = ['pypdf', 'fitz', 'pymupdf', HEIF_PKG, 'PIL', 'PIL.Image',
                 'win32com', 'win32com.client', 'pythoncom', 'pywintypes', 'openpyxl']
for pkg in ('pypdf', 'pymupdf', HEIF_PKG, 'PIL', 'win32com', 'openpyxl'):
    d, b, h = collect_all(pkg)
    datas += d; binaries += b; hiddenimports += h


# ---------------- 실행에 필요 없는 항목 걷어내기 ----------------
# collect_all 은 패키지 폴더를 통째로 담아서, 개발용 헤더·정적 라이브러리·
# 파이썬 원본 소스처럼 실행과 무관한 파일까지 따라 들어온다.

_DROP_SUFFIX = (
    '.pyi', '.h', '.hpp', '.lib', '.a', '.pdb', '.chm', '.exp',
    '.py',              # 모듈은 PYZ 에 바이트코드로 들어간다. 원본 소스는 중복 (415개 / 7.9MB)
)
_DROP_PARTS = (
    'mupdf-devel',      # PyMuPDF 의 C++ 개발용 헤더·lib (약 8MB)
    'pythonwin',        # pywin32 에 딸린 GUI 편집기 — 이 앱은 쓰지 않는다
    '__pycache__',      # PYZ 와 중복
)
# 확실히 안 쓰는 코덱만. HEIC 읽기에 필요한 libheif·libde265 는 절대 건드리지 않는다.
_DROP_BINARY = (
    '_avif',            # PIL 의 AVIF 코덱 (7.5MB) — 이 앱은 AVIF 를 입출력하지 않는다
)


def _prune(items, label, drop_names=()):
    kept, dropped, saved = [], 0, 0
    for item in items:
        dest = item[0].replace('\\', '/')
        low = dest.lower()
        parts = low.split('/')
        base = parts[-1]
        if low.endswith(_DROP_SUFFIX) or any(p in parts for p in _DROP_PARTS) \
                or 'mupdf-devel' in low or 'tests' in parts or 'test' in parts \
                or any(base.startswith(name) for name in drop_names):
            try:
                saved += os.path.getsize(item[1])
            except (OSError, TypeError):
                pass
            dropped += 1
            continue
        kept.append(item)
    print('[spec] %s: %d개 제외 (%.1f MB)' % (label, dropped, saved / 1048576.0))
    return kept


datas = _prune(datas, 'datas')
binaries = _prune(binaries, 'binaries')

excludes = [
    # 이 앱이 쓰지 않는데 딸려 들어오기 쉬운 것들
    'numpy', 'scipy', 'matplotlib', 'pandas',
    'pytest', 'setuptools', 'pip', 'wheel', 'pkg_resources',
    'doctest', 'pdb', 'unittest',
    'PIL.ImageQt', 'PIL.ImageTk',          # Qt·Tk 연동 이미지 표시 (미사용)
    'pythonwin', 'win32ui', 'win32uiole',  # pywin32 GUI 편집기
    'tkinter', '_tkinter',                 # 폴더 선택창은 윈도우 것을 직접 연다 (파일 920개)
]
if HEIF_PKG == 'pi_heif':
    excludes.append('pillow_heif')          # 둘 다 깔려 있어도 가벼운 쪽만 담는다

a = Analysis(
    ['파일명일괄변경_윈도우용.pyw'],
    pathex=[],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
    optimize=0,
)

# 위 목록 필터는 collect_all 이 모아온 것만 걸러낸다. 확장모듈(.pyd)과 의존 DLL 은
# Analysis 가 스스로 찾아 넣으므로, 다 끝난 뒤 한 번 더 걸러야 실제로 빠진다.
a.binaries = _prune(a.binaries, 'a.binaries', _DROP_BINARY)
a.datas = _prune(a.datas, 'a.datas')


# ---------------- 켤 때 풀 것과 나중에 풀 것 나누기 ----------------
# 켜는 데 필요한 것만 남긴다. 여기 없는 DLL·pyd 는 모두 나중에 푸는 묶음으로 간다.
_CORE_FILES = {
    'python312.dll', 'python3.dll', 'vcruntime140.dll', 'vcruntime140_1.dll', 'ucrtbase.dll',
    'libffi-8.dll', '_ctypes.pyd', '_socket.pyd', 'select.pyd', '_queue.pyd', '_uuid.pyd',
    'unicodedata.pyd', '_bz2.pyd', '_lzma.pyd', 'base_library.zip',
}
_CORE_FILES.add('python%d%d.dll' % __import__('sys').version_info[:2])
# DLL·pyd 와 한 폴더에 있어야 하는 패키지. 순수 파이썬(pypdf·openpyxl)은 풀 필요가 없어 exe 안에 둔다.
_LAZY_PKGS = {'fitz', 'pymupdf', 'PIL', 'pi_heif', '_pi_heif', 'pillow_heif', '_pillow_heif', 'fontTools',
              'win32com', 'win32comext', 'pythoncom', 'pywintypes', 'win32con', 'winerror'}


def _is_core(dest):
    low = dest.replace('\\', '/').lower()
    return low in _CORE_FILES or low.startswith('api-ms-win-')


def _pyc_bytes(src):
    """소스를 .pyc 로. 만든 PC 의 폴더 이름이 남지 않게 파일명만 적는다."""
    with open(src, 'rb') as f:
        code = compile(f.read(), os.path.basename(src), 'exec', dont_inherit=True)
    return importlib.util.MAGIC_NUMBER + struct.pack('<III', 0, 0, 0) + marshal.dumps(code)


lazy_files = {}                                  # zip 안의 경로 → 원본 파일
for dest, src, kind in list(a.binaries) + list(a.datas):
    if not _is_core(dest):
        lazy_files[dest.replace('\\', '/')] = src
lazy_mods = [m for m in a.pure if m[0].split('.')[0] in _LAZY_PKGS and m[1] not in (None, '-')]
a.binaries = [t for t in a.binaries if _is_core(t[0])]
a.datas = [t for t in a.datas if _is_core(t[0])]
a.pure = [m for m in a.pure if m[0].split('.')[0] not in _LAZY_PKGS]

os.makedirs(workpath, exist_ok=True)
LIBS_ZIP = os.path.join(workpath, 'libs.zip')
_digest = hashlib.sha256()
with zipfile.ZipFile(LIBS_ZIP, 'w', zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
    def _put(arc, data):
        _digest.update(arc.encode('utf-8') + b'\0' + data)
        info = zipfile.ZipInfo(arc)              # 시각을 고정해, 내용이 같으면 묶음도 같게 한다
        info.compress_type = zipfile.ZIP_DEFLATED
        zf.writestr(info, data)
    for arc in sorted(lazy_files):
        with open(lazy_files[arc], 'rb') as f:
            _put(arc, f.read())
    for name, src, kind in sorted(lazy_mods):
        base = name.replace('.', '/')
        if os.path.basename(src) == '__init__.py':
            base += '/__init__'
        _put(base + '.pyc', _pyc_bytes(src))
    zf.comment = _digest.hexdigest()[:16].encode('ascii')    # 내용이 바뀌면 새로 풀게 하는 표
print('[spec] 켤 때 푸는 파일 %d개 · 나중에 푸는 파일 %d개 (묶음 %.1f MB)' % (
    len(a.binaries) + len(a.datas), len(lazy_files) + len(lazy_mods), os.path.getsize(LIBS_ZIP) / 1048576.0))

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='FileForge',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=['FileForge.ico'],
    version=VERSION_INFO,
)

# 다 만들어진 exe 끝에 묶음을 붙인다. zip 은 앞에 다른 내용이 있어도 그대로 열린다.
with open(LIBS_ZIP, 'rb') as src, open(exe.name, 'ab') as out:
    out.write(src.read())
print('[spec] 부품 묶음을 붙였습니다: %.1f MB' % (os.path.getsize(exe.name) / 1048576.0))

# 버전을 붙인 사본. 예전 버전과 나란히 두고 구별할 수 있게 한다.
_named = os.path.join(os.path.dirname(exe.name), 'FileForge_v%s.exe' % VERSION)
shutil.copy2(exe.name, _named)
print('[spec] FileForge v%s 완성: %s' % (VERSION, os.path.basename(_named)))
