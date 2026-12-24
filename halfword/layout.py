"""Набрано не в той раскладке: «ghbdtn» → «привет», «ащк» → «for».

Без WinAPI: таблица клавиш, частотные словари, символьная модель языка и решение по цепочке слов.
Слово оценивается в обеих раскладках — как слово своего языка (частота в словаре или в текстах
человека) или, если его нет в словаре, по буквенным тройкам. Перевод должен быть заметно правдоподобнее
набранного. Короткие слова (я = z, не = yt) исправляются только вместе с уверенным соседом.
"""
from __future__ import annotations

import bisect
import gzip
import math
import re
from array import array
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Callable, Iterable

LEXICON_DIR = Path(__file__).resolve().parent / "lexicon"

# US QWERTY ↔ русская ЙЦУКЕН по клавишам: без Shift, с Shift, Shift-цифры
EN_KEYS = "`qwertyuiop[]asdfghjkl;'zxcvbnm,./" + '~QWERTYUIOP{}ASDFGHJKL:"ZXCVBNM<>?' + "@#$^&|"
RU_KEYS = "ёйцукенгшщзхъфывапролджэячсмитьбю." + "ЁЙЦУКЕНГШЩЗХЪФЫВАПРОЛДЖЭЯЧСМИТЬБЮ," + '"№;:?/'

CYR = "А-Яа-яЁё"
# после этих английских слов одна буква — обозначение («type c», «plan b», «vitamin d»), а не «и», «с», «в»
LABEL_WORDS = frozenset("type plan vitamin class grade side option point part version level section tier group "
                        "item case variant step phase stage round sheet row column table figure fig app page".split())
# технический токен, набранный в русской раскладке: «ПшеРги» → GitHub, «ьфштюзн» → main.py, «ч86» → x86 (T-127)
TECH_EXT = frozenset("py js ts jsx tsx json md txt env yml yaml toml ini cfg log csv xml html htm css scss sh bat ps1 exe "
                     "dll so zip gz tar png jpg jpeg gif svg pdf doc docx xlsx com org net ru io dev app ai me info".split())
TECH_PREFIX = frozenset("x h arm mp ps rtx gtx rx win py utf sha md ipv ddr usb hdmi gpt av vp i gen lga am vga sd "
                        "ssd hdd pcie wifi ios gta".split())
TECH_SUFFIX = frozenset("p k hz khz mhz ghz w kw gb mb tb kb fps px ms ns ppi dpi bit x".split())
# русские единицы, порядковые окончания и сокращения после цифр: «100р», «12ч», «5кг», «2й», «3д»
RU_UNIT = frozenset("р к м г ч л т с д х ш й я е ю ми го ый ой ий ая ое ые ом ем мб гб кб тб кг км мм см мл "
                    "мин сек шт руб тыс млн млрд год лет гц вт кв ти".split())
TECH_SHAPES = (
    ("version", re.compile(r"^v?\d+(?:\.\d+)+(?:-[a-z]+\d*)?$")),                     # v2.1.3, 127.0.0.1, 1.2.3-beta
    ("win_path", re.compile(r"^[A-Za-z]:\\")),                                     # C:\Users
    ("path", re.compile(r"^~?/\.?\w")),                                             # ~/.profile
)
# русский сленг в начале строки: «v,? gjpdjybv» → «мб, позвоним» (T-127); переводим только в кириллицу
SLANG = frozenset("мб хз кст пжлст пж ок спс щас ща норм плз крч оч".split())
# имена из кода и команды без гласных: их начало совпадает с русским словом («fcnt» = «асте», «pthr» = «зерк»), а в
# английском словаре их нет. Посреди слова такие не переводим, ждём следующую букву или пробел (T-178), а законченное
# переводим только вместе с соседом, который точно набран не в той раскладке
CODE_NAMES = ("fcntl", "pthread", "pthreads", "gmtime", "cfg")
EMAIL_LAT_RE = re.compile(r"[A-Za-z0-9_.+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.([A-Za-z]{2,6})")
URLISH_RE = re.compile(r"://|^www\.|@.*\.|[\\_]|\w/\w|\.(?:com|org|net|ru|io|py|js|json|md|txt|exe|html)\b", re.I)


class KeyMap:
    """Пары символов по клавишам двух раскладок (en[i] и ru[i] — одна клавиша)."""

    def __init__(self, en: str = EN_KEYS, ru: str = RU_KEYS):
        if len(en) != len(ru):
            raise ValueError("раскладки разной длины")
        self.en, self.ru = en, ru
        self.en2ru = str.maketrans(en, ru)
        self.ru2en = str.maketrans(ru, en)
        # латинские символы, которые в русской раскладке — буквы: , . ; ' [ ] ` и их Shift-пары
        self.lat_extra = "".join(e for e, r in zip(en, ru) if r.isalpha() and not e.isalpha())
        self.lat_core = re.compile(r"^(?:[A-Za-z%s]+(?:-[A-Za-z%s]+)*)$" % ((re.escape(self.lat_extra),) * 2))
        self.cyr_core = re.compile(rf"^[{CYR}]+(?:-[{CYR}]+)*$")
        self.lat_chars = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ") | set(self.lat_extra)

    def convert(self, s: str, to_cyr: bool) -> str:
        return s.translate(self.en2ru if to_cyr else self.ru2en)


class CharModel:
    """Буквенные тройки языка со сглаживанием — оценка слов, которых нет в словаре."""

    K = 4.0

    def __init__(self, words: Iterable[tuple[str, float]]):
        tri, ctx2, bi, ctx1, uni = Counter(), Counter(), Counter(), Counter(), Counter()
        for w, wt in words:
            s = "^^" + w + "$"
            for i in range(2, len(s)):
                tri[s[i - 2:i + 1]] += wt
                ctx2[s[i - 2:i]] += wt
                bi[s[i - 1:i + 1]] += wt
                ctx1[s[i - 1]] += wt
                uni[s[i]] += wt
        self.tri, self.ctx2, self.bi, self.ctx1 = tri, ctx2, bi, ctx1
        total = sum(uni.values())
        self.uni = {c: n / total for c, n in uni.items()}
        self.floor = 0.5 / total

    def mean_log2(self, w: str) -> float:
        """Средний log2 вероятности буквы (с концом слова). Слово языка ≈ −3…−4, мусор ≈ −7 и ниже."""
        s = "^^" + w + "$"
        k, total = self.K, 0.0
        for i in range(2, len(s)):
            c = s[i]
            p1 = self.uni.get(c, self.floor)
            p2 = (self.bi.get(s[i - 1:i + 1], 0) + k * p1) / (self.ctx1.get(s[i - 1], 0) + k)
            p3 = (self.tri.get(s[i - 2:i + 1], 0) + k * p2) / (self.ctx2.get(s[i - 2:i], 0) + k)
            total += math.log2(p3)
        return total / (len(s) - 2)


