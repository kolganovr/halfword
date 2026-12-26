"""Языковая модель на уровне слов (T-086, T-122, D-061): признаки сети для решающей модели.

Сеть (GRU, 1 слой, словарь 50 тыс. слов) учится в Colab на открытых корпусах (tools/lm_colab), веса переводятся
в формат HWL1 (tools/export_lm.py) и считаются модулем на Rust (native/hwlm, hwlm.dll через ctypes): numpy и torch
программе не нужны. Нет dll или весов — признаков сети нет, решающая модель работает по-старому (30 признаков).
Слова режутся так же, как в обучении сети и в model.py: нижний регистр, числа в <num>, <s> в начале предложения.
"""
from __future__ import annotations

import ctypes
import logging
import math
import os
import re
import zlib
from pathlib import Path

log = logging.getLogger("halfword.lm")

HOME = Path(os.environ.get("USERPROFILE", str(Path.home()))) / ".halfword"
DLL = HOME / "hwlm.dll"
WEIGHTS = HOME / "lm_t.hwl"  # tiny (D-063): экономия как у small (lm_s.hwl, lm-1), весов вдвое меньше

# как model.WORD_RE / SENT_SPLIT_RE (проверяет tests/test_lm.py); импорт из model здесь дал бы цикл
WORD_CH = r"0-9A-Za-zÀ-ÿА-Яа-яЁё"
_LOCAL = rf"[{WORD_CH}_+-]+(?:\.[{WORD_CH}_+-]+)*@"
EMAIL_RE = re.compile(rf"{_LOCAL}[{WORD_CH}-]+(?:\.[{WORD_CH}-]+)+")  # адрес почты — одно слово
WORD_RE = re.compile(rf"{EMAIL_RE.pattern}|[{WORD_CH}]+(?:[-'’][{WORD_CH}]+)*")
SENT_SPLIT_RE = re.compile(r"[.!?…\n;:]+")
BOS, NUM = "<s>", "<num>"
CTX = 24        # слов контекста: 24 и 48 дают одно и то же (замер)
WMAX, WMIN, ANCHOR = 36, 12, 8  # окно скачками: см. window()
NORM = 4096     # нормировка вероятности по самым частым словам (точная по 50 тыс. стоит ~2 мс на слово)
NCOL = 4        # признаков сети на вариант
UNK_LP = -25.0  # логарифм вероятности слова не из словаря сети
MAXC = 256


def doc_words(text: str) -> list[str]:
    out: list[str] = []
    if "@" in text:  # точки адреса почты предложение не делят
        text = EMAIL_RE.sub(lambda m: m.group(0).replace(".", "\x00"), text)
    for sent in SENT_SPLIT_RE.split(text):
        toks = [t.replace("\x00", ".") for t in WORD_RE.findall(sent.replace("\x00", "."))
                if len(t) <= 30]
        if toks:
            out.append(BOS)
            out.extend(NUM if t.isdigit() else t.lower() for t in toks)
    return out


def context(text: str, pre: str, ss: bool) -> list[str]:
    """Слова строки до текущего слова (последние CTX)."""
    line = text[text.rfind("\n") + 1:][-400:]
    if pre and line.lower().endswith(pre.lower()):
        line = line[:-len(pre)]
    toks = doc_words(line)
    if ss or not toks:
        if not toks or toks[-1] != BOS:
            toks.append(BOS)
    return window(toks)


def window(toks: list[str]) -> list[str]:
    """Последние слова строки, но окно сдвигается скачками, а не на каждом слове: начало — самое раннее слово-якорь
    (начало предложения или слово с crc32 % ANCHOR == 0) среди позиций [n-WMAX, n-WMIN]; якоря нет — последние CTX.
    Якорь зависит только от самого слова, поэтому пока он в окне, начало окна не меняется ни при новых словах в конце,
    ни когда буфер обрезается спереди: сеть досчитывает одно слово вместо пересчёта всего окна."""
    n = len(toks)
    if n <= CTX:
        return toks
    for p in range(max(0, n - WMAX), n - WMIN + 1):
        t = toks[p]
        if t == BOS or zlib.crc32(t.encode("utf-8")) % ANCHOR == 0:
            return toks[p:]
    return toks[-CTX:]


