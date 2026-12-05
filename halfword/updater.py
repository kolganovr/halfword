"""Обновление Halfword из git (T-088): проверка раз в сутки, обновление само или по кнопке, откат при сбое.

Код берётся из ветки stable репозитория (её двигают на проверенный коммит main), а не из main: случайный пуш
не доходит до пользователей. Обновление — fast-forward на origin/stable; data/ и .venv в git не входят и не
трогаются. Если новая версия не импортируется или не ставятся библиотеки — git reset на прежний коммит.
После обновления программа перезапускается через «halfword relaunch»: он ждёт выхода старого процесса,
запускает новый и, если тот упал в первые секунды, возвращает прежний коммит и запускает его.

Рабочую копию разработчика не трогаем: свои правки в коде, локальные коммиты сверх stable или чужая ветка —
обновление не предлагается (состояние dev).

Общая модель (T-092) не в git (53 МБ навсегда раздули бы историю): лежит файлом в релизе GitHub,
скачивается при проверке, если её нет, и один раз включается.
"""
from __future__ import annotations

import ctypes
import json
import logging
import os
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable

from . import config as C

log = logging.getLogger("halfword.update")

REPO = Path(__file__).resolve().parents[1]
REMOTE_URL = "https://github.com/kolganovr/halfword.git"
STATE_FILE = C.DATA_DIR / "update.json"
NO_WINDOW = 0x08000000           # CREATE_NO_WINDOW
DETACHED = 0x00000008 | 0x00000200  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
IDLE_BEFORE_RESTART_S = 120      # автообновление ждёт, пока столько не печатали
VERIFY_S = 40                    # новая версия упала раньше — откат
SMOKE = ("-X", "utf8", "-c", "import halfword.app, halfword.panel, halfword.updater")

# общая модель: (адрес, sha256, размер); файл — тот же, что ищет config.pub_model_path
PUB_TAG = "pub-model-1"
# ужатая (D-058: слова от 20 вхождений, пары от 25, тройки от 25): +26 МБ памяти вместо +53 при той же экономии;
# полная pub_model.hwc остаётся в том же релизе, её берёт тот, кто указал путь в настройке pub_model
PUB_FILE = (f"https://github.com/kolganovr/halfword/releases/download/{PUB_TAG}/pub_model_s.hwc",
            "1c6e88853bda30361f3bce1c7433a0a6130fc6dcb9c560ff93699f729f1f630c", 25_085_988)


# языковая модель (T-122): модуль на Rust и веса сети; файлы — те, что ищет lm.load (%USERPROFILE%/.halfword)
LM_TAG = "lm-2"  # lm-2: сеть tiny вместо small (D-063), деревья rerank_trees_lm.py под неё
LM_FILES = (
    (f"https://github.com/kolganovr/halfword/releases/download/{LM_TAG}/hwlm.dll", "505095e1d1c5bdf149d5014b875c53c20bbb9282330b9104a6ac50f7807a25bc", 273_408, "hwlm.dll"),
    (f"https://github.com/kolganovr/halfword/releases/download/{LM_TAG}/lm_t.hwl", "4778e3967bfe6920aa420d3a926a9eb18eaabe90f9cd6653ffd5c5f13575cb84", 7_511_563, "lm_t.hwl"),
)


class UpdateError(Exception):
    pass


def last_slot(now: datetime, hour: int) -> datetime:
    """Последний момент «пора проверять»: сегодня в hour:00, если уже прошло, иначе вчера."""
    slot = now.replace(hour=hour, minute=0, second=0, microsecond=0)
    return slot if now >= slot else slot - timedelta(days=1)


def check_due(now: datetime, last_check: float, hour: int) -> bool:
    """Проверка в hour:00 по часам ноутбука; был выключен — при первом запуске после."""
    return last_check < last_slot(now, hour).timestamp()


def venv_python(windowed: bool = False) -> str:
    """python.exe (или pythonw.exe) того же окружения, в котором запущены."""
    exe = Path(sys.executable)
    name = "pythonw.exe" if windowed else "python.exe"
    cand = exe.with_name(name)
    return str(cand if cand.exists() else exe)


