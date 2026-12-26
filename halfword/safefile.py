"""Файлы из data/, без которых программа не запускается: запись до диска, целая копия рядом, восстановление.

Копия — «имя.last.json», испорченный файл — «имя.broken.json»: правку руками с лишней запятой можно достать оттуда.
"""
from __future__ import annotations

import json
import logging
import os
import shutil
from pathlib import Path

log = logging.getLogger("halfword.safefile")
BAD = (ValueError, TypeError, AttributeError)  # не JSON, не UTF-8 или внутри не то, что ждали


def last_copy(path: Path) -> Path:
    return path.with_name(path.stem + ".last" + path.suffix)


def broken_copy(path: Path) -> Path:
    return path.with_name(path.stem + ".broken" + path.suffix)


def write(path: Path, text: str):
    """Записать целиком или не записать: сначала данные доходят до диска, потом файл подменяется. Без fsync после
    пропажи питания на месте файла могут остаться нули."""
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def read_dict(path: Path) -> dict:
    """JSON-объект из файла; метку BOM (её ставят Блокнот и PowerShell) пропускаем. Не объект — ValueError."""
    d = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(d, dict):
        raise ValueError(f"{path.name}: внутри не объект JSON")
    return d


def keep_last(path: Path, text: str):
    """Обновить целую копию. Не вышло — не беда: основной файл уже записан."""
    last = last_copy(path)
    try:
        if not last.exists() or last.read_bytes() != text.encode("utf-8"):
            write(last, text)
    except OSError:
        log.exception("не записал копию %s", last.name)


def set_aside(path: Path):
    """Убрать испорченный файл в сторону, а не затереть."""
    try:
        os.replace(path, broken_copy(path))
    except OSError:
        log.exception("не отложил испорченный %s", path.name)


def copy_aside(path: Path):
    """Сохранить файл с непонятной правкой рядом: сам он останется и будет записан заново."""
    try:
        shutil.copyfile(path, broken_copy(path))
    except OSError:
        log.exception("не скопировал %s", path.name)
