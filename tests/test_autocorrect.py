"""Автоисправление опечаток: исправитель по типам опечаток, что он не трогает, автозамена на разделителе в App
с отменой Backspace и испытательный срок новых слов в UserModel. Слова выдуманные или общеупотребительные."""
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from halfword import app as A
from halfword import autocorrect as AC
from halfword import config as C
from halfword import typo
from halfword import winhook as W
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

    def test_off_mode_and_known_word(self):
        self.type_("он написал ")
        self.assertEqual(self.field.text, "он написал ")
        self.me.cfg.typo_mode = "off"
        self.type_("напсиал ")
        self.assertTrue(self.field.text.endswith("напсиал "))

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


if __name__ == "__main__":
    unittest.main()
