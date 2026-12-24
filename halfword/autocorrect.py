"""Автоисправление опечатки в законченном слове: набранного слова нет в словарях, а рядом (одна-две правки)
есть слово, которое с учётом соседних слов вероятнее, чем "как набрано".

Кандидаты: одна правка (замена, вставка, пропуск, перестановка) по всему словарю и две правки по частым словам
через индекс удалений (SymSpell: у слова и у набранного стирается до двух букв, совпавшие остатки дают кандидатов).
Оценка кандидата: вероятность слова в контексте (языковая модель, если есть, иначе частота) минус цена правок;
цена правки зависит от её вида: перестановка, пропуск, соседняя клавиша и удвоение дешевле случайной буквы.
"""
from __future__ import annotations

import math
import re
import zlib
from array import array
from bisect import bisect_left, bisect_right
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Callable, Iterable

from . import typo

LN10 = math.log(10)
_RU_KEYS = frozenset("".join(typo.ROWS["ru"]))
_EN_KEYS = frozenset("".join(typo.ROWS["en"]))
WORD_OK_RE = re.compile(r"[а-яёa-z]+")
LAST_WORD_RE = re.compile(r"[^\W\d_]+(?:-[^\W\d_]+)*\Z")
CTX_WORD_RE = re.compile(r"[^\W\d_]+(?:-[^\W\d_]+)*")
SENT_END_RE = re.compile(r"(^|[.!?…\n])[\"»)\s]*$")


def last_word(text: str) -> tuple[str, list[str], bool] | None:
    """Последнее слово текста (курсор сразу за ним), слова перед ним в том же предложении (нижний регистр) и
    начинает ли оно предложение. None — перед курсором не слово (цифры, ссылка, знак)."""
    m = LAST_WORD_RE.search(text)
    if m is None:
        return None
    before = text[:m.start()]
    if before[-1:] and not (before[-1].isspace() or before[-1] in "\"«(—-"):
        return None  # слово приклеено к другим знакам: адрес, путь, код
    tail = before[-300:]
    cut = max(tail.rfind(c) for c in ".!?…\n")
    sent = tail[cut + 1:] if cut >= 0 else tail
    ctx = [w.lower() for w in CTX_WORD_RE.findall(sent)]
    start = bool(SENT_END_RE.search(before)) and not ctx
    return m.group(0), ctx, start


GLUED_RE = re.compile(r"(?:^|[\s\"«(])([а-яё]{2,})([,;:.!?])([а-яё]+)\Z", re.IGNORECASE)
GLUED_ONE = frozenset("яивсукоа")           # слово из одной буквы после запятой
NOT_AFTER_DOT = frozenset(("рф", "ру", "рус", "ком", "орг", "нет", "онлайн", "док", "москва", "дети", "сайт"))


def glued_word(text: str) -> tuple[str, list[str], bool] | None:
    """Слово, перед которым пропущен пробел после знака ("дом,кошка"): как last_word, или None. Только кириллица:
    в латинице это адреса и код. После точки строже: сокращения ("т.е.") и адреса ("пример.рф") не трогаются."""
    m = GLUED_RE.search(text)
    if m is None:
        return None
    left, sep, word = m.groups()
    low = word.lower()
    if len(word) == 1 and (sep != "," or low not in GLUED_ONE):
        return None
    if sep in ".:" and (len(left) < 3 or len(word) < 3 or low in NOT_AFTER_DOT):
        return None
    if left.isupper() or word.isupper() and len(word) > 1:
        return None
    return last_word(text[:m.start(3)] + " " + word)


