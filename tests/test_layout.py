"""Раскладка: таблица клавиш, положительные и отрицательные случаи детектора, свойства по словарям, скорость.

Словари грузятся ~1.4 с, поэтому детектор общий на весь файл. Фразы выдуманные.
"""
import time
import unittest
from pathlib import Path

from halfword.layout import EN_KEYS, RU_KEYS, KeyMap, LayoutDetector

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "layout"
_DET: LayoutDetector | None = None


def shared() -> LayoutDetector:
    global _DET
    if _DET is None:
        _DET = LayoutDetector()
    return _DET


def top_words(lex, n: int, min_len: int = 3) -> list[str]:
    """Слова словаря по убыванию частоты (lex.sorted — по алфавиту, для выбора не годится)."""
    ranked = sorted(lex.freq.items(), key=lambda kv: (-kv[1], kv[0]))
    return [w for w, _z in ranked if len(w) >= min_len][:n]


class KeyMapTest(unittest.TestCase):
    km = KeyMap()

    def test_tables_equal_length_and_unique(self):
        self.assertEqual(len(EN_KEYS), len(RU_KEYS))
        self.assertEqual(len(set(EN_KEYS)), len(EN_KEYS))
        self.assertEqual(len(set(RU_KEYS)), len(RU_KEYS))

    def test_round_trip_en(self):
        for ch in EN_KEYS:
            with self.subTest(ch=ch):
                self.assertEqual(self.km.convert(self.km.convert(ch, True), False), ch)

    def test_round_trip_ru(self):
        for ch in RU_KEYS:
            with self.subTest(ch=ch):
                self.assertEqual(self.km.convert(self.km.convert(ch, False), True), ch)

    def test_shift_digits_and_punctuation(self):
        pairs = {"@": '"', "#": "№", "$": ";", "^": ":", "&": "?", "/": ".", "?": ","}
        for en, ru in pairs.items():
            with self.subTest(en=en):
                self.assertEqual(self.km.convert(en, True), ru)
                self.assertEqual(self.km.convert(ru, False), en)

    def test_case_and_words(self):
        self.assertEqual(self.km.convert("Ghbdtn", True), "Привет")
        self.assertEqual(self.km.convert("ПРИВЕТ", False), "GHBDTN")
        self.assertEqual(self.km.convert("ghbdtn,", True), "приветб")  # запятая — клавиша «б»
        self.assertEqual(self.km.convert("привет,", False), "ghbdtn?")
        self.assertEqual(self.km.convert("123 -()", True), "123 -()")  # цифры и скобки одинаковы

    def test_unknown_chars_untouched(self):
        self.assertEqual(self.km.convert("a—b «x»", True), "ф—и «ч»")


class PositiveTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.det = shared()

    def check(self, typed: str, expected: str, to_cyr: bool):
        fix = self.det.detect(typed)
        self.assertIsNotNone(fix, typed)
        self.assertEqual(fix.insert, expected)
        self.assertEqual(fix.erase, len(typed))
        self.assertEqual(fix.original, typed)
        self.assertEqual(fix.to_cyr, to_cyr)
        self.assertTrue(fix.closed)

    def test_en_to_ru_word(self):
        self.check("ghbdtn ", "привет ", True)

    def test_ru_to_en_word(self):
        self.check("ащк ", "for ", False)

    def test_chain_with_short_words(self):
        self.check("z nt,z k.,k. ", "я тебя люблю ", True)

    def test_chain_with_punctuation(self):
        self.check("Ghbdtn, rfr ltkf? ", "Привет, как дела, ", True)  # «?» на латинской клавише — «,» в русской

    def test_caps(self):
        self.check("GHBDTN ", "ПРИВЕТ ", True)

    def test_letters_from_punctuation_keys(self):
        self.check("cgfcb,j ", "спасибо ", True)  # «,» — клавиша «б»

    def test_trailing_punctuation_after_word(self):
        fix = self.det.detect("ghbdtn? ")
        self.assertIsNotNone(fix)
        self.assertEqual(fix.insert, "привет, ")

    def test_text_before_chain_kept(self):
        fix = self.det.detect("мы уже ghbdtn ")
        self.assertIsNotNone(fix)
        self.assertEqual((fix.erase, fix.insert), (len("ghbdtn "), "привет "))

    def test_auto_for_confident_word(self):
        self.assertTrue(self.det.detect("ghbdtn ").auto)
        self.assertTrue(self.det.detect("ащк ").auto)

    def test_convert_helpers(self):
        self.assertEqual(self.det.convert_text("ghbdtn rfr ltkf"), ("привет как дела", True))
        self.assertEqual(self.det.convert_text("привет"), ("ghbdtn", False))
        fix = self.det.convert_last("мы ghbdtn")
        self.assertEqual((fix.erase, fix.insert), (len("ghbdtn"), "привет"))
        self.assertTrue(self.det.is_wrong_layout("ghbdtn"))
        self.assertFalse(self.det.is_wrong_layout("привет"))


class NegativeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.det = shared()

    def test_silent(self):
        cases = [
            "сделал commit ", "iPhone ", "privet ", "https://example.com/x ", "name@example.org ",
            "C:\\Users\\test ", "h264 ", "ok ", "привет ", "the ", "lf ", "vs ", "lf vs ", "привет, как дела ",
            "I think so ", "check the README ", "", " ", "\n",
        ]
        for text in cases:
            with self.subTest(text=text):
                self.assertIsNone(self.det.detect(text))

    def test_never_word(self):
        det = LayoutDetector(self.det.ru, self.det.en, never=["ghbdtn"])
        self.assertIsNone(det.detect("ghbdtn "))
        self.assertIsNone(det.detect("Ghbdtn "))
        self.assertIsNotNone(self.det.detect("ghbdtn "))

    def test_no_second_fix_after_correction(self):
        fixed = self.det.detect("ghbdtn rfr ltkf ")
        self.assertEqual(fixed.insert, "привет как дела ")
        self.assertIsNone(self.det.detect(fixed.insert))   # исправленное повторно не исправляется

    def test_english_word_with_final_period(self):
        # «.» — клавиша «ю», а «ше» + «ю» = «шею»: точка после английского слова — обычная пунктуация
        self.assertIsNone(self.det.detect("you can do it. "))

    def test_english_word_with_comma(self):
        self.assertIsNone(self.det.detect("what is it, "))  # «it,» → «ше,» (auto)

    def test_latin_word_with_colon_in_russian_layout(self):
        # «commit:» в русской раскладке — «сщььшеЖ»: заглавная «Ж» — это Shift+;, а не смешанный регистр
        fix = self.det.detect("сщььшеЖ ")
        self.assertIsNotNone(fix)
        self.assertEqual(fix.insert, "commit: ")


class OpenWordTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.det = shared()

    def test_open_word_suggests_but_never_auto(self):
        fix = self.det.detect("ghbd")
        self.assertIsNotNone(fix)
        self.assertFalse(fix.closed)
        self.assertFalse(fix.auto)
        self.assertTrue(fix.insert.startswith("при"))

    def test_open_own_prefix_silent(self):
        self.assertIsNone(self.det.detect("hell"))
        self.assertIsNone(self.det.detect("прив"))


class DictionaryPropertiesTest(unittest.TestCase):
    """Для топ-5000 слов словарей (длина ≥3): в своей раскладке молчим, в чужой — исправляем в это же слово."""

    TOP = 5000
    # доля верных исправлений в чужой раскладке: при написании ru 99.82%, en 99.70%; замер 06.12 ru 99.34%, en 98.74%
    # (плата за D-064/D-065), приняты как норма (D-066); граница — замер минус 0.3 п.п.
    # английские 3–4 буквы в русской раскладке («her» = «рук») в одиночку неоднозначны —
    # исправляются только рядом с уверенным соседом
    FOREIGN_MIN = {"ru": 0.990, "en": 0.984}

    @classmethod
    def setUpClass(cls):
        cls.det = shared()
        cls.km = KeyMap()

    def own_layout_fires(self, lex) -> list[str]:
        return [w for w in top_words(lex, self.TOP) if self.det.detect(w + " ") is not None]

    def foreign_misses(self, lex, to_cyr: bool) -> tuple[int, list[str]]:
        words = top_words(lex, self.TOP)
        miss = []
        for w in words:
            fix = self.det.detect(self.km.convert(w, to_cyr) + " ")
            if fix is None or fix.insert != w + " ":
                miss.append(w)
        return len(words), miss

    def test_ru_own_layout_silent(self):
        fires = self.own_layout_fires(self.det.ru)
        self.assertEqual(fires, [], f"{len(fires)} слов, примеры: {fires[:20]}")

    def test_en_own_layout_silent(self):
        fires = self.own_layout_fires(self.det.en)
        self.assertEqual(fires, [], f"{len(fires)} слов, примеры: {fires[:20]}")

    def test_ru_words_typed_in_english_layout(self):
        n, miss = self.foreign_misses(self.det.ru, to_cyr=False)
        share = 1 - len(miss) / n
        self.assertGreaterEqual(share, self.FOREIGN_MIN["ru"], f"не исправлено {len(miss)}: {miss[:20]}")

    def test_en_words_typed_in_russian_layout(self):
        n, miss = self.foreign_misses(self.det.en, to_cyr=True)
        share = 1 - len(miss) / n
        self.assertGreaterEqual(share, self.FOREIGN_MIN["en"], f"не исправлено {len(miss)}: {miss[:20]}")