class _Words(Sequence):
    """Отсортированные слова одной строкой со смещениями: в 6 раз меньше памяти, чем список строк."""

    def __init__(self, words: list[str]):
        self.text = "\n".join(words) + "\n"
        self.off = array("I", [0])
        for w in words:
            self.off.append(self.off[-1] + len(w) + 1)

    def __len__(self):
        return len(self.off) - 1

    def __getitem__(self, i):
        if isinstance(i, slice):
            return [self[k] for k in range(*i.indices(len(self)))]
        if i < 0:
            i += len(self)
        return self.text[self.off[i]:self.off[i + 1] - 1]


class Lexicon:
    """Частотный словарь языка: слово → Zipf (log10 частоты на миллиард слов)."""

    CHAR_WORDS = 40_000

    def __init__(self, freq: dict[str, float]):
        words = sorted(freq)
        self.sorted = _Words(words)
        self.z = array("H", (round(freq[w] * 100) for w in words))
        top = sorted(freq.items(), key=lambda kv: -kv[1])[: self.CHAR_WORDS]
        self.chars = CharModel(top)

    @classmethod
    def load(cls, lang: str, path: Path | None = None) -> "Lexicon":
        path = path or LEXICON_DIR / f"{lang}.txt.gz"
        freq: dict[str, float] = {}
        with gzip.open(path, "rt", encoding="utf-8") as f:
            for line in f:
                w, _, z = line.rstrip("\n").partition("\t")
                if w:
                    freq[w] = int(z) / 100
        return cls(freq)

    @property
    def freq(self) -> dict[str, float]:
        """Словарь целиком (для тестов и стенда; в работе не нужен)."""
        return {self.sorted[i]: self.z[i] / 100 for i in range(len(self.sorted))}

    def zipf(self, w: str) -> float:
        i = bisect.bisect_left(self.sorted, w)
        return self.z[i] / 100 if i < len(self.sorted) and self.sorted[i] == w else 0.0

    def has_prefix(self, p: str) -> bool:
        i = bisect.bisect_left(self.sorted, p)
        return i < len(self.sorted) and self.sorted[i].startswith(p)

    def best_with_prefix(self, p: str, limit: int = 3000) -> tuple[str, float] | None:
        """Самое частое слово, начинающееся с p."""
        i = bisect.bisect_left(self.sorted, p)
        best = None
        for k in range(i, min(len(self.sorted), i + limit)):
            w = self.sorted[k]
            if not w.startswith(p):
                break
            if best is None or self.z[k] > best[1]:
                best = (w, self.z[k])
        return (best[0], best[1] / 100) if best else None


@dataclass
class Params:
    """Пороги; подобраны стендом `halfword.evaluate_layout`."""
    corp_base: float = 1.5      # слово из текстов человека, встреченное c раз: zipf = base + log10(c)
    corp_min: int = 2
    corp_cap: float = 5.0
    unk_mid: float = -3.6       # средний log2 буквы, при котором незнакомое слово оценивается в unk_at
    unk_at: float = 1.0
    unk_slope: float = 0.8
    unk_cap: float = 2.0        # незнакомое слово не правдоподобнее редкого словарного
    short_unknown: float = 0.0  # оценка незнакомого слова из 1–2 букв: буквенные тройки на нём врут
    wrong_margin: float = 1.6   # слово ≥3 букв точно не в той раскладке
    conv_min: float = 0.8       # и перевод хоть сколько-то похож на слово
    own_known: float = 3.0      # набранное — частое слово своего языка: нужен перевес strong_margin
    strong_margin: float = 3.0
    short_margin: float = 1.0   # короткое слово идёт в цепочку с таким перевесом
    suggest_total: float = 1.6  # сумма по цепочке для подсказки
    auto_total: float = 2.5     # и для автозамены
    auto_conv_known: float = 2.0  # в цепочке есть слово ≥3 букв, перевод которого в словаре с такой частотой
    auto_long_letters: int = 5  # длинное слово, которого нет в словаре, — автозамена по буквам
    auto_long_margin: float = 3.5
    long_margin: float = 3.0    # слово ≥5 букв: перевод может быть и незнакомым (опечатка, сленг), если перевес большой
    strip_penalty: float = 1.5  # за каждый , . ; ' [ ] вокруг «английского» слова, кроме точки/запятой в конце
    ru2en_short_letters: int = 4 # и короткое слово — только в частое английское с большим перевесом
    ru2en_short_z: float = 3.5
    ru2en_short_margin: float = 4.5  # 5.0 не пускало «ефи» → tab (перевес 4.52), стенд 4.5: ложных не больше (T-132)
    ru2en_extra: float = 1.0  # русский текст основной: в английский переводить с бо́льшим перевесом
    ctx_bonus: float = 0.5      # перед цепочкой слова языка перевода
    # язык сообщения: цепочка только из «сомнительных» слов (короткие «yf», «c») переводится, если до неё в строке
    # слов языка перевода не меньше такой доли; 0 — выключено. Подобрано на наборах public, mixed, notes, tg
    prior_share: float = 0.5
    prior_min: int = 1          # и их не меньше стольких
    prior_total: float = 2.5    # сумма перевесов цепочки
    prior_conv_z: float = 3.0   # каждое слово цепочки в переводе не реже такой частоты
    lookback: int = 1           # исправляя цепочку, захватить короткие «сомнительные» слова до неё через столько
                                # верных слов другого языка («b language b python»); 0 — выключено
    ngram_min: float = 0.01     # короткое слово: перевод — частое продолжение левого слова (P ≥ этого); 0 — выключено
    ngram_total: float = 1.0    # и сумма перевесов цепочки не меньше
    prior_en_extra: float = 4.0
    short_auto_total: float = 3.0  # цепочку по языку сообщения или продолжению фразы — автозаменой при таком
                                   # перевесе; 0 — только подсказкой  # перевод в английский — сумма перевесов больше на столько («ща» в английской фразе)
    max_chunks: int = 8
    # короткое слово-связка на стыке языков («main b stable» → «main и stable», «f это» → «а это» в начале строки):
    # слово из стольких букв, перевод — частое слово (zipf не ниже), набранное само не частое слово своего языка
    short_letters: int = 2
    short_conv_z: float = 5.5
    short_own_max: float = 6.0   # «a», «i» в английском — настоящие слова, их не трогаем
    short_cyr_own: float = 2.0   # кириллица перед цепочкой с такой частотой — слово («ща», «мб»), её не переводим
    # «main b»: сразу после пробела за коротким словом (now), только когда следом набрано слово той же раскладки
    # (later), или выключено (off)
    island_now: str = "now"
    island_switch: bool = True   # после исправления «b» → «и» переключить раскладку на русскую
    tech: bool = True            # технические токены в русской раскладке («ПшеРги», «ьфштюзн», «ч86») — T-127
    tech_margin: float = 4.0     # их перевес (автозамена)
    tech_own_max: float = 0.5    # набранное по буквенным тройкам не похоже на русское слово (оценка ниже)
    tech_part_z: float = 2.0     # части «main.py», «GitHub» — английские слова не реже такой частоты
    slang: bool = True           # сленг в начале строки перед цепочкой («v,? gjpdjybv» → «мб, позвоним»)
    # перевод в латиницу, которого нет в английском словаре и который знаком только по своим текстам, а по буквенным
    # тройкам на английское не похож (оценка ниже этой), — не автозаменой, а подсказкой: такой счёт бывает выученным
    # мусором (русское слово однажды ушло в поле английскими буквами), и автозамена по нему меняет русское слово на
    # мусор и переключает раскладку. Обычные латинские термины по буквам похожи на английские и исправляются, как раньше
    # автозамена посреди слова, не дожидаясь пробела (T-176): букв не меньше стольких, перевод — начало слова не реже
    # такой частоты, а набранное по буквенным тройкам на свой язык не похоже. Мягче — ловит и русские опечатки
    inword_letters: int = 4
    inword_z: float = 3.5
    inword_own_max: float = -0.5
    # слово не из словаря (сленг, новая форма) — по одним буквам, только в русский: букв не меньше стольких, набранное
    # на английское не похоже совсем, перевод похож на русское слово (T-177). Мягче — срабатывает на опечатках; в
    # английский не делаем: у русских слов с опечаткой ложных на порядок больше
    inword_chars_letters: int = 5   # 0 — выключено
    inword_chars_own_max: float = -2.5
    inword_chars_conv_min: float = 0.5
    ru2en_personal_chars: float = -1.0  # стенд: notes R3+ 97.8% против 97.9% без правила, остальные наборы без изменений


