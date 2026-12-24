"""Автоисправление опечаток: исправитель по типам опечаток, что он не трогает, автозамена на разделителе в App
с отменой Backspace и испытательный срок новых слов в UserModel. Слова выдуманные или общеупотребительные."""
import copy
import difflib
import json
import queue
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from halfword import app as A
from halfword import autocorrect as AC
from halfword import config as C
from halfword import evaluate_autocorrect as EA
from halfword import noise
from halfword import typo
from halfword import winhook as W
from halfword.layout import LayoutDetector
from halfword.model import TRIAL_WEIGHT, BaseModel, Predictor, UserModel
from tests.test_app_usage import make_app, test_cfg

_CORR = None


def corrector(**kw):
    """Исправитель без языковой модели (оценка по частотам) и с малым индексом двух правок: быстро и одинаково."""
    global _CORR
    if _CORR is None:
        _CORR = AC.Corrector(typo.default_lexicons(), params=AC.Params(index_zipf=4.0))
        _CORR.index()
    _CORR.never = set(kw.get("never", ()))
    _CORR.extra = None  # App подменяет на свои счёты
    return _CORR


class TypesTest(unittest.TestCase):
    """Каждый тип опечатки исправляется в задуманное слово."""

    def fix(self, word, ctx=()):
        fx = corrector().correct(word, list(ctx))
        return fx.word if fx else None

    def test_swap(self):
        self.assertEqual(self.fix("напсиал", ["он"]), "написал")
        self.assertEqual(self.fix("елси"), "если")

    def test_omit(self):
        self.assertEqual(self.fix("напсал", ["он"]), "написал")
        self.assertEqual(self.fix("котрый", ["дом"]), "который")

    def test_double(self):
        self.assertEqual(self.fix("сегоддня"), "сегодня")
        self.assertEqual(self.fix("написсал", ["он"]), "написал")

    def test_near_key(self):
        self.assertEqual(self.fix("хорошиф", ["очень"]), "хороший")
        self.assertEqual(self.fix("спасибл"), "спасибо")

    def test_two_edits(self):
        self.assertEqual(self.fix("нпаисал", ["он"]), "написал")
        self.assertEqual(self.fix("прыиыет"), "привет")

    def test_hyphen_part(self):
        self.assertEqual(self.fix("что-нибуь", ["скажи"]), "что-нибудь")
        self.assertEqual(self.fix("когад-то"), "когда-то")

    def test_english(self):
        self.assertEqual(self.fix("compter", ["my"]), "computer")

    def test_yo_typed(self):
        self.assertEqual(self.fix("ешё", ["давай"]), "ещё")

    def test_typed_without_yo_gets_form_without_yo(self):
        fx = corrector().correct("самолтом", ["летел"])
        self.assertIsNotNone(fx)
        self.assertNotIn("ё", fx.word)

    def test_case_kept(self):
        self.assertEqual(self.fix("Напсиал"), "Написал")


class LeaveAloneTest(unittest.TestCase):
    """Что исправитель не трогает."""

    def test_known_short_caps_mixed(self):
        c = corrector()
        for w in ("написал", "интерфейс", "еще", "чт", "НАПСИАЛ", "напsиал", "q1", "дом-музей"):
            fx = c.correct(w, [])
            self.assertFalse(fx and fx.word, w)

    def test_never_list(self):
        self.assertIsNone(corrector(never=["напсиал"]).correct("напсиал", ["он"]))

    def test_capitalized_mid_sentence_needs_more_confidence(self):
        """С большой буквы не в начале предложения — скорее имя: слабое исправление не делается."""
        c = corrector()
        self.assertEqual(c.correct("Прыиыет", [], start=True).word, "Привет")
        fx = c.correct("Прыиыет", ["и"], start=False)
        self.assertFalse(fx and fx.word)

    def test_morph_word_kept(self):
        """Редкое настоящее слово (есть в морфословаре) остаётся, если исправление не намного вероятнее."""
        c = AC.Corrector(corrector().lexicons, params=corrector().p, is_word=lambda w: w == "прыиыет")
        c._index = corrector().index()
        fx = c.correct("прыиыет", [])
        self.assertFalse(fx and fx.word)
        self.assertEqual(corrector().correct("прыиыет", []).word, "привет")


class CarefulTest(unittest.TestCase):
    """Осторожный режим: явная опечатка исправляется, имена, латиница, редкие формы и неясное остаются."""

    def fix(self, word, ctx=(), start=None, is_word=None):
        c = corrector()
        with mock.patch.object(c, "p", AC.careful()), mock.patch.object(c, "is_word", is_word):
            fx = c.correct(word, list(ctx), start)
        return fx.word if fx and fx.word else None

    def test_clear_typos_fixed(self):
        for bad, ctx, good in (("напсиал", ["он"], "написал"), ("спасибл", [], "спасибо"), ("сегоддня", ["я"], "сегодня"),
                               ("Сегоддня", [], "Сегодня")):
            with self.subTest(bad):
                self.assertEqual(self.fix(bad, ctx), good)

    def test_left_alone(self):
        for why, bad, ctx in (("имя в середине", "Напсиал", ["он"]), ("латиница", "compter", ["my"]),
                              ("короткое", "нп", ["он", "был"]), ("неясно, какое слово", "учть", ["надо"])):
            with self.subTest(why):
                self.assertIsNone(self.fix(bad, ctx))
        self.assertEqual(corrector().correct("compter", ["my"]).word, "computer")  # обычный режим прежний

    def test_rare_form_from_morph_dictionary(self):
        self.assertIsNone(self.fix("напсиал", ["он"], is_word=lambda w: w == "напсиал"))

    def test_sentence_start_needs_more(self):
        fx = corrector().correct("Напсиал", [], True)
        with mock.patch.object(corrector(), "p", AC.careful()) as p:
            p.start_margin = fx.score + 1
            self.assertEqual(corrector().correct("Напсиал", [], True).word, "")
            self.assertEqual(corrector().correct("напсиал", [], True).word, "написал")


class HelpersTest(unittest.TestCase):
    def test_last_word(self):
        self.assertEqual(AC.last_word("Привет, как дла"), ("дла", ["привет", "как"], False))
        self.assertEqual(AC.last_word("Готово. Сегоддня"), ("Сегоддня", [], True))
        for s in ("почта@сайт", "12ab", "", "путь/к/фйлу"):
            self.assertIsNone(AC.last_word(s), s)

    def test_index_cache_roundtrip(self):
        idx = AC.DeleteIndex(["кот", "кит", "дом"])
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "i.bin"
            idx.save(p, "t1")
            got = AC.DeleteIndex.load(p, "t1")
            self.assertEqual(got.words, idx.words)
            self.assertEqual(list(got.keys), list(idx.keys))
            self.assertIsNone(AC.DeleteIndex.load(p, "t2"))
        self.assertEqual(idx.lookup("кт"), {"кот", "кит"})


class TrialTest(unittest.TestCase):
    """Испытательный срок: слово, похожее на опечатку, учится с малым весом до трёх разных дней."""

    def setUp(self):
        self.u = UserModel()
        self.day = 100
        self.u.today = lambda: self.day
        self.u.suspect = lambda w: w == "напсиал"

    def test_light_until_three_days(self):
        u = self.u
        u.learn("<s>", "<s>", "напсиал")
        u.learn("<s>", "<s>", "напсиал")
        self.assertAlmostEqual(u.uni["напсиал"], 2 * TRIAL_WEIGHT)
        self.day = 101
        u.learn("<s>", "<s>", "напсиал")
        self.assertIn("напсиал", u.trial)
        self.day = 102
        u.learn("<s>", "<s>", "напсиал")
        self.assertNotIn("напсиал", u.trial)
        self.assertAlmostEqual(u.uni["напсиал"], 4.0)

    def test_confirm_and_normal_words(self):
        u = self.u
        u.learn("<s>", "<s>", "напсиал")
        u.learn("<s>", "<s>", "привет")
        self.assertEqual(u.uni["привет"], 1)
        u.confirm("напсиал")
        self.assertAlmostEqual(u.uni["напсиал"], 1.0)
        self.assertAlmostEqual(u.bi["<s>"]["напсиал"], 1.0)
        u.learn("<s>", "<s>", "напсиал")
        self.assertAlmostEqual(u.uni["напсиал"], 2.0)

    def test_unlearn_and_save(self):
        u = self.u
        u.learn("<s>", "<s>", "напсиал")
        u.learn("<s>", "<s>", "напсиал")
        u.unlearn("<s>", "<s>", "напсиал")
        self.assertAlmostEqual(u.uni["напсиал"], TRIAL_WEIGHT)
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "u.json"
            u.save(p)
            self.assertEqual(UserModel.load(p).trial, {"напсиал": [100]})


class Field:
    def __init__(self):
        self.text = ""

    def key(self, vk, scan=0, extended=False, extra=0):
        if vk == W.VK_BACK:
            self.text = self.text[:-1]

    def send(self, text, gap_s=0.0, extra=0):
        self.text += text


