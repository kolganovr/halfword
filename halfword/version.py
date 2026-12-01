"""Какая версия Halfword запущена: коммит, дата, есть ли правки сверх коммита, не обновился ли код после запуска.

Релизов с номерами у Halfword нет, поэтому версия — это коммит git: «27.11 · 5900734». Правки, которых
ещё нет в коммите, дают «+правки». Без git (архив для знакомых) коммит берётся из halfword/_build.json,
его пишет make_package.py. Отпечаток кода (хеш .py и файлов панели) снимается при запуске; если файлы
на диске потом поменялись, панель пишет «код обновлён — перезапусти»: запущенный процесс про них не знает.
"""
from __future__ import annotations

import hashlib
import json
import subprocess
import time
from pathlib import Path

PKG = Path(__file__).resolve().parent
REPO = PKG.parent
BUILD_FILE = PKG / "_build.json"
NO_WINDOW = 0x08000000  # CREATE_NO_WINDOW: из pythonw git не должен мигать консолью
CHECK_EVERY_S = 30


def _code_files() -> list[Path]:
    files = [p for p in PKG.rglob("*.py") if "__pycache__" not in p.parts]
    web = PKG / "web"
    if web.is_dir():
        files += [p for p in web.iterdir() if p.is_file() and p.suffix in (".html", ".js", ".css")]
    return sorted(files)


def code_hash() -> str:
    """Отпечаток кода: 7 знаков sha1 по содержимому .py и файлов панели (переводы строк не учитываем)."""
    h = hashlib.sha1()
    for p in _code_files():
        h.update(p.relative_to(PKG).as_posix().encode())
        try:
            h.update(p.read_bytes().replace(b"\r\n", b"\n"))
        except OSError:
            pass
    return h.hexdigest()[:7]


def _git(*args: str) -> str | None:
    try:
        r = subprocess.run(["git", "-C", str(REPO), *args], capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=3, creationflags=NO_WINDOW)
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout.strip() if r.returncode == 0 else None


def read() -> dict:
    """{commit, date (ГГГГ-ММ-ДД), dirty, code, source: git|build|none}."""
    info = {"commit": None, "date": None, "dirty": False, "code": code_hash(), "source": "none"}
    if (REPO / ".git").exists():
        line = _git("log", "-1", "--format=%h %cs")
        if line:
            info["commit"], info["date"] = line.split(" ", 1)
            info["dirty"] = bool(_git("status", "--porcelain", "--", "halfword"))
            info["source"] = "git"
            return info
    try:
        b = json.loads(BUILD_FILE.read_text(encoding="utf-8"))
        info.update(commit=b.get("commit"), date=b.get("date"), source="build")
    except (OSError, ValueError):
        pass
    return info


def label(info: dict) -> str:
    """Короткая подпись: «27.11 · 5900734+правки», без коммита — отпечаток кода."""
    if not info.get("commit"):
        return "код " + info["code"]
    d = info.get("date") or ""
    day = f"{d[8:10]}.{d[5:7]}" if len(d) == 10 else d
    return f"{day} · {info['commit']}" + ("+правки" if info.get("dirty") else "")


RUNNING = read()  # снимок при запуске: это и есть запущенная версия


class _Disk:
    """Проверка «код на диске поменялся после запуска»: не чаще раза в CHECK_EVERY_S, хеш — только если сдвинулись mtime."""

    def __init__(self):
        self.t = 0.0
        self.mtimes = None
        self.code = RUNNING["code"]

    def code_now(self) -> str:
        now = time.time()
        if now - self.t < CHECK_EVERY_S:
            return self.code
        self.t = now
        try:
            m = tuple((p.name, p.stat().st_mtime_ns) for p in _code_files())
        except OSError:
            return self.code
        if m != self.mtimes:
            self.mtimes = m
            self.code = code_hash()
        return self.code


_disk = _Disk()


def status() -> dict:
    """Для панели: запущенная версия и не устарела ли она."""
    disk = _disk.code_now()
    return {**RUNNING, "label": label(RUNNING), "stale": disk != RUNNING["code"], "disk_code": disk}