class SpeedTest(unittest.TestCase):
    CALLS = 2000

    def test_p95_under_2ms(self):
        shared()
        det = LayoutDetector(shared().ru, shared().en)  # свежий кэш слов: без поблажек
        km = KeyMap()
        buffers = []
        for fn in ("clean_ru.txt", "clean_en.txt", "hard_ru.txt", "hard_en.txt"):
            for line in (FIXTURES / fn).read_text(encoding="utf-8").splitlines():
                for typed in (line, km.convert(line, any("a" <= c.lower() <= "z" for c in line))):
                    words = typed.split()
                    buffers += [" ".join(words[:i]) + " " for i in range(1, len(words) + 1)]
        self.assertGreaterEqual(len(buffers), self.CALLS)
        step = len(buffers) / self.CALLS
        sample = [buffers[int(i * step)] for i in range(self.CALLS)]
        times = []
        for text in sample:
            t0 = time.perf_counter()
            det.detect(text)
            times.append((time.perf_counter() - t0) * 1000)
        times.sort()
        p95 = times[int(0.95 * len(times))]
        self.assertLess(p95, 2.0, f"p95 = {p95:.2f} мс")


class EvaluateStandTest(unittest.TestCase):
    """Стенд evaluate_layout: разметка искажений и симуляция набора на заглушке детектора."""

    def test_variants_deterministic_and_marked(self):
        from halfword.evaluate_layout import make_variants
        msg = "привет как дела у тебя сегодня, не забыл про commit?"
        a = make_variants(msg, "clean", seed=7)
        b = make_variants(msg, "clean", seed=7)
        self.assertEqual([(v.kind, [t.typed for t in v.toks]) for v in a], [(v.kind, [t.typed for t in v.toks]) for v in b])
        self.assertEqual({v.kind for v in a}, {"clean", "word", "seg", "all", "head"})
        for v in a:
            self.assertEqual(" ".join(t.correct for t in v.toks), msg)
            for t in v.toks:
                self.assertEqual(len(t.typed), len(t.correct))
                if t.dist:
                    self.assertNotEqual(t.typed, t.correct)
                    self.assertEqual(KeyMap().convert(t.typed, t.script == "cyr"), t.correct)
                else:
                    self.assertEqual(t.typed, t.correct)
            if v.kind in ("seg", "all", "head"):
                self.assertGreaterEqual(v.nspan, 2)

    def test_not_distorted_tokens(self):
        from halfword.evaluate_layout import classify
        for tok in ("h264", "https://example.com", "iPhone", "a_b", "--help", "42", "—", "C:\\x"):
            self.assertIsNone(classify(tok)[0], tok)
        self.assertEqual(classify("«привет,»"), ("cyr", 6))
        self.assertEqual(classify("don't"), ("lat", 4))

    def test_simulation_with_oracle_engine(self):
        from halfword.evaluate_layout import Fix, Stats, make_variants, simulate

        class Always:
            delim, has_auto = True, True

            def __init__(self, km):
                self.km = km

            def fix(self, text, fold):
                last = text.rstrip(" ").rsplit(" ", 1)[-1]
                if last and all(c in "abcdefghijklmnopqrstuvwxyz;,.[]'`" for c in last) and last != "commit":
                    return Fix(len(last) + 1, self.km.convert(last, True) + " ", True)
                return None

        km = KeyMap()
        st = Stats()
        variants = [v for v in make_variants("привет как дела у тебя", "clean", seed=3) if v.kind != "clean"]
        for v in variants:
            simulate(v, Always(km), "auto", st)
        self.assertEqual(sum(r[0] for r in st.rec.values()), sum(r[2] for r in st.rec.values()))  # всё найдено верно
        self.assertEqual(st.chain[0], st.chain[1])
        self.assertEqual(st.fp_dist + sum(st.fp.values()), 0)
        # ложное: на чистом сообщении
        st2 = Stats()
        clean = [v for v in make_variants("commit now", "clean", seed=3) if v.kind == "clean"][0]
        simulate(clean, Always(km), "auto", st2)
        self.assertEqual(st2.fp["clean"], 1)
        self.assertEqual(st2.words["clean"], 2)

    def test_auto_mode_ignores_non_auto_fixes(self):
        from halfword.evaluate_layout import Fix, Stats, make_variants, simulate

        class Soft:
            delim, has_auto = True, True

            def fix(self, text, fold):
                last = text.rstrip(" ").rsplit(" ", 1)[-1]
                if last == "ghbdtn":
                    return Fix(len(last) + 1, "привет ", False)
                return None

        v = [x for x in make_variants("привет", "clean", seed=1) if x.kind == "word"][0]
        st = Stats()
        simulate(v, Soft(), "auto", st)
        self.assertEqual(st.rec[("en→ru", "5+")], [1, 0, 0])
        st = Stats()
        simulate(v, Soft(), "suggest", st)
        self.assertEqual(st.rec[("en→ru", "5+")], [1, 1, 1])