class AppTypoTest(unittest.TestCase):
    """Автозамена опечатки на разделителе и отмена, как у раскладки."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.field = Field()
        self.saved = []
        patches = [
            mock.patch.object(A, "user32", SimpleNamespace(GetForegroundWindow=lambda: 1234)),
            mock.patch.object(A, "process_name", lambda h: "notepad.exe"),
            mock.patch.object(A, "send_key", self.field.key),
            mock.patch.object(A, "send_text", self.field.send),
            mock.patch.object(A, "focus_hkl", lambda fg=None: 0x4190419),
            mock.patch.object(A, "switch_layout", lambda *a, **k: self.fail("раскладку переключать нельзя")),
            mock.patch.object(C, "LAYOUT_STATE_FILE", Path(self.tmp.name) / "layout_state.json"),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        me = self.me = make_app(Path(self.tmp.name))
        me.cfg = test_cfg(layout_mode="off", typo_mode="auto", learn=True)
        me.cfg.save = lambda: self.saved.append(1)
        me.predictor = Predictor(BaseModel.train(["он написал письмо"] * 3), UserModel())
        me.root = SimpleNamespace(after=lambda ms, fn, *a: None)
        me.overlay = SimpleNamespace(show=lambda *a, **k: None, hide=lambda: None)
        me.layout_state = {}
        me._handle("reset", "init")
        me._set_corrector(corrector())
        me.corrector.never = set()

    def type_(self, text):
        for ch in text:
            self.field.text += ch
            self.me._handle("char", ch)

    def rows(self, out):
        return [r for r in self.me.usage.rows if r.get("src") == "autofix" and r["out"] == out]

    def test_context_candidates_come_from_predictor(self):
        self.assertIn("написал", self.me.corrector.context_cands(["он"]))

    def test_fixes_on_space_and_learns_intended_word(self):
        self.type_("он напсиал ")
        self.assertEqual(self.field.text, "он написал ")
        self.assertEqual(self.me.buf, "он написал ")
        self.assertTrue(self.me.shared.undo_armed)
        self.assertTrue(self.me.shared.layout_gate)
        self.assertEqual(self.me.predictor.user.uni.get("напсиал", 0), 0)
        self.assertGreater(self.me.predictor.user.uni.get("написал", 0), 0)
        r = self.rows("accepted")[0]
        self.assertNotIn("напсиал", json.dumps(r, ensure_ascii=False))

    def test_undo_learns_typed_word_with_full_weight(self):
        self.type_("он напсиал ")
        self.me._handle("layout_undo")
        self.me._handle("layout_undo")
        u = self.me.predictor.user
        self.assertNotIn("напсиал", u.trial)
        self.assertAlmostEqual(u.uni.get("напсиал", 0), 1.0)
        self.assertEqual(u.uni.get("написал", 0), 0)

    def test_fixes_before_comma(self):
        self.type_("он напсиал,")
        self.assertEqual(self.field.text, "он написал,")

    def test_undo_restores_and_second_undo_goes_to_never(self):
        self.me.cfg.learn = False  # иначе отменённое слово за пару наборов станет своим и исправляться не будет
        self.type_("он напсиал ")
        self.me._handle("layout_undo")     # первый Backspace — только пробел
        self.assertEqual(self.field.text, "он написал")
        self.me._handle("layout_undo")     # второй — вернуть набранное
        self.assertEqual(self.field.text, "он напсиал")
        self.assertEqual(len(self.rows("undone")), 1)
        self.type_(" и снова напсиал ")
        self.assertEqual(self.field.text, "он напсиал и снова написал ")
        self.me._handle("layout_undo")
        self.me._handle("layout_undo")
        self.assertIn("напсиал", self.me.cfg.typo_never)
        self.assertEqual(len(self.rows("never")), 1)
        self.type_(" напсиал ")
        self.assertTrue(self.field.text.endswith(" напсиал "))

    def test_undo_in_unknown_field_leaves_nothing_on_disk(self):
        """Не удалось узнать, пароль ли это: слово не учится и не пишется в config.json, но исправлять его перестаём."""
        self.me.caret.is_password = lambda h: None
        user = self.me.predictor.user
        user.trial["напсиал"] = ["2026-01-01"]
        for _ in range(2):
            self.type_(" он напсиал ")
            self.assertTrue(self.me.unsure)
            self.assertTrue(self.field.text.endswith("он написал "))
            self.me._handle("layout_undo")
            self.me._handle("layout_undo")
            self.assertTrue(self.field.text.endswith("он напсиал"))
            self.assertEqual((self.me.cfg.typo_never, self.saved), ([], []))
            self.assertFalse(C.LAYOUT_STATE_FILE.exists())
            self.assertIn("напсиал", user.trial)
            self.assertEqual(dict(user.uni), {})
        self.type_(" напсиал ")
        self.assertTrue(self.field.text.endswith(" напсиал "))

    def test_off_mode_and_known_word(self):
        self.type_("он написал ")
        self.assertEqual(self.field.text, "он написал ")
        self.me.cfg.typo_mode = "off"
        self.type_("напсиал ")
        self.assertTrue(self.field.text.endswith("напсиал "))

    def careful(self):
        """Режим переключён в настройках: пороги исправителя меняются на ходу."""
        c = self.me.corrector
        self.addCleanup(setattr, c, "p", c.p)
        self.addCleanup(setattr, c, "is_word", c.is_word)
        c.is_word = lambda w: False  # морфословарь есть, но этих слов не знает
        self.me.cfg.typo_mode = "careful"
        self.me._typo_params()

    def test_careful_mode_fixes_clear_typo_with_undo(self):
        self.careful()
        self.type_("он напсиал ")
        self.assertEqual(self.field.text, "он написал ")
        self.me._handle("layout_undo")
        self.me._handle("layout_undo")
        self.assertEqual(self.field.text, "он напсиал")

    def test_careful_mode_leaves_names_and_latin(self):
        self.careful()
        self.type_("он Напсиал compter ")
        self.assertEqual(self.field.text, "он Напсиал compter ")
        self.assertFalse(self.me.shared.undo_armed)

    def test_careful_leaves_word_typed_in_other_layout(self):
        """«вкшму» это «drive» на русской раскладке: на плашке ⇄, на «вашему» слово не меняется."""
        self.careful()
        self.me.cfg.layout_mode = "suggest"
        self.assertEqual(self.me.corrector.correct("вкшму", ["надо"]).word, "вашему")
        self.me.layout = LayoutDetector(*typo.default_lexicons())
        self.type_("надо вкшму ")
        self.assertEqual(self.field.text, "надо вкшму ")

    def other_layout(self):
        """Режим «все похожие»: слово «мшуцы» это «views» на русской раскладке, исправитель видит в нём «мышцы»."""
        self.me.cfg.layout_mode, self.me.cfg.learn = "suggest", False
        self.me.layout = LayoutDetector(*typo.default_lexicons())
        self.assertEqual(self.me.corrector.correct("мшуцы", ["надо"]).word, "мышцы")

    def test_word_typed_in_other_layout_is_left(self):
        self.other_layout()
        self.type_("надо мшуцы ")
        self.assertEqual(self.field.text, "надо мшуцы ")
        self.type_("и надо мшуцы")
        self.me._handle("enter_fix")
        self.assertTrue(self.field.text.endswith("и надо мшуцы"))

    def test_word_typed_in_other_layout_is_left_by_phrase_check(self):
        self.other_layout()
        self.me.cfg.typo_phrase = True
        with mock.patch.object(A.phrase, "rescore", side_effect=AssertionError):
            self.type_("надо мшуцы.")
        self.assertEqual(self.field.text, "надо мшуцы.")

    def test_phrase_check_skips_other_layout_word_without_a_fix(self):
        """Исправитель промолчал (на другой раскладке это частое слово): соседей по такому слову не меняем."""
        self.other_layout()
        self.me.cfg.typo_phrase = True
        fx = self.me.corrector.correct("црфе", ["надо"])
        self.assertFalse(fx is not None and fx.word)
        with mock.patch.object(A.phrase, "rescore", return_value=[]) as rescore:
            self.type_("надо црфе.")
            rescore.assert_not_called()
            self.type_(" надо дом.")
            rescore.assert_called()

    def test_plain_typo_is_still_fixed_with_layout_detector(self):
        self.other_layout()
        self.type_("он напсиал ")
        self.assertEqual(self.field.text, "он написал ")

    def test_careful_missing_space_only_after_comma(self):
        self.careful()
        self.type_("вот дом,письмо ")
        self.assertEqual(self.field.text, "вот дом, письмо ")
        self.type_("и дом.письмо ")
        self.assertTrue(self.field.text.endswith("и дом.письмо "))

    def test_careful_ignores_phrase_setting(self):
        self.careful()
        self.me.cfg.typo_phrase = True
        with mock.patch.object(A.phrase, "rescore", side_effect=AssertionError):
            self.type_("он написал письмо. ")

    def test_careful_needs_morph_dictionary(self):
        """Без pymorphy3 осторожный режим молчит: редкие формы отличить от опечаток нечем."""
        self.careful()
        self.me.corrector.is_word = None
        self.me._typo_params()
        self.assertIsNone(self.me.corrector)
        self.me.layout, self.me._typo_loading = SimpleNamespace(), False
        with mock.patch("halfword.morph.available", return_value=False), self.assertLogs(A.log, "WARNING"):
            self.me._init_typo()
        self.assertFalse(self.me._typo_loading)
        self.type_("он напсиал ")
        self.assertEqual(self.field.text, "он напсиал ")

    def no_morph(self, install):
        """Осторожный режим в окружении без pymorphy3; install — что делает установка (вместо pip)."""
        self.careful()
        self.me.corrector.is_word = None
        self.me._typo_params()
        keys = SimpleNamespace(convert=lambda w, to_en: w)
        self.me.layout, self.me._typo_loading = SimpleNamespace(
            ru=None, en=None, keys=keys, detect=lambda text: None), False
        self.me.pair = SimpleNamespace(ok=True)
        self.me.cmds = queue.Queue()
        self.there = False
        self.calls = 0

        def build(*a, **kw):  # своя копия: общий исправитель тестов не трогаем
            c = copy.copy(corrector())
            idx = c.index()
            c.is_word, c.index = kw["is_word"], lambda *a: idx
            return c

        def run():
            self.calls += 1
            install()
        self.me.updater = SimpleNamespace(install_morph=run)
        for p in (mock.patch("halfword.morph.available", lambda: self.there), mock.patch("halfword.morph.refresh", lambda: None),
                  mock.patch("halfword.morph.is_word", lambda w: False),
                  mock.patch.object(AC, "Corrector", build)):
            p.start()
            self.addCleanup(p.stop)

    def test_missing_morph_is_installed_and_mode_starts_working(self):
        """Обновившийся человек выбрал осторожный режим: модуль ставится сам, исправление включается без перезапуска."""
        gate = threading.Event()
        self.addCleanup(gate.set)
        self.no_morph(lambda: (gate.wait(5), setattr(self, "there", True)))
        self.assertEqual(self.me.typo_status(), "no_module")
        self.me._init_typo()
        self.assertEqual(self.me.typo_status(), "installing")
        self.assertFalse(self.me._install_morph())  # второй раз параллельно не ставится
        gate.set()
        self.me.cmds.get(timeout=5)()
        self.assertEqual(self.me.typo_status(), "loading")
        self.me.cmds.get(timeout=5)()
        self.assertEqual((self.me.typo_status(), self.calls), ("on", 1))
        self.type_("он напсиал ")
        self.assertEqual(self.field.text, "он написал ")

    def test_failed_install_is_shown_and_not_repeated_by_itself(self):
        def fail():
            raise A.U.UpdateError("нет сети")
        self.no_morph(fail)
        self.me._init_typo()
        self.me.cmds.get(timeout=5)()
        self.assertEqual((self.me.typo_status(), self.me._morph_error), ("failed", "нет сети"))
        self.me._init_typo()  # сохранили любую настройку: сам больше не пробует
        self.assertEqual(self.calls, 1)
        self.assertTrue(self.me._install_morph())  # кнопка в панели
        self.me.cmds.get(timeout=5)()
        self.assertEqual(self.calls, 2)

    def test_module_is_not_installed_for_other_modes(self):
        self.no_morph(lambda: None)
        for mode in ("off", "auto"):
            self.me.cfg.typo_mode = mode
            self.me._init_typo()
        self.me.cmds.get(timeout=5)()  # дождаться загрузки, пока подмены на месте
        self.assertEqual((self.calls, self.me.typo_status()), (0, "on"))

    def test_module_install_and_update_do_not_overlap(self):
        """Оба пишут в одно окружение: обновление ждёт установку модуля, установка не начинается посреди обновления."""
        gate = threading.Event()
        self.addCleanup(gate.set)
        self.no_morph(lambda: gate.wait(5))
        applied = []
        up = self.me.updater
        up.busy, up.apply = "updating", lambda: applied.append(1) or {}
        self.assertFalse(self.me._install_morph())
        up.busy = ""
        self.assertTrue(self.me._install_morph())
        self.assertFalse(self.me._update_apply())
        self.assertEqual(applied, [])
        gate.set()
        self.me.cmds.get(timeout=5)()

    def test_refresh_forgets_answers_given_without_the_module(self):
        from halfword import morph, phrase
        caches = (morph.parses, morph.compat, morph.is_word, phrase.forms)
        self.addCleanup(morph.refresh)
        morph.refresh()
        with mock.patch.object(morph, "available", return_value=False):
            morph.compat("синий", "лес"), morph.is_word("лес"), phrase.forms("лес")
        self.assertTrue(all(c.cache_info().currsize for c in caches))
        morph.refresh()
        self.assertEqual([c.cache_info().currsize for c in caches], [0] * 4)

    def test_mode_switch_changes_thresholds(self):
        self.careful()
        self.assertEqual(self.me.corrector.p, AC.careful())
        self.me.cfg.typo_mode = "auto"
        self.me._typo_params()
        self.assertEqual(self.me.corrector.p, AC.Params())

    def test_notepad_insert_paced(self):
        """Блокнот: Backspace стирания с паузами и пауза перед вставкой, буквы с паузой 15 мс (иначе WinUI путает
        символы); в других программах стирание пачкой, как раньше."""
        sleeps = []
        with mock.patch.object(A.time, "sleep", sleeps.append), mock.patch.object(A, "winmm", mock.Mock()):
            gaps = []
            with mock.patch.object(A, "send_text", lambda t, gap_s=None: (gaps.append(gap_s), self.field.send(t))):
                self.me.exe = "notepad.exe"
                self.me._insert("написал ", erase=3)
                self.me.exe = "telegram.exe"
                self.me._insert("x", erase=2)
        bs, settle, ch = A.INSERT_PACE["notepad.exe"]
        self.assertEqual(sleeps, [bs] * 3 + [settle])
        self.assertEqual(gaps, [ch, None])

    def test_dev_log_only_when_enabled(self):
        """Режим разработчика: без флага журнал не пишется, с флагом — каждое закрытое слово с решением и отмена."""
        dev = Path(self.tmp.name) / "dev"
        with mock.patch.object(C, "DEV_DIR", dev):
            self.type_("он напсиал ")
            self.assertFalse(dev.exists())
            self.me._handle("layout_undo")
            self.me.cfg.typo_dev_log = True
            self.type_(" потом напсиал ")
            self.me._handle("layout_undo")
            self.me._handle("layout_undo")
            rows = [json.loads(s) for f in dev.glob("typo-*.jsonl") for s in f.read_text(encoding="utf-8").splitlines()]
        words = [r for r in rows if r["ev"] == "word"]
        # пробел после отмены закрывает слово перед ним ещё раз
        self.assertEqual([r["typed"] for r in words], ["написал", "потом", "напсиал"])
        self.assertEqual(words[1]["why"], "known")
        self.assertEqual((words[2]["why"], words[2]["fix"]), ("fix", "написал"))
        self.assertEqual(words[2]["ctx"][-1], "потом")
        self.assertEqual([r["typed"] for r in rows if r["ev"] == "undone"], ["напсиал"])

    def bs_(self, n):
        for _ in range(n):
            self.field.text = self.field.text[:-1]
            self.me._handle("bs")

    def test_dev_log_self_fix_pairs(self):
        """Режим разработчика: стёртое Backspace и набранное заново слово даёт пару "было" и "стало"."""
        dev = Path(self.tmp.name) / "dev"
        with mock.patch.object(C, "DEV_DIR", dev):
            self.type_("он видел кота ")
            self.bs_(3)
            self.type_("ошку ")
            self.assertFalse(dev.exists())
            self.me.cfg.typo_dev_log = True
            self.type_("и кота ")
            self.bs_(5)
            self.type_("кошку ")
            self.type_("пото")
            self.bs_(1)
            self.type_("ом ")
            self.type_("всё ")
            rows = [json.loads(s) for f in dev.glob("typo-*.jsonl") for s in f.read_text(encoding="utf-8").splitlines()]
        pairs = [(r["typed"], r["final"], r["closed"]) for r in rows if r["ev"] == "self_fix"]
        self.assertEqual(pairs, [("кота", "кошку", True), ("пото", "потом", False)])
        fix = [r for r in rows if r["ev"] == "self_fix"][0]
        self.assertEqual(fix["ctx"], ["кошку", "и"])

    def test_own_word_known_after_trial(self):
        """Своё слово, похожее на опечатку, становится своим после наборов в три разных дня."""
        u = self.me.predictor.user
        for day in (1, 1, 2):
            u.today = lambda d=day: d
            u.learn("<s>", "<s>", "напсиал")
        self.assertIn("напсиал", u.trial)
        self.type_("он напсиал ")
        self.assertEqual(self.field.text, "он написал ")
        for day in (3, 3, 3):
            u.today = lambda d=day: d
            u.learn("<s>", "<s>", "напсиал")
        self.assertNotIn("напсиал", u.trial)
        self.type_("и напсиал ")
        self.assertEqual(self.field.text, "он написал и напсиал ")

    def terminal(self):
        """Окно терминала: UIA отдаёт строку без пробела в конце."""
        self.me.exe = "windowsterminal.exe"
        self.me.cfg.layout_auto_off = []
        self.me.caret = SimpleNamespace(is_password=lambda h: False, text_after_caret=lambda n=1: "",
                                        text_before_caret=lambda n=200: ("❯ " + self.field.text).rstrip(" ")[-n:])

    def test_terminal_reset_after_space_keeps_words_apart(self):
        self.terminal()
        self.type_("он ")
        self.me._handle("reset", "ctrl-bs")     # буфер забыт, в поле «он » с невидимым пробелом
        self.me._handle("char", "н")            # поле букву ещё не показало
        self.me._sync_field()
        self.assertNotIn("онн", self.me.buf)
        self.field.text += "н"
        self.type_("апсиал ")
        self.assertEqual(self.field.text, "он написал ")
        self.assertEqual(self.me.predictor.user.uni.get("оннапсиал", 0), 0)

    def test_terminal_glued_buffer_fixed_from_field(self):
        self.terminal()
        self.type_("вот он")
        self.field.text = "вот он "             # пробел есть в поле, но не в буфере
        self.type_("напсиал ")
        self.assertEqual(self.field.text, "вот он написал ")
        self.assertTrue(self.me.buf.endswith("вот он написал "))
        self.assertEqual(self.me.predictor.user.uni.get("оннапсиал", 0), 0)

    def test_same_word_typed_again_is_refusal(self):
        self.type_("он напсиал ")
        self.assertEqual(self.field.text, "он написал ")
        for _ in range(len("написал ")):
            self.field.text = self.field.text[:-1]
            self.me.undo = None
            self.me._handle("bs")
        self.type_("напсиал ")
        self.assertEqual(self.field.text, "он напсиал ")
        self.assertNotIn("напсиал", self.me.predictor.user.trial)
        self.assertGreaterEqual(self.me.predictor.user.uni.get("напсиал", 0), 1.0)

    def _erase(self, n):
        self.me.undo = None
        for _ in range(n):
            self.field.text = self.field.text[:-1]
            self.me._handle("bs")

    def test_same_typo_in_next_message_or_sentence_is_fixed(self):
        """Исправленное осталось на месте, ту же опечатку сделали дальше: это не отказ от исправления."""
        for mode in ("auto", "careful"):
            for typo, right in (("Елси", "Если"), ("он напсиал", "он написал")):
                with self.subTest(mode=mode, typo=typo, after="enter"):
                    self.setUp()
                    if mode == "careful":
                        self.careful()
                    self.type_(typo + " успею")
                    self.me._handle("enter")
                    self.field.text = ""
                    self.type_(typo + " ")
                    self.assertEqual(self.field.text, right + " ")
            with self.subTest(mode=mode, after="dot"):
                self.setUp()
                if mode == "careful":
                    self.careful()
                self.type_("Елси успею. Елси ")
                self.assertEqual(self.field.text, "Если успею. Если ")

    def test_erased_and_typed_again_is_refusal_in_any_way(self):
        with self.subTest("стёрли часть слова"):
            self.type_("Елси ")
            self._erase(4)
            self.type_("лси ")
            self.assertEqual(self.field.text, "Елси ")
        with self.subTest("стёрли и следующее слово"):
            self.setUp()
            self.type_("Елси успею")
            self._erase(len("Если успею"))
            self.type_("Елси ")
            self.assertEqual(self.field.text, "Елси ")
        with self.subTest("Ctrl+Backspace"):
            self.setUp()
            self.type_("Елси ")
            self.me._handle("reset", "ctrl-bs")
            self.field.text = ""
            self.type_("Елси ")
            self.assertEqual(self.field.text, "Елси ")

    def test_same_typo_in_other_window_is_fixed(self):
        self.type_("Елси ")
        self.field.text = ""
        with mock.patch.object(A, "user32", SimpleNamespace(GetForegroundWindow=lambda: 4321)):
            self.type_("Елси ")
        self.assertEqual(self.field.text, "Если ")

    def test_field_resync_is_not_erasing(self):
        """Буфер перечитан из поля, исправленное стоит на месте: повтор дальше не отказ, а стёртое и набранное отказ."""
        for erase, want in ((False, "Если успею. Если "), (True, "Елси ")):
            with self.subTest(erase=erase):
                self.setUp()
                self.type_("Елси успею. ")
                self.me._reset_buf("ну вот. " + self.me.buf)
                if erase:
                    self._erase(len("Если успею. "))
                self.type_("Елси ")
                self.assertEqual(self.field.text, want)

    def test_field_resync_without_fixed_word_allows_refusal(self):
        """Из поля пришёл короткий кусок, исправленного слова в нём нет: где оно, неизвестно."""
        self.type_("Елси успею. ")
        self.me._reset_buf("ею. ")
        self.assertIsNone(self.me.typo_last[3])

    def test_enter_remembers_undo_from_unknown_field(self):
        self.me.unsure_state = {"typo_undo": {self.me._reject_key("typo напсиал"): 1}}
        self.type_("он напсиал")
        self.me._handle("enter_fix")
        self.assertEqual(self.field.text, "он напсиал")

    def test_refusal_in_unknown_field_teaches_nothing(self):
        """Не удалось узнать, пароль ли это: повторный набор исправление отменяет, но слово не учится."""
        self.me.caret.is_password = lambda h: None
        user = self.me.predictor.user
        user.trial["елси"] = ["2026-01-01"]
        self.type_("Елси ")
        self._erase(5)
        self.type_("Елси ")
        self.assertEqual(self.field.text, "Елси ")
        self.assertIn("елси", user.trial)
        self.assertEqual(dict(user.uni), {})

    def test_same_typo_in_other_place_or_later_is_fixed(self):
        self.type_("он напсиал и напсиал ")
        self.assertEqual(self.field.text, "он написал и написал ")
        self.me.typo_last = ("напсиал", ("и", "он"), self.me.typo_last[2] - A.RETYPE_S - 1, None)
        self.type_("и он напсиал ")
        self.assertTrue(self.field.text.endswith("и он написал "))

    def test_split_glued_word_and_undo(self):
        lex = _MemLex({"тихо": 6.0, "в": 7.0, "доме": 5.5})
        lm = _FakeLM({("тихо",): {"в": -1.0, "доме": -8.0}, ("тихо", "в"): {"доме": -1.0}})
        self.me._set_corrector(AC.Corrector([lex], lm=lm, params=AC.Params(split_ctx=True)))
        self.type_("тихо вдоме ")
        self.assertEqual(self.field.text, "тихо в доме ")
        self.assertEqual(self.me.buf, "тихо в доме ")
        self.assertEqual(self.me.predictor.user.uni.get("в доме", 0), 0)
        self.me._handle("layout_undo")
        self.assertEqual(self.field.text, "тихо в доме")
        self.me._handle("layout_undo")
        self.assertEqual(self.field.text, "тихо вдоме")
        self.assertEqual(self.me.predictor.user.uni.get("в доме", 0), 0)


    def test_enter_fixes_last_word_without_undo(self):
        self.type_("он напсиал")
        self.me._handle("enter_fix")
        self.assertEqual(self.field.text, "он написал")
        self.assertEqual(self.me.buf, "он написал")
        self.assertFalse(self.me.shared.undo_armed)
        self.assertEqual(len(self.rows("accepted")), 1)
        self.me._handle("enter")
        self.assertEqual(self.me.predictor.user.uni.get("напсиал", 0), 0)
        self.assertGreater(self.me.predictor.user.uni.get("написал", 0), 0)

    def test_enter_keeps_undone_known_and_weak(self):
        self.type_("он написал")
        self.me._handle("enter_fix")
        self.assertEqual(self.field.text, "он написал")
        self.type_(" напсиал ")
        self.me._handle("layout_undo")
        self.me._handle("layout_undo")
        self.type_(" и напсиал")
        before = self.field.text
        self.me._handle("enter_fix")           # отменённое слово перед Enter не трогаем
        self.assertEqual(self.field.text, before)
        self.assertTrue(before.endswith("и напсиал"))

    def test_enter_needs_bigger_gap(self):
        self.type_("он напсиал")
        with mock.patch.object(self.me.corrector.p, "enter_gap", 1000.0):
            self.me._handle("enter_fix")
        self.assertEqual(self.field.text, "он напсиал")

    def test_enter_terminal_latin_untouched(self):
        fix = AC.Fix(word="commit", typed="comimt", score=9.0, gap=9.0, cost=1.0, edits=1)
        self.me.cfg.layout_auto_off = []
        self.type_("git comimt")
        with mock.patch.object(self.me.corrector, "correct", lambda *a: fix):
            self.me.exe = "windowsterminal.exe"
            self.me._handle("enter_fix")
            self.assertEqual(self.field.text, "git comimt")
            self.me.exe = "telegram.exe"
            self.me._handle("enter_fix")
        self.assertEqual(self.field.text, "git commit")

    def test_enter_terminal_cyrillic_fixed(self):
        self.me.cfg.layout_auto_off = []           # иначе автозамен в терминале нет совсем
        self.type_("он напсиал")
        self.me.exe = "windowsterminal.exe"
        self.me._handle("enter_fix")
        self.assertEqual(self.field.text, "он написал")

    def enter_kept(self, text="он напсиал"):
        """Enter без исправления: текст поля и буфер прежние, в статистике замен нет."""
        self.me._handle("enter_fix")
        self.assertEqual(self.field.text, text)
        self.assertEqual(self.me.buf, text)
        self.assertEqual(self.rows("accepted"), [])

    def test_enter_refused_by_settings_and_window(self):
        self.type_("он напсиал")
        me = self.me
        for name, change in (("режим", mock.patch.object(me.cfg, "typo_mode", "off")),
                             ("исправитель грузится", mock.patch.object(me, "corrector", None)),
                             ("программа без автозамены", mock.patch.object(me.cfg, "layout_auto_off", [me.exe])),
                             ("пароль", mock.patch.object(me, "password", True))):
            with self.subTest(name), change:
                self.enter_kept()
        me._handle("enter_fix")                   # без отказов то же слово исправляется
        self.assertEqual(self.field.text, "он написал")

    def test_enter_refused_when_late_or_field_differs(self):
        self.type_("он напсиал")
        me = self.me
        with self.subTest("сторож уже отпустил Enter"), mock.patch.object(me.shared, "gate_expired", True):
            self.enter_kept()
        with self.subTest("в окне набрано дальше"), mock.patch.object(me.shared, "passed_seq", 5):
            self.enter_kept()
        for field in ("он напсиалa", "совсем другое"):
            with self.subTest(field), mock.patch.object(me.caret, "text_before_caret", lambda n, f=field: f):
                self.enter_kept()
        for field in ("Страница\nон напсиал", "Страница\nон напси"):   # поле совпадает или отстаёт
            with self.subTest(field), mock.patch.object(me.caret, "text_before_caret", lambda n, f=field: f):
                me._handle("enter_fix")
                self.assertEqual(self.field.text, "он написал")
            self.field.text = me.buf = "он напсиал"

    def test_enter_refused_for_name_and_not_a_word(self):
        for text in ("это Напсиал", "он написал", "путь/напсиал", "напсиал2", "он напсиал ", ""):
            with self.subTest(text):
                self.me._reset_buf()
                self.field.text = ""
                self.type_(text) if not text.endswith(" ") else None
                if text.endswith(" "):
                    self.field.text = self.me.buf = text
                self.enter_kept(text)

    def test_enter_second_time_leaves_sent_word(self):
        """Прошлое сообщение ушло с опечаткой, поле пустое, снова Enter: слово из прошлой строки не печатается."""
        self.type_("он напсиал")
        self.me._handle("enter")
        self.field.text = ""
        self.me._handle("enter_fix")
        self.assertEqual(self.field.text, "")
        self.type_(" ")                           # и пробел в начале новой строки его не исправляет
        self.assertEqual(self.field.text, " ")

    def test_enter_keeps_word_undone_at_comma_in_terminal(self):
        """В терминале отмены на диск не считаются: слово, возвращённое у запятой, помним и без знака."""
        self.me.cfg.learn, self.me.cfg.layout_auto_off = False, []
        self.type_("и ")
        self.me.exe = "windowsterminal.exe"
        self.type_("он напсиал,")
        self.assertEqual(self.field.text, "и он написал,")
        self.me._handle("layout_undo")
        self.me._handle("layout_undo")
        self.assertEqual(self.field.text, "и он напсиал")
        self.type_(" и напсиал")
        self.me._handle("enter_fix")
        self.assertEqual(self.field.text, "и он напсиал и напсиал")

    def test_enter_keeps_word_undone_before_restart(self):
        self.me.layout_state = {"typo_undo": {self.me._reject_key("typo напсиал"): 1}}
        self.type_("он напсиал")
        self.enter_kept()

    def test_enter_inside_word_untouched(self):
        """Курсор поставлен внутрь слова: перед ним только начало, исправлять его нельзя."""
        me = self.me
        self.type_("он напсиал")
        me.caret.text_after_caret = lambda n=1: "и"
        me._handle("reset", "nav")
        me.need_check, me.buf = False, "он напсиал"
        self.enter_kept()
        for after in ("", " и", "\n", "\xa0", ".", None):
            with self.subTest(after):
                self.field.text = me.buf = "он напсиал"
                me.caret.text_after_caret = lambda n=1, a=after: a
                me._handle("enter_fix")
                self.assertEqual(self.field.text, "он написал")

    def test_enter_wrong_layout_word_left_to_layout(self):
        """Автозамена раскладки выключена: слово в чужой раскладке не опечатка, хоть и похоже на другое слово."""
        fix = AC.Fix(word="cheryl", typed="ctreyl", score=9.0, gap=9.0, cost=1.0, edits=1)
        me = self.me
        self.type_("ctreyl")
        me.pair, me.layout_floor = None, 0
        with mock.patch.object(me.corrector, "correct", lambda *a: fix):
            for mode in ("suggest", "off"):
                me.cfg.layout_mode = mode
                me.layout = SimpleNamespace(detect_end=lambda text: SimpleNamespace(auto=True))
                self.enter_kept("ctreyl")
            me.layout = SimpleNamespace(detect_end=lambda text: None)
            me._handle("enter_fix")
        self.assertEqual(self.field.text, "cheryl")

    def test_enter_released_by_watchdog_during_decision(self):
        """Сторож гейта срабатывает между проверкой и стиранием: Enter уходит один раз и после замены."""
        me, sent = self.me, []

        def enter(vk, *a):
            sent.append(self.field.text)
            self.field.text = ""

        hook = W.Hook(A.queue.Queue(), me.shared)
        self.type_("он напсиал")
        dogs = []

        def hide():
            t = threading.Thread(target=hook._gate_timeout, args=(me.shared.gate_seq,), daemon=True)
            t.start()
            t.join(0.2)
            dogs.append(t)

        with mock.patch.object(W, "send_key_shifted", enter), mock.patch.object(hook, "_watch_gate", lambda seq: None), \
                mock.patch.object(me.overlay, "hide", hide):
            me.hook = hook
            self.assertTrue(hook._gate_enter(W.KBDLLHOOKSTRUCT(vkCode=W.VK_RETURN), False))
            me.shared.handling_seq = me.shared.gate_seq
            me._handle("enter_fix")
            hook.release_held()
            for t in dogs:
                t.join(5)
        self.assertEqual(sent, ["он написал"])
        self.assertEqual(self.field.text, "")
        self.assertFalse(me.shared.inserting or me.shared.gated or me.shared.typing)

    def phrase_app(self, exe="telegram.exe"):
        lex = _MemLex({"мы": 6.5, "купили": 5.0, "лом": 4.0, "дом": 5.5, "у": 6.8, "реки": 5.0})
        lm = _FakeLM({("мы", "купили"): {"лом": -7.0, "дом": -6.5}, ("мы", "купили", "лом"): {"у": -9.0, "реки": -20.0},
                      ("мы", "купили", "лом", "у"): {"реки": -16.0},
                      ("мы", "купили", "дом"): {"у": -1.0}, ("мы", "купили", "дом", "у"): {"реки": -2.0}})
        self.me._set_corrector(AC.Corrector([lex], lm=lm, params=AC.Params(split_ctx=False)))
        self.me.corrector.context_cands = None
        self.me.exe = exe
        self.me.cfg.typo_phrase = True

    def test_phrase_fixes_real_word_at_period_and_undo(self):
        """Настоящее слово заменяется на точке по словам справа; отмена возвращает всю фразу и ничему не учит."""
        self.phrase_app()
        self.type_("Мы купили лом у реки")
        self.assertEqual(self.field.text, "Мы купили лом у реки")
        with mock.patch.object(A.phrase, "forms", lambda w: ()):
            self.type_(".")
            self.assertEqual(self.field.text, "Мы купили дом у реки.")
            self.assertEqual(self.me.buf, self.field.text)
            self.me._handle("layout_undo")
            self.me._handle("layout_undo")
            self.assertEqual(self.field.text, "Мы купили лом у реки")
            self.assertEqual(len(self.rows("undone")), 1)
            self.assertEqual(self.me.cfg.typo_never, [])
            self.type_(".")
        self.assertEqual(self.field.text, "Мы купили лом у реки.")

    def test_phrase_off_and_late(self):
        self.phrase_app()
        with mock.patch.object(A.phrase, "forms", lambda w: ()):
            self.me.cfg.typo_phrase = False
            self.type_("Мы купили лом у реки.")
            self.assertEqual(self.field.text, "Мы купили лом у реки.")
            self.me.cfg.typo_phrase = True
            with mock.patch.object(A, "PHRASE_MS", 0):
                self.type_(" Мы купили лом у реки.")
        self.assertTrue(self.field.text.endswith(" Мы купили лом у реки."))

    def test_missed_space_after_comma(self):
        self.type_("он написал,письмо ")
        self.assertEqual(self.field.text, "он написал, письмо ")
        self.assertEqual(self.me.buf, self.field.text)
        self.me._handle("layout_undo")
        self.me._handle("layout_undo")
        self.assertEqual(self.field.text, "он написал,письмо")
        self.assertEqual(self.me.cfg.typo_never, [])
        self.type_(" ")
        self.assertEqual(self.field.text, "он написал,письмо ")

    def test_missed_space_and_typo(self):
        self.type_("он пришел,напсиал ")
        self.assertEqual(self.field.text, "он пришел, написал ")


class RespaceTest(unittest.TestCase):
    """Пробел, который буфер потерял, а поле показывает."""

    def test_returns_lost_space(self):
        self.assertEqual(A.respace("рыжий котспит ", "❯ рыжий кот спит"), "рыжий кот спит ")
        self.assertEqual(A.respace("рыжийкотспит", "рыжий кот спит"), "рыжий кот спит")

    def test_field_lags_or_runs_ahead(self):
        self.assertEqual(A.respace("рыжий котспит", "рыжий кот сп"), "рыжий кот спит")
        self.assertEqual(A.respace("рыжий котсп", "рыжий кот спит"), "рыжий кот сп")

    def test_untouched(self):
        for buf, field in [("рыжий кот ", "рыжий кот"),           # пробел в конце терминал не отдаёт
                           ("длинноеслово", "длинное\n  слово"),   # перенос строки, а не пробел
                           ("котик", "другой текст"),
                           ("да", "д а"),                          # совпало слишком мало букв
                           ("", "кот"), ("кот", "")]:
            self.assertEqual(A.respace(buf, field), buf)


class OtherLayoutTest(unittest.TestCase):
    def test_frequent_word_in_other_layout_left_alone(self):
        """Набрано не в той раскладке: буквы исправлять нельзя, даже если рядом есть похожее слово."""
        c = AC.Corrector([_MemLex({"црфт": 0.0, "црф": 5.0, "молоко": 5.0, "what": 6.5})], params=AC.Params(index_zipf=3.0))
        self.assertEqual(c.correct("црфе", []).word, "црф")
        c.other = lambda w: {"црфе": "what"}.get(w, "")
        self.assertTrue(c.other_layout("црфе"))
        self.assertIsNone(c.correct("црфе", []))
        self.assertFalse(c.other_layout("млоко"))
        self.assertEqual(c.correct("млоко", []).word, "молоко")


class GluedWordTest(unittest.TestCase):
    def test_glued(self):
        self.assertEqual(AC.glued_word("вот дом,кошка"), ("кошка", ["вот", "дом"], False))
        self.assertEqual(AC.glued_word("вот дом.Кошка"), ("Кошка", [], True))
        self.assertEqual(AC.glued_word("да,я")[0], "я")

    def test_not_glued(self):
        for s in ("т.е", "и т.д", "пример.рф", "site.com", "1,5", "а,б", "дом, кошка", "print,file", "путь/дом,кошка"):
            self.assertIsNone(AC.glued_word(s), s)


class _FakeCorrector:
    def __init__(self, fixes):
        self.fixes = fixes
        self.calls = []

    def correct(self, word, ctx, start=None):
        self.calls.append((word, list(ctx), start))
        repl = self.fixes.get(word)
        return SimpleNamespace(word=repl) if repl is not None else None


class VibeBenchTest(unittest.TestCase):
    """Шум слепого набора vibe и стенд прогона целого текста."""

    def test_vibe_deterministic(self):
        sent = (
            "Утренний поезд медленно подъезжал к тихой станции среди густого соснового леса, "
            "пассажиры собирали небольшие чемоданы у широкого окна, пока проводник спокойно "
            "проверял расписание маршрута и готовил горячий чай для дальней дороги."
        )
        a = noise.vibe(sent, "medium", seed=42)
        b = noise.vibe(sent, "medium", seed=42)
        c = noise.vibe(sent, "medium", seed=43)
        self.assertEqual(a, b)
        self.assertNotEqual(a, c)

    def test_vibe_heavy_corrupts_more_than_light(self):
        words = [
            "дерево", "камень", "облако", "дорога", "письмо", "тетрадь", "фонарь",
            "комната", "окно", "лестница", "берег", "ветер", "огород", "мост",
            "посуда", "книга", "тарелка", "трамвай", "вокзал", "квартал",
        ]
        sents = [" ".join(words[(i * 3 + j) % len(words)] for j in range(10)) for i in range(200)]

        def changed_share(level: str) -> float:
            total = 0
            equal = 0
            for i, s in enumerate(sents):
                ct = EA.TOK_RE.findall(s)
                bt = EA.TOK_RE.findall(noise.vibe(s, level, seed=100 + i))
                total += len(ct)
                sm = difflib.SequenceMatcher(a=ct, b=bt, autojunk=False)
                equal += sum(a1 - a0 for op, a0, a1, _, _ in sm.get_opcodes() if op == "equal")
            return 1.0 - equal / total

        light = changed_share("light")
        medium = changed_share("medium")
        heavy = changed_share("heavy")
        self.assertGreater(heavy, medium)
        self.assertGreater(medium, light)

    def test_vibe_keeps_punctuation_and_digits(self):
        text = "Цена 25, итого: 100 (проверка)."
        keep = lambda s: "".join(ch for ch in s if not ch.isalpha() and not ch.isspace())
        expected = keep(text)
        for level in ("light", "medium", "heavy"):
            for seed in range(1, 20):
                self.assertEqual(keep(noise.vibe(text, level, seed=seed)), expected)

    def test_simulate_replaces_and_passes_corrected_ctx(self):
        fake = _FakeCorrector({"Напсиал": "Написал"})
        out_text, pairs, times = EA.simulate("Напсиал, 25 слов.", fake)
        self.assertEqual(out_text, "Написал, 25 слов.")
        self.assertEqual(pairs, [("Напсиал", "Написал"), ("слов", "слов")])
        self.assertEqual(len(times), 2)
        self.assertEqual(fake.calls[0], ("Напсиал", [], True))
        self.assertEqual(fake.calls[1], ("слов", ["написал"], False))

    def test_run_text_counts(self):
        fake = _FakeCorrector({"напсиал": "написал", "дом": "том", "ошбка": "ошиба"})
        pairs = [
            ("он написал письмо", "он напсиал писмо"),
            ("дом стоит рядом", "дом ошбка рядом"),
        ]
        r = EA.run_text(pairs, fake)
        self.assertEqual(r["acc_before"], 50.0)
        self.assertEqual(r["acc_after"], 50.0)
        self.assertEqual(r["delta"], 0.0)
        self.assertEqual(r["clean_words"], 3)
        self.assertEqual(r["false"], 1)
        self.assertEqual(r["false_per_1000"], 333.33)
        self.assertEqual(r["typo"], {"n": 3, "fixed%": 33.3, "wrong%": 33.3, "missed%": 33.3})
        self.assertEqual(r["by_len"]["<=6"], {"n": 2, "fixed%": 0.0, "wrong%": 50.0, "missed%": 50.0})
        self.assertEqual(r["by_len"]["7-9"], {"n": 1, "fixed%": 100.0, "wrong%": 0.0, "missed%": 0.0})
        self.assertEqual(r["by_len"]["10+"], {"n": 0, "fixed%": 0.0, "wrong%": 0.0, "missed%": 0.0})
        self.assertEqual(r["space_n"], 0)
        self.assertEqual(r["space_fixed%"], 0.0)


class GeoCostTest(unittest.TestCase):
    """Цена промаха по расстоянию между клавишами и строгий порог для слов с большой буквы."""

    def test_key_dist(self):
        self.assertEqual(AC._key_dist("ф", "ф"), 0.0)
        self.assertEqual(AC._key_dist("a", "a"), 0.0)
        self.assertAlmostEqual(AC._key_dist("ф", "ы"), 1.0)
        self.assertAlmostEqual(AC._key_dist("q", "w"), 1.0)
        self.assertIsNone(AC._key_dist("а", "a"))
        self.assertIsNone(AC._key_dist("ё", "е"))

    def test_ops_geo_and_default(self):
        p_def = AC.Params()
        self.assertFalse(p_def.geo)
        self.assertEqual(AC._ops("еот", "кот", p_def), (3.7, 1))
        self.assertEqual(AC._ops("эот", "кот", p_def), (5.9, 1))
        self.assertEqual(AC._ops("вот", "фот", p_def), (5.9, 1))

        p_geo = AC.Params(geo=True)
        near_cost, near_k = AC._ops("ыот", "фот", p_geo)
        mid_cost, mid_k = AC._ops("вот", "фот", p_geo)
        far_cost, far_k = AC._ops("жот", "фот", p_geo)
        self.assertEqual((near_k, mid_k, far_k), (1, 1, 1))
        self.assertLess(near_cost, mid_cost)
        self.assertLess(mid_cost, far_cost)
        self.assertLessEqual(far_cost, p_geo.sub)
        self.assertAlmostEqual(near_cost, 3.7)
        self.assertAlmostEqual(mid_cost, 4.7)
        self.assertAlmostEqual(far_cost, p_geo.sub)

        extra_near, _ = AC._ops("фва", "фа", p_geo)
        extra_mid, _ = AC._ops("квж", "кж", p_geo)
        extra_far, _ = AC._ops("фжф", "фф", p_geo)
        self.assertLess(extra_near, extra_mid)
        self.assertLess(extra_mid, extra_far)
        self.assertLessEqual(extra_far, p_geo.extra)

    def test_name_strict(self):
        self.assertFalse(AC.Params().name_strict)
        known = lambda w: 7.0 if w == "пример" else 0.0
        c_plain = AC.Corrector([], known=known, params=AC.Params(name_strict=False))
        c_strict = AC.Corrector([], known=known, params=AC.Params(name_strict=True))

        # Далёкая замена (цена 5.9 > name_max_cost=4.0): без флага правится, с флагом в середине предложения — нет
        self.assertEqual(c_plain.correct("Примеж", ["это"], start=False).word, "Пример")
        fx = c_strict.correct("Примеж", ["это"], start=False)
        self.assertIsNotNone(fx)
        self.assertEqual(fx.word, "")
        self.assertEqual(c_strict.correct("Примеж", [], start=True).word, "Пример")

        # Дешёвая и уверенная правка (перестановка, цена 2.0 <= 4.0) правится и при name_strict=True
        self.assertEqual(c_strict.correct("Примре", ["это"], start=False).word, "Пример")


class _MemLex:
    """Простой словарь в памяти для тестов DeleteIndex и Corrector без файлов на диске."""

    def __init__(self, scores: dict[str, float]):
        self._scores = dict(scores)
        self.sorted = sorted(scores)
        self.z = [round(scores[w] * 100) for w in self.sorted]

    def zipf(self, w: str) -> float:
        return self._scores.get(w, 0.0)


class LongEditsTest(unittest.TestCase):
    """Длинные слова с 3-4 правками по соседним клавишам под флагом long_edits."""

    @staticmethod
    def _corrupt_near(word: str, positions: tuple[int, ...]) -> str:
        chars = list(word)
        for i in positions:
            nb = typo.neighbors(chars[i])
            assert nb, f"нет соседей для {chars[i]!r}"
            chars[i] = nb[0]
        return "".join(chars)

    def test_long_word_three_near_edits(self):
        self.assertFalse(AC.Params().long_edits)
        word = "инструмент"
        typed = self._corrupt_near(word, (0, 4, 8))
        lex = _MemLex({word: 6.0})

        c_off = AC.Corrector([lex], params=AC.Params(long_edits=False))
        self.assertNotIn(word, [w for _s, w, *_ in c_off.rank(typed, [])])

        c_on = AC.Corrector([lex], params=AC.Params(long_edits=True))
        ranked = c_on.rank(typed, [])
        self.assertTrue(ranked)
        self.assertEqual(ranked[0][1], word)
        self.assertEqual(ranked[0][3], 3)

    def test_short_word_three_edits_not_corrected(self):
        word = "дорога"
        typed = self._corrupt_near(word, (0, 2, 4))
        lex = _MemLex({word: 6.0})
        c_on = AC.Corrector([lex], params=AC.Params(long_edits=True))
        self.assertLess(len(typed), c_on.p.three_len)
        self.assertEqual(c_on.rank(typed, []), [])
        self.assertIsNone(c_on.correct(typed, []))

    def test_near_subs(self):
        word = "пример"
        subs = AC._near_subs(word)
        self.assertTrue(subs)
        for v in subs:
            self.assertEqual(len(v), len(word))
            diffs = [(a, b) for a, b in zip(word, v) if a != b]
            self.assertEqual(len(diffs), 1)
            orig, repl = diffs[0]
            self.assertIn(repl, typo.neighbors(orig))


class CtxCandsTest(unittest.TestCase):
    """Кандидаты от предсказателя по контексту под флагом ctx_cands."""

    def test_three_near_subs_short_word_from_context(self):
        self.assertTrue(AC.Params().ctx_cands)  # включено по замеру на стенде (T-184)
        word = "камень"
        typed = LongEditsTest._corrupt_near(word, (0, 2, 4))
        lex = _MemLex({word: 6.0})
        fake_ctx = lambda ctx: [word] if ctx and ctx[-1] == "тяжелый" else []

        # 3 замены по соседним клавишам дают цену 3 * 3.7 = 11.1; для длины 6 поднимаем budget_a
        c_off = AC.Corrector(
            [lex],
            params=AC.Params(ctx_cands=False, long_edits=True, budget_a=4.0),
            context_cands=fake_ctx,
        )
        self.assertLess(len(typed), c_off.p.three_len)
        self.assertNotIn(word, [w for _s, w, *_ in c_off.rank(typed, ["тяжелый"])])

        c_on = AC.Corrector(
            [lex],
            params=AC.Params(ctx_cands=True, long_edits=True, budget_a=4.0),
            context_cands=fake_ctx,
        )
        ranked = c_on.rank(typed, ["тяжелый"])
        self.assertTrue(ranked)
        self.assertEqual(ranked[0][1], word)
        self.assertEqual(ranked[0][3], 3)

    def test_context_exception_does_not_break_correct(self):
        lex = _MemLex({"пример": 6.0})

        def broken(ctx):
            raise RuntimeError("context predictor failed")

        c_off = AC.Corrector([lex], params=AC.Params(ctx_cands=False))
        c_on = AC.Corrector([lex], params=AC.Params(ctx_cands=True), context_cands=broken)

        fx_off = c_off.correct("примре", ["хороший"])
        fx_on = c_on.correct("примре", ["хороший"])
        self.assertIsNotNone(fx_off)
        self.assertEqual(fx_off.word, "пример")
        self.assertIsNotNone(fx_on)
        self.assertEqual(fx_on.word, fx_off.word)
        self.assertAlmostEqual(fx_on.score, fx_off.score)

    def test_empty_ctx_skips_context_cands(self):
        lex = _MemLex({"пример": 6.0})
        calls = []

        def recorder(ctx):
            calls.append(list(ctx))
            return ["пример"]

        c = AC.Corrector([lex], params=AC.Params(ctx_cands=True), context_cands=recorder)
        self.assertTrue(c.rank("примре", []))
        self.assertEqual(calls, [])
        c.rank("примре", ["хороший"])
        self.assertEqual(calls, [["хороший"]])

    def test_ctx_bonus_raises_likely_normal_candidate(self):
        lex = _MemLex({"палка": 5.0, "галка": 5.0})
        fake_ctx = lambda ctx: ["галка"] if ctx and ctx[-1] == "черная" else []

        c_off = AC.Corrector([lex], params=AC.Params(ctx_cands=False), context_cands=fake_ctx)
        ranked_off = c_off.rank("залка", ["черная"])
        self.assertEqual([w for _s, w, *_ in ranked_off], ["палка", "галка"])
        self.assertAlmostEqual(ranked_off[0][0], ranked_off[1][0])

        c_on = AC.Corrector([lex], params=AC.Params(ctx_cands=True), context_cands=fake_ctx)
        ranked_on = c_on.rank("залка", ["черная"])
        self.assertEqual([w for _s, w, *_ in ranked_on], ["галка", "палка"])
        self.assertAlmostEqual(ranked_on[0][0] - ranked_on[1][0], c_on.p.ctx_bonus)


class _FakeLM:
    """Простая языковая модель в памяти для тестов: возвращает заданные logp по контексту."""

    def __init__(self, scores: dict[tuple[str, ...], dict[str, float]]):
        self._scores = scores

    def logp(self, ctx: list[str], words: list[str]) -> list[float]:
        table = self._scores.get(tuple(ctx), {})
        return [table.get(w, -20.0) for w in words]


class ShortCtxTest(unittest.TestCase):
    """Исправление коротких слов (1-2 буквы) по контексту под флагом short_ctx."""

    def setUp(self):
        self.lex = _MemLex({"не": 7.0, "на": 7.0})
        self.lm = _FakeLM({("он",): {"не": -1.0, "на": -10.0}})

    def test_short_ctx_off_skips_short_word(self):
        c = AC.Corrector([self.lex], lm=self.lm, params=AC.Params(short_ctx=False))
        self.assertFalse(c.correctable("нк"))
        self.assertIsNone(c.correct("нк", ["он"]))

    def test_short_ctx_on_fixes_near_key_with_context(self):
        c = AC.Corrector([self.lex], lm=self.lm, params=AC.Params(short_ctx=True))
        self.assertTrue(c.correctable("нк"))
        fx = c.correct("нк", ["он"])
        self.assertIsNotNone(fx)
        self.assertEqual(fx.word, "не")
        self.assertEqual(fx.edits, 1)

    def test_short_ctx_skips_sentence_start_and_empty_ctx(self):
        c = AC.Corrector([self.lex], lm=self.lm, params=AC.Params(short_ctx=True))
        self.assertIsNone(c.correct("нк", []))
        self.assertIsNone(c.correct("нк", ["он"], start=True))

    def test_short_ctx_ambiguous_when_two_candidates_close(self):
        lm_tie = _FakeLM({("он",): {"не": -1.0, "на": -1.0}})
        c = AC.Corrector([self.lex], lm=lm_tie, params=AC.Params(short_ctx=True))
        fx = c.correct("нк", ["он"])
        self.assertIsNotNone(fx)
        self.assertEqual(fx.word, "")

    def test_short_ctx_keeps_known_short_word(self):
        c = AC.Corrector([self.lex], lm=self.lm, params=AC.Params(short_ctx=True))
        self.assertIsNone(c.correct("на", ["он"]))

    def test_short_ctx_skips_capitalized_mid_sentence(self):
        c = AC.Corrector([self.lex], lm=self.lm, params=AC.Params(short_ctx=True))
        self.assertIsNone(c.correct("Нк", ["он"], start=False))

    def test_short_ctx_fixes_low_zipf_known_short_word(self):
        lex = _MemLex({"не": 7.0, "на": 7.0, "нк": 2.0})
        c_on = AC.Corrector([lex], lm=self.lm, params=AC.Params(short_ctx=True))
        self.assertTrue(c_on.known("нк"))
        fx = c_on.correct("нк", ["он"])
        self.assertIsNotNone(fx)
        self.assertEqual(fx.word, "не")

        c_off = AC.Corrector([lex], lm=self.lm, params=AC.Params(short_ctx=False))
        self.assertIsNone(c_off.correct("нк", ["он"]))


class RealCtxTest(unittest.TestCase):
    """Исправление настоящего слова, маловероятного в контексте, под флагом real_ctx."""

    def setUp(self):
        self.lex = _MemLex({"дом": 3.5, "лом": 5.0, "жом": 4.0})
        self.lm = _FakeLM({("тяжелый",): {"дом": -15.0, "лом": -1.0, "жом": -15.0}})

    def test_real_ctx_off_skips_real_word(self):
        self.assertFalse(AC.Params().real_ctx)
        c = AC.Corrector([self.lex], lm=self.lm, params=AC.Params(real_ctx=False))
        self.assertTrue(c.known("дом"))
        self.assertIsNone(c.correct("дом", ["тяжелый"]))

    def test_real_ctx_on_fixes_unlikely_real_word(self):
        c = AC.Corrector([self.lex], lm=self.lm, params=AC.Params(real_ctx=True))
        fx = c.correct("дом", ["тяжелый"])
        self.assertIsNotNone(fx)
        self.assertEqual(fx.word, "лом")
        self.assertEqual(fx.edits, 1)

    def test_real_ctx_keeps_word_above_floor(self):
        lm_ok = _FakeLM({("тяжелый",): {"дом": -5.0, "лом": -1.0}})
        c = AC.Corrector([self.lex], lm=lm_ok, params=AC.Params(real_ctx=True))
        self.assertIsNone(c.correct("дом", ["тяжелый"]))

    def test_real_ctx_skips_sentence_start_empty_ctx_and_capitalized(self):
        c = AC.Corrector([self.lex], lm=self.lm, params=AC.Params(real_ctx=True))
        self.assertIsNone(c.correct("дом", []))
        self.assertIsNone(c.correct("дом", ["тяжелый"], start=True))
        self.assertIsNone(c.correct("Дом", ["тяжелый"], start=False))

    def test_real_ctx_keeps_frequent_typed_word(self):
        lex_freq = _MemLex({"дом": 6.0, "лом": 5.0})
        c = AC.Corrector([lex_freq], lm=self.lm, params=AC.Params(real_ctx=True))
        self.assertIsNone(c.correct("дом", ["тяжелый"]))

    def test_real_ctx_ambiguous_when_two_candidates_close(self):
        lm_tie = _FakeLM({("тяжелый",): {"дом": -15.0, "лом": -1.0, "жом": -1.0}})
        c = AC.Corrector([self.lex], lm=lm_tie, params=AC.Params(real_ctx=True))
        fx = c.correct("дом", ["тяжелый"])
        self.assertIsNotNone(fx)
        self.assertEqual(fx.word, "")

    def test_real_ctx_skips_user_extra_word(self):
        c = AC.Corrector(
            [self.lex],
            known=lambda w: 4.0 if w == "дом" else 0.0,
            lm=self.lm,
            params=AC.Params(real_ctx=True),
        )
        self.assertIsNone(c.correct("дом", ["тяжелый"]))


class SplitCtxTest(unittest.TestCase):
    """Разрезание склеенных слов (пропущен пробел) под флагом split_ctx."""

    def test_split_off_leaves_glued_word_untouched(self):
        lex = _MemLex({"это": 6.5, "был": 6.5})
        lm = _FakeLM({("там",): {"это": -1.0}, ("там", "это"): {"был": -1.0}})
        c = AC.Corrector([lex], lm=lm, params=AC.Params(split_ctx=False))
        self.assertIsNone(c.correct("этобыл", ["там"]))

    def test_split_on_splits_with_context_and_keeps_case_at_sentence_start(self):
        lex = _MemLex({"в": 7.0, "доме": 5.5, "это": 6.5, "был": 6.5})
        lm = _FakeLM({
            ("тихо",): {"в": -1.0, "доме": -8.0},
            ("тихо", "в"): {"доме": -1.0},
            (): {"в": -1.5},
            ("в",): {"доме": -1.0},
            ("там",): {"это": -1.0},
            ("там", "это"): {"был": -1.0},
        })
        c = AC.Corrector([lex], lm=lm, params=AC.Params(split_ctx=True))

        fx = c.correct("вдоме", ["тихо"])
        self.assertIsNotNone(fx)
        self.assertEqual(fx.word, "в доме")
        self.assertEqual(fx.edits, 1)
        self.assertEqual(fx.cost, c.p.split_cost)

        fx_start = c.correct("Вдоме", [], start=True)
        self.assertIsNotNone(fx_start)
        self.assertEqual(fx_start.word, "В доме")

        # С большой буквы в середине предложения — правило имени запрещает разрез
        self.assertIsNone(c.correct("Этобыл", ["там"], start=False))

    def test_split_skips_unknown_part_and_rare_one_letter_part(self):
        lex_unknown = _MemLex({"в": 7.0})
        lm = _FakeLM({("тихо",): {"в": -1.0, "ш": -1.0, "дом": -1.0}, ("тихо", "в"): {"замок": -1.0}})
        c_unknown = AC.Corrector([lex_unknown], lm=lm, params=AC.Params(split_ctx=True))
        self.assertIsNone(c_unknown.correct("взамок", ["тихо"]))

        lex_rare_left = _MemLex({"ш": 4.5, "доме": 5.5})
        lm_rare = _FakeLM({
            ("тихо",): {"ш": -1.0, "доме": -8.0, "дом": -1.0},
            ("тихо", "ш"): {"доме": -1.0},
            ("тихо", "дом"): {"ш": -1.0},
        })
        c_left = AC.Corrector([lex_rare_left], lm=lm_rare, params=AC.Params(split_ctx=True))
        self.assertIsNone(c_left._split_best("шдоме", ["тихо"]))

        lex_rare_right = _MemLex({"дом": 5.5, "ш": 4.5})
        c_right = AC.Corrector([lex_rare_right], lm=lm_rare, params=AC.Params(split_ctx=True))
        self.assertIsNone(c_right._split_best("домш", ["тихо"]))

    def test_regular_one_edit_wins_over_split(self):
        lex = _MemLex({"дома": 6.0, "дом": 6.0, "на": 7.0})
        lm = _FakeLM({
            ("старый",): {"дома": -1.0, "дом": -4.0},
            ("старый", "дом"): {"на": -4.0},
        })
        c = AC.Corrector([lex], lm=lm, params=AC.Params(split_ctx=True))
        fx = c.correct("домна", ["старый"])
        self.assertIsNotNone(fx)
        self.assertEqual(fx.word, "дома")


if __name__ == "__main__":
    unittest.main()