@dataclass
class Params:
    swap: float = 2.0         # цена перестановки соседних букв
    omit: float = 2.5         # пропущенная буква
    near: float = 3.7         # соседняя клавиша вместо нужной
    double: float = 2.5       # буква напечатана дважды
    extra_near: float = 5.0   # лишняя буква с соседней клавиши
    sub: float = 5.9          # замена на далёкую клавишу
    extra: float = 5.9        # лишняя далёкая буква
    lm_weight: float = 0.7    # вес вероятности слова против цены правок
    keep: float = -25.0       # оценка "оставить как набрано" (логарифм вероятности незнакомого слова)
    name_keep: float = -18.0  # то же для слова с большой буквы не в начале предложения (имена)
    margin: float = 0.0       # исправлять, если лучший кандидат выше "как набрано" на столько
    ambiguity: float = 0.3    # и выше второго кандидата на столько (иначе неясно, что имелось в виду)
    uni_penalty: float = 1.0  # штраф частоте, когда языковая модель слова не знает
    min_len: int = 3          # короче слово не исправляем
    two_len: int = 5          # две правки ищем у слов не короче
    index_zipf: float = 3.0   # в индекс двух правок идут слова не реже (Zipf)
    min_cand_zipf: float = 1.0  # кандидат не реже (Zipf)
    morph_zipf: float = 1.0   # частота (Zipf) для слова, которое знает только морфословарь
    morph_keep: float = 6.0   # набранное слово есть в морфословаре: "оставить" = его вероятность + столько
    geo: bool = False          # цена промаха по расстоянию между клавишами
    near_a: float = 2.7        # цена замены = near_a + near_b * расстояние (в ширинах клавиши), не выше sub
    near_b: float = 1.0
    extra_a: float = 4.0       # лишняя буква = extra_a + near_b * расстояние до соседней набранной, не выше extra
    name_strict: bool = False  # слово с большой буквы не в начале: исправлять только дешёвую и уверенную правку
    name_max_cost: float = 4.0
    name_margin: float = 3.0
    long_edits: bool = False   # длинные слова: кандидаты в 3-4 правки, если промахи по соседним клавишам
    three_len: int = 7         # 3 правки у набранных слов не короче
    four_len: int = 10         # 4 правки у набранных слов не короче
    four_variants: int = 150   # предел вариантов второго уровня для 4 правок
    budget_a: float = 2.0      # предел цены правок = budget_a + budget_b * длина набранного
    budget_b: float = 1.2
    far_max: int = 40          # дальних кандидатов (3-4 правки) оценивать не больше
    ctx_cands: bool = True     # кандидаты от предсказателя по контексту
    ctx_n: int = 200           # сколько вероятных слов брать
    ctx_bonus: float = 2.0     # прибавка к оценке кандидата, который предсказатель считает вероятным
    ctx_len_diff: int = 3      # длина кандидата отличается от набранного не больше
    short_ctx: bool = True       # короткие слова (1-2 буквы) исправлять по контексту
    short_min: int = 1           # минимальная длина набранного для этой ветки
    short_margin: float = 1.0    # перевес лучшего кандидата над "как набрано" (в единицах оценки rank)
    short_gap: float = 1.0       # перевес над вторым кандидатом
    short_cand_zipf: float = 5.0   # кандидат для короткого слова не реже (Zipf): только частые служебные слова
    short_keep_zipf: float = 6.5   # набранное короткое слово такой частоты и выше не трогаем (самые частые слова)
    real_ctx: bool = False        # настоящее слово, которое при контексте маловероятно, проверить на опечатку
    real_min_len: int = 3         # длина набранного для этой ветки не меньше
    real_floor: float = -9.0      # проверять, только если логарифм вероятности набранного при контексте ниже
    real_margin: float = 4.0      # перевес лучшего кандидата над набранным (в единицах оценки)
    real_gap: float = 1.5         # перевес над вторым кандидатом
    real_cand_zipf: float = 3.5   # кандидат не реже (Zipf)
    real_keep_zipf: float = 6.0   # набранное слово такой частоты и выше не трогаем
    split_ctx: bool = True        # склеенные слова (пропущен пробел) разрезать на два известных
    split_min_len: int = 4        # длина набранного не меньше
    split_zipf: float = 3.0       # обе части не реже (Zipf); часть из одной буквы - только из частых
    split_one_zipf: float = 6.0
    split_two_zipf: float = 5.0  # часть из двух букв не реже (Zipf)   # порог частоты (Zipf) для однобуквенной части
    split_cost: float = 4.0       # цена пропущенного пробела (как цена правки в оценке)
    split_margin: float = 3.0     # перевес разреза над "как набрано" и над лучшим обычным кандидатом
    phrase_top: int = 6           # перерешение фразы (phrase.py): сколько вторых вариантов исправителя брать
    phrase_beam: int = 8          # ширина луча
    phrase_real: float = 1.5      # плата за замену настоящего слова
    phrase_margin: float = 0.5    # выигрыш каждой замены отдельно не меньше
    phrase_real_margin: float = 1.5  # то же, если набрано настоящее слово
    enter_gap: float = 2.0        # перед Enter (отменить нельзя): перевес над вторым кандидатом не меньше
    other_zipf: float = 5.0       # набранное в другой раскладке - слово такой частоты и выше: это не опечатка
    phrase_right: int = 2         # на сколько слов вправо от выбора учитывать слова без вариантов
    latin: bool = True            # исправлять и слова латиницей
    names: bool = True            # исправлять слово с большой буквы не в начале предложения (скорее имя)
    morph_fix: bool = True        # исправлять слово, которое есть в морфословаре, но не в частотных
    start_margin: float = 0.0     # слово с большой буквы в начале предложения: перевес над "как набрано" не меньше


