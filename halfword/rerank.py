"""Решающая модель поверх кандидатов (T-086, D-060).

Подсказку по-прежнему считают свои n-граммы, общая модель и словарь. Затем решающая модель смотрит на объединённый
пул их вариантов (до 10 от каждого источника) и по 30 числовым признакам оценивает, какое слово наберут дальше:
показывает уверенный вариант там, где пороги молчат, и заменяет показанное слово, если другое заметно вероятнее.

Модель — градиентный бустинг (150 деревьев по 15 листьев), обучен на стенде (tools/rerank_research, LightGBM только
для обучения) и сохранён в rerank_trees.py как обычный код на Python: numpy и lightgbm программе не нужны.
Признаки — только числа (вероятности, места, счётчики), слов в модели нет.

С языковой моделью (T-122, lm.py: модуль на Rust и веса сети) к 30 признакам добавляются 4 от сети, а варианты
оценивают другие деревья (rerank_trees_lm.py), их тоже считает модуль. Нет модуля — всё как раньше.

Новая установка без своих текстов (T-199): прежние деревья учились при большой своей модели и у нового пользователя
завышают уверенность, поэтому решают другие (rerank_trees_fresh.py, ещё 5 признаков, fresh_cols), и решают всё сами:
показывать ли и какое слово (Predictor._fresh_pick).
"""
from __future__ import annotations

import math
import re
from collections import deque

WORD_RE = re.compile(r"[^\W\d_]+")
LEVELS = ("tri", "uni", "stem", "lex", "pub")  # уровни, поверх которых решает модель
K = 10    # вариантов от каждого источника
NF = 30   # признаков на вариант


def load_score():
    """Функция оценки варианта (список признаков → логит) или None, если файла с деревьями нет."""
    try:
        from .rerank_trees import score
    except ImportError:
        return None
    return score


class History:
    """Последние набранные слова (только в памяти): сколько раз и как давно слово писали."""

    def __init__(self, n: int = 200):
        self.n = n
        self.q: deque = deque()
        self.total = 0
        self.cnt: dict[str, int] = {}
        self.last: dict[str, int] = {}

    def add(self, w: str):
        self.q.append(w)
        self.total += 1
        self.cnt[w] = self.cnt.get(w, 0) + 1
        self.last[w] = self.total
        if len(self.q) > self.n:
            old = self.q.popleft()
            c = self.cnt[old] - 1
            if c:
                self.cnt[old] = c
            else:
                del self.cnt[old], self.last[old]


def fresh_cols(p, pre: str, s) -> list[float]:
    """5 признаков для деревьев новой установки (T-199), одинаковых у всех вариантов: сколько слов с этим началом знают
    своя и общая модель, сколько набрано всего, длина начала, уверенность обычной логики."""
    low = pre.lower()
    return [math.log1p(p._user_entry(low, 0)[0]), math.log1p(p.pub._user_entry(low, 0)[0]),
            math.log1p(p._user_entry("", 0)[0]), float(len(low)), s.confidence if s is not None else 0.0]


def features(p, text: str, c2: str, c1: str, pre: str, ss: bool, s) -> tuple[list[str], list[list[float]]]:
    """→ (слова пула, признаки каждого). p — Predictor, s — подсказка обычной логики или None."""
    low = pre.lower()
    own, so, so3 = p._cand_dist(c2, c1, pre)
    if p.pub is not None:
        pub, sp, sp3 = p.pub._cand_dist(c2, c1, pre)
    else:
        pub, sp, sp3 = [], {}, {}
    lexl = p._lex_list(pre)
    words: list[str] = []
    seen: dict[str, int] = {}
    for lst in (own, pub, lexl):
        for w, _ in lst:
            if w not in seen and w != low and not w.startswith("<"):
                seen[w] = len(words)
                words.append(w)
    if not words:
        return words, []
    X = [[0.0] * NF for _ in words]
    for col, lst in ((0, own), (4, pub), (8, lexl)):
        if not lst:
            continue
        top = lst[0][1]
        for r, (w, pr) in enumerate(lst):
            j = seen.get(w)
            if j is None:
                continue
            x = X[j]
            x[col] = pr
            x[col + 1] = 1.0 / (r + 1)
            x[col + 2] = 1.0
            x[col + 3] = pr / top if top > 0 else 0.0
    bu, uu = p.base.uni, p.user.uni
    line = text[text.rfind("\n") + 1:][-400:].lower()
    lw = WORD_RE.findall(line)
    recent = set(lw)
    comp = lw[:-1] if (pre and lw and line.endswith(lw[-1])) else lw
    back = set(comp[-5:-2])
    sw = s.word.lower() if s is not None and s.level in LEVELS and not s.replace else None
    stem = s is not None and s.level == "stem"
    plen = len(pre)
    pcol = 18 + min(plen, 4)
    h = p.rr_hist
    hc, hl, ht = h.cnt, h.last, h.total
    log1p = math.log1p
    for j, w in enumerate(words):
        x = X[j]
        x[12] = log1p(so.get(w, 0))
        x[13] = log1p(so3.get(w, 0))
        x[14] = log1p(sp.get(w, 0))
        x[15] = log1p(sp3.get(w, 0))
        x[16] = log1p(uu.get(w, 0))
        x[17] = log1p(bu.get(w, 0) or 0)
        x[pcol] = 1.0
        x[23] = (len(w) - plen) / 8.0
        if sw is not None and (w == sw or (stem and w.startswith(sw))):
            x[24] = 1.0
        if w in recent:
            x[25] = 1.0
        if ss:
            x[26] = 1.0
        if w in back:
            x[27] = 1.0
        n = hc.get(w)
        if n:
            x[28] = log1p(n)
            x[29] = 1.0 / (2 + ht - hl[w])
    lm = getattr(p, "lm", None)
    if lm is not None:  # T-122: 4 признака языковой модели (lm.py), столбцы 30-33
        for x, a in zip(X, lm.cols(text, pre, ss, words)):
            x.extend(a)
    return words, X