class MessagePriorTest(unittest.TestCase):
    """Короткое слово среди слов другого языка: переводим, если сообщение на языке перевода."""

    @classmethod
    def setUpClass(cls):
        from halfword.layout import LayoutDetector, Lexicon
        cls.det = LayoutDetector(Lexicon.load("ru"), Lexicon.load("en"))

    def test_short_word_after_english_term(self):
        f = self.det.detect("переходить с language yf ")
        self.assertIsNotNone(f)
        self.assertEqual(f.insert, "на ")

    def test_english_short_word_stays(self):
        self.assertIsNone(self.det.detect("переходить с language to "))

    def test_off(self):
        from dataclasses import replace
        from halfword.layout import LayoutDetector, Params
        det = LayoutDetector(self.det.ru, self.det.en, params=replace(Params(), prior_share=0.0,
                                                                                     island_now="off"))
        self.assertIsNone(det.detect("переходить с language yf "))


class NgramContinuationTest(unittest.TestCase):
    def test_short_word_continues_phrase(self):
        from dataclasses import replace
        from halfword.layout import LayoutDetector, Lexicon, Params
        from halfword.model import BaseModel, Predictor
        p = Predictor(BaseModel.train(["пойду на рынок. пойду на рынок завтра. пойду на работу"] * 3))
        self.assertGreater(p.bigram_prob("пойду", "на"), 0.9)
        ru, en = Lexicon.load("ru"), Lexicon.load("en")
        par = replace(Params(), prior_share=0.0)
        det = LayoutDetector(ru, en, params=par, bigram=p.bigram_prob)
        self.assertEqual(det.detect("ok пойду yf ").insert, "на ")
        self.assertIsNone(LayoutDetector(ru, en, params=replace(par, ngram_min=0.0),
                                         bigram=p.bigram_prob).detect("ok пойду yf "))


class LookBackTest(unittest.TestCase):
    def test_short_word_before_foreign_term(self):
        from dataclasses import replace
        from halfword.layout import LayoutDetector, Lexicon, Params
        ru, en = Lexicon.load("ru"), Lexicon.load("en")
        det = LayoutDetector(ru, en)
        self.assertEqual(det.detect("b python b ghbdtn ").insert, "и python и привет ")
        off = LayoutDetector(ru, en, params=replace(Params(), lookback=0))
        self.assertEqual(off.detect("b python b ghbdtn ").insert, "и привет ")


