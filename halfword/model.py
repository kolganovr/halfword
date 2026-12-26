"""Личная n-граммная модель (1–3 граммы, stupid backoff) с дообучением на лету.

Базовая модель обучается один раз на корпусе и замораживается (pickle).
Пользовательская модель — маленькие счётчики того, что набрано руками; при подсказке
её счёты складываются с базовыми с весом USER_WEIGHT.
"""
from __future__ import annotations

import bisect
from array import array
import heapq
import math
import os
import json
import logging
import pickle
import re
import time
from collections import Counter, defaultdict
from dataclasses import dataclass
from itertools import accumulate
from datetime import date
from pathlib import Path
from typing import Callable, Iterable

from . import morph, typo
from . import safefile as SF
from . import rerank as RR
from .layout import LayoutDetector, LayoutFix

log = logging.getLogger("halfword.model")

WORD_CH = r"0-9A-Za-zÀ-ÿА-Яа-яЁё"
# адрес почты — одно слово: иначе «name@mail.com» учился как «name», «mail» и после имени подсказывался домен
_LOCAL = rf"[{WORD_CH}_+-]+(?:\.[{WORD_CH}_+-]+)*@"
EMAIL_RE = re.compile(rf"{_LOCAL}[{WORD_CH}-]+(?:\.[{WORD_CH}-]+)+")
_EMAIL_OPEN_RE = re.compile(rf"{_LOCAL}[{WORD_CH}.-]*$")  # недописанный адрес перед курсором
WORD_RE = re.compile(rf"{EMAIL_RE.pattern}|[{WORD_CH}]+(?:[-'’][{WORD_CH}]+)*")
TRAILING_WORD_RE = re.compile(rf"{_EMAIL_OPEN_RE.pattern}|[{WORD_CH}]+(?:[-'’][{WORD_CH}]*)*$")
SENT_SPLIT_RE = re.compile(r"[.!?…\n;:]+")
_DOT = "\x00"  # точка внутри адреса на время деления на предложения
BOS = "<s>"
NUM = "<num>"

BI_TOP = 100      # сколько продолжений хранить на контекст биграммы
TRI_TOP = 50
TRI_MIN = 2       # триграммы с меньшим счётом выкидываем
MAX_WORD_LEN = 30
USER_WEIGHT = 3   # во сколько раз набранное руками весомее корпуса
BACKOFF = 0.4
DOC_WEIGHT = 3    # слово/пара из текущего поля весит столько вхождений корпуса за раз
USER_HALF_LIFE_DAYS = 365  # затухание набранного руками
CASE_TRUST = 20   # с такого счёта в корпусе регистр слова берём из корпуса, а не из последнего набора

# не та раскладка: клавиши ЙЦУКЕН ↔ QWERTY
_EN = "`qwertyuiop[]asdfghjkl;'zxcvbnm,.~QWERTYUIOP{}ASDFGHJKL:\"ZXCVBNM<>"
_RU = "ёйцукенгшщзхъфывапролджэячсмитьбюЁЙЦУКЕНГШЩЗХЪФЫВАПРОЛДЖЭЯЧСМИТЬБЮ"
EN2RU = str.maketrans(_EN, _RU)
RU2EN = str.maketrans(_RU, _EN)
LATIN_TAIL_RE = re.compile(r"[A-Za-z`\[\];',.~{}:\"<>]+$")
CYR_TAIL_RE = re.compile(r"[А-Яа-яЁё]+$")


def norm(tok: str) -> str:
    return NUM if tok.isdigit() else tok.lower()


def _split_sents(text: str) -> list[str]:
    """Деление на предложения, не разрывая адрес почты по точкам (и недописанный в конце)."""
    if "@" not in text:
        return SENT_SPLIT_RE.split(text)
    hide = lambda m: m.group(0).replace(".", _DOT)
    text = _EMAIL_OPEN_RE.sub(hide, EMAIL_RE.sub(hide, text))
    return [s.replace(_DOT, ".") for s in SENT_SPLIT_RE.split(text)]


def is_open_email(w: str) -> bool:
    """Недописанный адрес («name@», «name@mail»): словом не учить."""
    return "@" in w and not EMAIL_RE.fullmatch(w)


def sentences(text: str) -> Iterable[list[str]]:
    for sent in _split_sents(text):
        toks = [t for t in WORD_RE.findall(sent) if len(t) <= MAX_WORD_LEN]
        if toks:
            yield toks


def match_case(word: str, prefix: str, capitalize: bool) -> str:
    if prefix and len(prefix) >= 2 and prefix.isupper() and word.lower() == word:
        return word.upper()
    if (prefix[:1].isupper() or (capitalize and not prefix)) and word[:1].islower():
        return word[:1].upper() + word[1:]
    return word


_LEX_SCAN = 4000  # сколько слов словаря с одним началом просматривать в поисках самого частого


def lex_best(lex, prefix: str, banned: set[str] = frozenset(), top: int = 8) -> list[tuple[str, float]]:
    """Самые частые слова словаря с этим началом (без «ё»-вариантов) и доля каждого в частоте всех слов с этим
    началом, по убыванию."""
    cum = getattr(lex, "_cum", None)
    if cum is None:  # накопленные частоты 10^zipf: масса слов с началом — разность двух чисел
        cum = lex._cum = array("d", accumulate((10 ** (z / 100) for z in lex.z), initial=0.0))
    lo = bisect.bisect_left(lex.sorted, prefix)
    hi = bisect.bisect_left(lex.sorted, prefix + "￿", lo)
    mass = cum[hi] - cum[lo]
    if hi <= lo or mass <= 0:
        return []
    z = lex.z
    ks = heapq.nlargest(top + 4, range(lo, min(hi, lo + _LEX_SCAN)), key=z.__getitem__)
    out = []
    for k in ks:
        w = lex.sorted[k]
        if "ё" not in w and w not in banned:
            out.append((w, 10 ** (z[k] / 100) / mass))
    return out[:top]


def _yo_form(w: str, uni) -> str:
    """Слово словаря с «е» пишем через «ё», если в своих текстах так чаще (ещё, всё)."""
    if "е" not in w:
        return w
    best, bn = w, uni.get(w, 0)
    for i, ch in enumerate(w):
        if ch == "е":
            v = w[:i] + "ё" + w[i + 1:]
            if uni.get(v, 0) > bn:
                best, bn = v, uni[v]
    return best