class Git:
    def __init__(self, repo: Path = REPO):
        self.repo = Path(repo)

    def run(self, *args: str, timeout: float = 120, check: bool = True) -> str:
        try:
            r = subprocess.run(["git", "-C", str(self.repo), *args], capture_output=True, text=True,
                               encoding="utf-8", errors="replace", timeout=timeout, creationflags=NO_WINDOW,
                               env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
        except FileNotFoundError:
            raise UpdateError("не найден Git: установите его (winget install -e --id Git.Git)")
        except subprocess.TimeoutExpired:
            raise UpdateError(f"git {args[0]}: нет ответа {timeout:.0f} с")
        if check and r.returncode:
            msg = (r.stderr or r.stdout).strip().splitlines()
            raise UpdateError(f"git {args[0]}: {msg[-1] if msg else 'код ' + str(r.returncode)}")
        return r.stdout.strip() if r.returncode == 0 else ""

    def ok(self, *args: str) -> bool:
        try:
            subprocess.run(["git", "-C", str(self.repo), *args], capture_output=True, timeout=30,
                           creationflags=NO_WINDOW, check=True)
            return True
        except (OSError, subprocess.SubprocessError):
            return False


class Updater:
    """Состояние и действия обновления. Методы check/apply блокируют (сеть, pip) — звать из потока."""

    def __init__(self, cfg_get: Callable[[], "C.Config"], repo: Path = REPO, state_file: Path | None = None,
                 smoke: tuple | None = None, pip: bool = True):
        self.cfg_get = cfg_get
        self.git = Git(repo)
        self.repo = Path(repo)
        self.state_file = Path(state_file or STATE_FILE)
        self.smoke = SMOKE if smoke is None else smoke
        self.pip = pip
        self.lock = threading.Lock()
        self.busy = ""           # checking | updating | pub — что идёт сейчас
        self.state = self._load()

    # --- файл состояния ---
    def _load(self) -> dict:
        try:
            d = json.loads(self.state_file.read_text(encoding="utf-8"))
            return d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            return {}

    def save(self):
        try:
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.state, ensure_ascii=False, indent=1), encoding="utf-8")
            os.replace(tmp, self.state_file)
        except OSError:
            log.exception("не записал %s", self.state_file)

    @property
    def branch(self) -> str:
        return getattr(self.cfg_get(), "update_branch", "stable") or "stable"

    def due(self, now: datetime | None = None) -> bool:
        return check_due(now or datetime.now(), float(self.state.get("last_check") or 0),
                         int(getattr(self.cfg_get(), "update_hour", 12)))

    # --- проверка ---
    def _adopt(self):
        """Установка из ZIP (без .git): сделать её рабочей копией, не трогая файлы до обновления."""
        if (self.repo / ".git").exists():
            if not self.git.run("remote", check=False):
                self.git.run("remote", "add", "origin", REMOTE_URL)
            return
        self.git.run("init", "-q")
        self.git.run("remote", "add", "origin", REMOTE_URL)

    def _fetch(self):
        self.git.run("fetch", "-q", "origin", f"+refs/heads/{self.branch}:refs/remotes/origin/{self.branch}",
                     timeout=180)

    def _local(self) -> dict:
        """Что у нас: коммит (None — ZIP без истории), ветка, свои правки."""
        head = self.git.run("rev-parse", "-q", "--verify", "HEAD^{commit}", check=False) or None
        br = self.git.run("rev-parse", "--abbrev-ref", "HEAD", check=False) if head else ""
        dirty = bool(head and self.git.run("status", "--porcelain", "--untracked-files=no", check=False))
        return {"head": head, "branch": br, "dirty": dirty}

    def _plan(self) -> dict:
        """После fetch: есть ли что ставить и можно ли. kind: none | available | dev."""
        remote = self.git.run("rev-parse", f"origin/{self.branch}")
        loc = self._local()
        info = {"remote": remote, **loc}
        if loc["head"] is None:
            return {**info, "kind": "available", "count": None}   # ZIP: истории нет, ставим ветку целиком
        if loc["head"] == remote or self.git.ok("merge-base", "--is-ancestor", remote, loc["head"]):
            return {**info, "kind": "none"}
        if loc["branch"] not in (self.branch, "main", "master", "HEAD"):
            return {**info, "kind": "dev", "why": f"рабочая ветка {loc['branch']}"}
        if not self.git.ok("merge-base", "--is-ancestor", loc["head"], remote):
            return {**info, "kind": "dev", "why": "свои коммиты сверх версии на GitHub"}
        if loc["dirty"]:
            return {**info, "kind": "dev", "why": "в папке программы есть свои правки кода"}
        n = self.git.run("rev-list", "--count", f"{loc['head']}..{remote}", check=False)
        return {**info, "kind": "available", "count": int(n) if n.isdigit() else None}

    def check(self) -> dict:
        """git fetch и сравнение. Пишет state: last_check, available | None, dev, error."""
        with self.lock:
            if self.busy:
                return self.state
            self.busy = "checking"
        try:
            self._adopt()
            self._fetch()
            p = self._plan()
            avail = None
            if p["kind"] == "available":
                r = p["remote"]
                avail = {"commit": r[:7], "full": r, "count": p["count"],
                         "date": self.git.run("log", "-1", "--format=%cs", r, check=False),
                         "subject": self.git.run("log", "-1", "--format=%s", r, check=False)}
            self.state.update(last_check=time.time(), available=avail, error=None,
                              dev=p.get("why") if p["kind"] == "dev" else None)
            log.info("проверка обновления: %s", p["kind"] + (f" ({p.get('why')})" if p.get("why") else ""))
        except UpdateError as e:
            self.state.update(last_check=time.time(), error=str(e))
            log.warning("проверка обновления: %s", e)
        finally:
            self.busy = ""
            self.save()
        return self.state

    # --- обновление ---
    def _pip(self, req_before: bytes | None):
        req = self.repo / "requirements.txt"
        now = req.read_bytes() if req.exists() else None
        if not self.pip or now is None or now == req_before:
            return
        log.info("requirements.txt изменился — ставлю библиотеки")
        r = subprocess.run([venv_python(), "-m", "pip", "install", "--disable-pip-version-check", "-q", "-r", str(req)],
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=900,
                           cwd=self.repo, creationflags=NO_WINDOW)
        if r.returncode:
            tail = (r.stderr or r.stdout).strip().splitlines()
            raise UpdateError("не поставились библиотеки: " + (tail[-1] if tail else f"код {r.returncode}"))

    def _smoke(self):
        if not self.smoke:
            return
        r = subprocess.run([venv_python(), *self.smoke], capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=120, cwd=self.repo, creationflags=NO_WINDOW)
        if r.returncode:
            tail = (r.stderr or r.stdout).strip().splitlines()
            raise UpdateError("новая версия не запускается: " + (tail[-1] if tail else f"код {r.returncode}"))

    def _switch(self, target: str, loc: dict):
        if loc["head"] is None:  # ZIP: файлы программы заменяем версией из git, удалённые в ней убираем
            self.git.run("checkout", "-q", "-f", "-B", self.branch, target)
            self.git.run("clean", "-q", "-fd", "--", "halfword", "tests")
        elif loc["branch"] == self.branch:
            self.git.run("merge", "-q", "--ff-only", target)
        else:
            self.git.run("checkout", "-q", "-B", self.branch, target)
        self.git.run("branch", "-q", f"--set-upstream-to=origin/{self.branch}", check=False)

    def rollback(self, prev: str | None, req_before: bytes | None = None):
        if not prev:
            return
        log.warning("откат на %s", prev[:7])
        self.git.run("reset", "-q", "--hard", prev)
        try:
            self._pip(req_before)
        except UpdateError as e:
            log.warning("откат библиотек: %s", e)

    def apply(self) -> dict:
        """Поставить origin/stable. Успех — state.pending (перезапуск проверит), ошибка — откат и UpdateError."""
        with self.lock:
            if self.busy:
                raise UpdateError("уже идёт: " + self.busy)
            self.busy = "updating"
        prev = None
        req = self.repo / "requirements.txt"
        req_before = req.read_bytes() if req.exists() else None
        try:
            self._adopt()
            self._fetch()
            p = self._plan()
            if p["kind"] == "dev":
                raise UpdateError("обновление выключено: " + p["why"])
            if p["kind"] == "none":
                self.state.update(available=None)
                return self.state
            prev = p["head"]
            self._switch(p["remote"], p)
            try:
                self._pip(req_before)
                self._smoke()
            except UpdateError:
                if prev:
                    self.rollback(prev, req_before)
                raise
            self.state.update(available=None, error=None, prev=prev, pending=p["remote"],
                              applied_at=time.time(), last_check=time.time(),
                              req_before=req_before.decode("utf-8", "replace") if req_before else None)
            log.info("обновлено: %s → %s", (prev or "zip")[:7], p["remote"][:7])
            return self.state
        except UpdateError as e:
            self.state.update(error=str(e), failed=(self.state.get("available") or {}).get("full"))
            log.warning("обновление не удалось: %s", e)
            raise
        finally:
            self.busy = ""
            self.save()

    # --- общая модель ---
    def need_pub(self) -> bool:
        cfg = self.cfg_get()
        # без своего пути — ждём ужатую, даже если полная уже есть: после загрузки программа перейдёт на неё
        missing = not C.PUB_SMALL.exists() if not cfg.pub_model else not C.pub_model_path(cfg).exists()
        return bool(getattr(cfg, "update_pub", True)) and missing \
            and not self.state.get("pub_failed_at", 0) > time.time() - 86400

    def fetch_pub(self, dest: Path | None = None) -> Path:
        """Скачать общую модель (sha256 сверяется). Сертификат не прошёл в Python (D-052) — через curl.exe."""
        from . import setup_llm as S
        url, sha, size = PUB_FILE
        dest = Path(dest or C.PUB_SMALL)
        with self.lock:
            if self.busy:
                raise UpdateError("уже идёт: " + self.busy)
            self.busy = "pub"
        try:
            try:
                S._download(url, sha, size, dest, "общая модель", None)
            except IOError as e:
                if "повреждён" in str(e) or not shutil.which("curl.exe"):
                    raise
                log.info("загрузка общей модели через curl.exe (%s)", e)
                part = dest.with_name(dest.name + ".part")
                r = subprocess.run(["curl.exe", "-sSfL", "-C", "-", "-o", str(part), url], capture_output=True,
                                   text=True, encoding="utf-8", errors="replace", timeout=1800, creationflags=NO_WINDOW)
                if r.returncode or not part.exists() or part.stat().st_size != size or S._sha256(part) != sha:
                    part.unlink(missing_ok=True)
                    raise IOError("общая модель не скачалась: " + (r.stderr.strip() or "файл повреждён"))
                part.replace(dest)
            self.state.pop("pub_failed_at", None)
            return dest
        except (IOError, OSError) as e:
            self.state["pub_failed_at"] = time.time()
            raise UpdateError(str(e))
        finally:
            self.busy = ""
            self.save()

    # --- языковая модель (T-122) ---
    def need_lm(self) -> bool:
        from . import lm as L
        cfg = self.cfg_get()
        missing = any(not (L.HOME / name).exists() or (L.HOME / name).stat().st_size != size
                      for _, _, size, name in LM_FILES)
        return bool(getattr(cfg, "update_pub", True)) and bool(getattr(cfg, "lm", True)) and missing \
            and not self.state.get("lm_failed_at", 0) > time.time() - 86400

    def fetch_lm(self, home: Path | None = None) -> Path:
        """Скачать hwlm.dll и веса сети (sha256 сверяется), как общую модель; старые веса small (lm_s.hwl) удалить."""
        from . import lm as L
        from . import setup_llm as S
        home = Path(home or L.HOME)
        with self.lock:
            if self.busy:
                raise UpdateError("уже идёт: " + self.busy)
            self.busy = "lm"
        try:
            for url, sha, size, name in LM_FILES:
                dest = home / name
                if dest.exists() and dest.stat().st_size == size and S._sha256(dest) == sha:
                    continue
                try:
                    S._download(url, sha, size, dest, "языковая модель", None)
                except IOError as e:
                    if "повреждён" in str(e) or not shutil.which("curl.exe"):
                        raise
                    part = dest.with_name(dest.name + ".part")
                    r = subprocess.run(["curl.exe", "-sSfL", "-C", "-", "-o", str(part), url], capture_output=True,
                                       text=True, encoding="utf-8", errors="replace", timeout=1800,
                                       creationflags=NO_WINDOW)
                    if r.returncode or not part.exists() or part.stat().st_size != size or S._sha256(part) != sha:
                        part.unlink(missing_ok=True)
                        raise IOError("языковая модель не скачалась: " + (r.stderr.strip() or "файл повреждён"))
                    part.replace(dest)
            (home / "lm_s.hwl").unlink(missing_ok=True)  # lm-1: веса small, с lm-2 не нужны
            self.state.pop("lm_failed_at", None)
            return home
        except (IOError, OSError) as e:
            self.state["lm_failed_at"] = time.time()
            raise UpdateError(str(e))
        finally:
            self.busy = ""
            self.save()

    def started(self, head: str | None) -> dict | None:
        """При запуске программы: ждали эту версию после обновления — запомнить «обновлено» (для уведомления)."""
        pend = self.state.get("pending")
        if not pend:
            return None
        self.state["pending"] = None
        if head and head == pend:
            subj = self.git.run("log", "-1", "--format=%s", head, check=False)
            self.state["updated"] = {"commit": head[:7], "at": time.time(), "subject": subj}
            self.save()
            return self.state["updated"]
        self.save()
        return None

    # --- для панели ---
    def status(self) -> dict:
        s, cfg = self.state, self.cfg_get()
        return {"busy": self.busy, "available": s.get("available"), "error": s.get("error"), "dev": s.get("dev"),
                "last_check": s.get("last_check") or 0, "auto": bool(getattr(cfg, "auto_update", True)),
                "hour": int(getattr(cfg, "update_hour", 12)), "updated": s.get("updated")}