def careful() -> Params:
    """Осторожный режим (typo_mode "careful"): только явные опечатки. Для тех, чьих слов и имён программа ещё не знает:
    исправляет меньше, зато почти не трогает верные слова."""
    return Params(margin=3.0, ambiguity=2.5, start_margin=5.0, short_ctx=False, latin=False, names=False, morph_fix=False)


@dataclass
class Fix:
    word: str                 # исправленное слово (в регистре набранного)
    typed: str
    score: float              # перевес над "как набрано"
    gap: float                # перевес над вторым кандидатом
    cost: float               # цена правок
    edits: int
    candidates: list = field(default_factory=list)  # [(слово, оценка)], лучшие первыми


@lru_cache(maxsize=None)
def _key_dist(a: str, b: str) -> float | None:
    """Евклидово расстояние между клавишами одной раскладки (в ширинах клавиши) или None."""
    if not ((a in _RU_KEYS and b in _RU_KEYS) or (a in _EN_KEYS and b in _EN_KEYS)):
        return None
    pos = typo._key_pos()
    ax, ay = pos[a]
    bx, by = pos[b]
    return math.hypot(ax - bx, ay - by)


def _ops(typed: str, cand: str, p: Params) -> tuple[float, int]:
    """Цена превращения задуманного cand в набранное typed (OSA-расстояние с весами) и число правок."""
    n, m = len(cand), len(typed)
    INF = 1e9
    d = [[(INF, 0)] * (m + 1) for _ in range(n + 1)]
    d[0][0] = (0.0, 0)
    for i in range(n + 1):
        for j in range(m + 1):
            if i == 0 and j == 0:
                continue
            best = (INF, 0)
            if i and j:
                c0, k0 = d[i - 1][j - 1]
                a, b = cand[i - 1], typed[j - 1]
                if a == b:
                    best = (c0, k0)
                else:
                    dist = _key_dist(a, b) if p.geo else None
                    if dist is not None:
                        w = min(p.sub, p.near_a + p.near_b * dist)
                    else:
                        w = p.near if b in typo.neighbors(a) else p.sub
                    best = min(best, (c0 + w, k0 + 1))
            if i:
                c0, k0 = d[i - 1][j]
                best = min(best, (c0 + p.omit, k0 + 1))
            if j:
                c0, k0 = d[i][j - 1]
                b = typed[j - 1]
                prev = typed[j - 2] if j >= 2 else ""
                nxt = typed[j] if j < m else ""
                if b == prev or b == nxt:
                    w = p.double
                elif p.geo:
                    dists = [dt for ch in (prev, nxt) if ch and (dt := _key_dist(b, ch)) is not None]
                    w = min(p.extra, p.extra_a + p.near_b * min(dists)) if dists else p.extra
                elif (prev and b in typo.neighbors(prev)) or (nxt and b in typo.neighbors(nxt)):
                    w = p.extra_near
                else:
                    w = p.extra
                best = min(best, (c0 + w, k0 + 1))
            if i >= 2 and j >= 2 and cand[i - 1] == typed[j - 2] and cand[i - 2] == typed[j - 1] \
                    and cand[i - 1] != cand[i - 2]:
                c0, k0 = d[i - 2][j - 2]
                best = min(best, (c0 + p.swap, k0 + 1))
            d[i][j] = best
    return d[n][m]


def _near_subs(word: str) -> list[str]:
    """Варианты слова с одной заменой на соседнюю клавишу в детерминированном порядке."""
    return [word[:i] + nb + word[i + 1:] for i, ch in enumerate(word) for nb in typo.neighbors(ch)]


