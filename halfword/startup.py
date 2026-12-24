"""Первый запуск и установка: окна (Tcl/Tk) в .venv, понятное окно вместо тихого падения, ярлыки Windows.

Модуль не тянет ничего, кроме стандартной библиотеки: он работает и тогда, когда остальное не импортируется.
"""
from __future__ import annotations

import ctypes
import logging
import os
import sys
from pathlib import Path

log = logging.getLogger("halfword.startup")
REPO = Path(__file__).resolve().parents[1]
FOLDERS = {"desktop": "{B4BFCC3A-DB2C-424C-B029-7FE99A87C641}", "startup": "{B97D20BB-F46A-4C97-BA10-5E3608430854}"}
REPAIR = ("Переустановите Python с python.org (галочка «tcl/tk and IDLE»), удалите папку .venv "
          "и запустите install.bat ещё раз.")


def _tcl_ok() -> str:
    """Пусто — Tcl находит свои файлы; иначе текст ошибки."""
    try:
        import tkinter
        tkinter.Tcl().eval("info library")
        return ""
    except Exception as e:  # noqa: BLE001 — ImportError или TclError
        return str(e).strip().splitlines()[0] if str(e).strip() else type(e).__name__


def fix_tcl() -> bool:
    """В .venv Python 3.13.0 Tcl не находит init.tcl: показываем ему папку tcl основного Python."""
    if not _tcl_ok():
        return True
    try:
        import _tkinter
    except ImportError:
        return False
    root = Path(sys.base_prefix) / "tcl"
    tcl, tk = root / f"tcl{_tkinter.TCL_VERSION}", root / f"tk{_tkinter.TK_VERSION}"
    if not (tcl / "init.tcl").exists():
        return False
    old = {k: os.environ.get(k) for k in ("TCL_LIBRARY", "TK_LIBRARY")}
    os.environ["TCL_LIBRARY"] = str(tcl)
    if tk.exists():
        os.environ["TK_LIBRARY"] = str(tk)
    if not _tcl_ok():
        log.info("Tcl найден в %s", tcl)
        return True
    for k, v in old.items():
        os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
    return False


def check() -> str:
    """Запустится ли программа: библиотеки и окна. Пусто — да, иначе что не так и что делать."""
    try:
        import comtypes  # noqa: F401
        import PIL.Image  # noqa: F401
        import pystray  # noqa: F401
    except Exception as e:  # noqa: BLE001
        return f"Не загрузились библиотеки ({e}). Удалите папку .venv и запустите install.bat ещё раз."
    if not fix_tcl():
        return f"Python не может открыть окно ({_tcl_ok()}). {REPAIR}"
    try:
        import tkinter
        root = tkinter.Tk()
        root.destroy()
    except Exception as e:  # noqa: BLE001
        return f"Python не может открыть окно ({str(e).strip().splitlines()[0]}). {REPAIR}"
    return ""


def windowed() -> bool:
    """Запущены без консоли (ярлык, автозагрузка, install.bat). По sys.stderr одному не понять: запускающий
    процесс мог передать свои потоки вывода, и под pythonw он не None."""
    return sys.stderr is None or Path(sys.executable).name.lower() == "pythonw.exe"


def message(text: str, error: bool = True):
    """Окно Windows без tkinter. После обновления (HALFWORD_QUIET) молчим: перезапуск ждёт выхода процесса."""
    if os.environ.get("HALFWORD_QUIET") == "1":
        return
    try:
        # MB_ICONERROR или MB_ICONINFORMATION, MB_SETFOREGROUND
        ctypes.windll.user32.MessageBoxW(None, text, "Halfword", (0x10 if error else 0x40) | 0x10000)
    except Exception:  # noqa: BLE001
        log.exception("не показал окно")


def crash_text(e: BaseException, log_file: Path) -> str:
    why = (str(e).strip().splitlines() or [""])[0]
    return (f"Halfword не запустился: {type(e).__name__}{': ' + why if why else ''}\n\n"
            f"Подробности в журнале:\n{log_file}\n\n"
            "Попробуйте запустить install.bat ещё раз: он допоставит недостающее.")


def folder(name: str) -> Path:
    """Рабочий стол или автозагрузка (настоящие, даже если перенесены в OneDrive); иначе — путь как есть."""
    if name not in FOLDERS:
        return Path(name)

    class GUID(ctypes.Structure):
        _fields_ = [("a", ctypes.c_ulong), ("b", ctypes.c_ushort), ("c", ctypes.c_ushort), ("d", ctypes.c_ubyte * 8)]

    g, out = GUID(), ctypes.c_wchar_p()
    ole, shell = ctypes.WinDLL("ole32"), ctypes.WinDLL("shell32")
    ole.CLSIDFromString.argtypes = (ctypes.c_wchar_p, ctypes.c_void_p)
    ole.CLSIDFromString(FOLDERS[name], ctypes.byref(g))
    shell.SHGetKnownFolderPath.argtypes = (ctypes.c_void_p, ctypes.c_ulong, ctypes.c_void_p, ctypes.c_void_p)
    if shell.SHGetKnownFolderPath(ctypes.byref(g), 0, None, ctypes.byref(out)):
        raise OSError(f"Windows не сказала, где папка {name}")
    path = Path(out.value)
    ole.CoTaskMemFree.argtypes = (ctypes.c_void_p,)
    ole.CoTaskMemFree(out)
    return path


def shortcut(where: str, repo: Path = REPO, target: Path | None = None) -> Path:
    """Halfword.lnk в папке where (desktop | startup | путь). IShellLinkW, а не WScript.Shell: тот не сохраняет
    ярлык, если в пути буквы не из кодовой страницы Windows."""
    import comtypes.client
    from comtypes import CoCreateInstance, GUID
    from comtypes.persist import IPersistFile
    from comtypes.shelllink import IShellLinkW
    exe = Path(target or Path(sys.executable).with_name("pythonw.exe"))
    dest = folder(where) / "Halfword.lnk"
    dest.parent.mkdir(parents=True, exist_ok=True)
    comtypes.CoInitialize()
    link = CoCreateInstance(GUID("{00021401-0000-0000-C000-000000000046}"), interface=IShellLinkW)
    link.SetPath(str(exe))
    link.SetArguments("-X utf8 -m halfword run")
    link.SetWorkingDirectory(str(repo))
    link.SetDescription("Halfword: подсказки при наборе")
    link.QueryInterface(IPersistFile).Save(str(dest), True)
    if not dest.exists():
        raise OSError(f"ярлык не появился: {dest}")
    return dest