class ShortWordAtLanguageEdgeTest(unittest.TestCase):
    """Короткие связки на стыке языков: «main b stable», «f это» в начале строки, «c вщслук» (T-126)."""

    @classmethod
    def setUpClass(cls):
        from halfword.layout import LayoutDetector, Lexicon
        cls.det = LayoutDetector(Lexicon.load("ru"), Lexicon.load("en"))

    def setUp(self):
        from dataclasses import replace
        self.det.p = replace(self.det.p.__class__())
        self.det._cache.clear()

    def test_conjunction_right_after_english_term(self):
        f = self.det.detect("смержил ветки main b ")
        self.assertEqual((f.insert, f.auto, f.switch), ("и ", True, True))

    def test_conjunction_fixed_back_without_switch(self):
        self.det.p.island_now = "later"
        self.assertIsNone(self.det.detect("смержил ветки main b "))
        f = self.det.detect("смержил ветки main b stable ")
        self.assertEqual((f.insert, f.auto, f.switch), ("и stable ", True, False))

    def test_english_message_untouched(self):
        for s in ("i need b ", "plan b ", "check main b ", "разъём type c ", "витамин C ", "у меня план b "):
            self.assertIsNone(self.det.detect(s), s)

    def test_line_start_user_switched_himself(self):
        f = self.det.detect("f это ")
        self.assertEqual((f.insert, f.switch), ("а это ", False))
        self.assertEqual(self.det.detect("ye и ").insert, "ну и ")
        self.assertIsNone(self.det.detect("a это "))   # «a» — английское слово
        self.assertIsNone(self.det.detect("ok это "))

    def test_short_word_before_chain_of_other_layout(self):
        f = self.det.detect("c вщслук ")
        self.assertEqual((f.insert, f.to_cyr), ("с docker ", False))
        self.assertEqual(self.det.detect("z d сдщгв ").insert, "я в cloud ")

    def test_russian_slang_before_chain_stays(self):
        self.assertEqual(self.det.detect("ща ghble? ").insert, "приду, ")  # «ща» не тронуто

    def test_second_term_after_conjunction(self):
        self.assertEqual(self.det.detect("у нас level и ефи ").insert, "tab ")

    def test_yo_by_backtick(self):
        self.assertEqual(self.det.detect("до pipeline to` hfyj ").insert, "ещё рано ")