class Trees:
    """Отдельный набор деревьев, который считает тот же модуль: оценка строк признаков (модуль mod — массивы)."""

    def __init__(self, lib, mod):
        n = len(mod.FEAT)
        self.lib, self.ncol = lib, mod.NCOL
        self.t = lib.hwlm_trees_new(
            n, (ctypes.c_uint32 * n)(*mod.FEAT), (ctypes.c_double * n)(*mod.THR), (ctypes.c_int32 * n)(*mod.LEFT),
            (ctypes.c_int32 * n)(*mod.RIGHT), len(mod.VAL), (ctypes.c_double * len(mod.VAL))(*mod.VAL),
            len(mod.ROOTS), (ctypes.c_int32 * len(mod.ROOTS))(*mod.ROOTS), self.ncol)
        if not self.t:
            raise OSError("hwlm: деревья не прошли проверку")
        self.xbuf = (ctypes.c_double * (MAXC * self.ncol))()
        self.obuf = (ctypes.c_double * MAXC)()

    def score(self, X: list[list[float]]) -> list[float]:
        n, nc = min(len(X), MAXC), self.ncol
        for i in range(n):
            self.xbuf[i * nc:(i + 1) * nc] = X[i]
        if self.lib.hwlm_trees_score(self.t, self.xbuf, n, nc, self.obuf) != 0:
            raise OSError("hwlm_trees_score")
        return self.obuf[:n]

    def close(self):
        if self.t:
            self.lib.hwlm_trees_free(self.t)
            self.t = None

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass


class LM:
    def __init__(self, dll: Path = DLL, weights: Path = WEIGHTS, norm: int = NORM, trees: bool = True):
        self.lib = ctypes.CDLL(str(dll))
        f = self.lib
        f.hwlm_trees_new.restype = ctypes.c_void_p
        f.hwlm_trees_new.argtypes = [ctypes.c_size_t, ctypes.POINTER(ctypes.c_uint32), ctypes.POINTER(ctypes.c_double),
                                     ctypes.POINTER(ctypes.c_int32), ctypes.POINTER(ctypes.c_int32), ctypes.c_size_t,
                                     ctypes.POINTER(ctypes.c_double), ctypes.c_size_t, ctypes.POINTER(ctypes.c_int32),
                                     ctypes.c_size_t]
        f.hwlm_trees_free.argtypes = [ctypes.c_void_p]
        f.hwlm_trees_score.restype = ctypes.c_int
        f.hwlm_trees_score.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_double), ctypes.c_size_t, ctypes.c_size_t,
                                       ctypes.POINTER(ctypes.c_double)]
        self.t = None
        self.h = None
        self._fresh = None
        f.hwlm_load.restype = ctypes.c_void_p
        f.hwlm_load.argtypes = [ctypes.c_char_p, ctypes.c_size_t]
        f.hwlm_free.argtypes = [ctypes.c_void_p]
        f.hwlm_score.restype = ctypes.c_int
        f.hwlm_score.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_size_t, ctypes.c_char_p, ctypes.c_size_t,
                                 ctypes.c_int, ctypes.POINTER(ctypes.c_float), ctypes.c_size_t]
        p = str(weights).encode("utf-8")
        self.h = f.hwlm_load(p, len(p))
        if not self.h:
            raise OSError(f"hwlm: не загрузились веса {weights}")
        self.norm = int(norm)
        self.buf = (ctypes.c_float * MAXC)()
        self.ncol = 0
        if trees:
            from . import rerank_trees_lm as T
            self.set_trees(T.FEAT, T.THR, T.LEFT, T.RIGHT, T.VAL, T.ROOTS, T.NCOL)

    def set_trees(self, feat, thr, left, right, val, roots, ncol):
        """Деревья решающей модели (rerank_trees_lm.py) — их считает тот же модуль."""
        n = len(feat)
        a = (ctypes.c_uint32 * n)(*feat)
        b = (ctypes.c_double * n)(*thr)
        lf = (ctypes.c_int32 * n)(*left)
        rt = (ctypes.c_int32 * n)(*right)
        v = (ctypes.c_double * len(val))(*val)
        r = (ctypes.c_int32 * len(roots))(*roots)
        t = self.lib.hwlm_trees_new(n, a, b, lf, rt, len(val), v, len(roots), r, ncol)
        if not t:
            raise OSError("hwlm: деревья не прошли проверку")
        if self.t:
            self.lib.hwlm_trees_free(self.t)
        self.t, self.ncol = t, ncol
        self.xbuf = (ctypes.c_double * (MAXC * ncol))()
        self.obuf = (ctypes.c_double * MAXC)()

    def load_fresh(self):
        """Деревья новой установки (rerank_trees_fresh.py): файл 400 КБ, читать заранее, а не на первом нажатии."""
        if self._fresh is None:
            from . import rerank_trees_fresh as T
            self._fresh = Trees(self.lib, T)

    def fresh_score(self, X: list[list[float]]) -> list[float]:
        """Логиты деревьев новой установки."""
        self.load_fresh()
        return self._fresh.score(X)

    def score(self, X: list[list[float]]) -> list[float]:
        """Логиты решающей модели для строк признаков (по ncol чисел)."""
        n = min(len(X), MAXC)
        nc = self.ncol
        xb = self.xbuf
        for i in range(n):
            xb[i * nc:(i + 1) * nc] = X[i]
        if self.lib.hwlm_trees_score(self.t, xb, n, nc, self.obuf) != 0:
            raise OSError("hwlm_trees_score")
        return self.obuf[:n]

    def close(self):
        if self._fresh is not None:
            self._fresh.close()
            self._fresh = None
        if self.h:
            self.lib.hwlm_free(self.h)
            self.h = None
        if self.t:
            self.lib.hwlm_trees_free(self.t)
            self.t = None

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass

    def logp(self, ctx: list[str], words: list[str]) -> list[float]:
        words = words[:MAXC]
        c = "\n".join(ctx).encode("utf-8")
        w = "\n".join(words).encode("utf-8")
        n = self.lib.hwlm_score(self.h, c, len(c), w, len(w), self.norm, self.buf, MAXC)
        if n != len(words):
            raise OSError("hwlm_score")
        b = self.buf
        return [UNK_LP if math.isnan(b[i]) else b[i] for i in range(n)]

    def cols(self, text: str, pre: str, ss: bool, words: list[str]) -> list[list[float]]:
        """Для каждого варианта: логарифм вероятности, 1/(место среди вариантов по сети), отставание от лучшего,
        флаг "нет в словаре сети"."""
        v = self.logp(context(text, pre, ss), words)
        mx = max(v)
        order = sorted(range(len(v)), key=lambda i: -v[i])
        rank = [0] * len(v)
        for r, i in enumerate(order):
            rank[i] = r
        return [[x, 1.0 / (rank[j] + 1), x - mx, 1.0 if x == UNK_LP else 0.0] for j, x in enumerate(v)]


_loaded: dict = {}


def load(dll: Path = DLL, weights: Path = WEIGHTS) -> LM | None:
    """Модель с деревьями или None (нет файлов, не загрузилась). Загружается один раз на процесс."""
    key = (str(dll), str(weights))
    if key in _loaded:
        return _loaded[key]
    m = None
    if Path(dll).exists() and Path(weights).exists():
        try:
            m = LM(dll, weights)
            log.info("языковая модель: %s", weights)
        except Exception as e:
            log.warning("языковая модель не загрузилась: %s", e)
    _loaded[key] = m
    return m
