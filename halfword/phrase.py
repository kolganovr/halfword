"""Перерешение фразы: когда предложение закрыто знаком, слова выбираются заново с учётом и соседей справа.

Исправитель решает по одному слову на разделителе и видит только слова слева. Здесь для каждого слова берутся
кандидаты (вторые варианты исправителя, соседние настоящие слова, формы того же слова), и луч ищет самую вероятную
фразу целиком. Каждая замена проверяется отдельно: без неё счёт фразы должен быть заметно ниже. Незнакомое слово,
которое исправитель решил оставить, не меняется.
"""
from __future__ import annotations

import re
import time
from functools import lru_cache

from . import autocorrect as AC
from . import morph

END_CHARS = frozenset(".!?…")
TOK_RE = re.compile(r"[^\W\d_]+(?:-[^\W\d_]+)*")
_BEFORE = frozenset("\"'«(—–-,;:")
_AFTER = frozenset(",;:.!?…)\"'»—–-")


@lru_cache(maxsize=20_000)
def forms(word: str) -> tuple[str, ...]:
    """Формы того же слова (pymorphy3) без ё; пусто без словаря."""
    if len(word) < 3 or not morph.available():
        return ()
    out = {f.word.replace("ё", "е") for p in morph._ma().parse(word)[:2] for f in p.lexeme}
    out.discard(word)
    return tuple(sorted(out))


def tokens(text: str) -> list[tuple[int, int, bool]]:
    """Слова последнего предложения: (начало, конец, отдельное ли слово). Кусок адреса, пути или кода не отдельный."""
    cut = max((text.rfind(c) for c in ".!?…\n"), default=-1) + 1
    out = []
    for m in TOK_RE.finditer(text, cut):
        a, b = m.span()
        left, right = text[a - 1:a], text[b:b + 1]
        plain = (not left or a == cut or left.isspace() or left in _BEFORE) and \
                (not right or right.isspace() or right in _AFTER)
        out.append((a, b, plain))
    return out


class _Late(Exception):
    pass


def rescore(corr: AC.Corrector, toks: list[tuple[str, str, bool]], movable=None,
            max_ms: float | None = None) -> list[tuple[int, str, float]]:
    """toks: [(набрано, стоит сейчас, начинает ли предложение)] одного предложения.
    movable(i): можно ли менять слово. → [(номер, новое слово в нижнем регистре, выигрыш)]; не успели за max_ms: []."""
    p = corr.p
    limit = time.perf_counter() + max_ms / 1000 if max_ms else None
    lows = [(t.lower(), o.lower()) for t, o, _s in toks]
    memo: dict = {}

    def prior(ctx: tuple, words: tuple) -> list[float]:
        key = (ctx, words)
        if key not in memo:
            if limit is not None and time.perf_counter() > limit:
                raise _Late
            memo[key] = corr.prior(list(ctx), list(words))
        return memo[key]

    def options(i: int) -> dict[str, float]:
        """{слово: штраф}: цена правок и плата за замену настоящего слова."""
        typed, now, start = toks[i][0], lows[i][1], toks[i][2]
        low = lows[i][0]
        keep = {now: 0.0}
        if (movable is not None and not movable(i)) or not corr.correctable(typed) or "-" in low or " " in now \
                or (typed[:1].isupper() and not start):
            return keep
        known = corr.known(low)
        if not known and now == low:
            return keep      # незнакомое слово исправитель уже решил оставить
        if limit is not None and time.perf_counter() > limit:
            raise _Late
        out = {low: 0.0}
        budget = p.budget_a + p.budget_b * len(low)
        if now != low:
            out[now] = AC._ops(low, now, p)[0]
        more: set[str] = set()
        if known:
            z = corr.zipf_any(low)
            if len(low) >= p.min_len and z < p.real_keep_zipf:
                more |= corr._real_candidates(low)
            elif len(low) < p.min_len and z < p.short_keep_zipf:
                more |= corr._short_candidates(low)
        elif len(low) >= p.min_len:
            ctx = [o for _t, o in lows[max(0, i - 24):i]]
            for _s, w, cost, _k, _pr in corr.rank(low, ctx)[:p.phrase_top]:
                out.setdefault(w, cost)
        more.update(forms(now))
        for w in more:
            if w and w not in out:
                cost, k = AC._ops(low, w, p)
                if cost <= budget and k <= 2:
                    out[w] = cost + (p.phrase_real if known else 0.0)
        return out

    def gain(i: int, w: str, ctx: tuple, pr: float) -> float:
        """Вклад слова в счёт фразы; незнакомое "как набрано" оценивается так же, как в исправителе."""
        if w == lows[i][0] and not corr.known(w):
            pr = corr.keep_score(w, list(ctx))
        return p.lm_weight * pr - sets[i][w]

    def total(path: list[str]) -> float:
        s = 0.0
        for i, cs in enumerate(sets):
            if counts[i]:
                words, ctx = tuple(cs), tuple(path[max(0, i - 24):i])
                s += gain(i, path[i], ctx, prior(ctx, words)[words.index(path[i])])
        return s

    try:
        sets = [options(i) for i in range(len(toks))]
        if all(len(cs) < 2 for cs in sets):
            return []
        # слово без вариантов тоже считается, если рядом слева есть выбор: его вероятность зависит от этого выбора
        counts = [any(len(cs) > 1 for cs in sets[max(0, i - p.phrase_right):i + 1]) for i in range(len(sets))]
        beam: list[tuple[float, tuple]] = [(0.0, ())]
        for i, cs in enumerate(sets):
            words = tuple(cs)
            if not counts[i]:
                beam = [(s, path + words) for s, path in beam]
                continue
            nxt = []
            for s, path in beam:
                ctx = path[-24:]
                nxt += [(s + gain(i, w, ctx, pr), path + (w,)) for w, pr in zip(words, prior(ctx, words))]
            nxt.sort(key=lambda x: -x[0])
            beam = nxt[:p.phrase_beam]
        best = list(beam[0][1])
        full, out = total(best), []
        for i, (low, now) in enumerate(lows):
            if best[i] != now:
                alt = list(best)
                alt[i] = now
                g = full - total(alt)
                if g >= (p.phrase_real_margin if corr.known(low) else p.phrase_margin):
                    out.append((i, best[i], g))
        return out
    except _Late:
        return []