class TechTokenTest(unittest.TestCase):
    """Технические токены, набранные в русской раскладке, и сленг в начале строки (T-127). Фразы выдуманные."""

    @classmethod
    def setUpClass(cls):
        cls.det = shared()

    def setUp(self):
        from halfword.layout import Params
        self.det.p = Params()
        self.det._cache.clear()

    def fixed(self, typed: str) -> str | None:
        f = self.det.detect(typed)
        return f.insert if f is not None and f.auto else None

    def test_camel_case(self):
        self.assertEqual(self.fixed("залил на ПшеРги "), "GitHub ")
        self.assertEqual(self.fixed("купил шЗрщту "), "iPhone ")
        self.assertEqual(self.fixed("вызов фввУмутеДшыеутук "), "addEventListener ")

    def test_file_name_and_dotted(self):
        self.assertEqual(self.fixed("в ьфштюзн "), "main.py ")
        self.assertEqual(self.fixed("d ьфштюзн "), "в main.py ")  # «d» в начале строки — тоже не та раскладка
        self.assertEqual(self.fixed("смотри дщпюече "), "log.txt ")
        self.assertEqual(self.fixed("метод фккфнюьфз "), "array.map ")

    def test_version_and_ip(self):
        self.assertEqual(self.fixed("версия м2ю1ю3 "), "v2.1.3 ")
        self.assertEqual(self.fixed("адрес 127ю0ю0ю1 "), "127.0.0.1 ")

    def test_letters_with_digits(self):
        self.assertEqual(self.fixed("процессор ч86 "), "x86 ")
        self.assertEqual(self.fixed("кодек р264 "), "h264 ")
        self.assertEqual(self.fixed("видео 1080з "), "1080p ")
        self.assertEqual(self.fixed("тикет ОШКФ-456 "), "JIRA-456 ")
        self.assertEqual(self.fixed("сервер дщсфдрщыеЖ3000 "), "localhost:3000 ")

    def test_flags_tags_constants_paths(self):
        self.assertEqual(self.fixed("тег №кудуфыу "), "#release ")
        self.assertEqual(self.fixed("флаг --рудз "), "--help ")
        self.assertEqual(self.fixed("константа ЬФЧ_ЫШЯУ "), "MAX_SIZE ")
        self.assertEqual(self.fixed("файл Ё.юзкщашду "), "~/.profile ")

    def test_slash_command(self):
        # T-181: «/» в русской раскладке — точка; команда в начале строки и посреди фразы
        self.assertEqual(self.fixed(".рудз "), "/help ")
        self.assertEqual(self.fixed(".сщьзфсе "), "/compact ")
        self.assertEqual(self.fixed("сделай .сдуфк "), "/clear ")
        f = self.det.detect_end(".рудз")
        self.assertEqual((f.insert, f.erase, f.auto), ("/help", 5, True))
        for s in ("конец .это ", "ну ...привет ", ".рф ", "сайт .ру ", "/help ", "...рудз "):
            self.assertIsNone(self.fixed(s), s)

    def test_slash_command_after_learned_mistake(self):
        # «рудз» выучилось из прошлых таких же ошибок, а «help» в своих текстах намного чаще
        counts = {"рудз": 5, "help": 490}
        det = LayoutDetector(ru=self.det.ru, en=self.det.en, known=lambda w: counts.get(w, 0))
        f = det.detect("надо открыть .рудз ")
        self.assertEqual((f.insert, f.auto), ("/help ", True))

    def test_email_in_russian_layout(self):
        # «@» в русской раскладке — «"» (Shift+2), точка — «ю»
        self.assertEqual(self.fixed('мой адрес шмфтюеуые77"ьфшдюсщь '), "ivan.test77@mail.com ")
        self.assertEqual(self.fixed('ьфшд шмфт"зщыеюкг '), "mail ivan@post.ru ")
        for s in ('он сказал"привет" ', 'шмфт"ьфшдюрфр '):
            self.assertIsNone(self.fixed(s), s)

    def test_caps_gibberish(self):
        self.assertEqual(self.fixed("апи вернул ОЫЩТ "), "JSON ")

    def test_russian_and_latin_untouched(self):
        for s in ("залил на GitHub ", "купил iPhone ", "налей 4л ", "стоит 100р ", "ждал 12ч ", "квартира 40 м2 ",
                  "зайди в ВКонтакте ", "летим в Улан-Удэ ", "самолёт ТУ-154 ", "открыл ИП-1 ", "у нас ООО ",
                  "пункт Ч1 ", "см. Р2 "):
            self.assertIsNone(self.det.detect(s), s)  # ни автозамены, ни плашки ⇄

    def test_slang_before_chain(self):
        self.assertEqual(self.fixed("v,? gjpdjybv "), "мб, позвоним ")
        self.assertEqual(self.fixed("rcn? pf,sk "), "кст, забыл ")
        self.assertEqual(self.fixed("jr? z cjukfcty "), "ок, я согласен ")

    def test_slang_after_russian_word(self):
        self.assertEqual(self.fixed("ну v,? gjpdjybv "), "мб, позвоним ")  # раскладка сбилась после «ну»

    def test_slang_with_punctuation_after_english_word(self):
        # «v,?» английским словом не бывает: берём и после английского слова (T-157)
        self.assertEqual(self.fixed("call v,? gjpdjybv "), "мб, позвоним ")

    def test_plain_english_word_before_chain_stays(self):
        self.assertEqual(self.fixed("call of gjpdjybv "), "позвоним ")  # «of» без знаков может быть английским

    def test_inword_auto(self):
        """Посреди слова: с 4-й буквы, только однозначное, с короткими словами слева; верный набор не трогаем."""
        self.assertIsNone(self.det.detect_inword("ghb"))
        f = self.det.detect_inword("lf ghbd")
        self.assertEqual((f.erase, f.insert, f.auto, f.closed), (7, "да прив", True, False))
        self.assertEqual(self.det.detect_inword("d еуые").insert, "в test")
        for text in ("ghbdtn ", "type c", "stre", "прив", "kube", "dock", "сждл"):
            self.assertIsNone(self.det.detect_inword(text), text)

    def test_inword_leaves_code_names(self):
        """T-178: имена из кода, чьё начало по клавишам совпадает с русским словом."""
        for name in ("fcntl", "pthread", "pthread_create", "pthreads", "gmtime", "Pthread", "cfg"):
            for i in range(4, len(name) + 1):
                self.assertIsNone(self.det.detect_inword(name[:i]), name[:i])
            fix = self.det.detect(name + " ")
            self.assertFalse(fix and fix.auto, name)
        self.assertEqual(self.det.detect_inword("pthrf").insert, "зерка")  # разошлось с pthread: переводим

    def test_code_name_goes_only_with_wrong_neighbour(self):
        self.assertIsNone(self.fixed("правлю cfg "))
        self.assertEqual(self.fixed("cfg ytn "), "сап нет ")

    def test_hyphenated_word_with_own_frequent_part(self):
        """Через дефис стоит частое русское слово, вторая часть незнакома: это не английский в чужой раскладке."""
        self.assertIsNone(self.fixed("по-пгк "))
        self.assertEqual(self.fixed("щт-дшту "), "on-line ")
        self.assertEqual(self.fixed("ащддщц-гз "), "follow-up ")

    def test_inword_by_letters_when_not_in_lexicon(self):
        """Слова нет в словаре: с 5-й буквы, если набранное на английское не похоже, а перевод похож на русское."""
        self.assertEqual(self.det.ru.zipf("тупляет"), 0)
        self.assertIsNone(self.det.detect_inword("negk"))
        f = self.det.detect_inword("negkz")
        self.assertEqual((f.erase, f.insert, f.auto, f.closed), (5, "тупля", True, False))
        for text in ("kubectl", "nginx", "systemctl", "kwargs", "тупляю", "ывапр"):
            for i in range(4, len(text) + 1):
                self.assertIsNone(self.det.detect_inword(text[:i]), text[:i])

    def test_inword_clean_texts_untouched(self):
        for name in ("clean_ru", "clean_en", "hard_ru", "hard_en"):
            path = Path(__file__).parent / "fixtures" / "layout" / f"{name}.txt"
            for line in path.read_text(encoding="utf-8").splitlines():
                for i in range(4, len(line) + 1):
                    self.assertIsNone(self.det.detect_inword(line[:i]), line[:i])

    def test_open_word_takes_wrong_layout_chain_to_the_left(self):
        # T-154: Tab на «ghbdtn ltkf» исправляет всю цепочку, а не только последнее слово
        f = self.det.detect("ghbdtn ltkf")
        self.assertEqual((f.original, f.insert, f.erase, f.closed), ("ghbdtn ltkf", "привет дела", 11, False))
        f = self.det.detect("мы сказали ghbdtn ltkf")
        self.assertEqual((f.original, f.insert), ("ghbdtn ltkf", "привет дела"))

    def test_open_word_leaves_right_word_to_the_left(self):
        f = self.det.detect("hello ltkf")
        self.assertTrue(f is None or f.original == "ltkf")

    def test_comma_is_sign_or_letter_by_context(self):
        # T-156: запятая после слова — знак, если без неё слово русское; «хлеб» — буква «б»
        self.assertEqual(self.det.convert_last("ghbdtn, rfr").insert, "привет, как")
        self.assertEqual(self.det.convert_last("[kt,").insert, "хлеб")

    def test_of_is_shcha_before_russian(self):
        self.assertEqual(self.fixed("of ghble? "), "ща приду, ")
        f = self.det.detect("of собака ")  # неоднозначно (английское «of» или «ща»): подсказка, не автозамена
        self.assertEqual((f.insert, f.auto), ("ща собака ", False))
        self.assertIsNone(self.det.detect("of course "))
        self.assertIsNone(self.det.detect("the slang of собака "))  # не в начале строки и не после русского слова