def _deletes(word: str, depth: int) -> set[str]:
    out = {word}
    frontier = {word}
    for _ in range(depth):
        nxt = set()
        for w in frontier:
            for i in range(len(w)):
                nxt.add(w[:i] + w[i + 1:])
        out |= nxt
        frontier = nxt
    return out


class DeleteIndex:
    """Индекс удалений до двух букв для частых слов: crc32 остатка -> номер слова, в двух массивах (≈8 байт на
    запись). Совпадение хэша не гарантирует совпадения остатка: кандидатов потом проверяет расстояние."""

    def __init__(self, words: list[str], keys: array | None = None, ids: array | None = None):
        self.words = words
        if keys is not None and ids is not None:
            self.keys, self.ids = keys, ids
            return
        packed = []  # хэш и номер слова в одном числе: вдвое меньше памяти, чем список пар
        for k, w in enumerate(words):
            for r in _deletes(w, 2):
                packed.append(zlib.crc32(r.encode("utf-8")) << 32 | k)
        packed.sort()
        self.keys = array("I", (x >> 32 for x in packed))
        self.ids = array("I", (x & 0xFFFFFFFF for x in packed))

    def save(self, path: Path, tag: str):
        """Кэш на диск: строка-метка (по ней проверяется, что словари те же), слова, два массива."""
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        with open(tmp, "wb") as f:
            head = (tag + "\n" + "\n".join(self.words)).encode("utf-8")
            f.write(len(head).to_bytes(8, "little") + head + len(self.keys).to_bytes(8, "little"))
            self.keys.tofile(f)
            self.ids.tofile(f)
        tmp.replace(path)

    @classmethod
    def load(cls, path: Path, tag: str) -> "DeleteIndex | None":
        """Кэш с диска или None (нет файла, другая метка, битый файл)."""
        try:
            with open(path, "rb") as f:
                n = int.from_bytes(f.read(8), "little")
                lines = f.read(n).decode("utf-8").split("\n")
                if lines[0] != tag:
                    return None
                m = int.from_bytes(f.read(8), "little")
                keys, ids = array("I"), array("I")
                keys.fromfile(f, m)
                ids.fromfile(f, m)
        except (OSError, ValueError, EOFError):
            return None
        return cls(lines[1:], keys, ids)

    def lookup(self, typed: str) -> set[str]:
        return self.lookup_rests(_deletes(typed, 2))

    def lookup_rests(self, rests: Iterable[str]) -> set[str]:
        """Слова индекса, у которых среди остатков есть один из rests."""
        out = set()
        for r in rests:
            h = zlib.crc32(r.encode("utf-8"))
            lo = bisect_left(self.keys, h)
            hi = bisect_right(self.keys, h, lo)
            for i in range(lo, hi):
                out.add(self.words[self.ids[i]])
        return out


