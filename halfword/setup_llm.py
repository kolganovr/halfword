"""Установка локальной ИИ-модели: llama-server из релиза llama.cpp и Gemma 3 (GGUF) с Hugging Face.

Версии закреплены, каждый файл сверяется по sha256. Прерванная загрузка продолжается с места обрыва.
Модель Gemma распространяется по Gemma Terms of Use: https://ai.google.dev/gemma/terms
"""
from __future__ import annotations

import hashlib
import http.client
import logging
import shutil
import subprocess
import time
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path
from typing import Callable

from . import llm as L

log = logging.getLogger("halfword.setup")
RETRIES = 4          # столько попыток подряд без единого нового байта
RETRY_PAUSE_S = 3

GEMMA_TERMS = "https://ai.google.dev/gemma/terms"

# (адрес, sha256, размер в байтах)
LLAMA_ZIP = ("https://github.com/ggml-org/llama.cpp/releases/download/b11321/llama-b11321-bin-win-cpu-x64.zip",
             "8f8c0c6501b075f52deff59537c05acd57d8621a0a7935f29b7d7c4812892569", 19_275_154)
MODELS = {
    "gemma-3-1b-pt-q4_k_m.gguf": (
        "https://huggingface.co/mradermacher/gemma-3-1b-pt-GGUF/resolve/main/gemma-3-1b-pt.Q4_K_M.gguf",
        "caf1c278f8a8ba1e4605af68b6c17c91a18bf315b38bd52efc542d009d19dd57", 806_056_864),
    "gemma-3-270m-q8_0.gguf": (
        "https://huggingface.co/ggml-org/gemma-3-270m-GGUF/resolve/main/gemma-3-270m-Q8_0.gguf",
        "e00cf79514204dfe2f4d6943f277ffea7fd8a4c8e955b4b7a869cfc157694881", 291_543_744),
}

Progress = Callable[[str, int, int], None]  # (что качаем, скачано байт, всего байт)


def installed(model_file: str) -> bool:
    return L.SERVER_EXE.exists() and (L.MODELS_DIR / model_file).exists()


def download_size(model_file: str) -> int:
    """Сколько байт осталось скачать."""
    n = 0 if L.SERVER_EXE.exists() else LLAMA_ZIP[2]
    if not (L.MODELS_DIR / model_file).exists():
        n += MODELS[model_file][2]
    return n


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


class NetError(IOError):
    """Нет связи или сервер отказал: скачанное осталось на диске, повтор продолжит с места."""


class DamagedError(IOError):
    """Размер полный, а sha256 не сошлась: файл удалён, качать заново."""


def _size(p: Path) -> int:
    return p.stat().st_size if p.exists() else 0


def _fetch_py(url: str, part: Path, size: int, label: str, progress: Progress | None, cancel):
    have = _size(part)
    req = urllib.request.Request(url, headers={"User-Agent": "halfword-setup"})
    if have:
        req.add_header("Range", f"bytes={have}-")
    with urllib.request.urlopen(req, timeout=60) as r:
        if have and r.status != 206:  # сервер не умеет продолжать — качаем заново
            have = 0
        with open(part, "ab" if have else "wb") as f:
            while True:
                if cancel and cancel():
                    raise InterruptedError("загрузка отменена")
                chunk = r.read(1 << 20)
                if not chunk:
                    break
                f.write(chunk)
                have += len(chunk)
                if progress:
                    progress(label, have, size)


def _curl_cmd(url: str, part: Path) -> list[str] | None:
    """curl.exe из Windows берёт сертификаты у системы: выручает, когда проверка в Python не прошла (D-052)."""
    exe = shutil.which("curl.exe")
    return [exe, "-sSfL", "--connect-timeout", "30", "--speed-limit", "1", "--speed-time", "60",
            "-C", "-", "-o", str(part), url] if exe else None


