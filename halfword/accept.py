"""Поправка стенда на живую принимаемость (D-062): какую долю верных подсказок человек на самом деле принимает Tab.

Стенд (evaluate.simulate) считает, что верную подсказку принимают всегда, это потолок. Вживую верную подсказку
часто допечатывают руками (не заметил, на быстром наборе), и чем она короче, тем чаще. Кривая "длина подсказки ->
доля принятых" берётся из журнала подсказок (data/usage.jsonl, только числа) или, если его нет, из DEFAULT.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

from . import config as C

# T-120: цена непринятого показа в нажатиях (взгляд на плашку и решение "не беру"). Не мерили: по литературе
# сдвиг взгляда около 200 мс (WSTypist, arXiv 2602.06489), медиана паузы между нажатиями в журнале около 200 мс,
# но на быстром наборе на плашку часто не смотрят. 0.5 — середина; чувствительность: HALFWORD_GLANCE=0.25 / 1.
GLANCE = float(__import__("os").environ.get("HALFWORD_GLANCE", "0.5"))
MIN_N = 80      # меньше верных подсказок данной длины: объединяем с соседними
DAYS = 60
# Кривая по журналу разработчика на 05.12.2026 (60 дней); ключ 9 = 9 и длиннее
DEFAULT = {3: 0.136, 4: 0.177, 5: 0.31, 6: 0.405, 7: 0.581, 8: 0.595, 9: 0.74}
TOP = 9


def fit(rows: list[dict]) -> dict[int, float]:
    """Строки журнала -> {длина: доля принятых среди верных n-граммных подсказок}."""
    n = {k: 0 for k in range(3, TOP + 1)}
    a = dict(n)
    for r in rows:
        if r.get("src") != "ngram":
            continue
        if not (r.get("out") in ("accepted", "partial") or r.get("match", 0) >= r.get("chars", 1)):
            continue
        k = min(max(r.get("chars", 0), 0), TOP)
        if k < 3:
            continue
        n[k] += 1
        a[k] += r.get("out") in ("accepted", "partial")
    out, ks = {}, list(range(3, TOP + 1))
    for k in ks:   # мало данных: окно соседних длин, пока не наберётся MIN_N
        lo = hi = k
        while sum(n[j] for j in range(lo, hi + 1)) < MIN_N and (lo > 3 or hi < TOP):
            lo, hi = max(3, lo - 1), min(TOP, hi + 1)
        nn = sum(n[j] for j in range(lo, hi + 1))
        out[k] = round(sum(a[j] for j in range(lo, hi + 1)) / nn, 3) if nn else DEFAULT[k]
    return out


def load(path: Path | None = None, days: int = DAYS) -> tuple[dict[int, float], str]:
    """-> (кривая, откуда взята)."""
    path = path or C.USAGE_FILE
    since = time.time() - days * 86400
    rows = []
    for p in (path.with_name(path.stem + ".1" + path.suffix), path):
        if p.exists():
            with p.open(encoding="utf-8") as f:
                for ln in f:
                    try:
                        r = json.loads(ln)
                    except ValueError:
                        continue
                    if r.get("t", 0) >= since:
                        rows.append(r)
    good = sum(1 for r in rows if r.get("src") == "ngram")
    if good < 500:
        return dict(DEFAULT), "по умолчанию"
    return fit(rows), f"журнал {days} дн."


_CURVE: dict[int, float] | None = None


def prob(insert_len: int, min_insert: int = 3) -> float:
    """Доля принятых для верной подсказки длиной insert_len (короче min_insert программа не показывает)."""
    global _CURVE
    if insert_len < min_insert:
        return 0.0
    if _CURVE is None:
        _CURVE = load()[0]
    return _CURVE[min(max(insert_len, 3), TOP)]