@dataclass
class Suggestion:
    insert: str        # что допечатать после курсора
    word: str          # дописанное слово целиком
    confidence: float
    level: str         # tri / uni / stem / layout / snippet / fix / pub / lex
    whole_word: bool = True  # после принятия ставить пробел
    replace: int = 0   # стереть столько символов перед курсором, потом вставить insert (раскладка, сниппет)
    fix: LayoutFix | None = None  # исправление раскладки от детектора (для level == "layout")


class BaseModel:
    """Замороженная модель на корпусе."""

    def __init__(self):
        self.uni: dict[str, int] = {}
        self.bi: dict[str, tuple[int, list[tuple[str, int]]]] = {}
        self.tri: dict[str, tuple[int, list[tuple[str, int]]]] = {}
        self.case: dict[str, str] = {}
        self.vocab: list[str] = []
        self.cum: list[int] = []
        self.tokens = 0

    # --- обучение ---
    @classmethod
    def train(cls, texts: Iterable[str | tuple[str, float]], progress=None) -> "BaseModel":
        """texts — строки (вес 1) или (текст, вес): счётчики становятся «эффективным числом вхождений».

        progress(stage, n) — необязательный отчёт: ("count", текстов прочитано) каждые 2000 текстов,
        ("prune", None) перед отсевом редких триграмм.
        """
        uni: Counter = Counter()
        bi: dict[str, Counter] = defaultdict(Counter)
        tri: dict[str, Counter] = defaultdict(Counter)
        surface: dict[str, Counter] = defaultdict(Counter)
        for n, item in enumerate(texts, 1):
            if progress and n % 2000 == 0:
                progress("count", n)
            text, wt = (item, 1) if isinstance(item, str) else item
            for toks in sentences(text):
                for i, t in enumerate(toks):
                    if i > 0 and not t.isdigit():
                        surface[t.lower()][t] += wt
                seq = [BOS, BOS] + [norm(t) for t in toks]
                for i in range(2, len(seq)):
                    w = seq[i]
                    uni[w] += wt
                    bi[seq[i - 1]][w] += wt
                    tri[seq[i - 2] + " " + seq[i - 1]][w] += wt
        if progress:
            progress("prune", None)
        m = cls()
        m.uni = dict(uni)
        m.tokens = sum(uni.values())
        m.bi = {k: (sum(c.values()), c.most_common(BI_TOP)) for k, c in bi.items()}
        m.tri = {}
        for k, c in tri.items():
            top = [(w, n) for w, n in c.most_common(TRI_TOP) if n >= TRI_MIN]
            if top:
                m.tri[k] = (sum(c.values()), top)
        for low, forms in surface.items():
            best, _ = forms.most_common(1)[0]
            if best != low:
                m.case[low] = best
        m._index()
        return m

    def _index(self):
        self.vocab = sorted(w for w in self.uni if not w.startswith("<"))
        self.cum = [0] + list(accumulate(self.uni[w] for w in self.vocab))

    def save(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")  # обрыв посреди записи не должен оставить битый файл
        with open(tmp, "wb") as f:
            pickle.dump({"uni": self.uni, "bi": self.bi, "tri": self.tri,
                         "case": self.case, "tokens": self.tokens}, f, protocol=pickle.HIGHEST_PROTOCOL)
        tmp.replace(path)

    @classmethod
    def load(cls, path: Path) -> "BaseModel":
        with open(path, "rb") as f:
            d = pickle.load(f)
        m = cls()
        m.uni, m.bi, m.tri, m.case, m.tokens = d["uni"], d["bi"], d["tri"], d["case"], d["tokens"]
        m._index()
        return m

    # --- запросы ---
    def prefix_range(self, prefix: str) -> tuple[int, int]:
        lo = bisect.bisect_left(self.vocab, prefix)
        hi = bisect.bisect_left(self.vocab, prefix + "￿")
        return lo, hi

    def top_words(self, lo: int, hi: int, k: int) -> list[str]:
        """k самых частых слов vocab[lo:hi]; при равенстве — раньше по алфавиту."""
        return heapq.nlargest(k, self.vocab[lo:hi], key=self.uni.__getitem__)


TRIAL_WEIGHT = 0.1   # вес набора слова на испытательном сроке (T-167)
TRIAL_DAYS = 3       # столько разных дней набора — и слово своё


LAST_COPY_S = 86400  # целую копию выученного обновлять раз в сутки


def _milli(n: float) -> int:
    return round(n * 1000)


def _mass_of(base: float, own: int) -> float:
    """Масса под префиксом: база и личные счёты (в тысячных) с их весом."""
    return base + own * USER_WEIGHT / 1000


class UserModel:
    """Счётчики набранного руками. Хранятся только счёты, не сырой текст."""

    def __init__(self):
        self.uni: Counter = Counter()
        self.bi: dict[str, Counter] = defaultdict(Counter)
        self.tri: dict[str, Counter] = defaultdict(Counter)
        self.case: dict[str, str] = {}
        self.decayed_at = 0.0
        self.recovered = ""  # что сказать человеку, если файл оказался испорчен
        self.dirty = False
        self.version = 0  # растёт при каждой правке счётов: по нему предсказатель сбрасывает кэши
        self.changes: list[tuple[int, str | None, int]] = []  # (версия, слово, ±1); None — правка целиком
        # испытательный срок (T-167): новое слово, похожее на опечатку, учится с весом TRIAL_WEIGHT, пока его не
        # наберут в TRIAL_DAYS разных дней или не отменят его автоисправление; слово -> дни (порядковые номера дат)
        self.trial: dict[str, list[int]] = {}
        self.suspect: Callable[[str], bool] | None = None  # слово похоже на опечатку (ставит приложение)
        self.today: Callable[[], int] = lambda: date.today().toordinal()

    def _weight(self, w: str) -> float:
        """Вес нового набора слова: полный или пробный (и учёт дня испытательного срока)."""
        if self.suspect is None:
            return 1.0
        if w not in self.trial:
            if self.uni.get(w, 0) >= 1 or not self.suspect(w):
                return 1.0
            self.trial[w] = []
        days = self.trial[w]
        d = self.today()
        if d not in days:
            days.append(d)
        if len(days) >= TRIAL_DAYS:
            self.confirm(w)
            return 1.0
        return TRIAL_WEIGHT

    def confirm(self, word: str):
        """Слово с испытательного срока — настоящее: накопленные пробные счёты переводятся в полные."""
        w = norm(word)
        if self.trial.pop(w, None) is None:
            return
        k = 1 / TRIAL_WEIGHT
        if w in self.uni:
            self.uni[w] = round(self.uni[w] * k, 3)
        for table in (self.bi, self.tri):
            for c in table.values():
                if w in c:
                    c[w] = round(c[w] * k, 3)
        self.dirty = True
        self._changed(w, 1)

    def learn(self, c2: str, c1: str, word: str):
        if len(word) > MAX_WORD_LEN:
            return
        w = norm(word)
        inc = self._weight(w)
        self.uni[w] += inc
        self.bi[c1][w] += inc
        self.tri[c2 + " " + c1][w] += inc
        if word.isdigit():
            pass
        elif word == w:
            self.case.pop(w, None)  # набрал строчными — заглавная форма была разовой (капс, ошибка регистра)
        elif c1 != BOS:
            self.case[w] = word
        self.dirty = True
        self._changed(w, 1)

    def unlearn(self, c2: str, c1: str, word: str):
        """Откатить одно learn: слово стёрли или переписали сразу после пробела."""
        w = norm(word)
        dec = TRIAL_WEIGHT if w in self.trial else 1
        for table, key in ((self.uni, None), (self.bi, c1), (self.tri, c2 + " " + c1)):
            c = table if key is None else table.get(key)
            if c is None or w not in c:
                continue
            c[w] = round(c[w] - dec, 3)
            if c[w] <= 0:
                del c[w]
            if key is not None and not c:
                del table[key]
        self.dirty = True
        self._changed(w, -1)

    def decay(self, now: float):
        """Забывание: счёты тают вдвое за USER_HALF_LIFE_DAYS, крохи выбрасываются."""
        if not self.decayed_at:
            self.decayed_at = now
            return
        days = (now - self.decayed_at) / 86400
        if days < 7:
            return
        f = 0.5 ** (days / USER_HALF_LIFE_DAYS)

        def shrink(c: Counter) -> Counter:
            return Counter({w: round(n * f, 3) for w, n in c.items() if n * f >= 0.3})

        self.uni = shrink(self.uni)
        for table in (self.bi, self.tri):
            for k in list(table):
                table[k] = shrink(table[k])
                if not table[k]:
                    del table[k]
        self.decayed_at = now
        self.dirty = True
        self._changed(None, 0)

    def forget(self, word: str) -> int:
        """Забыть слово: убрать из всех счётчиков (и как продолжение, и как контекст). → сколько записей убрано."""
        w = norm(word)
        n = int(self.uni.pop(w, 0) > 0) + int(self.case.pop(w, None) is not None)
        for table in (self.bi, self.tri):
            for k in list(table):
                if w in table[k]:
                    del table[k][w]
                    n += 1
                if not table[k] or w in k.split(" "):
                    del table[k]
                    n += 1
        self.dirty = self.dirty or n > 0
        self._changed(None, 0)
        return n

    def _changed(self, w: str | None, delta: int):
        self.version += 1
        self.changes.append((self.version, w, delta))
        if len(self.changes) > 256:
            del self.changes[:128]

    def save(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        data = {"uni": self.uni, "bi": {k: dict(v) for k, v in self.bi.items()},
                "tri": {k: dict(v) for k, v in self.tri.items()}, "case": self.case,
                "decayed_at": self.decayed_at, "trial": self.trial}
        text = json.dumps(data, ensure_ascii=False)
        SF.write(path, text)
        self.dirty = False
        last = SF.last_copy(path)
        if not last.exists() or time.time() - last.stat().st_mtime > LAST_COPY_S:
            SF.keep_last(path, text)

    @classmethod
    def load(cls, path: Path, repair: bool = False) -> "UserModel":
        """repair — файл испорчен: отложить его и взять последнюю целую копию (только сама программа при запуске)."""
        if not repair:
            return cls._parse(path)
        if not path.exists():  # файл удалили, чтобы забыть набранное: копия не должна его вернуть
            SF.last_copy(path).unlink(missing_ok=True)
            return cls()
        try:
            return cls._parse(path)
        except SF.BAD as e:
            log.warning("user_model.json испорчен (%s)", type(e).__name__)
        SF.set_aside(path)
        try:
            m = cls._parse(SF.last_copy(path))
        except (OSError, *SF.BAD):
            m = cls()
        m.recovered = ("Файл выученных слов испорчен, " + ("взял последнюю целую копию." if m.uni else "начинаю заново.")
                       + " Прежний файл: data/" + SF.broken_copy(path).name)
        m.dirty = True
        try:  # сразу на диск: упади программа до автосохранения, следующий запуск счёл бы файл удалённым и стёр копию
            m.save(path)
        except OSError:
            log.exception("не записал восстановленный user_model.json")
        return m

    @classmethod
    def _parse(cls, path: Path) -> "UserModel":
        m = cls()
        if path.exists():
            d = SF.read_dict(path)
            m.uni = Counter(d.get("uni", {}))
            for k, v in d.get("bi", {}).items():
                m.bi[k] = Counter(v)
            for k, v in d.get("tri", {}).items():
                m.tri[k] = Counter(v)
            m.case = d.get("case", {})
            m.decayed_at = d.get("decayed_at", 0.0)
            m.trial = {w: list(v) for w, v in d.get("trial", {}).items()}
        return m


def parse_context(text: str) -> tuple[str, str, str, bool, bool]:
    """→ (c2, c1, prefix, sentence_start, ends_with_space).

    prefix — недописанное слово перед курсором (может быть пустым).
    """
    tail = text[-300:]
    parts = _split_sents(tail)
    sent = parts[-1]
    m = TRAILING_WORD_RE.search(sent)
    prefix = m.group(0) if m else ""
    before = sent[: len(sent) - len(prefix)] if prefix else sent
    words = [norm(t) for t in WORD_RE.findall(before)]
    seq = [BOS, BOS] + words
    sentence_start = not words
    ends_space = text[-1:].isspace() if text else True
    return seq[-2], seq[-1], prefix, sentence_start, ends_space


# общая модель дописывает основу по прежнему порогу: с 0.50 у неё на стенде больше промахов (claude −1.6 п.п. верных, T-115)
PUB_STEM_COVER = 0.60


class Predictor:
    def __init__(self, base: BaseModel, user: UserModel | None = None):
        self.base = base
        self.user = user or UserModel()
        # пороги показа
        self.min_conf_word = 0.41     # дописать слово целиком
        self.min_conf_next = 0.40     # предложить следующее слово после пробела
        self.min_conf_extra = 0.60    # продлить подсказку ещё словом
        self.min_support = 3          # сколько раз пара/тройка должна встретиться
        self.stem_cover = 0.50        # общая основа для вариантов с такой суммарной вероятностью (0.60 → 0.50, T-115)
        self.stem_min_conf = 0.0      # T-098: общая основа своей модели не ниже этой уверенности (после поправки на массу)
        # продлить подсказку следующими словами: на стенде вредит (Tab вставляет хвост целиком, неверный — портит
        # весь показ), выключено; было 2 при min_conf_extra 0.6
        self.max_extra_words = 0
        self.min_insert = 2           # подсказку короче (символов) не показывать
        self.next_min_tri = 0         # следующее слово без префикса: опора в триграмме не меньше
        self.short_penalty = 0.02     # +к порогу за каждый символ префикса короче 4
        self.levels_off = ()          # T-146: уровни своей модели, которые не показывать (uni, fix, lex)
        self.tri_min_conf = 0.0       # T-146: порог для уровня tri своей модели
        self._last_m1 = 0.0
        self.ev_prior = 20.0          # T-121, D-072: уверенность tri/uni × m/(m+ev_prior), m — масса слов под префиксом; 0 — выкл
        self.typo_penalty = 1.0       # дополнение при одной ошибке в префиксе: множитель вероятности; 0 — выключено
        self.typo_min_prefix = 3      # исправлять префикс не короче стольких букв
        self.typo_min_conf = 0.6      # порог показа исправления (выше обычного)
        self.typo_min_count = 60      # слово из базы не реже стольких раз (редкие — чаще сами опечатки)
        self.typo_exact_empty = True   # исправлять, только если с набранного начала не начинается ни одно слово
        self.typo_variants = 60       # сколько вариантов префикса перебирать
        self.k = 6.0                  # сглаживание интерполяции (подобрано evaluate.py)
        # опыты на стенде (halfword.bench, отклонены: выигрыш на Claude не повторился на другом окне)
        self.k2: float | None = None  # своё k для биграмм / триграмм (None — self.k)
        self.k3: float | None = None
        self.witten_bell = False      # вес уровня m/(m + k·число разных продолжений) вместо m/(m + k)
        self.morph_bonus = 0.0        # T-083: согласование формы с левым словом (pymorphy3); 0 — выключено
        self.morph_scope = "lemma"    # lemma — менять порядок только среди форм лидера; all — всех кандидатов
        self.banned: set[str] = set()  # не подсказывать (нижний регистр)
        self.doc_weight = 0.0         # вес слов текущего поля; 0 — выключено
        self.layout_fix = False       # подсказка при не той раскладке
        self.layout: LayoutDetector | None = None  # детектор раскладки; пока грузится или нет раскладок — старое правило
        self.snippets: dict[str, str] = {}  # сокращение (нижний регистр) → текст
        # T-091: предсказатель на общей модели (открытые корпуса) со своими порогами и тем же UserModel —
        # подсказывает, только когда своя модель молчит (стенд: +2…+4 п.п. экономии); None — выключено
        self.pub: Predictor | None = None
        # частотный словарь языка (wordfreq из lexicon/): дописать слово, которого нет ни в своих текстах, ни в общей
        # модели; уверенность — доля самого частого слова среди слов словаря с этим началом. Подобрано на стенде
        # (оба окна, с шумом и без, с общей моделью и без); lex_weight 0 — выключено
        self.lex_weight = 1.0         # множитель уверенности словаря
        self.lex_min_prefix = 3       # дописывать начало не короче стольких букв
        self.lex_min_conf = 0.5       # порог показа (после множителя)
        self.lex_max_conf = 0.9       # T-121, D-072: доля выше — под началом одно слово словаря, чаще пишут не слово (код, имя); 1.0 — выкл
        self.lex_unknown_only = False  # только если ни одно слово своей модели не начинается так
        self.lex_before_pub = False   # спрашивать словарь раньше общей модели
        self.lex_stem = True          # нет явного лидера — дописать общую основу частых слов (библ → библиотек)
        self.lexicons: tuple | None = None  # (ru, en) — Lexicon (в приложении — словари детектора раскладки); None — молчит
        self._lex_cache: dict[str, list[tuple[str, float]]] = {}
        self._doc_key = None
        self._doc_uni: Counter = Counter()
        self._doc_bi: dict[str, Counter] = {}
        self._uni_cache: dict[str, list[str]] = {}
        self._ckey = self._cver = None
        # T-086, D-060: решающая модель поверх вариантов своих n-грамм, общей модели и словаря;
        # rerank — функция оценки (rerank.load_score), None — выключено
        self.rerank = None
        self.lm = None          # T-122: языковая модель с деревьями (lm.load); есть — оценивает варианты она
        self.rr_t_rep = 0.4     # заменить показанное слово, если другое вероятнее от стольких
        self.rr_margin = 0.05   # ... и на столько выше показанного
        self.rr_t_new = 0.4     # показать, когда обычная логика молчит
        self.rr_min_rest = 3    # ... если дописать не меньше стольких букв
        # T-199: новая установка, своих текстов нет — показом управляют деревья для новичка (_fresh_pick)
        self.rr_fresh = False
        self.rr_last = None         # последнее решение решающей модели (слово, вероятность, порог, букв дописать) для песочницы
        self.rr_fresh_t = 0.45      # показать вариант с вероятностью от стольких, если дописать rr_min_rest буквы
        self.rr_fresh_step = 0.05   # ... и на столько меньше за каждую следующую букву
        self.rr_fresh_max = 9       # ... до стольких букв: дальше порог не снижается
        self.rr_hist = RR.History()
        self._last_dist = None
        self._uni_top("")  # прогрев: самый дорогой запрос

    def _uni_top(self, prefix: str) -> list[str]:
        if not prefix:  # по всему словарю — самый дорогой запрос, считается раз на модель
            top = getattr(self.base, "_top_all", None)
            if top is None:
                top = self.base._top_all = self.base.top_words(0, len(self.base.vocab), 40)
            return top
        top = self._uni_cache.get(prefix)
        if top is None:
            lo, hi = self.base.prefix_range(prefix)
            top = self.base.top_words(lo, hi, 40)
            if len(self._uni_cache) > 5000:
                self._uni_cache.clear()
            self._uni_cache[prefix] = top
        return top

    # --- кэши по личному словарю: живут, пока не поменялись счёты, база или запреты ---
    def _caches(self):
        """Набрал слово — догоняем кэши по журналу правок (поправить пару записей дешевле, чем строить заново)."""
        u = self.user
        key = (id(u), id(self.base), id(self.banned), len(self.banned))
        if key == self._ckey and u.version == self._cver:
            return
        if key == self._ckey and self._replay(u):
            self._cver = u.version
            self._next_cache = {}
            return
        self._ckey, self._cver = key, u.version
        self._ukeys: list[str] | None = None  # личный словарь по алфавиту — для bisect, как у базы
        # счёты в целых тысячных: сумма не зависит от порядка сложения, и её можно поправить, а не считать заново
        self._umilli: dict[str, int] = {}
        # префикс → (масса униграмм, личные слова по убыванию счёта, все ли, масса базы, личные счёты в тысячных)
        self._uent: dict[str, tuple] = {}
        self._next_cache: dict[tuple, list[str]] = {}

    def _replay(self, u: UserModel) -> bool:
        todo = [c for c in u.changes if c[0] > self._cver]
        if len(todo) != u.version - self._cver or any(w is None for _v, w, _d in todo):
            return False
        for _v, w, delta in todo:
            self._apply(w, delta)
        return True

    def _apply(self, w: str, delta: int):
        """Счёт слова w изменился на delta: поправить индекс и записи префиксов w."""
        if self._ukeys is None:
            return  # записей ещё нет
        u = self.user.uni
        n = u.get(w, 0)
        milli, was = _milli(n), self._umilli.get(w)
        if n > 0:
            if was is None:
                bisect.insort(self._ukeys, w)
            self._umilli[w] = milli
        elif was is not None:
            del self._ukeys[bisect.bisect_left(self._ukeys, w)]
            del self._umilli[w]
            milli = 0
        diff = milli - (was or 0)
        eligible = not (w.startswith("<") or w in self.banned)
        key = lambda x: (-u[x], x)
        for i in range(len(w) + 1):
            k = w[:i]
            ent = self._uent.get(k)
            if ent is None:
                continue
            _mass, lst, full, base, own = ent
            own += diff
            if eligible:
                if w in lst:
                    if delta < 0 and not full:
                        del self._uent[k]  # слово опустилось — на его место может встать любое вне списка
                        continue
                    lst = sorted((x for x in lst if x != w or n > 0), key=key)
                elif n > 0 and (full or delta > 0 and lst and key(w) < key(lst[-1])):
                    lst = sorted(lst + [w], key=key)
                    if not full:
                        lst.pop()
            self._uent[k] = (_mass_of(base, own), lst, full, base, own)

    def _user_words(self, p: str) -> list[str]:
        """Личные слова под префиксом (без перебора всего словаря)."""
        if self._ukeys is None:
            self._ukeys = sorted(self.user.uni)
            self._umilli = {w: _milli(n) for w, n in self.user.uni.items()}
        if not p:
            return self._ukeys
        lo = bisect.bisect_left(self._ukeys, p)
        hi = bisect.bisect_left(self._ukeys, p + "\uffff")
        return self._ukeys[lo:hi]

    def _user_entry(self, p: str, need: int) -> tuple:
        """→ (масса униграмм под префиксом: база + личное, личные слова по убыванию счёта, список полный?).

        По счёту хранятся первые need слов (не меньше 64); не хватило — список строится заново длиннее."""
        ent = self._uent.get(p)
        if ent is not None and (ent[2] or len(ent[1]) >= need):
            return ent
        u = self.user.uni
        words = self._user_words(p)
        lo, hi = self.base.prefix_range(p)
        base, own = float(self.base.cum[hi] - self.base.cum[lo]), sum(map(self._umilli.__getitem__, words))
        ok = [w for w in words if not (w.startswith("<") or w in self.banned)]
        n = max(need, 64)
        key = lambda w: (-u[w], w)
        full = len(ok) <= n
        top = sorted(ok, key=key) if full else heapq.nsmallest(n, ok, key=key)
        if len(self._uent) > 2000:
            self._uent.clear()
        ent = self._uent[p] = (_mass_of(base, own), top, full, base, own)
        return ent

    def _level(self, level: str, key: str, prefix: str) -> tuple[Counter, float]:
        """Счёты слов под префиксом на уровне bi/tri и полная масса под префиксом (униграммы — в _dist)."""
        got: Counter = Counter()
        mass = 0.0
        table = self.base.tri if level == "tri" else self.base.bi
        if key in table:
            total, lst = table[key]
            for w, n in lst:
                if w.startswith(prefix):
                    got[w] += n
            stored = sum(n for _, n in lst)
            matched = sum(got.values())
            # хвост, не попавший в топ, распределяем пропорционально
            mass = matched + (total - stored) * (matched / stored if stored else 0)
        utab = (self.user.tri if level == "tri" else self.user.bi).get(key, {})
        dtab = self._doc_bi.get(key, {}) if level == "bi" else {}
        for w, n in utab.items():
            if w.startswith(prefix):
                got[w] += n * USER_WEIGHT
                mass += n * USER_WEIGHT
        if self.doc_weight:
            for w, n in dtab.items():
                if w.startswith(prefix):
                    got[w] += n * self.doc_weight
                    mass += n * self.doc_weight
        for w in [w for w in got if w.startswith("<") or w in self.banned]:
            del got[w]
        return got, mass

    def distribution(self, c2: str, c1: str, prefix: str) -> tuple[list[tuple[str, float]], Counter]:
        """Интерполяция 3→2→1 грамм. → ([(слово, p)] по убыванию, опора в би/триграммах)."""
        dist, support, _g3 = self._dist(c2, c1, prefix)
        return dist, support

    def _dist(self, c2: str, c1: str, prefix: str, top: int | None = None
              ) -> tuple[list[tuple[str, float]], Counter, Counter]:
        """top — нужны только первые top слов. Тогда из личных слов, которых нет ни в би/триграммах, ни в топе базы,
        ни в поле, считаются только top самых частых: у остальных вероятность — та же доля униграммы, только меньше.
        None — все слова (песочница)."""
        p = prefix.lower()
        self._caches()
        g2, m2 = self._level("bi", c1, p)
        g3, m3 = self._level("tri", c2 + " " + c1, p)
        u, bu, banned = self.user.uni, self.base.uni, self.banned
        m1 = self._user_entry(p, 0)[0]
        btop = self._uni_top(p)
        dtab = {}
        if self.doc_weight:
            dtab = {w: n for w, n in self._doc_uni.items() if w.startswith(p)}
            for n in dtab.values():
                m1 += n * self.doc_weight
        cand = {w for w in btop if w not in banned}
        cand.update(g2, g3)
        cand.update(w for w in dtab if not (w.startswith("<") or w in banned))
        if top is None:
            cand.update(self._user_entry(p, len(u))[1])
        else:
            need = top + len(cand)  # с запасом: лидеры по счёту могут уже быть среди кандидатов
            while True:
                _m, by_count, full = self._user_entry(p, need)[:3]
                extra = [w for w in by_count if w not in cand][:top]
                if len(extra) >= top or full:
                    cand.update(extra)
                    break
                need *= 2
        btop = set(btop)
        self._last_m1 = m1  # T-121: масса под префиксом — для поправки уверенности в _complete
        l2, l3 = self._lambdas(m2, len(g2), m3, len(g3))
        dw = self.doc_weight
        items = []
        for w in cand:
            g1 = bu[w] if w in btop else 0
            if w in u:
                g1 += u[w] * USER_WEIGHT
            if w in dtab:
                g1 += dtab[w] * dw
            p1 = g1 / m1 if m1 else 0.0
            p2 = l2 * (g2.get(w, 0) / m2 if m2 else 0.0) + (1 - l2) * p1
            items.append((w, l3 * (g3.get(w, 0) / m3 if m3 else 0.0) + (1 - l3) * p2))
        # равные вероятности — по слову: иначе порядок зависел бы от хэшей строк и менялся от запуска к запуску
        key = lambda x: (-x[1], x[0])
        dist = sorted(items, key=key) if top is None else heapq.nsmallest(top, items, key=key)
        return dist, g2 + g3, g3

    def _lambdas(self, m2: float, t2: int, m3: float, t3: int) -> tuple[float, float]:
        """Вес биграмм и триграмм в интерполяции по их массе под префиксом (t — сколько разных слов)."""
        k2 = self.k if self.k2 is None else self.k2
        k3 = self.k if self.k3 is None else self.k3
        if self.witten_bell:
            return (m2 / (m2 + k2 * t2) if m2 else 0.0), (m3 / (m3 + k3 * t3) if m3 else 0.0)
        return m2 / (m2 + k2), m3 / (m3 + k3)

    def surface(self, w: str) -> str:
        # Слово, которое корпус видел часто, пишем как в корпусе: личная форма — последний набор и может быть
        # разовым капсом («НЕ», «ВОТ»). Личная форма решает для редких и новых слов.
        if self.base.uni.get(w, 0) >= CASE_TRUST:
            return self.base.case.get(w) or w
        return self.user.case.get(w) or self.base.case.get(w) or w

    def _next_words(self, a: str, b: str) -> list[str]:
        self._caches()
        key = (a, b, self.max_extra_words, self.min_conf_extra, self.min_support, self.k, self.k2, self.k3,
               self.witten_bell)
        if not self.doc_weight and key in self._next_cache:
            return list(self._next_cache[key])
        out = []
        for _ in range(self.max_extra_words):
            dist, sup, _g3 = self._dist(a, b, "", top=1)
            if not dist:
                break
            w, pr = dist[0]
            if pr < self.min_conf_extra or sup[w] < self.min_support or w == NUM:
                break
            out.append(self.surface(w))
            a, b = b, w
        if not self.doc_weight:
            if len(self._next_cache) > 5000:
                self._next_cache.clear()
            self._next_cache[key] = list(out)
        return out

    def _doc_update(self, text: str, prefix: str):
        """Счётчики слов и пар из текста поля перед курсором, без недописанного слова."""
        body = text[:len(text) - len(prefix)] if prefix else text
        key = (len(body), body[-40:])
        if key == self._doc_key:
            return
        self._doc_key = key
        uni: Counter = Counter()
        bi: dict[str, Counter] = defaultdict(Counter)
        for toks in sentences(body[-1500:]):
            prev = BOS
            for t in toks:
                w = norm(t)
                if w != NUM and len(w) >= 3:  # короткие служебные и так есть в корпусе
                    uni[w] += 1
                    bi[prev][w] += 1
                prev = w
        self._doc_uni, self._doc_bi = uni, dict(bi)

    def _snippet(self, text: str, prefix: str) -> Suggestion | None:
        """Своё сокращение целиком перед курсором: «спс» → «спасибо»."""
        full = self.snippets.get(prefix.lower()) if prefix else None
        if not full:
            return None
        return Suggestion(insert=full, word=full, confidence=1.0, level="snippet", whole_word=True,
                          replace=len(prefix))

    def _layout(self, text: str, c2: str, c1: str, sent_start: bool) -> Suggestion | None:
        """Набрано не в той раскладке: «ghbdtn» → «привет», «ащк» → «for»."""
        m = LATIN_TAIL_RE.search(text) or CYR_TAIL_RE.search(text)
        if not m:
            return None
        raw = m.group(0)
        if sum(ch.isalpha() for ch in raw) < 3 or text[:m.start()][-1:] not in ("", " ", "\n", "\t", "(", "«", '"'):
            return None
        low = raw.lower()
        lo, hi = self.base.prefix_range(low)
        self._caches()
        if hi > lo or self._user_words(low):
            return None  # так начинается слово и в этой раскладке
        conv = raw.translate(EN2RU if m.re is LATIN_TAIL_RE else RU2EN)
        if not WORD_RE.fullmatch(conv):
            return None
        dist, _sup, _g3 = self._dist(c2, c1, conv, top=1)
        if not dist:
            return None
        w, pr = dist[0]
        if self.base.uni.get(w, 0) < 5 or (w != conv.lower() and pr < self.min_conf_word):
            return None
        word = match_case(self.surface(w), conv, sent_start)
        # как у детектора (D-067): набранное целиком слово переводим ровно, без пробела; обрывок дописан — с пробелом
        return Suggestion(insert=word, word=word, confidence=pr, level="layout", whole_word=w != conv.lower(),
                          replace=len(raw))

    def bigram_prob(self, a: str, b: str) -> float:
        """P(b | a) по биграммам базы и набранного (нижний регистр) — для детектора раскладки."""
        total, lst = self.base.bi.get(a, (0, ()))
        n = next((c for w, c in lst if w == b), 0)
        u = self.user.bi.get(a) or {}
        tot = total + sum(u.values()) * USER_WEIGHT
        return (n + u.get(b, 0) * USER_WEIGHT) / tot if tot else 0.0

    def word_count(self, w: str) -> int:
        """Сколько раз слово (нижний регистр) встретилось в базовой и личной модели — для детектора раскладки."""
        return self.base.uni.get(w, 0) + self.user.uni.get(w, 0)

    def _layout_fix(self, text: str) -> Suggestion | None:
        """Детектор раскладки: слово в процессе набора или уже закрытое разделителем (тогда insert с ним же)."""
        fix = self.layout.detect(text)
        if fix is None:
            return None
        return Suggestion(insert=fix.insert, word=fix.insert.strip(), confidence=fix.margin, level="layout",
                          whole_word=fix.complete, replace=fix.erase, fix=fix)  # переведено ровно набранное — без пробела (D-066)

    def suggest(self, text: str, layout_text: str | None = None) -> Suggestion | None:
        """layout_text — текст для детектора раскладки, если он короче text (после «нижней границы»: что уже
        отменили или отклонили). Пустая строка — раскладку не проверять."""
        c2, c1, prefix, sent_start, ends_space = parse_context(text)
        self.rr_last = None
        if prefix and self.snippets:
            s = self._snippet(text, prefix)
            if s:
                return s
        if self.layout_fix and text:
            if self.layout is not None:
                s = self._layout_fix(text if layout_text is None else layout_text)
            else:
                s = None if ends_space else self._layout(text, c2, c1, sent_start)
            if s:
                return s
        if prefix and (prefix[-1] in "-'’" or prefix.isdigit()):
            return None
        if self.doc_weight:
            self._doc_update(text, prefix)
        if not prefix and text and not ends_space:
            return None
        s = self._complete(c2, c1, prefix, sent_start)
        if s is not None and (s.level in self.levels_off or (s.level == "tri" and s.confidence < self.tri_min_conf)):
            s = None  # T-146: у слабой своей модели эти подсказки чаще мимо (стенд и журнал)
        if (s is None and self.typo_penalty > 0 and len(prefix) >= self.typo_min_prefix
                and "fix" not in self.levels_off):
            s = self._typo_fix(c2, c1, prefix, sent_start)
        lex = self.lex_weight > 0 and self.lexicons is not None and prefix and "lex" not in self.levels_off
        if s is None and lex and self.lex_before_pub:
            s = self._lex(prefix, sent_start)
        if s is None and self.pub is not None:
            s = self.pub.suggest(text, "")
            if s is not None and s.level in ("tri", "uni", "stem"):
                s.level = "pub"
        if s is None and lex and not self.lex_before_pub:
            s = self._lex(prefix, sent_start)
        if self.rerank is not None and text.strip() and (s is None or (s.level in RR.LEVELS and not s.replace)):
            pick = self._fresh_pick if self.fresh_on() else self._rerank_pick
            s = pick(text, c2, c1, prefix, sent_start, s)
        return s

    # --- решающая модель (T-086, D-060) ---
    def _dist_key(self, c2: str, c1: str, prefix: str) -> tuple:
        return (c2, c1, prefix.lower(), self.user.version, id(self.banned), len(self.banned))

    def _cand_dist(self, c2: str, c1: str, prefix: str) -> tuple:
        """Топ-10 вариантов с опорой: из _complete этого же запроса, иначе посчитать."""
        key = self._dist_key(c2, c1, prefix)
        if self._last_dist is None or self._last_dist[0] != key:
            dist, sup, sup3 = self._dist(c2, c1, prefix, top=RR.K)
            self._last_dist = (key, dist, sup, sup3)
        return self._last_dist[1][:RR.K], self._last_dist[2], self._last_dist[3]

    def _lex_list(self, prefix: str) -> list[tuple[str, float]]:
        low = prefix.lower().replace("ё", "е")
        if not prefix or self.lexicons is None or len(low) < self.lex_min_prefix or not low.isalpha():
            return []
        if low not in self._lex_cache:
            if len(self._lex_cache) > 5000:
                self._lex_cache.clear()
            lexs = self.lexicons
            lex = lexs[0] if CYR_TAIL_RE.search(low[-1]) else lexs[1] if len(lexs) > 1 else None
            self._lex_cache[low] = lex_best(lex, low, self.banned) if lex is not None else []
        return self._lex_cache[low][:RR.K]

    def _rerank_pick(self, text: str, c2: str, c1: str, prefix: str, sent_start: bool,
                     s: Suggestion | None) -> Suggestion | None:
        words, X = RR.features(self, text, c2, c1, prefix, sent_start, s)
        if not words:
            return s
        if self.lm is not None:
            sc = self.lm.score(X)
        else:
            score = self.rerank
            sc = [score(x) for x in X]
        j = max(range(len(sc)), key=sc.__getitem__)
        pj = 1.0 / (1.0 + math.exp(-sc[j]))
        self.rr_last = (words[j], pj, self.rr_t_new if s is None else self.rr_t_rep, len(words[j]) - len(prefix))
        if s is not None:
            if X[j][24]:
                return s
            pb = max((sc[i] for i in range(len(sc)) if X[i][24]), default=None)
            pb = 1.0 / (1.0 + math.exp(-pb)) if pb is not None else 0.0
            if not (pj >= self.rr_t_rep and pj - pb >= self.rr_margin):
                return s
        elif pj < self.rr_t_new or len(words[j]) - len(prefix) < self.rr_min_rest:
            return None
        word = match_case(self.surface(words[j]), prefix, sent_start)
        return Suggestion(insert=word[len(prefix):], word=word, confidence=pj, level="rr", whole_word=True)

    def fresh_on(self) -> bool:
        """Деревья новой установки учились при пустой модели своих текстов и вместе с общей: без этого не их случай."""
        return self.rr_fresh and self.lm is not None and self.pub is not None and not self.base.uni

    def _fresh_pick(self, text: str, c2: str, c1: str, prefix: str, sent_start: bool,
                    s: Suggestion | None) -> Suggestion | None:
        """T-199: обычная логика только предлагает варианты, а показ решает вероятность самого вероятного. Порог тем
        ниже, чем длиннее вставка: длинную выгодно предложить и при меньшей уверенности."""
        words, X = RR.features(self, text, c2, c1, prefix, sent_start, s)
        if not words:
            return None
        more = RR.fresh_cols(self, prefix, s)
        sc = self.lm.fresh_score([x + more for x in X])
        j = max(range(len(sc)), key=sc.__getitem__)
        p = 1.0 / (1.0 + math.exp(-sc[j]))
        rest = len(words[j]) - len(prefix)
        need = self.rr_fresh_t - self.rr_fresh_step * max(0, min(rest, self.rr_fresh_max) - self.rr_min_rest)
        self.rr_last = (words[j], p, need, rest)
        if rest < self.rr_min_rest or p < need:
            return None
        word = match_case(self.pub.surface(words[j]), prefix, sent_start)  # большие буквы имён знает общая модель
        return Suggestion(insert=word[len(prefix):], word=word, confidence=p, level="rr", whole_word=True)

    def _lex(self, prefix: str, sent_start: bool) -> Suggestion | None:
        """Дописать слово по частотному словарю языка: запасной уровень, когда все модели молчат."""
        low = prefix.lower().replace("ё", "е")
        if len(low) < self.lex_min_prefix or not low.isalpha():
            return None
        if self.lex_unknown_only:
            self._caches()
            lo, hi = self.base.prefix_range(prefix.lower())
            if hi > lo or self._user_words(prefix.lower()):
                return None
        if low not in self._lex_cache:
            if len(self._lex_cache) > 5000:
                self._lex_cache.clear()
            lexs = self.lexicons
            lex = lexs[0] if CYR_TAIL_RE.search(low[-1]) else lexs[1] if len(lexs) > 1 else None
            self._lex_cache[low] = lex_best(lex, low, self.banned) if lex is not None else []
        got = self._lex_cache[low]
        if not got:
            return None
        w, share = got[0]
        conf = share * self.lex_weight
        if share > self.lex_max_conf:
            return None
        if conf >= self.lex_min_conf:
            if len(w) - len(low) < max(1, self.min_insert):
                return None
            word = match_case(self.surface(_yo_form(w, self.base.uni)), prefix, sent_start)
            return Suggestion(insert=word[len(prefix):], word=word, confidence=conf, level="lex", whole_word=True)
        if not self.lex_stem:
            return None
        group, cover = [], 0.0
        for cand, cp in got:
            group.append(cand)
            cover += cp * self.lex_weight
            if cover >= self.stem_cover:
                break
        if cover < self.stem_cover:
            return None
        stem = os.path.commonprefix(group)
        if len(stem) - len(low) < max(2, self.min_insert):
            return None
        stem = match_case(stem, prefix, sent_start)
        return Suggestion(insert=stem[len(prefix):], word=stem, confidence=cover, level="lex", whole_word=False)

    def _typo_fix(self, c2: str, c1: str, prefix: str, sent_start: bool) -> Suggestion | None:
        """В набранном начале слова одна ошибка: стереть его и вставить слово целиком."""
        low = prefix.lower()
        self._caches()
        if self.base.uni.get(low, 0) or low in self.user.uni:
            return None  # набрано настоящее слово
        if self.typo_exact_empty:
            lo, hi = self.base.prefix_range(low)
            if hi > lo or self._user_words(low):
                return None
        base_uni, user_uni, banned = self.base.uni, self.user.uni, self.banned
        found = []
        for v in typo.prefix_variants(low, self.typo_variants):
            top = self._uni_top(v)
            best = max((base_uni[w] for w in top if w not in banned), default=0)
            if best >= self.typo_min_count:
                found.append((best, v))
        if not found:
            return None
        found.sort(reverse=True)
        pick = None
        for _n, v in found[:3]:
            dist, _sup, _g3 = self._dist(c2, c1, v, top=1)
            if not dist:
                continue
            w, pr = dist[0]
            pr *= self.typo_penalty
            if base_uni.get(w, 0) >= self.typo_min_count and (pick is None or pr > pick[1]):
                pick = (w, pr)
        if pick is None or pick[1] < self.typo_min_conf:
            return None
        word = match_case(self.surface(pick[0]), prefix, sent_start)
        return Suggestion(insert=word, word=word, confidence=pick[1], level="fix", whole_word=True,
                          replace=len(prefix))

    def _complete(self, c2: str, c1: str, prefix: str, sent_start: bool) -> Suggestion | None:
        """Дописать слово или следующее по префиксу, как набрано."""
        dist, sup, sup3 = self._dist(c2, c1, prefix, top=RR.K)  # лидер и до 8 вариантов для общей основы
        self._last_dist = (self._dist_key(c2, c1, prefix), dist, sup, sup3)  # пул решающей модели (топ-10)
        dist = dist[:8]
        if not dist:
            return None
        low = prefix.lower()
        w, pr = dist[0]
        if self.morph_bonus > 0 and c1:  # формы одной леммы: выбираем согласованную с левым словом
            w, pr = morph.rerank(dist, c1, self.morph_bonus, self.morph_scope)[0]
        if w == low:
            return None
        if not prefix:
            if (pr < self.min_conf_next or sup[w] < self.min_support or sup3[w] < self.next_min_tri
                    or w == NUM):
                return None
        if prefix and self.ev_prior > 0:
            # T-121: под префиксом мало известных слов — вероятно, пишут незнакомое (при 0.9+ было 10% верных)
            pr *= self._last_m1 / (self._last_m1 + self.ev_prior)
        if prefix:
            # короткий префикс — нужна большая уверенность
            need = self.min_conf_word + max(0, 4 - len(prefix)) * self.short_penalty
        else:
            need = self.min_conf_next
        if pr >= need:
            word = match_case(self.surface(w), prefix, sent_start)
            insert = word[len(prefix):]
            extra = self._next_words(c1, w)
            if extra:
                insert += " " + " ".join(extra)
            if len(insert.strip()) < max(1, self.min_insert):
                return None
            return Suggestion(insert=insert, word=word, confidence=pr,
                              level="tri" if sup[w] else "uni", whole_word=True)
        if not prefix:
            return None
        # нет явного лидера — дописываем общую основу (докум → документ)
        group, cover = [], 0.0
        for cand, cp in dist[:8]:
            group.append(cand)
            cover += cp
            if cover >= self.stem_cover:
                break
        if cover < self.stem_cover or low in group:
            return None
        stem = os.path.commonprefix(group)
        if len(stem) - len(low) < max(2, self.min_insert):
            return None
        stem = match_case(stem, prefix, sent_start)
        if self.ev_prior > 0:
            # T-121: редкое слово, не прошедшее порог целиком, показывается началом (без пробела: подойдёт и другая
            # форма), но уверенность честная — с той же поправкой на массу под префиксом
            cover *= self._last_m1 / (self._last_m1 + self.ev_prior)
        if cover < self.stem_min_conf:
            return None  # T-098: при малой истории основа по одному-двум словам чаще мимо
        return Suggestion(insert=stem[len(prefix):], word=stem, confidence=cover,
                          level="stem", whole_word=False)

    def learn_from(self, text_before_sep: str) -> tuple[str, str, str] | None:
        """Вызывать, когда слово закончено (набран разделитель). → (c2, c1, слово) выученного — для unlearn."""
        c2, c1, prefix, _, _ = parse_context(text_before_sep.rstrip())
        if prefix and not prefix.isdigit() and not is_open_email(prefix):
            if self.layout is not None and self.layout.is_wrong_layout(prefix):
                return None  # «ghbdtn» вместо «привет» — не слово, учить нечего
            self.rr_hist.add(prefix.lower())
            self.user.learn(c2, c1, prefix)
            return c2, c1, prefix
        return None