def _fetch_curl(url: str, part: Path, size: int, label: str, progress: Progress | None, cancel):
    cmd = _curl_cmd(url, part)
    if not cmd:
        raise NetError("нет curl.exe")
    p = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, creationflags=0x08000000)
    try:
        while True:
            try:
                p.wait(0.3)
                break
            except subprocess.TimeoutExpired:
                if cancel and cancel():
                    raise InterruptedError("загрузка отменена")
                if progress:
                    progress(label, min(_size(part), size), size)
        err = p.stderr.read().decode("utf-8", "replace").strip()
    finally:
        if p.poll() is None:
            p.kill()
            p.wait()
        p.stderr.close()
    if p.returncode == 33:  # сервер не умеет продолжать
        part.unlink(missing_ok=True)
    if p.returncode:
        raise NetError(err or f"curl: код {p.returncode}")
    if progress:
        progress(label, min(_size(part), size), size)


def _download(url: str, sha: str, size: int, dest: Path, label: str, progress: Progress | None,
              cancel: Callable[[], bool] | None = None):
    """Скачать в dest с проверкой sha256. Обрыв — до RETRIES попыток с места; не вышло — NetError, .part остаётся."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    if _size(part) > size:
        part.unlink()
    free = shutil.disk_usage(dest.parent).free
    if free < size - _size(part) + (50 << 20):
        raise IOError(f"мало места на диске {dest.anchor}: нужно {(size - _size(part)) / 1e6:.0f} МБ, "
                      f"свободно {free / 1e6:.0f}")
    err = ""
    fetch, idle = _fetch_py, 0
    while _size(part) < size and idle < RETRIES:
        before = _size(part)
        try:
            fetch(url, part, size, label, progress, cancel)
        except InterruptedError:
            raise
        except PermissionError:
            raise
        except (OSError, http.client.HTTPException) as e:  # URLError и обрыв соединения — тоже OSError
            err = str(getattr(e, "reason", "") or e)
            log.info("%s: %s (%s)", label, err, fetch.__name__)
        if _size(part) <= before:  # не сдвинулись: другой способ, потом пауза
            fetch = _fetch_curl if fetch is _fetch_py else _fetch_py
            idle += 1
            if idle > 1:
                time.sleep(RETRY_PAUSE_S)
        else:
            idle = 0
    if _size(part) < size:
        host = urllib.parse.urlsplit(url).hostname or url
        raise NetError(f"не удалось скачать с {host}, проверьте интернет и повторите: загрузка продолжится "
                       f"с места ({_size(part) / 1e6:.0f} из {size / 1e6:.0f} МБ). Причина: {err or 'обрыв'}")
    if _size(part) != size or _sha256(part) != sha:
        part.unlink()
        raise DamagedError(f"{dest.name}: файл повреждён при загрузке, попробуйте ещё раз")
    part.replace(dest)


def install(model_file: str = "gemma-3-1b-pt-q4_k_m.gguf", progress: Progress | None = None,
            cancel: Callable[[], bool] | None = None):
    """Скачать то, чего не хватает. Повторный вызов после обрыва продолжает загрузку."""
    if model_file not in MODELS:
        raise ValueError(f"неизвестная модель {model_file}; доступны: {', '.join(MODELS)}")
    if not L.SERVER_EXE.exists():
        url, sha, size = LLAMA_ZIP
        zpath = L.LLM_DIR / "llama.cpp.zip"
        _download(url, sha, size, zpath, "llama.cpp", progress, cancel)
        tmp = L.LLM_DIR / "bin.tmp"
        shutil.rmtree(tmp, ignore_errors=True)
        with zipfile.ZipFile(zpath) as z:
            z.extractall(tmp)
        found = next(tmp.rglob("llama-server.exe"), None)
        if not found:
            raise IOError("в архиве llama.cpp нет llama-server.exe")
        shutil.rmtree(L.SERVER_EXE.parent, ignore_errors=True)
        found.parent.replace(L.SERVER_EXE.parent)
        shutil.rmtree(tmp, ignore_errors=True)
        zpath.unlink()
    dest = L.MODELS_DIR / model_file
    if not dest.exists():
        url, sha, size = MODELS[model_file]
        _download(url, sha, size, dest, model_file, progress, cancel)