class Corrector:
    """known(w) -> частота слова в Zipf (0 — неизвестно) по всем словарям; lm — языковая модель с logp(ctx, words)."""

    def __init__(self, lexicons: Iterable, known: Callable[[str], float] | None = None, lm=None,
                 params: Params | None = None, never: Iterable[str] = (),
                 is_word: Callable[[str], bool] | None = None,
                 context_cands: Callable[[list[str]], list[str]] | None = None,
                 other: Callable[[str], str] | None = None):
        self.lexicons = tuple(lexicons)
        self.extra = known
        self.is_word = is_word    # морфословарь: слово существует (частоты не знает)
        self.lm = lm
        self.p = params or Params()
        self.never = {w.lower() for w in never}
        self.context_cands = context_cands
        self.other = other        # те же клавиши в другой раскладке
        self._index: DeleteIndex | None = None

    # --- словари ---
    def zipf(self, w: str) -> float:
        z = max((lex.zipf(w) for lex in self.lexicons), default=0.0)
        if self.extra is not None:
            z = max(z, self.extra(w))
        return z

    def zipf_any(self, w: str) -> float:
        """Частота слова; слово, которое знает только морфословарь, получает morph_zipf."""
        z = self.zipf(w)
        if z <= 0 and self.is_word is not None and self.is_word(w):
            return self.p.morph_zipf
        return z

    def index(self, cache: Path | None = None) -> DeleteIndex:
        """Индекс двух правок (строится ~12 с): с cache — читается с диска, если словари не менялись."""
        if self._index is None:
            words = []
            for lex in self.lexicons:
                th = round(self.p.index_zipf * 100)
                words += [lex.sorted[i] for i in range(len(lex.sorted)) if lex.z[i] >= th]
            words = sorted(set(words))
            tag = f"v1 {self.p.index_zipf} {len(words)} {zlib.crc32(chr(10).join(words).encode('utf-8'))}"
            idx = DeleteIndex.load(cache, tag) if cache is not None else None
            if idx is None:
                idx = DeleteIndex(words)
                if cache is not None:
                    try:
                        idx.save(cache, tag)
                    except OSError:
                        pass
            self._index = idx
        return self._index

    def ready(self) -> bool:
        return self._index is not None

    # --- решение ---
    def correctable(self, word: str) -> bool:
        """Слово вообще можно трогать: буквы одного алфавита, не капс, не короткое, не исключение."""
        min_len = min(self.p.min_len, self.p.short_min) if self.p.short_ctx else self.p.min_len
        if len(word) < min_len or (len(word) > 1 and word.isupper()):
            return False
        low = word.lower()
        if not all(WORD_OK_RE.fullmatch(part) for part in low.split("-")) or low in self.never:
            return False
        cyr = any("а" <= ch <= "я" or ch == "ё" for ch in low)
        lat = any("a" <= ch <= "z" for ch in low)
        return cyr != lat and (cyr or self.p.latin)

    def other_layout(self, low: str) -> bool:
        """Те же клавиши в другой раскладке дают частое слово: набрано не в той раскладке, буквы исправлять нельзя."""
        if self.other is None or len(low) < 2 or self.p.other_zipf <= 0:
            return False
        return self.zipf(self.other(low)) >= self.p.other_zipf

    def candidates(self, low: str) -> set[str]:
        cyr = any("а" <= ch <= "я" or ch == "ё" for ch in low)
        letters = typo.RU if cyr else typo.EN
        out = {w for w in typo.edits1(low, letters) if self.zipf_any(w) >= self.p.min_cand_zipf}
        if len(low) >= self.p.two_len:
            out |= {w for w in self.index().lookup(low) if w != low}
        if self.p.long_edits:
            far: set[str] = set()
            rests: set[str] = set()   # остатки всех вариантов вместе: у вариантов они сильно повторяются
            if len(low) >= self.p.three_len:
                for v in typo.near_edits1(low):
                    rests |= _deletes(v, 2)
            if len(low) >= self.p.four_len and self.p.four_variants > 0:
                seen: set[str] = set()
                for v in _near_subs(low):
                    for v2 in _near_subs(v):
                        if v2 == low or v2 in seen:
                            continue
                        seen.add(v2)
                        rests |= _deletes(v2, 2)
                        if len(seen) >= self.p.four_variants:
                            break
                    if len(seen) >= self.p.four_variants:
                        break
            if rests:
                far = self.index().lookup_rests(rests - _deletes(low, 2))
            # дальние кандидаты: первая буква та же или соседняя, длина почти та же
            first = low[0] + typo.neighbors(low[0])
            far = [w for w in far if w[:1] in first and abs(len(w) - len(low)) <= 2 and w not in out]
            if len(far) > self.p.far_max:   # оценивать дорого: только самые частые
                far = sorted(far, key=lambda w: (-self.zipf(w), w))[:self.p.far_max]
            out |= set(far)
            out.discard(low)
        if "ё" not in low:  # набранное без ё: "самолетом" и "самолётом" одно слово, предлагаем форму без ё
            out = {w.replace("ё", "е") for w in out}
        return out

    def prior(self, ctx: list[str], words: list[str]) -> list[float]:
        """Логарифм вероятности слова после ctx; слово без ё сравнивается и в форме с ё (берётся лучшая)."""
        alts = [[w] + _yo_forms(w, self) for w in words]
        flat = [x for g in alts for x in g]
        uni = [(self.zipf_any(w) - 9) * LN10 - self.p.uni_penalty for w in flat]
        lp = None
        if self.lm is not None and flat:
            try:
                lp = []
                while len(lp) < len(flat):  # logp берёт не больше своего предела слов за вызов
                    got = self.lm.logp(ctx, flat[len(lp):])
                    if not got:
                        raise OSError("lm: пустой ответ")
                    lp += got
            except OSError:
                lp = None
        vals = uni if lp is None else [u if v <= -24.9 else max(v, u) for v, u in zip(lp, uni)]
        out, k = [], 0
        for g in alts:
            out.append(max(vals[k:k + len(g)]))
            k += len(g)
        return out

    def correct(self, word: str, ctx: list[str], start: bool | None = None) -> Fix | None:
        """Исправление законченного слова или None. ctx — предыдущие слова (нижний регистр), как для lm;
        start — слово начинает предложение (по умолчанию: ctx пуст). С большой буквы не в начале — скорее имя:
        для него "оставить" оценивается не ниже name_keep."""
        if not self.correctable(word):
            return None
        if start is None:
            start = not ctx
        name = word[:1].isupper() and not start
        low = word.lower()
        if self.other_layout(low) or name and not self.p.names:
            return None
        if not self.p.morph_fix and self.is_word is not None and self.is_word(low):
            return None
        margin = max(self.p.margin, self.p.start_margin) if word[:1].isupper() else self.p.margin
        if self.p.short_ctx and len(low) < self.p.min_len:
            return self._correct_short(word, low, ctx, start, name)
        if self.known(low):
            if self.p.real_ctx and len(low) >= self.p.real_min_len and "-" not in low:
                return self._correct_real(word, low, ctx, start, name)
            return None
        if "-" in low:
            return self._correct_parts(word, ctx)
        scored = self.rank(low, ctx)
        keep: float | None = None
        if self.p.split_ctx and not name and len(low) >= self.p.split_min_len:
            sp = self._split_best(low, ctx)
            if sp is not None:
                sp_score, a, b = sp
                keep = self.keep_score(low, ctx)
                over_split = sp_score - self.p.lm_weight * keep
                best_regular = scored[0][0] if scored else -math.inf
                if over_split >= max(margin, self.p.split_margin) and sp_score - best_regular >= self.p.split_margin:
                    joined = a + " " + b
                    sp_gap = sp_score - best_regular if scored else 99.0
                    cands = [(joined, round(sp_score, 2))] + [(w, round(s, 2)) for s, w, *_ in scored[:4]]
                    return Fix(word=_recase(word, joined), typed=word, score=over_split, gap=sp_gap,
                               cost=self.p.split_cost, edits=1, candidates=cands)
        if not scored:
            return None
        best = scored[0]
        gap = best[0] - scored[1][0] if len(scored) > 1 else 99.0
        if keep is None:
            keep = self.keep_score(low, ctx)
        if name:
            keep = max(keep, self.p.name_keep)
        over = best[0] - self.p.lm_weight * keep
        fix = Fix(word=_recase(word, best[1]), typed=word, score=over, gap=gap, cost=best[2], edits=best[3],
                  candidates=[(w, round(s, 2)) for s, w, *_ in scored[:5]])
        if over < margin or gap < self.p.ambiguity:
            fix.word = ""
        if name and self.p.name_strict and (best[2] > self.p.name_max_cost or over < self.p.name_margin):
            fix.word = ""
        return fix

    def _near_candidates(self, low: str, min_zipf: float) -> set[str]:
        """Кандидаты в одну правку нужного вида в том же алфавите не реже min_zipf."""
        cyr = any("а" <= ch <= "я" or ch == "ё" for ch in low)
        letters = typo.RU if cyr else typo.EN
        raw: set[str] = set(_near_subs(low))
        n = len(low)
        for i in range(n - 1):
            if low[i] != low[i + 1]:
                raw.add(low[:i] + low[i + 1] + low[i] + low[i + 2:])
        for i in range(n + 1):
            for ch in letters:
                raw.add(low[:i] + ch + low[i:])
        if n >= 2:
            for i, ch in enumerate(low):
                prev = low[i - 1] if i > 0 else ""
                nxt = low[i + 1] if i + 1 < n else ""
                if (ch == prev or ch == nxt
                        or (prev and ch in typo.neighbors(prev))
                        or (nxt and ch in typo.neighbors(nxt))):
                    raw.add(low[:i] + low[i + 1:])
        raw.discard(low)
        out = {w for w in raw if w and self.zipf_any(w) >= min_zipf}
        if "ё" not in low:
            out = {w.replace("ё", "е") for w in out}
            out.discard(low)
        return out

    def _short_candidates(self, low: str) -> set[str]:
        """Кандидаты для короткого слова (1-2 буквы): только одна правка нужного вида в том же алфавите."""
        return self._near_candidates(low, self.p.short_cand_zipf)

    def _real_candidates(self, low: str) -> set[str]:
        """Кандидаты для настоящего слова: только одна правка нужного вида в том же алфавите."""
        return self._near_candidates(low, self.p.real_cand_zipf)

    def _correct_short(self, word: str, low: str, ctx: list[str], start: bool, name: bool) -> Fix | None:
        """Исправление короткого слова (короче min_len) по контексту."""
        p = self.p
        if start or not ctx or name:
            return None
        z = self.zipf_any(low)
        if z >= p.short_keep_zipf:
            return None
        cands = sorted(self._short_candidates(low))
        if not cands:
            return None
        scored = []
        for w, pr in zip(cands, self.prior(ctx, cands)):
            cost, k = _ops(low, w, p)
            scored.append((p.lm_weight * pr - cost, w, cost, k, pr))
        scored.sort(reverse=True)
        best = scored[0]
        gap = best[0] - scored[1][0] if len(scored) > 1 else 99.0
        keep = self.prior(ctx, [low])[0] if z > 0 else p.keep
        over = best[0] - p.lm_weight * keep
        fix = Fix(word=_recase(word, best[1]), typed=word, score=over, gap=gap, cost=best[2], edits=best[3],
                  candidates=[(w, round(s, 2)) for s, w, *_ in scored[:5]])
        if over < p.short_margin or gap < p.short_gap:
            fix.word = ""
        return fix

    def _correct_real(self, word: str, low: str, ctx: list[str], start: bool, name: bool) -> Fix | None:
        """Исправление настоящего слова, маловероятного в данном контексте."""
        p = self.p
        if start or not ctx or name:
            return None
        if self.zipf_any(low) >= p.real_keep_zipf:
            return None
        if self.extra is not None and self.extra(low) > 0:
            return None
        keep = self.prior(ctx, [low])[0]
        if keep >= p.real_floor:
            return None
        cands = sorted(self._real_candidates(low))
        if not cands:
            return None
        scored = []
        for w, pr in zip(cands, self.prior(ctx, cands)):
            cost, k = _ops(low, w, p)
            scored.append((p.lm_weight * pr - cost, w, cost, k, pr))
        scored.sort(reverse=True)
        best = scored[0]
        gap = best[0] - scored[1][0] if len(scored) > 1 else 99.0
        over = best[0] - p.lm_weight * keep
        fix = Fix(word=_recase(word, best[1]), typed=word, score=over, gap=gap, cost=best[2], edits=best[3],
                  candidates=[(w, round(s, 2)) for s, w, *_ in scored[:5]])
        if over < p.real_margin or gap < p.real_gap:
            fix.word = ""
        return fix

    def _split_floor(self, part: str, one_z: float) -> float:
        """Порог частоты части разреза: у одно- и двухбуквенных выше (в словарях много коротких сокращений)."""
        if len(part) == 1:
            return one_z
        return max(self.p.split_zipf, self.p.split_two_zipf) if len(part) == 2 else self.p.split_zipf

    def _split_best(self, low: str, ctx: list[str]) -> tuple[float, str, str] | None:
        """Лучшее разбиение склеенного слова на два известных: (оценка, левая, правая) или None."""
        p = self.p
        one_z = max(p.split_zipf, p.split_one_zipf)
        pairs: list[tuple[str, str]] = []
        for i in range(1, len(low)):
            a, b = low[:i], low[i:]
            if self.zipf_any(a) < self._split_floor(a, one_z):
                continue
            if self.zipf_any(b) < self._split_floor(b, one_z):
                continue
            pairs.append((a, b))
        if not pairs:
            return None
        priors_a = self.prior(ctx, [a for a, _ in pairs])
        best: tuple[float, str, str] | None = None
        for (a, b), pa in zip(pairs, priors_a):
            pb = self.prior(ctx + [a], [b])[0]
            score = p.lm_weight * (pa + pb) - p.split_cost
            if best is None or score > best[0]:
                best = (score, a, b)
        return best

    def rank(self, low: str, ctx: list[str]) -> list[tuple[float, str, float, int, float]]:
        """Кандидаты исправления, лучшие первыми: (оценка, слово, цена правок, число правок, prior)."""
        p = self.p
        cands = sorted(self.candidates(low))
        likely_set: set[str] = set()
        extra: list[str] = []
        if p.ctx_cands and self.context_cands is not None and ctx:
            try:
                likely = self.context_cands(ctx)[:p.ctx_n]
            except Exception:
                likely = []
            if "ё" not in low:
                likely = [w.replace("ё", "е") for w in likely]
            likely_set = set(likely)
            first = (low[0] + typo.neighbors(low[0])) if low else ""
            cand_set = set(cands)
            seen_extra: set[str] = set()
            for w in likely:
                if (w and w != low and w not in cand_set and w not in seen_extra
                        and abs(len(w) - len(low)) <= p.ctx_len_diff
                        and w[:1] in first):
                    seen_extra.add(w)
                    extra.append(w)
        all_cands = cands + extra
        if not all_cands:
            return []
        n = len(low)
        budget = p.budget_a + p.budget_b * n
        if p.long_edits:
            max_k = 2 if n < p.three_len else (3 if n < p.four_len else 4)
        extra_set = set(extra)
        scored = []
        for w, pr in zip(all_cands, self.prior(ctx, all_cands)):
            cost, k = _ops(low, w, p)
            if w in extra_set:
                if cost > budget:
                    continue
            elif not p.long_edits:
                if k > 2:
                    continue
            elif k > max_k or (k > 2 and cost > budget):
                continue
            score = p.lm_weight * pr - cost
            if w in likely_set:
                score += p.ctx_bonus
            scored.append((score, w, cost, k, pr))
        scored.sort(reverse=True)
        return scored

    def known(self, low: str) -> bool:
        """Слово есть в частотных словарях (у слова с дефисом: целиком или все части есть хоть в каком-то)."""
        if "-" in low:
            if self.zipf(low) > 0 or (self.is_word is not None and self.is_word(low)):
                return True
            return all(len(x) < 2 or self.zipf_any(x) > 0 for x in low.split("-"))
        return self.zipf(low) > 0

    def keep_score(self, low: str, ctx: list[str]) -> float:
        """Оценка варианта "оставить как набрано": слово из морфословаря (редкое, но настоящее) оценивается своей
        вероятностью, незнакомое совсем — постоянной keep."""
        if self.is_word is not None and self.is_word(low):
            return max(self.p.keep, self.prior(ctx, [low])[0] + self.p.morph_keep)
        return self.p.keep

    def _correct_parts(self, word: str, ctx: list[str]) -> Fix | None:
        """Слово с дефисом: исправляется одна незнакомая часть ("что-нибуь" -> "что-нибудь")."""
        parts = word.split("-")
        bad = [i for i, x in enumerate(parts) if len(x) >= 2 and self.zipf_any(x.lower()) <= 0]
        if len(bad) != 1 or len(parts) != 2:
            return None
        i = bad[0]
        other = parts[1 - i].lower()
        if other not in HYPHEN_PARTS and not any(_close(parts[i].lower(), x) for x in HYPHEN_PARTS):
            return None  # составные слова вроде названий не трогаем: только частицы и приставка "по-"
        sub_ctx = ctx + [x.lower() for x in parts[:i]]
        fx = self.correct(parts[i], sub_ctx, start=True)
        if fx is None:
            return None
        joined = "-".join(parts[:i] + [fx.word or parts[i]] + parts[i + 1:])
        fx.typed = word
        fx.word = joined if fx.word else ""
        return fx


HYPHEN_PARTS = frozenset(("то", "либо", "нибудь", "ка", "таки", "по", "кое"))


def _close(a: str, b: str) -> bool:
    """a отличается от b одной-двумя правками (для частиц через дефис: "нибуь", "ниудь")."""
    return abs(len(a) - len(b)) <= 2 and len(b) >= 4 and _ops(a, b, Params())[1] <= 2


def _yo_forms(w: str, corr: "Corrector") -> list[str]:
    """Формы того же слова с ё вместо е, которые есть в словарях (для оценки слова, набранного без ё)."""
    if "е" not in w or "ё" in w:
        return []
    idx = [i for i, ch in enumerate(w) if ch == "е"]
    out = []
    for i in idx[:4]:
        v = w[:i] + "ё" + w[i + 1:]
        if corr.zipf(v) > 0:
            out.append(v)
    return out


def _recase(typed: str, word: str) -> str:
    if typed[:1].isupper():
        return word[:1].upper() + word[1:]
    return word