@dataclass
class LayoutFix:
    erase: int        # стереть столько символов перед курсором
    insert: str       # и вставить это
    original: str     # что стёрто — для отмены
    to_cyr: bool      # перевод в русскую раскладку (False — в английскую)
    words: int        # слов в исправлении
    margin: float     # уверенность: сумма перевесов по словам
    auto: bool        # уверенно настолько, что можно исправить без подтверждения
    closed: bool = True  # слово закончено разделителем; False — подсказка посреди слова
    switch: bool = True  # переключить раскладку окна на язык перевода; False — человек уже пишет в нужной
                         # («main b stable»: «b» исправлено задним числом, окно остаётся английским)
    complete: bool = False  # недописанное слово дописано до целого («приве» -> «привет»): после него пробел


@dataclass
class _Tok:
    start: int        # смещение куска в тексте
    end: int
    to_cyr: bool | None  # None — не слово для перевода (ссылка, код, цифры, смешанные буквы)
    core: str = ""    # слово без окружающей пунктуации
    conv: str = ""    # перевод куска целиком
    conv_core: str = ""
    letters: int = 0
    margin: float = 0.0
    conv_z: float = 0.0
    own_z: float = 0.0
    status: str = "right"  # wrong / unsure / right / stop
    never: bool = False    # слово в исключениях: само не исправляется, но ручная клавиша его переводит
    tech: bool = False     # технический токен (GitHub, main.py, x86), набранный в русской раскладке