class TypingScenariosTest(unittest.TestCase):
    """Стенд набора (halfword.evaluate_typing): живая раскладка окна, Alt+Shift и автозамена. Пороги — от замера
    2026-12-05 (сценарии 97%, смешанный набор 90%, чистые не портятся); упало — смотреть --show fail."""

    def test_scenarios(self):
        from halfword import evaluate_typing as E
        from halfword.layout import LayoutDetector, Lexicon
        det = LayoutDetector(Lexicon.load("ru"), Lexicon.load("en"))
        r = E.run(E.load_scenarios(), det)
        self.assertEqual(r["clean_spoiled"], 0)
        self.assertGreaterEqual(r["errors_fixed"], 0.968)   # замер 10.12: 68/70 = 0.971 (минус 0.3 п.п., D-066)
        from halfword.mixed_text import mixed_messages
        r = E.run(E.make_generated(mixed_messages(1), 1), det)
        self.assertEqual(r["clean_spoiled"], 0)
        self.assertGreaterEqual(r["errors_fixed"], 0.911)   # замер 10.12: 0.914

    def test_scenarios_with_enter(self):
        """T-158: сообщение кончается Enter, последнее слово исправляется так же, как перед пробелом."""
        from halfword import evaluate_typing as E
        from halfword.mixed_text import mixed_messages
        det = shared()
        for scs, floor in ((E.load_scenarios(), 0.968), (E.make_generated(mixed_messages(1), 1), 0.9)):
            r = E.run(scs, det, enter=True)
            self.assertEqual(r["clean_spoiled"], 0)
            self.assertGreaterEqual(r["errors_fixed"], floor)


