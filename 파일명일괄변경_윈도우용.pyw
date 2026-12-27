"""
FileForge — 파일 자동화 도구 (Windows 에디션, Nike 디자인 시스템 적용)

- 실행하면 로컬 서버가 뜨고 기본 브라우저에서 UI가 열림
- 폴더 선택은 Windows 폴더 선택 다이얼로그 사용
- PDF 병합/분할 등은 최초 사용 시 pypdf·Pillow를 자동 설치합니다

실행 방법: Python 설치 후 이 파일을 더블클릭
"""

import contextlib
import errno
import importlib
import io
import json
import os
import queue
import re
import shutil
import signal
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# 새로 배포할 때 이 숫자만 올린다. 화면·exe 속성·파일 이름·배포 페이지에 모두 이 값이 쓰인다.
APP_VERSION = "27"

HOST = "127.0.0.1"
BASE_PORT = 8765          # 여기서부터 비어 있는 포트를 찾는다

# ---------------- 파일 작업 로직 ----------------

UNDO_STACK = []  # [{"moves": [(현재경로, 이전경로)], "dirs": [생성폴더]}]
LOCK = threading.Lock()   # 파일을 바꾸는 일·변환은 한 번에 하나씩만
JOB = None                # 지금 LOCK 을 쥔 작업 {"path", "since", "id", "prog": (0~1, 설명)}


def _prog(ratio, text=""):
    """지금 하는 작업이 얼마나 됐는지 적어 둔다. 화면의 게이지가 읽어 간다."""
    job = JOB
    if job:
        job["prog"] = (min(ratio, 1.0), text)


def _at(k, n, part=0.0, text="", scale=1.0):
    """n개 중 k개를 마쳤고, 지금 것은 part(0~1)만큼 됐다.
    text 는 하나만 처리할 때 개수 대신 보여 줄 설명, scale 은 뒤에 저장 단계가 남아 있을 때 여기까지의 비중."""
    if n:
        _prog((k + part) / n * scale, f"{k:,}/{n:,}개" if n > 1 else text)


def _half(k, n):
    """n개를 두 번에 나눠 처리할 때(임시 이름 → 새 이름), 2n 번 가운데 k 번을 마쳤다."""
    _at(k // 2, n, k % 2 / 2)


# ---------------- UI 수명 주기 (탭 닫으면 서버·프로세스 완전 종료) ----------------
ACTIVE_TABS = {}          # tab_id -> 만료시각(epoch). 비면 열린 UI 없음 → 종료
TABS_LOCK = threading.Lock()
STOP = threading.Event()  # 서버 종료 신호
SERVER = None             # 실행 중인 HTTP 서버(전역 참조)
_ARMED = False            # 브라우저가 최소 1번 연결됐는지(시작 직후 오종료 방지)
_SHUTTING = False         # 종료 절차 중복 실행 방지
CLOSED_TABS = set()       # '닫혔다'고 스스로 알려 온 탭. 신호가 그냥 끊긴 탭과 구별한다
INFLIGHT = 0              # 지금 처리 중인 요청 수
HEARTBEAT_TTL = 70        # ping이 없으면 이 초 뒤 탭 만료(백그라운드 스로틀 여유)
HIDDEN_TTL = 24 * 3600    # 뒤에 가려진 탭은 브라우저가 재워서 ping 을 못 보낸다. 닫힌 게 아니므로 오래 기다린다
BUSY_TTL = 3600           # 처리 중인 요청이 있으면 ping 이 늦어도 이만큼 더 기다린다
CLOSE_GRACE = 3           # 닫힘 신호 후 유예(새로고침 재연결 대기 → 오종료 방지)
ARM_TIMEOUT = 180         # 이 시간 안에 UI가 한 번도 안 열리면 스스로 종료(좀비 프로세스 방지)
                          # 느린 PC에서 브라우저가 뜨는 시간을 넉넉히 감안한 값
_START_TS = 0.0           # 서버 시작 시각


def app_dir():
    """부품과 기록을 두는 폴더."""
    return os.path.join(os.environ.get("LOCALAPPDATA") or tempfile.gettempdir(), "FileForge")


def log(msg):
    """멈춤·종료의 원인을 나중에 찾을 수 있게 이 PC 에만 남기는 기록. 파일 이름은 적지 않는다."""
    try:
        path = os.path.join(app_dir(), "log.txt")
        os.makedirs(app_dir(), exist_ok=True)
        if os.path.exists(path) and os.path.getsize(path) > 200_000:
            os.replace(path, path + ".old")
        with open(path, "a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + f"[{os.getpid()}] {msg}\n")
    except OSError:
        pass


def notify_shell_change(paths):
    """파일을 옮기거나 만든 뒤 탐색기(Windows Explorer)가 즉시 새로고침되도록
    셸에 변경 사실을 알린다.

    파이썬의 os.rename/shutil.move 등은 셸에 알림을 보내지 않아서, 알림 없이는
    탐색기가 한동안 옛 목록을 그대로 보여줄 수 있다(수동 F5 필요). SHChangeNotify
    로 해당 폴더가 바뀌었음을 알려 자동 새로고침되게 한다. (Windows 전용)"""
    _prog(0.999, "마무리하는 중")
    if os.name != "nt":
        return
    try:
        import ctypes
        SHCNE_UPDATEDIR = 0x00002000          # 폴더 내용이 바뀜
        SHCNF_PATHW = 0x0005                  # 경로(유니코드)로 지정
        SHCNF_FLUSH = 0x1000                  # 알림을 즉시 전달
        seen = set()
        for p in paths:
            if not p:
                continue
            d = os.path.abspath(p)
            key = d.lower()
            if key in seen or not os.path.isdir(d):
                continue
            seen.add(key)
            ctypes.windll.shell32.SHChangeNotify(
                SHCNE_UPDATEDIR, SHCNF_PATHW | SHCNF_FLUSH,
                ctypes.c_wchar_p(d), None)
    except Exception:
        pass  # 알림 실패는 기능에 영향 없음 (최악의 경우 수동 새로고침)


def safe_join(folder, rel):
    """folder 바깥을 벗어나는 경로 차단"""
    target = os.path.realpath(os.path.join(folder, rel))
    base = os.path.realpath(folder)
    if not target.startswith(base.rstrip(os.sep) + os.sep):   # USB 같은 드라이브 맨 위(E:\)는 이미 \ 로 끝난다
        raise ValueError(f"허용되지 않는 경로: {rel}")
    # realpath 는 이미 있는 이름이면 디스크에 적힌 대소문자로 바꿔서 돌려준다.
    # 그러면 'abc' → 'ABC' 처럼 대소문자만 바꾸는 요청이 원래 이름으로 되돌아가
    # 성공했다고 나오면서 실제로는 아무것도 안 바뀐다. 마지막 이름은 요청한 글자 그대로 쓴다.
    want = os.path.basename(os.path.normpath(rel))
    if want and os.path.basename(target).lower() == want.lower():
        target = os.path.join(os.path.dirname(target), want)
    return target


def _why(e):
    """파일을 못 바꾼 까닭을 짧게. 윈도우 오류 문구에는 긴 경로와 임시 이름까지 섞여 나온다."""
    if getattr(e, "winerror", None) == 32:
        return "다른 프로그램에서 열려 있습니다. 닫고 다시 해 보세요"
    return e.strerror or str(e)


def _move(src, dst):
    """파일을 옮긴다. shutil.move 는 다른 프로그램이 열어 둔 파일이면 '복사한 뒤 지우기'로 넘어가고,
    지우지 못하면 사본만 하나 더 남긴다. 그 방법은 드라이브가 다를 때만 쓴다."""
    try:
        os.rename(src, dst)
    except OSError as e:
        if e.errno != errno.EXDEV:
            raise
        shutil.move(src, dst)


def _tmp_name(path, tag):
    """같은 폴더 안의 임시 이름. 도중에 꺼져도 알아볼 수 있게 원래 이름 뒤에 붙이되,
    그러면 윈도우의 경로 길이 한도(260자)를 넘는 것은 짧은 이름을 쓴다."""
    tail = f".{tag}_{uuid.uuid4().hex[:8]}"
    if len(path) + len(tail) < 250:
        return path + tail
    return os.path.join(os.path.dirname(path), "~ff" + tail)


def _is_hidden(entry):
    """탐색기에서 안 보이는 항목인지 (desktop.ini, Thumbs.db, 엑셀이 만드는 ~$ 잠금 파일 등)."""
    if entry.name.startswith("."):
        return True
    try:
        return bool(getattr(entry.stat(), "st_file_attributes", 0) & _HIDDEN_ATTRS)
    except OSError:
        return False


def list_files(folder, exts, include="files"):
    """폴더 안의 항목 목록.

    include — "files": 파일만 / "dirs": 폴더만 / "both": 파일+폴더.
    이름 변경 규칙은 폴더에도 그대로 쓸 수 있어서, 폴더도 목록에 담아 돌려준다.
    (폴더는 확장자가 없으므로 확장자 필터의 영향을 받지 않는다)
    숨김 파일은 목록에서 빼고 이름만 따로 돌려준다. 예전에는 desktop.ini 같은 파일까지 함께 바뀌었고,
    엑셀을 켜 두면 생기는 ~$ 파일 하나 때문에 이름 변경 전체가 실패했다."""
    want_files = include in ("files", "both")
    want_dirs = include in ("dirs", "both")
    # scandir 은 디렉터리를 한 번 훑으면서 종류·수정시각을 함께 돌려준다.
    # listdir + isdir + isfile + getmtime 은 항목마다 stat 을 3~4번 호출해서,
    # 파일이 많은 폴더나 네트워크 드라이브에서 눈에 띄게 느렸다.
    items, all_names, dir_names, hidden = [], [], [], []
    with os.scandir(folder) as it:
        for entry in it:
            name = entry.name
            if name.startswith("."):
                continue
            all_names.append(name)
            try:
                is_dir = entry.is_dir()
            except OSError:
                continue
            if is_dir:
                dir_names.append(name)
            if _is_hidden(entry):
                hidden.append(name)          # 목록엔 안 보여도 이름은 차지하고 있다
                continue
            if is_dir:
                if not want_dirs:
                    continue
            else:
                if not want_files or not entry.is_file():
                    continue
                ext = os.path.splitext(name)[1].lower().lstrip(".")
                if exts and ext not in exts:
                    continue
            try:
                mtime = entry.stat().st_mtime
            except OSError:
                mtime = 0
            items.append({"name": name, "mtime": mtime, "isDir": is_dir})
    # 폴더를 먼저, 그 다음 파일 — 각각 사람이 보기 좋은 자연 정렬(숫자 순)
    items.sort(key=lambda f: (not f["isDir"], _natkey(f["name"])))
    return items, all_names, dir_names, hidden


# 탐색기가 기본으로 감추는 숨김·시스템 폴더($RECYCLE.BIN 등)
_HIDDEN_ATTRS = 0x2 | 0x4      # FILE_ATTRIBUTE_HIDDEN | FILE_ATTRIBUTE_SYSTEM


def list_subdirs(folder):
    """폴더 '바로 안'의 하위 폴더 목록을 자연순으로 돌려준다.

    탐색기에서 안 보이는 숨김·시스템 폴더는 목록에서 뺀다. 대신 그 이름과
    같은 폴더의 파일 이름은 others 로 함께 돌려준다 — 폴더 이름을 바꿀 때
    이미 있는 이름과 겹치는지 확인하는 데 쓴다."""
    dirs, others = [], []
    with os.scandir(folder) as it:
        for entry in it:
            name = entry.name
            try:
                is_dir = entry.is_dir()
                st = entry.stat()
            except OSError:
                continue
            if not is_dir:
                others.append(name)
                continue
            if name.startswith(".") or (getattr(st, "st_file_attributes", 0) & _HIDDEN_ATTRS):
                others.append(name)          # 목록엔 안 보여도 이름은 차지하고 있다
                continue
            dirs.append({"name": name, "mtime": st.st_mtime})
    dirs.sort(key=lambda d: _natkey(d["name"]))
    return dirs, others


_BAD_NAME_CHARS = set('\\/:*?"<>|')
_RESERVED_NAMES = {"CON", "PRN", "AUX", "NUL"} | {"COM%d" % i for i in range(1, 10)} \
                  | {"LPT%d" % i for i in range(1, 10)}


def check_dir_name(name):
    """윈도우에서 폴더 이름으로 쓸 수 없으면 그 이유를, 괜찮으면 None 을 돌려준다.
    (화면에서도 같은 검사를 하지만, 서버에서 한 번 더 막는다)"""
    if not name or not name.strip():
        return "이름이 비어 있습니다"
    if any(c in _BAD_NAME_CHARS or ord(c) < 32 for c in name):
        return '\\ / : * ? " < > | 는 이름에 쓸 수 없습니다'
    if name != name.rstrip(" ."):
        return "이름 끝에 공백이나 마침표를 둘 수 없습니다"
    if name.split(".")[0].strip().upper() in _RESERVED_NAMES:
        return "윈도우 예약어라 쓸 수 없습니다"
    if len(name) > 255:
        return "이름이 너무 깁니다"
    return None


def execute_jobs(folder, jobs, mode, folders=None):
    """jobs: [{"src": 파일명, "dst": 상대경로, "d": 폴더번호}] — 검증 후 실행, undo 배치 반환

    folders 를 주면 각 job 의 "d" 가 가리키는 폴더를 기준으로 삼는다.
    (키워드별 지정값으로 변경을 여러 폴더에 한꺼번에 적용할 때 사용)"""
    resolved = []
    for j in jobs:
        src = j["src"]
        if os.sep in src or src in (".", ".."):
            raise ValueError(f"잘못된 파일명: {src}")
        base = folder
        if folders:
            try:
                base = folders[int(j.get("d", 0))]
            except (TypeError, ValueError, IndexError):
                raise ValueError(f"폴더 지정이 잘못되었습니다: {src}")
        resolved.append((safe_join(base, src), safe_join(base, j["dst"])))

    batch, made_dirs, errors = [], [], []
    strays = []                 # 원래 이름으로 돌려놓지 못한 것 [(지금 경로, 원래 경로)]
    if mode == "organize":
        for k, (src, dst) in enumerate(resolved):
            _at(k, len(resolved))
            try:
                if os.path.exists(dst):
                    errors.append(f"{os.path.basename(src)}: 대상에 이미 존재함")
                    continue
                d = os.path.dirname(dst)
                if not os.path.isdir(d):
                    os.makedirs(d, exist_ok=True)
                    made_dirs.append(d)
                _move(src, dst)
                batch.append((dst, src))
            except OSError as e:
                errors.append(f"{os.path.basename(src)}: {_why(e)}")
        for d in list(made_dirs):           # 옮기지 못해 빈 채로 남은 새 폴더는 치운다
            with contextlib.suppress(OSError):
                os.rmdir(d)
                made_dirs.remove(d)
    else:
        # 2단계 이름 변경: 임시 이름을 거쳐 맞바꾸기 충돌도 안전하게 처리
        temps = []

        def put_back(tmp, src, why):
            """원래 이름으로 돌려놓는다. 그 사이 다른 파일이 그 이름을 차지했으면 덮어쓰지 않고
            '이름_1' 로 두고, 실행 취소로 되돌릴 수 있게 기록한다."""
            name, left = os.path.basename(src), src
            try:
                left = _unique_path(os.path.dirname(src), name)
                os.rename(tmp, left)
            except OSError:
                left = tmp
            if left != src:
                strays.append((left, src))
                why += f" ('{os.path.basename(left)}' 이름으로 남겨 두었습니다)"
            errors.append(f"{name}: {why}")

        for k, (src, dst) in enumerate(resolved):
            _half(k, len(resolved))
            tmp = _tmp_name(src, "tmp")
            try:
                os.rename(src, tmp)
            except OSError as e:
                failed = f"{os.path.basename(src)}: {_why(e)}"
                for t, s, _ in temps:
                    put_back(t, s, "원래 이름으로 돌리지 못했습니다")
                if strays:
                    UNDO_STACK.append({"moves": strays, "dirs": []})
                    failed += " / " + " / ".join(x for x in errors if "남겨 두었습니다" in x)
                    raise RuntimeError(f"이름 변경 실패 ({failed})")
                raise RuntimeError(f"이름 변경 실패 — 모두 원복했습니다. ({failed})")
            temps.append((tmp, src, dst))
        for k, (tmp, src, dst) in enumerate(temps):
            _half(len(temps) + k, len(temps))
            if os.path.exists(dst):
                put_back(tmp, src, "대상에 이미 존재함")
                continue
            try:
                os.rename(tmp, dst)
                batch.append((dst, src))
            except OSError as e:
                put_back(tmp, src, _why(e))

    done = len(batch)
    batch += strays
    if batch:
        UNDO_STACK.append({"moves": batch, "dirs": made_dirs})
    dirs = set(folders) if folders else {folder}
    for dst, src in batch:
        dirs.add(os.path.dirname(dst))
        dirs.add(os.path.dirname(src))
    dirs.update(made_dirs)
    notify_shell_change(dirs)
    return done, errors


def undo_last():
    if not UNDO_STACK:
        return 0, [], 0
    last = UNDO_STACK.pop()
    errors = []
    # 하나씩 곧장 되돌리면, 이름을 맞바꾼 경우(1→2, 2→1)나 이어서 바꾼 경우(A→B, B→C)
    # 되돌릴 자리를 아직 다른 항목이 차지하고 있다. 그때 shutil.move 는 폴더면 그 안으로
    # 들어가 버리고, 파일이면 덮어써서 내용이 사라졌다. 그래서 실행할 때처럼 두 단계로 한다:
    # ① 모두 임시 이름으로 옮겨 자리를 비우고 ② 원래 이름으로 돌려놓는다.
    temps, failed = [], []
    n = len(last["moves"])
    for k, (cur, old) in enumerate(reversed(last["moves"])):
        _half(k, n)
        tmp = _tmp_name(cur, "undo")
        try:
            os.rename(cur, tmp)
            temps.append((tmp, cur, old))
        except OSError as e:
            failed.append((cur, old))
            errors.append(f"{os.path.basename(cur)}: {_why(e)}")
    restored = 0
    for k, (tmp, cur, old) in enumerate(temps):
        _half(n + k, n)
        try:
            os.makedirs(os.path.dirname(old), exist_ok=True)
            if os.path.exists(old):
                # 그 사이 다른 항목이 원래 자리를 차지했다 — 덮어쓰지 않고 그대로 둔다
                os.rename(tmp, cur)
                failed.append((cur, old))
                errors.append(f"{os.path.basename(old)}: 원래 자리에 다른 항목이 있어 되돌리지 않았습니다")
                continue
            _move(tmp, old)
            restored += 1
        except OSError as e:
            try:
                os.rename(tmp, cur)
            except OSError:
                cur = tmp
            failed.append((cur, old))
            errors.append(f"{os.path.basename(cur)}: {_why(e)}")
    removed_dirs, left_dirs = 0, []
    for d in reversed(last["dirs"]):
        try:
            os.rmdir(d)  # 비어 있을 때만 삭제됨
            removed_dirs += 1
        except OSError:
            left_dirs.insert(0, d)
    # 파일이 열려 있어 못 되돌린 것은 한 번 더 시도할 수 있게 남긴다. 예전에는 기록이 사라져 되돌릴 길이 없었다.
    # (두 번째도 안 되면 버린다. 계속 남기면 그 앞의 작업을 되돌릴 수 없다)
    failed = [m for m in reversed(failed) if os.path.exists(m[0])]
    if failed and not last.get("again"):
        UNDO_STACK.append({"moves": failed, "dirs": left_dirs, "again": True})
    dirs = set()
    for cur, old in last["moves"]:
        dirs.add(os.path.dirname(cur))
        dirs.add(os.path.dirname(old))
    dirs.update(last["dirs"])
    notify_shell_change(dirs)
    return restored, errors, removed_dirs


def make_dirs(folder, names, moves=None):
    """폴더를 한꺼번에 만든다. (선택적으로 파일을 그 폴더로 이동)

    - 이미 있는 폴더는 건너뛴다(덮어쓰지 않음)
    - 일부가 실패해도 나머지는 계속 진행하고, 실패 사유를 모아서 돌려준다
    - 만든 폴더·옮긴 파일을 undo 배치 1개로 묶어 '실행 취소'로 한 번에 되돌릴 수 있다"""
    base = os.path.realpath(folder)
    created_dirs = []   # 실제로 새로 만들어진 모든 폴더(중간 경로 포함) — 실행 취소용
    made, skipped, errors = 0, [], []

    total = len(names) + len(moves or [])
    for k, rel in enumerate(names):
        _at(k, total)
        rel = (rel or "").strip().strip("/\\")
        if not rel:
            continue
        try:
            path = safe_join(folder, rel)
        except ValueError as e:
            errors.append(str(e))
            continue
        if os.path.isdir(path):
            skipped.append(rel)
            continue
        if os.path.exists(path):
            errors.append(f"{rel}: 같은 이름의 파일이 이미 있어 폴더를 만들 수 없습니다")
            continue
        # 새로 생기는 상위 경로까지 기록해 둬야 실행 취소가 깨끗하게 된다
        missing, p = [], path
        while os.path.realpath(p) != base and not os.path.isdir(p):
            missing.append(p)
            p = os.path.dirname(p)
        try:
            os.makedirs(path, exist_ok=True)
            created_dirs.extend(reversed(missing))   # 상위 → 하위 순서
            made += 1
        except OSError as e:
            errors.append(f"{rel}: {e}")

    move_batch = []
    for k, m in enumerate(moves or []):
        _at(len(names) + k, total)
        src_name = m.get("src", "")
        if os.sep in src_name or "/" in src_name or src_name in (".", ".."):
            errors.append(f"잘못된 파일명: {src_name}")
            continue
        try:
            src = safe_join(folder, src_name)
            dst = safe_join(folder, m.get("dst", ""))
        except ValueError as e:
            errors.append(str(e))
            continue
        try:
            if not os.path.exists(src):
                errors.append(f"{src_name}: 파일을 찾을 수 없습니다")
                continue
            if os.path.exists(dst):
                errors.append(f"{src_name}: 대상 폴더에 같은 이름이 이미 있습니다")
                continue
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            _move(src, dst)
            move_batch.append((dst, src))
        except OSError as e:
            errors.append(f"{src_name}: {_why(e)}")

    if created_dirs or move_batch:
        UNDO_STACK.append({"moves": move_batch, "dirs": created_dirs})

    notify = {folder}
    notify.update(created_dirs)
    for dst, src in move_batch:
        notify.add(os.path.dirname(dst))
        notify.add(os.path.dirname(src))
    notify_shell_change(notify)
    return {"made": made, "skipped": len(skipped), "skippedNames": skipped[:20],
            "moved": len(move_batch), "errors": errors}


def open_in_explorer(path):
    """결과를 바로 확인할 수 있게 탐색기(Finder)에서 폴더를 연다."""
    if not path or not os.path.isdir(path):
        raise ValueError("폴더를 찾을 수 없습니다.")
    try:
        if os.name == "nt":
            os.startfile(path)                       # Windows 탐색기
        elif sys.platform == "darwin":
            subprocess.Popen(["open", path])         # macOS Finder
        else:
            subprocess.Popen(["xdg-open", path])     # Linux
    except OSError as e:
        raise RuntimeError(f"폴더를 열지 못했습니다: {e}")


# ---------------- PDF · 변환 도구 ----------------

# ---------- PDF·문서 부품을 필요할 때만 꺼내기 (빌드된 exe 전용) ----------
# onefile exe 는 켤 때마다 담긴 것을 모두 임시폴더에 푼다. 그래서 이름만 바꾸려고 켜도
# 75MB 짜리 PDF·이미지 부품이 풀리기를 기다려야 했다. 지금은 그 부품들을 exe 끝에
# zip 으로 붙여 두고(FileForge.spec), 처음 필요할 때 한 번만 풀어 다음부터 그대로 쓴다.
# exe 하나만 있으면 되고 인터넷도 필요 없는 것은 예전과 같다.
_LIBS_LOCK = threading.Lock()
_LIBS_MOUNTED = False


def _libs_ready(dest, infos):
    """풀어 둔 부품이 빠짐없이 있는지. 정리 프로그램이나 백신이 일부를 지웠을 수 있다."""
    try:
        return all(os.path.getsize(os.path.join(dest, i.filename)) == i.file_size for i in infos)
    except OSError:
        return False


def _unpack_libs(zf, infos, base, tag):
    """부품을 base/libs-<tag> 에 풀고 그 경로를 돌려준다. 이미 있으면 그대로 쓴다."""
    dest = os.path.join(base, "libs-" + tag)
    if _libs_ready(dest, infos):
        return dest
    os.makedirs(base, exist_ok=True)
    # 푸는 도중에 꺼져도 반쪽짜리가 남지 않도록, 다른 이름으로 다 푼 뒤 제 이름을 붙인다
    tmp = tempfile.mkdtemp(prefix="unpack-", dir=base)
    try:
        for i in infos:
            zf.extract(i, tmp)
        try:
            if os.path.isdir(dest):
                shutil.rmtree(dest)
            for left in range(9, -1, -1):   # 백신이 새 파일을 훑는 동안은 잠깐 막힐 수 있다
                try:
                    os.rename(tmp, dest)
                    break
                except OSError:
                    if not left or os.path.isdir(dest):
                        raise
                    time.sleep(0.3)
        except OSError:
            if not _libs_ready(dest, infos):
                return tmp                  # 제 이름을 못 붙여도 이번 실행에는 쓸 수 있다
        return dest
    finally:
        if os.path.isdir(dest) and os.path.isdir(tmp):
            shutil.rmtree(tmp, ignore_errors=True)


def _drop_old_libs(base, keep):
    """이전 버전이 풀어 둔 부품을 지운다. 쓰는 중이면 이름 바꾸기가 실패하므로 건드리지 않는다."""
    try:
        names = os.listdir(base)
    except OSError:
        return
    for name in names:
        path = os.path.join(base, name)
        if path == keep or not re.fullmatch(r"libs-[0-9a-f]{16}(\.old)?|unpack-\w+", name):
            continue
        try:
            os.rename(path, path + ".old")
        except OSError:
            continue
        shutil.rmtree(path + ".old", ignore_errors=True)


def mount_libs():
    """exe 에 붙어 있는 부품을 풀어 import 할 수 있게 한다. 소스로 실행 중이면 할 일이 없다."""
    global _LIBS_MOUNTED
    if _LIBS_MOUNTED or not getattr(sys, "frozen", False):
        return
    with _LIBS_LOCK:
        if _LIBS_MOUNTED:
            return
        import zipfile
        try:
            zf = zipfile.ZipFile(sys.executable)
        except (OSError, zipfile.BadZipFile):
            _LIBS_MOUNTED = True            # 부품을 따로 떼지 않은 빌드
            return
        with zf:
            infos = [i for i in zf.infolist() if not i.is_dir()]
            tag = zf.comment.decode("ascii", "replace")
            base = app_dir()
            try:
                dest = _unpack_libs(zf, infos, base, tag)
            except OSError:                 # 사용자 폴더에 못 쓰는 PC 면 임시폴더에 푼다
                base = os.path.join(tempfile.gettempdir(), "FileForge")
                dest = _unpack_libs(zf, infos, base, tag)
        for sub in ("", "win32", "pywin32_system32"):
            path = os.path.join(dest, sub) if sub else dest
            if os.path.isdir(path):
                sys.path.append(path)
                os.add_dll_directory(path)
        importlib.invalidate_caches()
        _LIBS_MOUNTED = True
        _drop_old_libs(base, dest)


def warm_up(names=()):
    """부품을 미리 준비해 첫 실행을 기다리지 않게 한다. 실패해도 실제로 쓸 때 다시 시도한다."""
    try:
        mount_libs()
        for name in names:
            importlib.import_module(name)
    except Exception:
        pass


def ensure_pkg(mod_name, pip_name=None):
    """필요한 라이브러리를 import; 없으면 pip로 자동 설치 후 재시도."""
    mount_libs()
    try:
        return importlib.import_module(mod_name)
    except ImportError:
        pass
    if getattr(sys, "frozen", False):  # 빌드된 앱: 라이브러리가 내장돼 있어야 함
        raise RuntimeError(f"필요한 구성요소({pip_name or mod_name})가 빠져 있습니다. 앱을 다시 설치해 주세요.")
    pip_name = pip_name or mod_name
    proc = subprocess.run([sys.executable, "-m", "pip", "install", "--user", pip_name],
                          capture_output=True, text=True, errors="replace", timeout=600)
    importlib.invalidate_caches()
    try:
        return importlib.import_module(mod_name)
    except ImportError:
        raise RuntimeError(f"{pip_name} 설치에 실패했습니다. 터미널에서 'pip3 install {pip_name}' 실행 후 다시 시도하세요.\n"
                           + (proc.stderr or "")[:300])


def _natkey(name):
    # 홀수 번째가 숫자 묶음이다. isdigit() 로 가리면 ①·² 도 숫자로 보고 int() 가 실패해 폴더가 아예 안 열렸다.
    return [int(t) if i % 2 else t.lower() for i, t in enumerate(re.split(r"(\d+)", name))]


def _unique_path(folder, name):
    """folder 안에서 겹치지 않는 파일 경로 (겹치면 _1, _2 …)"""
    base, ext = os.path.splitext(name)
    cand = os.path.join(folder, name)
    i = 1
    while os.path.exists(cand):
        cand = os.path.join(folder, f"{base}_{i}{ext}")
        i += 1
    return cand


def _out_path(folder, name, default, ext):
    """사용자가 적은 저장 이름으로 새 파일의 경로를 만든다. 못 쓰는 이름이면 까닭을 알린다.
    (윈도우에서 '보고서: 최종' 은 오류도 없이 이름이 '보고서' 인 빈 파일이 된다)"""
    name = (name or "").strip() or default
    stem, old = os.path.splitext(name)
    if old.lower() in (ext, ".xlsm"):       # 매크로는 옮기지 않으므로 .xlsm 으로 저장하면 엑셀이 열지 못한다
        name = stem
    why = check_dir_name(name + ext)
    if why:
        raise RuntimeError(f"저장 이름 '{name}' 을 쓸 수 없습니다. {why}")
    return _unique_path(folder, name + ext)


def _select_paths(folder, files, exts, order="asc"):
    """선택된 파일명들을 검증·정렬해 [(이름, 절대경로)] 반환. files 비면 폴더 내 해당 확장자 전체.

    order="keep" 이면 정렬하지 않고 받은 순서를 그대로 쓴다.
    (화면에서 드래그·번호로 직접 정한 순서를 그대로 반영하기 위함)"""
    if files:
        items = []
        for n in files:
            if os.sep in n or n in (".", ".."):
                raise ValueError(f"잘못된 파일명: {n}")
            p = safe_join(folder, n)
            if not os.path.isfile(p):
                raise ValueError(f"파일을 찾을 수 없습니다: {n}")
            items.append((n, p))
    else:
        listed = list_files(folder, set(exts))[0]
        items = [(f["name"], os.path.join(folder, f["name"])) for f in listed]
    if order != "keep":
        items.sort(key=lambda it: _natkey(it[0]), reverse=(order == "desc"))
    return items


def find_soffice():
    """LibreOffice 실행 파일 경로 탐색 (없으면 None)"""
    cands = [
        "/Applications/LibreOffice.app/Contents/MacOS/soffice",
        r"C:\Program Files\LibreOffice\program\soffice.exe",
        r"C:\Program Files (x86)\LibreOffice\program\soffice.exe",
    ]
    for c in cands:
        if os.path.isfile(c):
            return c
    for name in ("soffice", "libreoffice"):
        p = shutil.which(name)
        if p:
            return p
    return None


def find_gs():
    for name in ("gs", "gswin64c", "gswin32c"):
        p = shutil.which(name)
        if p:
            return p
    return None


def _parse_page_ranges(spec, total, fname):
    """'1-5, 7-8' → [0,1,2,3,4,6,7] (0-기반 인덱스). 빈 값이면 None(=전체 페이지)."""
    spec = (spec or "").strip()
    if not spec:
        return None
    pages = []
    for part in spec.replace(" ", "").split(","):
        if not part:
            continue
        if "-" in part:
            a, _, b = part.partition("-")
            try:
                a, b = int(a), int(b)
            except ValueError:
                raise RuntimeError(f"{fname}: 페이지 범위 형식이 잘못되었습니다 → '{part}' (예: 1-5)")
            if a < 1 or b < 1 or a > b:
                raise RuntimeError(f"{fname}: 페이지 범위가 잘못되었습니다 → '{part}'")
            if b > total:
                raise RuntimeError(f"{fname}: {total}페이지뿐인데 {b}페이지를 요청했습니다.")
            pages.extend(range(a - 1, b))
        else:
            try:
                n = int(part)
            except ValueError:
                raise RuntimeError(f"{fname}: 페이지 번호가 잘못되었습니다 → '{part}'")
            if n < 1 or n > total:
                raise RuntimeError(f"{fname}: {total}페이지뿐인데 {n}페이지를 요청했습니다.")
            pages.append(n - 1)
    return pages or None


def _pdf_page_count(reader):
    """pypdf reader의 페이지 수. 읽지 못하면 0을 돌려준다."""
    try:
        return len(reader.pages)
    except Exception:
        return 0


def _repair_pdf_bytes(path, fname):
    """구조가 깨진 PDF를 PyMuPDF로 페이지 단위로 새 문서에 옮겨 담아 복구한다.
    (원본 파일은 절대 건드리지 않는다.) 복구 결과를 '메모리 위의 바이트'로 반환.

    임시 파일을 쓰지 않는 이유: 윈도우에서는 pypdf가 연 파일을 삭제할 수 없어
    임시 파일이 %TEMP% 폴더에 계속 쌓인다. 메모리로 처리하면 그런 찌꺼기가 없다."""
    fitz = ensure_pkg("fitz", "pymupdf")
    src = fitz.open(path)
    try:
        if getattr(src, "needs_pass", False):
            raise RuntimeError(f"{fname}: 열기 암호가 걸린 PDF입니다. 암호를 풀어 저장한 뒤 다시 시도해 주세요.")
        out = fitz.open()
        try:
            out.insert_pdf(src)
            if out.page_count == 0:
                raise RuntimeError("페이지 없음")
            data = out.tobytes(deflate=True)
        finally:
            out.close()
    finally:
        src.close()
    return data


@contextlib.contextmanager
def open_pdf(path, fname=None):
    """PDF 한 개를 pypdf로 안전하게 연다.  사용: with open_pdf(경로) as (reader, 복구여부):

    pypdf는 파일 내부 목차(xref)가 깨진 PDF를 만나면 오류를 내지 않고 조용히
    '페이지 0개'로 읽어버린다. (스캐너·한글·관공서 시스템에서 만든 PDF에서 종종 발생)
    그래서 페이지가 0개거나 읽기에 실패하면 PyMuPDF로 구조를 복구한 임시본을 만들어
    그것을 대신 연다. 임시본은 작업이 끝나면 자동 삭제된다."""
    pypdf = ensure_pkg("pypdf")
    fname = fname or os.path.basename(path)
    try:
        if os.path.getsize(path) == 0:
            raise RuntimeError(f"{fname}: 내용이 없는 빈 파일(0바이트)입니다. "
                               "파일이 제대로 복사·다운로드됐는지 확인해 주세요.")
    except OSError:
        pass
    n = 0
    reader = None
    try:
        reader = pypdf.PdfReader(path)
        if reader.is_encrypted:
            # 편집만 제한된 PDF는 빈 암호로 열린다. 열기 암호가 걸린 것은 여기서 걸러낸다.
            try:
                unlocked = reader.decrypt("")
            except Exception:
                unlocked = 0
            if not unlocked:
                raise RuntimeError(f"{fname}: 열기 암호가 걸린 PDF입니다. "
                                   "암호를 풀어 저장한 뒤 다시 시도해 주세요.")
        n = _pdf_page_count(reader)
    except RuntimeError:
        raise
    except Exception:
        n = 0
    if n > 0:
        yield reader, False
        return

    # --- 여기부터 자동 복구 (메모리에서 처리하므로 임시 파일 찌꺼기가 남지 않는다) ---
    cannot_read = (f"{fname}: PDF를 읽을 수 없습니다. 파일이 손상되었거나 PDF가 아닐 수 있습니다.\n"
                   "크롬 등에서 열어 '인쇄 → PDF로 저장'으로 다시 만든 뒤 시도해 주세요.")
    buf = None
    try:
        buf = io.BytesIO(_repair_pdf_bytes(path, fname))
        reader = pypdf.PdfReader(buf)
        if _pdf_page_count(reader) == 0:
            raise RuntimeError("페이지 없음")
    except RuntimeError as e:
        if "열기 암호" in str(e):
            raise
        raise RuntimeError(cannot_read)
    except Exception:
        raise RuntimeError(cannot_read)
    try:
        yield reader, True
    finally:
        buf.close()


def pdf_merge(folder, files, order, out_name, ranges=None):
    pypdf = ensure_pkg("pypdf")
    items = _select_paths(folder, files, ["pdf"], order)
    if len(items) < 2:
        raise RuntimeError("병합하려면 PDF를 2개 이상 선택하세요.")
    out_path = _out_path(folder, out_name, "병합", ".pdf")
    ranges = ranges or {}
    writer = pypdf.PdfWriter()
    total_pages = 0
    repaired = []          # 구조가 깨져 자동 복구한 파일 목록
    # ExitStack: 복구용 임시본을 병합이 끝날 때까지 살려두고 마지막에 한꺼번에 정리한다
    with contextlib.ExitStack() as stack:
        for k, (name, path) in enumerate(items):
            _at(k, len(items), scale=0.85)
            try:
                reader, was_fixed = stack.enter_context(open_pdf(path, name))
                if was_fixed:
                    repaired.append(name)
                sel = _parse_page_ranges(ranges.get(name), len(reader.pages), name)
                if sel is None:
                    sel = range(len(reader.pages))
                for i, idx in enumerate(sel):
                    _at(k, len(items), i / len(sel), scale=0.85)
                    writer.add_page(reader.pages[idx])
                    total_pages += 1
            except RuntimeError:
                raise  # 페이지 범위 오류·암호 안내 등은 그대로 전달
            except Exception as e:
                raise RuntimeError(f"{name} 읽기 실패: {e}")
    _prog(0.85, "저장하는 중")
    with open(out_path, "wb") as fh:
        writer.write(fh)
    return {"output": os.path.basename(out_path), "count": len(items),
            "pages": total_pages, "order": order, "repaired": repaired}


def pdf_split(folder, file, pages_per):
    pypdf = ensure_pkg("pypdf")
    if not file or os.sep in file or file in (".", ".."):
        raise ValueError("분할할 PDF를 1개 선택하세요.")
    path = safe_join(folder, file)
    if not os.path.isfile(path):
        raise ValueError("파일을 찾을 수 없습니다.")
    try:
        pages_per = int(pages_per)
    except (TypeError, ValueError):
        raise RuntimeError("분할 기준 페이지 수를 숫자로 입력하세요.")
    if pages_per < 1:
        raise RuntimeError("분할 기준 페이지 수는 1 이상이어야 합니다.")
    # open_pdf: 구조가 깨져 pypdf가 페이지를 0개로 읽는 PDF도 자동 복구해서 열어 준다
    with open_pdf(path, os.path.basename(path)) as (reader, repaired):
        total = len(reader.pages)
        if total <= pages_per:
            raise RuntimeError(f"전체 {total}페이지뿐이라 {pages_per}페이지 기준으로 나눌 필요가 없습니다.")
        base = os.path.splitext(os.path.basename(path))[0]
        outdir = _unique_path(folder, base + "_분할")
        os.makedirs(outdir, exist_ok=True)
        parts = 0
        for idx, start in enumerate(range(0, total, pages_per), 1):
            writer = pypdf.PdfWriter()
            end = min(start + pages_per, total)
            _prog(start / total, f"{start:,}/{total:,}쪽")
            for p in range(start, end):
                writer.add_page(reader.pages[p])
            part = os.path.join(outdir, f"{base}_{idx:03d}_p{start + 1}-{end}.pdf")
            with open(part, "wb") as fh:
                writer.write(fh)
            parts += 1
    return {"folder": os.path.basename(outdir), "parts": parts, "total_pages": total,
            "repaired": [os.path.basename(path)] if repaired else []}


def pdf_delete_pages(folder, file, spec):
    """PDF에서 지정한 페이지/구간(예: '1-3, 5, 8-10')을 삭제한 새 PDF를 만든다. (원본 유지)"""
    pypdf = ensure_pkg("pypdf")
    if not file or os.sep in file or file in (".", ".."):
        raise ValueError("페이지를 삭제할 PDF를 1개 선택하세요.")
    path = safe_join(folder, file)
    if not os.path.isfile(path):
        raise ValueError("파일을 찾을 수 없습니다.")
    with open_pdf(path, os.path.basename(path)) as (reader, repaired):
        total = len(reader.pages)
        sel = _parse_page_ranges(spec, total, os.path.basename(path))
        if not sel:
            raise RuntimeError("삭제할 페이지를 입력하세요. (예: 1-3, 5, 8-10)")
        delset = set(sel)
        keep = [i for i in range(total) if i not in delset]
        if not keep:
            raise RuntimeError("모든 페이지를 삭제할 수는 없습니다. 최소 1페이지는 남겨야 합니다.")
        writer = pypdf.PdfWriter()
        for k, i in enumerate(keep):
            _prog(k / len(keep) * 0.85, f"{k:,}/{len(keep):,}쪽")
            writer.add_page(reader.pages[i])
        _prog(0.85, "저장하는 중")
        base, ext = os.path.splitext(os.path.basename(path))
        out_path = _unique_path(folder, f"{base}_페이지삭제{ext}")
        with open(out_path, "wb") as fh:
            writer.write(fh)
    return {"output": os.path.basename(out_path), "removed": len(delset),
            "remaining": len(keep), "total": total,
            "repaired": [os.path.basename(path)] if repaired else []}


def _frames(path):
    """이미지 파일의 장면들을 보이는 방향 그대로 하나씩 돌려준다.

    - 휴대폰 사진은 눕혀 저장하고 '돌려서 보라'는 표시만 붙인다. 실제로 돌려 놓지 않으면 결과가 눕는다.
    - 팩스·스캔 TIFF 는 한 파일에 여러 장이 들어 있다. 다른 형식의 여러 장(움직이는 GIF,
      휴대폰 JPG 에 딸린 보조 사진)은 첫 장만 쓴다."""
    from PIL import Image, ImageOps
    with Image.open(path) as im:
        for i in range(getattr(im, "n_frames", 1) if im.format == "TIFF" else 1):
            if i:
                im.seek(i)
            yield ImageOps.exif_transpose(im)


def _on_white(im):
    """투명한 곳을 흰색으로 채운 RGB 이미지. 그냥 바꾸면 투명한 곳이 검게 나온다."""
    from PIL import Image
    if im.mode in ("RGBA", "LA", "PA") or "transparency" in im.info:
        im = im.convert("RGBA")
        bg = Image.new("RGB", im.size, (255, 255, 255))
        bg.paste(im, mask=im.getchannel("A"))
        return bg
    return im if im.mode == "RGB" else im.convert("RGB")


def images_to_pdf(folder, files, order, out_name):
    ensure_pkg("PIL", "Pillow")
    pypdf = ensure_pkg("pypdf")
    items = _select_paths(folder, files,
                          ["jpg", "jpeg", "png", "bmp", "tif", "tiff", "gif", "webp"], order)
    if not items:
        raise RuntimeError("이미지 파일을 선택하세요.")
    out_path = _out_path(folder, out_name, "이미지병합", ".pdf")
    # 한 장씩 PDF 로 만들어 이어 붙인다. 모두 펼쳐 들고 있으면 휴대폰 사진 100장에 메모리가 3GB 넘게 든다.
    writer = pypdf.PdfWriter()
    for k, (name, path) in enumerate(items):
        _at(k, len(items), scale=0.95)
        try:
            for im in _frames(path):
                page = io.BytesIO()
                _on_white(im).save(page, "PDF")
                writer.append(page)
        except Exception as e:
            raise RuntimeError(f"{name} 열기 실패: {e}")
    _prog(0.95, "저장하는 중")
    with open(out_path, "wb") as fh:
        writer.write(fh)
    return {"output": os.path.basename(out_path), "count": len(items)}


def pdf_to_images(folder, files, fmt, dpi):
    """선택한 PDF의 각 페이지를 이미지(JPG/PNG)로 저장. 파일명은 원본 그대로 유지하고,
    여러 페이지면 이름_1, 이름_2… 로 저장한다. (원본 PDF는 그대로 둠)"""
    ensure_pkg("PIL", "Pillow")
    f = (fmt or "jpg").lower()
    ext = "png" if f == "png" else ("jpeg" if f == "jpeg" else "jpg")
    save_fmt = "PNG" if ext == "png" else "JPEG"
    try:
        dpi = int(dpi)
    except (TypeError, ValueError):
        dpi = 150
    dpi = max(50, min(600, dpi))
    items = _select_paths(folder, files, ["pdf"])
    if not items:
        raise RuntimeError("PDF 파일을 선택하세요.")
    results = []
    total = 0
    for k, (name, path) in enumerate(items):
        try:
            count = len(_pdf_pages_to_images(path, folder, ext, save_fmt, dpi, (k, len(items))))
            total += count
            results.append({"name": name, "count": count})
        except Exception as e:
            results.append({"name": name, "error": str(e)})
    return {"results": results, "fmt": ext, "total": total}


def _save_image_as(im, out_path, save_fmt):
    """PIL 이미지를 JPEG/PNG로 저장. JPEG는 투명 배경을 흰색으로 평면화."""
    if save_fmt == "JPEG":
        _on_white(im).save(out_path, "JPEG", quality=90)
    else:  # PNG
        if im.mode == "P":
            im = im.convert("RGBA")
        elif im.mode == "CMYK":             # 인쇄용 색은 PNG 로 저장할 수 없다
            im = im.convert("RGB")
        im.save(out_path, "PNG")


def _pdf_pages_to_images(path, folder, ext, save_fmt, dpi, at):
    """PDF 한 개의 모든 페이지를 이미지로 저장하고 저장된 파일명 목록 반환.
    at 은 (몇 번째 파일, 전체 파일 수) — 진행률을 알리는 데 쓴다.
    이름은 원본 그대로, 여러 페이지면 이름_1, 이름_2… 로 저장."""
    fitz = ensure_pkg("fitz", "pymupdf")
    from PIL import Image
    doc = fitz.open(path)
    outs = []
    try:
        if doc.needs_pass:
            raise RuntimeError("열기 암호가 걸린 PDF입니다. 암호를 풀어 저장한 뒤 다시 시도해 주세요.")
        n = doc.page_count
        base = os.path.splitext(os.path.basename(path))[0]
        width = len(str(n))          # 페이지 번호 자릿수 (예: 12페이지 → 2자리)
        mat = fitz.Matrix(dpi / 72.0, dpi / 72.0)   # 72dpi 기준 확대 배율
        for i in range(n):
            _at(*at, i / n, f"{i:,}/{n:,}쪽")
            pix = doc.load_page(i).get_pixmap(matrix=mat, alpha=False)
            im = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
            out_name = f"{base}.{ext}" if n == 1 else f"{base}_{str(i + 1).zfill(width)}.{ext}"
            out_path = _unique_path(folder, out_name)
            _save_image_as(im, out_path, save_fmt)
            outs.append(os.path.basename(out_path))
    finally:
        doc.close()
    return outs


def images_convert(folder, files, fmt, dpi=150):
    """선택한 이미지·PDF를 JPG/JPEG/PNG 중 고른 형식으로 일괄 변환한다.
    파일명(확장자 제외)은 그대로 두고, PDF와 여러 장짜리 TIFF는 페이지별로 이름_1, 이름_2… 로 저장한다.
    (원본은 유지 · HEIC/HEIF도 지원 · 투명 배경은 흰색으로 채움)"""
    ensure_pkg("PIL", "Pillow")
    f = (fmt or "jpg").lower()
    if f not in ("jpg", "jpeg", "png"):
        raise RuntimeError("형식은 JPG, JPEG, PNG 중에서 선택하세요.")
    save_fmt = "PNG" if f == "png" else "JPEG"
    try:
        dpi = int(dpi)
    except (TypeError, ValueError):
        dpi = 150
    dpi = max(50, min(600, dpi))
    items = _select_paths(folder, files,
                          ["jpg", "jpeg", "png", "bmp", "gif", "tif", "tiff", "webp",
                           "heic", "heif", "pdf"])
    if not items:
        raise RuntimeError("이미지 또는 PDF 파일을 선택하세요.")
    # HEIC/HEIF가 포함돼 있으면 열기 지원 등록.
    # pi-heif 와 pillow-heif 는 같은 프로젝트이고 읽은 결과도 같다. 다만 pi-heif 는
    # '저장'용 인코더(libx265, 21MB)가 빠진 가벼운 빌드라, HEIC 를 읽기만 하는
    # 이 앱에는 그쪽이 알맞다. 없으면 예전처럼 pillow-heif 를 쓴다.
    if any(os.path.splitext(p)[1].lower() in (".heic", ".heif") for _, p in items):
        try:
            import pi_heif as heif
        except ImportError:
            heif = ensure_pkg("pillow_heif", "pillow-heif")
        heif.register_heif_opener()
    results = []
    ok = 0
    for k, (name, path) in enumerate(items):
        _at(k, len(items))
        try:
            if path.lower().endswith(".pdf"):
                outs = _pdf_pages_to_images(path, folder, f, save_fmt, dpi, (k, len(items)))
            else:
                base = os.path.splitext(os.path.basename(path))[0]
                outs = []
                with contextlib.closing(_frames(path)) as frames:
                    im, more = next(frames), next(frames, None)
                    while im is not None:
                        num = f"_{len(outs) + 1}" if more is not None or outs else ""
                        out_path = _unique_path(folder, f"{base}{num}.{f}")
                        _save_image_as(im, out_path, save_fmt)
                        outs.append(os.path.basename(out_path))
                        im, more = more, next(frames, None)
            ok += 1
            results.append({"name": name, "output": outs[0] if outs else "", "count": len(outs)})
        except Exception as e:
            results.append({"name": name, "error": str(e)})
    return {"results": results, "fmt": f, "count": ok}


def compress_pdf(folder, files, level):
    items = _select_paths(folder, files, ["pdf"])
    if not items:
        raise RuntimeError("PDF 파일을 선택하세요.")
    gs = find_gs()
    results = []
    for k, (name, path) in enumerate(items):
        _at(k, len(items))
        base, ext = os.path.splitext(name)
        out_path = _unique_path(folder, f"{base}_압축{ext}")
        before = os.path.getsize(path)
        try:
            if gs:
                setting = {"high": "/screen", "medium": "/ebook", "low": "/printer"}.get(level, "/ebook")
                r = subprocess.run([gs, "-sDEVICE=pdfwrite", "-dCompatibilityLevel=1.4",
                                    f"-dPDFSETTINGS={setting}", "-dNOPAUSE", "-dBATCH", "-dQUIET",
                                    "-sOutputFile=" + out_path.replace("%", "%%"), path],   # % 는 쪽 번호 자리로 읽힌다
                                   capture_output=True, text=True, errors="replace", timeout=600)
                if r.returncode != 0 or not os.path.exists(out_path):
                    results.append({"name": name, "error": "압축 실패"})
                    continue
            else:
                pypdf = ensure_pkg("pypdf")
                with open_pdf(path, name) as (reader, _fixed):
                    writer = pypdf.PdfWriter()
                    for page in reader.pages:
                        writer.add_page(page)
                    # compress_content_streams()는 PdfWriter에 속한 페이지에만 호출 가능
                    # (최신 pypdf에서 reader 페이지에 직접 호출하면 ValueError 발생)
                    n = len(writer.pages)
                    for i, page in enumerate(writer.pages):
                        _at(k, len(items), 0.1 + 0.85 * i / n, f"{i:,}/{n:,}쪽")
                        page.compress_content_streams()
                    with open(out_path, "wb") as fh:
                        writer.write(fh)
            after = os.path.getsize(out_path)
            results.append({"name": name, "output": os.path.basename(out_path),
                            "before": before, "after": after,
                            "saved": round((1 - after / before) * 100, 1) if before else 0})
        except Exception as e:
            results.append({"name": name, "error": str(e)})
    return {"results": results, "engine": "ghostscript" if gs else "pypdf"}


def excel_to_pdf(folder, files):
    soffice = find_soffice()
    if not soffice:
        raise RuntimeError("엑셀→PDF 변환에는 LibreOffice(무료)가 필요합니다.\n"
                           "https://www.libreoffice.org/download 에서 설치하거나, "
                           "맥은 터미널에서 'brew install --cask libreoffice' 후 다시 시도하세요.")
    items = _select_paths(folder, files, ["xlsx", "xls", "xlsm", "ods", "csv"])
    if not items:
        raise RuntimeError("엑셀 파일을 선택하세요.")
    results = []
    for k, (name, path) in enumerate(items):
        _at(k, len(items))
        try:
            with tempfile.TemporaryDirectory() as td:
                r = subprocess.run([soffice, "--headless", "--convert-to", "pdf", "--outdir", td, path],
                                   capture_output=True, text=True, errors="replace", timeout=600)
                produced = os.path.join(td, os.path.splitext(os.path.basename(path))[0] + ".pdf")
                if os.path.exists(produced):
                    dst = _unique_path(folder, os.path.splitext(name)[0] + ".pdf")
                    shutil.move(produced, dst)
                    results.append({"name": name, "output": os.path.basename(dst)})
                else:
                    results.append({"name": name, "error": (r.stderr or "변환 실패")[:200]})
        except Exception as e:
            results.append({"name": name, "error": str(e)})
    return {"results": results}


# 변환하려고 띄운 한글·워드의 프로세스 번호. 응답이 없을 때 이것만 골라 닫는다.
_HELPERS = set()


def _pids(exe):
    """이름이 exe 인 프로세스 번호들 (Windows)."""
    import ctypes
    from ctypes import wintypes

    class Entry(ctypes.Structure):
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("pid", wintypes.DWORD),
                    ("heap", ctypes.c_size_t), ("module", wintypes.DWORD), ("threads", wintypes.DWORD),
                    ("parent", wintypes.DWORD), ("pri", ctypes.c_long), ("flags", wintypes.DWORD),
                    ("name", wintypes.WCHAR * 260)]
    k = ctypes.WinDLL("kernel32")
    k.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    for fn in (k.Process32FirstW, k.Process32NextW):
        fn.argtypes = [wintypes.HANDLE, ctypes.POINTER(Entry)]
    k.CloseHandle.argtypes = [wintypes.HANDLE]
    snap = k.CreateToolhelp32Snapshot(2, 0)
    found, e = set(), Entry()
    e.dwSize = ctypes.sizeof(Entry)
    ok = k.Process32FirstW(snap, ctypes.byref(e))
    while ok:
        if e.name.lower() == exe:
            found.add(e.pid)
        ok = k.Process32NextW(snap, ctypes.byref(e))
    k.CloseHandle(snap)
    return found


def _start_helper(exe, make):
    """make() 로 한글·워드를 띄우고, 새로 생긴 프로세스를 기억해 둔다.
    그 순간 사용자도 같은 프로그램을 켜서 어느 쪽인지 모르면 기억하지 않는다(남의 창을 닫지 않도록)."""
    before = _pids(exe)
    obj = make()
    new = _pids(exe) - before
    if len(new) == 1:
        _HELPERS.update(new)
    return obj


def _kill_helpers():
    """응답 없는 변환이 남긴 한글·워드를 닫는다. 사용자가 연 창은 대상이 아니다."""
    for pid in list(_HELPERS):
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
    _HELPERS.clear()


@contextlib.contextmanager
def _com_thread():
    """요청마다 처리하는 스레드가 달라서, 한글·워드를 부르기 전에 그 스레드를 매번 준비해야 한다.
    이것이 없으면 두 번째 변환부터 '한글(워드)이 설치돼 있지 않다'며 실패하고, 앱을 다시 켜야 풀렸다."""
    ready = False
    if os.name == "nt":
        try:
            ensure_pkg("pythoncom", "pywin32").CoInitialize()
            ready = True
        except Exception:
            pass                        # pywin32 가 없으면 LibreOffice 로 넘어간다
    try:
        yield
    finally:
        _HELPERS.clear()                # 정상으로 끝났으면 이미 스스로 닫혔다
        if ready:
            import gc
            gc.collect()                # 남은 COM 객체를 먼저 놓은 뒤 정리한다
            sys.modules["pythoncom"].CoUninitialize()


def find_hwp_com():
    """한글(Hancom Office) COM 객체 생성 시도. 실패하면 None.
    윈도우 + 한글 설치 + pywin32 가 있어야 동작한다."""
    if os.name != "nt":
        return None
    try:
        import win32com.client as win32
    except ImportError:
        try:
            ensure_pkg("win32com.client", "pywin32")
            import win32com.client as win32
        except Exception:
            return None
    try:
        hwp = _start_helper("hwp.exe", lambda: win32.Dispatch("HWPFrame.HwpObject"))
    except Exception:
        return None  # 한글이 설치돼 있지 않음
    # 파일 열기 시 뜨는 자동화 보안 경고창 억제 (보안 모듈이 등록돼 있을 때 동작)
    try:
        hwp.RegisterModule("FilePathCheckDLL", "FilePathCheckerModule")
    except Exception:
        pass
    return hwp


def _hwp_save_pdf(hwp, out_path):
    """현재 열려 있는 한글 문서를 PDF로 저장. 성공 시 True."""
    # 방법 1: SaveAs 직접 호출 (대부분의 한글 버전에서 동작)
    try:
        hwp.SaveAs(out_path, "PDF")
        if os.path.exists(out_path):
            return True
    except Exception:
        pass
    # 방법 2: FileSaveAsPdf 액션 (방법 1이 안 먹는 버전 대비)
    try:
        pset = hwp.HParameterSet.HFileOpenSave
        hwp.HAction.GetDefault("FileSaveAsPdf", pset.HSet)
        pset.filename = out_path
        pset.Format = "PDF"
        hwp.HAction.Execute("FileSaveAsPdf", pset.HSet)
    except Exception:
        pass
    return os.path.exists(out_path)


# 한글 문서와 한글 서식 파일. .hwt 는 .hwp, .hwtx 는 .hwpx 와 속 구조가 같아 한글이 똑같이 연다.
HWP_EXTS = ["hwp", "hwpx", "hwt", "hwtx"]


def hwp_to_pdf(folder, files):
    """한글 문서(.hwp/.hwpx/.hwt/.hwtx)를 PDF로 변환.
    1순위: 한글(Hancom Office) COM 자동화 — 서식을 그대로 재현
    2순위: LibreOffice — 한글이 없을 때 (복잡한 서식은 일부 차이가 날 수 있음)
    """
    items = _select_paths(folder, files, HWP_EXTS)
    if not items:
        raise RuntimeError("한글 파일(.hwp·.hwpx·.hwt·.hwtx)을 선택하세요.")

    _prog(0, "한글을 여는 중")
    hwp = find_hwp_com()
    if hwp is not None:
        results = []
        try:
            for k, (name, path) in enumerate(items):
                _at(k, len(items), 0.05, "문서를 읽는 중")
                try:
                    out_path = _unique_path(folder, os.path.splitext(name)[0] + ".pdf")
                    hwp.Open(path, "", "forceopen:true")
                    _at(k, len(items), 0.5, "PDF 로 저장하는 중")
                    if _hwp_save_pdf(hwp, out_path):
                        results.append({"name": name, "output": os.path.basename(out_path)})
                    else:
                        results.append({"name": name, "error": "PDF 저장 실패"})
                    try:
                        hwp.Clear(1)  # 저장하지 않고 문서 닫기
                    except Exception:
                        pass
                except Exception as e:
                    results.append({"name": name, "error": str(e)})
        finally:
            try:
                hwp.Quit()
            except Exception:
                pass
        return {"results": results, "engine": "hancom"}

    # ----- 한글이 없으면 LibreOffice 폴백 -----
    soffice = find_soffice()
    if not soffice:
        raise RuntimeError("한글→PDF 변환에는 한글(아래아한글) 또는 LibreOffice가 필요합니다.\n"
                           "· 한글이 설치돼 있으면 자동으로 사용합니다.\n"
                           "· 없으면 https://www.libreoffice.org/download 에서 LibreOffice(무료)를 설치한 뒤 다시 시도하세요.")
    results = []
    for k, (name, path) in enumerate(items):
        _at(k, len(items))
        try:
            with tempfile.TemporaryDirectory() as td:
                r = subprocess.run([soffice, "--headless", "--convert-to", "pdf", "--outdir", td, path],
                                   capture_output=True, text=True, errors="replace", timeout=600)
                produced = os.path.join(td, os.path.splitext(os.path.basename(path))[0] + ".pdf")
                if os.path.exists(produced):
                    dst = _unique_path(folder, os.path.splitext(name)[0] + ".pdf")
                    shutil.move(produced, dst)
                    results.append({"name": name, "output": os.path.basename(dst)})
                else:
                    results.append({"name": name,
                                    "error": (r.stderr or "변환 실패 (이 한글 형식은 LibreOffice가 지원하지 않을 수 있습니다)")[:200]})
        except Exception as e:
            results.append({"name": name, "error": str(e)})
    return {"results": results, "engine": "libreoffice"}


# ---------------- 워드 → PDF ----------------
# 워드가 여는 보편적인 문서 형식. 서식 파일(.dot/.dotx/.dotm)도 문서처럼 PDF 로 만든다.
WORD_EXTS = ["doc", "docx", "docm", "dot", "dotx", "dotm", "rtf", "odt"]


def find_word_com():
    """Microsoft Word COM 객체를 '새 인스턴스'로 만든다. Word 가 없으면 None.

    사용자가 열어 둔 Word 에 붙으면, 변환을 마치고 닫을 때 그 창까지 닫힐 수 있다.
    그래서 늘 따로 떨어진 Word 를 띄워 쓰고, 끝나면 그것만 닫는다."""
    if os.name != "nt":
        return None
    try:
        import win32com.client as win32
    except ImportError:
        try:
            ensure_pkg("win32com.client", "pywin32")
            import win32com.client as win32
        except Exception:
            return None
    try:
        word = _start_helper("winword.exe", lambda: win32.DispatchEx("Word.Application"))
    except Exception:
        return None                          # Word 가 설치돼 있지 않음
    try:
        word.Visible = False
        word.DisplayAlerts = 0               # 확인 창을 띄우지 않는다 (wdAlertsNone)
        word.AutomationSecurity = 3          # .docm/.dotm 의 매크로를 실행하지 않는다 (ForceDisable)
    except Exception:
        pass
    return word


def _word_error(e):
    """Word COM 오류를 사람이 읽을 수 있는 한 줄로 바꾼다."""
    text = ""
    try:
        info = e.args[2]                     # (코드, 출처, 설명, …)
        if info and info[2]:
            text = str(info[2])
    except Exception:
        pass
    text = (text or str(e)).strip()
    if "암호" in text or "password" in text.lower():
        return "여는 암호가 걸린 문서입니다. 워드에서 암호를 풀어 저장한 뒤 다시 시도하세요."
    return text[:200]


def _soffice_to_pdf(folder, items, soffice, fail_msg):
    """LibreOffice 로 파일마다 PDF 를 만들어 folder 에 저장하고 결과 목록을 돌려준다."""
    results = []
    for k, (name, path) in enumerate(items):
        _at(k, len(items))
        try:
            with tempfile.TemporaryDirectory() as td:
                r = subprocess.run([soffice, "--headless", "--convert-to", "pdf", "--outdir", td, path],
                                   capture_output=True, text=True, errors="replace", timeout=600)
                produced = os.path.join(td, os.path.splitext(os.path.basename(path))[0] + ".pdf")
                if os.path.exists(produced):
                    dst = _unique_path(folder, os.path.splitext(name)[0] + ".pdf")
                    shutil.move(produced, dst)
                    results.append({"name": name, "output": os.path.basename(dst)})
                else:
                    results.append({"name": name, "error": (r.stderr or fail_msg)[:200]})
        except Exception as e:
            results.append({"name": name, "error": str(e)})
    return results


def word_to_pdf(folder, files):
    """워드 문서(.docx/.doc/.docm/.dot/.dotx/.dotm/.rtf/.odt)를 PDF로 변환.
    1순위: Microsoft Word — 서식을 그대로 재현
    2순위: LibreOffice — Word 가 없을 때 (복잡한 서식은 일부 차이가 날 수 있음)
    원본은 그대로 두고, 같은 이름의 PDF 를 만든다(이미 있으면 _1, _2 …)."""
    items = _select_paths(folder, files, WORD_EXTS)
    if not items:
        raise RuntimeError("워드 파일(.docx·.doc 등)을 선택하세요.")

    _prog(0, "워드를 여는 중")
    word = find_word_com()
    if word is not None:
        results = []
        try:
            for k, (name, path) in enumerate(items):
                _at(k, len(items), 0.05, "문서를 읽는 중")
                doc = None
                try:
                    out_path = _unique_path(folder, os.path.splitext(name)[0] + ".pdf")
                    # PasswordDocument 에 아무 값이나 넣어 두면, 여는 암호가 걸린 문서에서
                    # 암호 입력 창을 띄우고 멈추는 대신 곧바로 오류가 난다. 암호 없는 문서는 이 값을 무시한다.
                    doc = word.Documents.Open(path, ConfirmConversions=False, ReadOnly=True,
                                              AddToRecentFiles=False, PasswordDocument="fileforge-no-pw",
                                              Visible=False, NoEncodingDialog=True)
                    _at(k, len(items), 0.5, "PDF 로 저장하는 중")
                    doc.ExportAsFixedFormat(out_path, 17)          # 17 = PDF
                    if os.path.exists(out_path):
                        results.append({"name": name, "output": os.path.basename(out_path)})
                    else:
                        results.append({"name": name, "error": "PDF 저장 실패"})
                except Exception as e:
                    results.append({"name": name, "error": _word_error(e)})
                finally:
                    if doc is not None:
                        try:
                            doc.Close(SaveChanges=0)               # 원본은 저장하지 않고 닫는다
                        except Exception:
                            pass
        finally:
            try:
                word.Quit(SaveChanges=0)
            except Exception:
                pass
        return {"results": results, "engine": "word"}

    # ----- Word 가 없으면 LibreOffice -----
    soffice = find_soffice()
    if not soffice:
        raise RuntimeError("워드→PDF 변환에는 Microsoft Word 또는 LibreOffice가 필요합니다.\n"
                           "· Word가 설치돼 있으면 자동으로 사용합니다.\n"
                           "· 없으면 https://www.libreoffice.org/download 에서 LibreOffice(무료)를 설치한 뒤 다시 시도하세요.")
    return {"results": _soffice_to_pdf(folder, items, soffice, "변환 실패"), "engine": "libreoffice"}


# ---------------- 엑셀 합치기 도구 ----------------

def _sanitize_sheet_title(title, used):
    """엑셀 시트 이름 규칙(31자·금지문자)에 맞추고, 중복되면 _2, _3… 으로 구분."""
    bad = set('\\/?*[]:')
    t = "".join("_" if c in bad else c for c in (title or "Sheet")).strip() or "Sheet"
    t = t[:31]
    base, i = t, 2
    while t.lower() in used:
        suffix = f"_{i}"
        t = base[:31 - len(suffix)] + suffix
        i += 1
    used.add(t.lower())
    return t


def _copy_sheet_content(src_ws, dst_ws):
    """워크시트의 값·서식·열너비·병합셀을 다른 워크북의 시트로 복사."""
    from copy import copy
    for row in src_ws.iter_rows():
        for cell in row:
            nc = dst_ws.cell(row=cell.row, column=cell.column, value=cell.value)
            if cell.has_style:
                nc.font = copy(cell.font)
                nc.fill = copy(cell.fill)
                nc.border = copy(cell.border)
                nc.alignment = copy(cell.alignment)
                nc.protection = copy(cell.protection)
                nc.number_format = cell.number_format
    for col, dim in src_ws.column_dimensions.items():
        d = dst_ws.column_dimensions[col]
        if dim.width is not None:
            d.width = dim.width
        d.min, d.max = dim.min, dim.max      # 너비 하나가 여러 열(A~D)에 걸쳐 있을 수 있다
        d.hidden = dim.hidden
    for idx, dim in src_ws.row_dimensions.items():
        d = dst_ws.row_dimensions[idx]
        if dim.height is not None:
            d.height = dim.height
        d.hidden = dim.hidden
    for mc in list(src_ws.merged_cells.ranges):
        dst_ws.merge_cells(str(mc))
    if src_ws.sheet_state:
        dst_ws.sheet_state = src_ws.sheet_state


def _save_book(wb, path, start):
    """엑셀 파일로 저장한다. 큰 표는 저장이 전체 시간의 절반이라, 적은 줄 수로 진행률(start~1)을 알린다."""
    from openpyxl.worksheet import _writer
    total = sum(ws.max_row for ws in wb.worksheets) or 1
    kind, done = _writer.WorksheetWriter, 0
    plain = kind.write_row

    def counted(self, *args):
        nonlocal done
        done += 1
        _prog(start + (0.98 - start) * min(done / total, 1), "저장하는 중")
        return plain(self, *args)
    _prog(start, "저장하는 중")
    kind.write_row = counted            # 변환은 한 번에 하나씩만 하므로 잠깐 바꿔 끼워도 된다
    try:
        wb.save(path)
    finally:
        kind.write_row = plain


def excel_merge_sheets(folder, files, order, out_name):
    """선택한 엑셀 파일들의 모든 시트를 하나의 새 워크북으로 모은다.
    order: asc/desc(시트 이름 기준) 또는 file(파일·시트 원래 순서)."""
    openpyxl = ensure_pkg("openpyxl")
    items = _select_paths(folder, files, ["xlsx", "xlsm"], "asc")
    if not items:
        raise RuntimeError("합칠 엑셀 파일(.xlsx/.xlsm)을 선택하세요.")

    collected, opened = [], []
    try:
        for k, (name, path) in enumerate(items):
            _at(k, len(items), text="파일을 읽는 중", scale=0.45)
            try:
                wb = openpyxl.load_workbook(path)
            except Exception as e:
                raise RuntimeError(f"{name} 열기 실패: {e}")
            opened.append(wb)
            for ws in wb.worksheets:
                collected.append({"file": name, "sheet": ws.title, "ws": ws})
        if not collected:
            raise RuntimeError("시트를 찾을 수 없습니다.")
        if order == "asc":
            collected.sort(key=lambda c: _natkey(c["sheet"]))
        elif order == "desc":
            collected.sort(key=lambda c: _natkey(c["sheet"]), reverse=True)
        # order == "file": 정렬하지 않고 파일(asc)·시트 원래 순서를 유지

        out_wb = openpyxl.Workbook()
        out_wb.remove(out_wb.active)
        used = set()
        for k, c in enumerate(collected):
            _prog(0.45 + 0.15 * k / len(collected), f"시트 {k:,}/{len(collected):,}")
            dst = out_wb.create_sheet(title=_sanitize_sheet_title(c["sheet"], used))
            _copy_sheet_content(c["ws"], dst)

        out_path = _out_path(folder, out_name, "시트합치기", ".xlsx")
        _save_book(out_wb, out_path, 0.6)
        return {"output": os.path.basename(out_path),
                "sheets": len(collected), "files": len(items)}
    finally:
        for wb in opened:
            try:
                wb.close()
            except Exception:
                pass


def excel_consolidate_rows(folder, files, out_name, skip_header=True):
    """첫 번째로 선택한 파일의 헤더를 기준으로, 선택한 모든 파일의 모든 시트의
    행을 위에서 아래로 이어 붙여 하나의 시트로 통합한다.
    files 순서 = 사용자가 선택한 순서(첫 항목이 헤더 기준)."""
    openpyxl = ensure_pkg("openpyxl")
    if not files:
        raise RuntimeError("통합할 엑셀 파일(.xlsx/.xlsm)을 선택하세요.")
    items = []
    for n in files:  # 선택 순서를 그대로 유지 (정렬하지 않음)
        if os.sep in n or n in (".", ".."):
            raise ValueError(f"잘못된 파일명: {n}")
        p = safe_join(folder, n)
        if not os.path.isfile(p):
            raise ValueError(f"파일을 찾을 수 없습니다: {n}")
        if os.path.splitext(n)[1].lower().lstrip(".") not in ("xlsx", "xlsm"):
            raise ValueError(f"지원하지 않는 형식입니다(.xlsx/.xlsm만): {n}")
        items.append((n, p))

    out_wb = openpyxl.Workbook()
    out_ws = out_wb.active
    out_ws.title = "통합"
    total_rows, sheets_used, header_written = 0, 0, False
    try:
        for k, (name, path) in enumerate(items):
            _at(k, len(items), text="파일을 읽는 중", scale=0.5)
            wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
            try:
                for si, ws in enumerate(wb.worksheets):
                    sheets_used += 1
                    rows = max(ws.max_row or 0, 1)       # 진행률 어림에만 쓴다
                    # 다른 시스템이 내보낸 파일은 '표 크기'가 A1 로만 적혀 있기도 하다. 그대로 믿으면
                    # 첫 칸만 읽고 나머지를 조용히 버리므로, 실제 들어 있는 칸을 끝까지 읽는다.
                    ws.reset_dimensions()
                    first = True
                    for ri, row in enumerate(ws.iter_rows(values_only=True)):
                        if rows > 1:
                            _at(k, len(items), (si + min(ri / rows, 1)) / len(wb.worksheets), "파일을 읽는 중", 0.5)
                        if all(v is None for v in row):
                            continue
                        if first:
                            first = False
                            if skip_header:
                                # 맨 처음 만난 헤더만 한 번 기록 (빈 줄·빈 시트는 건너뛴 뒤)
                                if not header_written:
                                    out_ws.append(list(row))
                                    header_written = True
                                continue
                        out_ws.append(list(row))
                        total_rows += 1
            finally:
                wb.close()

        out_path = _out_path(folder, out_name, "행통합", ".xlsx")
        _save_book(out_wb, out_path, 0.5)
        return {"output": os.path.basename(out_path), "rows": total_rows,
                "files": len(items), "sheets": sheets_used, "header": header_written}
    finally:
        try:
            out_wb.close()
        except Exception:
            pass


_TK_ROOT = None                    # 숨은 Tk 루트 — 매번 만들지 않고 재사용한다
_DIALOG_REQ = queue.Queue()        # 워커 스레드 → 메인 스레드 다이얼로그 요청 통로
_DIALOG_READY = threading.Event()  # 메인 스레드 디스패처가 돌고 있는지


def _start_dir(start):
    """폴더 선택창을 열 위치. 그 폴더가 없어졌으면 남아 있는 가장 가까운 상위 폴더."""
    p = (start or "").strip()
    while p and not os.path.isdir(p):
        parent = os.path.dirname(p.rstrip("\\/"))
        if parent == p:
            return None
        p = parent
    return p or None


def _show_folder_dialog(start=None):
    """폴더 선택 다이얼로그를 띄우고 선택 경로(문자열)를 돌려준다.
    윈도우에서는 운영체제의 폴더 선택창을 직접 연다(예전에 Tk 를 거쳐 뜨던 것과 같은 창).
    Tk 를 싣지 않으니 exe 가 켤 때마다 풀던 파일이 900개 넘게 줄었다.
    반드시 자신을 소유한 스레드(메인 스레드 권장)에서 호출할 것."""
    if os.name == "nt":
        picked = _show_multi_folder_dialog(start, multi=False)
        return picked[0] if picked else ""

    global _TK_ROOT
    import tkinter as tk
    from tkinter import filedialog
    if _TK_ROOT is None:
        _TK_ROOT = tk.Tk()
        _TK_ROOT.withdraw()
    _TK_ROOT.attributes('-topmost', True)
    opts = {"title": "대상 폴더를 선택하세요"}
    where = _start_dir(start)
    if where:
        opts["initialdir"] = where          # 지금 작업 중인 폴더에서 연다
    return filedialog.askdirectory(**opts) or ''


# ---------- 여러 폴더를 한 번에 고르기 (Windows IFileOpenDialog) ----------
# tkinter 의 폴더 선택창은 한 번에 하나만 고를 수 있다. 윈도우 기본 파일 대화상자를
# '폴더 선택 + 다중 선택' 모드로 열면 탐색기처럼 드래그·Ctrl 클릭으로 여러 폴더를
# 한꺼번에 고를 수 있어, COM 인터페이스를 직접 호출한다.
_FOS_PICKFOLDERS      = 0x00000020
_FOS_FORCEFILESYSTEM  = 0x00000040
_FOS_ALLOWMULTISELECT = 0x00000200
_SIGDN_FILESYSPATH    = 0x80058000


def _com_call(ptr, index, restype, argtypes, *args):
    """COM 객체 vtable 의 index 번째 메서드를 호출한다."""
    import ctypes
    vtbl = ctypes.cast(ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))[0]
    fn = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)(vtbl[index])
    return fn(ptr, *args)


def _bring_front(hwnd):
    """창을 맨 앞으로. 윈도우는 지금 쓰는 창(브라우저)이 아닌 프로그램이 앞으로 나오는 것을 막으므로,
    그 창의 입력에 잠깐 붙어서 허락받은 상태로 앞에 나온다."""
    import ctypes
    from ctypes import wintypes
    user32, kernel32 = ctypes.WinDLL("user32"), ctypes.WinDLL("kernel32")
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, wintypes.LPVOID]
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.IsHungAppWindow.argtypes = [wintypes.HWND]
    front, me = user32.GetForegroundWindow(), kernel32.GetCurrentThreadId()
    # 응답 없는 창에 붙으면 이쪽까지 멈추므로 그때는 붙지 않는다
    other = user32.GetWindowThreadProcessId(front, None) if front and not user32.IsHungAppWindow(front) else 0
    joined = bool(other and other != me and user32.AttachThreadInput(other, me, True))
    user32.SetForegroundWindow(hwnd)
    if joined:
        user32.AttachThreadInput(other, me, False)


def _dialog_owner():
    """선택창이 브라우저 뒤에 숨지 않도록, 맨 앞에 두는 보이지 않는 주인 창을 만든다."""
    import ctypes
    from ctypes import wintypes
    user32 = ctypes.WinDLL("user32")
    user32.CreateWindowExW.restype = wintypes.HWND
    user32.CreateWindowExW.argtypes = [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
                                       ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                       wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID]
    user32.DestroyWindow.argtypes = [wintypes.HWND]
    x, y = user32.GetSystemMetrics(0) // 2, user32.GetSystemMetrics(1) // 2
    hwnd = user32.CreateWindowExW(0x8 | 0x80, "STATIC", "FileForge",      # TOPMOST | TOOLWINDOW
                                  0x80000000, x, y, 0, 0, None, None, None, None)      # WS_POPUP
    if hwnd:
        _bring_front(hwnd)
    return hwnd, user32


def _show_multi_folder_dialog(start=None, multi=True):
    """폴더를 고르는 대화상자. 고른 경로 목록을, 취소하면 빈 목록을 돌려준다.

    multi=False 면 하나만 고를 수 있다."""
    if os.name != "nt":
        one = _show_folder_dialog(start)
        return [one] if one else []

    import ctypes
    from ctypes import POINTER, byref, c_void_p, c_uint, c_ulong, c_ushort, c_ubyte, c_wchar_p

    class GUID(ctypes.Structure):
        _fields_ = [("Data1", c_ulong), ("Data2", c_ushort),
                    ("Data3", c_ushort), ("Data4", c_ubyte * 8)]

    ole32 = ctypes.OleDLL("ole32")
    HR = ctypes.HRESULT

    def guid(text):
        g = GUID()
        ole32.CLSIDFromString(text, byref(g))
        return g

    try:
        ole32.CoInitialize(None)
    except OSError:
        pass                      # 이미 초기화된 스레드면 그대로 쓴다

    dlg = c_void_p()
    ole32.CoCreateInstance(byref(guid("{DC1C5A9C-E88A-4DDE-A5A1-60F82A20AEF7}")),  # FileOpenDialog
                           None, 1,
                           byref(guid("{D57C7288-D4AD-4768-BE02-9D969532D960}")),  # IFileOpenDialog
                           byref(dlg))
    try:
        opts = c_uint()
        _com_call(dlg, 10, HR, [POINTER(c_uint)], byref(opts))            # GetOptions
        _com_call(dlg, 9, HR, [c_uint],                                   # SetOptions
                  opts.value | _FOS_PICKFOLDERS | _FOS_FORCEFILESYSTEM
                  | (_FOS_ALLOWMULTISELECT if multi else 0))
        _com_call(dlg, 17, HR, [c_wchar_p],                               # SetTitle
                  "폴더를 여러 개 선택하세요 — 드래그하거나 Ctrl 을 누른 채 클릭" if multi
                  else "대상 폴더를 선택하세요")
        if multi:
            _com_call(dlg, 18, HR, [c_wchar_p], "이 폴더들 선택")          # SetOkButtonLabel
        where = _start_dir(start)
        if where:                                                         # 지금 작업 중인 폴더에서 연다
            try:
                item = c_void_p()
                ctypes.OleDLL("shell32").SHCreateItemFromParsingName(
                    c_wchar_p(where), None,
                    byref(guid("{43826D1E-E718-42EE-BC55-A1E261C37BFE}")), byref(item))  # IShellItem
                try:
                    _com_call(dlg, 12, HR, [c_void_p], item)              # SetFolder
                finally:
                    _com_call(item, 2, c_ulong, [])                        # Release
            except OSError:
                pass                                                      # 못 열면 기본 위치에서
        owner, user32 = _dialog_owner()
        try:
            _com_call(dlg, 3, HR, [c_void_p], owner)                      # Show
        except OSError as e:
            if (e.winerror or 0) & 0xFFFF == 1223:                        # 사용자가 취소함
                return []
            raise
        finally:
            if owner:
                user32.DestroyWindow(owner)
        arr = c_void_p()
        _com_call(dlg, 27, HR, [POINTER(c_void_p)], byref(arr))           # GetResults
        try:
            count = c_uint()
            _com_call(arr, 7, HR, [POINTER(c_uint)], byref(count))        # GetCount
            picked = []
            for i in range(count.value):
                item = c_void_p()
                _com_call(arr, 8, HR, [c_uint, POINTER(c_void_p)], i, byref(item))   # GetItemAt
                try:
                    name = c_wchar_p()
                    _com_call(item, 5, HR, [c_ulong, POINTER(c_wchar_p)],             # GetDisplayName
                              _SIGDN_FILESYSPATH, byref(name))
                    if name.value:
                        picked.append(name.value)
                        ole32.CoTaskMemFree(name)
                finally:
                    _com_call(item, 2, c_ulong, [])                        # Release
            return picked
        finally:
            _com_call(arr, 2, c_ulong, [])
    finally:
        _com_call(dlg, 2, c_ulong, [])


_DIALOG = None                       # 지금 떠 있는 선택창 (Windows). 한 번에 하나만 띄운다
_DIALOG_LOCK = threading.Lock()


def _dialog_thread(box, multi, start):
    """선택창 하나를 전담하는 스레드. 창을 닫으면 스레드째 사라져, 뒤에 남는 숨은 창이 없다."""
    global _DIALOG
    import ctypes
    box["tid"] = ctypes.windll.kernel32.GetCurrentThreadId()
    try:
        box["picked"] = _show_multi_folder_dialog(start, multi)
    except Exception as e:
        box["error"] = e
        log(f"선택창 오류: {e!r}")
    finally:
        with _DIALOG_LOCK:
            _DIALOG = None
        box["done"].set()
        ctypes.windll.ole32.CoUninitialize()


def show_open_dialog():
    """떠 있는 선택창을 맨 앞으로 가져온다. 떠 있는 것이 없으면 False."""
    box = _DIALOG
    if os.name != "nt" or box is None:
        return False
    import ctypes
    from ctypes import wintypes
    user32 = ctypes.WinDLL("user32")
    found = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def each(hwnd, _):
        name = ctypes.create_unicode_buffer(32)
        user32.GetClassNameW(wintypes.HWND(hwnd), name, 32)
        if name.value == "#32770" and user32.IsWindowVisible(wintypes.HWND(hwnd)):
            found.append(hwnd)
        return True
    user32.EnumThreadWindows(box["tid"], each, 0)
    for hwnd in found[:1]:
        _bring_front(hwnd)
    return True


def _ask_dialog_nt(multi, start):
    """선택창을 띄워 고른 폴더 목록을 돌려준다. 이미 떠 있으면 그 창을 앞으로 꺼내 결과를 함께 기다린다.
    (선택창을 띄운 채 화면을 새로고침해도, 다시 누르면 이어서 고를 수 있다)"""
    global _DIALOG
    with _DIALOG_LOCK:
        box = _DIALOG
        fresh = box is None
        if fresh:
            box = _DIALOG = {"tid": 0, "picked": [], "error": None, "done": threading.Event()}
            threading.Thread(target=_dialog_thread, args=(box, multi, start), daemon=True).start()
    if not fresh:
        show_open_dialog()
    box["done"].wait()
    if box["error"]:
        raise _dialog_failed(box["error"])
    return box["picked"]


def _dialog_failed(e):
    return RuntimeError(f"폴더 선택창을 열지 못했습니다. 위쪽 경로 칸에 폴더 주소를 붙여넣어 주세요. ({e})")


def _dialog_dispatcher():
    """(맥·리눅스) 메인 스레드에서 돌면서 폴더 선택 요청만 처리한다.

    Tk 는 자신을 만든 스레드에서만 다뤄야 해서 HTTP 워커 스레드가 직접 띄울 수
    없다. 예전에는 exe 자신을 다시 실행해 다이얼로그를 띄웠는데, onefile exe 는
    실행할 때마다 50MB를 임시폴더에 다시 푸느라 5초 넘게 걸렸다. 지금은 이미
    떠 있는 프로세스의 메인 스레드가 곧바로 띄운다."""
    _DIALOG_READY.set()
    while not STOP.is_set():
        try:
            kind, resp, start = _DIALOG_REQ.get(timeout=0.5)
        except queue.Empty:
            continue
        try:
            resp.put(_show_multi_folder_dialog(start) if kind == "multi" else _show_folder_dialog(start))
        except Exception as e:      # 다이얼로그 실패가 서버를 멈추게 하지는 않는다
            resp.put(e)


def _pick_folder_via_self(start=None):
    """frozen exe 전용: exe 자신을 특수 모드로 재실행하여 자식 프로세스의
    '메인 스레드'에서 다이얼로그를 띄우고, 결과를 임시 파일로 받는다.
    (HTTP 워커 스레드에서 직접 Tk를 돌리지 않으므로 안전)"""
    import tempfile
    fd, tmp = tempfile.mkstemp(suffix=".ffpick"); os.close(fd)
    try:
        env = dict(os.environ)
        env["FILEFORGE_PICK_OUT"] = tmp
        env["FILEFORGE_PICK_START"] = start or ""
        subprocess.run([sys.executable], env=env, timeout=300)
        with open(tmp, "r", encoding="utf-8") as f:
            picked = f.read()
    except (OSError, subprocess.TimeoutExpired):
        return None
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass
    picked = picked.strip().rstrip("/")
    return picked.replace("/", os.sep) if picked else None


def _ask_dialog(kind, on_timeout, start=None):
    """메인 스레드 디스패처에 대화상자를 요청하고 결과를 기다린다."""
    resp = queue.Queue(1)
    _DIALOG_REQ.put((kind, resp, start))
    try:
        picked = resp.get(timeout=600)
    except queue.Empty:
        return on_timeout
    if isinstance(picked, Exception):       # 예전에는 '취소'와 구별되지 않아 왜 안 되는지 알 수 없었다
        raise _dialog_failed(picked)
    return picked


def pick_folders_native(start=None):
    """폴더 여러 개를 한 번에 고른다. 정리된 절대경로 목록을 돌려준다."""
    if os.name == "nt":
        picked = _ask_dialog_nt(True, start)
    elif not _DIALOG_READY.is_set():
        one = pick_folder_native(start)
        return [one] if one else []
    else:
        picked = _ask_dialog("multi", [], start) or []
    out, seen = [], set()
    for p in picked:
        p = (p or "").strip().rstrip("/").replace("/", os.sep)
        if not p or not os.path.isdir(p):
            continue
        key = os.path.normcase(os.path.abspath(p))
        if key in seen:
            continue
        seen.add(key)
        out.append(os.path.abspath(p))
    return out


def map_scan(folders, rules):
    """선택한 폴더들에서 매핑 규칙에 걸리는 파일을 찾아 바뀔 이름을 계산한다.

    화면(자바스크립트)의 '키워드별 지정값으로 변경'과 같은 규칙을 쓴다.
    확장자를 뺀 이름이 왼쪽 값과 (앞뒤 공백·대소문자 무시) 같으면 오른쪽 값으로 바꾼다.
    위쪽 줄이 우선한다."""
    pairs = []
    for r in rules or []:
        a = (r.get("a") or "").strip()
        b = (r.get("b") or "").strip()
        if a and b:
            pairs.append((a.lower(), b))

    out = []
    for idx, folder in enumerate(folders or []):
        info = {"folder": folder, "missing": False, "total": 0, "jobs": [], "skipped": []}
        if not os.path.isdir(folder):
            info["missing"] = True
            out.append(info)
            continue
        if pairs:
            try:
                names = set()               # 그 폴더에 이미 있는 모든 이름 (겹침 검사용)
                with os.scandir(folder) as it:
                    for entry in it:
                        names.add(entry.name.lower())
                        if _is_hidden(entry):
                            continue
                        try:
                            if not entry.is_file():
                                continue
                        except OSError:
                            continue
                        info["total"] += 1
                        stem, ext = os.path.splitext(entry.name)
                        key = stem.strip().lower()
                        for a, b in pairs:
                            if a == key:
                                dst = b + ext
                                if dst != entry.name:
                                    info["jobs"].append({"src": entry.name, "dst": dst, "d": idx})
                                break
                _drop_map_conflicts(info, names)
            except OSError as e:
                info["missing"] = True
                info["error"] = str(e)
        out.append(info)
    return out


def _drop_map_conflicts(info, names):
    """실행하면 거부될 줄을 미리 빼서 skipped 로 옮긴다.
    (못 쓰는 이름 / 그대로 남는 이름과 겹침 / 바꿀 이름끼리 겹침)"""
    jobs = info["jobs"]
    for j in list(jobs):
        why = check_dir_name(j["dst"])
        if why:
            jobs.remove(j); info["skipped"].append(dict(j, reason=why))
    count = {}
    for j in jobs:
        count[j["dst"].lower()] = count.get(j["dst"].lower(), 0) + 1
    for j in list(jobs):
        if count[j["dst"].lower()] > 1:
            jobs.remove(j); info["skipped"].append(dict(j, reason="바꿀 이름끼리 겹침"))
    again = True
    while again:                       # 하나를 빼면 그 이름이 다시 남으므로 되풀이
        again = False
        vacated = {j["src"].lower() for j in jobs}
        for j in list(jobs):
            k = j["dst"].lower()
            if k in names and k not in vacated:
                jobs.remove(j); info["skipped"].append(dict(j, reason="같은 이름이 이미 있음"))
                again = True


def pick_folder_native(start=None):
    """폴더 선택 다이얼로그 (HTTP 워커 스레드에서 호출된다).

    메인 스레드 디스패처가 돌고 있으면 같은 프로세스 안에서 곧바로 띄운다.
    디스패처가 없을 때만 예전 방식(별도 프로세스)으로 되돌아간다.
    """
    if os.name == "nt":
        picked = _ask_dialog_nt(False, start)
        return picked[0] if picked else None

    if _DIALOG_READY.is_set():
        picked = _ask_dialog("one", "", start)
        picked = (picked or "").strip().rstrip("/")
        return picked.replace("/", os.sep) if picked else None

    if getattr(sys, "frozen", False):
        return _pick_folder_via_self(start)
    code = (
        "import tkinter as tk\n"
        "from tkinter import filedialog\n"
        "r = tk.Tk(); r.withdraw(); r.attributes('-topmost', True)\n"
        f"print(filedialog.askdirectory(title='대상 폴더를 선택하세요', initialdir={_start_dir(start)!r}) or '')\n"
    )
    try:
        out = subprocess.run([sys.executable, "-c", code],
                             capture_output=True, text=True, errors="replace", timeout=300)
        path = out.stdout.strip().rstrip("/")
        return path.replace("/", os.sep) if out.returncode == 0 and path else None
    except (OSError, subprocess.TimeoutExpired):
        return None


# ---------------- HTML ----------------

PAGE = r"""<!DOCTYPE html>
<html lang="ko">
<head>
<meta charset="utf-8">
<title>FileForge</title>
<link rel="icon" href="data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAADAAAAAwCAMAAABg3Am1AAAAwFBMVEXbpdH43VjQWp22T6zg3NuvY+DQLInq15b/5jPVJHOpJmjPmaH4bGz///+uTmujOsLaY3PepnPeYaWlZOj/AP+sbue6iqbhZafgZaf3ZWf2Y2esb+h/f/9/f39/AH/TI3LhKXnJKo3eKnvQJo7JKYyqVarBX8CfPYP/AADoRm7iOXK3atPTZbHvVmnIKo39/f3YKHbDaMXkY5u0LqatM7EAAAC8LJvkWJH+3C/eMXXjZKTHW7WtbeHiSYX5ZGq0WclWT1k5AAAAQHRSTlP/+fr+/Pr79v75/vkIAfr/7PcLCwGx/WGxYbFhAgICDmJgsA2zA//+Af///v7+/v/+//7//wD+//7+/v/5//r/oXBROwAAAlFJREFUeNqVlueWokAQRosmSxhzGJ08G3QNyFoGVHz/t9pqobUBcfH7fW9VdXUfDoCInoetYedw+CNnec5UpN9rotcmGBBHiENd1+/y02nEeogvXBhhq5PHizwZUb9JBnijFuGHw//4c5Pmiwct7FTkyehjE2j+ynwU9RBaB70yH0ZhE4YP8GEY9aCjP8CHUR9u1l+W8BTI86e9nAIfQo6HbPZ5PitQfVjIATXPZwSa/WdW6P7K8yGcTvJ597KgmYri0FASv9mQkCrLvKCZW0th7Fp/wwP0sBMnI2iaBqa1tRzBb5Icj/Ckp8qJb18I3VrNV6iBygR6xsfjMTxR1CS0diE4qkoNaCCJ5jgXVjzCYJcOjsIH2rAzyjNOAisREhhjlw7Kljdg7EJPeGSBh62Y2BANpGnMOBqGMbkmLxhrli6JBjI1rRYEu91O5hPhb5L12lhPE4EPZJpmo+EEkiDOcOGFQFeWxFLqkiAOfeXnc2MqGiS8n+dJkPlEEPxW8e1Jjh9Dhk8EenMU4ut2vv5FSPm0g6Z1fZPmL9YXguDTMywWqq9YjaBYfzyDDH8VGiX8Wbjyczu9B8dq1IJbPBck/iIoSi2Y3OJJkPl5wPi3wjFL+RlkeDJqFN8kfneT54KMJzHrZfW5UOQZs0v5jJDyO3Z7P6lQ4LlSyscz+H6En8XP8PEIP4sH8PUQH7uAH9XnieMBwg/8NirXf0YX2q9fhlGRr7uuB/iKb5+GXam+iy7/OXlFfLcpd/dP5QdIPBew3ca39097d3f/Axe934j4D1/Kdk2zQjZ5AAAAAElFTkSuQmCC">
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
/* 색은 '무엇이 바뀌는지'를 말할 때만 쓴다: 초록 = 바뀜, 빨강 = 문제. 나머지는 먹색과 회색이다. */
:root{
  --ink:#16181d; --charcoal:#3c414b; --mute:#666c79; --stone:#9a9fab;
  --canvas:#ffffff; --cloud:#f5f6f8; --hover:#eceef2;
  --hairline:#d5d8df; --hairline-soft:#e8eaee;
  --sale:#c4261d; --sale-bg:#fdf0ee; --success:#08734f; --success-bg:#e8f5ef;
  --font-ui:"Pretendard Variable",Pretendard,"Segoe UI","Malgun Gothic",sans-serif;
  --r:8px;
}
*{box-sizing:border-box;margin:0;padding:0}
html,body{height:100%}
body{font-family:var(--font-ui);color:var(--ink);background:var(--canvas);font-size:14px;line-height:1.5;
  display:flex;flex-direction:column;overflow:hidden}
button,input,select,textarea{font-family:inherit;font-size:14px;color:inherit}
button{cursor:pointer;border:0;background:none}
:focus-visible{outline:2px solid var(--ink);outline-offset:2px}
b{font-weight:600}
.ok{color:var(--success)} .warn{color:var(--sale)}
.hint{font-size:12.5px;color:var(--mute);line-height:1.55}
.hint b{color:var(--charcoal)}
kbd{font:inherit;font-size:11.5px;padding:1px 6px;border-radius:4px;background:rgba(127,133,148,.22);margin-left:8px}

.connlost{display:none;background:var(--sale);color:#fff;padding:10px 20px}
.connlost.show{display:block}
.restarting{position:fixed;inset:0;z-index:90;display:none;align-items:center;justify-content:center;background:rgba(255,255,255,.86);font-size:16px;font-weight:600}
.restarting.show{display:flex}

/* ===== 머리줄 ===== */
.top{display:flex;align-items:center;gap:28px;height:52px;padding:0 20px;flex:none;
  border-bottom:1px solid var(--hairline-soft)}
.brand{display:flex;align-items:center;gap:9px;font-size:16px;font-weight:700;letter-spacing:-.01em}
.brand img{width:24px;height:24px;display:block}
.ver{font-size:12px;font-weight:500;letter-spacing:0;color:var(--mute);margin-left:-3px}
.nav-tabs{display:flex;align-self:stretch;gap:4px}
.nav-tab{padding:0 12px;color:var(--mute);font-weight:500;white-space:nowrap;position:relative}
.nav-tab:hover{color:var(--ink)}
.nav-tab.active{color:var(--ink);font-weight:600}
.nav-tab.active::after{content:"";position:absolute;left:12px;right:12px;bottom:-1px;height:2px;background:var(--ink)}
.nav-tab:focus-visible{outline-offset:-4px}
.top-end{margin-left:auto;display:flex;align-items:center;gap:4px}
.saved{font-size:12px;color:var(--mute);margin-right:8px;white-space:nowrap}

/* ===== 버튼 ===== */
.btn{display:inline-flex;align-items:center;justify-content:center;height:36px;padding:0 14px;border-radius:var(--r);
  font-weight:500;white-space:nowrap;transition:background .12s,border-color .12s}
.btn-primary{background:var(--ink);color:#fff}
.btn-primary:hover:not(:disabled){background:#2d313a}
.btn-secondary{background:var(--canvas);border:1px solid var(--hairline)}
.btn-secondary:hover:not(:disabled){background:var(--cloud)}
.btn-sm{height:32px;padding:0 12px;font-size:13px}
.btn-lg{height:42px;padding:0 20px;font-weight:600}
.btn:disabled{opacity:.4;cursor:default}
.link{font-size:13px;color:var(--mute);padding:6px 8px;border-radius:6px;white-space:nowrap}
.link:hover{color:var(--ink);background:var(--hover)}
.link:disabled{visibility:hidden}

/* ===== 폴더 줄 ===== */
.folderbar{display:flex;align-items:center;gap:8px;padding:10px 20px;flex:none;
  background:var(--cloud);border-bottom:1px solid var(--hairline-soft)}
.pathbox{flex:1;min-width:120px;display:flex;align-items:center;background:var(--canvas);
  border:1px solid var(--hairline);border-radius:var(--r);height:36px;padding-left:12px}
.pathbox:focus-within{border-color:var(--ink);box-shadow:0 0 0 1px var(--ink)}
.pathbox input{flex:1;min-width:0;height:100%;border:0;background:none;padding:0 10px 0 8px;outline:none;text-overflow:ellipsis}
.pathbox input::placeholder{color:var(--mute)}
#heroPath{flex:none;padding:0 12px;color:var(--mute);font-size:12.5px;white-space:nowrap}
.filterrow{display:flex;align-items:center;gap:6px;padding:8px 20px;flex:none;border-bottom:1px solid var(--hairline-soft);
  overflow-x:auto;scrollbar-width:none}
body.nofolder .filterrow{display:none!important}
.search-pill{height:28px;width:150px;flex:none;border:1px solid var(--hairline);border-radius:6px;padding:0 10px;font-size:12.5px;outline:none}
.search-pill:focus{border-color:var(--ink);box-shadow:0 0 0 1px var(--ink)}
.search-pill:disabled{opacity:.4}
#extChips{display:flex;gap:6px}
.extchip{height:28px;padding:0 10px;border-radius:6px;font-size:12.5px;color:var(--charcoal);background:var(--cloud);white-space:nowrap}
.extchip:hover{background:var(--hover)}
.extchip span{color:var(--mute);margin-left:4px;font-variant-numeric:tabular-nums}
.extchip.on{background:var(--ink);color:#fff}
.extchip.on span{color:#c3c7d0}

/* ===== 작업 화면: 왼쪽 설정 · 오른쪽 결과 ===== */
.work{flex:1;min-height:0;display:grid;grid-template-columns:416px minmax(0,1fr)}
.side{overflow-y:auto;background:var(--cloud);border-right:1px solid var(--hairline-soft);padding:16px 16px 28px}
.stage{min-width:0;min-height:0;display:flex;flex-direction:column}
.work[data-tab="dirs"]{grid-template-columns:minmax(0,1fr)}
.work[data-tab="dirs"] .side{display:none}
.stage>section{flex:1 1 0;min-height:0;display:flex;flex-direction:column}
h2{font-size:15px;font-weight:600;white-space:nowrap}
.section-head{display:flex;align-items:center;gap:10px;flex-wrap:wrap;padding:10px 20px;min-height:52px;flex:none}
.side .section-head{padding:0 4px 12px;min-height:0;justify-content:space-between}
.count{font-size:12.5px;color:var(--mute);font-variant-numeric:tabular-nums}
.scroll{flex:1;min-height:0;overflow:auto;scrollbar-gutter:stable}
.side,.scroll,.tree,.recent-menu,.thead,.dirhead{scrollbar-width:thin;scrollbar-color:#b9bec9 transparent}
.empty{padding:40px 20px;color:var(--mute);text-align:center}

/* 시작 화면: 폴더를 고르기 전에는 어느 탭에서나 보이고, 아무 데나 눌러도 폴더 선택창이 열린다 */
#welcome{display:none;flex:1;min-height:0;overflow:auto;padding:32px}
body.nofolder #welcome{display:flex}
body.nofolder .stage{cursor:pointer}
body.nofolder #welcome:hover{background:var(--cloud)}
body.nofolder .stage>section{display:none!important}
.wbox{width:100%;max-width:520px;margin:auto}
.wbox .hint{margin-left:12px}
/* '폴더 만들기'에서 이름을 먼저 적으면, 위에 한 줄로 줄이고 아래에 만들어질 구조를 보여 준다 */
.work[data-tab="make"] #welcome.slim{flex:none;padding:12px 20px;border-bottom:1px solid var(--hairline-soft)}
.work[data-tab="make"] #welcome.slim .wbox{display:flex;align-items:center;gap:14px;max-width:none}
.work[data-tab="make"] #welcome.slim h1{font-size:15px;letter-spacing:0}
.work[data-tab="make"] #welcome.slim :is(p,.hint,.wrecent){display:none}
body.nofolder .work[data-tab="make"] #welcome.slim~#mkTreeWrap{display:flex!important}
.wbox h1{font-size:26px;font-weight:700;letter-spacing:-.02em;line-height:1.3}
.wbox>p{margin:10px 0 22px;color:var(--mute)}
.wrecent{margin-top:28px}
.wrecent h3{font-size:12.5px;font-weight:600;color:var(--mute);margin-bottom:6px}

/* ===== 고르는 버튼 묶음 ===== */
.chips{display:grid;grid-template-columns:1fr 1fr;gap:6px}
.chip{min-height:38px;padding:6px 12px;border-radius:var(--r);border:1px solid var(--hairline);background:var(--canvas);
  font-size:13.5px;font-weight:500;text-align:left}
.chip:hover{background:var(--hover)}
.chip.active{background:var(--ink);border-color:var(--ink);color:#fff}
.oplabel{font-size:12.5px;font-weight:600;color:var(--mute);margin:14px 0 6px}
.oplabel:first-child{margin-top:0}
.seg{display:inline-flex;background:var(--hover);border-radius:var(--r);padding:3px;gap:2px}
.seg button{height:28px;padding:0 12px;border-radius:6px;font-size:13px;color:var(--mute);white-space:nowrap}
.seg button:hover{color:var(--ink)}
.seg button.on{background:var(--canvas);color:var(--ink);font-weight:600;box-shadow:0 1px 2px rgba(22,24,29,.14)}
.seg button i{font-style:normal;font-variant-numeric:tabular-nums;margin-left:4px}
.seg+select{display:none}

/* ===== 이름 변경 규칙 ===== */
.targetrow{display:flex;align-items:center;justify-content:space-between;padding:0 4px 14px}
.rules{background:var(--canvas);border:1px solid var(--hairline-soft);border-radius:10px;overflow:hidden}
.rule+.rule{border-top:1px solid var(--hairline-soft)}
.rulehead{display:grid;grid-template-columns:32px 1fr;column-gap:12px;align-items:center;width:100%;padding:10px 14px;text-align:left}
.rulehead:hover{background:var(--cloud)}
.rulehead:focus-visible{outline-offset:-3px}
.rulehead .nm{font-weight:500}
.rulehead.active .nm{font-weight:600}
.rulehead .ds{grid-column:2;font-size:12.5px;color:var(--mute);line-height:1.4}
.sw{grid-row:1/3;width:32px;height:18px;border-radius:9px;background:#c6cad3;position:relative;transition:background .15s}
.sw::after{content:"";position:absolute;top:2px;left:2px;width:14px;height:14px;border-radius:50%;background:#fff;transition:transform .15s}
.rulehead.active .sw{background:var(--ink)}
.rulehead.active .sw::after{transform:translateX(14px)}
.panel{display:none;padding:4px 14px 16px 14px}
.panel.show{display:block}

/* ===== 입력칸 ===== */
.row{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
.row+.row,.row+.hint,.hint+.row{margin-top:10px}
.field{height:36px;padding:0 12px;border:1px solid var(--hairline);border-radius:var(--r);background:var(--canvas);
  outline:none;min-width:0;width:100%}
.row .field{flex:1 1 130px;width:auto}
.field::placeholder,.area::placeholder,.tcell::placeholder{color:#7b818e}
.field:focus,.area:focus{border-color:var(--ink);box-shadow:0 0 0 1px var(--ink)}
.row .field.narrow{flex:0 0 72px;width:72px}
select.field{cursor:pointer;padding-right:6px}
label.opt{display:inline-flex;align-items:center;gap:7px;font-size:13.5px;cursor:pointer;margin-right:8px}
input[type=checkbox]{width:16px;height:16px;accent-color:var(--ink);cursor:pointer;flex:none}
.lab{display:block;font-size:12.5px;color:var(--charcoal);margin-bottom:5px;font-weight:500}
.two{display:grid;grid-template-columns:1fr 1fr;gap:10px}
.two+.two,.fld+.fld,.two+.fld,.fld+.two{margin-top:12px}
.area{width:100%;min-height:150px;resize:vertical;padding:10px 12px;border:1px solid var(--hairline);border-radius:var(--r);
  outline:none;line-height:1.6;background:var(--canvas)}
details.help{margin-top:10px;font-size:12.5px;color:var(--mute);line-height:1.6}
details.help summary{cursor:pointer;color:var(--charcoal);font-weight:500;width:max-content}
details.help p{margin-top:6px}

/* 키워드 · 지정값 줄 */
.kwrow,.maprow{display:flex;gap:6px;align-items:center;margin-bottom:6px}
.kwnum,.mapnum{width:20px;color:var(--mute);font-size:12.5px;text-align:right;flex:none;font-variant-numeric:tabular-nums}
.kwrow .field,.maprow .field{flex:1;height:34px;padding:0 10px}
.maparrow{color:var(--stone);flex:none}
.kwdel,.mapdel{width:26px;height:26px;border-radius:6px;color:var(--mute);font-size:16px;line-height:1;flex:none}
.kwdel:hover,.mapdel:hover{background:var(--hover);color:var(--ink)}
#kwAdd{cursor:ns-resize}
.multibox{margin-top:16px;padding-top:14px;border-top:1px solid var(--hairline-soft)}
.multihead{display:flex;align-items:center;gap:8px;margin-bottom:6px}
.multihead b{margin-right:auto}
.mfrow{display:grid;grid-template-columns:1fr auto;gap:2px 10px;align-items:center;padding:7px 0;
  border-bottom:1px solid var(--hairline-soft);font-size:12.5px}
.mfpath{grid-column:1/-1;direction:rtl;text-align:left;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.multiapply{margin-top:12px;display:grid;gap:8px;justify-items:start}

/* ===== 미리보기 표 ===== */
.prev-tools{display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-left:auto}
.prev-tools select{height:32px;border:1px solid var(--hairline);border-radius:var(--r);padding:0 6px;font-size:13px;background:var(--canvas)}
.thead,.frow{display:grid;grid-template-columns:52px minmax(0,1fr) minmax(0,1fr) 104px;gap:12px;align-items:center;padding:0 20px}
.thead{height:30px;font-size:12px;color:var(--mute);border-bottom:1px solid var(--hairline);flex:none;overflow:hidden;scrollbar-gutter:stable}
.frow{min-height:36px;padding-top:6px;padding-bottom:6px;border-bottom:1px solid var(--hairline-soft);cursor:pointer;
  overflow-wrap:anywhere;line-height:1.4;content-visibility:auto;contain-intrinsic-size:auto 36px}
.frow:hover{background:var(--cloud)}
.frow .new{color:var(--mute)}
.frow.changed .new{color:var(--ink)}
.frow .new em{font-style:normal;color:var(--success);background:var(--success-bg);border-radius:3px;box-shadow:0 0 0 1px var(--success-bg)}
.frow .new em:empty{display:none}
.frow .st{font-size:12.5px;color:var(--mute)}
.frow.changed .st{color:var(--success);font-weight:500}
.frow.conflict{background:var(--sale-bg)}
.frow.conflict .st{color:var(--sale);font-weight:500}
.frow.conflict .new{color:var(--sale)}
.frow.excluded .old,.frow.excluded .new,.frow.excluded .st{color:var(--stone)}
#rows[data-view=changed] .frow:not(.changed),#rows[data-view=conflict] .frow:not(.conflict){display:none}
.viewempty{display:none}
#rows[data-view=changed][data-none],#rows[data-view=conflict][data-none]{display:none}
#rows[data-none]:not([data-view=all])+.viewempty{display:block}
.firstcell{display:flex;align-items:center;gap:8px}
.grip{color:var(--stone);cursor:grab;user-select:none;flex:none;font-size:14px;line-height:1}
.grip:hover{color:var(--ink)}
.dot{width:16px;height:16px;border-radius:4px;background:var(--ink) url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 16 16' fill='none' stroke='%23fff' stroke-width='2' stroke-linecap='round' stroke-linejoin='round'%3E%3Cpath d='M4 8.3l2.7 2.7L12 5.4'/%3E%3C/svg%3E")}
.frow.excluded .dot{background:var(--canvas);border:1px solid var(--stone)}
.frow.dragging,.pdfrow.dragging{opacity:.5;background:var(--hover)}
.col-text{display:none}
body.textcol .thead,body.textcol .frow{grid-template-columns:52px minmax(0,1fr) minmax(130px,.7fr) minmax(0,1fr) 104px}
body.textcol .col-text{display:block}
.cell{position:relative;display:block}
.tcell{width:100%;height:30px;border:1px solid var(--hairline);border-radius:6px;padding:0 10px;font-size:13.5px;outline:none;background:var(--canvas)}
.tcell:focus{border-color:var(--ink);box-shadow:0 0 0 1px var(--ink)}
.fillh{position:absolute;right:-4px;bottom:-4px;width:11px;height:11px;background:var(--ink);border:2px solid var(--canvas);border-radius:2px;cursor:crosshair}
.frow.fill-target .tcell{background:var(--success-bg);border-color:var(--success)}

/* 아이콘 */
.ic{display:inline-block;width:16px;height:16px;flex:none;vertical-align:-3px;background:currentColor;
  -webkit-mask:var(--m) center/contain no-repeat;mask:var(--m) center/contain no-repeat}
.ic-dir{--m:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 16 16'%3E%3Cpath d='M1.5 4A1.5 1.5 0 0 1 3 2.5h3.1c.4 0 .8.2 1.1.5l.9 1h4.9A1.5 1.5 0 0 1 14.5 5.500v6.500a1.5 1.5 0 0 1-1.5 1.500H3A1.5 1.5 0 0 1 1.5 12z'/%3E%3C/svg%3E");color:#7b8496}
.ic-file{--m:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 16 16' fill='none' stroke='%23000' stroke-width='1.3' stroke-linejoin='round'%3E%3Cpath d='M4 1.800h5l3.2 3.200v9.200H4zM9 1.800V5h3.2'/%3E%3C/svg%3E");color:var(--stone)}
.frow .ic{margin-right:6px}

/* ===== 폴더 구조 ===== */
.tree{flex:1;min-height:0;overflow:auto;padding:4px 20px 20px;line-height:1.45}
.tree .troot{display:flex;align-items:center;gap:8px;font-weight:600;padding:4px 0}
.tree .tchildren{margin-left:7px;padding-left:18px;border-left:1px solid var(--hairline)}
.tree .tfolder{display:flex;align-items:center;gap:8px;padding:5px 0;font-weight:500}
.tree .tcount{color:var(--mute);font-weight:400;font-size:12.5px}
.tree .tfiles{margin:0 0 8px 7px;padding-left:18px;border-left:1px solid var(--hairline-soft)}
.tree .tfile,.tree .tsub{display:flex;align-items:center;gap:8px;padding:2px 0;color:var(--charcoal);font-size:13px}
.tree .tmore{color:var(--mute);font-size:12.5px;padding:2px 0 2px 24px}
.tree .tbadge{font-size:12px;font-weight:500;border-radius:4px;padding:1px 7px}
.tree .tnew{color:var(--success);background:var(--success-bg)}
.tree .texist{color:var(--mute);background:var(--hover)}
#orgTreeWrap{border-bottom:1px solid var(--hairline)}
.mkpanel{display:none;margin-top:16px}
.mkpanel.show{display:block}
.mk-actions{margin-top:8px;display:flex;gap:6px;flex-wrap:wrap}
#mkCommon{margin-top:20px;padding-top:16px;border-top:1px solid var(--hairline)}
#kwBox{margin-top:16px}

/* ===== PDF · 변환 ===== */
#pdfOptions{margin-top:18px;padding-top:16px;border-top:1px solid var(--hairline)}
#pdfOptions .row>.hint{flex:none}
#pdfOptions .row>.hint:last-child:not(:first-child){flex:1 1 100%}
.pdfrow{display:flex;align-items:center;gap:12px;min-height:40px;padding:4px 20px;border-bottom:1px solid var(--hairline-soft);cursor:pointer}
.pdfrow:hover{background:var(--cloud)}
.pdfrow.sel{background:var(--cloud)}
.pdfrow.movable{cursor:grab}
.pdfrow .pname{flex:1 1 auto;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.pdfrow.sel .pname{font-weight:500}
.pdfdot{width:16px;height:16px;border-radius:4px;border:1px solid var(--stone);flex:none;background:var(--canvas)}
.pdfrow.sel .pdfdot{border-color:var(--ink);background:var(--ink) url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='1 1 14 14' fill='none' stroke='%23fff' stroke-width='2' stroke-linecap='round' stroke-linejoin='round'%3E%3Cpath d='M4 8.300l2.7 2.700L12 5.4'/%3E%3C/svg%3E")}
.pdfrow .field{height:30px;font-size:13px;padding:0 10px;flex:none}
.pdfrange{width:180px}
.pdfseq{width:64px;text-align:center;-moz-appearance:textfield;appearance:textfield}
.pdfseq::-webkit-outer-spin-button,.pdfseq::-webkit-inner-spin-button{-webkit-appearance:none;margin:0}
#pdfResult:empty{display:none}
#pdfResult{margin:0 20px 12px;padding:12px 16px;border-radius:var(--r);background:var(--cloud);max-height:34vh;overflow:auto;flex:none;overflow-wrap:anywhere}
#pdfResult.ok{background:var(--success-bg);color:var(--success)}
#pdfResult.warn{background:var(--sale-bg);color:var(--sale)}

/* ===== 폴더 목록 ===== */
.dirbar{display:flex;align-items:center;gap:8px;flex-wrap:wrap;padding:0 20px 10px;flex:none}
.dirbar .field{width:auto;height:32px;font-size:13px}
.dirbar .sep{width:1px;height:20px;background:var(--hairline);margin:0 4px}
#dirFilter{flex:0 1 320px}
#dirFind,#dirRepl{width:150px}
.dirhead,.dirrow{display:grid;grid-template-columns:24px minmax(0,1fr) minmax(0,1.200fr) 170px 56px;gap:12px;align-items:center;padding:0 20px}
.dirhead{height:32px;font-size:12px;color:var(--mute);border-bottom:1px solid var(--hairline);flex:none;overflow:hidden;scrollbar-gutter:stable}
.dirrow{height:42px;border-bottom:1px solid var(--hairline-soft);cursor:pointer;content-visibility:auto;contain-intrinsic-size:auto 42px}
.dirrow:hover,.dirrow.sel{background:var(--cloud)}
.dirchk{display:block}
.dircur{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.dirrow .dirname{height:32px}
.dirrow.changed .dirname{border-color:var(--success)}
.dirrow.bad .dirname{border-color:var(--sale)}
.dirmsg{font-size:12.5px;color:var(--mute);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.dirrow.changed .dirmsg{color:var(--success)}
.dirrow.bad .dirmsg{color:var(--sale)}
.diropen{opacity:0}
.dirrow:hover .diropen,.diropen:focus{opacity:1}

/* ===== 실행 줄 ===== */
.actionbar{position:relative;flex:none;display:flex;align-items:center;gap:8px;padding:10px 20px;min-height:62px;
  background:var(--canvas);border-top:1px solid var(--hairline);z-index:5}
/* 진행 게이지: 실행 줄 위쪽 선을 따라 차오르고, 끝나면 서서히 사라진다. 자리를 차지하지 않아 화면이 밀리지 않는다 */
.gauge{position:absolute;left:0;right:0;top:-1px;height:5px;overflow:hidden;background:var(--hairline-soft);
  visibility:hidden;opacity:0;transition:opacity .8s,visibility 0s .8s}
.gauge.show{visibility:visible;opacity:1;transition:none}
.gauge i{display:block;position:relative;overflow:hidden;width:0;height:100%;background:var(--success);border-radius:0 3px 3px 0;transition:width .25s linear}
.gauge.show i::after{content:"";position:absolute;inset:0;background:linear-gradient(90deg,transparent,rgba(255,255,255,.5),transparent);
  animation:sheen 1.6s linear infinite}
.gauge.show.wait i{width:28%!important;border-radius:3px;transition:none;animation:sweep 1.5s ease-in-out infinite}
@keyframes sheen{from{transform:translateX(-100%)}to{transform:translateX(100%)}}
@keyframes sweep{from{transform:translateX(-100%)}to{transform:translateX(358%)}}
.status{flex:1;min-width:0;color:var(--charcoal);overflow-wrap:anywhere}
.work[data-tab="pdf"]~.actionbar #btnRun,.work[data-tab="pdf"]~.actionbar #btnUndo,
.work:not([data-tab="pdf"])~.actionbar #pdfRun{display:none}
.gobtn{height:26px;padding:0 10px;border:1px solid var(--hairline);border-radius:6px;background:var(--canvas);color:var(--ink);
  font-size:12.5px;white-space:nowrap}
.gobtn:hover{background:var(--cloud)}

/* ===== 펼침 메뉴 · 알림 · 확인 창 ===== */
.recent-wrap{position:relative}
.recent-menu{display:none;position:absolute;right:0;top:calc(100% + 6px);z-index:60;width:min(480px,calc(100vw - 40px));
  max-height:min(560px,70vh);overflow:auto;background:var(--canvas);border:1px solid var(--hairline);border-radius:10px;padding:6px;
  box-shadow:0 12px 32px rgba(22,24,29,.16)}
.recent-menu.show{display:block}
.recent-row{display:flex;align-items:center;gap:6px;border-radius:6px;padding-right:8px}
.recent-row:hover{background:var(--cloud)}
.recent-item{flex:1;min-width:0;text-align:left;padding:7px 10px;border-radius:6px;font-weight:500}
.recent-item span{display:block;font-size:12px;font-weight:400;color:var(--mute);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.recent-empty{padding:12px;color:var(--mute);font-size:13px}
.hrow{display:grid;grid-template-columns:1fr auto;gap:2px 12px;align-items:center;padding:10px;border-bottom:1px solid var(--hairline-soft);font-size:13px}
.hrow:last-child{border-bottom:0}
.hrow .hmeta{color:var(--mute);font-size:12px;overflow-wrap:anywhere}
.hrow .gobtn{grid-row:1/3;grid-column:2}
.toast{position:fixed;left:50%;bottom:80px;transform:translateX(-50%);z-index:70;display:none;align-items:center;gap:14px;
  background:var(--ink);color:#fff;border-radius:10px;padding:10px 10px 10px 18px;box-shadow:0 10px 30px rgba(22,24,29,.28);max-width:calc(100vw - 40px)}
.toast.show{display:flex}
.toast button{height:30px;padding:0 12px;border-radius:6px;background:rgba(255,255,255,.16);color:#fff;font-size:13px;font-weight:500;white-space:nowrap}
.toast button:hover{background:rgba(255,255,255,.26)}
.toast :focus-visible{outline-color:#fff}
.scrim{position:fixed;inset:0;background:rgba(22,24,29,.42);display:none;align-items:center;justify-content:center;z-index:80;padding:20px}
.scrim.show{display:flex}
.dialog{background:var(--canvas);border-radius:14px;padding:26px 28px 22px;max-width:480px;width:100%;box-shadow:0 24px 60px rgba(22,24,29,.3)}
.dialog h3{font-size:18px;font-weight:600;margin-bottom:8px}
.dialog p{color:var(--charcoal);margin-bottom:22px;overflow-wrap:anywhere;max-height:50vh;overflow:auto}
.dialog .row{justify-content:flex-end}

@media (max-width:1240px){
  .work{grid-template-columns:360px minmax(0,1fr)}
  .saved{display:none}
}
/* 좁은 창: 한 줄로 쌓고 화면 전체를 굴린다 */
@media (max-width:920px){
  html,body{height:auto}
  body{display:block;overflow:visible}
  .top{height:auto;flex-wrap:wrap;gap:0 16px;padding:8px 16px 0}
  .nav-tabs{order:3;flex-basis:100%;overflow-x:auto;height:42px;scrollbar-width:none}
  .nav-tab{padding:0 10px}
  .folderbar{flex-wrap:wrap;padding:10px 16px}
  .pathbox{order:-1;flex-basis:100%}
  .filterrow{padding:8px 16px}
  .work,.work[data-tab="dirs"]{display:block}
  .side{border-right:0;border-bottom:1px solid var(--hairline-soft);overflow:visible}
  .stage,.stage>section{display:block}
  body.nofolder .work{display:flex;flex-direction:column}      /* 폴더 고르기가 설정 아래로 밀려나지 않게 */
  body.nofolder .stage{display:contents}
  body.nofolder #welcome{order:-1;flex:none}
  .scroll,.tree{overflow:visible}
  .section-head,.thead,.frow,.pdfrow,.dirhead,.dirrow,.dirbar{padding-left:16px;padding-right:16px}
  .prev-tools{margin-left:0}
  .thead,.frow{grid-template-columns:44px minmax(0,1fr) minmax(0,1fr) 72px;gap:8px}
  body.textcol .thead,body.textcol .frow{grid-template-columns:44px minmax(0,1fr) 100px minmax(0,1fr) 72px}
  .dirhead,.dirrow{grid-template-columns:20px minmax(0,1fr) minmax(0,1fr)}
  .dirhead span:nth-child(n+4),.dirrow .diropen{display:none}
  .dirrow{height:auto;padding-top:5px;padding-bottom:5px}
  .dirrow .dirmsg{grid-column:2/-1}
  .dirrow .dirmsg:empty{display:none}
  .pdfrange{width:110px}
  .actionbar{position:sticky;bottom:0;flex-wrap:wrap;padding:10px 16px}
  .actionbar .status{flex-basis:100%}
  .actionbar kbd{display:none}
}
@media (prefers-reduced-motion:reduce){
  *,*::after{transition:none!important;animation:none!important}
  .gauge:not(.show){transition:opacity .8s,visibility 0s .8s!important}      /* 움직임이 아니라 옅어지는 것이라 남긴다 */
}
</style>
</head>
<body class="nofolder">

<div class="connlost" id="connLost" role="alert">
  <b>FileForge 프로그램과 연결이 끊겼습니다.</b>
  FileForge 를 다시 실행하면 새 창이 열립니다. 이 탭은 닫아도 됩니다.
</div>
<div class="restarting" id="restarting" role="status">앱을 새로 켜는 중입니다…</div>

<header class="top">
  <span class="brand"><img src="data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAADAAAAAwCAMAAABg3Am1AAAAwFBMVEXbpdH43VjQWp22T6zg3NuvY+DQLInq15b/5jPVJHOpJmjPmaH4bGz///+uTmujOsLaY3PepnPeYaWlZOj/AP+sbue6iqbhZafgZaf3ZWf2Y2esb+h/f/9/f39/AH/TI3LhKXnJKo3eKnvQJo7JKYyqVarBX8CfPYP/AADoRm7iOXK3atPTZbHvVmnIKo39/f3YKHbDaMXkY5u0LqatM7EAAAC8LJvkWJH+3C/eMXXjZKTHW7WtbeHiSYX5ZGq0WclWT1k5AAAAQHRSTlP/+fr+/Pr79v75/vkIAfr/7PcLCwGx/WGxYbFhAgICDmJgsA2zA//+Af///v7+/v/+//7//wD+//7+/v/5//r/oXBROwAAAlFJREFUeNqVlueWokAQRosmSxhzGJ08G3QNyFoGVHz/t9pqobUBcfH7fW9VdXUfDoCInoetYedw+CNnec5UpN9rotcmGBBHiENd1+/y02nEeogvXBhhq5PHizwZUb9JBnijFuGHw//4c5Pmiwct7FTkyehjE2j+ynwU9RBaB70yH0ZhE4YP8GEY9aCjP8CHUR9u1l+W8BTI86e9nAIfQo6HbPZ5PitQfVjIATXPZwSa/WdW6P7K8yGcTvJ597KgmYri0FASv9mQkCrLvKCZW0th7Fp/wwP0sBMnI2iaBqa1tRzBb5Icj/Ckp8qJb18I3VrNV6iBygR6xsfjMTxR1CS0diE4qkoNaCCJ5jgXVjzCYJcOjsIH2rAzyjNOAisREhhjlw7Kljdg7EJPeGSBh62Y2BANpGnMOBqGMbkmLxhrli6JBjI1rRYEu91O5hPhb5L12lhPE4EPZJpmo+EEkiDOcOGFQFeWxFLqkiAOfeXnc2MqGiS8n+dJkPlEEPxW8e1Jjh9Dhk8EenMU4ut2vv5FSPm0g6Z1fZPmL9YXguDTMywWqq9YjaBYfzyDDH8VGiX8Wbjyczu9B8dq1IJbPBck/iIoSi2Y3OJJkPl5wPi3wjFL+RlkeDJqFN8kfneT54KMJzHrZfW5UOQZs0v5jJDyO3Z7P6lQ4LlSyscz+H6En8XP8PEIP4sH8PUQH7uAH9XnieMBwg/8NirXf0YX2q9fhlGRr7uuB/iKb5+GXam+iy7/OXlFfLcpd/dP5QdIPBew3ca39097d3f/Axe934j4D1/Kdk2zQjZ5AAAAAElFTkSuQmCC" alt="">FileForge<span class="ver" title="FileForge 버전">v__VERSION__</span></span>
  <nav class="nav-tabs" aria-label="기능">
    <button class="nav-tab active" data-tab="rename" onclick="switchTab('rename')">이름 변경</button>
    <button class="nav-tab" data-tab="organize" onclick="switchTab('organize')">폴더 정리</button>
    <button class="nav-tab" data-tab="make" onclick="switchTab('make')">폴더 만들기</button>
    <button class="nav-tab" data-tab="dirs" onclick="switchTab('dirs')">폴더 목록</button>
    <button class="nav-tab" data-tab="pdf" onclick="switchTab('pdf')">PDF · 변환</button>
  </nav>
  <div class="top-end">
    <span class="saved" id="savedAt"></span>
    <div class="recent-wrap">
      <button class="link" onclick="toggleMenu(event,'histMenu')">작업 이력</button>
      <div class="recent-menu" id="histMenu" onclick="event.stopPropagation()"><div id="histRows"></div></div>
    </div>
    <button class="link" id="btnRestart" onclick="restartApp()" title="앱이 멈춘 것 같을 때 누르세요. 입력한 내용과 실행 취소 기록은 그대로 남습니다">앱 새로고침</button>
    <button class="link" onclick="clearDraft()" title="입력한 규칙·목록을 모두 비웁니다. 파일은 바뀌지 않습니다">입력 초기화</button>
  </div>
</header>

<div class="folderbar">
  <button class="btn btn-primary" onclick="pickFolder()">폴더 선택</button>
  <label class="pathbox"><span class="ic ic-dir"></span>
    <input id="folderPath" spellcheck="false" autocomplete="off" aria-label="작업할 폴더 주소"
           placeholder="폴더 주소를 붙여넣고 Enter 를 눌러도 됩니다"
           onfocus="this.select()" onkeydown="onPathKey(event)" onblur="syncFolderBar()">
    <span id="heroPath"></span></label>
  <div class="recent-wrap">
    <button class="btn btn-secondary" onclick="toggleRecent(event)" title="최근에 쓴 폴더로 바로 바꿉니다">최근 폴더</button>
    <div class="recent-menu" id="recentMenu" onclick="event.stopPropagation()"></div>
  </div>
  <button class="btn btn-secondary" id="btnOpen" onclick="openFolder()" disabled title="탐색기에서 이 폴더 열기">탐색기로 열기</button>
  <button class="btn btn-secondary" id="btnReload" onclick="reload()" disabled title="폴더 내용을 다시 읽습니다">새로고침</button>
</div>

<div class="filterrow" id="filterRow">
  <input id="extFilter" class="search-pill" placeholder="확장자 (jpg, png)" aria-label="확장자 필터" oninput="debounceReload()">
  <div id="extChips"></div>
</div>

<div class="work" id="work" data-tab="rename">
<div class="side">
  <!-- ===== 이름 변경 ===== -->
  <section id="tab-rename">
    <div class="targetrow">
      <span class="lab" style="margin:0">변경 대상</span>
      <span><span class="seg" data-for="renameTarget">
        <button data-v="files">파일만</button><button data-v="dirs">폴더만</button><button data-v="both">둘 다</button></span>
      <select id="renameTarget" onchange="onTargetChange()">
        <option value="files">파일만</option><option value="dirs">폴더만</option><option value="both">파일 + 폴더</option>
      </select></span>
    </div>
    <div class="section-head"><h2>규칙</h2><button class="link" id="rulesOff" onclick="allRulesOff()">모두 끄기</button></div>

    <div class="rules">
      <div class="rule">
        <button class="rulehead" data-rule="rebuild" onclick="toggleRule(this)"><span class="sw"></span><span class="nm">이름 새로 입력</span><span class="ds">기존 이름을 지우고 새 이름을 넣습니다</span></button>
        <div class="panel" id="panel-rebuild">
          <div class="row"><select class="field" id="rebuildMode" onchange="onRebuildModeChange()">
            <option value="number">숫자 순번 (1, 2, 3…)</option>
            <option value="common">공통 이름 (겹치면 _1, _2, _3…)</option>
            <option value="perfile">파일마다 직접 입력</option>
          </select></div>
          <div id="rebuildNumberOpts" style="margin-top:12px">
            <div class="fld"><label class="lab" for="rebuildBase">앞에 붙일 이름</label>
              <input class="field" id="rebuildBase" placeholder="비워도 됩니다 (예: 사진_)" oninput="recompute()"></div>
            <div class="two"><div><label class="lab" for="rebuildStart">시작 번호</label>
              <input class="field" id="rebuildStart" type="number" value="1" min="0" oninput="recompute()"></div>
              <div><label class="lab" for="rebuildPad">자릿수 (앞에 0 채우기)</label>
              <input class="field" id="rebuildPad" type="number" value="3" min="1" max="6" oninput="recompute()"></div></div>
            <p class="hint" id="rebuildPadEx" style="margin-top:8px"></p>
          </div>
          <div id="rebuildCommonOpts" style="display:none;margin-top:12px">
            <input class="field" id="rebuildCommon" placeholder="모든 파일에 넣을 이름 (예: 보고서)" oninput="recompute()">
            <p class="hint" style="margin-top:8px">파일이 여러 개면 뒤에 <b>_1, _2, _3…</b> 이 자동으로 붙습니다.</p>
          </div>
          <p class="hint" id="rebuildPerfileOpts" style="display:none;margin-top:10px">오른쪽 표의 <b>붙일 텍스트</b> 칸에 파일마다 새 이름을 적으세요. 엑셀에서 여러 줄을 붙여넣을 수 있고, 칸 모서리의 ■ 를 끌면 같은 값이 채워집니다.</p>
        </div>
      </div>

      <div class="rule">
        <button class="rulehead" data-rule="mapname" onclick="toggleRule(this)"><span class="sw"></span><span class="nm">키워드별 지정값으로 변경</span><span class="ds">이름이 왼쪽 값과 같으면 오른쪽 값으로 바꿉니다</span></button>
        <div class="panel" id="panel-mapname">
          <p class="hint" style="margin-bottom:10px">예) <b>1</b> → <b>1_이력서</b> 로 두면 1.pdf 가 1_이력서.pdf 가 됩니다. 엑셀의 두 열을 그대로 붙여넣어도 됩니다.</p>
          <div id="mapFields"></div>
          <button class="btn btn-secondary btn-sm" onclick="addMapRow()">줄 추가</button>
          <details class="help"><summary>키보드로 빠르게 입력하기</summary>
            <p><b>Enter</b> 아랫줄로 (마지막 줄이면 새 줄) · <b>Ctrl+Enter</b> 바로 아래에 줄 끼워 넣기 · <b>방향키</b> 칸 이동 · <b>F2</b> 칸 고쳐 쓰기</p></details>
          <div class="multibox">
            <div class="multihead"><b>여러 폴더에 한꺼번에 적용</b>
              <button class="gobtn" id="mapClear" onclick="clearMapFolders()" style="display:none">선택 해제</button>
              <button class="btn btn-secondary btn-sm" onclick="pickManyFolders()">여러 폴더 선택</button></div>
            <p class="hint">선택창에서 끌거나 <b>Ctrl</b> 을 누른 채 클릭하면 여러 폴더를 고를 수 있습니다. 오른쪽 표에는 위에서 고른 폴더 하나만 보입니다.</p>
            <div id="mapFolderList"></div>
            <div class="multiapply" id="mapApplyRow" style="display:none">
              <span class="hint" id="mapApplyInfo"></span>
              <button class="btn btn-primary btn-sm" id="mapApplyBtn" onclick="askApplyMap()">여러 폴더에 적용</button>
            </div>
          </div>
        </div>
      </div>

      <div class="rule">
        <button class="rulehead" data-rule="replace" onclick="toggleRule(this)"><span class="sw"></span><span class="nm">찾기 / 바꾸기</span><span class="ds">이름 속 글자를 다른 글자로 바꿉니다</span></button>
        <div class="panel" id="panel-replace">
          <div class="two"><input class="field" id="findText" placeholder="찾을 텍스트" oninput="recompute()">
            <input class="field" id="replaceText" placeholder="바꿀 텍스트" oninput="recompute()"></div>
          <div class="row" style="margin-top:10px"><label class="opt"><input type="checkbox" id="useRegex" onchange="recompute()"> 정규식 사용</label></div>
        </div>
      </div>

      <div class="rule">
        <button class="rulehead" data-rule="clean" onclick="toggleRule(this)"><span class="sw"></span><span class="nm">자동 정리</span><span class="ds">공백과 특수문자를 다듬습니다</span></button>
        <div class="panel" id="panel-clean"><div class="row">
          <label class="opt"><input type="checkbox" id="cleanSpaces" checked onchange="recompute()"> 연속 공백 정리</label>
          <label class="opt"><input type="checkbox" id="cleanSpecial" onchange="recompute()"> 특수문자 제거</label>
          <label class="opt"><input type="checkbox" id="cleanUnderscore" onchange="recompute()"> 공백을 밑줄(_)로</label>
        </div></div>
      </div>

      <div class="rule">
        <button class="rulehead" data-rule="case" onclick="toggleRule(this)"><span class="sw"></span><span class="nm">영문 대소문자</span><span class="ds">영문 글자를 소문자나 대문자로 맞춥니다</span></button>
        <div class="panel" id="panel-case">
          <div class="row"><select class="field" id="caseMode" onchange="recompute()">
            <option value="lower">소문자로</option><option value="upper">대문자로</option><option value="title">단어 첫 글자만 대문자</option></select></div>
          <div class="row"><label class="opt"><input type="checkbox" id="extLower" checked onchange="recompute()"> 확장자는 항상 소문자</label></div>
        </div>
      </div>

      <div class="rule">
        <button class="rulehead" data-rule="affix" onclick="toggleRule(this)"><span class="sw"></span><span class="nm">접두사 / 접미사</span><span class="ds">모든 이름의 앞이나 뒤에 같은 글자를 붙입니다</span></button>
        <div class="panel" id="panel-affix"><div class="two">
          <input class="field" id="prefix" placeholder="이름 앞에" oninput="recompute()">
          <input class="field" id="suffix" placeholder="이름 뒤에" oninput="recompute()"></div></div>
      </div>

      <div class="rule">
        <button class="rulehead" data-rule="pertext" onclick="toggleRule(this)"><span class="sw"></span><span class="nm">파일별 텍스트</span><span class="ds">파일마다 다른 글자를 붙입니다</span></button>
        <div class="panel" id="panel-pertext">
          <span class="seg" data-for="perTextPos"><button data-v="front">이름 앞에</button><button data-v="back">이름 뒤에</button></span>
          <select id="perTextPos" onchange="recompute()"><option value="front">이름 앞에</option><option value="back">이름 뒤에</option></select>
          <p class="hint" style="margin-top:10px">오른쪽 표의 <b>붙일 텍스트</b> 칸에 적으세요. 엑셀에서 여러 줄을 붙여넣을 수 있고, 칸 모서리의 ■ 를 끌면 같은 값이 채워집니다. <b>방향키</b>로 칸을 옮기고 <b>F2</b>로 고칩니다.</p>
        </div>
      </div>

      <div class="rule">
        <button class="rulehead" data-rule="date" onclick="toggleRule(this)"><span class="sw"></span><span class="nm">날짜 붙이기</span><span class="ds">오늘 날짜나 파일 수정일을 붙입니다</span></button>
        <div class="panel" id="panel-date">
          <div class="two"><select class="field" id="dateSource" onchange="recompute()">
              <option value="today">오늘 날짜</option><option value="mtime">파일 수정일</option></select>
            <select class="field" id="dateFormat" onchange="recompute()">
              <option>YYYYMMDD</option><option>YYYY-MM-DD</option><option>YYMMDD</option><option>YYYY.MM.DD</option></select></div>
          <div style="margin-top:10px"><span class="seg" data-for="datePos"><button data-v="front">이름 앞에</button><button data-v="back">이름 뒤에</button></span>
          <select id="datePos" onchange="recompute()"><option value="front">앞에</option><option value="back">뒤에</option></select></div>
        </div>
      </div>

      <div class="rule">
        <button class="rulehead" data-rule="seq" onclick="toggleRule(this)"><span class="sw"></span><span class="nm">순번 매기기</span><span class="ds">오른쪽 표에 보이는 순서대로 번호를 붙입니다</span></button>
        <div class="panel" id="panel-seq">
          <div class="two"><div><label class="lab" for="seqStart">시작 번호</label>
            <input class="field" id="seqStart" type="number" value="1" min="0" oninput="recompute()"></div>
            <div><label class="lab" for="seqPad">자릿수 (앞에 0 채우기)</label>
            <input class="field" id="seqPad" type="number" value="2" min="1" max="6" oninput="recompute()"></div></div>
          <p class="hint" id="seqPadEx" style="margin:8px 0 10px"></p>
          <span class="seg" data-for="seqPos"><button data-v="front">이름 앞에</button><button data-v="back">이름 뒤에</button></span>
          <select id="seqPos" onchange="recompute()"><option value="front">앞에</option><option value="back">뒤에</option></select>
        </div>
      </div>
    </div>
    <p class="hint" style="padding:10px 4px 0">여러 규칙을 켜면 위에서 아래 순서로 적용됩니다.</p>
  </section>

  <!-- ===== 폴더 정리 ===== -->
  <section id="tab-organize" style="display:none">
    <div class="section-head"><h2>무엇을 기준으로 나눌까요?</h2></div>
    <div class="chips" id="orgChips">
      <button class="chip active" data-org="category" onclick="pickOrg(this)">종류별</button>
      <button class="chip" data-org="ext" onclick="pickOrg(this)">확장자별</button>
      <button class="chip" data-org="month" onclick="pickOrg(this)">수정한 달별</button>
      <button class="chip" data-org="day" onclick="pickOrg(this)">수정한 날짜별</button>
      <button class="chip" data-org="keyword" onclick="pickOrg(this)">이름 속 키워드별</button>
    </div>
    <div id="kwBox" style="display:none">
      <p class="hint" style="margin-bottom:10px">이름에 키워드가 들어간 파일을 그 키워드 이름의 폴더로 모읍니다. 여러 개에 해당하면 위쪽 키워드가 우선합니다.</p>
      <div id="kwFields"></div>
      <button class="btn btn-secondary btn-sm" id="kwAdd" onmousedown="startKwDrag(event)"
              title="클릭하면 1개 추가 · 누른 채로 아래로 끌면 여러 개 추가">키워드 추가</button>
      <span class="hint" id="kwAddHint" style="margin-left:8px"></span>
    </div>
    <p class="hint" id="orgHint" style="margin-top:14px">문서, 엑셀·데이터, 이미지, 영상, 압축 같은 종류별 폴더로 옮깁니다. 옮긴 뒤에도 실행 취소로 되돌릴 수 있습니다.</p>
  </section>

  <!-- ===== 폴더 만들기 ===== -->
  <section id="tab-make" style="display:none">
    <div class="section-head"><h2>어떻게 만들까요?</h2></div>
    <div class="chips" id="mkChips">
      <button class="chip active" data-mk="list" onclick="pickMk(this)">목록으로</button>
      <button class="chip" data-mk="number" onclick="pickMk(this)">번호로</button>
      <button class="chip" data-mk="date" onclick="pickMk(this)">날짜로</button>
      <button class="chip" data-mk="combo" onclick="pickMk(this)">두 목록 조합 (A × B)</button>
      <button class="chip" data-mk="fromfiles" onclick="pickMk(this)">파일 이름으로</button>
    </div>

    <div class="mkpanel show" id="mk-list">
      <label class="lab" for="mkList">폴더 이름을 한 줄에 하나씩</label>
      <textarea class="area" id="mkList" placeholder="1_기획&#10;2_디자인&#10;3_개발" oninput="renderMake()"></textarea>
      <div class="mk-actions">
        <button class="btn btn-secondary btn-sm" onclick="mkFromClipboard()">붙여넣기</button>
        <button class="btn btn-secondary btn-sm" onclick="mkDedup()">중복 줄 정리</button>
        <button class="btn btn-secondary btn-sm" onclick="mkSample()">예시로 채우기</button>
        <button class="btn btn-secondary btn-sm" onclick="$('mkList').value='';renderMake();scheduleSave()">비우기</button>
      </div>
      <p class="hint" style="margin-top:10px">엑셀 열을 그대로 붙여넣어도 됩니다. <b>2026/01월</b> 처럼 / 를 쓰면 하위 폴더까지 만듭니다.</p>
    </div>

    <div class="mkpanel" id="mk-number">
      <div class="two"><div><label class="lab" for="mkNumBase">앞에 붙일 이름</label><input class="field" id="mkNumBase" placeholder="예: 사진_" oninput="renderMake()"></div>
        <div><label class="lab" for="mkNumTail">뒤에 붙일 이름</label><input class="field" id="mkNumTail" placeholder="비워도 됩니다" oninput="renderMake()"></div></div>
      <div class="two" style="grid-template-columns:1fr 1fr 1fr"><div><label class="lab" for="mkNumStart">시작 번호</label><input class="field" id="mkNumStart" type="number" value="1" min="0" oninput="renderMake()"></div>
        <div><label class="lab" for="mkNumPad">자릿수</label><input class="field" id="mkNumPad" type="number" value="2" min="1" max="6" oninput="renderMake()"></div>
        <div><label class="lab" for="mkNumCount">개수 (최대 500)</label><input class="field" id="mkNumCount" type="number" value="10" min="1" max="500" oninput="renderMake()"></div></div>
    </div>

    <div class="mkpanel" id="mk-date">
      <div class="two"><div><label class="lab" for="mkDateFrom">시작</label><input class="field" id="mkDateFrom" type="date" onchange="renderMake()"></div>
        <div><label class="lab" for="mkDateTo">종료</label><input class="field" id="mkDateTo" type="date" onchange="renderMake()"></div></div>
      <div class="two"><div><label class="lab" for="mkDateUnit">간격</label><select class="field" id="mkDateUnit" onchange="renderMake()">
          <option value="day">하루마다</option><option value="week">일주일마다</option><option value="month" selected>한 달마다</option></select></div>
        <div><label class="lab" for="mkDateFmt">형식</label><select class="field" id="mkDateFmt" onchange="renderMake()">
          <option value="YYYY-MM">2026-01</option><option value="YYYY년 MM월">2026년 01월</option>
          <option value="YYYY-MM-DD">2026-01-05</option><option value="YYYYMMDD">20260105</option><option value="MM월">01월</option></select></div></div>
      <div class="fld"><label class="lab" for="mkDatePre">앞에 붙일 이름</label><input class="field" id="mkDatePre" placeholder="비워도 됩니다" oninput="renderMake()"></div>
    </div>

    <div class="mkpanel" id="mk-combo">
      <div class="two"><div><label class="lab" for="mkComboA">A 목록 (한 줄에 하나)</label><textarea class="area" id="mkComboA" placeholder="영업팀&#10;관리팀" oninput="renderMake()"></textarea></div>
        <div><label class="lab" for="mkComboB">B 목록 (한 줄에 하나)</label><textarea class="area" id="mkComboB" placeholder="1월&#10;2월" oninput="renderMake()"></textarea></div></div>
      <div class="fld" style="margin-top:12px"><label class="lab" for="mkComboMode">합치는 방법</label><select class="field" id="mkComboMode" onchange="renderMake()">
        <option value="nested">A 폴더 안에 B 폴더 (영업팀/1월)</option><option value="flat">한 이름으로 합치기 (영업팀_1월)</option></select></div>
      <div class="fld"><label class="lab" for="mkComboSep">이어붙일 기호 (한 이름으로 합칠 때)</label><input class="field" id="mkComboSep" value="_" oninput="renderMake()"></div>
    </div>

    <div class="mkpanel" id="mk-fromfiles">
      <div class="fld"><label class="lab" for="mkFfMode">폴더 이름으로 쓸 부분</label><select class="field" id="mkFfMode" onchange="renderMake()">
        <option value="whole">파일 이름 전체 (확장자 제외)</option><option value="delim">기호 앞부분까지</option><option value="firstN">앞에서 N글자</option></select></div>
      <div class="two"><div><label class="lab" for="mkFfDelim">기호</label><input class="field" id="mkFfDelim" value="_" oninput="renderMake()"></div>
        <div><label class="lab" for="mkFfN">글자 수</label><input class="field" id="mkFfN" type="number" value="4" min="1" max="40" oninput="renderMake()"></div></div>
      <div class="row" style="margin-top:12px"><label class="opt"><input type="checkbox" id="mkFfMove" onchange="renderMake()"> 만든 폴더로 파일도 함께 옮기기</label></div>
    </div>

    <div id="mkCommon">
      <div class="fld"><label class="lab" for="mkParent">상위 폴더</label>
        <input class="field" id="mkParent" placeholder="비우면 선택한 폴더 바로 아래에 만듭니다" oninput="renderMake()"></div>
      <div class="fld"><label class="lab" for="mkSubs">모든 폴더 안에 함께 만들 하위 폴더</label>
        <input class="field" id="mkSubs" placeholder="예: 01_원본, 02_작업, 03_완료" oninput="renderMake()"></div>
    </div>
  </section>

  <!-- ===== PDF · 변환 ===== -->
  <section id="tab-pdf" style="display:none">
    <div id="pdfOps">
      <div class="oplabel">PDF</div>
      <div class="chips">
        <button class="chip active" data-op="merge" onclick="pickPdfOp(this)">PDF 병합</button>
        <button class="chip" data-op="split" onclick="pickPdfOp(this)">PDF 분할 · 페이지 삭제</button>
        <button class="chip" data-op="compress" onclick="pickPdfOp(this)">PDF 용량 줄이기</button>
        <button class="chip" data-op="pdf2img" onclick="pickPdfOp(this)">PDF → 이미지</button>
      </div>
      <div class="oplabel">문서 → PDF</div>
      <div class="chips" style="grid-template-columns:1fr 1fr 1fr">
        <button class="chip" data-op="hwp2pdf" onclick="pickPdfOp(this)">한글 → PDF</button>
        <button class="chip" data-op="word2pdf" onclick="pickPdfOp(this)">워드 → PDF</button>
        <button class="chip" data-op="excel2pdf" onclick="pickPdfOp(this)">엑셀 → PDF</button>
      </div>
      <div class="oplabel">이미지</div>
      <div class="chips">
        <button class="chip" data-op="img2pdf" onclick="pickPdfOp(this)">이미지 → PDF</button>
        <button class="chip" data-op="img2img" onclick="pickPdfOp(this)">이미지 형식 변환</button>
      </div>
      <div class="oplabel">엑셀 합치기</div>
      <div class="chips">
        <button class="chip" data-op="xlsmerge" onclick="pickPdfOp(this)">시트 합치기</button>
        <button class="chip" data-op="xlsappend" onclick="pickPdfOp(this)">행 통합</button>
      </div>
    </div>
    <div id="pdfOptions"></div>
  </section>
</div>

<main class="stage">
  <div id="welcome"><div class="wbox">
    <h1>작업할 폴더를 골라 주세요</h1>
    <p>실행하기 전에는 어떤 파일도 바뀌지 않고, 이름 변경과 폴더 정리는 실행한 뒤에도 한 번에 되돌릴 수 있습니다.</p>
    <button class="btn btn-primary btn-lg" onclick="pickFolder()">폴더 선택</button><span class="hint">이 화면 아무 곳이나 눌러도 됩니다</span>
    <div class="wrecent" id="wRecent"></div>
  </div></div>

  <section id="orgTreeWrap" style="display:none">
    <div class="section-head"><h2>정리한 뒤 폴더 구조</h2><span class="count" id="orgTreeInfo"></span></div>
    <div id="orgTree" class="tree"></div>
  </section>

  <section id="mkTreeWrap" style="display:none">
    <div class="section-head"><h2>만들어질 폴더</h2><span class="count" id="mkInfo"></span></div>
    <div id="mkTree" class="tree"></div>
  </section>

  <section id="previewSection">
    <div class="section-head"><h2>미리보기</h2>
      <span class="seg" id="viewSeg">
        <button data-view="all" class="on" onclick="setView('all')">전체<i id="nAll"></i></button>
        <button data-view="changed" onclick="setView('changed')">바뀌는 것<i id="nChanged"></i></button>
        <button data-view="conflict" onclick="setView('conflict')">문제<i id="nConflict"></i></button></span>
      <span class="prev-tools">
        <select id="sortMode" onchange="onSortChange()" aria-label="정렬" title="순번은 이 순서대로 매겨집니다">
          <option value="asc">이름순</option><option value="desc">이름 거꾸로</option>
          <option value="old">오래된 것부터</option><option value="new">최근 것부터</option>
          <option value="manual" hidden>직접 옮긴 순서</option></select>
        <button class="btn btn-secondary btn-sm" onclick="selectAll()">전체 선택</button>
        <button class="btn btn-secondary btn-sm" onclick="deselectAll()">전체 해제</button>
      </span>
    </div>
    <div class="thead"><span title="줄을 누르면 제외하거나 다시 넣습니다. 줄 위를 끌면 여러 개를 한 번에 바꿉니다. ⠿ 를 끌면 순서가 바뀝니다.">포함</span><span>현재 이름</span><span class="col-text">붙일 텍스트</span><span>바뀔 이름</span><span>상태</span></div>
    <div class="scroll"><div id="rows" data-view="all"></div><div class="viewempty empty">해당하는 항목이 없습니다.</div></div>
  </section>

  <section id="pdfStage" style="display:none">
    <div class="section-head"><h2>파일 고르기</h2><span class="count" id="pdfListInfo"></span>
      <span class="prev-tools" id="pdfAllWrap">
        <button class="btn btn-secondary btn-sm" onclick="pdfSelectAll()">전체 선택</button>
        <button class="btn btn-secondary btn-sm" onclick="pdfDeselectAll()">전체 해제</button></span>
    </div>
    <div id="pdfResult" role="status"></div>
    <div id="pdfList" class="scroll"></div>
  </section>

  <!-- ===== 폴더 목록 ===== -->
  <section id="tab-dirs" style="display:none">
    <div class="section-head"><h2>폴더 목록</h2><span class="count" id="dirInfo"></span>
      <span class="prev-tools">
        <label class="opt"><input type="checkbox" id="dirFullPath"> 전체 경로로 복사</label>
        <button class="btn btn-secondary btn-sm" id="dirCopySel" onclick="copyDirs('sel')" disabled>선택한 폴더 복사</button>
        <button class="btn btn-secondary btn-sm" id="dirCopyAll" onclick="copyDirs('view')" disabled title="Ctrl+C">전체 복사</button></span>
    </div>
    <div class="dirbar">
      <input class="field" id="dirFilter" placeholder="키워드로 거르기 (예: 2024, 보고서)" oninput="onDirFilter()">
      <select class="field" id="dirFilterMode" onchange="onDirFilter()">
        <option value="in">들어간 폴더만</option><option value="out">들어간 폴더 빼고</option></select>
      <span class="sep"></span>
      <input class="field" id="dirFind" placeholder="찾을 글자" onkeydown="if(event.key==='Enter'){event.preventDefault();dirReplaceAll();}">
      <input class="field" id="dirRepl" placeholder="바꿀 글자" onkeydown="if(event.key==='Enter'){event.preventDefault();dirReplaceAll();}">
      <button class="btn btn-secondary btn-sm" onclick="dirReplaceAll()" title="선택한 폴더에만 적용합니다. 선택이 없으면 보이는 폴더 전체에 적용합니다">새 이름에 적용</button>
      <button class="link" style="margin-left:auto" onclick="dirResetAll()">입력 모두 되돌리기</button>
    </div>
    <details class="help" style="margin:0;padding:0 20px 10px"><summary>엑셀로 한꺼번에 바꾸는 방법</summary>
      <p><b>전체 복사</b> → 엑셀에서 고치기 → 고친 목록을 <b>새 이름</b> 첫 칸에 붙여넣기 → <b>Ctrl+Enter</b>.
        <b>기존 이름 | 새 이름</b> 두 칸을 함께 붙여넣으면 순서가 달라도 이름끼리 맞춰 들어갑니다.<br>
        줄을 누르면 선택되고 <b>Shift</b> 로 범위를 고릅니다. 새 이름 칸에서 <b>Enter</b> 는 아래로, <b>Esc</b> 는 되돌리기입니다.</p></details>
    <div class="dirhead">
      <label title="보이는 폴더 모두 선택"><input type="checkbox" class="dirchk" id="dirAll" onchange="dirToggleAll(this.checked)"></label>
      <span>현재 폴더 이름</span><span>새 이름</span><span></span><span></span>
    </div>
    <div id="dirRows" class="scroll"></div>
  </section>
</main>
</div>

<div class="actionbar">
  <div class="gauge" id="gauge" role="progressbar" aria-label="작업 진행률" aria-valuemin="0" aria-valuemax="100"><i id="gaugeBar"></i></div>
  <span class="status" id="statusBar" role="status"></span>
  <button class="btn btn-secondary btn-lg" id="btnUndo" onclick="doUndo()" disabled>실행 취소<kbd>Ctrl+Z</kbd></button>
  <button class="btn btn-primary btn-lg" id="btnRun" onclick="askExecute()" disabled></button>
  <button class="btn btn-primary btn-lg" id="pdfRun" onclick="runPdfOp()" disabled></button>
</div>

<div class="toast" id="toast" role="status"><span id="toastMsg"></span><button id="toastAct"></button><button id="toastX" aria-label="닫기" onclick="hideToast()">닫기</button></div>

<div class="scrim" id="scrim" onmousedown="if(event.target===this)$('dlgCancel').click()">
  <div class="dialog" role="dialog" aria-modal="true" aria-labelledby="dlgTitle">
    <h3 id="dlgTitle"></h3>
    <p id="dlgBody"></p>
    <div class="row">
      <button class="btn btn-secondary btn-lg" id="dlgCancel" onclick="closeDialog()">취소</button>
      <button class="btn btn-primary btn-lg" id="dlgOk">실행</button>
    </div>
  </div>
</div>

<script>
const INVALID = /[\\/:*?"<>|]/;
const CATEGORIES = {
  "문서":["doc","docx","hwp","hwpx","pdf","txt","rtf","odt","md"],
  "엑셀·데이터":["xls","xlsx","xlsm","csv","tsv","ods"],
  "프레젠테이션":["ppt","pptx","key","odp"],
  "이미지":["jpg","jpeg","png","gif","bmp","tif","tiff","webp","heic","svg","raw"],
  "영상":["mp4","avi","mkv","mov","wmv","flv","webm","m4v"],
  "음악":["mp3","wav","flac","m4a","wma","aac","ogg"],
  "압축":["zip","rar","7z","tar","gz","egg","alz"],
  "실행·설치":["exe","msi","bat","cmd","apk","dmg"],
};

let state = {folder:"", files:[], allNames:[], dirs:[], hidden:[], tab:"rename", org:"category",
             preview:[], canUndo:false, perText:{}, nApply:0, nConflict:0,
             pdfOp:"merge", pdfFiles:[], pdfFilesOrig:[], pdfSeq:{}, pdfSelected:new Set(), pdfRanges:{}, keywords:[], mapRules:[],
             mapFolders:[], mapScan:[],
             dirList:[], dirOthers:[], dirFolder:"", dirSel:new Set(), dirNew:{}, dirAnchor:null,
             renameTarget:"files", sortMode:"asc", filesOrig:[], loadedInclude:"", mkMode:"list", mkPlan:null};
const $ = id => document.getElementById(id);
const IS_WIN = /Win/.test(navigator.platform);
// 지금 폴더 안에 있는 항목의 전체 주소
function pathIn(name){ return state.folder.replace(/[\\/]+$/, "") + (IS_WIN ? "\\" : "/") + name; }

// 서버(이 PC 의 FileForge)가 꺼졌거나 응답이 이상해도 화면이 멈추지 않도록, 실패를 늘 {error} 로 돌려준다.
const CONN_LOST = "FileForge 프로그램과 연결이 끊겼습니다. FileForge 를 다시 실행해 주세요.";
// 금방 끝나야 하는 요청. 이보다 늦으면 까닭 없이 기다리게 두지 않고 알린다.
const QUICK = new Set(["/api/list","/api/names","/api/subdirs","/api/checkdirs","/api/map_scan","/api/open"]);
const inflight = new Set();          // 답을 기다리는 요청들 — 새로고침할 때 한꺼번에 끊는다
let restarting = false;
async function api(path, body){
  let r;
  const stop = new AbortController(); inflight.add(stop);
  let slow = false;
  const timer = QUICK.has(path) ? setTimeout(()=>{
    slow = true;
    toast("폴더의 답이 늦어지고 있습니다. 네트워크 폴더라면 연결을 확인해 주세요.", "앱 새로고침", restartApp, 600000);
  }, 8000) : 0;
  try{
    r = await fetch(path,{method:"POST",headers:{"Content-Type":"application/json"},
                          body:JSON.stringify(body||{}), signal:stop.signal});
    return await r.json();
  }catch(e){
    if(restarting) return {error: "앱을 새로 켜는 중입니다."};
    if(r) return {error: `프로그램이 알 수 없는 응답을 보냈습니다 (${r.status}). 오른쪽 위 '앱 새로고침'을 눌러 주세요.`};
    showConnLost(true);
    return {error: CONN_LOST};
  }finally{
    clearTimeout(timer); inflight.delete(stop);
    if(slow) hideToast();
  }
}

// 앱이 멈춘 것 같을 때: 입력을 저장하고, 프로그램을 새로 켠 뒤 화면을 다시 부른다.
async function restartApp(){
  if(restarting) return;
  restarting = true;
  clearTimeout(saveTimer);
  try{ doSave(); }catch(e){}
  const box = $("restarting"); box.textContent = "앱을 새로 켜는 중입니다…"; box.classList.add("show");
  inflight.forEach(c=>c.abort());    // 답 없는 요청이 연결을 다 차지하고 있으면 새 요청이 나가지 못한다
  const ask = (path, ms, opt)=>fetch(path, {...opt, signal:AbortSignal.timeout(ms)}).then(r=>r.json());
  const fail = msg=>{ restarting = false; box.classList.remove("show"); setStatus(msg, true); };
  let old;
  try{
    const res = await ask("/api/restart", 8000, {method:"POST", body:"{}"});
    if(res.error) return fail(res.error);
    old = res.pid;
  }catch(e){ fail(CONN_LOST); showConnLost(true); return; }
  for(const end = Date.now() + 40000; Date.now() < end; ){
    await new Promise(r=>setTimeout(r, 250));
    try{
      const now = await ask("/api/hello", 1500);
      if(now.pid && now.pid !== old){ location.reload(); return; }
    }catch(e){}
  }
  fail(CONN_LOST); showConnLost(true);
}
// 화면 쪽에서 난 오류로 눌러도 반응이 없을 때도 빠져나갈 길을 보여 준다.
function onPageError(e){
  const msg = String((e.reason && e.reason.message) || e.message || "");
  if(restarting || !msg || /ResizeObserver|AbortError/.test(msg)) return;
  toast("화면에 문제가 생겼습니다. 단추가 듣지 않으면 새로고침해 주세요.", "앱 새로고침", restartApp, 30000);
}
window.addEventListener("error", onPageError);
window.addEventListener("unhandledrejection", onPageError);
function showConnLost(on){
  const el = $("connLost"); if(el) el.classList.toggle("show", !!on);
}

// 폴더 선택창을 띄우고 기다린다. 이미 떠 있으면 새로 청하지 않고 그 창을 앞으로 꺼낸다.
let picking = false;
async function askFolder(path, start){
  if(picking){
    const r = await api("/api/pick_show");
    if(r.ok) setStatus("이미 열려 있는 폴더 선택창에서 골라 주세요");
    return {};
  }
  picking = true;
  const prev = $("statusBar").innerHTML;
  setStatus("폴더 선택창에서 골라 주세요. 창이 안 보이면 단추를 한 번 더 누르세요");
  try{ return await api(path, {start}); }
  finally{ picking = false; setStatus(prev, false, true); }
}
async function pickFolder(){
  const res = await askFolder("/api/pick", state.folder);
  if(res.error){ setStatus(res.error, true); return; }
  if(res.path) await goFolder(res.path);
}

// 작업할 폴더를 바꾼다. 못 여는 주소면 이유를 알리고 하던 폴더를 그대로 둔다.
async function goFolder(path){
  let p = String(path || "").trim().replace(/^"+|"+$/g, "").trim();     // 탐색기 '경로로 복사'의 따옴표
  if(!p) return;
  if(/^[A-Za-z]:$/.test(p)) p += "\\";
  if(!(IS_WIN ? /^([A-Za-z]:[\\/]|[\\/]{2})/ : /^\//).test(p)){
    setStatus(`${IS_WIN ? "C:\\" : "/"} 로 시작하는 전체 주소를 넣어 주세요.`, true); return;
  }
  const prev = state.folder;
  state.folder = p;
  const err = await reload();
  if(err){ state.folder = prev; syncFolderBar(); setStatus(err, true); }
}
function onPathKey(e){
  if(e.key === "Escape"){ syncFolderBar(); e.target.blur(); return; }
  if(e.key !== "Enter" || e.isComposing) return;
  e.preventDefault(); e.stopPropagation();
  const v = e.target.value; e.target.blur(); goFolder(v);
}
// 폴더 줄을 지금 상태에 맞춘다
function syncFolderBar(){
  const on = !!state.folder;
  document.body.classList.toggle("nofolder", !on);
  if(document.activeElement !== $("folderPath") || !on) $("folderPath").value = state.folder;
  $("btnOpen").disabled = $("btnReload").disabled = !on;
  if(!on){ $("heroPath").textContent = ""; renderWelcome(); }
}
let welcomeHtml = "";
function renderWelcome(){
  const list = recentFolders(5);
  const h = list.length ? "<h3>최근에 쓴 폴더</h3>" + recentRows(list) : "";
  if(h !== welcomeHtml) $("wRecent").innerHTML = welcomeHtml = h;   // 누르는 도중에 줄이 새로 만들어지면 클릭이 빗나간다
}

let reloadTimer;
function debounceReload(){ clearTimeout(reloadTimer); reloadTimer=setTimeout(()=>reload(),300); }

// 지금 화면에 필요한 목록 종류 — '이름 변경' 탭에서만 폴더를 함께 불러온다
function neededInclude(){
  return state.tab==="rename" ? (state.renameTarget || "files") : "files";
}

// 목록 요청은 답이 오는 데 시간이 걸린다. 그 사이에 폴더나 조건을 바꾸면
// 먼저 보낸 요청의 답이 나중에 도착해, 방금 고른 조건의 목록을 덮어쓸 수 있다.
// 요청마다 번호를 붙여, 가장 마지막 요청의 답만 화면에 반영한다.
let listToken = 0;

async function reload(silent){
  if(!state.folder) return;
  const exts = $("extFilter").value.split(",").map(s=>s.trim().toLowerCase().replace(/^\./,"")).filter(Boolean);
  const include = neededInclude();
  const token = ++listToken;
  const res = await api("/api/list",{folder:state.folder, exts, include});
  if(token !== listToken) return;            // 더 새 요청이 있으면 이 답은 버린다
  if(res.error){
    if(silent && res.error !== CONN_LOST){   // 시작할 때 되살린 폴더가 없어졌을 뿐이니 부드럽게 안내 (init)
      state.folder = ""; syncFolderBar();
    }else setStatus(res.error, true);
    return res.error;
  }
  if(res.folder) state.folder = res.folder;
  res.files.forEach(f=>f.excluded=false);
  state.files = res.files; state.allNames = res.allNames; state.dirs = res.dirs || [];
  state.hidden = res.hidden || [];
  state.filesOrig = res.files;
  state.canUndo = !!res.canUndo; $("btnUndo").disabled = !res.canUndo;
  if(state.sortMode === "manual") state.sortMode = "asc";
  sortFiles();
  // 파일별 텍스트는 다른 폴더로 옮겼을 때만 비운다. 예전에는 목록을 다시 읽을 때마다
  // (확장자 필터 입력, 탭 전환, 실행 뒤, '이어서 하기' 복원 직후) 입력한 내용이 모두 사라졌다.
  if(state.textFolder !== state.folder){ state.perText = {}; state.textFolder = state.folder; }
  state.loadedInclude = include;
  const nDir = state.files.filter(f=>f.isDir).length, nFile = state.files.length - nDir;
  syncFolderBar();
  $("heroPath").textContent = include==="files" ? `파일 ${nFile}개` : `파일 ${nFile}개 · 폴더 ${nDir}개`;
  rememberFolder(state.folder);
  renderExtChips();
  savePrefs();
  recompute();
  if(state.tab==="pdf") loadPdfFiles();
  if(state.tab==="dirs") await loadDirs();   // 폴더를 바꾸거나 되돌리기 뒤에도 목록을 새로 읽는다
}

// ----- 확장자 단추: 폴더에 있는 확장자를 세어 눌러서 고르게 한다 -----
function extList(){
  return $("extFilter").value.split(",").map(s=>s.trim().toLowerCase().replace(/^\./,"")).filter(Boolean);
}
function renderExtChips(){
  const box = $("extChips");
  if(state.renameTarget === "dirs" && state.tab === "rename"){ box.innerHTML = ""; return; }
  const skip = new Set(state.dirs.concat(state.hidden)), cnt = new Map();
  state.allNames.forEach(n=>{
    if(skip.has(n)) return;
    const i = n.lastIndexOf("."); if(i <= 0 || i === n.length - 1) return;
    const x = n.slice(i + 1).toLowerCase(); cnt.set(x, (cnt.get(x) || 0) + 1);
  });
  const on = new Set(extList());
  const list = [...cnt].sort((a,b)=>(on.has(b[0]) - on.has(a[0])) || b[1] - a[1]).slice(0, 12);
  box.innerHTML = list.map(([x,n])=>`<button class="extchip${on.has(x) ? " on" : ""}" data-x="${escA(x)}" aria-pressed="${on.has(x)}">${esc(x)}<span>${n}</span></button>`).join("");
}
function toggleExt(x){
  const cur = extList(), i = cur.indexOf(x);
  if(i >= 0) cur.splice(i, 1); else cur.push(x);
  $("extFilter").value = cur.join(", ");
  reload();
}

// ----- 정렬: 순번은 표에 보이는 차례대로 붙으므로, 차례를 쉽게 바꿀 수 있어야 한다 -----
function sortFiles(){
  const m = state.sortMode, src = state.filesOrig;
  if(m === "manual") return;
  const byTime = d => (a,b)=>(b.isDir - a.isDir) || d * (a.mtime - b.mtime);
  state.files = m === "desc" ? [...src.filter(f=>f.isDir).reverse(), ...src.filter(f=>!f.isDir).reverse()]
              : m === "old" ? [...src].sort(byTime(1))
              : m === "new" ? [...src].sort(byTime(-1)) : [...src];
  $("sortMode").value = m;
}
function onSortChange(){ state.sortMode = $("sortMode").value; sortFiles(); savePrefs(); recompute(); }

// ----- 미리보기 거르기: 전체 / 바뀌는 것 / 문제 -----
function setView(v){
  $("rows").dataset.view = v;
  document.querySelectorAll("#viewSeg button").forEach(b=>b.classList.toggle("on", b.dataset.view === v));
  syncViewSeg();
}
function syncViewSeg(){
  const v = $("rows").dataset.view;
  $("nAll").textContent = state.files.length || "";
  $("nChanged").textContent = state.nApply || "";
  $("nConflict").textContent = state.nConflict || "";
  $("nConflict").parentElement.classList.toggle("warn", state.nConflict > 0);
  $("rows").toggleAttribute("data-none", !(v === "changed" ? state.nApply : v === "conflict" ? state.nConflict : 1));
}

// ----- 단추형 선택칸: 뒤에 숨은 select 의 값을 바꾼다 -----
function syncSegs(){
  document.querySelectorAll(".seg[data-for]").forEach(g=>{
    const v = $(g.dataset.for).value;
    g.querySelectorAll("button").forEach(b=>{
      b.classList.toggle("on", b.dataset.v === v); b.setAttribute("aria-pressed", b.dataset.v === v);
    });
  });
}
document.addEventListener("click", e=>{
  const x = e.target.closest(".extchip"); if(x){ toggleExt(x.dataset.x); return; }
  const b = e.target.closest(".seg[data-for] button"); if(!b) return;
  const sel = $(b.parentElement.dataset.for);
  sel.value = b.dataset.v; sel.dispatchEvent(new Event("change", {bubbles:true})); syncSegs();
});

// 실행 단추에는 무엇을 몇 개 하는지 적는다
function setRunLabel(n){
  const what = {rename:"이름 변경", organize:"폴더로 정리", make:"폴더 만들기", dirs:"폴더 이름 변경"}[state.tab] || "실행";
  $("btnRun").innerHTML = (n ? `${n}개 ` : "") + what + "<kbd>Ctrl+Enter</kbd>";
}
function syncFilterRow(){
  const on = state.tab==="rename" || state.tab==="organize" || (state.tab==="make" && state.mkMode==="fromfiles");
  $("filterRow").style.display = on ? "" : "none";
}

async function switchTab(tab){
  state.tab = tab;
  $("work").dataset.tab = tab;
  document.querySelectorAll(".nav-tab").forEach(b=>b.classList.toggle("active", b.dataset.tab===tab));
  $("tab-rename").style.display = tab==="rename" ? "" : "none";
  $("tab-organize").style.display = tab==="organize" ? "" : "none";
  $("tab-make").style.display = tab==="make" ? "" : "none";
  $("tab-pdf").style.display = tab==="pdf" ? "" : "none";
  $("tab-dirs").style.display = tab==="dirs" ? "" : "none";
  $("previewSection").style.display = (tab==="rename" || tab==="organize") ? "" : "none";
  $("orgTreeWrap").style.display = tab==="organize" ? "" : "none";
  $("mkTreeWrap").style.display = tab==="make" ? "" : "none";
  $("pdfStage").style.display = tab==="pdf" ? "" : "none";
  document.querySelector(".side").scrollTop = 0;
  syncFilterRow(); setRunLabel(0);
  savePrefs();
  if(tab==="pdf"){
    if(!state.warmed){ state.warmed = true; api("/api/warm"); }   // 첫 실행을 기다리지 않도록 미리 준비
    renderPdfOptions(); loadPdfFiles(); return;
  }
  if(tab==="dirs"){ renderDirs(); await loadDirs(); return; }
  // 탭마다 필요한 목록이 달라서(폴더 포함 여부) 다르면 다시 불러온다
  if(state.folder && neededInclude() !== state.loadedInclude){ await reload(); return; }
  renderExtChips();
  recompute();
}

// 이름 변경 대상(파일/폴더) 전환
async function onTargetChange(silent){
  state.renameTarget = $("renameTarget").value;
  const dirsOnly = state.renameTarget === "dirs";
  $("extFilter").disabled = dirsOnly;                       // 폴더는 확장자가 없음
  $("extFilter").placeholder = dirsOnly ? "폴더는 확장자 없음" : "확장자 (jpg, png)";
  syncSegs();
  savePrefs();
  if(state.folder) await reload(silent); else recompute();
}

function allRulesOff(){
  document.querySelectorAll("[data-rule].active").forEach(c=>{
    c.classList.remove("active"); $("panel-"+c.dataset.rule).classList.remove("show");
  });
  recompute(); scheduleSave();
}
function toggleRule(chip){
  chip.classList.toggle("active");
  if(chip.classList.contains("active")){       // 켜자마자 바로 칠 수 있게 첫 입력칸으로
    setTimeout(()=>{ const f = $("panel-"+chip.dataset.rule).querySelector("input:not([type=checkbox])");
                     if(f && f.offsetParent) f.focus(); }, 0);
  }
  $("panel-"+chip.dataset.rule).classList.toggle("show", chip.classList.contains("active"));
  // '키워드별 지정값으로 변경'을 처음 켜면 빈 줄 10개를 보여준다
  if(chip.dataset.rule==="mapname" && chip.classList.contains("active") && state.mapRules.length===0)
    initMapRows(10);
  recompute(); scheduleSave();
}
let ruleSet = null;        // 미리보기를 계산하는 동안만 켜진 규칙을 모아 둔다 (줄마다 화면을 뒤지지 않게)
function ruleOn(name){
  if(ruleSet) return ruleSet.has(name);
  const c = document.querySelector('[data-rule="'+name+'"]');
  return c && c.classList.contains("active");
}
function pickOrg(chip){
  document.querySelectorAll("#orgChips .chip").forEach(c=>c.classList.remove("active"));
  chip.classList.add("active");
  state.org = chip.dataset.org;
  const kw = state.org==="keyword";
  $("kwBox").style.display = kw ? "" : "none";
  $("orgHint").style.display = kw ? "none" : "";
  if(kw && state.keywords.length===0){ state.keywords=["",""]; renderKwFields(); }
  recompute(); scheduleSave();
}

// ----- 키워드별 정리: 동적 입력 필드 -----
function sanitizeFolder(s){
  // 끝의 마침표·공백은 윈도우가 떼어 버리고, 비면 경로가 폴더 밖을 가리키게 된다
  let v = s.trim().replace(/[\\/:*?"<>|]/g,"_").replace(/[. ]+$/,"");
  if(!v) v = "_";
  if(DIR_RESERVED.test(v.split(".")[0].trim())) v += "_";
  return v;
}

function renderKwFields(){
  let h = "";
  state.keywords.forEach((k,i)=>{
    h += `<div class="kwrow"><span class="kwnum">${i+1}</span>
      <input class="field" value="${escA(k)}" placeholder="키워드 (예: 계약)"
             oninput="onKwInput(${i}, this.value)" onkeydown="onKwKey(event,${i})" onpaste="onKwPaste(event,${i})">
      <button class="kwdel" onclick="removeKeyword(${i})" title="삭제">×</button></div>`;
  });
  $("kwFields").innerHTML = h;
}
function onKwInput(i, val){ state.keywords[i] = val; recompute(); }
function onKwKey(e, i){                       // Enter: 아랫줄로, 마지막 줄이면 새 줄
  if(e.key !== "Enter" || e.ctrlKey || e.metaKey || e.isComposing || e.keyCode === 229) return;
  e.preventDefault();
  if(i + 1 >= state.keywords.length) addKeyword();
  else $("kwFields").querySelectorAll(".field")[i + 1].focus();
}
// 붙여넣은 여러 줄을 줄·칸으로 나눈다. 한 칸짜리면 null (평소처럼 붙여넣기)
function pastedRows(e){
  const t = ((e.clipboardData || window.clipboardData).getData("text") || "").replace(/\r\n?/g,"\n").replace(/\n+$/,"");
  return /[\n\t]/.test(t) ? t.split("\n").map(l=>l.split("\t").map(c=>c.trim())) : null;
}
function onKwPaste(e, i){
  const rows = pastedRows(e); if(!rows) return;
  e.preventDefault();
  const vals = rows.flat().filter(Boolean);
  state.keywords.splice(i, vals.length, ...vals);
  renderKwFields(); recompute(); scheduleSave();
}
// 엑셀의 두 열(기존 이름 | 바꿀 이름)을 한꺼번에 붙여넣는다. 한 열이면 그 칸 아래로 채운다.
function onMapPaste(e, i, key){
  const rows = pastedRows(e); if(!rows) return;
  e.preventDefault();
  rows.forEach((r, k)=>{
    while(state.mapRules.length <= i + k) state.mapRules.push({a:"", b:""});
    const m = state.mapRules[i + k];
    if(r.length > 1){ m.a = r[0]; m.b = r[1]; } else m[key] = r[0];
  });
  renderMapFields(); recompute(); scheduleMapScan(); scheduleSave();
  focusMapCell(i, key);
}

// ----- 키워드별 지정값으로 변경: A → B 매핑 입력 (Enter로 줄 추가) -----
function initMapRows(n){
  state.mapRules = [];
  for(let i=0;i<n;i++) state.mapRules.push({a:"", b:""});
  renderMapFields();
}
function renderMapFields(){
  let h = "";
  state.mapRules.forEach((m,i)=>{
    h += `<div class="maprow"><span class="mapnum">${i+1}</span>
      <input class="field" value="${escA(m.a)}" placeholder="기존 이름"
             oninput="onMapInput(${i},'a',this.value)" onkeydown="onMapKey(event,${i},'a')" onpaste="onMapPaste(event,${i},'a')">
      <span class="maparrow">→</span>
      <input class="field" value="${escA(m.b)}" placeholder="바꿀 이름"
             oninput="onMapInput(${i},'b',this.value)" onkeydown="onMapKey(event,${i},'b')" onpaste="onMapPaste(event,${i},'b')">
      <button class="mapdel" onclick="removeMapRow(${i})" title="삭제">×</button></div>`;
  });
  $("mapFields").innerHTML = h;
}
function onMapInput(i, key, val){ state.mapRules[i][key] = val; recompute(); scheduleMapScan(); }
// i번째 줄의 'a'(왼쪽)/'b'(오른쪽) 칸으로 커서를 옮긴다
function focusMapCell(i, key){
  const row = $("mapFields").querySelectorAll(".maprow")[i];
  if(!row) return;
  const inp = row.querySelectorAll("input")[key === "b" ? 1 : 0];
  if(inp) inp.focus();
}
function onMapKey(e, i, key){
  if(e.key !== "Enter") return;
  // 한글 등 조합 입력 중의 Enter 는 '조합 확정'용이다. 여기서 가로채면 마지막 글자가
  // 확정되지 않은 채 넘어갈 수 있으므로, 확정용 Enter 는 그대로 흘려보낸다.
  if(e.isComposing || e.keyCode === 229) return;
  e.preventDefault();
  // Ctrl+Enter 는 전역에서 '실행'에 걸려 있다. 입력칸 안에서는 줄 추가로만 쓰고
  // 전역 핸들러까지 올라가지 않도록 여기서 막는다.
  e.stopPropagation();
  if(e.ctrlKey || e.metaKey){          // Ctrl+Enter: 이 줄 바로 아래에 새 줄
    addMapRow(i + 1, key);
    return;
  }
  if(i + 1 >= state.mapRules.length)   // Enter: 아랫줄로. 마지막 줄이면 이어서 칠 수 있게 늘린다
    addMapRow(i + 1, key);
  else
    focusMapCell(i + 1, key);
}
function addMapRow(at, key){
  const idx = (typeof at === "number") ? at : state.mapRules.length;
  state.mapRules.splice(idx, 0, {a:"", b:""});
  renderMapFields(); recompute();
  focusMapCell(idx, key || "a");
}
// ----- 키워드별 지정값으로 변경: 여러 폴더에 한꺼번에 적용 -----
async function pickManyFolders(){
  const res = await askFolder("/api/pick_many", state.mapFolders[0] || state.folder);
  if(res.error){ setStatus(res.error, true); return; }
  const paths = res.paths || [];
  if(!paths.length) return;                 // 취소했거나 고른 게 없음
  state.mapFolders = paths;
  await scanMapFolders();
}
function clearMapFolders(){
  state.mapFolders = []; state.mapScan = [];
  renderMapFolders();
}
let mapScanTimer;
function scheduleMapScan(){
  if(!state.mapFolders.length) return;
  clearTimeout(mapScanTimer);
  mapScanTimer = setTimeout(()=>scanMapFolders(), 300);   // 타이핑이 멈추면 다시 계산
}
let mapScanToken = 0;
async function scanMapFolders(){
  clearTimeout(mapScanTimer);
  const token = ++mapScanToken;
  if(!state.mapFolders.length){ renderMapFolders(); return true; }
  const res = await api("/api/map_scan", {folders:state.mapFolders, rules:state.mapRules});
  if(token !== mapScanToken) return false;           // 그 사이 규칙이나 폴더가 바뀌었으면 낡은 답은 버린다
  state.mapScan = res.folders || [];
  renderMapFolders();
  return true;
}
function mapJobs(){
  return (state.mapScan || []).reduce((all, s)=>all.concat(s.jobs || []), []);
}
function openMapFolder(i){ openPath(state.mapFolders[i]); }
function renderMapFolders(){
  const box = $("mapFolderList"), row = $("mapApplyRow"), clear = $("mapClear");
  if(!box) return;
  if(!state.mapFolders.length){
    box.innerHTML = ""; row.style.display = "none"; clear.style.display = "none"; return;
  }
  clear.style.display = "";
  const scan = state.mapScan || [];
  box.innerHTML = state.mapFolders.map((f,i)=>{
    const s = scan[i] || {}, hit = (s.jobs || []).length, skip = s.skipped || [];
    const skipTip = skip.map(k=>`${k.src} → ${k.dst}: ${k.reason}`).join("\n");
    const info = s.missing
      ? '<span class="mfcount warn">폴더를 찾을 수 없음</span>'
      : `<span class="mfcount ${hit ? "ok" : "hint"}">${hit}개 바뀜`
        + (skip.length ? ` · <span class="warn" title="${escA(skipTip)}">⚠ 건너뜀 ${skip.length}개</span>` : "")
        + `</span>`;
    return `<div class="mfrow"><span class="mfpath" title="${escA(f)}"><bdi>${esc(f)}</bdi></span>${info}`
      + `<button class="gobtn" onclick="openMapFolder(${i})">탐색기로 열기</button></div>`;
  }).join("");
  const jobs = mapJobs();
  row.style.display = "";
  $("mapApplyBtn").disabled = !jobs.length;
  const nSkip = (state.mapScan || []).reduce((a, s)=>a + (s.skipped || []).length, 0);
  $("mapApplyInfo").innerHTML = (jobs.length
    ? `폴더 ${state.mapFolders.length}개에서 <b class="ok">${jobs.length}개</b> 파일 이름이 바뀝니다.`
    : "규칙에 해당하는 파일이 없습니다. 위에 왼쪽·오른쪽 값을 입력하세요.")
    + (nSkip ? ` <span class="warn">이미 있는 이름과 겹치거나 쓸 수 없는 이름 ${nSkip}개는 건너뜁니다 (⚠ 에 마우스를 올리면 이유가 보입니다).</span>` : "");
}
async function askApplyMap(){
  if(!await scanMapFolders()) return;                // 방금 고친 규칙까지 반영한 뒤 확인받는다
  const jobs = mapJobs(), folders = state.mapFolders;
  if(!jobs.length) return;
  const sample = jobs.slice(0,5)
    .map(j=>`${esc(j.src)} <span class="hint">→</span> <b>${esc(j.dst)}</b>`).join("<br>");
  showDialog("여러 폴더에 적용",
    `폴더 <b>${state.mapFolders.length}개</b>에서 <b>${jobs.length}개</b> 파일의 이름을 바꿉니다.<br><br>`
      + sample + (jobs.length > 5 ? `<br><span class="hint">… 외 ${jobs.length-5}개</span>` : "")
      + `<br><br>실행한 뒤 <b>실행 취소</b>로 한 번에 되돌릴 수 있습니다.`,
    `${jobs.length}개 이름 바꾸기`, ()=>applyMapFolders(jobs, folders));
}
async function applyMapFolders(jobs, folders){
  const nFolders = folders.length;
  const res = await work("여러 폴더 이름 변경", "/api/execute", {folders, jobs, mode:"rename"});
  if(res.error){ setStatus(res.error, true); return; }
  state.canUndo = res.canUndo; $("btnUndo").disabled = !res.canUndo;
  await scanMapFolders();
  if(state.folder) await reload();          // 지금 보고 있는 폴더 목록도 갱신
  let msg = `<b class="ok">폴더 ${nFolders}개에서 ${res.done}개 이름 변경 완료</b> · 실행 취소 가능`;
  if(res.errors.length) msg += ` · <span class="warn">실패 ${res.errors.length}건: ${esc(res.errors[0])}</span>`;
  msg += ` <button class="gobtn" onclick="openMapFolder(0)">탐색기로 열기</button>`;
  setStatus(msg, false, true);
  addHistory("여러 폴더 이름 변경",
             `폴더 ${nFolders}개 · ${res.done}개 성공`
             + (res.errors.length ? ` · 실패 ${res.errors.length}건` : ""),
             folders[0]);
}

function removeMapRow(i){
  state.mapRules.splice(i,1);
  if(!state.mapRules.length) state.mapRules.push({a:"", b:""});
  renderMapFields(); recompute(); scheduleMapScan(); scheduleSave();
}
function removeKeyword(i){ state.keywords.splice(i,1); if(!state.keywords.length) state.keywords=[""]; renderKwFields(); recompute(); scheduleSave(); }
function addKeyword(){ state.keywords.push(""); renderKwFields(); recompute();
  const f = $("kwFields").querySelectorAll(".field"); if(f.length) f[f.length-1].focus(); }

let kwDrag = null;
function startKwDrag(e){
  e.preventDefault();
  state.keywords.push("");           // 누르는 순간 1개 추가 (클릭=1개)
  renderKwFields(); recompute();
  kwDrag = {startY:e.clientY, base:state.keywords.length};
  document.addEventListener("mousemove", onKwDragMove);
  document.addEventListener("mouseup", onKwDragUp);
}
function onKwDragMove(e){
  const extra = Math.max(0, Math.floor((e.clientY - kwDrag.startY) / 30));  // 30px마다 1개 더
  const want = kwDrag.base + extra;
  let changed = false;
  while(state.keywords.length < want){ state.keywords.push(""); changed = true; }
  $("kwAddHint").textContent = extra>0 ? `+${extra}개 더 추가` : "";
  if(changed){ renderKwFields(); recompute(); }
}
function onKwDragUp(){
  document.removeEventListener("mousemove", onKwDragMove);
  document.removeEventListener("mouseup", onKwDragUp);
  $("kwAddHint").textContent = "";
  kwDrag = null;
  const f = $("kwFields").querySelectorAll(".field"); if(f.length) f[f.length-1].focus();
}

function fmtDate(d, fmt){
  const p = n => String(n).padStart(2,"0");
  const Y=d.getFullYear(), M=p(d.getMonth()+1), D=p(d.getDate());
  return {"YYYYMMDD":`${Y}${M}${D}`, "YYYY-MM-DD":`${Y}-${M}-${D}`,
          "YYMMDD":`${String(Y).slice(2)}${M}${D}`, "YYYY.MM.DD":`${Y}.${M}.${D}`}[fmt];
}

// 폴더는 확장자가 없으므로 이름 전체가 stem — 파일만 마지막 점 뒤를 확장자로 본다
function splitName(name, isDir){
  if(isDir) return [name, ""];
  const i = name.lastIndexOf(".");
  return i>0 ? [name.slice(0,i), name.slice(i)] : [name, ""];
}

function buildNewName(f, seq){
  const name = f.name, mtime = f.mtime;
  let [stem, ext] = splitName(name, f.isDir);

  if(ruleOn("rebuild")){
    const mode = $("rebuildMode").value;
    if(mode==="number"){
      const base = $("rebuildBase").value;
      const num  = (parseInt($("rebuildStart").value)||0) + seq;
      const ns   = String(num).padStart(Math.max(1,parseInt($("rebuildPad").value)||1),"0");
      stem = base + ns;
    }else if(mode==="common"){
      const base = $("rebuildCommon").value;
      // 이름을 입력했을 때만 교체. 파일이 여러 개면 겹치지 않도록 _1, _2, _3… 을 붙인다.
      if(base) stem = state.includedCount>1 ? base+"_"+(seq+1) : base;
    }else{ // perfile — 입력한 값이 있을 때만 통째 교체 (빈 칸은 기존 이름 유지)
      const t = state.perText[name];
      if(t) stem = t;
    }
  }
  if(ruleOn("mapname")){
    // 기존 이름(확장자 제외)이 왼쪽 값과 정확히 같으면 오른쪽 값으로 통째 교체. 위쪽 줄이 우선.
    const key = stem.trim().toLowerCase();
    for(const m of state.mapRules){
      const a = (m.a||"").trim(), b = (m.b||"").trim();
      if(a && b && a.toLowerCase()===key){ stem = b; break; }
    }
  }
  if(ruleOn("replace") && $("findText").value){
    try{
      if($("useRegex").checked) stem = stem.replace(new RegExp($("findText").value,"g"), $("replaceText").value);
      else stem = stem.split($("findText").value).join($("replaceText").value);
    }catch(e){ /* 정규식 입력 중 오류는 무시 */ }
  }
  if(ruleOn("clean")){
    if($("cleanSpecial").checked) stem = stem.replace(/[!@#$%^&()\[\]{};'`~+=,]/g," ");
    if($("cleanSpaces").checked)  stem = stem.replace(/\s+/g," ").trim();
    if($("cleanUnderscore").checked) stem = stem.replace(/ /g,"_");
  }
  if(ruleOn("case")){
    const m = $("caseMode").value;
    if(m==="lower") stem = stem.toLowerCase();
    else if(m==="upper") stem = stem.toUpperCase();
    else stem = stem.replace(/\w\S*/g, t=>t[0].toUpperCase()+t.slice(1).toLowerCase());
  }
  if(ruleOn("affix")) stem = $("prefix").value + stem + $("suffix").value;
  if(ruleOn("pertext")){
    const t = state.perText[name] || "";
    if(t) stem = $("perTextPos").value==="front" ? t+stem : stem+t;
  }
  if(ruleOn("date")){
    const d = $("dateSource").value==="today" ? new Date() : new Date(mtime*1000);
    const ds = fmtDate(d, $("dateFormat").value);
    stem = $("datePos").value==="front" ? ds+"_"+stem : stem+"_"+ds;
  }
  if(ruleOn("seq")){
    const num = (parseInt($("seqStart").value)||0) + seq;
    const ns = String(num).padStart(Math.max(1,parseInt($("seqPad").value)||1),"0");
    stem = $("seqPos").value==="front" ? ns+"_"+stem : stem+"_"+ns;
  }
  if(ruleOn("case") && $("extLower").checked) ext = ext.toLowerCase();
  return stem + ext;
}

function targetFolder(name, mtime){
  const i = name.lastIndexOf(".");
  const ext = i>0 ? name.slice(i+1).toLowerCase() : "";
  if(state.org==="ext") return ext ? ext.toUpperCase() : "확장자없음";
  if(state.org==="category"){
    for(const [cat,exts] of Object.entries(CATEGORIES)) if(exts.includes(ext)) return cat;
    return "기타";
  }
  if(state.org==="keyword"){
    const low = name.toLowerCase();
    for(const raw of state.keywords){
      const k = raw.trim();
      if(k && low.includes(k.toLowerCase())) return sanitizeFolder(k);
    }
    return null;  // 어떤 키워드에도 안 맞으면 이동 안 함
  }
  const d = new Date(mtime*1000), p = n=>String(n).padStart(2,"0");
  const ym = d.getFullYear()+"-"+p(d.getMonth()+1);
  return state.org==="day" ? ym+"-"+p(d.getDate()) : ym;
}

function computePreview(){
  ruleSet = new Set([...document.querySelectorAll("[data-rule].active")].map(c=>c.dataset.rule));
  try{ computePreviewRows(); }finally{ ruleSet = null; }
}
function computePreviewRows(){
  const organize = state.tab==="organize";
  state.preview = [];
  state.includedCount = state.files.filter(f=>!f.excluded).length;
  let seq = 0;
  for(const f of state.files){
    if(f.excluded){ state.preview.push({disp:"—", st:"제외", target:null}); continue; }
    if(organize){
      const sub = targetFolder(f.name, f.mtime);
      if(sub === null) state.preview.push({disp:"—", st:"해당 없음", target:null});
      else state.preview.push({disp:sub+"/"+f.name, st:"이동", target:sub+"/"+f.name});
    }else{
      const nn = buildNewName(f, seq++);
      const stem = splitName(nn, f.isDir)[0];
      // 끝의 마침표·공백은 윈도우가 몰래 떼어 버려 '성공'이라 나오고 실제로는 안 바뀌고,
      // CON·PRN 같은 예약어는 아예 만들 수 없다. 폴더 목록 탭과 같은 기준으로 막는다.
      if(INVALID.test(nn) || !stem.trim() || dirNameProblem(nn)) state.preview.push({disp:nn, st:"⚠ 사용불가", target:null});
      else if(nn===f.name) state.preview.push({disp:nn, st:"변경 없음", target:null});
      else state.preview.push({disp:nn, st:"변경", target:nn});
    }
  }
  // 충돌 검사: 결과끼리 중복(대소문자 무시) + 폴더에 이미 존재
  const seen = Object.create(null);
  state.preview.forEach((p,idx)=>{
    if(!p.target) return;
    const k = p.target.toLowerCase();
    if(k in seen){ p.st="⚠ 중복"; p.target=null;
                   const o=state.preview[seen[k]]; o.st="⚠ 중복"; o.target=null; }
    else seen[k]=idx;
  });
  if(!organize){
    // 이미 있는 이름과 겹치는지 본다. 이번에 실제로 이름이 바뀌어 '비게 되는' 이름만 써도 된다.
    // 예전에는 목록에 있는 파일이면 모두 비는 것으로 보아, 그대로 두는 파일이나 제외한 파일의
    // 이름으로 바꾸는 줄도 '변경'으로 보이고 실행하면 거부됐다.
    // 한 줄을 막으면 그 파일 이름이 다시 남게 되어 다른 줄이 겹칠 수 있으니 바뀌지 않을 때까지 되풀이한다.
    const existing = new Set(state.allNames.map(n=>n.toLowerCase()));
    for(let again = true; again; ){
      again = false;
      const vacated = new Set();
      state.files.forEach((f,i)=>{ if(state.preview[i].target) vacated.add(f.name.toLowerCase()); });
      state.preview.forEach(p=>{
        if(!p.target) return;
        const k = p.target.toLowerCase();
        if(existing.has(k) && !vacated.has(k)){ p.st="⚠ 이미 존재"; p.target=null; again = true; }
      });
    }
  }
  let nApply=0, nConflict=0;
  state.files.forEach((f,i)=>{
    const p = state.preview[i];
    if(f.excluded) return;
    if(p.st.startsWith("⚠")) nConflict++;
    else if(p.target) nApply++;
  });
  state.nApply = nApply; state.nConflict = nConflict;
}

function rowClass(i){
  const f = state.files[i], p = state.preview[i];
  if(f.excluded) return "excluded";
  if(p.st.startsWith("⚠")) return "conflict";
  if(p.target) return "changed";
  return "";
}

function updateStatusBar(){
  if(state.tab==="make") return;
  syncViewSeg();
  setRunLabel(state.nApply);
  $("btnRun").disabled = state.nApply===0;
  const n = state.files.length, organize = state.tab==="organize";
  let msg = state.nApply ? `${n}개 중 <b class="ok">${state.nApply}개</b>${organize ? "를 옮깁니다" : "의 이름이 바뀝니다"}`
          : organize ? "옮길 파일이 없습니다" : document.querySelector("[data-rule].active") ? "바뀌는 이름이 없습니다" : "왼쪽에서 규칙을 켜면 바뀔 이름이 바로 보입니다";
  if(state.nConflict) msg += ` · <button class="gobtn warn" onclick="setView('conflict')">문제 ${state.nConflict}개는 빼고 실행 (보기)</button>`;
  setStatus(msg, false, true);
}

// '파일별 텍스트' 칸을 보여줄지 여부 (pertext 규칙 또는 이름 새로 입력=파일별 모드)
function rebuildPerfileOn(){
  return ruleOn("rebuild") && $("rebuildMode") && $("rebuildMode").value==="perfile";
}
function onRebuildModeChange(){
  const m = $("rebuildMode").value;
  $("rebuildNumberOpts").style.display  = m==="number"  ? "" : "none";
  $("rebuildCommonOpts").style.display  = m==="common"  ? "" : "none";
  $("rebuildPerfileOpts").style.display = m==="perfile" ? "" : "none";
  recompute();
}

// 자릿수를 바꾸면 번호가 어떻게 나오는지 옆에 바로 보여준다.
// 자릿수 1 이면 0 없이 1, 2, 3… 이 된다.
function _padOf(id){
  const el = $(id);
  // 실제 이름을 만들 때와 똑같은 계산을 써야 예시와 결과가 어긋나지 않는다
  return el ? Math.max(1, parseInt(el.value) || 1) : 1;
}
function updatePadExamples(){
  const rex = $("rebuildPadEx");
  if(rex){
    const base = ($("rebuildBase") && $("rebuildBase").value) || "";
    const start = parseInt($("rebuildStart") && $("rebuildStart").value) || 0;
    const pad = _padOf("rebuildPad");
    rex.textContent = "예) " + [0,1,2].map(i=>base + String(start+i).padStart(pad,"0")).join(", ") + "…";
  }
  const sex = $("seqPadEx");
  if(sex){
    const start = parseInt($("seqStart") && $("seqStart").value) || 0;
    const pad = _padOf("seqPad");
    sex.textContent = "예) " + [0,1,2].map(i=>String(start+i).padStart(pad,"0")).join(", ") + "…";
  }
}

// 전체 재계산 + 표 전체 다시 그리기 (규칙 토글·폴더 로드·포함 전환 등)
function recompute(){
  updatePadExamples();
  if(state.tab==="make"){ renderMake(); return; }   // 폴더 만들기 탭은 별도 미리보기
  if(state.tab==="dirs"){ renderDirs(); return; }    // 폴더 목록 탭도 별도 화면
  if(state.tab==="pdf") return;                      // PDF 탭은 이 표를 쓰지 않는다
  $("rulesOff").disabled = !document.querySelector("[data-rule].active");
  document.body.classList.toggle("textcol", state.tab!=="organize" && (ruleOn("pertext") || rebuildPerfileOn()));
  computePreview();
  render();
  if(state.tab==="organize") renderOrgTree();
}

// ----- 폴더 정리: 폴더 구조 미리보기 -----
function renderOrgTree(){
  const el = $("orgTree"); if(!el) return;
  const info = $("orgTreeInfo");
  if(!state.folder){
    el.innerHTML = '<div class="empty">폴더를 선택하면 생성될 폴더 구조가 표시됩니다.</div>';
    if(info) info.textContent = ""; return;
  }
  const groups = new Map();
  let skipped = 0;
  state.files.forEach(f=>{
    if(f.excluded) return;
    const sub = targetFolder(f.name, f.mtime);
    if(sub === null){ skipped++; return; }
    if(!groups.has(sub)) groups.set(sub, []);
    groups.get(sub).push(f.name);
  });
  if(groups.size === 0){
    el.innerHTML = '<div class="empty">이동할 파일이 없습니다. (조건에 맞는 파일이 없거나 모두 제외됨)</div>';
    if(info) info.textContent = ""; return;
  }
  const dirsLower = new Set((state.dirs||[]).map(d=>d.toLowerCase()));
  const names = [...groups.keys()].sort((a,b)=>a.localeCompare(b,'ko'));
  const rootName = state.folder.replace(/[\\\/]+$/,'').split(/[\\\/]/).pop() || state.folder;
  let moved = 0, LIM = 8;
  let h = `<div class="troot"><span class="ic ic-dir"></span><span class="tname">${esc(rootName)}</span></div><div class="tchildren">`;
  names.forEach(sub=>{
    const files = groups.get(sub); moved += files.length;
    const exists = dirsLower.has(sub.toLowerCase());
    h += `<div class="tfolder"><span class="ic ic-dir"></span><span class="tname">${esc(sub)}</span>`
       + `<span class="tcount">${files.length}개</span>`
       + (exists ? `<span class="tbadge texist">기존</span>` : `<span class="tbadge tnew">신규</span>`)
       + `</div><div class="tfiles">`;
    files.slice(0, LIM).forEach(n=>{
      h += `<div class="tfile"><span class="ic ic-file"></span><span>${esc(n)}</span></div>`;
    });
    if(files.length > LIM) h += `<div class="tmore">+${files.length - LIM}개 더</div>`;
    h += `</div>`;
  });
  h += `</div>`;
  el.innerHTML = h;
  if(info){
    let t = `${groups.size}개 폴더 · ${moved}개 파일 이동`;
    if(skipped) t += ` · ${skipped}개 해당 없음`;
    info.textContent = t;
  }
}

// 입력칸 포커스를 유지하기 위해, 표를 다시 만들지 않고 결과 칸만 갱신
function refreshComputed(){
  computePreview();
  render();
}

// 새 이름에서 달라진 부분만 표시한다 (앞뒤로 같은 글자를 걷어낸 가운데)
function diffParts(oldName, nn){
  let a = 0, z = 0;
  const n = Math.min(oldName.length, nn.length);
  while(a < n && oldName[a] === nn[a]) a++;
  while(z < n - a && oldName[oldName.length-1-z] === nn[nn.length-1-z]) z++;
  return [nn.slice(0, a), nn.slice(a, nn.length - z), nn.slice(nn.length - z)];
}
function rowParts(i){
  const f = state.files[i], p = state.preview[i];
  return {cls:"frow " + rowClass(i),
          old:(f.isDir ? '<span class="ic ic-dir" title="폴더"></span>' : "") + esc(f.name),
          nw:p.target && state.tab !== "organize" ? diffParts(f.name, p.disp) : [p.disp, "", ""],
          st:p.st, text:state.perText[f.name] || ""};
}

// 줄 수가 그대로면 이미 만든 줄에서 달라진 칸만 고친다. 예전에는 한 글자 칠 때마다
// 표 전체를 새로 만들어, 파일 3,000개면 0.4초씩 멈췄다.
let rowEls = [];
function render(){
  const box = $("rows");
  if(!state.files.length){
    rowEls = [];
    const none = state.folder && !state.loadedInclude ? "폴더를 읽는 중…" : "조건에 맞는 파일이 없습니다";
    box.innerHTML = `<div class="empty">${none}</div>`;
    $("btnRun").disabled = true; setRunLabel(0); syncViewSeg();
    setStatus(state.folder ? none : "폴더를 먼저 골라 주세요"); return;
  }
  if(rowEls.length === state.files.length && box.contains(rowEls[0].el)){
    rowEls.forEach((r, i)=>{
      const q = rowParts(i);
      if(r.el.className !== q.cls) r.el.className = q.cls;
      if(r.old !== q.old) r.cOld.innerHTML = r.old = q.old;
      for(let k = 0; k < 3; k++) if(r.nw[k] !== q.nw[k]) r.cNew[k].textContent = q.nw[k];
      r.nw = q.nw;
      if(r.st !== q.st) r.cSt.textContent = r.st = q.st;
      if(r.text !== q.text){ r.text = q.text; if(r.inp.value !== q.text) r.inp.value = q.text; }
    });
    updateStatusBar(); return;
  }
  const parts = state.files.map((f,i)=>rowParts(i));
  box.innerHTML = parts.map((q,i)=>`<div class="${q.cls}" data-index="${i}" onmousedown="startRowToggle(event,${i})">
      <span class="firstcell"><span class="grip" title="끌어서 순서 바꾸기" onmousedown="startReorder(event,${i})">⠿</span><span class="dot"></span></span>
      <span class="old">${q.old}</span>
      <span class="col-text"><span class="cell"><input class="tcell" value="${escA(q.text)}" placeholder="텍스트" oninput="onPerTextInput(${i},this.value)" onpaste="onPerTextPaste(event,${i})" onclick="event.stopPropagation()"><span class="fillh" onmousedown="startFill(event,${i})" title="끌어서 같은 값 채우기"></span></span></span>
      <span class="new"><span>${esc(q.nw[0])}</span><em>${esc(q.nw[1])}</em><span>${esc(q.nw[2])}</span></span>
      <span class="st">${q.st}</span></div>`).join("");
  rowEls = parts.map((q,i)=>{
    const el = box.children[i], c = el.children;
    return {el, cOld:c[1], inp:c[2].querySelector("input"), cNew:c[3].children, cSt:c[4], old:q.old, nw:q.nw, st:q.st, text:q.text};
  });
  updateStatusBar();
}

function esc(s){ return s.replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;"); }
function escA(s){ return esc(s).replace(/"/g,"&quot;"); }

// ----- 전체 선택 / 전체 해제 -----
function selectAll(){ if(!state.files.length) return; state.files.forEach(f=>f.excluded=false); recompute(); }
function deselectAll(){ if(!state.files.length) return; state.files.forEach(f=>f.excluded=true); recompute(); }

// ----- 행 드래그로 연속 선택/해제 (포함 ↔ 제외) -----
let rowDrag = null;
function startRowToggle(e, i){
  if(e.button !== 0) return;
  // 손잡이·입력칸·채우기 핸들 위에서는 동작하지 않음 (각자 기능 수행)
  if(e.target.closest('.grip,.tcell,.fillh,input,select,button,a')) return;
  e.preventDefault();
  const val = !state.files[i].excluded;   // 시작 행의 반대 상태를 끌고 다니며 칠함
  rowDrag = {val, last:i};
  state.files[i].excluded = val;
  recompute();
  document.addEventListener("mousemove", onRowToggleMove);
  document.addEventListener("mouseup", onRowToggleUp);
}
function onRowToggleMove(e){
  if(!rowDrag) return;
  const t = document.elementFromPoint(e.clientX, e.clientY);
  const row = t && t.closest && t.closest('.frow');
  if(!row) return;
  const idx = parseInt(row.dataset.index);
  if(isNaN(idx)) return;
  // 빠르게 끌면 마우스 신호가 줄을 건너뛴다. 지나온 줄을 모두 칠한다 (걸러서 안 보이는 줄은 빼고)
  const lo = Math.min(rowDrag.last, idx), hi = Math.max(rowDrag.last, idx);
  rowDrag.last = idx;
  let changed = false;
  const view = $("rows").dataset.view;
  for(let k = lo; k <= hi; k++){
    if(state.files[k].excluded === rowDrag.val) continue;
    if(view !== "all" && k !== idx && rowEls[k].el.offsetParent === null) continue;
    state.files[k].excluded = rowDrag.val; changed = true;
  }
  if(changed) recompute();
}
function onRowToggleUp(){
  document.removeEventListener("mousemove", onRowToggleMove);
  document.removeEventListener("mouseup", onRowToggleUp);
  rowDrag = null;
}

// ----- 손잡이 드래그로 순서 변경 (순번 매기기에 반영) -----
let reorder = null;
function startReorder(e, i){
  if(e.button !== 0) return;
  e.preventDefault(); e.stopPropagation();
  reorder = {from:i};
  document.body.style.userSelect = "none";
  document.addEventListener("mousemove", onReorderMove);
  document.addEventListener("mouseup", onReorderUp);
}
function onReorderMove(e){
  if(!reorder) return;
  const t = document.elementFromPoint(e.clientX, e.clientY);
  const row = t && t.closest && t.closest('.frow');
  if(!row) return;
  const to = parseInt(row.dataset.index);
  if(isNaN(to) || to === reorder.from) return;
  const arr = state.files;
  const [m] = arr.splice(reorder.from, 1);
  arr.splice(to, 0, m);
  reorder.from = to;
  state.sortMode = "manual"; $("sortMode").value = "manual";
  recompute();   // 순번 재계산 + 표 다시 그리기
  const moved = document.querySelector(`#rows .frow[data-index="${to}"]`);
  if(moved) moved.classList.add("dragging");
}
function onReorderUp(){
  document.removeEventListener("mousemove", onReorderMove);
  document.removeEventListener("mouseup", onReorderUp);
  document.body.style.userSelect = "";
  reorder = null;
  recompute();
}

// ----- 파일별 텍스트: 입력 / 붙여넣기 / 드래그 채우기 -----
function onPerTextInput(i, value){
  state.perText[state.files[i].name] = value;
  refreshComputed();  // 표를 다시 만들지 않아 입력 포커스 유지
}
function onPerTextPaste(e, i){
  const text = (e.clipboardData || window.clipboardData).getData("text");
  if(text && /\r?\n/.test(text)){   // 엑셀 등에서 여러 줄을 붙이면 연속된 행에 한 줄씩 채움
    e.preventDefault();
    // 엑셀은 끝에 줄바꿈을 하나 더 붙인다. 그대로 두면 바로 다음 파일의 글자가 지워진다.
    const lines = text.replace(/\r?\n$/, "").split(/\r?\n/);
    for(let k=0; k<lines.length && i+k<state.files.length; k++)
      state.perText[state.files[i+k].name] = lines[k];
    recompute(); scheduleSave();
  }
}
let fillState = null;
function startFill(e, i){
  e.preventDefault(); e.stopPropagation();
  fillState = {src:i, value:state.perText[state.files[i].name]||"", lo:i, hi:i};
  document.body.style.userSelect = "none";
  document.addEventListener("mousemove", onFillMove);
  document.addEventListener("mouseup", onFillUp);
}
function onFillMove(e){
  const el = document.elementFromPoint(e.clientX, e.clientY);
  const row = el && el.closest(".frow");
  if(row){
    const idx = parseInt(row.dataset.index);
    if(!isNaN(idx)){ fillState.lo = Math.min(fillState.src, idx); fillState.hi = Math.max(fillState.src, idx); }
  }
  document.querySelectorAll("#rows .frow").forEach(r=>{
    const i = parseInt(r.dataset.index);
    r.classList.toggle("fill-target", i>=fillState.lo && i<=fillState.hi && i!==fillState.src);
  });
}
function onFillUp(){
  document.removeEventListener("mousemove", onFillMove);
  document.removeEventListener("mouseup", onFillUp);
  document.body.style.userSelect = "";
  if(fillState){
    for(let i=fillState.lo; i<=fillState.hi; i++)
      state.perText[state.files[i].name] = fillState.value;
    fillState = null;
    recompute(); scheduleSave();
  }
}
function setStatus(msg, isErr, isHtml){
  const el = $("statusBar");
  if(isHtml) el.innerHTML = msg; else el.textContent = msg;
  el.style.color = isErr ? "var(--sale)" : "";
}

// ----- 진행 게이지 -----
let workSeq = 0, gaugeTimer;
function gaugeStart(){
  const g = $("gauge"), bar = $("gaugeBar");
  clearTimeout(gaugeTimer);
  bar.style.transition = "none"; bar.style.width = "0";      // 앞 작업의 100% 에서 줄어드는 모습이 보이지 않게
  g.className = "gauge show wait"; g.removeAttribute("aria-valuenow");
  void bar.offsetWidth; bar.style.transition = "";
}
function gaugeSet(ratio){
  const g = $("gauge"), pct = Math.floor(ratio * 100);
  g.classList.toggle("wait", !pct);        // 아직 얼마나 됐는지 모르면 좌우로 흐르기만 한다
  $("gaugeBar").style.width = ratio * 100 + "%";
  if(pct) g.setAttribute("aria-valuenow", pct);
}
function gaugeEnd(ok){
  if(ok) gaugeSet(1);
  clearTimeout(gaugeTimer);
  gaugeTimer = setTimeout(()=>$("gauge").classList.remove("show"), ok ? 600 : 0);     // 다 찬 모습을 잠깐 보여 준 뒤 사라진다
}

// 파일을 바꾸거나 변환하는 일을 시키고, 끝날 때까지 얼마나 됐는지 게이지와 글로 보여 준다.
async function work(name, path, body, slowHint){
  const mine = ++workSeq, job = _TAB_ID + "-" + mine, t0 = Date.now();
  let ratio = 0, text = "", over = false;
  const show = ()=>{
    const s = Math.round((Date.now() - t0) / 1000), pct = Math.floor(ratio * 100);
    const msg = `${name} 처리 중… ` + [pct ? pct + "%" : "", text, s + "초"].filter(Boolean).join(" · ")
      + (s < 60 ? "" : " · " + (slowHint || "너무 오래 걸리면 오른쪽 위 '앱 새로고침'으로 멈출 수 있습니다"));
    if($("statusBar").textContent !== msg) setStatus(msg);
    gaugeSet(ratio);
  };
  gaugeStart(); show();
  (async ()=>{
    for(;;){
      await new Promise(r=>setTimeout(r, 200));
      if(over || mine !== workSeq) return;            // 그 사이 다른 작업을 시켰으면 게이지는 그 작업 것이다
      try{
        const p = await (await fetch("/api/progress?job=" + job, {signal:AbortSignal.timeout(2000)})).json();
        if(p.ratio >= ratio){ ratio = p.ratio; text = p.text; }
      }catch(e){}
      if(over || mine !== workSeq) return;
      show();
    }
  })();
  const res = await api(path, {...body, job});
  over = true;
  if(mine === workSeq) gaugeEnd(!res.error);
  return res;
}

// 확인 창 (제목·본문·버튼 문구를 상황에 맞게 바꿔 쓴다)
function showDialog(title, bodyHtml, okLabel, onOk, cancelLabel, onCancel){
  $("dlgTitle").textContent = title;
  $("dlgBody").innerHTML = bodyHtml;
  $("dlgOk").textContent = okLabel || "실행";
  $("dlgCancel").textContent = cancelLabel || "취소";
  $("dlgOk").onclick = ()=>{ closeDialog(); if(onOk) onOk(); };
  $("dlgCancel").onclick = ()=>{ closeDialog(); if(onCancel) onCancel(); };
  $("scrim").classList.add("show");
  setTimeout(()=>$("dlgOk").focus(), 0);       // Enter 로 바로 실행할 수 있게
}

// 하던 일을 막지 않는 알림
let toastTimer;
function toast(msg, actLabel, onAct, ms){
  $("toastMsg").textContent = msg;
  const a = $("toastAct");
  a.style.display = actLabel ? "" : "none";
  a.textContent = actLabel || ""; a.onclick = ()=>{ hideToast(); if(onAct) onAct(); };
  $("toast").classList.add("show");
  clearTimeout(toastTimer); toastTimer = setTimeout(hideToast, ms || 9000);
}
function hideToast(){ $("toast").classList.remove("show"); }

function askExecute(){
  if(state.tab==="make") return askMake();
  if(state.tab==="dirs") return askRenameDirs();
  const organize = state.tab==="organize";
  const jobs = [];
  state.files.forEach((f,i)=>{
    const p = state.preview[i];
    if(p.target && !f.excluded) jobs.push({src:f.name, dst:p.target});
  });
  if(!jobs.length) return;
  const nDir = state.files.filter((f,i)=>f.isDir && state.preview[i].target && !f.excluded).length;
  const nFile = jobs.length - nDir;
  const what = [nFile ? `파일 ${nFile}개` : "", nDir ? `폴더 ${nDir}개` : ""].filter(Boolean).join(" · ");
  showDialog(organize ? "폴더 정리 실행" : "이름 변경 실행",
             `${what}에 적용합니다. 실행 후에도 <b>실행 취소</b>로 한 번에 되돌릴 수 있습니다.`,
             organize ? "정리 실행" : "변경 실행",
             ()=>doExecute(jobs, organize));
}
function closeDialog(){ $("scrim").classList.remove("show"); }

async function doExecute(jobs, organize){
  const res = await work(organize ? "폴더 정리" : "이름 변경", "/api/execute",{folder:state.folder, jobs,
                                        mode:organize?"organize":"rename"});
  if(res.error){ setStatus(res.error, true); return; }
  state.canUndo = res.canUndo; $("btnUndo").disabled = !res.canUndo;
  await reload();
  let msg = `<b class="ok">${res.done}개 ${organize?"이동":"이름 변경"} 완료</b> · 실행 취소 가능`;
  if(res.errors.length) msg += ` · <span class="warn">실패 ${res.errors.length}건: ${esc(res.errors[0])}</span>`;
  msg += ` <button class="gobtn" onclick="openFolder()">탐색기로 열기</button>`;
  setStatus(msg, false, true);
  addHistory(organize ? "폴더 정리" : "이름 변경",
             `${res.done}개 성공` + (res.errors.length ? ` · 실패 ${res.errors.length}건` : ""));
}

async function doUndo(){
  const res = await work("실행 취소", "/api/undo");
  if(res.error){ setStatus(res.error, true); return; }
  $("btnUndo").disabled = !res.canUndo;
  await reload();
  const parts = [];
  if(res.restored) parts.push(`${res.restored}개를 원래 자리로 되돌림`);
  if(res.removedDirs) parts.push(`새로 만든 폴더 ${res.removedDirs}개 삭제`);
  const bad = (res.errors || []).length;
  let msg = `<b>${parts.join(" · ") || (bad ? "" : "되돌릴 내용이 없습니다")}</b>`;
  if(bad) msg += (parts.length ? " · " : "") + `<span class="warn">${bad}개는 되돌리지 못했습니다: ${esc(res.errors[0])}</span>`
    + (res.retry ? " · 까닭을 해결하고 <b>실행 취소</b>를 한 번 더 누르면 마저 되돌립니다" : "");
  setStatus(msg, false, true);
  if(state.mapFolders.length) scanMapFolders();
  if(parts.length) addHistory("실행 취소", parts.join(" · "));
}

// 결과를 바로 확인할 수 있게 탐색기(Finder)에서 폴더 열기
async function openPath(folder){
  if(!folder) return;
  const res = await api("/api/open", {folder});
  if(res.error) setStatus(res.error, true);   // 폴더가 지워졌거나 옮겨진 경우
}
async function openFolder(){ return openPath(state.folder); }

// 이력에 남은 '그때 작업한 폴더' 열기 (경로를 HTML 에 심지 않고 번호로 찾는다)
function openHist(i){
  const h = lsGet(HIST_KEY) || [];
  if(h[i]) openPath(h[i].folder);
}

// 최근에 연 폴더(없으면 이력의 폴더)를 중복 없이 최신순으로
function rememberFolder(f){
  const list = (lsGet(RECENT_KEY) || []).filter(x=>x.toLowerCase() !== f.toLowerCase());
  list.unshift(f); lsSet(RECENT_KEY, list.slice(0, 12));
}
function recentFolders(n){
  const all = (lsGet(RECENT_KEY) || []).concat((lsGet(HIST_KEY) || []).map(r=>r.folder));
  const seen = new Set(), out = [];
  for(const r of all){
    const f = (r || "").trim(), k = f.toLowerCase();
    if(!f || seen.has(k)) continue;
    seen.add(k); out.push(f);
    if(out.length >= (n || 8)) break;
  }
  return out;
}
function recentRows(list){
  return list.map(f=>{
    const name = f.replace(/[\\/]+$/, "").split(/[\\/]/).pop() || f;
    return `<div class="recent-row"><button class="recent-item" data-go="${escA(f)}" title="이 폴더에서 작업하기">${esc(name)}<span>${esc(f)}</span></button>`
      + `<button class="gobtn" data-open="${escA(f)}">탐색기로 열기</button></div>`;
  }).join("");
}
function closeMenus(){ document.querySelectorAll(".recent-menu.show").forEach(m=>m.classList.remove("show")); }
function toggleMenu(e, id){
  e.stopPropagation();                 // 아래 document 리스너가 곧바로 닫지 않도록
  const m = $(id), was = m.classList.contains("show");
  closeMenus();
  if(!was) m.classList.add("show");
}
function toggleRecent(e){
  const list = recentFolders(10);
  $("recentMenu").innerHTML = list.length ? recentRows(list) : '<div class="recent-empty">아직 연 폴더가 없습니다.</div>';
  toggleMenu(e, "recentMenu");
}
document.addEventListener("click", e=>{
  const go = e.target.closest("[data-go]"), op = e.target.closest("[data-open]");
  if(op){ openPath(op.dataset.open); return; }
  const menuOpen = document.querySelector(".recent-menu.show");
  closeMenus();                        // 바깥을 클릭하면 닫는다
  if(go){ goFolder(go.dataset.go); return; }
  // 폴더를 고르기 전에는 오른쪽 화면 아무 데나 눌러도 폴더 선택창을 연다 (메뉴를 닫으려던 클릭은 빼고)
  if(!state.folder && !menuOpen && e.target.closest(".stage") && !e.target.closest("button,.recent-row")) pickFolder();
}, true);

// ================= 폴더 만들기 =================
function pickMk(chip){
  document.querySelectorAll("#mkChips .chip").forEach(c=>c.classList.remove("active"));
  chip.classList.add("active");
  state.mkMode = chip.dataset.mk;
  document.querySelectorAll("#tab-make .mkpanel").forEach(p=>p.classList.remove("show"));
  const p = $("mk-"+state.mkMode); if(p) p.classList.add("show");
  savePrefs(); scheduleSave();
  syncFilterRow(); renderExtChips();
  renderMake();
}

// 한 줄에 하나씩 입력된 값을 배열로
function mkLines(id){
  const el = $(id); if(!el) return [];
  return el.value.split(/[\r\n]+/).map(t=>t.trim()).filter(Boolean);
}
// 폴더 이름으로 쓸 수 없는 글자를 정리 ('/'는 하위 폴더 구분자로 살려 둔다)
function sanitizePath(v){
  return String(v||"").replace(/\\/g,"/").split("/")
    .map(seg=>seg.trim().replace(/[:*?"<>|]/g,"_").replace(/[. ]+$/,"").trim())
    .filter(Boolean).join("/");
}
function mkSample(){
  $("mkList").value = "01_기획\n02_디자인\n03_개발\n04_검수\n05_완료";
  renderMake(); scheduleSave();
}
function mkDedup(){
  const seen = new Set(), out = [];
  mkLines("mkList").forEach(n=>{ const k=n.toLowerCase(); if(!seen.has(k)){ seen.add(k); out.push(n); } });
  $("mkList").value = out.join("\n");
  renderMake(); scheduleSave();
}
async function mkFromClipboard(){
  try{
    const t = await navigator.clipboard.readText();
    if(!t){ setStatus("복사한 내용이 없습니다.", true); return; }
    const cur = $("mkList").value.trim();
    $("mkList").value = (cur ? cur+"\n" : "") + t.replace(/\t/g,"\n").trim();
    renderMake(); scheduleSave();
  }catch(e){
    setStatus("브라우저가 붙여넣기를 막았습니다. 입력칸을 클릭한 뒤 Ctrl+V 를 눌러 주세요.", true);
  }
}

function mkFmtDate(d, fmt){
  const p = n=>String(n).padStart(2,"0");
  const Y=d.getFullYear(), M=p(d.getMonth()+1), D=p(d.getDate());
  return ({"YYYY-MM":`${Y}-${M}`, "YYYY년 MM월":`${Y}년 ${M}월`, "YYYY-MM-DD":`${Y}-${M}-${D}`,
           "YYYYMMDD":`${Y}${M}${D}`, "MM월":`${M}월`})[fmt] || `${Y}-${M}-${D}`;
}

const MK_LIMIT = 500;   // 실수로 수천 개가 만들어지는 것을 막는 안전장치

// 화면 입력값 → 만들 폴더 목록(plan) 계산. 실제 만들기 전 미리보기에도 그대로 쓴다.
function makePlan(){
  const parent = sanitizePath(gv("mkParent",""));
  const subs = String(gv("mkSubs","")).split(/[,\n]/).map(sanitizePath).filter(Boolean);
  const mode = state.mkMode;
  let tops = [], warn = "";
  const groups = new Map();   // 파일 이름으로 만들기: 폴더명 → 그 폴더로 갈 파일들

  if(mode==="list"){
    tops = mkLines("mkList").map(sanitizePath);
  }else if(mode==="number"){
    const base = gv("mkNumBase",""), tail = gv("mkNumTail","");
    const start = parseInt(gv("mkNumStart","1"))||0;
    const pad = Math.min(6, Math.max(1, parseInt(gv("mkNumPad","2"))||1));
    let cnt = Math.max(0, parseInt(gv("mkNumCount","0"))||0);
    if(cnt > MK_LIMIT){ cnt = MK_LIMIT; warn = `한 번에 ${MK_LIMIT}개까지만 만듭니다.`; }
    for(let i=0;i<cnt;i++) tops.push(sanitizePath(base + String(start+i).padStart(pad,"0") + tail));
  }else if(mode==="date"){
    const from = gv("mkDateFrom",""), to = gv("mkDateTo","");
    if(from && to){
      const unit = gv("mkDateUnit","month"), fmt = gv("mkDateFmt","YYYY-MM"), pre = gv("mkDatePre","");
      let d = new Date(from+"T00:00:00"), end = new Date(to+"T00:00:00");
      if(!isNaN(d) && !isNaN(end) && d<=end){
        const seen = new Set(), first = new Date(d);
        // 이름에 날짜가 안 들어가면 종료일이 속한 달까지 만든다 (1월 15일 ~ 3월 10일 → 1·2·3월)
        if(unit==="month" && !/DD/.test(fmt)) end = new Date(end.getFullYear(), end.getMonth()+1, 0);
        for(let i=1; d<=end && tops.length<MK_LIMIT; i++){
          const nm = sanitizePath(pre + mkFmtDate(d, fmt));
          if(nm && !seen.has(nm)){ seen.add(nm); tops.push(nm); }
          if(unit==="day") d.setDate(d.getDate()+1);
          else if(unit==="week") d.setDate(d.getDate()+7);
          else{      // 1월 31일의 다음 달은 2월 28일. 그냥 한 달을 더하면 3월로 넘어가 2월이 빠진다
            const Y = first.getFullYear(), M = first.getMonth() + i;
            d = new Date(Y, M, Math.min(first.getDate(), new Date(Y, M+1, 0).getDate()));
          }
        }
        if(d<=end) warn = `한 번에 ${MK_LIMIT}개까지만 만듭니다. 기간을 나눠서 실행해 주세요.`;
      }else if(d>end) warn = "종료일이 시작일보다 빠릅니다.";
    }
  }else if(mode==="combo"){
    const A = mkLines("mkComboA"), B = mkLines("mkComboB");
    const nested = gv("mkComboMode","nested")==="nested";
    const sep = gv("mkComboSep","_");
    A.forEach(a=>{
      if(!B.length){ tops.push(sanitizePath(a)); return; }
      B.forEach(b=>{
        tops.push(sanitizePath(nested ? a+"/"+b : a+sep+b));
      });
    });
    if(tops.length > MK_LIMIT){ tops = tops.slice(0, MK_LIMIT); warn = `한 번에 ${MK_LIMIT}개까지만 만듭니다.`; }
  }else if(mode==="fromfiles"){
    const how = gv("mkFfMode","whole"), delim = gv("mkFfDelim","_");
    const n = Math.max(1, parseInt(gv("mkFfN","4"))||1);
    state.files.forEach(f=>{
      if(f.isDir) return;
      const stem = splitName(f.name, false)[0];
      let key = stem;
      if(how==="delim"){ const i = delim ? stem.indexOf(delim) : -1; key = i>0 ? stem.slice(0,i) : stem; }
      else if(how==="firstN") key = stem.slice(0, n);
      key = sanitizePath(key);
      if(!key) return;
      const k = key.toLowerCase();     // 윈도우에서 'ABC' 와 'abc' 는 같은 폴더다
      if(!groups.has(k)){ groups.set(k, []); tops.push(key); }
      groups.get(k).push(f.name);
    });
    if(tops.length > MK_LIMIT){ tops = tops.slice(0, MK_LIMIT); warn = `한 번에 ${MK_LIMIT}개까지만 만듭니다.`; }
  }

  // 같은 이름 중복 제거(대소문자 무시)
  const seen = new Set(), items = [];
  tops.forEach(nm=>{ if(!nm) return; const k=nm.toLowerCase(); if(!seen.has(k)){ seen.add(k); items.push(nm); } });

  const dirsLower = new Set((state.dirs||[]).map(d=>d.toLowerCase()));
  const dirs = [], tree = [], moves = [];
  if(parent) dirs.push(parent);
  const moveOn = mode==="fromfiles" && $("mkFfMove") && $("mkFfMove").checked;
  items.forEach(nm=>{
    const full = parent ? parent+"/"+nm : nm;
    dirs.push(full);
    subs.forEach(sb=>dirs.push(full+"/"+sb));
    const files = groups.get(nm.toLowerCase()) || [];
    if(moveOn) files.forEach(fn=>moves.push({src:fn, dst:full+"/"+fn}));
    tree.push({name:nm, full, subs, files,
               exists: !parent && nm.indexOf("/")<0 && dirsLower.has(nm.toLowerCase())});
  });
  return {dirs, tree, moves, parent, subs, warn, moveOn};
}

// 만들어질 폴더 구조를 트리로 보여준다 (실행 전 확인용)
function renderMake(){
  const plan = makePlan();
  state.mkPlan = plan;
  const el = $("mkTree"), info = $("mkInfo");
  const runBtn = $("btnRun");
  $("welcome").classList.toggle("slim", plan.tree.length > 0);
  if(!plan.tree.length && !plan.dirs.length){
    el.innerHTML = '<div class="empty">'
      + (state.mkMode==="fromfiles"
          ? "위쪽 <b>폴더 선택</b>으로 폴더를 지정하면, 그 안의 파일 이름으로 만들 폴더가 표시됩니다."
          : "왼쪽에 폴더 이름을 적으면 만들어질 구조가 여기에 보입니다.") + '</div>';
    info.textContent = "";
    if(runBtn) runBtn.disabled = true;
    setRunLabel(0);
    setStatus(state.folder ? "왼쪽에 만들 폴더 이름을 적어 주세요" : "폴더를 먼저 골라 주세요");
    return;
  }
  const rootName = state.folder
    ? (state.folder.replace(/[\\\/]+$/,"").split(/[\\\/]/).pop() || state.folder)
    : "선택한 폴더";
  const LIM = 6;
  let h = `<div class="troot"><span class="ic ic-dir"></span><span class="tname">${esc(rootName)}</span></div><div class="tchildren">`;
  if(plan.parent) h += `<div class="tfolder"><span class="ic ic-dir"></span><span class="tname">${esc(plan.parent)}</span><span class="tbadge tnew">상위</span></div>`;
  const shown = plan.tree.slice(0, 60);
  shown.forEach(t=>{
    h += `<div class="tfolder" data-full="${escA(t.full)}" style="${plan.parent?'margin-left:18px':''}">`
       + `<span class="ic ic-dir"></span><span class="tname">${esc(t.name)}</span>`
       + (t.files.length ? `<span class="tcount">${t.files.length}개</span>` : ``)
       + (t.exists ? `<span class="tbadge texist">이미 있음</span>` : `<span class="tbadge tnew">신규</span>`)
       + `</div>`;
    if(t.subs.length || t.files.length){
      h += `<div class="tfiles" style="${plan.parent?'margin-left:42px':''}">`;
      t.subs.forEach(sb=>{ h += `<div class="tsub"><span class="ic ic-dir"></span><span>${esc(sb)}</span></div>`; });
      if(plan.moveOn) t.files.slice(0,LIM).forEach(fn=>{
        h += `<div class="tfile"><span class="ic ic-file"></span><span>${esc(fn)}</span></div>`; });
      if(plan.moveOn && t.files.length>LIM) h += `<div class="tmore">+${t.files.length-LIM}개 더</div>`;
      h += `</div>`;
    }
  });
  if(plan.tree.length > shown.length) h += `<div class="tmore">+${plan.tree.length - shown.length}개 폴더 더</div>`;
  h += `</div>`;
  el.innerHTML = h;

  const newCount = plan.tree.filter(t=>!t.exists).length;
  const exist = plan.tree.length - newCount;
  let t = `총 ${plan.dirs.length}개 폴더 생성`;
  if(exist) t += ` · 이미 있는 ${exist}개는 건너뜀`;
  if(plan.moves.length) t += ` · 파일 ${plan.moves.length}개 이동`;
  info.textContent = t;

  setRunLabel(plan.dirs.length);
  checkExisting(plan);   // 서버에 물어 '이미 있음' 배지를 정확히 표시
  if(runBtn) runBtn.disabled = !state.folder || plan.dirs.length===0;
  let msg = state.folder ? `폴더 <b class="ok">${plan.dirs.length}개</b>를 만듭니다`
                         : `<span class="warn">어디에 만들지 폴더를 먼저 골라 주세요</span>`;
  if(plan.moves.length) msg += ` · 파일 <b>${plan.moves.length}</b>개 이동`;
  if(plan.warn) msg += ` · <span class="warn">${esc(plan.warn)}</span>`;
  setStatus(msg, false, true);
}

// 만들 폴더 중 이미 존재하는 것을 서버에 확인해 배지·요약만 살짝 고쳐 그린다
let mkCheckTimer;
function checkExisting(plan){
  clearTimeout(mkCheckTimer);
  if(!state.folder || !plan.tree.length) return;
  const names = plan.tree.map(t=>t.full);
  mkCheckTimer = setTimeout(async ()=>{
    const res = await api("/api/checkdirs", {folder:state.folder, names});
    if(res.error || !res.exists) return;
    if(state.mkPlan !== plan) return;                  // 그 사이 입력이 바뀌었으면 무시
    const have = new Set(res.exists);
    plan.tree.forEach(t=>{ t.exists = have.has(t.full); });
    document.querySelectorAll("#mkTree .tfolder[data-full]").forEach(el=>{
      const on = have.has(el.dataset.full);
      const b = el.querySelector(".tbadge");
      if(!b || b.textContent==="상위") return;
      b.textContent = on ? "이미 있음" : "신규";
      b.className = "tbadge " + (on ? "texist" : "tnew");
    });
    const exist = plan.tree.filter(t=>t.exists).length;
    let t = `총 ${plan.dirs.length}개 폴더 생성`;
    if(exist) t += ` · 이미 있는 ${exist}개는 건너뜀`;
    if(plan.moves.length) t += ` · 파일 ${plan.moves.length}개 이동`;
    $("mkInfo").textContent = t;
  }, 250);
}

function askMake(){
  const plan = state.mkPlan || makePlan();
  if(!state.folder || !plan.dirs.length) return;
  let body = `<b>${plan.dirs.length}개</b> 폴더를 만듭니다. 이미 있는 폴더는 그대로 둡니다.`;
  if(plan.moves.length) body += `<br>파일 <b>${plan.moves.length}개</b>도 새 폴더로 옮깁니다. (원본 파일은 삭제되지 않고 이동만 합니다)`;
  body += `<br>실행 후에도 <b>실행 취소</b>로 한 번에 되돌릴 수 있습니다.`;
  showDialog("폴더 만들기", body, "만들기", ()=>doMake(plan));
}

async function doMake(plan){
  const res = await work("폴더 만들기", "/api/mkdirs", {folder:state.folder, names:plan.dirs, moves:plan.moves});
  if(res.error){ setStatus(res.error, true); return; }
  $("btnUndo").disabled = !res.canUndo;
  await reload();                      // 목록 갱신 → recompute → renderMake
  let msg = `<b class="ok">폴더 ${res.made}개 생성 완료</b>`;
  if(res.moved) msg += ` · 파일 ${res.moved}개 이동`;
  if(res.skipped) msg += ` · 이미 있어 건너뜀 ${res.skipped}개`;
  msg += ` · 실행 취소 가능`;
  if(res.errors.length) msg += `<br><span class="warn">실패 ${res.errors.length}건: ${esc(res.errors.slice(0,3).join(" / "))}</span>`;
  msg += ` <button class="gobtn" onclick="openFolder()">탐색기로 열기</button>`;
  setStatus(msg, false, true);
  addHistory("폴더 만들기",
    `${res.made}개 생성` + (res.moved?` · ${res.moved}개 이동`:"") + (res.skipped?` · ${res.skipped}개 건너뜀`:"")
    + (res.errors.length?` · 실패 ${res.errors.length}건`:""));
}

// ================= 임시저장 · 최근 사용 기억 · 이력 =================
const PREF_KEY = "fileforge.prefs.v2";     // 마지막 폴더·탭 등 (묻지 않고 복원)
const DRAFT_KEY = "fileforge.draft.v2";    // 입력한 규칙·목록 (복원 여부를 물어봄)
const RECENT_KEY = "fileforge.recent.v1";  // 최근에 연 폴더
const HIST_KEY = "fileforge.history.v2";   // 처리 이력

function lsGet(k){ try{ return JSON.parse(localStorage.getItem(k)||"null"); }catch(e){ return null; } }
function lsSet(k,v){ try{ localStorage.setItem(k, JSON.stringify(v)); }catch(e){} }

function savePrefs(){
  lsSet(PREF_KEY, {folder:state.folder, ext:$("extFilter").value, tab:state.tab,
                   target:state.renameTarget, org:state.org, mkMode:state.mkMode,
                   sort:state.sortMode === "manual" ? "asc" : state.sortMode});
}
function collectFields(){
  const o = {};
  document.querySelectorAll("#tab-rename input, #tab-rename select, #tab-make input, #tab-make textarea, #tab-make select")
    .forEach(el=>{ if(el.id) o[el.id] = (el.type==="checkbox") ? el.checked : el.value; });
  return o;
}
function draftSnapshot(){
  return {t:Date.now(),
          rules:[...document.querySelectorAll("[data-rule]")].filter(c=>c.classList.contains("active")).map(c=>c.dataset.rule),
          fields:collectFields(), keywords:state.keywords, mapRules:state.mapRules,
          mapFolders:state.mapFolders,
          perText:state.perText, org:state.org, mkMode:state.mkMode, target:state.renameTarget};
}
function draftHasContent(d){
  if(!d) return false;
  if((d.rules||[]).length) return true;
  if((d.keywords||[]).some(k=>(k||"").trim())) return true;
  if((d.mapRules||[]).some(m=>(m.a||"").trim() || (m.b||"").trim())) return true;
  const f = d.fields || {};
  return ["mkList","mkComboA","mkComboB","mkParent","mkSubs","mkNumBase","mkDateFrom"]
           .some(k=>String(f[k]||"").trim());
}
let saveTimer;
function scheduleSave(){ clearTimeout(saveTimer); saveTimer = setTimeout(doSave, 600); }
function doSave(){
  const d = draftSnapshot();
  lsSet(DRAFT_KEY, d); savePrefs();
  const t = new Date(d.t), p = n=>String(n).padStart(2,"0");
  $("savedAt").textContent = draftHasContent(d)
    ? `${p(t.getHours())}:${p(t.getMinutes())} 자동 저장됨` : "";
}
function applyDraft(d){
  const f = d.fields || {};
  Object.keys(f).forEach(id=>{
    const el = $(id); if(!el) return;
    if(el.type==="checkbox") el.checked = !!f[id]; else el.value = f[id];
  });
  (d.rules||[]).forEach(r=>{
    const c = document.querySelector('[data-rule="'+r+'"]');
    if(c && !c.classList.contains("active")){ c.classList.add("active"); $("panel-"+r).classList.add("show"); }
  });
  state.keywords = d.keywords || [];
  state.mapRules = d.mapRules || [];
  state.mapFolders = d.mapFolders || [];
  state.perText  = d.perText  || {};
  state.textFolder = (lsGet(PREF_KEY) || {}).folder;   // 복원한 텍스트가 첫 목록 읽기에서 지워지지 않게
  if(state.keywords.length) renderKwFields();
  if(state.mapRules.length) renderMapFields();
  if(state.mapFolders.length) scanMapFolders();      // 폴더가 지워졌는지도 여기서 확인된다
  if(d.target){ state.renameTarget = d.target; if($("renameTarget")) $("renameTarget").value = d.target; }
  if(d.org){ const c = document.querySelector('#orgChips .chip[data-org="'+d.org+'"]'); if(c) pickOrg(c); }
  if(d.mkMode){ const c = document.querySelector('#mkChips .chip[data-mk="'+d.mkMode+'"]'); if(c) pickMk(c); }
  onRebuildModeChange(); syncSegs();
}
function clearDraft(){
  showDialog("입력 초기화",
    "입력해 둔 규칙·목록·텍스트를 모두 비웁니다. <b>파일은 전혀 바뀌지 않습니다.</b>",
    "초기화", resetDraft);
}

function resetDraft(){
  clearTimeout(saveTimer);
  try{ localStorage.removeItem(DRAFT_KEY); }catch(e){}
  location.reload();
}

function addHistory(kind, summary, folder){
  const h = lsGet(HIST_KEY) || [];
  h.unshift({t:Date.now(), kind, summary, folder:folder || state.folder});
  lsSet(HIST_KEY, h.slice(0,30));
  renderHistory();
}
function renderHistory(){
  const h = lsGet(HIST_KEY) || [];
  const box = $("histRows"); if(!box) return;
  if(!h.length){ box.innerHTML = '<div class="recent-empty">아직 실행한 작업이 없습니다. 최근 30건이 이 컴퓨터에만 저장됩니다.</div>'; return; }
  const p = n=>String(n).padStart(2,"0");
  box.innerHTML = h.map((r,i)=>{
    const d = new Date(r.t);
    return `<div class="hrow"><span><b>${esc(r.kind)}</b> · ${esc(r.summary)}</span>`
      + (r.folder ? `<button class="gobtn" onclick="openHist(${i})" title="${escA(r.folder)}">탐색기로 열기</button>` : "")
      + `<span class="hmeta">${d.getFullYear()}-${p(d.getMonth()+1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`
      + (r.folder ? ` · ${esc(r.folder)}` : "") + `</span></div>`;
  }).join("");
}

// ================= 폴더 목록 =================
// 선택한 폴더 '바로 안'의 폴더들을 보여주고, 이름을 복사하거나 한꺼번에 고친다.
// 쓰임새: 폴더 이름을 엑셀·문서로 옮기기, 탐색기에서 하나씩 바꾸던 이름을 한 번에 바꾸기.
// 새 이름은 state.dirNew[기존 이름] 에만 담아 두고, 실행하기 전까지는 아무것도 바뀌지 않는다.
let dirListToken = 0;

async function loadDirs(){
  const token = ++dirListToken;
  const folder = state.folder;
  if(!folder){ state.dirList = []; state.dirOthers = []; state.dirFolder = ""; renderDirs(); return; }
  const res = await api("/api/subdirs", {folder});
  if(token !== dirListToken || folder !== state.folder) return;     // 낡은 답은 버린다
  if(state.dirFolder !== folder){                 // 다른 폴더로 바뀌면 선택·입력은 새로 시작
    state.dirSel = new Set(); state.dirNew = {}; state.dirAnchor = null;
  }
  state.dirFolder = folder;
  if(res.error){ state.dirList = []; state.dirOthers = []; renderDirs(res.error); return; }
  state.dirList = res.dirs || [];
  state.dirOthers = res.others || [];
  const names = new Set(state.dirList.map(d=>d.name));
  for(const k of Object.keys(state.dirNew)) if(!names.has(k)) delete state.dirNew[k];
  for(const k of [...state.dirSel]) if(!names.has(k)) state.dirSel.delete(k);
  renderDirs();
}

function dirKeywords(){
  return $("dirFilter").value.split(",").map(s=>s.trim().toLowerCase()).filter(Boolean);
}
// 지금 화면에 보이는 폴더 (키워드 거르기 반영)
function dirVisible(){
  const kws = dirKeywords();
  if(!kws.length) return state.dirList;
  const exclude = $("dirFilterMode").value === "out";
  return state.dirList.filter(d=>{
    const hit = kws.some(k=>d.name.toLowerCase().includes(k));
    return exclude ? !hit : hit;
  });
}
function dirNewName(d){ return (d.name in state.dirNew) ? state.dirNew[d.name] : d.name; }
function setDirNew(d, v){
  if(v === d.name) delete state.dirNew[d.name]; else state.dirNew[d.name] = v;
}

// 윈도우에서 폴더 이름으로 쓸 수 없는 값인지 (서버에서도 한 번 더 막는다)
const DIR_BAD_CHARS = /[\\/:*?"<>|\x00-\x1f]/;
const DIR_RESERVED = /^(con|prn|aux|nul|com[1-9]|lpt[1-9])$/i;
function dirNameProblem(name){
  if(!name.trim()) return "이름이 비어 있음";
  if(DIR_BAD_CHARS.test(name)) return '\\ / : * ? " < > | 는 못 씀';
  if(/[ .]$/.test(name)) return "끝에 공백·마침표 못 씀";
  if(DIR_RESERVED.test(name.split(".")[0].trim())) return "윈도우 예약어";
  if(name.length > 255) return "이름이 너무 김";
  return "";
}
// 모든 폴더의 '바뀐 뒤 이름'을 한꺼번에 보고, 바뀌는 줄과 문제 있는 줄을 가린다.
// 이름끼리 겹치는지는 대소문자를 가리지 않는다(윈도우 방식). 같은 폴더의 파일·숨김 폴더와도 견준다.
function dirCheck(){
  const count = new Map();
  const bump = nm => { const k = nm.toLowerCase(); count.set(k, (count.get(k) || 0) + 1); };
  state.dirList.forEach(d=>bump(dirNewName(d)));
  state.dirOthers.forEach(bump);
  const rows = {};
  let changed = 0, bad = 0;
  state.dirList.forEach(d=>{
    const nv = dirNewName(d), ch = nv !== d.name;
    let p = "";
    if(ch){
      p = dirNameProblem(nv);
      if(!p && count.get(nv.toLowerCase()) > 1) p = "다른 이름과 겹침";
      changed++; if(p) bad++;
    }
    rows[d.name] = {nv, ch, p};
  });
  return {rows, changed, bad};
}

function renderDirs(errMsg){
  const box = $("dirRows"); if(!box) return;
  const vis = dirVisible();
  // 보이지 않게 된 폴더의 선택은 풀어 둔다 — 보이는 것만 다루도록
  const visNames = new Set(vis.map(d=>d.name));
  for(const nm of [...state.dirSel]) if(!visNames.has(nm)) state.dirSel.delete(nm);
  const chk = dirCheck();
  const empty = msg => '<div class="empty">' + msg + '</div>';
  if(!state.folder) box.innerHTML = empty("위쪽 <b>폴더 선택</b>으로 폴더를 골라 주세요.");
  else if(errMsg) box.innerHTML = empty(esc(errMsg));
  else if(state.dirFolder !== state.folder) box.innerHTML = empty("폴더를 읽는 중…");
  else if(!state.dirList.length) box.innerHTML = empty("이 폴더 안에는 폴더가 없습니다.");
  else if(!vis.length) box.innerHTML = empty("키워드에 맞는 폴더가 없습니다.");
  else{
    const idx = new Map(state.dirList.map((d,i)=>[d.name, i]));
    box.innerHTML = vis.map(d=>{
      const i = idx.get(d.name), r = chk.rows[d.name], sel = state.dirSel.has(d.name);
      return `<div class="dirrow${sel?" sel":""}${r.ch?" changed":""}${r.p?" bad":""}" data-i="${i}"
          onmousedown="onDirRowDown(event)" onclick="onDirRowClick(event,${i})">
        <input type="checkbox" class="dirchk"${sel?" checked":""} onclick="event.stopPropagation();onDirRowClick(event,${i},true)">
        <span class="dircur" title="${escA(d.name)}">${esc(d.name)}</span>
        <input class="field dirname" value="${escA(r.nv)}" spellcheck="false" autocomplete="off"
          oninput="onDirInput(${i},this.value)" onpaste="onDirPaste(event,${i})"
          onkeydown="onDirKey(event,${i})" onclick="event.stopPropagation()">
        <span class="dirmsg">${esc(r.p || (r.ch ? "바뀔 예정" : ""))}</span>
        <button class="gobtn diropen" title="탐색기에서 열기" onclick="event.stopPropagation();openDirAt(${i})">열기</button>
      </div>`;
    }).join("");
  }
  updateDirSummary(chk, vis);
}

// 입력칸을 다시 그리지 않고 표시만 고친다 (타이핑 중 커서가 튀지 않도록)
function refreshDirMarks(){
  const chk = dirCheck();
  document.querySelectorAll("#dirRows .dirrow").forEach(row=>{
    const d = state.dirList[+row.dataset.i]; if(!d) return;
    const r = chk.rows[d.name], sel = state.dirSel.has(d.name);
    row.classList.toggle("sel", sel);
    row.classList.toggle("changed", r.ch);
    row.classList.toggle("bad", !!r.p);
    const cb = row.querySelector(".dirchk"); if(cb) cb.checked = sel;
    const m = row.querySelector(".dirmsg"); if(m) m.textContent = r.p || (r.ch ? "바뀔 예정" : "");
  });
  updateDirSummary(chk, dirVisible());
}

function updateDirSummary(chk, vis){
  const nAll = state.dirList.length;
  const nSel = vis.filter(d=>state.dirSel.has(d.name)).length;
  const filtered = vis.length !== nAll;
  $("dirInfo").textContent = !nAll ? "" :
    `전체 ${nAll}개` + (filtered ? ` · 보이는 ${vis.length}개` : "") + (nSel ? ` · 선택 ${nSel}개` : "");
  $("dirCopySel").disabled = !nSel;
  $("dirCopySel").textContent = nSel ? `선택한 ${nSel}개 복사` : "선택한 폴더 복사";
  $("dirCopyAll").disabled = !vis.length;
  $("dirCopyAll").textContent = filtered ? `보이는 ${vis.length}개 복사` : (vis.length ? `전체 ${vis.length}개 복사` : "전체 복사");
  const all = $("dirAll");
  if(all){ all.checked = vis.length > 0 && nSel === vis.length; all.indeterminate = nSel > 0 && nSel < vis.length; }
  if(state.tab !== "dirs") return;
  $("btnRun").disabled = !chk.changed || chk.bad > 0;
  setRunLabel(chk.changed);
  let msg;
  if(!state.folder) msg = "폴더를 먼저 골라 주세요";
  else if(!chk.changed) msg = "새 이름 칸에서 바꿀 것만 고치세요";
  else if(chk.bad) msg = `폴더 <b>${chk.changed}개</b>의 이름이 바뀝니다 · <span class="warn">빨간 칸 ${chk.bad}개를 먼저 고치세요</span>`;
  else msg = `폴더 <b class="ok">${chk.changed}개</b>의 이름이 바뀝니다`;
  const shown = new Set(vis.map(d=>d.name));
  const hidden = state.dirList.filter(d=>chk.rows[d.name].ch && !shown.has(d.name)).length;
  if(hidden) msg += ` <span class="hint">(키워드로 가려진 ${hidden}개 포함)</span>`;
  setStatus(msg, false, true);
}

function onDirFilter(){ state.dirAnchor = null; renderDirs(); }

// ----- 선택: 줄을 누르면 전환, Shift 로 범위 -----
function onDirRowDown(e){
  // Shift 로 범위를 고를 때 글자가 드래그 선택되지 않도록
  if(e.shiftKey && !(e.target.closest && e.target.closest("input,button"))) e.preventDefault();
}
function onDirRowClick(e, i, fromBox){
  if(!fromBox && e.target.closest && e.target.closest("input,button")) return;
  const name = state.dirList[i].name;
  if(e.shiftKey && state.dirAnchor){
    const vis = dirVisible();
    const a = vis.findIndex(d=>d.name === state.dirAnchor), b = vis.findIndex(d=>d.name === name);
    if(a >= 0 && b >= 0){
      const lo = Math.min(a, b), hi = Math.max(a, b);
      for(let k = lo; k <= hi; k++) state.dirSel.add(vis[k].name);
      refreshDirMarks(); return;
    }
  }
  if(state.dirSel.has(name)) state.dirSel.delete(name); else state.dirSel.add(name);
  state.dirAnchor = name;
  refreshDirMarks();
}
function dirToggleAll(on){
  if(on) dirVisible().forEach(d=>state.dirSel.add(d.name)); else state.dirSel.clear();
  refreshDirMarks();
}

// ----- 복사 -----
async function copyText(text){
  try{ await navigator.clipboard.writeText(text); return true; }catch(e){}
  try{          // 클립보드 API 를 못 쓰는 환경을 위한 예전 방식
    const ta = document.createElement("textarea");
    ta.value = text; ta.style.cssText = "position:fixed;left:-9999px;top:0";
    document.body.appendChild(ta); ta.select();
    const ok = document.execCommand("copy"); ta.remove(); return ok;
  }catch(e){ return false; }
}
async function copyDirs(which){
  const vis = dirVisible();
  const list = which === "sel" ? vis.filter(d=>state.dirSel.has(d.name)) : vis;
  if(!list.length){ setStatus(which === "sel" ? "복사할 폴더를 먼저 선택하세요." : "복사할 폴더가 없습니다.", true); return; }
  const full = $("dirFullPath").checked;
  // 윈도우 줄바꿈으로 — 엑셀·메모장 어디에 붙여도 한 줄에 하나씩 들어간다
  const text = list.map(d=>full ? pathIn(d.name) : d.name).join("\r\n");
  const ok = await copyText(text);
  setStatus(ok
    ? `<b class="ok">폴더 ${list.length}개의 ${full ? "전체 경로를" : "이름을"} 복사했습니다</b> · 엑셀이나 메모장에 붙여넣으면 한 줄에 하나씩 들어갑니다`
    : "복사하지 못했습니다. 브라우저가 클립보드 사용을 막았을 수 있습니다.", !ok, true);
}

// ----- 이름 고치기 -----
function onDirInput(i, v){ setDirNew(state.dirList[i], v); refreshDirMarks(); }

function dirInputs(){ return [...document.querySelectorAll("#dirRows input.dirname")]; }
function focusDirRow(i){
  const el = document.querySelector(`#dirRows .dirrow[data-i="${i}"] input.dirname`);
  if(el){ el.focus(); const n = el.value.length; el.setSelectionRange(n, n); }
}
function onDirKey(e, i){
  if(e.key === "Escape"){                       // 이 칸만 원래 이름으로
    e.preventDefault(); e.stopPropagation();
    const d = state.dirList[i]; delete state.dirNew[d.name];
    e.target.value = d.name; refreshDirMarks(); return;
  }
  if(e.key !== "Enter" || e.ctrlKey || e.metaKey) return;   // Ctrl+Enter 는 '이름 변경 실행'
  if(e.isComposing || e.keyCode === 229) return;            // 한글 조합 확정용 Enter
  e.preventDefault();
  const list = dirInputs(), k = list.indexOf(e.target);
  const next = list[k + (e.shiftKey ? -1 : 1)];            // Shift+Enter 는 위로
  if(next){ next.focus(); const n = next.value.length; next.setSelectionRange(n, n); }
}

// 여러 줄을 붙여넣으면 한꺼번에 채운다.
//  · 두 칸(기존 이름 | 새 이름)이고 첫 칸이 실제 폴더 이름이면 → 이름끼리 맞춰 넣는다 (순서 무관)
//  · 그 밖에는 붙여넣은 칸부터 아래로 차례대로 넣는다 (여러 칸이면 마지막 칸을 새 이름으로)
function onDirPaste(e, i){
  const text = (e.clipboardData || window.clipboardData).getData("text") || "";
  const body = text.replace(/\r\n?/g, "\n").replace(/\n+$/, "");
  if(!/[\n\t]/.test(body)) return;             // 한 줄짜리는 평소처럼 붙여넣기
  e.preventDefault();
  const rows = body.split("\n").map(l=>l.split("\t").map(c=>c.trim()));
  const filled = rows.filter(r=>r.some(Boolean));
  const byName = new Map(state.dirList.map(d=>[d.name.toLowerCase(), d]));
  const pairs = filled.filter(r=>r.length >= 2 && r[0]);
  const matched = pairs.filter(r=>byName.has(r[0].toLowerCase()));
  if(pairs.length && pairs.length === filled.length && matched.length >= Math.ceil(pairs.length * 0.8)){
    let cnt = 0;
    matched.forEach(r=>{
      const d = byName.get(r[0].toLowerCase()), nv = r[r.length - 1];
      if(nv){ setDirNew(d, nv); cnt++; }
    });
    renderDirs(); focusDirRow(i);
    const miss = pairs.length - matched.length;
    setStatus(`기존 이름에 맞춰 폴더 ${cnt}개의 새 이름을 넣었습니다.`
      + (miss ? ` <span class="warn">목록에 없는 이름 ${miss}줄은 건너뛰었습니다.</span>` : "")
      + " 아직 실제로 바뀐 것은 아닙니다 — 확인 후 Ctrl+Enter.", false, true);
    return;
  }
  const vis = dirVisible();
  const start = vis.findIndex(d=>d === state.dirList[i]);
  let cnt = 0;
  rows.forEach((r, k)=>{
    const d = vis[start + k]; if(!d) return;
    const nv = r.filter(Boolean).pop() || "";
    if(!nv) return;                            // 빈 줄은 그 폴더를 그대로 둔다
    setDirNew(d, nv); cnt++;
  });
  const over = Math.max(0, rows.length - (vis.length - start));
  renderDirs(); focusDirRow(i);
  setStatus(`폴더 ${cnt}개에 새 이름을 붙여넣었습니다.`
    + (over ? ` <span class="warn">목록보다 ${over}줄 많아 나머지는 넣지 않았습니다.</span>` : "")
    + " 아직 실제로 바뀐 것은 아닙니다 — 확인 후 Ctrl+Enter.", false, true);
}

function dirReplaceAll(){
  const find = $("dirFind").value, repl = $("dirRepl").value;
  if(!find){ setStatus("찾을 글자를 입력하세요.", true); $("dirFind").focus(); return; }
  const vis = dirVisible();
  const targets = state.dirSel.size ? vis.filter(d=>state.dirSel.has(d.name)) : vis;
  let cnt = 0;
  targets.forEach(d=>{
    const cur = dirNewName(d), nv = cur.split(find).join(repl);
    if(nv !== cur){ setDirNew(d, nv); cnt++; }
  });
  renderDirs();
  setStatus(cnt
    ? `폴더 ${cnt}개의 새 이름을 바꿨습니다 ('${esc(find)}' → '${esc(repl)}'). 아직 실제로 바뀐 것은 아닙니다 — 확인 후 Ctrl+Enter.`
    : `찾는 글자가 들어간 이름이 없습니다: '${esc(find)}'`, !cnt, true);
}
function dirResetAll(){
  const had = Object.keys(state.dirNew).length;
  state.dirNew = {}; renderDirs();
  if(had) setStatus(`입력한 새 이름 ${had}개를 모두 되돌렸습니다.`, false);
}
function openDirAt(i){
  const d = state.dirList[i]; if(!d) return;
  openPath(pathIn(d.name));
}

// ----- 실행 -----
function dirJobs(){
  const chk = dirCheck();
  const jobs = state.dirList.filter(d=>chk.rows[d.name].ch).map(d=>({src:d.name, dst:chk.rows[d.name].nv}));
  return {chk, jobs};
}
function askRenameDirs(){
  const {chk, jobs} = dirJobs();
  if(!jobs.length) return;
  if(chk.bad){ setStatus(`빨간 줄 ${chk.bad}개의 이름을 먼저 고치세요.`, true); return; }
  const sample = jobs.slice(0, 8)
    .map(j=>`${esc(j.src)} <span class="hint">→</span> <b>${esc(j.dst)}</b>`).join("<br>");
  showDialog("폴더 이름 변경",
    `폴더 <b>${jobs.length}개</b>의 이름을 바꿉니다.<br><br>` + sample
      + (jobs.length > 8 ? `<br><span class="hint">… 외 ${jobs.length - 8}개</span>` : "")
      + `<br><br>실행한 뒤 <b>실행 취소</b>로 한 번에 되돌릴 수 있습니다.`,
    `${jobs.length}개 이름 바꾸기`, ()=>applyDirRenames(jobs));
}
async function applyDirRenames(jobs){
  const res = await work("폴더 이름 변경", "/api/rename_dirs", {folder:state.folder, jobs});
  if(res.error){ setStatus(esc(res.error), true, true); return; }
  state.canUndo = res.canUndo; $("btnUndo").disabled = !res.canUndo;
  // 실패한 폴더는 입력한 새 이름을 남겨 두고, 성공한 폴더는 선택을 새 이름으로 옮긴다
  const failed = new Set((res.errors || []).map(er=>String(er).split(": ")[0]));
  const keep = {};
  jobs.forEach(j=>{ if(failed.has(j.src)) keep[j.src] = j.dst; });
  const moved = new Map(jobs.filter(j=>!failed.has(j.src)).map(j=>[j.src, j.dst]));
  state.dirSel = new Set([...state.dirSel].map(nm=>moved.get(nm) || nm));
  state.dirNew = keep;
  await reload();          // 다른 탭이 쓰는 목록도 함께 새로 읽는다 (안 그러면 '폴더 내용이 바뀌었습니다' 가 잘못 뜬다)
  let msg = `<b class="ok">폴더 ${res.done}개 이름 변경 완료</b> · 실행 취소 가능`;
  if(res.errors.length) msg += ` · <span class="warn">실패 ${res.errors.length}건: ${esc(res.errors[0])}</span>`;
  msg += ` <button class="gobtn" onclick="openFolder()">탐색기로 열기</button>`;
  setStatus(msg, false, true);
  addHistory("폴더 이름 변경", `${res.done}개 성공` + (res.errors.length ? ` · 실패 ${res.errors.length}건` : ""));
}

// ----- 단축키: Ctrl+C 복사 · Ctrl+A 전체 선택 (입력칸 밖에서만) -----
document.addEventListener("keydown", e=>{
  if(state.tab !== "dirs" || !(e.ctrlKey || e.metaKey) || e.shiftKey || e.altKey) return;
  const t = e.target;
  if(t && ((t.tagName === "INPUT" && t.type !== "checkbox") || t.tagName === "TEXTAREA"
           || t.tagName === "SELECT" || t.isContentEditable)) return;      // 입력 중엔 평소대로
  if($("scrim").classList.contains("show")) return;
  const k = (e.key || "").toLowerCase();
  if(k === "c"){
    if(String(window.getSelection() || "").trim()) return;   // 글자를 직접 골라 둔 게 있으면 그걸 복사
    e.preventDefault();
    copyDirs(dirVisible().some(d=>state.dirSel.has(d.name)) ? "sel" : "view");
  }else if(k === "a"){
    e.preventDefault(); dirToggleAll(true);
  }
});

// ============ 표 형태 입력칸: 방향키 이동 + F2 편집 ============
// 같은 성격의 줄이 여러 개인 입력칸에서 엑셀처럼 칸 사이를 옮겨 다닌다.
//  · 방향키로 옮겨온 칸은 값이 통째로 선택된 '고른 상태'.
//    이때는 좌우 방향키가 옆 칸으로 이동, 글자를 치면 값이 바뀐다.
//  · F2 를 누르면 커서가 값 끝으로 가는 '편집 상태'.
//    이때는 좌우 방향키가 글자 사이를 움직인다.
//  · 클릭하거나 Enter 로 넘어온 칸은 예전처럼 곧바로 편집 상태다.
const GRID_DEFS = [
  {box:"mapFields", row:".maprow", cell:"input"},        // 키워드별 지정값으로 변경
  {box:"kwFields",  row:".kwrow",  cell:"input"},        // 키워드별 정리
  {box:"rows",      row:".frow",   cell:"input.tcell"},  // 미리보기 표의 '붙일 텍스트'
  {box:"dirRows",   row:".dirrow", cell:"input.dirname"}, // 폴더 목록의 새 이름
];
let gridNavCell = null;        // 방향키로 옮겨와 '고른 상태'인 칸

function gridFind(el){
  for(const d of GRID_DEFS){
    const box = $(d.box);
    if(!box || !box.contains(el)) continue;
    const grid = [...box.querySelectorAll(d.row)].map(r=>[...r.querySelectorAll(d.cell)]);
    for(let r=0;r<grid.length;r++){
      const c = grid[r].indexOf(el);
      if(c >= 0) return {grid, r, c};
    }
  }
  return null;
}
function gridGo(grid, r, c, edit){
  const row = grid[r];
  if(!row || !row.length) return false;
  const el = row[Math.min(c, row.length - 1)];
  if(!el || el.offsetParent === null) return false;      // 숨어 있는 칸으로는 가지 않는다
  el.focus();
  if(edit){
    const end = el.value.length;
    el.setSelectionRange(end, end);
    gridNavCell = null;
  }else{
    el.select();                                          // 값 전체 선택 = 고른 상태 표시
    gridNavCell = el;
  }
  return true;
}
function onGridKey(e){
  const el = e.target;
  if(!el || el.tagName !== "INPUT" || el.type === "checkbox") return;
  const g = gridFind(el);
  if(!g) return;
  const navMode = (el === gridNavCell);

  if(e.key === "F2"){                       // 칸 안으로 들어가 수정
    e.preventDefault();
    const end = el.value.length;
    el.setSelectionRange(end, end);
    gridNavCell = null;
    return;
  }
  if(e.key === "Enter" && el.classList.contains("tcell") && !e.ctrlKey && !e.metaKey
     && !e.isComposing && e.keyCode !== 229){          // 표의 '붙일 텍스트': Enter 로 아랫줄
    e.preventDefault();
    gridGo(g.grid, g.r + (e.shiftKey ? -1 : 1), g.c, true);
    return;
  }
  if(e.key === "ArrowDown" || e.key === "ArrowUp"){
    e.preventDefault();
    gridGo(g.grid, g.r + (e.key === "ArrowDown" ? 1 : -1), g.c, false);
    return;
  }
  if(navMode && (e.key === "ArrowRight" || e.key === "ArrowLeft")){
    e.preventDefault();
    let r = g.r, c = g.c + (e.key === "ArrowRight" ? 1 : -1);
    if(c < 0){ r--; c = (g.grid[r] || []).length - 1; }          // 줄 처음에서 왼쪽 → 윗줄 끝칸
    else if(c >= g.grid[g.r].length){ r++; c = 0; }              // 줄 끝에서 오른쪽 → 아랫줄 첫칸
    if(r < 0 || r >= g.grid.length) return;
    gridGo(g.grid, r, c, false);
    return;
  }
  // 고른 상태에서 글자를 치거나 지우면 그대로 편집 상태로 넘어간다
  if(navMode && ((e.key.length === 1 && !e.ctrlKey && !e.metaKey && !e.altKey)
                 || e.key === "Backspace" || e.key === "Delete"))
    gridNavCell = null;
}
document.addEventListener("keydown", onGridKey);
document.addEventListener("mousedown", ()=>{ gridNavCell = null; }, true);   // 클릭한 칸은 편집 상태

// ================= 단축키 =================
document.addEventListener("keydown", e=>{
  const dlgOpen = $("scrim").classList.contains("show");
  if(e.key === "Escape"){ if(dlgOpen) $("dlgCancel").click(); else closeMenus(); return; }
  // 길게 누른 Enter 가 확인 창을 띄우자마자 '실행'까지 눌러 버리지 않도록
  if(dlgOpen && e.key === "Enter" && e.repeat){ e.preventDefault(); return; }
  if((e.ctrlKey || e.metaKey) && e.key === "Enter"){
    e.preventDefault();
    if(e.repeat) return;
    if(dlgOpen){ $("dlgOk").click(); return; }
    if(state.tab === "pdf"){ if(!$("pdfRun").disabled) runPdfOp(); }
    else if(!$("btnRun").disabled) askExecute();
    return;
  }
  if((e.ctrlKey || e.metaKey) && (e.key === "z" || e.key === "Z") && !e.shiftKey){
    const t = e.target;
    if(t && (t.tagName === "INPUT" || t.tagName === "TEXTAREA")) return;  // 입력 중엔 글자 되돌리기
    if(dlgOpen) return;
    e.preventDefault();
    if(!$("btnUndo").disabled) doUndo();
  }
});

// ================= 시작 =================
async function init(){
  renderHistory();
  const pref = lsGet(PREF_KEY), draft = lsGet(DRAFT_KEY);
  if(pref){
    if(pref.ext) $("extFilter").value = pref.ext;
    if(pref.target){ state.renameTarget = pref.target; $("renameTarget").value = pref.target; }
    if(pref.sort) state.sortMode = pref.sort;
  }
  document.addEventListener("input", scheduleSave);
  document.addEventListener("change", scheduleSave);

  const startup = async ()=>{
    await onTargetChange(true);                        // 확장자 필터 활성/비활성 반영 · 지난 폴더 읽기
    if(pref && pref.tab && pref.tab !== "rename") await switchTab(pref.tab);
    doSave();
  };

  // 예전에는 켤 때마다 '이어서 하시겠습니까?' 를 물었다. 바로 이어 주고, 원하면 비울 수 있게 한다.
  const resume = draftHasContent(draft);
  if(resume) applyDraft(draft);
  // 지난 폴더를 읽기 전에 먼저 정해 둔다. 그러지 않으면 '폴더 선택' 화면이 잠깐 떴다가 사라진다.
  if(pref && pref.folder) state.folder = pref.folder;
  syncFolderBar(); syncSegs(); syncFilterRow(); recompute();
  await startup();
  if(pref && pref.folder && !state.folder)
    setStatus("지난번에 쓰던 폴더를 찾을 수 없습니다. 폴더를 다시 골라 주세요: " + pref.folder);
  if(resume) toast("지난번에 입력한 규칙과 목록을 그대로 불러왔습니다.", "비우고 새로 시작", resetDraft);

  // 탐색기에서 파일을 바꾸고 돌아오면 알려 준다. 고르던 것이 풀리지 않게 자동으로 바꾸지는 않는다.
  let lastCheck = Date.now();
  window.addEventListener("focus", async ()=>{
    if(!state.folder || Date.now() - lastCheck < 1500 || state.busy || $("scrim").classList.contains("show")) return;
    lastCheck = Date.now();
    const folder = state.folder, before = listToken;
    const res = await api("/api/names", {folder});
    if(res.error || folder !== state.folder || before !== listToken || state.busy) return;
    const now = new Set(res.names);
    if(now.size !== state.allNames.length || state.allNames.some(n=>!now.has(n)))
      toast("폴더 내용이 바뀌었습니다.", "새로고침", ()=>reload(), 15000);
  });
}
window.addEventListener("DOMContentLoaded", init);

// ================= PDF · 변환 도구 =================
const PDF_EXTS = {
  merge:["pdf"], split:["pdf"], compress:["pdf"], pdf2img:["pdf"],
  img2pdf:["jpg","jpeg","png","bmp","tif","tiff","gif","webp"],
  img2img:["jpg","jpeg","png","bmp","gif","tif","tiff","webp","heic","heif","pdf"],
  excel2pdf:["xlsx","xls","xlsm","ods","csv"],
  hwp2pdf:["hwp","hwpx","hwt","hwtx"],
  word2pdf:["doc","docx","docm","dot","dotx","dotm","rtf","odt"],
  xlsmerge:["xlsx","xlsm"], xlsappend:["xlsx","xlsm"],
};
const PDF_EMPTY = {
  merge:"이 폴더에 PDF가 없습니다.", split:"이 폴더에 PDF가 없습니다.",
  compress:"이 폴더에 PDF가 없습니다.", pdf2img:"이 폴더에 PDF가 없습니다.",
  img2pdf:"이 폴더에 이미지가 없습니다.", img2img:"이 폴더에 이미지·PDF가 없습니다.",
  excel2pdf:"이 폴더에 엑셀 파일이 없습니다.",
  hwp2pdf:"이 폴더에 한글 파일(.hwp·.hwpx·.hwt·.hwtx)이 없습니다.",
  word2pdf:"이 폴더에 워드 파일(.docx·.doc·.docm·.dotx·.dot·.dotm·.rtf·.odt)이 없습니다.",
  xlsmerge:"이 폴더에 엑셀 파일(.xlsx/.xlsm)이 없습니다.",
  xlsappend:"이 폴더에 엑셀 파일(.xlsx/.xlsm)이 없습니다.",
};
function gv(id, d){ const e=$(id); return e ? e.value : d; }

function pickPdfOp(chip){
  document.querySelectorAll("#pdfOps .chip").forEach(c=>c.classList.remove("active"));
  chip.classList.add("active");
  state.pdfOp = chip.dataset.op;
  setPdfResult("");
  renderPdfOptions();
  loadPdfFiles();
}

function renderPdfOptions(){
  const op = state.pdfOp;
  // 합치기 계열은 목록에 보이는 차례가 곧 합쳐지는 차례다(드래그·번호로 직접 바꿀 수 있음)
  const orderSel = `<div class="row"><span class="hint">순서</span>
    <select class="field" id="pdfOrder" onchange="onPdfOrderChange()">
      <option value="asc">파일명 오름차순</option>
      <option value="desc">파일명 내림차순</option>
      <option value="manual">직접 지정 (드래그 · 번호)</option></select>
    <span class="hint">목록의 <b>위에서 아래 차례</b>로 합쳐집니다.
      줄을 끌어 옮기거나 <b>순서</b> 칸에 번호를 넣고 Enter 를 누르세요.</span></div>`;
  const nameIn = (ph)=>`<div class="row"><span class="hint">저장 이름</span>
    <input class="field" id="pdfOut" placeholder="${ph} (비우면 자동)"></div>`;
  let h = "";
  if(op==="merge")      h = `<p class="hint">선택한 PDF들을 정렬 순서대로 하나로 합칩니다 (2개 이상).<br>고른 파일의 오른쪽 칸에 <b>1-5, 7-8</b> 처럼 적으면 그 페이지만 합칩니다.</p>` + orderSel + nameIn("병합");
  else if(op==="img2pdf") h = `<p class="hint">선택한 이미지들을 정렬 순서대로 한 PDF로 묶습니다.</p>` + orderSel + nameIn("이미지병합");
  else if(op==="split") h = `<p class="hint">목록에서 PDF <b>1개</b>를 고른 뒤, 아래 두 기능 중 하나를 사용하세요.</p>
    <div class="row"><span class="hint">① 분할 기준</span>
    <input class="field narrow" id="pdfPagesPer" type="number" min="1" value="10">
    <span class="hint">이 페이지 수마다 잘라 새 폴더에 저장</span></div>
    <div class="row"><span class="hint">② 페이지 삭제</span>
    <input class="field" id="pdfDelPages" placeholder="예: 1-3, 5, 8-10" style="width:240px">
    <span class="hint">입력한 페이지·구간을 삭제한 새 PDF로 저장 (입력하면 분할 대신 삭제 실행)</span></div>`;
  else if(op==="pdf2img") h = `<p class="hint">선택한 PDF의 각 페이지를 이미지로 저장합니다. <b>파일명은 그대로 유지</b>되고, 여러 페이지면 <b>이름_1, 이름_2…</b> 로 저장됩니다. (원본 PDF는 그대로)</p>
    <div class="row"><span class="hint">형식</span>
    <select class="field" id="pdfImgFmt"><option value="jpg">JPG</option><option value="jpeg">JPEG (.jpeg)</option><option value="png">PNG</option></select>
    <span class="hint">해상도</span>
    <select class="field" id="pdfImgDpi"><option value="100">낮음 (100dpi · 작은 용량)</option>
    <option value="150" selected>보통 (150dpi)</option><option value="300">높음 (300dpi · 인쇄용)</option></select></div>`;
  else if(op==="img2img") h = `<p class="hint">선택한 <b>이미지·PDF</b>(PNG·BMP·GIF·TIFF·WEBP·JPG·<b>HEIC</b>·<b>PDF</b> 등)를 고른 형식으로 <b>한 번에 변환</b>합니다. <b>파일명은 그대로 유지</b>되고, PDF는 페이지별로 <b>이름_1, 이름_2…</b> 로 저장됩니다. (원본은 그대로 · 투명 배경은 흰색으로 채워짐)</p>
    <div class="row"><span class="hint">변환할 형식</span>
    <select class="field" id="imgFmt"><option value="jpg">JPG</option><option value="jpeg">JPEG (.jpeg)</option><option value="png">PNG</option></select>
    <span class="hint">PDF 해상도</span>
    <select class="field" id="imgDpi"><option value="100">낮음 (100dpi)</option>
    <option value="150" selected>보통 (150dpi)</option><option value="300">높음 (300dpi)</option></select></div>`;
  else if(op==="compress") h = `<p class="hint">선택한 PDF의 용량을 줄여 <b>_압축</b> 파일로 저장합니다. (원본 유지)</p>
    <div class="row"><span class="hint">압축 강도</span>
    <select class="field" id="pdfLevel"><option value="high">강 — 가장 작게</option>
    <option value="medium" selected>중 — 균형</option><option value="low">약 — 화질 우선</option></select></div>`;
  else if(op==="excel2pdf") h = `<p class="hint">선택한 엑셀 파일을 각각 PDF로 변환합니다. (LibreOffice 필요 · 서식 유지)</p>`;
  else if(op==="hwp2pdf") h = `<p class="hint">선택한 한글 문서(.hwp·.hwpx)와 한글 서식 파일(.hwt·.hwtx)을 각각 PDF로 변환합니다. 원본은 그대로 두고 같은 이름의 PDF를 만듭니다.<br>
    한글(아래아한글)이 설치돼 있으면 자동으로 사용해 서식을 그대로 재현하고, 없으면 LibreOffice로 변환합니다.</p>`;
  else if(op==="word2pdf") h = `<p class="hint">선택한 워드 문서(.docx·.doc·.docm·.rtf·.odt)와 워드 서식 파일(.dotx·.dot·.dotm)을 각각 PDF로 변환합니다. 원본은 그대로 두고 같은 이름의 PDF를 만듭니다.<br>
    Microsoft Word가 설치돼 있으면 자동으로 사용해 서식을 그대로 재현하고, 없으면 LibreOffice로 변환합니다. (문서 안의 매크로는 실행하지 않습니다)</p>`;
  else if(op==="xlsmerge") h = `<p class="hint">선택한 엑셀 파일들의 <b>모든 시트</b>를 하나의 새 워크북으로 모읍니다. (원본 유지 · .xlsx/.xlsm)</p>`
    + `<div class="row"><span class="hint">시트 순서</span>
       <select class="field" id="pdfOrder">
         <option value="asc">시트 이름 오름차순</option>
         <option value="desc">시트 이름 내림차순</option>
         <option value="file">파일·시트 원래 순서</option>
       </select></div>` + nameIn("시트합치기");
  else if(op==="xlsappend") h = `<p class="hint"><b>먼저 클릭한 파일이 1번(헤더 기준)</b>입니다. 선택한 모든 파일의 모든 시트의 행을 위에서 아래로 이어 붙여 하나의 시트로 통합합니다. (원본 유지 · .xlsx/.xlsm)</p>`
    + `<div class="row"><label class="opt"><input type="checkbox" id="pdfSkipHeader" checked>
       각 시트의 첫 행을 헤더로 보고 제외 (헤더는 1번 파일 것만 사용)</label></div>` + nameIn("행통합");
  $("pdfOptions").innerHTML = h;
}

let pdfListToken = 0;

async function loadPdfFiles(){
  const token = ++pdfListToken;
  const op = state.pdfOp;                    // 답이 올 때까지 기능이 바뀌었는지 견주기 위해
  state.pdfSelected = new Set();
  state.pdfRanges = {};
  if(!state.folder){
    $("pdfList").innerHTML = '<div class="empty">위쪽 <b>폴더 선택</b>으로 폴더를 골라 주세요.</div>';
    $("pdfListInfo").textContent = ""; state.pdfFiles = []; updatePdfRun(); return;
  }
  const res = await api("/api/list", {folder:state.folder, exts:PDF_EXTS[op]});
  // 기능을 빠르게 바꾸면 먼저 보낸 요청의 답이 나중에 도착해, 이전 기능의
  // 확장자 목록이 그대로 남는 일이 있었다. 낡은 답은 여기서 버린다.
  if(token !== pdfListToken || op !== state.pdfOp) return;
  if(res.error){ $("pdfList").innerHTML = '<div class="empty">'+esc(res.error)+'</div>'; return; }
  state.pdfFiles = res.files;
  state.pdfFilesOrig = [...res.files];    // 파일명 오름차순 원본 (서버가 준 자연순)
  state.pdfSeq = {};
  renderPdfList();
}

function renderPdfList(){
  const single = state.pdfOp==="split";
  $("pdfAllWrap").style.display = single ? "none" : "";
  if(!state.pdfFiles.length){
    $("pdfList").innerHTML = '<div class="empty">'+PDF_EMPTY[state.pdfOp]+'</div>';
    $("pdfListInfo").textContent = ""; updatePdfRun(); return;
  }
  const ordered = pdfOrderable();     // 합치기·이미지→PDF 는 차례가 결과에 영향을 준다
  let h = "";
  state.pdfFiles.forEach((f,i)=>{
    const on = state.pdfSelected.has(f.name);
    let gripUi = "", seqUi = "", rangeUi = "";
    if(ordered){
      gripUi = `<span class="grip" title="끌어서 합쳐지는 차례 바꾸기"
        onmousedown="startPdfReorder(event,${i})">⠿</span>`;
      const sv = state.pdfSeq[f.name] || "";
      seqUi = `<input class="field pdfseq" type="number" min="1" value="${esc(sv)}"
        placeholder="순서" title="번호를 넣고 Enter — 작은 번호부터 놓입니다"
        onclick="event.stopPropagation()" oninput="setPdfSeq(${i}, this.value)"
        onchange="applyPdfSeq()" onkeydown="if(event.key==='Enter'){event.preventDefault();this.blur();}">`;
    }
    if(state.pdfOp==="merge" && on){
      const v = state.pdfRanges[f.name] || "";
      rangeUi = `<input class="field pdfrange" type="text" value="${esc(v)}"
        placeholder="예: 1-5, 7-8 (전체)"
        onclick="event.stopPropagation()" oninput="setPdfRange(${i}, this.value)">`;
    }
    const dragAttr = ordered ? ` onmousedown="startPdfRowDrag(event,${i})"` : "";
    h += `<div class="pdfrow ${on?'sel':''} ${ordered?'movable':''}" data-index="${i}" onclick="togglePdfRow(${i})"${dragAttr}>
      ${gripUi}<span class="pdfdot"></span><span class="pname">${esc(f.name)}</span>${rangeUi}${seqUi}</div>`;
  });
  $("pdfList").innerHTML = h;
  $("pdfListInfo").textContent = `${state.pdfFiles.length}개 중 ${state.pdfSelected.size}개 선택`;
  updatePdfRun();
}

// ----- 합치기 차례 정하기 (드래그 · 번호) -----
// 목록에 보이는 차례가 곧 합쳐지는 차례가 되도록, 화면 쪽에서 순서를 확정해
// 그대로 서버에 넘긴다(order:"keep"). 예전에는 서버가 다시 정렬해서, 내림차순을
// 골라도 화면은 오름차순으로 보이는 어긋남이 있었다.
function pdfOrderable(){
  return state.pdfOp === "merge" || state.pdfOp === "img2pdf";
}
function pdfOrderMode(){
  const el = $("pdfOrder");
  return (pdfOrderable() && el) ? el.value : "asc";
}
function setPdfOrderMode(v){
  const el = $("pdfOrder");
  if(el && el.value !== v) el.value = v;
}
// 파일명 정렬은 서버가 준 자연순(오름차순)을 그대로 쓰거나 뒤집는다.
// 숫자가 섞인 이름도 서버와 똑같은 기준으로 늘어놓기 위함이다.
function onPdfOrderChange(){
  const m = pdfOrderMode();
  if(m === "asc")  state.pdfFiles = [...state.pdfFilesOrig];
  if(m === "desc") state.pdfFiles = [...state.pdfFilesOrig].reverse();
  renderPdfList();
}
function setPdfSeq(i, val){
  state.pdfSeq[state.pdfFiles[i].name] = val;
}
function applyPdfSeq(){
  const numbered = [], plain = [];
  state.pdfFiles.forEach(f=>{
    const raw = (state.pdfSeq[f.name] || "").trim();
    const v = raw === "" ? NaN : Number(raw);
    if(isNaN(v)) plain.push(f); else numbered.push({f, v});
  });
  if(!numbered.length){ renderPdfList(); return; }
  // 글자가 아니라 숫자 크기로 견준다 (그래서 9 다음이 10 이 된다)
  numbered.sort((a,b)=>a.v - b.v);
  state.pdfFiles = numbered.map(x=>x.f).concat(plain);   // 번호 없는 파일은 뒤로
  setPdfOrderMode("manual");
  renderPdfList();
}
// 줄 아무 데나 눌러서 위아래로 끌면 차례가 바뀐다.
// 줄을 누르는 것은 원래 '선택 전환'이므로, 조금 움직인 것은 누른 것으로,
// 일정 거리 이상 끈 것은 옮기는 것으로 나눈다.
let pdfDrag = null, pdfDragged = false;
const PDF_DRAG_SLOP = 5;          // 이만큼 넘게 움직여야 옮기는 것으로 본다

function startPdfRowDrag(e, i){
  if(e.button !== 0 || !pdfOrderable()) return;
  // 입력칸·버튼·손잡이에서 시작한 것은 각자의 동작에 맡긴다
  if(e.target.closest && e.target.closest('input, button, select, textarea, .grip')) return;
  pdfDrag = {i, x:e.clientX, y:e.clientY, moved:false};
  document.addEventListener("mousemove", onPdfRowDragMove);
  document.addEventListener("mouseup", onPdfRowDragUp);
}
function onPdfRowDragMove(e){
  if(!pdfDrag) return;
  if(!pdfDrag.moved){
    if(Math.abs(e.clientX - pdfDrag.x) + Math.abs(e.clientY - pdfDrag.y) < PDF_DRAG_SLOP) return;
    pdfDrag.moved = true;
    pdfReorder = {from: pdfDrag.i};
    document.body.style.userSelect = "none";
    try{ window.getSelection().removeAllRanges(); }catch(err){}
  }
  onPdfReorderMove(e);            // 옮기는 처리는 손잡이 드래그와 같은 코드를 쓴다
}
function onPdfRowDragUp(){
  document.removeEventListener("mousemove", onPdfRowDragMove);
  document.removeEventListener("mouseup", onPdfRowDragUp);
  if(pdfDrag && pdfDrag.moved){
    pdfDragged = true;            // 뒤이어 오는 click 이 선택을 뒤집지 않도록
    // 끄는 동안 줄을 다시 그리면 click 이 아예 안 온다. 그러면 다음번 진짜 클릭이 무시되므로 곧 푼다.
    setTimeout(()=>{ pdfDragged = false; }, 0);
    onPdfReorderUp();
  }
  pdfDrag = null;
}

let pdfReorder = null;
function startPdfReorder(e, i){
  if(e.button !== 0) return;
  e.preventDefault(); e.stopPropagation();
  pdfReorder = {from:i};
  document.body.style.userSelect = "none";
  document.addEventListener("mousemove", onPdfReorderMove);
  document.addEventListener("mouseup", onPdfReorderUp);
}
function onPdfReorderMove(e){
  if(!pdfReorder) return;
  const t = document.elementFromPoint(e.clientX, e.clientY);
  const row = t && t.closest && t.closest('.pdfrow');
  if(!row) return;
  const to = parseInt(row.dataset.index);
  if(isNaN(to) || to === pdfReorder.from) return;
  const [m] = state.pdfFiles.splice(pdfReorder.from, 1);
  state.pdfFiles.splice(to, 0, m);
  pdfReorder.from = to;
  setPdfOrderMode("manual");
  renderPdfList();
  const moved = document.querySelector(`#pdfList .pdfrow[data-index="${to}"]`);
  if(moved) moved.classList.add("dragging");
}
function onPdfReorderUp(){
  document.removeEventListener("mousemove", onPdfReorderMove);
  document.removeEventListener("mouseup", onPdfReorderUp);
  document.body.style.userSelect = "";
  pdfReorder = null;
  renderPdfList();
}

function togglePdfRow(i){
  if(pdfDragged){ pdfDragged = false; return; }   // 방금 끌어 옮긴 것이면 선택은 그대로 둔다
  const name = state.pdfFiles[i].name;
  if(state.pdfOp==="split"){
    state.pdfSelected = state.pdfSelected.has(name) ? new Set() : new Set([name]);
  }else{
    if(state.pdfSelected.has(name)) state.pdfSelected.delete(name);
    else state.pdfSelected.add(name);
  }
  renderPdfList();
}

function pdfSelectAll(){
  if(state.pdfOp==="split") return;   // 분할은 1개만 선택 가능
  state.pdfSelected = new Set(state.pdfFiles.map(f=>f.name));
  renderPdfList();
}
function pdfDeselectAll(){
  state.pdfSelected = new Set();
  renderPdfList();
}

function setPdfRange(i, val){
  state.pdfRanges[state.pdfFiles[i].name] = val;
}

function updatePdfRun(){
  const n = state.pdfSelected.size;
  const ok = state.pdfOp==="merge" ? n>=2 : n>=1;
  $("pdfRun").disabled = !ok || !!state.busy;
  $("pdfRun").innerHTML = (n ? `${n}개 ` : "") + pdfOpName() + "<kbd>Ctrl+Enter</kbd>";
  if(state.tab !== "pdf" || state.busy) return;
  setStatus(ok ? "원본은 그대로 두고 새 파일을 만듭니다"
    : !state.pdfFiles.length ? "" : state.pdfOp==="merge" ? "합칠 PDF 를 2개 이상 골라 주세요"
    : state.pdfOp==="split" ? "PDF 를 하나 골라 주세요" : "변환할 파일을 골라 주세요");
}

function pdfOpName(){
  const c = document.querySelector('#pdfOps .chip[data-op="'+state.pdfOp+'"]');
  return c ? c.textContent : "실행";
}
function setPdfResult(msg, kind){
  const el = $("pdfResult");
  el.className = kind || "";
  el.innerHTML = msg;
}

async function runPdfOp(){
  const op = state.pdfOp;
  // 합치기 계열은 목록에 보이는 차례대로 넘긴다.
  // (그 외 기능은 예전처럼 고른 차례 그대로 — 특히 '행 이어붙이기'는 먼저 고른 파일이 1번이다)
  const files = pdfOrderable()
    ? state.pdfFiles.filter(f=>state.pdfSelected.has(f.name)).map(f=>f.name)
    : [...state.pdfSelected];
  if(state.busy) return;
  state.busy = true;
  const opName = pdfOpName();
  updatePdfRun();
  setPdfResult("");
  const run = (path, body)=>work(opName, path, body, op==="hwp2pdf" || op==="word2pdf"
    ? "한글이나 워드가 확인 창을 띄워 놓았는지 작업 표시줄을 봐 주세요" : "");
  let res;
  try{
  if(op==="merge"){
    const ranges = {};
    files.forEach(n=>{ const r=(state.pdfRanges[n]||"").trim(); if(r) ranges[n]=r; });
    res = await run("/api/merge", {folder:state.folder, files, order:"keep", out:gv("pdfOut",""), ranges});
  }
  else if(op==="split"){
    const del = (gv("pdfDelPages","")||"").trim();
    if(del) res = await run("/api/pdfdelete", {folder:state.folder, file:files[0], pages:del});
    else    res = await run("/api/split",     {folder:state.folder, file:files[0], pagesPer:gv("pdfPagesPer","10")});
  }
  else if(op==="img2pdf") res = await run("/api/img2pdf", {folder:state.folder, files, order:"keep", out:gv("pdfOut","")});
  else if(op==="pdf2img") res = await run("/api/pdf2img", {folder:state.folder, files, fmt:gv("pdfImgFmt","jpg"), dpi:gv("pdfImgDpi","150")});
  else if(op==="img2img") res = await run("/api/img2img", {folder:state.folder, files, fmt:gv("imgFmt","jpg"), dpi:gv("imgDpi","150")});
  else if(op==="compress")res = await run("/api/compress",{folder:state.folder, files, level:gv("pdfLevel","medium")});
  else if(op==="excel2pdf")res= await run("/api/excel2pdf",{folder:state.folder, files});
  else if(op==="hwp2pdf")  res= await run("/api/hwp2pdf",  {folder:state.folder, files});
  else if(op==="word2pdf") res= await run("/api/word2pdf", {folder:state.folder, files});
  else if(op==="xlsmerge") res= await run("/api/xlsmerge", {folder:state.folder, files, order:gv("pdfOrder","asc"), out:gv("pdfOut","")});
  else if(op==="xlsappend")res= await run("/api/xlsappend",{folder:state.folder, files, out:gv("pdfOut",""), skipHeader:($("pdfSkipHeader")?$("pdfSkipHeader").checked:true)});

  }finally{ state.busy = false; }
  if(res.error){ setPdfResult(esc(res.error).replace(/\n/g,"<br>"), "warn"); updatePdfRun(); return; }
  setPdfResult(formatPdfResult(op, res) + ` <button class="gobtn" onclick="openFolder()">탐색기로 열기</button>`, "ok");
  const failed = (res.results || []).filter(r=>r.error).length;
  addHistory(opName, `${files.length}개 파일` + (failed ? ` · 실패 ${failed}건` : ""));
  await reload();                 // 새로 생긴 파일까지 목록에 반영
}

function kb(n){ return n>=1048576 ? (n/1048576).toFixed(1)+"MB" : Math.round(n/1024)+"KB"; }

// 파일 구조가 깨져 있어 자동 복구한 경우 안내 문구를 덧붙인다
function fixNote(res){
  const r = res && res.repaired;
  if(!r || !r.length) return "";
  return `<br><span class="hint">※ ${r.map(esc).join(", ")} 는 파일 구조가 손상되어 있어 자동 복구 후 처리했습니다. (원본은 그대로입니다)</span>`;
}

function formatPdfResult(op, res){
  if(op==="merge")   return `✓ PDF ${res.count}개(총 ${res.pages}페이지)를 합쳤습니다 → <b>${esc(res.output)}</b>` + fixNote(res);
  if(op==="img2pdf") return `✓ 이미지 ${res.count}장을 묶었습니다 → <b>${esc(res.output)}</b>`;
  if(op==="pdf2img"){
    const ok = res.results.filter(r=>!r.error);
    const fail = res.results.filter(r=>r.error);
    let m = `✓ PDF ${ok.length}개 → ${res.fmt.toUpperCase()} 이미지 ${res.total}장 저장`
      + (ok.length? "<br>"+ok.map(r=>`${esc(r.name)} → ${r.count}장`).join("<br>") : "");
    if(fail.length) m += `<br><span class="warn">실패 ${fail.length}건: ${fail.map(r=>`${esc(r.name)}${r.error?" ("+esc(r.error)+")":""}`).join(", ")}</span>`;
    return m;
  }
  if(op==="img2img"){
    const ok = res.results.filter(r=>!r.error);
    const fail = res.results.filter(r=>r.error);
    let m = `✓ ${ok.length}개를 ${res.fmt.toUpperCase()}로 변환했습니다`
      + (ok.length? "<br>"+ok.map(r=>`${esc(r.name)} → ${esc(r.output)}`+((r.count>1)?` 외 ${r.count-1}장`:``)).join("<br>") : "");
    if(fail.length) m += `<br><span class="warn">실패 ${fail.length}건: ${fail.map(r=>`${esc(r.name)}${r.error?" ("+esc(r.error)+")":""}`).join(", ")}</span>`;
    return m;
  }
  if(op==="split"){
    if(res.removed!==undefined)
      return `✓ ${res.removed}개 페이지를 삭제했습니다 (남은 ${res.remaining}p / 원본 ${res.total}p) → <b>${esc(res.output)}</b>` + fixNote(res);
    return `✓ ${res.parts}개로 분할했습니다 (총 ${res.total_pages}p) → <b>${esc(res.folder)}/</b> 폴더` + fixNote(res);
  }
  if(op==="compress"){
    const ok = res.results.filter(r=>!r.error);
    const parts = ok.map(r=>`${esc(r.name)} ${kb(r.before)}→${kb(r.after)} ` + (r.saved > 0 ? `(${r.saved}%↓)` : `(이미 작아서 더 줄지 않았습니다)`));
    const fail = res.results.filter(r=>r.error).map(r=>esc(r.name));
    let m = `✓ ${ok.length}개 압축 완료 [${res.engine}]<br>` + parts.join("<br>");
    if(res.engine==="pypdf") m += `<br><span class="hint">※ 더 줄이려면 Ghostscript 설치 권장</span>`;
    if(fail.length) m += `<br>실패: ${fail.join(", ")}`;
    return m;
  }
  if(op==="excel2pdf"){
    const ok = res.results.filter(r=>!r.error);
    const fail = res.results.filter(r=>r.error);
    let m = `✓ ${ok.length}개 변환 완료` + (ok.length? "<br>"+ok.map(r=>esc(r.output)).join("<br>") : "");
    if(fail.length) m += `<br><span class="warn">실패 ${fail.length}건: ${fail.map(r=>esc(r.name)).join(", ")}</span>`;
    return m;
  }
  if(op==="hwp2pdf" || op==="word2pdf"){
    const ok = res.results.filter(r=>!r.error);
    const fail = res.results.filter(r=>r.error);
    const eng = {hancom:"한글", word:"Word"}[res.engine] || "LibreOffice";
    let m = `✓ ${ok.length}개 변환 완료 [${eng}]` + (ok.length? "<br>"+ok.map(r=>esc(r.output)).join("<br>") : "");
    if(fail.length) m += `<br><span class="warn">실패 ${fail.length}건: ${fail.map(r=>`${esc(r.name)}${r.error?" ("+esc(r.error)+")":""}`).join(", ")}</span>`;
    return m;
  }
  if(op==="xlsmerge") return `✓ ${res.files}개 파일의 시트 ${res.sheets}개를 합쳤습니다 → <b>${esc(res.output)}</b>`;
  if(op==="xlsappend") return `✓ ${res.files}개 파일에서 데이터 ${res.rows}행을 통합했습니다 → <b>${esc(res.output)}</b>`
    + (res.header ? "" : `<br><span class="hint">※ 헤더 없이 모든 행을 합쳤습니다</span>`);
  return "완료";
}

// ── UI 수명 주기: 탭을 닫으면 백그라운드 서버도 함께 종료 ──
const _TAB_ID = (window.crypto && crypto.randomUUID)
  ? crypto.randomUUID() : (Date.now() + "_" + Math.random());
let _hbFail = 0, _leaving = false;
function _heartbeat(){
  if(_leaving) return;      // 닫히는 화면은 '닫힘' 뒤에 '가려짐'도 알려 온다. 보내면 닫힌 화면이 되살아나 프로그램이 안 꺼진다
  fetch("/api/ping", {method:"POST", headers:{"Content-Type":"application/json"},
                      body:JSON.stringify({tab:_TAB_ID, hidden:document.hidden}), keepalive:true})
    .then(r=>{ if(r.ok){ _hbFail = 0; showConnLost(false); } })
    .catch(()=>{ if(++_hbFail >= 2) showConnLost(true); });   // 두 번 연속 실패하면 알린다
}
_heartbeat();
// 메모리 절약 때문에 브라우저가 버렸다가 다시 불러온 탭이면, 버려진 화면의 번호를 정리한다.
// (남겨 두면 탭을 닫아도 프로그램이 꺼지지 않는다)
try{
  const was = sessionStorage.getItem("ff_tab");
  if(document.wasDiscarded && was) navigator.sendBeacon("/api/quit", JSON.stringify({tab:was}));
  sessionStorage.setItem("ff_tab", _TAB_ID);
}catch(e){}
// TTL 이 70초라 15초면 충분하다. 탭을 닫을 때는 아래 sendBeacon 으로 즉시 알린다.
setInterval(_heartbeat, 15000);
// 다른 창을 보는 동안 브라우저는 이 탭을 재운다(신호가 끊긴다). 가려지는 순간 미리 알려 두면
// 프로그램이 탭이 닫힌 줄 알고 스스로 꺼지지 않는다. 돌아오면 바로 연결을 확인한다.
document.addEventListener("visibilitychange", _heartbeat);
window.addEventListener("pageshow", e=>{ _leaving = false; if(e.persisted) _heartbeat(); });
function _bye(){
  _leaving = true;
  try{ navigator.sendBeacon("/api/quit", JSON.stringify({tab:_TAB_ID})); }catch(e){}
}
window.addEventListener("pagehide", _bye);
</script>
</body>
</html>
"""


# ---------------- HTTP 서버 ----------------

PAGE_BYTES = PAGE.replace("__VERSION__", APP_VERSION).encode("utf-8")   # 요청마다 90KB를 다시 인코딩하지 않도록 한 번만 변환


_WRITES = {"/api/execute": "이름 변경·정리", "/api/undo": "실행 취소", "/api/mkdirs": "폴더 만들기",
           "/api/rename_dirs": "폴더 이름 변경"}
_CONVERTS = {"/api/merge", "/api/split", "/api/pdfdelete", "/api/img2pdf", "/api/pdf2img", "/api/img2img",
             "/api/compress", "/api/excel2pdf", "/api/hwp2pdf", "/api/word2pdf", "/api/xlsmerge", "/api/xlsappend"}


@contextlib.contextmanager
def _turn(path, job_id=""):
    """파일을 바꾸는 일과 변환은 한 번에 하나씩만 한다.

    예전에는 폴더 선택창·목록 읽기까지 모두 한 줄로 세웠다. 그래서 선택창이 브라우저 뒤에 숨어 있거나
    변환이 오래 걸리면 다른 단추까지 전부 답이 없어, 앱이 멈춘 것처럼 보였다.
    읽기만 하는 일은 줄을 서지 않고, 줄을 설 때도 말없이 기다리지 않고 까닭을 알린다."""
    global JOB
    if path not in _WRITES and path not in _CONVERTS:
        yield
        return
    if not LOCK.acquire(timeout=5):
        name = _WRITES.get((JOB or {}).get("path"), "변환")
        raise RuntimeError(f"앞서 시작한 {name} 작업이 아직 끝나지 않았습니다. 잠시 뒤 다시 해 보세요. "
                           "계속 이러면 오른쪽 위 '앱 새로고침'을 눌러 주세요.")
    try:
        JOB = {"path": path, "since": time.time(), "id": job_id}
        with (_com_thread() if path in ("/api/hwp2pdf", "/api/word2pdf") else contextlib.nullcontext()):
            yield
    finally:
        JOB = None
        LOCK.release()


class Handler(BaseHTTPRequestHandler):
    # HTTP/1.1 = keep-alive. 예전에는 하트비트마다 TCP 연결을 새로 맺어
    # TIME_WAIT 소켓이 수십 개씩 쌓였다. (모든 응답에 Content-Length 를 붙이고 있음)
    protocol_version = "HTTP/1.1"
    timeout = 30                    # 유휴 연결이 워커 스레드를 계속 붙잡지 않도록

    def log_message(self, *args):
        pass  # 콘솔 로그 생략

    def _json(self, obj, code=200):
        data = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/api/hello":   # 중복 실행 감지용 서명
            return self._json({"app": "fileforge", "version": APP_VERSION, "pid": os.getpid()})
        if self.path.startswith("/api/progress?job="):     # 게이지: 그 화면이 시킨 작업의 진행률만 답한다
            job = JOB
            mine = job and job["id"] == self.path.partition("=")[2] and job.get("prog")
            return self._json({"ratio": mine[0], "text": mine[1]} if mine else {})
        if self.path in ("/", "/index.html"):
            data = PAGE_BYTES
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        else:
            self.send_error(404)

    def _from_app(self):
        """앱 화면이 보낸 요청인지. 브라우저로 연 다른 웹사이트도 이 주소로 요청을 보낼 수는 있어서,
        가려 받지 않으면 그 사이트가 이 PC 의 파일 이름을 바꿀 수 있다."""
        host, port = self.headers.get("Host", ""), self.server.server_address[1]
        return host in (f"{HOST}:{port}", f"localhost:{port}") \
            and self.headers.get("Origin", "http://" + host) == "http://" + host

    def do_POST(self):
        try:
            length = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(length) or b"{}")
        except (ValueError, json.JSONDecodeError):
            return self._json({"error": "잘못된 요청"}, 400)
        if not self._from_app():
            return self._json({"error": "FileForge 화면에서 보낸 요청이 아닙니다."}, 403)

        # ----- UI 수명 주기: 하트비트 / 닫힘 신호 (파일 작업 LOCK 밖에서 즉시 처리) -----
        if self.path == "/api/ping":
            global _ARMED
            tid = body.get("tab", "")
            with TABS_LOCK:
                _ARMED = True
                # 두 신호가 뒤바뀌어 도착해도, 닫힌 화면이 '가려짐' 신호로 되살아나지 않게 한다
                if tid and not (tid in CLOSED_TABS and body.get("hidden")):
                    ACTIVE_TABS[tid] = time.time() + (HIDDEN_TTL if body.get("hidden") else HEARTBEAT_TTL)
                    CLOSED_TABS.discard(tid)
            return self._json({"ok": True})

        if self.path == "/api/warm":    # PDF 탭을 열면 부품을 미리 불러 둔다
            threading.Thread(target=warm_up, args=(("pypdf", "fitz", "PIL.Image"),), daemon=True).start()
            return self._json({"ok": True})

        if self.path == "/api/quit":
            tid = body.get("tab", "")
            with TABS_LOCK:
                if tid in ACTIVE_TABS:  # 즉시 삭제 대신 유예: 새로고침이면 재연결로 되살아남
                    ACTIVE_TABS[tid] = min(ACTIVE_TABS[tid], time.time() + CLOSE_GRACE)
                    CLOSED_TABS.add(tid)
            return self._json({"ok": True})

        if self.path == "/api/restart":
            err = restart_app()
            return self._json({"error": err} if err else {"ok": True, "pid": os.getpid()})

        global INFLIGHT
        began = time.time()
        with TABS_LOCK:
            INFLIGHT += 1
        try:
            self._work(body)
        finally:
            with TABS_LOCK:
                INFLIGHT -= 1
            took = time.time() - began
            if took > 5 and not self.path.startswith("/api/pick"):
                log(f"느린 요청 {self.path} {took:.0f}초")

    def _work(self, body):
        """파일을 읽고 바꾸는 요청을 처리한다."""
        try:
            with _turn(self.path, body.get("job", "")):
                if self.path == "/api/pick":
                    path = pick_folder_native(body.get("start"))
                    return self._json({"path": path})

                if self.path == "/api/pick_show":     # 떠 있는 선택창을 다시 앞으로
                    return self._json({"ok": show_open_dialog()})

                if self.path == "/api/pick_many":
                    return self._json({"paths": pick_folders_native(body.get("start"))})

                if self.path == "/api/map_scan":
                    return self._json({"folders": map_scan(body.get("folders", []),
                                                           body.get("rules", []))})

                if self.path == "/api/subdirs":
                    folder = body.get("folder", "")
                    if not os.path.isdir(folder):
                        return self._json({"error": "폴더를 찾을 수 없습니다: " + folder})
                    dirs, others = list_subdirs(folder)
                    return self._json({"dirs": dirs, "others": others})

                if self.path == "/api/rename_dirs":
                    folder = body.get("folder", "")
                    if not os.path.isdir(folder):
                        return self._json({"error": "폴더를 찾을 수 없습니다"})
                    jobs = body.get("jobs", [])
                    for j in jobs:
                        src, dst = j.get("src", ""), j.get("dst", "")
                        why = check_dir_name(dst)
                        if why:
                            return self._json({"error": f"{src} → {dst}: {why}"})
                        if not os.path.isdir(safe_join(folder, src)):
                            return self._json({"error": "폴더를 찾을 수 없습니다: " + src})
                    done, errors = execute_jobs(folder, jobs, "rename")
                    return self._json({"done": done, "errors": errors,
                                       "canUndo": bool(UNDO_STACK)})

                if self.path == "/api/names":      # 밖에서 파일이 바뀌었는지 가볍게 확인
                    folder = body.get("folder", "")
                    return self._json({"names": [n for n in os.listdir(folder) if not n.startswith(".")]})

                if self.path == "/api/list":
                    folder = body.get("folder", "")
                    if os.path.isfile(folder):      # 파일 주소를 붙여넣었으면 그 파일이 있는 폴더
                        folder = os.path.dirname(folder)
                    if not os.path.isdir(folder):
                        return self._json({"error": "폴더를 찾을 수 없습니다: " + folder})
                    files, all_names, dirs, hidden = list_files(folder, set(body.get("exts", [])),
                                                                body.get("include", "files"))
                    return self._json({"folder": os.path.normpath(folder), "files": files,
                                       "allNames": all_names, "dirs": dirs, "hidden": hidden,
                                       "canUndo": bool(UNDO_STACK)})

                if self.path == "/api/execute":
                    folder = body.get("folder", "")
                    folders = body.get("folders") or None      # 여러 폴더에 한꺼번에 적용할 때
                    if folders:
                        # 실제로 작업이 있는 폴더만 확인한다. 목록에 지워진 폴더가
                        # 섞여 있어도 나머지 폴더 작업까지 막지 않기 위함이다.
                        bad = None
                        for j in body.get("jobs", []):
                            try:
                                base = folders[int(j.get("d", 0))]
                            except (TypeError, ValueError, IndexError, AttributeError):
                                bad = "폴더 지정이 잘못되었습니다."
                                break
                            if not os.path.isdir(base):
                                bad = "폴더를 찾을 수 없습니다: " + base
                                break
                        if bad:
                            return self._json({"error": bad})
                    elif not os.path.isdir(folder):
                        return self._json({"error": "폴더를 찾을 수 없습니다"})
                    # 윈도우에서 못 쓰는 이름은 실행 전에 막는다. 예전에는 'abc.' 가 '성공'으로
                    # 나오고 실제로는 안 바뀌었고, 'CON.hwp' 는 '이미 존재함' 이라는 엉뚱한 이유로 실패했다.
                    for j in body.get("jobs", []):
                        for part in str(j.get("dst", "")).replace("\\", "/").split("/"):
                            why = check_dir_name(part)
                            if why:
                                return self._json({"error": f"{j.get('src', '')} → {j.get('dst', '')}: {why}"})
                    done, errors = execute_jobs(folder, body.get("jobs", []),
                                                body.get("mode", "rename"), folders)
                    return self._json({"done": done, "errors": errors,
                                       "canUndo": bool(UNDO_STACK)})

                if self.path == "/api/undo":
                    restored, errors, removed = undo_last()
                    return self._json({"restored": restored, "errors": errors,
                                       "removedDirs": removed,
                                       "retry": bool(UNDO_STACK and UNDO_STACK[-1].get("again")),
                                       "canUndo": bool(UNDO_STACK)})

                if self.path == "/api/mkdirs":
                    folder = body.get("folder", "")
                    if not os.path.isdir(folder):
                        return self._json({"error": "폴더를 먼저 선택하세요."})
                    res = make_dirs(folder, body.get("names", []), body.get("moves", []))
                    res["canUndo"] = bool(UNDO_STACK)
                    return self._json(res)

                if self.path == "/api/checkdirs":
                    # 만들 예정인 경로 중 '이미 있는 폴더'를 알려준다 (미리보기 배지용)
                    folder = body.get("folder", "")
                    if not os.path.isdir(folder):
                        return self._json({"exists": []})
                    found = []
                    for rel in (body.get("names", []) or [])[:2000]:
                        try:
                            p = safe_join(folder, (rel or "").strip().strip("/\\"))
                        except ValueError:
                            continue
                        if os.path.isdir(p):
                            found.append(rel)
                    return self._json({"exists": found})

                if self.path == "/api/open":
                    open_in_explorer(body.get("folder", ""))
                    return self._json({"ok": True})

                # ----- PDF · 변환 도구 -----
                folder = body.get("folder", "")
                if self.path in ("/api/merge", "/api/split", "/api/pdfdelete", "/api/img2pdf",
                                 "/api/pdf2img", "/api/img2img", "/api/compress", "/api/excel2pdf",
                                 "/api/hwp2pdf", "/api/word2pdf", "/api/xlsmerge", "/api/xlsappend"):
                    if not os.path.isdir(folder):
                        return self._json({"error": "폴더를 먼저 선택하세요."})

                pdf_result = None
                if self.path == "/api/merge":
                    pdf_result = pdf_merge(folder, body.get("files", []),
                                           body.get("order", "asc"), body.get("out", ""),
                                           body.get("ranges", {}))
                elif self.path == "/api/split":
                    pdf_result = pdf_split(folder, body.get("file", ""),
                                           body.get("pagesPer", 1))
                elif self.path == "/api/pdfdelete":
                    pdf_result = pdf_delete_pages(folder, body.get("file", ""),
                                                  body.get("pages", ""))
                elif self.path == "/api/img2pdf":
                    pdf_result = images_to_pdf(folder, body.get("files", []),
                                               body.get("order", "asc"), body.get("out", ""))
                elif self.path == "/api/pdf2img":
                    pdf_result = pdf_to_images(folder, body.get("files", []),
                                               body.get("fmt", "jpg"), body.get("dpi", 150))
                elif self.path == "/api/img2img":
                    pdf_result = images_convert(folder, body.get("files", []),
                                                body.get("fmt", "jpg"), body.get("dpi", 150))
                elif self.path == "/api/compress":
                    pdf_result = compress_pdf(folder, body.get("files", []),
                                              body.get("level", "medium"))
                elif self.path == "/api/excel2pdf":
                    pdf_result = excel_to_pdf(folder, body.get("files", []))
                elif self.path == "/api/hwp2pdf":
                    pdf_result = hwp_to_pdf(folder, body.get("files", []))
                elif self.path == "/api/word2pdf":
                    pdf_result = word_to_pdf(folder, body.get("files", []))
                elif self.path == "/api/xlsmerge":
                    pdf_result = excel_merge_sheets(folder, body.get("files", []),
                                                    body.get("order", "asc"), body.get("out", ""))
                elif self.path == "/api/xlsappend":
                    pdf_result = excel_consolidate_rows(folder, body.get("files", []),
                                                        body.get("out", ""), body.get("skipHeader", True))

                if pdf_result is not None:
                    notify_shell_change([folder])   # 새로 만든 파일이 탐색기에 바로 보이도록
                    return self._json(pdf_result)

            self.send_error(404)
        except (ValueError, RuntimeError, OSError) as e:
            self._json({"error": str(e)}, 200)
        except Exception as e:  # PDF/변환 라이브러리 오류도 UI로 안전하게 전달
            log(f"오류 {self.path} {type(e).__name__}")
            self._json({"error": f"처리 중 오류: {e}"}, 200)


class _Server(ThreadingHTTPServer):
    """중복 바인딩을 막는 HTTP 서버.

    윈도우의 SO_REUSEADDR 는 리눅스와 달리 "이미 다른 프로세스가 듣고 있는
    포트에 또 바인딩하는 것"까지 허용한다. HTTPServer 는 이 옵션을 기본으로
    켜기 때문에, FileForge 를 두 번 실행하면 두 인스턴스가 같은 8765 포트에
    동시에 붙어 요청이 어느 쪽으로 갈지 알 수 없는 상태가 됐다."""
    daemon_threads = True      # 요청 처리 스레드가 종료를 막지 않도록
    allow_reuse_address = False
    exclusive = True

    def server_bind(self):
        if self.exclusive and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            try:
                self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            except OSError:
                pass
        # HTTPServer.server_bind 는 내 주소의 '이름'을 DNS 에 물어본다. 쓰지도 않는 값인데
        # 회사망에서는 답을 기다리느라 시작이 몇 초씩 늦어질 수 있어 건너뛴다.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = HOST, self.server_address[1]


class _ReuseServer(_Server):
    """직전 인스턴스가 남긴 TIME_WAIT 소켓 때문에 바인딩이 막혔을 때만 쓰는 완화 버전.
    (듣고 있는 프로세스가 없다고 먼저 확인한 뒤에만 사용한다)"""
    allow_reuse_address = True
    exclusive = False


def _port_listening(port):
    """이 포트에서 실제로 듣고 있는 프로세스가 있는지 확인."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sk:
        sk.settimeout(0.3)
        return sk.connect_ex((HOST, port)) == 0


def _is_fileforge(port):
    """그 포트를 쓰는 게 이미 실행 중인 같은 버전의 FileForge 인지 확인.
    (옛 버전이 뒤에 남아 있을 때 그 화면을 열면, 새 버전을 받아도 바뀐 게 없어 보인다)"""
    import http.client            # 이미 켜져 있을 때만 필요해 여기서 불러온다
    conn = None
    try:
        conn = http.client.HTTPConnection(HOST, port, timeout=0.5)
        conn.request("GET", "/api/hello")
        res = conn.getresponse()
        info = json.loads(res.read(200) or b"{}")
        return res.status == 200 and info.get("app") == "fileforge" and info.get("version") == APP_VERSION
    except Exception:
        return False
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def restart_app():
    """프로그램만 새로 켠다. 화면(탭)은 그대로 두고, 새 프로그램이 같은 주소를 이어받는다.
    켤 수 없으면 까닭을 돌려준다."""
    job = JOB
    if job and job["path"] in _WRITES and time.time() - job["since"] < 30:
        # 이름을 바꾸는 도중에 끊으면 일부만 바뀐 채로 남는다
        return f"{_WRITES[job['path']]} 작업을 하는 중입니다. 끝난 뒤에 다시 눌러 주세요."
    log("앱 새로고침" + (f" — {job['path']} {time.time() - job['since']:.0f}초째 처리 중이었음" if job else ""))
    if job:                             # 어디서 멈췄는지 남긴다
        try:
            import faulthandler
            with open(os.path.join(app_dir(), "log.txt"), "a", encoding="utf-8") as f:
                faulthandler.dump_traceback(f)
        except Exception:
            pass
    fd, keep = tempfile.mkstemp(prefix="fileforge-", suffix=".json")
    with open(fd, "w", encoding="utf-8") as f:
        json.dump(UNDO_STACK, f)        # 새로 켜도 실행 취소를 이어서 할 수 있게 넘긴다
    env = dict(os.environ, FILEFORGE_PORT=str(SERVER.server_address[1]), FILEFORGE_UNDO=keep,
               PYINSTALLER_RESET_ENVIRONMENT="1")       # exe 가 제 임시폴더를 새로 쓰게 한다
    cmd = [sys.executable] if getattr(sys, "frozen", False) else [sys.executable, os.path.abspath(__file__)]
    try:
        subprocess.Popen(cmd, env=env, close_fds=True)
    except OSError as e:
        return f"다시 켜지 못했습니다. FileForge 를 직접 다시 실행해 주세요. ({e})"

    def leave():
        time.sleep(0.3)                 # 이 요청의 답이 나갈 시간
        _kill_helpers()
        os._exit(0)                     # 어디가 멈춰 있든 확실히 끝낸다
    threading.Thread(target=leave, daemon=True).start()
    return None


def take_over():
    """restart_app 이 켠 새 프로그램이면 앞 프로그램의 자리와 실행 취소 기록을 이어받는다.
    아니면 None."""
    port, keep = os.environ.pop("FILEFORGE_PORT", ""), os.environ.pop("FILEFORGE_UNDO", "")
    os.environ.pop("PYINSTALLER_RESET_ENVIRONMENT", None)
    if not port.isdigit():
        return None
    try:
        with open(keep, encoding="utf-8") as f:
            UNDO_STACK.extend(json.load(f))
        os.remove(keep)
    except (OSError, ValueError):
        pass
    for _ in range(100):                # 앞 프로그램이 꺼지기를 기다린다
        for kind in (_Server, _ReuseServer):
            if kind is _ReuseServer and _port_listening(int(port)):
                break
            try:
                return kind((HOST, int(port)), Handler), int(port)
            except OSError:
                pass
        time.sleep(0.1)
    return None


def open_server():
    """비어 있는 포트에 서버를 연다.

    반환: (서버, 포트). 이미 FileForge 가 떠 있으면 (None, 그 포트) — 새로 띄우지 않고
    기존 화면만 열어주기 위함이다."""
    last_err = None
    for port in range(BASE_PORT, BASE_PORT + 20):
        # 먼저 열어 본다. 비어 있는 포트에 접속부터 해 보면 윈도우는 '아무도 없음'을
        # 알려 주기까지 0.3초를 다 기다려, 켤 때마다 그만큼 늦어졌다.
        try:
            return _Server((HOST, port), Handler), port
        except OSError as e:
            last_err = e
            if _port_listening(port):
                if _is_fileforge(port):
                    return None, port  # 이미 실행 중 → 그 창을 열어준다
                continue               # 다른 프로그램이나 옛 버전이 쓰는 포트 → 건너뛴다
            try:
                # 듣는 프로세스는 없는데 막혔다면 직전 인스턴스의 TIME_WAIT 소켓 탓이다
                return _ReuseServer((HOST, port), Handler), port
            except OSError as e2:
                last_err = e2
    raise SystemExit(f"사용 가능한 포트를 찾지 못했습니다. ({last_err})")


def _shutdown_now():
    """서버 루프를 멈춰 프로세스 종료 절차를 시작한다."""
    global _SHUTTING
    with TABS_LOCK:
        if _SHUTTING:
            return
        _SHUTTING = True
    STOP.set()
    srv = SERVER
    if srv is not None:
        # serve_forever() 루프를 다른 스레드에서 멈춘다(같은 스레드에서 호출 불가)
        threading.Thread(target=srv.shutdown, daemon=True).start()


def _maybe_shutdown():
    """열린 UI(탭)가 하나도 없으면 서버를 정상 종료시킨다."""
    with TABS_LOCK:
        if _SHUTTING or not _ARMED or ACTIVE_TABS:
            return
    job = JOB
    if job and job["path"] in _WRITES and time.time() - job["since"] < 120:
        return                          # 이름을 바꾸는 중이면 다 바꾼 뒤에 끈다
    log("열린 화면이 없어 종료")
    _shutdown_now()


def _watchdog():
    """만료된 탭을 걷어내고, 남은 탭이 없으면 종료를 트리거하는 데몬 스레드."""
    global _START_TS
    last = time.time()
    while not STOP.wait(1.0):
        now = time.time()
        gap, last = now - last, now
        if gap > 20:
            # 1초마다 도는데 20초 넘게 비었다 = PC 가 절전에 들어갔다 깨어났다.
            # 그동안 브라우저도 하트비트를 못 보냈으니, 탭이 닫혔다고 오해해 꺼지지 않도록
            # 남은 시간을 그만큼 늘려 준다. (예전에는 깨어나자마자 프로그램이 종료됐다)
            with TABS_LOCK:
                for tid in ACTIVE_TABS:
                    ACTIVE_TABS[tid] += gap
            _START_TS += gap
            continue
        with TABS_LOCK:
            # 처리 중인 요청이 있는데 신호만 늦은 탭은 살아 있는 것으로 본다.
            # 예전에는 변환이 길어지는 사이 신호가 밀리면 변환 도중에 꺼졌다.
            late = BUSY_TTL if INFLIGHT else 0
            for tid in [t for t, exp in ACTIVE_TABS.items()
                        if exp + (0 if t in CLOSED_TABS else late) <= now]:
                del ACTIVE_TABS[tid]
                CLOSED_TABS.discard(tid)
        # 브라우저가 한 번도 열리지 않으면 종료 조건(_ARMED)이 영영 안 걸려서
        # 프로세스가 계속 남는다. 그 경우도 스스로 정리하게 한다.
        if not _ARMED and now - _START_TS > ARM_TIMEOUT:
            _shutdown_now()
            return
        _maybe_shutdown()


def open_browser(url):
    """기본 브라우저로 화면을 연다."""
    if os.name == "nt" and not os.environ.get("BROWSER"):
        try:
            os.startfile(url)
            return
        except OSError:
            pass
    import webbrowser
    webbrowser.open(url)


def main():
    global SERVER, _START_TS
    # frozen exe 특수 모드: 폴더 다이얼로그만 띄우고 결과를 파일로 남긴 뒤 종료
    pick_out = os.environ.get("FILEFORGE_PICK_OUT")
    if pick_out:
        try:
            picked = _show_folder_dialog(os.environ.get("FILEFORGE_PICK_START"))
        except Exception as e:  # 진단용: 실패 원인을 결과 파일에 남긴다
            picked = "__ERROR__ " + repr(e)
        try:
            with open(pick_out, "w", encoding="utf-8") as f:
                f.write(picked)
        except OSError:
            pass
        return

    taken = take_over()
    server, port = taken or open_server()
    url = f"http://{HOST}:{port}/"

    if server is None:
        # 이미 FileForge 가 떠 있다 → 두 번째 서버를 띄우지 않고 그 화면만 열어준다
        open_browser(url)
        return

    SERVER = server
    _START_TS = time.time()

    if sys.stdout:  # .pyw(콘솔 없음)로 실행하면 stdout이 없음
        print(f"FileForge 실행 중 → {url}")
        print("브라우저 탭을 닫으면 자동으로 종료됩니다. (Ctrl+C 로도 종료)")

    threading.Thread(target=_watchdog, daemon=True).start()          # UI 종료 감시
    threading.Thread(target=server.serve_forever, daemon=True).start()
    # 포트는 이미 열려 있어 기다릴 필요가 없다. 부품 준비는 화면이 뜬 다음에 조용히 한다.
    if not taken:                       # 이어받았으면 화면이 이미 열려 있다
        threading.Thread(target=open_browser, args=(url,), daemon=True).start()
    log(("새로고침으로 다시 켜짐" if taken else "켜짐") + f" (v{APP_VERSION})")
    later = threading.Timer(4, warm_up)
    later.daemon = True
    later.start()
    try:
        if os.name == "nt":
            while not STOP.wait(0.5):   # 선택창은 제 스레드에서 따로 뜬다
                pass
        else:
            _dialog_dispatcher()        # 맥은 메인 스레드에서만 선택창을 띄울 수 있다
    except KeyboardInterrupt:
        pass
    finally:
        # 소켓·서버 자원 해제 후, 남은 스레드까지 확실히 정리하고 프로세스 종료
        try:
            server.shutdown()
        except Exception:
            pass
        try:
            server.server_close()
        except Exception:
            pass
        _kill_helpers()
        os._exit(0)


if __name__ == "__main__":
    main()