# --- перезапуск ---
def _wait_pid(pid: int, timeout_s: float):
    k32 = ctypes.WinDLL("kernel32")
    k32.OpenProcess.restype = ctypes.c_void_p
    k32.WaitForSingleObject.argtypes = (ctypes.c_void_p, ctypes.c_uint32)
    k32.CloseHandle.argtypes = (ctypes.c_void_p,)
    h = k32.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
    if not h:
        return
    try:
        k32.WaitForSingleObject(h, int(timeout_s * 1000))
    finally:
        k32.CloseHandle(h)


def spawn_relaunch(pid: int, verify: bool, open_panel: bool = False):
    """Отдельный процесс, переживающий нас: дождётся выхода pid и запустит программу заново."""
    args = [venv_python(windowed=True), "-X", "utf8", "-m", "halfword", "relaunch", "--wait", str(pid)]
    if verify:
        args.append("--verify")
    if open_panel:
        args.append("--open")
    subprocess.Popen(args, cwd=REPO, creationflags=DETACHED | NO_WINDOW, close_fds=True)


def _start_app(open_panel: bool = False) -> subprocess.Popen:
    env = {**os.environ, **({"HALFWORD_OPEN_PANEL": "1"} if open_panel else {})}
    return subprocess.Popen([venv_python(windowed=True), "-X", "utf8", "-m", "halfword", "run"], cwd=REPO, env=env,
                            creationflags=DETACHED | NO_WINDOW, close_fds=True)


def relaunch(wait_pid: int, verify: bool, open_panel: bool = False, state_file: Path | None = None):
    """Команда «halfword relaunch»: ждём старый процесс, запускаем новый; упал сразу — откат и снова прежний."""
    from .app import setup_logging
    setup_logging()
    if wait_pid:
        _wait_pid(wait_pid, 60)
    p = _start_app(open_panel)
    if not verify:
        return
    up = Updater(C.Config.load, state_file=state_file)
    st = up.state
    deadline = time.time() + VERIFY_S
    while time.time() < deadline and p.poll() is None:
        time.sleep(0.5)
    code = p.poll()
    new = st.get("pending")
    if code not in (None, 0) and st.get("prev"):
        req = st.get("req_before")
        try:
            up.rollback(st["prev"], req.encode("utf-8") if req else None)
            st.update(error=f"новая версия {str(new)[:7]} упала при запуске (код {code}), вернул прежнюю",
                      pending=None)
        except UpdateError as e:
            st.update(error=f"новая версия упала при запуске, откат не удался: {e}")
        up.save()
        _start_app()
        return
    # запустилась: отметку «обновлено» ставит сама новая версия (Updater.started), файл не трогаем