class DetectEndTest(unittest.TestCase):
    """T-158: detect_end решает по последнему слову перед Enter, пробел после него не вставляет."""

    def test_last_word_fixed_without_space(self):
        f = shared().detect_end("ghbdtn")
        self.assertIsNotNone(f)
        self.assertEqual((f.insert, f.erase, f.original, f.auto), ("привет", 6, "ghbdtn", True))
        f = shared().detect_end("с docker на ыукмук")
        self.assertEqual((f.insert, f.erase), ("server", 6))

    def test_nothing_to_fix(self):
        for text in ("", "привет", "hello world", "ghbdtn ", "привет "):
            self.assertIsNone(shared().detect_end(text), text)


class PersonalLatinTest(unittest.TestCase):
    """Латинский мусор в личной модели не делает автозамену в латиницу.

    Русское слово, которого нет в словаре («шмыгечка»), однажды ушло в поле английскими буквами («ivsutxrf») и
    выучилось как слово: оно похоже на английское не меньше, чем набранное на русское. Двух таких счётов хватало,
    чтобы детектор сам менял русское слово на латинский мусор и переключал раскладку."""

    def det(self, counts):
        base = shared()
        return LayoutDetector(ru=base.ru, en=base.en, known=lambda w: counts.get(w, 0))

    def test_known_email_still_auto(self):
        det = self.det({"ivan.test77@mail.com": 3})
        f = det.detect('мой адрес шмфтюеуые77"ьфшдюсщь ')
        self.assertEqual((f.insert, f.auto), ("ivan.test77@mail.com ", True))

    def test_learned_garbage_does_not_auto_fix(self):
        det = self.det({"ivsutxrf": 2})
        for text in ("шмыгечка ", "привет шмыгечка "):
            f = det.detect(text)
            self.assertFalse(f is not None and f.auto, (text, f))
        f = det.detect_end("привет шмыгечка")
        self.assertFalse(f is not None and f.auto, f)

    def test_dictionary_targets_still_auto(self):
        det = self.det({"ivsutxrf": 2, "server": 3})
        self.assertEqual(det.detect("ащк ").insert, "for ")
        f = det.detect("с docker на ыукмук ")
        self.assertTrue(f.auto)
        self.assertIn("server", f.insert)
        self.assertEqual(det.detect("ghbdtn ").insert, "привет ")



class LabelLetterTest(unittest.TestCase):
    """T-141: «на D b dct» — заглавная латинская буква посреди русской фразы остаётся, цепочка за ней переводится."""

    def check(self, text, insert):
        f = shared().detect(text)
        self.assertIsNotNone(f, text)
        self.assertEqual(f.insert, insert)

    def test_drive_letter_kept(self):
        self.check("копию положила на D b dct hf,jnftn ", "и все работает ")
        self.check("на диске C gjcvjnhb ", "посмотри ")
        self.check("план B yt hf,jnftn ", "не работает ")

    def test_line_and_sentence_start_still_converted(self):
        self.check("D b dct hf,jnftn ", "В и все работает ")
        self.check("готово. D xtv ltkj ", "В чем дело ")


if __name__ == "__main__":
    unittest.main()