class LayoutDetector:
    """Решение «набрано не в той раскладке» по тексту перед курсором."""

    def __init__(self, ru: Lexicon | None = None, en: Lexicon | None = None, keymap: KeyMap | None = None,
                 known: Callable[[str], int] | None = None, never: Iterable[str] = (),
                 params: Params | None = None, bigram: Callable[[str, str], float] | None = None):
        self.ru = ru or Lexicon.load("ru")
        self.en = en or Lexicon.load("en")
        self.keys = keymap or KeyMap()
        self.known = known or (lambda w: 0)   # счёт слова в текстах человека (нижний регистр)
        self.never = {w.lower() for w in never}
        self.p = params or Params()
        self._cache: dict[str, _Tok] = {}
        self.bigram = bigram  # (левое слово, слово) → P(слово | левое) по своим текстам, нижний регистр

    # --- оценка слова -------------------------------------------------------------------------
    def word_score(self, w: str, cyr: bool) -> tuple[float, float]:
        """→ (оценка, частота в словаре/текстах). Оценка ≈ Zipf для знакомых, ниже — для мусора."""
        p, low = self.p, w.lower()
        lex = self.ru if cyr else self.en
        z = lex.zipf(low)
        c = self.known(low)
        if c >= p.corp_min:
            z = max(z, min(p.corp_cap, p.corp_base + math.log10(c)))
        if z > 0:
            return z, z
        if "-" in low.strip("-"):  # «кто-то»: в словаре части по отдельности
            parts = [self.word_score(part, cyr) for part in low.split("-") if part]
            return min(s for s, _ in parts), min(zz for _, zz in parts)
        if len(low) <= 2:
            return p.short_unknown, 0.0
        m = lex.chars.mean_log2(low)
        return min(p.unk_cap, p.unk_at + p.unk_slope * (m - p.unk_mid)), 0.0

    def _tok(self, chunk: str, start: int) -> _Tok:
        t = self._cache.get(chunk)
        if t is None:
            t = self._analyze(chunk)
            if len(self._cache) > 4096:
                self._cache.clear()
            self._cache[chunk] = t
        return _Tok(start, start + len(chunk), t.to_cyr, t.core, t.conv, t.conv_core, t.letters,
                    t.margin, t.conv_z, t.own_z, t.status, t.never, t.tech)

    def _analyze(self, chunk: str) -> _Tok:
        t = _Tok(0, len(chunk), None, status="stop")
        has_lat = any(ch in self.keys.lat_chars and ch.isalpha() for ch in chunk)
        has_cyr = any("а" <= ch.lower() <= "я" or ch in "Ёё" for ch in chunk)
        if has_cyr and not has_lat and self.p.tech:
            tech = self._tech(chunk)
            if tech is not None:
                return tech
        if has_lat == has_cyr or any(ch.isdigit() for ch in chunk) or URLISH_RE.search(chunk):
            return t
        to_cyr = has_lat
        core = self._core(chunk, to_cyr)
        if not core:
            return t
        lead = chunk.index(core)
        trail = chunk[lead + len(core):]
        # заглавные Ж Б Ю Э Х Ъ Ё в «сщььшеЖ» — это Shift+; и т.п. другой раскладки, а не регистр
        cased = [ch for ch in core if ch.isalpha() and self.keys.convert(ch, to_cyr).isalpha()]
        if any(ch.isupper() for ch in cased[1:]) and not all(ch.isupper() for ch in cased):
            return t  # iPhone, GitHub: смешанный регистр — имя, а не ошибка
        caps = len(cased) >= 3 and all(ch.isupper() for ch in cased)
        conv_core = self.keys.convert(core, to_cyr)
        conv = self.keys.convert(chunk, to_cyr)
        conv_word = conv_core.strip(".,;:?!\"'")
        if to_cyr and core[-1] in ",." and not self._word_known(conv_core, True) \
                and self._word_known(conv_core[:-1], True):
            # «ghbdtn,» — запятая набрана той же клавишей, что в русской: оставить запятую
            conv_word = conv_core[:-1]
            conv = self.keys.convert(chunk[:lead], True) + conv_word + core[-1] + self.keys.convert(trail, True)
        letters = sum(ch.isalpha() for ch in conv_word)
        own, own_z = self._own_score(core, to_cyr)
        cs, conv_z = self.word_score(conv_word, to_cyr) if conv_word else (-3.0, 0.0)
        p = self.p
        t.to_cyr, t.core, t.conv, t.conv_core, t.letters = to_cyr, core, conv, conv_word, letters
        t.margin, t.conv_z, t.own_z = cs - own, conv_z, own_z
        if letters >= 3:
            if own_z >= p.own_known and t.margin < p.strong_margin:
                # частое слово своего языка: само не исправляем, но в цепочку с уверенным соседом идёт
                t.status = "unsure" if t.margin >= p.wrong_margin else "right"
            elif t.margin >= p.wrong_margin + (0 if to_cyr else p.ru2en_extra) and (
                    cs >= p.conv_min or letters >= 5 and t.margin >= p.long_margin):
                # русская опечатка из 3–4 букв легко «переводится» в редкое английское слово
                short_en = not to_cyr and letters <= p.ru2en_short_letters and not (
                    conv_z >= p.ru2en_short_z and t.margin >= p.ru2en_short_margin) and not (
                    p.tech and caps and own_z == 0 and conv_z > 0)  # «ОЫЩТ» → JSON: капсом русских аббревиатур-абракадабр нет
                t.status = "unsure" if short_en else "wrong"
            elif t.margin <= 0:
                t.status = "right"
            else:
                t.status = "unsure"
        else:
            t.status = "unsure" if t.margin >= p.short_margin and conv_z > 0 else "right"
        if t.status == "wrong" and to_cyr and core.lower() in CODE_NAMES:
            t.status = "unsure"
        if t.status == "wrong" and not to_cyr and self._own_part(core):
            t.status = "right"
        if core.lower() in self.never:
            t.status, t.never = "right", True  # не трогать само; перевод для ручной клавиши посчитан
        return t

    def _own_part(self, core: str) -> bool:
        """«но-мга»: в кириллице через дефис есть частое русское слово, а в другой раскладке это не слово. Вторая часть
        может быть любой: название, термин."""
        return "-" in core and any(
            len(x) >= 2 and self.ru.zipf(x) >= self.en.zipf(self.keys.convert(x, False)) + self.p.strong_margin
            for x in core.lower().split("-"))

    def _tech(self, chunk: str) -> _Tok | None:
        """«ПшеРги» → GitHub, «ьфштюзн» → main.py, «ч86» → x86, «м2ю1ю3» → v2.1.3: кириллица, которая сама на
        русское слово не похожа, а в латинице даёт форму кода (CamelCase, имя.расширение, буквы+цифры, версия)
        из английских слов. Латиницу (настоящие GitHub, iPhone) не трогаем — она здесь не бывает."""
        p = self.p
        body = chunk.strip(".,!?:;)»\"'…(«")
        if chunk[:1] == "." and re.match(f"[{CYR}]", chunk[1:2]):
            body = "." + body  # «.рудз» — «/help»: точка русской раскладки на клавише «/»
        if not body or not any(ch.isalpha() for ch in body):
            return None
        lat = self.keys.convert(body, False)
        if any("а" <= ch.lower() <= "я" or ch in "Ёё" for ch in lat) or not self._tech_shape(body, lat):
            return None
        letters = sum(ch.isalpha() for ch in lat)
        lead = chunk.index(body)
        conv = chunk[:lead] + lat + chunk[lead + len(body):]
        t = _Tok(0, len(chunk), False, core=body, conv=conv, conv_core=lat, letters=letters, margin=p.tech_margin,
                 conv_z=max(p.auto_conv_known, p.tech_part_z), own_z=0.0, status="wrong", tech=True)
        if body.lower() in self.never:
            t.status, t.never = "right", True
        return t

    def _tech_shape(self, body: str, lat: str) -> str | None:
        """Вид технического токена («version», «camel», «dotted»…) или None."""
        p = self.p
        cyr_words = re.findall(f"[{CYR}]+", body)
        low = "".join(cyr_words).lower()

        def en_ok(w: str) -> bool:
            return self.en.zipf(w.lower()) >= p.tech_part_z

        def ru_garbage(w: str) -> bool:
            w = w.lower()
            return self.ru.zipf(w) == 0 and self.known(w) == 0 and (len(w) <= 2 or self.word_score(w, True)[0] <= p.tech_own_max)

        if body.startswith("."):  # /help, /compact: только команда из английских слов, не путь «/ру»
            m = re.fullmatch(r"/([a-z][a-z0-9]*(?:[-_][a-z0-9]+)*)", lat)
            if not m or len(m.group(1)) < 3 or not all(en_ok(x) for x in re.split(r"[-_]", m.group(1))):
                return None
            # «рудз» мог выучиться из прошлых таких же ошибок: в своих текстах команда должна быть заметно чаще
            junk = ru_garbage(low) or self.ru.zipf(low) == 0 and self.known(low) * 10 <= self.known(m.group(1))
            return "command" if junk else None
        m = EMAIL_LAT_RE.fullmatch(lat)
        if m and '"' in body:  # «тфьу"ьфшдюсщь» → name@mail.com: «@» в русской раскладке — это «"»
            return "email" if m.group(1).lower() in TECH_EXT else None
        for kind, s in TECH_SHAPES:
            if s.match(lat):
                return kind
        if any(ch.isdigit() for ch in lat):
            m = re.fullmatch(r"([A-Za-z]{1,5})(\d+)([A-Za-z]?)", lat)            # x86, h264, arm64, i7
            # «м2» (v2) не берём: v и m нет в TECH_PREFIX; одна буква — только строчная и с 2+ цифрами
            # («ч86», «р264»), а «Ч1», «Р2» — пункты и обозначения в русском тексте
            if m and m.group(1).lower() in TECH_PREFIX and (len(m.group(1)) > 1 or m.group(1).islower()
                                                            and len(m.group(2)) >= 2):
                return "prefix_digits"
            m = re.fullmatch(r"(\d+)([A-Za-z]{1,3})", lat)                        # 1080p, 60hz, 4K, 500w
            if m and m.group(2).lower() in TECH_SUFFIX and (cyr_words[-1].lower() not in RU_UNIT
                                                              or cyr_words[-1].isupper()):
                return "digits_suffix"
            m = re.fullmatch(r"([A-Z]{2,6})-\d+", lat)                            # PR-789, JIRA-456
            if m and ru_garbage(low) and len(low) >= 2:
                return "ticket"
            m = re.fullmatch(r"([a-z][\w.-]*):\d{2,5}", lat)                      # localhost:3000
            return "host_port" if m and all(self.en.zipf(x) > 0 or x in TECH_EXT or x == "localhost"
                                                for x in m.group(1).split(".")) else None
        if not ru_garbage(low) and not (len(cyr_words) > 1 and all(ru_garbage(w) for w in cyr_words)):
            return None
        m = re.fullmatch(r"(#|--?)([a-z][a-z-]+)", lat)                           # #release, --help
        if m:
            return "flag" if m.group(1) != "-" and all(en_ok(x) for x in m.group(2).split("-")) else None
        if "." in lat:                                                            # main.py, array.map
            parts = lat.split(".")
            if not all(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", x) for x in parts):
                return None
            if parts[-1].lower() in TECH_EXT and all(self._code_word(x) for x in parts[:-1]):
                return "file"
            return "dotted" if all(len(x) >= 3 and self._code_word(x) for x in parts) else None
        if "_" in lat:                                                            # MAX_SIZE, max_size
            ok = re.fullmatch(r"[A-Za-z][A-Za-z0-9]*(?:_[A-Za-z0-9]+)+", lat) and self._code_word(lat)
            return "snake" if ok else None
        if any(ch.isupper() for ch in lat[1:]) and not lat.isupper() and lat.isalpha() and len(lat) >= 5:
            # GitHub, iPhone, macOS; не «Улан-Удэ» и не короткие русские сокращения вида «АбВГ»
            parts = re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+", lat)
            return "camel" if any(len(x) >= 3 for x in parts) and self._code_word(lat) else None
        return None

    def _code_word(self, w: str) -> bool:
        """Имя из английских слов: GitHub, addEventListener, MAX_VALUE, main (часть «i», «e» в начале — можно)."""
        parts = [x for x in re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+", w) if not x.isdigit()]
        if not parts:
            return False
        if parts[0] in ("i", "e") and len(parts) > 1:
            parts = parts[1:]
        return all(len(x) >= 2 and self.en.zipf(x.lower()) >= self.p.tech_part_z for x in parts)

    def _slang(self, t: _Tok) -> bool:
        """«v,?» — «мб,», «rcn?» — «кст,»: русский сленг, набранный в латинице (его нет в словаре или он редок)."""
        # «of» → «ща» тоже: в начале строки перед русским словом «of» — это «ща»
        return self.p.slang and t.to_cyr is True and not t.never and t.conv_core.lower() in SLANG

    def _own_score(self, core: str, to_cyr: bool) -> tuple[float, float]:
        """Набранное как слово своего языка. «it.», «bye,» — английское слово с точкой или запятой;
        «nt,z» — запятая внутри: так английские слова не пишут."""
        if not to_cyr:
            return self.word_score(core, True)
        extra = self.keys.lat_extra
        word = core.strip(extra)
        if not word or any(ch in extra and ch != "'" for ch in word):
            return -3.0, 0.0
        s, z = self.word_score(word, False)
        lead, trail = core[:core.index(word)], core[core.index(word) + len(word):]
        # точка и запятая после английского слова обычны, а «'nj», «[jhjij» — буквы э и х
        odd = len(lead) + len(trail.rstrip(",.")) + 2 * (core.count("`") + core.count("~"))  # ` и ~ — это ё
        if lead.startswith("'") and trail.endswith("'"):
            odd -= 2  # 'quoted'
        return s - self.p.strip_penalty * max(0, odd), z

    def _core(self, chunk: str, to_cyr: bool) -> str:
        """Слово без окружающей пунктуации: для латиницы , . ; ' [ ] — тоже буквы (б ю ж э х ъ)."""
        if to_cyr:
            ok = self.keys.lat_chars | {"-"}
        else:
            ok = None
        i, j = 0, len(chunk)
        if ok is not None:
            while i < j and chunk[i] not in ok:
                i += 1
            while j > i and chunk[j - 1] not in ok:
                j -= 1
            core = chunk[i:j].strip("-")
            return core if core and self.keys.lat_core.match(core) else ""
        m = re.search(rf"[{CYR}]+(?:-[{CYR}]+)*", chunk)
        if not m or chunk[:m.start()].strip("([{«\"'") or chunk[m.end():].strip(".,;:!?)]}»\"'…"):
            return ""
        return m.group(0)

    def _word_known(self, w: str, cyr: bool) -> bool:
        return self.word_score(w, cyr)[1] > 0

    # --- решение по тексту ----------------------------------------------------------------------
    def _chunks(self, text: str) -> list[_Tok]:
        line_start = max(text.rfind("\n"), text.rfind("\r")) + 1
        toks = []
        for m in re.finditer(r"\S+", text[line_start:]):
            toks.append((m.group(0), line_start + m.start()))
        return [self._tok(c, s) for c, s in toks[-(self.p.max_chunks + 4):]]

    def detect_end(self, text: str) -> LayoutFix | None:
        """Сообщение кончается Enter (T-158): последнее слово решаем так, будто за ним пробел, но пробел не вставляем.

        Только закрытое пробелом исправление, в котором стирается и вставляется этот пробел; текст, уже кончающийся
        разделителем, решён на нём.
        """
        if not text or text[-1].isspace():
            return None
        f = self.detect(text + " ")
        if f is None or not f.closed or not f.original.endswith(" ") or not f.insert.endswith(" "):
            return None
        return replace(f, erase=f.erase - 1, insert=f.insert[:-1], original=f.original[:-1])

    def detect(self, text: str) -> LayoutFix | None:
        """Исправление для текста перед курсором или None.

        Текст кончается разделителем — решение по закрытой цепочке слов (можно и автозамену);
        иначе — подсказка по недописанному слову под курсором.
        """
        if not text:
            return None
        toks = self._chunks(text)
        if not toks:
            return None
        closed = text[-1].isspace() or self._closed_by_punct(toks[-1], text)
        if not closed:
            return self._open(text, toks)
        fix = self._closed(text, toks)
        if fix is not None and fix.auto and not fix.to_cyr and self._personal_latin(fix):
            fix = replace(fix, auto=False)
        return fix

    def _personal_latin(self, fix: LayoutFix) -> bool:
        """В переводе есть латинское слово, которого нет в английском словаре, по буквам на английское не похожее,
        а в своих текстах оно встречалось."""
        typed = set(fix.original.split())
        for w in fix.insert.split():
            core = w.strip(".,;:?!\"'()").lower()
            if w in typed or not core or not any(ch in self.keys.lat_chars for ch in core) or EMAIL_LAT_RE.fullmatch(core):
                continue  # адрес почты по буквам на английское слово и не должен быть похож
            if self.en.zipf(core) <= 0 and self.known(core) > 0 and self._letters_score(core, False) < self.p.ru2en_personal_chars:
                return True
        return False

    def _letters_score(self, w: str, cyr: bool) -> float:
        """Оценка незнакомого слова только по буквенным тройкам (без словаря и своих текстов), как в word_score."""
        p = self.p
        m = (self.ru if cyr else self.en).chars.mean_log2(w)
        return min(p.unk_cap, p.unk_at + p.unk_slope * (m - p.unk_mid))

    def _closed_by_punct(self, last: _Tok, text: str) -> bool:
        """«ghbdtn?» — после слова пунктуация, которая не буква ни в одной раскладке."""
        if last.to_cyr is None or not last.core or last.end != len(text):
            return False
        chunk = text[last.start:last.end]
        return not chunk.endswith(last.core)

    def _chain(self, toks: list[_Tok], relaxed: bool = False) -> list[_Tok]:
        """Хвост подряд идущих слов одной раскладки, похожих на ошибку."""
        chain: list[_Tok] = []
        direction = None
        for t in reversed(toks[-self.p.max_chunks:]):
            if t.to_cyr is None or (direction is not None and t.to_cyr != direction):
                break
            if t.status == "right" and not (relaxed and t.margin > 0):
                break
            direction = t.to_cyr
            chain.append(t)
        chain.reverse()
        if not relaxed:
            while chain and chain[0].status == "unsure" and chain[0].margin <= 0:
                chain.pop(0)
        return chain

    def _closed(self, text: str, toks: list[_Tok]) -> LayoutFix | None:
        fix = self._closed_chain(text, toks)
        if fix is not None:
            return self._with_short_before(text, toks, self._with_slang_before(text, toks, fix))
        return self._short_word(text, toks)

    # --- короткие слова на стыке языков -------------------------------------------------------------
    def _is_short(self, t: _Tok) -> bool:
        """Короткое «сомнительное» слово, перевод которого — частая связка (и, в, а, на, не; a, i, to)."""
        p = self.p
        return (t.to_cyr is not None and not t.never and t.letters <= p.short_letters and t.status == "unsure"
                and t.conv_z >= p.short_conv_z and t.own_z < p.short_own_max and t.conv_core.isalpha())

    def _lang_words(self, toks: list[_Tok], cyr: bool) -> int:
        """Сколько верно набранных слов языка cyr (True — русского) среди toks."""
        return sum(1 for t in toks if t.to_cyr is not None and t.to_cyr != cyr and t.status == "right"
                   and (t.letters >= 2 or t.own_z >= self.p.short_conv_z))

    def _island_ctx(self, toks: list[_Tok], i: int) -> bool:
        """Слово toks[i] стоит сразу за верным словом той же раскладки («main b»), а строка до этого слова —
        на языке перевода («смержил ветки main b»): человек вставил иностранный термин и забыл переключиться."""
        t = toks[i]
        if i == 0:
            return False
        left = toks[i - 1]
        if left.core.lower() in LABEL_WORDS:
            return False  # «type c», «plan b»: буква-обозначение после слова
        if left.to_cyr != t.to_cyr or left.status == "wrong" or left.letters < 2 or left.margin >= self.p.wrong_margin:
            return False  # слева иностранный термин: «main», «hotfix», «pytest» (его может и не быть в словаре)
        tgt = self._lang_words(toks[:i], t.to_cyr)
        src = self._lang_words(toks[:i], not t.to_cyr)
        return tgt >= 1 and tgt >= self.p.prior_share * (tgt + src)

    def _short_word(self, text: str, toks: list[_Tok]) -> LayoutFix | None:
        """Цепочки нет, но перед курсором короткое слово не в той раскладке, которое видно только по соседям."""
        p, n = self.p, len(toks)
        if p.short_letters <= 0 or n < 2:
            return None
        last, prev = toks[-1], toks[-2]
        # «main b stable »: «b» между словами той же раскладки, исправить задним числом, раскладку не трогать
        if (p.island_now != "off" and n >= 3 and self._is_short(prev) and last.to_cyr == prev.to_cyr
                and last.status == "right" and last.own_z > 0 and self._island_ctx(toks, n - 2)):
            return self._fix_one(text, prev, switch=False)
        # «f это »: первое слово строки — короткое в чужой раскладке, дальше человек сам переключился
        if (n == 2 and (self._is_short(prev) or self._slang(prev)) and last.to_cyr is not None and last.to_cyr != prev.to_cyr
                and last.status == "right" and last.own_z > 0 and self._line_start(text, prev)):
            fix = self._fix_one(text, prev, switch=False)
            if not self._is_short(prev) and prev.own_z >= p.short_own_max:
                # «of собака»: «of» — и частое английское слово, и «ща»; без контекста не решить — только
                # подсказка ⇄ (T-129: потом решать мини-моделью по контексту)
                fix.auto = False
            return fix
        return None

    def _pair_ok(self, chain: list[_Tok], before: list[_Tok]) -> bool:
        """«level и ефи »: «X и Y» из двух иностранных терминов. После связки (её исправили, окно стало русским)
        второй термин набран кириллицей; короткое «ефи» само не исправилось бы — переводим по образцу «X и Y»."""
        p = self.p
        if p.short_letters <= 0 or len(chain) != 1 or len(before) < 2:
            return False
        t, conj, term = chain[0], before[-1], before[-2]
        return (t.status == "unsure" and t.margin > 0 and t.conv_z >= p.prior_conv_z and not t.never
                and conj.to_cyr == t.to_cyr and conj.status == "right" and conj.letters <= 3
                and conj.own_z >= p.short_conv_z
                and term.to_cyr is not None and term.to_cyr != t.to_cyr and term.status == "right"
                and term.letters >= 2)

    def _label_letter(self, text: str, t: _Tok) -> bool:
        """«на D», «диск C», «план B»: одна заглавная латинская буква посреди русской фразы — обозначение
        (диск, вариант), а не «В», «С», «И». В начале строки и предложения переводим как раньше (T-141)."""
        if not t.to_cyr or t.letters != 1 or not t.core.isupper() or self._line_start(text, t):
            return False
        before = text[:t.start].rstrip()
        return bool(before) and before[-1] not in ".!?…" and bool(re.search(f"[{CYR}]", before[-12:]))

    def _line_start(self, text: str, t: _Tok) -> bool:
        line_start = max(text.rfind("\n", 0, t.start), text.rfind("\r", 0, t.start)) + 1
        return not text[line_start:t.start].strip()

    def _fix_one(self, text: str, t: _Tok, switch: bool) -> LayoutFix:
        orig = text[t.start:]
        ins = t.conv + text[t.end:]
        return LayoutFix(erase=len(orig), insert=ins, original=orig, to_cyr=t.to_cyr, words=1, margin=t.margin,
                         auto=True, closed=True, switch=switch)

    def _with_slang_before(self, text: str, toks: list[_Tok], fix: LayoutFix) -> LayoutFix:
        """«v,? gjpdjybv » → «мб, позвоним »: перед цепочкой сленг в той же чужой раскладке (в начале строки или
        сразу за русским словом).
        Сам он верным английским словом («v», «of») или незнакомым сочетанием цепочку не продолжает."""
        if not fix.closed or not self.p.slang or not fix.to_cyr:
            return fix
        start = len(text) - fix.erase
        i = next((k for k, t in enumerate(toks) if t.start == start), None)
        if not i:
            return fix
        k = i
        while k > 0 and self._slang(toks[k - 1]):
            k -= 1
        if k == i:
            return fix
        first, left = toks[k], toks[k - 1] if k > 0 else None
        # в начале строки или сразу за русским словом («ну v,? gjpdjybv» — раскладка сбилась после «ну»)
        # слово с пунктуацией-буквами («v,?») английским не бывает: сленг после английского слова тоже берём (T-157)
        non_word = any(not c.isalnum() for c in text[first.start:first.end])
        if not (self._line_start(text, first) or left is not None and left.to_cyr is False
                and left.status == "right" and left.own_z > 0 and not left.tech
                or left is not None and left.status == "right" and not left.tech and non_word):
            return fix
        parts, pos = [], first.start
        for t in toks[k:i]:
            parts += [text[pos:t.start], t.conv]
            pos = t.end
        return replace(fix, erase=fix.erase + (start - first.start), original=text[first.start:],
                       insert="".join(parts) + text[pos:start] + fix.insert, words=fix.words + i - k)

    def _with_short_before(self, text: str, toks: list[_Tok], fix: LayoutFix) -> LayoutFix:
        """«c вщслук » → «с docker »: перед исправленной цепочкой короткое слово другой раскладки в начале строки
        или сразу за иностранным словом («main b ыефиду») — его раскладка тоже была не та."""
        if not fix.closed or self.p.short_letters <= 0:
            return fix
        start = len(text) - fix.erase
        i = next((k for k, t in enumerate(toks) if t.start == start), None)
        if not i:
            return fix
        k = i
        # кириллицу — только не слово своего языка: «ща ghble» — это «ща» и забытая раскладка, а не «of»
        while k > 0 and toks[k - 1].to_cyr is not None and toks[k - 1].to_cyr != fix.to_cyr \
                and self._is_short(toks[k - 1]) and not self._label_letter(text, toks[k - 1]) and (toks[k - 1].to_cyr or toks[k - 1].own_z < self.p.short_cyr_own):
            k -= 1  # «z d сдщгв» → «я в cloud»: подряд несколько коротких
        if k == i:
            return fix
        first = toks[k]
        left = toks[k - 1] if k > 0 else None
        # раскладка была не та и до цепочки: короткие слова стоят в начале строки или сразу за верным словом
        # той же раскладки («project yt сщву» — забыл одно нажатие: project, не, code)
        if not (self._line_start(text, first) or left is not None and left.to_cyr == first.to_cyr
                and left.status == "right" and left.letters >= 2):
            return fix
        parts, pos = [], first.start
        for t in toks[k:i]:
            parts += [text[pos:t.start], t.conv]
            pos = t.end
        return replace(fix, erase=fix.erase + (start - first.start), original=text[first.start:],
                       insert="".join(parts) + text[pos:start] + fix.insert, words=fix.words + i - k)

    def _closed_chain(self, text: str, toks: list[_Tok]) -> LayoutFix | None:
        p = self.p
        chain = self._chain(toks)
        while chain and self._label_letter(text, chain[0]):
            chain.pop(0)
        if not chain:
            return None
        total = sum(t.margin for t in chain)
        before = toks[: len(toks) - len(chain)]
        if not any(t.status == "wrong" for t in chain):
            if p.island_now == "now" and self._is_short(toks[-1]) and self._island_ctx(toks, len(toks) - 1):
                # «смержил main b »: связка сразу за иностранным термином в русской строке
                return self._fix_one(text, toks[-1], switch=p.island_switch)
            if self._pair_ok(chain, before):
                return self._fix(text, chain, total, True, closed=True)
            auto = 0 < p.short_auto_total <= total
            if p.prior_share > 0 and self._prior_ok(chain, before, total):
                return self._fix(text, chain, total, auto, closed=True)
            if p.ngram_min > 0 and self.bigram is not None and self._ngram_ok(chain, before, total):
                return self._fix(text, chain, total, auto, closed=True)
            return None
        if before and any(t.to_cyr is not None and t.to_cyr != chain[0].to_cyr and t.status == "right"
                          and t.own_z > 0 and not t.never for t in before[-3:]):
            total += p.ctx_bonus  # перед цепочкой уже пишут на языке перевода
        if total < p.suggest_total:
            return None
        auto = total >= p.auto_total and any(
            t.tech and t.status == "wrong" or t.letters >= 3 and t.status == "wrong" and t.conv_z >= p.auto_conv_known
            or t.letters >= p.auto_long_letters and t.status == "wrong" and t.margin >= p.auto_long_margin
            for t in chain)
        return self._fix(text, chain, total, auto, closed=True)

    def _prior_ok(self, chain: list[_Tok], before: list[_Tok], total: float) -> bool:
        """Язык сообщения: до цепочки в строке пишут на языке перевода — короткие слова переводим и без «wrong»."""
        p, to_cyr = self.p, chain[0].to_cyr
        if total < p.prior_total + (0 if to_cyr else p.prior_en_extra) or any(t.conv_z < p.prior_conv_z or t.never for t in chain):
            return False
        same = sum(1 for t in before if t.to_cyr is not None and t.to_cyr != to_cyr and t.status == "right"
                   and t.own_z > 0)
        other = sum(1 for t in before if t.to_cyr == to_cyr and t.status == "right" and t.own_z > 0)
        return same >= p.prior_min and same >= p.prior_share * (same + other)

    def _look_back(self, text: str, chain: list[_Tok]) -> list[_Tok]:
        """Короткие слова той же раскладки перед цепочкой, отделённые от неё верными словами (другого языка)."""
        toks = self._chunks(text)
        i = next((k for k, t in enumerate(toks) if t.start == chain[0].start), None)
        if i is None:
            return chain
        extra, gap = [], 0
        for t in reversed(toks[:i]):
            if t.to_cyr != chain[0].to_cyr or self._label_letter(text, t):
                break
            if t.status == "unsure" and t.letters <= 2 and t.conv_z >= self.p.prior_conv_z and not t.never:
                extra.append(t)
                gap = 0
            elif t.status == "right" and gap < self.p.lookback:
                gap += 1
            else:
                break
        return [*reversed(extra), *chain]

    def _ngram_ok(self, chain: list[_Tok], before: list[_Tok], total: float) -> bool:
        """Перевод цепочки продолжает фразу: каждое слово — частое продолжение предыдущего (в своих текстах)."""
        p = self.p
        if total < p.ngram_total or not before or before[-1].to_cyr is None or any(t.never for t in chain):
            return False
        prev = before[-1]
        left = (prev.core if prev.status == "right" else prev.conv_core).lower()
        for t in chain:
            word = t.conv_core.lower()
            if self.bigram(left, word) < p.ngram_min:
                return False
            left = word
        return True

    def _open(self, text: str, toks: list[_Tok]) -> LayoutFix | None:
        """Недописанное слово: свой язык так не начинается, а перевод — начало частого слова."""
        t = toks[-1]
        if (t.to_cyr is None or t.never or t.tech or t.end != len(text) or t.letters < 3
                or not text[t.start:].endswith(t.core)):
            return None
        if text[t.start:t.end] != t.core or t.conv_core != self.keys.convert(t.core, t.to_cyr):
            return None  # «(ghbd», «ghbdtn,»: подсказку посреди слова даём только для чистого слова
        if self._starts_own(t):
            return None
        conv = t.conv_core.lower()
        lex = self.ru if t.to_cyr else self.en
        best = lex.best_with_prefix(conv)
        if best is None or best[1] < self.p.auto_conv_known:
            return None
        # перевод набранного сам слово («ltkf» -> «дела»): переводим ровно его, без пробела после, а не самое частое
        # слово с этим началом («делать») — чем человек допишет слово, неизвестно (D-066, T-137). Обрывок («приве»,
        # «handof») дописываем до частого слова, как раньше (T-130)
        whole = lex.zipf(conv) <= 0
        word = _match_case(best[0], t.conv_core) if whole else t.conv_core
        fix = LayoutFix(erase=len(t.core), insert=word, original=t.core, to_cyr=t.to_cyr, words=1,
                        margin=best[1], auto=False, closed=False, complete=whole)
        return self._with_chain_before(text, toks, fix)

    def _starts_own(self, t: _Tok) -> bool:
        """Набранное — начало слова своего языка."""
        low = t.core.lower()
        own = self.en if t.to_cyr else self.ru
        return not (t.to_cyr and set(low) & set(self.keys.lat_extra)) and (own.has_prefix(low) or self.known(low) > 0)

    def _open_chars(self, text: str, t: _Tok) -> float | None:
        """Недописанное слово, которого нет в словаре, но по буквам всё ясно («negkz» → «тупля»). → перевес или None."""
        p = self.p
        if (not p.inword_chars_letters or not t.to_cyr or t.never or t.tech or t.end != len(text)
                or t.letters < p.inword_chars_letters or text[t.start:t.end] != t.core
                or t.conv_core != self.keys.convert(t.core, True) or self._starts_own(t)):
            return None
        own, conv = self._letters_score(t.core.lower(), False), self._letters_score(t.conv_core.lower(), True)
        return conv - own if own <= p.inword_chars_own_max and conv >= p.inword_chars_conv_min else None

    def _inword_sure(self, t: _Tok, best_z: float) -> bool:
        """Недописанное слово однозначно набрано не в той раскладке."""
        p = self.p
        return (t.letters >= p.inword_letters and best_z >= p.inword_z
                and self._letters_score(t.core.lower(), not t.to_cyr) <= p.inword_own_max)

    def detect_inword(self, text: str) -> LayoutFix | None:
        """Исправление посреди слова для автозамены: переводит ровно набранное, без дописывания. Не уверен — None."""
        toks = self._chunks(text) if text and not text[-1].isspace() else []
        if not toks:
            return None
        t = toks[-1]
        fix = self._open(text, toks)
        margin = fix.margin if fix is not None and self._inword_sure(t, fix.margin) else self._open_chars(text, t)
        if margin is None:
            return None
        if any(w.startswith(t.core.lower()) for w in self.never):
            return None  # начало слова из исключений: подождём целого
        if t.to_cyr and any(w.startswith(t.core.lower()) for w in CODE_NAMES):
            return None
        one = LayoutFix(erase=len(t.core), insert=t.conv_core, original=t.core, to_cyr=t.to_cyr, words=1,
                        margin=margin, auto=True, closed=False)
        # слова слева — те же правила, что у законченной цепочки: там они смотрят на closed
        one = replace(self._with_chain_before(text, toks, one), auto=True, closed=True)
        return replace(self._with_short_before(text, toks, self._with_slang_before(text, toks, one)), closed=False)

    def _with_chain_before(self, text: str, toks: list[_Tok], fix: LayoutFix) -> LayoutFix:
        """«ghbdtn ltkf»: слова слева в той же ошибочной раскладке исправляем вместе с недописанным («привет дела»), иначе
        слева остаётся абракадабра (T-154). Слева нужно хотя бы одно слово со статусом «wrong»; если его нет, короткие
        слова («yt cgtib» → «не спеши») берём, когда недописанное само однозначно и перевод каждого — частое слово."""
        chain = self._chain(toks[:-1])
        while chain and self._label_letter(text, chain[0]):
            chain.pop(0)
        if not chain or chain[0].to_cyr != fix.to_cyr:
            return fix
        if not any(t.status == "wrong" for t in chain) and not (
                self._inword_sure(toks[-1], fix.margin) and all(t.conv_z >= self.p.prior_conv_z for t in chain)):
            return fix
        if any(t.never for t in chain) or text[chain[-1].end:toks[-1].start].strip():
            return fix
        start = chain[0].start
        parts, pos = [], start
        for t in chain:
            parts.append(text[pos:t.start])
            parts.append(t.conv)
            pos = t.end
        parts.append(text[pos:toks[-1].start])
        parts.append(fix.insert)
        orig = text[start:]
        return LayoutFix(erase=len(orig), insert="".join(parts), original=orig, to_cyr=fix.to_cyr,
                         words=len(chain) + 1, margin=fix.margin, auto=False, closed=False, complete=fix.complete)

    def _fix(self, text: str, chain: list[_Tok], total: float, auto: bool, closed: bool) -> LayoutFix:
        if self.p.lookback > 0 and closed:
            chain = self._look_back(text, chain)
        start = chain[0].start
        orig = text[start:]
        parts, pos = [], start
        for t in chain:
            parts.append(text[pos:t.start])
            parts.append(t.conv)
            pos = t.end
        parts.append(text[pos:])
        return LayoutFix(erase=len(orig), insert="".join(parts), original=orig, to_cyr=chain[0].to_cyr,
                         words=len(chain), margin=total, auto=auto, closed=closed)

    # --- ручной перевод -------------------------------------------------------------------------
    def convert_last(self, text: str) -> LayoutFix | None:
        """Ручная клавиша без выделения: последняя цепочка не в той раскладке, иначе последнее слово."""
        toks = self._chunks(text.rstrip())
        if not toks:
            return None
        chain = self._chain(toks, relaxed=True)
        if not chain:
            last = toks[-1]
            if last.to_cyr is None:
                return None
            chain = [last]
        body = text.rstrip()
        fix = self._fix(body, chain, sum(t.margin for t in chain), auto=False, closed=True)
        tail = text[len(body):]
        fix.erase += len(tail)
        fix.original += tail
        fix.insert += tail
        return fix

    def convert_text(self, s: str) -> tuple[str, bool]:
        """Выделенный текст целиком: направление — по большинству букв. → (перевод, в кириллицу?)."""
        lat = sum(ch in self.keys.lat_chars and ch.isalpha() for ch in s)
        cyr = sum(bool(re.match(f"[{CYR}]", ch)) for ch in s)
        to_cyr = lat >= cyr
        return self.keys.convert(s, to_cyr), to_cyr

    def never_key(self, chunk: str) -> str:
        """Как слово записывается в исключения: в латинице , . ; ' [ ] — часть слова («nt,z»)."""
        to_cyr = any(ch in self.keys.lat_chars and ch.isalpha() for ch in chunk)
        return (self._core(chunk, to_cyr) or chunk.strip(".,;:!?()\"'")).lower()

    def is_wrong_layout(self, word: str) -> bool:
        """Законченное слово похоже на набранное не в той раскладке — такое не учить."""
        t = self._tok(word, 0)
        return t.status == "wrong"


def _match_case(word: str, like: str) -> str:
    if like.isupper() and len(like) > 1:
        return word.upper()
    if like[:1].isupper():
        return word[:1].upper() + word[1:]
    return word
