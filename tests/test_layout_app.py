"""Исправление раскладки в App: auto и отмена Backspace, плашка после пробела, ручная клавиша, переключение,
журнал и статистика. Окно, SendInput и хук — моки; поле ввода — строка, которую меняют подмены send_key/send_text."""
import json
import queue
import tempfile
import time
import unittest
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from halfword import app as A
from halfword import config as C
from halfword import usage as U
from halfword import winhook as W
from halfword.caret import SelectionTooLong
from halfword.layout import KeyMap, LayoutDetector
from halfword.model import BaseModel, Predictor, UserModel
from halfword.winhook import LayoutPair
from tests.test_app_usage import make_app, test_cfg

RU, EN, KA = 0x4190419, 0x4090409, 0x4370437  # русская, английская, грузинская
CORPUS = ["привет как дела у тебя"] * 10 + ["привет мир"] * 3 + ["сегодня хорошая погода"] * 6 + \
         ["for example this works"] * 6 + ["документ готов к отправке"] * 4


class Field:
    """Текст поля перед курсором: Backspace от приложения стирает, send_text дописывает."""

    def __init__(self):
        self.text = ""
        self.ops = []

    def key(self, vk, scan=0, extended=False, extra=0):
        self.ops.append(("key", vk, extra))
        if vk == W.VK_BACK:
            self.text = self.text[:-1]

    def send(self, text, gap_s=0.0, extra=0):
        self.ops.append(("text", text))
        self.text += text


class LayoutAppTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.det = LayoutDetector()   # словари грузятся ~1.4 с — один раз на класс

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.field = Field()
        self.hkl = EN                # раскладка окна с фокусом
        self.switch_ok = {False: True, True: True}  # сработает ли просьба: {в окно с фокусом, в окно верхнего уровня}
        self.switched = []
        self.later = []
        self.exe_name = "notepad.exe"
        self.hwnd = 1234             # окно с фокусом
        self.saved = []
        det = self.det
        det.never, det.known = set(), (lambda w: 0)
        det._cache.clear()

        def switch(hkl, fg=None, top=False):
            self.switched.append((hkl, top))
            if self.switch_ok[top]:
                self.hkl = hkl
            return True

        patches = [
            mock.patch.object(A, "user32", SimpleNamespace(GetForegroundWindow=lambda: self.hwnd)),
            mock.patch.object(A, "process_name", lambda h: self.exe_name),
            mock.patch.object(A, "send_key", self.field.key),
            mock.patch.object(A, "send_text", self.field.send),
            mock.patch.object(A, "focus_hkl", lambda fg=None: self.hkl),
            mock.patch.object(A, "switch_layout", switch),
            mock.patch.object(C, "LAYOUT_STATE_FILE", Path(self.tmp.name) / "layout_state.json"),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.tmp.cleanup)
        self.me = self.make("auto")

    def make(self, mode="auto", detector=True):
        me = make_app(Path(self.tmp.name))
        me.cfg = test_cfg(min_insert_chars=2, layout_mode=mode, layout_auto_off=["code.exe", "windowsterminal.exe"])
        me.cfg.save = lambda: self.saved.append(1)
        me.predictor = Predictor(BaseModel.train(CORPUS), UserModel())
        me.predictor.layout_fix = mode != "off"
        me.root = SimpleNamespace(after=lambda ms, fn, *a: self.later.append((ms, fn, a)))
        me.overlay = SimpleNamespace(show=lambda *a, **k: None, hide=lambda: None)
        me.pair = LayoutPair(ru=RU, en=EN, keymap=KeyMap(), keymap_from="windows")
        me.layout_state = {}
        if detector:
            self.det.known = me.predictor.word_count
            me.layout = me.predictor.layout = self.det
            me.miss = U.MissWatch(self.det.convert_text, lambda t: self.det.detect(t) is None)
        me._handle("reset", "init")  # закрепляет окно и его программу
        return me

    # --- помощники ---
    def type_(self, text):
        hkl = self.hkl
        for ch in text:
            if ch.isspace():
                hkl = None
            elif hkl is None:
                hkl = self.hkl
            elif hkl != self.hkl:    # раскладку переключили посреди слова: те же клавиши дают буквы новой
                ch = self.det.keys.convert(ch, self.hkl == RU)
            self.field.text += ch
            self.me._handle("char", ch)

    def backspace(self, n=1):
        for _ in range(n):
            self.field.text = self.field.text[:-1]
            self.me._handle("bs")

    def undo(self):
        """Отмена автозамены: первый Backspace стирает пробел, второй — уже по слову."""
        self.me._handle("layout_undo")
        self.me._handle("layout_undo")

    def run_later(self):
        calls, self.later = self.later, []
        for _ms, fn, a in calls:
            fn(*a)

    def show(self):
        self.me.anchor = (100, 100, 20, self.me._end())
        self.me._show_now()
        return self.me.suggestion

    def rows(self, out=None):
        return [r for r in self.me.usage.rows if r.get("src") == "layout" and (out is None or r["out"] == out)]

    # --- auto ---
    def test_auto_fixes_on_space_and_switches(self):
        self.type_("ghbdtn ")
        self.assertEqual(self.field.text, "привет ")
        backspaces = [o for o in self.field.ops if o[0] == "key" and o[1] == W.VK_BACK]
        self.assertEqual(len(backspaces), 7)
        self.assertEqual([o for o in self.field.ops if o[0] == "text"], [("text", "привет ")])
        self.assertEqual(self.me.buf, "привет ")
        self.assertEqual(self.switched, [(RU, False)])
        self.assertTrue(self.me.shared.undo_armed)
        r = self.rows("accepted")[0]
        self.assertEqual((r["dir"], r["len"], r["chain"], r["mode"], r["how"]), ("en2ru", "5+", 1, "auto", "auto"))
        self.assertNotIn("ghbdtn", json.dumps(r))
        day = self.me.stats.days[date.today().isoformat()]
        self.assertEqual((day["layout_fixes"], day["layout_saved"]), (1, 14))
        self.assertIn("исправлено раскладок: 1", self.me.stats.report())

    def test_auto_ru_to_en(self):
        self.hkl = RU
        self.type_("ащк ")
        self.assertEqual(self.field.text, "for ")
        self.assertEqual(self.switched, [(EN, False)])

    def test_backspace_right_after_restores_text_and_layout(self):
        self.type_("ghbdtn ")
        self.me._handle("layout_undo")      # первый Backspace стирает только пробел: исправление и раскладка остаются
        self.assertEqual(self.field.text, "привет")
        self.assertEqual(self.me.buf, "привет")
        self.assertEqual(self.switched, [(RU, False)])
        self.assertTrue(self.me.shared.undo_armed)
        self.assertEqual(len(self.rows("undone")), 0)
        self.me._handle("layout_undo")      # второй — уже по слову: вернуть написанное и раскладку
        self.assertEqual(self.field.text, "ghbdtn")
        self.assertEqual(self.me.buf, "ghbdtn")
        self.assertEqual(self.switched, [(RU, False), (EN, False)])  # прежняя раскладка
        self.assertFalse(self.me.shared.undo_armed)
        self.assertEqual(self.me.layout_floor, self.me._end())
        self.assertEqual(len(self.rows("undone")), 1)
        day = self.me.stats.days[date.today().isoformat()]
        self.assertEqual((day["layout_fixes"], day["layout_saved"]), (0, 0))
        self.me._handle("layout_undo")      # окно отмены закрыто: это обычный Backspace
        self.assertEqual(self.field.text, "ghbdt")
        self.assertEqual(self.me.buf, "ghbdt")

    def test_backspace_then_comma_keeps_fix(self):
        """«ghbdtn » → «привет »: Backspace и запятая — «привет,», раскладка русская, отмены нет."""
        self.type_("ghbdtn ")
        self.me._handle("layout_undo")
        self.type_(",")
        self.assertEqual(self.field.text, "привет,")
        self.assertEqual(self.me.buf, "привет,")
        self.assertEqual(self.switched, [(RU, False)])
        self.assertFalse(self.me.shared.undo_armed)
        self.assertIsNone(self.me.undo)
        self.assertEqual(len(self.rows("undone")), 0)

    def test_short_word_fixed_back_keeps_window_layout(self):
        """«у меня main b stable »: «b» → «и» задним числом, окно остаётся английским."""
        self.me.cfg.layout_auto_off = []
        self.type_("у меня main ")
        self.switched.clear()
        self.hkl = EN
        self.det.p.island_now = "later"
        try:
            self.type_("b stable ")
        finally:
            self.det.p.island_now = "now"
        self.assertEqual(self.field.text, "у меня main и stable ")
        self.assertEqual(self.switched, [])
        self.assertEqual(self.hkl, EN)

    def test_other_event_closes_undo_window(self):
        self.type_("ghbdtn ")
        self.type_("a")
        self.assertFalse(self.me.shared.undo_armed)
        self.assertIsNone(self.me.undo)
        self.me._handle("layout_undo")      # хук успел проглотить Backspace — вернуть его окну
        self.assertEqual(self.field.text, "привет ")
        self.assertEqual(self.me.buf, "привет ")

    def test_second_undo_of_same_word_goes_to_never(self):
        self.type_("ghbdtn ")
        self.me._handle("layout_undo")
        self.me._handle("layout_undo")
        self.assertEqual(self.me.cfg.layout_never, [])
        self.type_(" ghbdtn ")               # то же слово ещё раз, уже после «нижней границы»
        self.assertEqual(self.field.text, "ghbdtn привет ")
        self.me._handle("layout_undo")
        self.me._handle("layout_undo")
        self.assertEqual(self.me.cfg.layout_never, ["ghbdtn"])
        self.assertIn("ghbdtn", self.det.never)
        self.assertTrue(self.saved)
        self.assertEqual(len(self.rows("never")), 1)
        state = json.loads((Path(self.tmp.name) / "layout_state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["undo"], {})
        self.type_(" ghbdtn ")               # исключение: больше не исправляется
        self.assertEqual(self.field.text, "ghbdtn ghbdtn ghbdtn ")

    def test_first_backspace_keeps_fix_in_any_case(self):
        """T-110: Backspace по разделителю после автозамены стирает только его, перевод и раскладка остаются.

        Не только «привет»: цепочка слов, перевод в латиницу, точка вместо пробела."""
        for typed, hkl, fixed in (("ghbdtn rfr ltkf ", EN, "привет как дела"), ("ащк ", RU, "for"),
                                  ("ghbdtn. ", EN, "привет."), ("сщву ", RU, "code")):
            with self.subTest(typed=typed):
                self.field.text, self.switched, self.hkl = "", [], hkl
                self.me = self.make("auto")
                self.type_(typed)
                self.me._handle("layout_undo")
                self.assertEqual(self.field.text, fixed)
                self.assertEqual(self.me.buf, fixed)
                self.assertEqual(len(self.switched), 1)        # переключили один раз — на язык перевода
                self.assertEqual(self.hkl, RU if hkl == EN else EN)
                self.assertEqual(len(self.rows("undone")), 0)
                self.assertTrue(self.me.shared.undo_armed)     # отмена по слову ещё доступна

    def test_terminal_undo_does_not_go_to_never(self):
        """T-105, случай 24.11: «сщву» (code) в терминале дважды отменено — в исключения не уходит.

        В терминале поле отстаёт и сверка неточна: Backspace после автозамены не подтверждает, что человек
        хотел «сщву». Исключение из такой отмены ломало code насовсем, и само, и в цепочке («сщву ьщву»)."""
        self.exe_name = "windowsterminal.exe"
        self.me = self.make("auto")
        self.me.cfg.layout_auto_off = []
        self.hkl = RU
        for _ in range(2):
            self.type_(" сщву ")
            self.assertTrue(self.field.text.endswith(" code "))
            self.undo()
            self.assertTrue(self.field.text.endswith(" сщву"))
            self.hkl = RU
        self.assertEqual(self.me.cfg.layout_never, [])
        self.assertNotIn("сщву", self.det.never)
        self.assertEqual(len(self.rows("never")), 0)
        self.assertEqual(len(self.rows("undone")), 2)    # отмены в журнале есть, только без исключения
        self.type_(" сщву ьщву ")
        self.assertTrue(self.field.text.endswith(" code mode "), self.field.text)

    def test_undo_without_field_check_does_not_go_to_never(self):
        """T-105: сверка поля в этом окне выключена (поле не сходится с набором) — отмены тоже не подтверждение."""
        self.me.sync_ok = False
        for _ in range(2):
            self.type_(" ghbdtn ")
            self.undo()
        self.assertEqual(self.me.cfg.layout_never, [])
        self.assertEqual(len(self.rows("never")), 0)

    def test_detector_skips_text_before_floor(self):
        self.type_("ghbdtn ")
        self.undo()
        self.type_(" rfr ")
        self.assertEqual(self.field.text, "ghbdtn как ")  # отменённое слово в цепочку не вернулось

    def test_auto_silent_in_listed_process(self):
        self.exe_name = "code.exe"
        self.me = self.make("auto")
        self.type_("ghbdtn ")
        self.assertEqual(self.field.text, "ghbdtn ")
        self.assertEqual(self.switched, [])
        self.assertIsNone(self.me.undo)
        s = self.show()                      # а подсказка работает
        self.assertEqual((s.level, s.insert), ("layout", "привет "))

    def test_auto_silent_in_suggest_mode_and_password(self):
        self.me = self.make("suggest")
        self.type_("ghbdtn ")
        self.assertEqual(self.field.text, "ghbdtn ")
        self.field.text, self.field.ops = "", []
        self.me = self.make("auto")          # поле пароля: автозамены нет даже на закрытом слове
        self.me.caret = SimpleNamespace(is_password=lambda h: True, text_before_caret=lambda n: "")
        self.me.need_check = True
        self.type_("ghbdtn ")
        self.assertEqual(self.field.text, "ghbdtn ")
        self.assertEqual(self.field.ops, [])

    def test_auto_checks_field_agrees_with_buffer(self):
        self.me.caret = SimpleNamespace(is_password=lambda h: False, text_before_caret=lambda n: "совсем другое")
        self.type_("ghbdtn ")
        self.assertEqual(self.field.text, "ghbdtn ")

    def test_terminal_lagging_field_keeps_whole_chain(self):
        """T-106: Claude Code в Windows Terminal: поле отстаёт на 2 нажатия и без пробела в конце — цепочка целиком."""
        prompt = "─" * 40 + "\n❯ "
        self.exe_name = "windowsterminal.exe"
        self.me = self.make("auto")
        self.me.cfg.layout_auto_off = []
        self.me._update_gate()

        def before(n):
            s = (prompt + self.field.text[:-2]).rstrip(" ")
            if not n or n > A.SYNC_CHARS:  # длинное чтение: экран без строки ввода, как в Windows Terminal
                return "─" * 60
            return s[-n:]
        self.me.caret = SimpleNamespace(is_password=lambda h: False, text_before_caret=before)
        self.me.need_check = True
        for ch in "lf vj;tim ":
            self.type_(self.det.keys.convert(ch, True) if self.hkl == RU else ch)
            self.me._sync_field()
        self.assertEqual(self.field.text, "да можешь ")

    def _field_caret(self):
        self.me.caret = SimpleNamespace(is_password=lambda h: False,
                                        text_before_caret=lambda n: self.field.text[-n:] if n else self.field.text)

    def test_tab_layout_checks_field_before_erase(self):
        """T-107: поле разошлось с буфером (терминал) — Tab не стирает по буферу, а пересчитывает исправление по полю."""
        self.me = self.make("suggest")
        self._field_caret()
        self.type_("ghbdtn")
        self.assertEqual(self.show().replace, 6)
        self.field.text = "ghbdtn ltkf"          # в поле больше, чем в буфере
        self.me._accept()
        self.assertEqual(self.field.text, "привет дела")      # вся цепочка, без пробела (D-066, T-137, T-154)

    def test_tab_layout_no_fix_in_field_erases_nothing(self):
        self.me = self.make("suggest")
        self._field_caret()
        self.type_("ghbdtn")
        self.assertIsNotNone(self.show())
        self.field.text = "ghbdtn 123"
        self.me._accept()
        self.assertEqual(self.field.text, "ghbdtn 123")

    def test_terminal_lag_up_to_6_keeps_buffer(self):
        """T-108: поле в терминале отстаёт на 0–6 символов вразнобой — буфер не теряет ни одной буквы."""
        import random
        prompt = "─" * 40 + "\n❯ "
        phrase = "gj halfword (ye djn jgznm"
        for seed in range(20):
            rnd = random.Random(seed)
            self.exe_name = "windowsterminal.exe"
            self.me = self.make("suggest")
            self.field.text = ""
            lag = [0]

            def before(n):
                s = (prompt + self.field.text[:len(self.field.text) - lag[0]]).rstrip(" ")
                return "─" * 60 if not n or n > A.SYNC_CHARS else s[-n:]
            self.me.caret = SimpleNamespace(is_password=lambda h: False, text_before_caret=before)
            for ch in phrase:
                self.type_(ch)
                lag[0] = min(rnd.randint(0, 6), len(self.field.text))
                self.me._sync_field()
            self.assertTrue(self.me.buf.endswith(phrase), (seed, self.me.buf[-30:]))
            self.assertTrue(self.me.sync_ok, seed)

    def test_resync_after_divergence_keeps_typed_letters(self):
        """T-142: буфер разошёлся с полем (в поле осталось то, чего буфер не знает), а поле в терминале отстаёт
        на 1-2 буквы. Каждая пересверка брала отстающее поле и теряла очередную букву: «cvjnhb» в буфере стало
        «cvj», плашка устарела, сверка выключилась. Теперь набранное клавишами дописывается к полю."""
        prompt = "─" * 40 + "\n❯ "
        for lag_n in (1, 2):
            self.exe_name = "windowsterminal.exe"
            self.me = self.make("suggest")
            self.me._handle("char", "x")
            self.me._reset_buf("─" * 60)     # буфер не знает, что в поле
            self.me.keyed = ""
            self.field.text = "с"            # кириллическая «с», которую буфер не видел
            lag = [0]

            def before(n):
                s = (prompt + self.field.text[:len(self.field.text) - lag[0]]).rstrip(" ")
                return "─" * 60 if not n or n > A.SYNC_CHARS else s[-n:]
            self.me.caret = SimpleNamespace(is_password=lambda h: False, text_before_caret=before)
            for ch in "cvjnhb":
                self.type_(ch)
                lag[0] = min(lag_n, len(self.field.text))
                self.me._sync_field()
            lag[0] = 0
            self.me._sync_field()
            self.assertTrue(self.me.buf.endswith("cvjnhb"), (lag_n, self.me.buf[-12:]))
            self.assertTrue(self.me.sync_ok, lag_n)

    def _terminal(self, mode="auto"):
        """Claude Code в терминале: перед вводом приглашение, после Enter поле пустое, а буфер помнит прошлое сообщение."""
        self.exe_name = "windowsterminal.exe"
        self.me = self.make(mode)
        self.me.cfg.layout_auto_off = []
        self.me._update_gate()
        self.lag = 0
        prompt = "─" * 40 + "\n❯ "

        def before(n):
            s = (prompt + self.field.text[:len(self.field.text) - self.lag]).rstrip(" ")
            return "─" * 60 if not n or n > A.SYNC_CHARS else s[-n:]
        self.me.caret = SimpleNamespace(is_password=lambda h: False, text_before_caret=before)

    def test_terminal_first_words_after_enter_are_fixed(self):
        """После Enter сверка сравнивала начало нового сообщения с хвостом прошлого, «чинила» буфер отстающим полем,
        теряла буквы и выключалась: ни одно слово в чужой раскладке не исправлялось."""
        import random
        for inword in (False, True):
            for seed in range(30):
                rnd = random.Random(seed)
                self.doCleanups()
                self.setUp()
                self._terminal()
                self.me.cfg.layout_inword = inword
                self.hkl = EN
                for ch in "/clear":
                    self.type_(ch)
                    self.me._sync_field()
                self.me._handle("enter")
                self.field.text = ""
                clock = [time.perf_counter()]    # 0,15 с на клавишу: иначе почти все сверки попадают в паузу после замены
                tick = mock.patch.object(A.time, "perf_counter", lambda: clock[0])
                tick.start()
                self.addCleanup(tick.stop)
                for ch in "dctv gjlfhrb yjds[ ,fyjr ":
                    clock[0] += 0.15
                    self.lag = min(rnd.randint(0, 4), len(self.field.text))
                    # клавиша та же, буква — в раскладке, на которую окно уже переключили
                    self.type_(self.det.keys.convert(ch, True) if self.hkl == RU else ch)
                    self.lag = min(rnd.randint(0, 4), len(self.field.text))
                    self.me._sync_field()
                self.assertEqual(self.field.text, "всем подарки новых банок ", (inword, seed))
                self.assertTrue(self.me.sync_ok, (inword, seed))

    def test_terminal_erased_letter_still_drawn_does_not_stop_fix(self):
        """Лишнюю букву стёрли, а терминал её ещё показывает: поле равно недавнему состоянию буфера, это отставание,
        а не расхождение. Сверка возвращала стёртую букву в буфер, и слово после пробела не исправлялось."""
        for at in ("sync", "decision"):      # старое поле застала сверка после буквы или само решение на пробеле
            with self.subTest(at=at):
                self.doCleanups()
                self.setUp()
                self._terminal()
                self.me.cfg.layout_inword = False
                self.type_("/clear")
                self.me._sync_field()            # первая сверка после смены окна берёт текст поля целиком
                self.me._handle("enter")
                self.field.text = ""
                self.type_("negkztt")
                stale = "─" * 40 + "\n❯ negkztt"
                live, drawn = self.me.caret.text_before_caret, [False]
                self.me.caret.text_before_caret = lambda n: live(n) if drawn[0] else (
                    "─" * 60 if not n or n > A.SYNC_CHARS else stale[-n:])
                self.backspace()
                self.type_("n")
                if at == "sync":
                    self.me._sync_field()
                    self.assertTrue(self.me.buf.endswith("\nnegkztn"), self.me.buf[-12:])
                    drawn[0] = True
                self.type_(" ")
                self.assertEqual(self.field.text, "тупляет ")
                self.assertEqual(self.me.sync_miss, 0)

    def test_real_divergence_after_backspace_is_still_resynced(self):
        self._terminal()
        self.me.cfg.layout_inword = False
        self.type_("n")
        self.me._sync_field()
        self.type_("egkztt")
        self.backspace()
        self.field.text = "совсем другое"
        self.me._handle("char", "е")
        self.field.text += "е"
        self.me._sync_field()
        self.assertEqual(self.me.sync_miss, 1)   # такого текста в буфере не было: это не отставание
        self.assertIn("другое", self.me.buf)

    def test_inword_fixes_word_missing_from_lexicon(self):
        self._field_caret()
        self.type_("ye negk")
        self.assertEqual(self.field.text, "ye negk")
        self.type_("z")
        self.assertEqual((self.field.text, self.switched), ("ну тупля", [(RU, False)]))
        self.type_("ет ")                        # окно уже в русской раскладке
        self.assertEqual(self.field.text, "ну тупляет ")

    def test_inword_fix_switches_on_fourth_letter_and_backspace_restores(self):
        self._field_caret()
        self.type_("yt cgtib"[:6])
        self.assertEqual((self.field.text, self.switched), ("yt cgt", []))
        self.type_("i")
        self.assertEqual(self.field.text, "не спеш")
        self.assertEqual(self.me.buf, "не спеш")
        self.assertEqual(self.switched, [(RU, False)])
        self.me._handle("layout_undo")
        self.assertEqual((self.field.text, self.hkl), ("yt cgti", EN))
        self.type_("b")                          # отменённое начало больше не трогаем
        self.assertEqual(self.field.text, "yt cgtib")

    def test_inword_fix_undone_after_whole_word(self):
        self._field_caret()
        self.type_("g")
        self.me._sync_field()                       # как в главном цикле: после первой буквы в новом окне читаем поле
        self.type_("hbd")
        self.assertEqual(self.field.text, "прив")   # исправлено именно посреди слова, а не на пробеле
        self.type_("ет ")                           # окно уже в русской раскладке
        self.assertEqual(self.field.text, "привет ")
        day = self.me.stats.days[date.today().isoformat()]
        day["layout_saved"] += 100                  # сэкономленное раньше отмена трогать не должна
        self.undo()
        self.assertEqual((self.field.text, self.me.buf, self.hkl), ("ghbdtn", "ghbdtn", EN))
        self.assertEqual((day["layout_fixes"], day["layout_saved"]), (0, 100))

    def test_inword_undone_start_is_not_fixed_again(self):
        """Отменили на «cgti»: то же слово, набранное снова, до пробела не трогаем ни на 4-й букве, ни дальше."""
        self._field_caret()
        self.type_("yt cgti")
        self.assertEqual(self.field.text, "не спеш")
        self.me._handle("layout_undo")
        self.type_(" cgtib")
        self.assertEqual(self.field.text, "yt cgti cgtib")
        self.type_(" ")
        self.assertEqual(self.field.text, "yt cgti спеши ")   # целое слово после пробела решаем заново
        self.hkl = EN
        self.type_("ytghfd")                        # короткое «yt» из отменённого другим словам не мешает
        self.assertTrue(self.field.text.endswith(" неправ"), self.field.text)

    def test_inword_off_by_setting_and_in_suggest_mode(self):
        for mode, inword, want in (("auto", True, "привет"), ("auto", False, "ghbdtn"), ("suggest", True, "ghbdtn")):
            with self.subTest(mode=mode, inword=inword):
                self.field.text, self.hkl = "", EN
                self.me = self.make(mode)
                self.me.cfg.layout_inword = inword
                self._field_caret()
                self.type_("g")
                self.me._sync_field()
                self.type_("hbdtn")
                self.assertEqual(self.field.text, want)

    def test_short_field_is_not_taken_for_stale(self):
        """Одна-две буквы в поле совпадут с концом старого текста случайно: отставанием это не считаем."""
        self.me.buf = "старый текст"
        self.me._remember()
        self.me.buf = "новое"
        self.assertTrue(self.me._field_stale("текст"))
        self.assertFalse(self.me._field_stale("ст"))

    def test_inword_key_pressed_during_decision_goes_in_new_layout(self):
        """Клавиша, нажатая, пока решаем посреди слова, придерживается и приходит уже русской буквой; ушедшая в окно
        раньше решения замену откладывает до следующей буквы."""
        vk = {c: 0x41 + i for i, c in enumerate("abcdefghijklmnopqrstuvwxyz")}
        conv = self.det.keys.convert
        chars = {EN: {v: c for c, v in vk.items()} | {0x20: " "},
                 RU: {v: conv(c, True) for c, v in vk.items()} | {0x20: " "}}
        for when in ("held", "ahead"):
            with self.subTest(when=when), mock.patch.object(type(self), "REPLAY_CH", chars):
                self.doCleanups()
                self.setUp()
                self._wire_hook(0, before="ну ")
                get = self.me.caret.text_before_caret
                fired = []

                def before(n):                   # чтение поля идёт внутри решения: в этот миг нажата следующая клавиша
                    if when == "held" and self.me.shared.gated and not fired:
                        fired.append(1)
                        self.deliver(vk["t"], 0)
                    return get(n)
                self.me.caret.text_before_caret = before
                for ch in "ghbd":
                    self.deliver(vk[ch], 0)
                    if not (when == "ahead" and ch == "d"):
                        self._pump()
                for ch in "n" if when == "held" else "tn":
                    self.deliver(vk[ch], 0)
                    if ch == "n":
                        self._pump()
                self.deliver(0x20, 0)
                self._pump()
                self.assertEqual(self.field.text, "ну привет ")
                self.assertEqual(self.me.buf, "ну привет ")
                self.assertFalse(self.me.shared.inserting or self.me.shared.gated)

    def test_tab_takes_short_word_to_the_left(self):
        """«lf ghbdtnc»: короткое слово слева само не исправляется, но рядом с уверенным соседом Tab берёт и его."""
        self.me = self.make("suggest")
        self._field_caret()
        self.type_("yt cgtib")
        self.assertIsNotNone(self.show())
        self.me._accept()
        self.assertEqual(self.field.text.split()[0], "не")
        self.assertTrue(self.field.text.startswith("не спеши"), self.field.text)

    def test_field_merge_keyed(self):
        # буфер испорчен, но набранное клавишами известно: дописываем к полю то, чего в нём ещё нет
        self.assertEqual(A.field_merge("──\n❯ сj", "──\n❯ сc", 12, "cvj"), "──\n❯ сcvj")
        self.assertEqual(A.field_merge("──\n❯ x", "──\n❯ сcvj", 12, "cvj"), "──\n❯ сcvj")   # поле уже всё содержит
        self.assertEqual(A.field_merge("ащк ", "for ", 12, "ащк "), "for ")                   # другая раскладка
        self.assertEqual(A.field_merge("zz", "текст поля", 12, "ab"), "текст поля")
        # терминал срезал пробел в конце строки: между словами он остаётся
        self.assertEqual(A.field_merge("❯ ghbj", "❯ привет", 12, "т dj"), "❯ привет dj")

    def test_field_merge(self):
        self.assertEqual(A.field_merge("──\n❯lf", "──\n❯ l"), "──\n❯ lf")    # поле отстало: дописали набранное
        self.assertEqual(A.field_merge("ащк ", "for "), "for ")                  # другая раскладка: поле целиком
        self.assertEqual(A.field_merge("❯ gj halfwor", "❯ gj ha", 12), "❯ gj halfwor")  # отстало на 5
        self.assertEqual(A.field_merge("совсем другое", "текст поля"), "текст поля")
        self.assertTrue(A.field_agrees("❯ lf ", "❯ lf"))                          # терминал срезал пробел

    def test_auto_on_enter_fixes_last_word_without_space(self):
        # T-158: хук придержал Enter (enter_fix), слово исправляется без пробела, потом Enter уходит сам
        self.type_("ghbdtn")
        self.me._handle("enter_fix")
        self.assertEqual(self.field.text, "привет")
        self.assertEqual(self.me.buf, "привет")
        self.assertEqual(self.switched, [(RU, False)])
        self.assertFalse(self.me.shared.undo_armed)   # после Enter отменять нечего: сообщение ушло
        self.assertEqual(self.rows("accepted")[0]["how"], "auto")
        self.me._handle("enter")
        self.assertEqual(self.me.buf, "привет\n")

    def test_enter_skips_word_undone_earlier(self):
        """Слово исправили и отменили Backspace посреди сообщения, в конце набрали его снова и нажали Enter:
        перед Enter исправление не отменить (сообщение уходит), значит, и не исправлять."""
        self.type_("ghbdtn ")
        self.undo()
        self.type_(" ghbdtn")
        self.me._handle("enter_fix")
        self.assertEqual(self.field.text, "ghbdtn ghbdtn")
        self.assertEqual(len(self.rows("accepted")), 1)   # только первая, отменённая

    def test_enter_fix_skips_start_of_word_before_moved_caret(self):
        """Курсор поставлен внутрь слова («ghb|dtn»): перевести перед Enter можно только слово целиком."""
        self.type_("ghb")
        self.me.caret.text_after_caret = lambda n=1: "dtn"
        self.me._handle("reset", "nav")
        self.me.need_check, self.me.buf, self.me.layout_floor = False, "ghb", 0
        self.me._handle("enter_fix")
        self.assertEqual(self.field.ops, [])
        self.me.caret.text_after_caret = lambda n=1: ""
        self.me._handle("enter_fix")
        self.assertEqual(self.field.text, "при")

    def test_enter_fix_leaves_right_word_and_suggest_mode(self):
        self.type_("привет")
        self.me._handle("enter_fix")
        self.assertEqual(self.field.ops, [])
        self.me = self.make("suggest")
        self.field.text, self.field.ops = "", []
        self.type_("ghbdtn")
        self.me._handle("enter_fix")
        self.assertEqual(self.field.ops, [])

    def test_third_layout_detector_silent(self):
        self.hkl = KA
        self.type_("ghbdtn ")
        self.assertEqual(self.field.text, "ghbdtn ")
        self.assertIsNone(self.show())

    # --- suggest ---
    def test_suggest_after_space_then_next_char_hides(self):
        self.me = self.make("suggest")
        self.type_("ghbdtn ")
        s = self.show()
        self.assertEqual((s.level, s.insert, s.replace), ("layout", "привет ", 7))
        self.assertTrue(s.fix.closed)
        self.assertFalse(s.whole_word)
        self.type_("j")
        self.assertIsNone(self.show())
        r = self.rows("ignored")
        self.assertEqual((len(r), r[0]["how"], r[0]["mode"]), (1, "delim", "suggest"))

    def test_tab_on_closed_fix(self):
        self.me = self.make("suggest")
        self.type_("ghbdtn ")
        self.show()
        self.me._handle("accept")
        self.assertEqual(self.field.text, "привет ")   # без второго пробела
        self.assertEqual(self.me.buf, "привет ")
        self.assertEqual(self.switched, [(RU, False)])
        self.assertFalse(self.me.shared.undo_armed)
        r = self.rows("accepted")[0]
        self.assertEqual((r["how"], r["mode"]), ("delim", "suggest"))

    def test_inword_suggestion_keeps_old_behaviour(self):
        self.me = self.make("suggest")
        self.type_("ghbdt")
        s = self.show()
        self.assertEqual((s.level, s.insert, s.replace, s.fix.closed), ("layout", "привет", 5, False))
        self.me._handle("accept")
        self.assertEqual(self.field.text, "привет ")

    def test_tab_on_stale_inword_fix_takes_whole_word(self):
        """T-130: плашка показала исправление «рфтв» → «hand», а Tab нажат уже после «ща»: не стирать 4 буквы из 6
        («рфhand»), а исправить слово, которое сейчас в поле."""
        self.me = self.make("suggest")
        self.type_("дальше просто сделай рфтв")
        s = self.show()
        self.assertEqual((s.level, s.replace), ("layout", 4))
        sid = self.me.shown_id
        self.type_("ща")                     # плашка не успела смениться
        self.me._accept(sid=sid)
        self.assertEqual(self.field.text, "дальше просто сделай handoff ")
        self.assertEqual(self.me.buf, "дальше просто сделай handoff ")

    def test_tab_in_terminal_with_lagging_field_erases_whole_word(self):
        """T-130: на плашке «handoff» (стереть 6), а терминал ещё не дорисовал «ща»: поле «…рфтв». Отставание поля —
        не расхождение: стираем по буферу, а не пересчитываем по полю («рфтв» → «hand», стереть 4 → «рфhand»)."""
        self.exe_name = "windowsterminal.exe"
        self.me = self.make("suggest")
        self.type_("дальше просто сделай рфтвща")
        s = self.show()
        self.assertEqual((s.insert, s.replace), ("handoff", 6))
        lag = [2]
        self.me.caret = SimpleNamespace(is_password=lambda h: False,
                                        text_before_caret=lambda n: (self.field.text[:len(self.field.text) - lag[0]])[-n:])
        self.me._accept(sid=self.me.shown_id)
        self.assertEqual(self.field.text, "дальше просто сделай handoff ")

    def test_tab_in_terminal_after_lost_letters_keeps_trailing_space(self):
        """T-140: терминал потерял в буфере «rn» (буфер «…ghjt », плашка «у нас новый прое »), а поле отдаёт без
        пробела в конце: «…ghjtrn». Пересчёт по полю без пробела стирал на символ меньше: «…gпроект»."""
        self.exe_name = "windowsterminal.exe"
        self.me = self.make("suggest")
        self.type_("e yfc yjdsq ghjt ")
        s = self.show()
        self.assertEqual((s.insert, s.replace), ("у нас новый прое ", 17))
        self.field.text = "e yfc yjdsq ghjtrn "
        self.me.caret = SimpleNamespace(is_password=lambda h: False,
                                        text_before_caret=lambda n: self.field.text.rstrip(" ")[-n:])
        self.me._accept(sid=self.me.shown_id)
        self.assertEqual(self.field.text, "у нас новый проект ")
        self.assertEqual(self.me.buf, "у нас новый проект ")

    def test_tab_on_stale_fix_without_new_fix_erases_nothing(self):
        self.me = self.make("suggest")
        self.type_("ghbdt")
        self.show()
        sid = self.me.shown_id
        self.type_(" 123")
        before = self.field.text
        self.me._accept(sid=sid)
        self.assertEqual(self.field.text, before)

    def test_inword_chars_do_not_split_journal_row(self):
        self.me = self.make("suggest")
        for ch in "ghbdtn":
            self.type_(ch)
            self.show()
        self.me._handle("accept")
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(self.rows()[0]["out"], "accepted")

    def test_escape_hides_and_detector_does_not_retake(self):
        self.me = self.make("suggest")
        self.type_("ghbdtn ")
        self.assertIsNotNone(self.show())
        self.me._handle("dismiss")
        self.assertIsNone(self.show())
        self.assertEqual(self.me.layout_floor, self.me._end())
        self.type_("gjxtve ")
        s = self.show()
        self.assertEqual(s.fix.original, "gjxtve ")   # «ghbdtn » в исправление не вернулось
        self.assertEqual(s.replace, 7)

    # --- пока детектор грузится ---
    def test_detector_not_loaded_yet(self):
        self.me = self.make("auto", detector=False)
        self.assertIsNone(self.me._layout_text())
        self.type_("ghbdtn ")               # ничего не падает и не исправляется
        self.assertEqual(self.field.text, "ghbdtn ")
        self.me._handle("layout_key", W.VK_PAUSE)   # клавишу возвращаем окну
        self.assertEqual(self.field.ops[-1], ("key", W.VK_PAUSE, W.MAGIC))
        self.type_("ghbdt")
        s = self.show()                     # прежнее правило посреди слова
        self.assertEqual((s.level, s.insert, s.fix), ("layout", "привет", None))
        self.me._handle("accept")
        self.assertEqual(self.field.text, "ghbdtn привет ")

    # --- ручная клавиша ---
    def test_hotkey_without_selection_converts_last_word_and_repeat_rolls_back(self):
        self.me = self.make("suggest")
        self.type_("ghbdtn ")
        self.me._handle("layout_key", W.VK_PAUSE)
        self.assertEqual(self.field.text, "привет ")
        self.assertEqual(self.switched, [(RU, False)])
        self.assertEqual(self.rows("accepted")[0]["how"], "hotkey")
        self.me._handle("layout_key", W.VK_PAUSE)
        self.assertEqual(self.field.text, "ghbdtn ")
        self.assertEqual(self.switched[-1], (EN, False))
        self.assertEqual(self.rows("undone")[0]["how"], "hotkey")
        self.me._handle("layout_key", W.VK_PAUSE)   # третье нажатие переводит снова (T-155)
        self.assertEqual(self.field.text, "привет ")
        self.me._handle("layout_key", W.VK_PAUSE)   # и четвёртое снова откатывает
        self.assertEqual(self.field.text, "ghbdtn ")

    def test_hotkey_repeat_after_other_key_or_timeout_is_not_rollback(self):
        self.me = self.make("suggest")
        self.type_("ghbdtn ")
        self.me._handle("layout_key", W.VK_PAUSE)
        self.assertIsNotNone(self.me.manual)
        self.type_("a")
        self.assertIsNone(self.me.manual)
        self.field.text = ""
        self.me = self.make("suggest")
        self.type_("ghbdtn ")
        self.me._handle("layout_key", W.VK_PAUSE)
        self.me.manual["t"] -= 5
        self.me._handle("layout_key", W.VK_PAUSE)     # через 5 с — новый перевод последнего слова, а не откат
        self.assertEqual((len(self.rows("accepted")), len(self.rows("undone"))), (2, 0))

    def test_hotkey_with_selection(self):
        self.me = self.make("suggest")
        self.me.caret = SimpleNamespace(is_password=lambda h: False, text_before_caret=lambda n: "",
                                        selected_text=lambda n=2000: "ghbdtn vbh")
        self.field.text = "ghbdtn vbh"
        self.me._handle("layout_key", W.VK_PAUSE)
        self.assertEqual(self.field.ops, [("text", "привет мир")])   # поверх выделения, без стирания
        self.assertEqual(self.switched, [(RU, False)])
        self.assertTrue(self.me.pending_reload)
        self.me._handle("layout_key", W.VK_PAUSE)
        self.assertEqual(self.field.ops[-1], ("text", "ghbdtn vbh"))
        self.assertEqual(sum(o[0] == "key" for o in self.field.ops), len("привет мир"))

    def test_hotkey_without_uia_converts_last_word(self):  # буфер обмена программа не использует вовсе
        self.me = self.make("suggest")
        self.me.caret = SimpleNamespace(is_password=lambda h: False, text_before_caret=lambda n: "",
                                        selected_text=lambda n=2000: None)
        self.type_("ghbdtn ")
        self.me._handle("layout_key", W.VK_PAUSE)
        self.assertEqual(self.field.text, "привет ")   # выделения нет — перевели последнее слово

    def test_hotkey_off_in_blacklisted_process_returns_key(self):
        self.me = self.make("suggest")
        self.me.cfg.blacklist = ["keepass.exe"]
        self.assertFalse(self.me.blocked)
        self.exe_name, self.hwnd = "keepass.exe", 5678  # фокус ушёл в программу из чёрного списка
        self.me._handle("layout_key", W.VK_PAUSE)
        self.assertTrue(self.me.blocked)
        self.assertEqual(self.field.ops, [("key", W.VK_PAUSE, W.MAGIC)])
        self.me._handle("layout_key", 0)    # двойной Shift: возвращать нечего
        self.assertEqual(len(self.field.ops), 1)

    # --- переключение ---
    def test_switch_verified_and_logged(self):
        self.type_("ghbdtn ")
        r = self.rows("accepted")[0]
        self.assertNotIn("switch_ok", r)
        self.run_later()
        self.assertTrue(r["switch_ok"])

    def test_switch_retried_in_top_level_window(self):
        self.switch_ok = {False: False, True: True}
        self.type_("ghbdtn ")
        self.run_later()
        self.run_later()
        self.assertEqual(self.switched, [(RU, False), (RU, True)])
        self.assertTrue(self.rows("accepted")[0]["switch_ok"])

    def test_switch_failure_logged(self):
        self.switch_ok = {False: False, True: False}
        self.type_("ghbdtn ")
        with self.assertLogs("halfword", "WARNING"):
            self.run_later()
            self.run_later()
        self.assertFalse(self.rows("accepted")[0]["switch_ok"])
        self.assertEqual(len(self.switched), 2)

    # --- журнал и отчёт ---
    def test_missed_layout_counted_without_text(self):
        self.me = self.make("suggest")
        self.det.never = {"ghbdtn"}          # детектор по этому слову молчит
        self.det._cache.clear()
        self.type_("ghbdtn ")
        self.backspace(7)
        self.type_("привет ")
        r = self.rows("missed")
        self.assertEqual(len(r), 1)
        self.assertEqual((r[0]["dir"], r[0]["len"]), ("en2ru", "5+"))
        self.assertNotIn("привет", json.dumps(r[0], ensure_ascii=False))

    def test_not_missed_when_typed_something_else_or_detector_spoke(self):
        self.me = self.make("suggest")
        self.det.never = {"ghbdtn"}
        self.det._cache.clear()
        self.type_("ghbdtn ")
        self.backspace(7)
        self.type_("здравствуй ")
        self.assertEqual(self.rows("missed"), [])
        self.det.never = set()
        self.det._cache.clear()
        self.type_("ghbdtn ")                 # детектор показал бы исправление: это не пропуск
        self.backspace(7)
        self.type_("привет ")
        self.assertEqual(self.rows("missed"), [])

    def test_report_has_layout_line(self):
        self.type_("ghbdtn ")
        self.run_later()
        self.undo()
        self.type_(" rfr ")
        rows = self.me.usage.rows
        text = U.report([dict(r) for r in rows])
        self.assertIn("Раскладка (EN ⇄ RU)", text)
        self.assertIn("отменено 1", text)
        s = U.summary([dict(r) for r in rows])
        self.assertEqual((s["layout"]["auto"], s["layout"]["undone_auto"]), (2, 1))
        self.assertEqual(s["total"], 0)       # строки раскладки не смешиваются с подсказками

    # --- обучение ---
    def test_learn_from_skips_wrong_layout_word(self):
        p = Predictor(BaseModel.train(CORPUS), UserModel())
        p.layout = self.det
        self.assertIsNone(p.learn_from("ghbdtn"))
        self.assertNotIn("ghbdtn", p.user.uni)
        self.assertIsNotNone(p.learn_from("привет"))
        self.assertEqual(p.user.uni["привет"], 1)

    def test_known_counts_base_and_user(self):
        p = Predictor(BaseModel.train(CORPUS), UserModel())
        p.user.learn("<s>", "<s>", "ковчег")
        self.assertEqual(p.word_count("привет"), 13)
        self.assertEqual(p.word_count("ковчег"), 1)


    # --- T-059: находки ревью ---
    def test_tab_switches_layout_before_insert(self):
        self.me = self.make("suggest")
        self.type_("ghbdtn ")
        self.show()
        seen = []
        key = self.field.key
        self.field.key = lambda *a, **k: (seen.append(list(self.switched)), key(*a, **k))
        with mock.patch.object(A, "send_key", self.field.key):
            self.me._handle("accept")
        self.assertEqual(seen[0], [(RU, False)])   # раскладку попросили сменить до первого Backspace

    def test_long_selection_is_not_overwritten(self):
        self.me = self.make("suggest")

        def too_long(n=2000):
            raise SelectionTooLong(n + 1)

        self.me.caret = SimpleNamespace(is_password=lambda h: False, text_before_caret=lambda n: "",
                                        selected_text=too_long)
        self.type_("ghbdtn ")
        self.me._handle("layout_key", W.VK_PAUSE)
        self.assertEqual(self.field.ops, [])        # ни набора поверх выделения, ни стирания
        self.assertEqual(self.field.text, "ghbdtn ")

    def test_hotkey_repeat_in_other_window_is_not_rollback(self):
        self.me = self.make("suggest")
        self.type_("ghbdtn ")
        self.me._handle("layout_key", W.VK_PAUSE)
        self.assertEqual(self.field.text, "привет ")
        A.user32.GetForegroundWindow = lambda: 999   # фокус ушёл без нажатий и кликов
        ops = len(self.field.ops)
        self.me._handle("layout_key", W.VK_PAUSE)
        self.assertEqual(self.field.text, "привет ")
        self.assertEqual(len(self.field.ops), ops)
        self.assertEqual(self.rows("undone"), [])

    def test_hotkey_converts_word_from_exceptions(self):
        self.me = self.make("suggest")
        self.det.never = {"ghbdtn"}
        self.det._cache.clear()
        self.type_("ghbdtn ")
        self.assertIsNone(self.show())               # само не предлагается
        self.me._handle("layout_key", W.VK_PAUSE)
        self.assertEqual(self.field.text, "привет ")  # а клавишей переводится

    def test_two_escapes_put_word_into_exceptions(self):
        self.me = self.make("suggest")
        self.type_("ghbdtn ")
        self.show()
        self.me._handle("dismiss")
        self.assertEqual(self.me.cfg.layout_never, [])
        self.type_("ghbdtn ")
        self.assertIsNotNone(self.show())
        self.me._handle("dismiss")
        self.assertEqual(self.me.cfg.layout_never, ["ghbdtn"])
        self.assertEqual(len(self.rows("never")), 1)
        self.type_("ghbdtn ")
        self.assertIsNone(self.show())

    def _nothing_on_disk(self):
        self.assertEqual(self.me.cfg.layout_never, [])
        self.assertEqual(self.saved, [])
        self.assertFalse((Path(self.tmp.name) / "layout_state.json").exists())

    def test_two_escapes_in_unknown_field_leave_nothing_on_disk(self):
        """Не удалось узнать, пароль ли это: отказы считаются в памяти, плашка всё равно не вечная."""
        self.me = self.make("suggest")
        self.me.caret.is_password = lambda h: None
        for _ in range(2):
            self.type_("ghbdtn ")
            self.assertTrue(self.me.unsure)
            self.assertIsNotNone(self.show())
            self.me._handle("dismiss")
            self._nothing_on_disk()
        self.type_("ghbdtn ")
        self.assertIsNone(self.show())
        self._nothing_on_disk()

    def test_two_undos_in_unknown_field_leave_nothing_on_disk(self):
        self.me.caret.is_password = lambda h: None
        for _ in range(2):
            self.type_(" ghbdtn ")
            self.assertTrue(self.me.unsure)
            self.assertTrue(self.field.text.endswith(" привет "))
            self.undo()
            self._nothing_on_disk()
        self.type_(" ghbdtn ")
        self.assertTrue(self.field.text.endswith(" ghbdtn "), self.field.text)

    def test_unknown_field_does_not_leak_through_later_save(self):
        """Счёт из неизвестного поля не попадает на диск и вместе с отказом в обычном поле."""
        self.me.caret.is_password = lambda h: None
        self.type_("ghbdtn ")
        self.undo()
        self.me.caret.is_password = lambda h: False
        self.me._handle("reset", "click")
        self.type_("rfr ")
        self.assertFalse(self.me.unsure)
        self.undo()
        state = json.loads((Path(self.tmp.name) / "layout_state.json").read_text(encoding="utf-8"))
        self.assertEqual(list(state["undo"]), [self.me._reject_key("rfr")])

    def test_layout_state_keeps_no_text_and_is_capped(self):
        self.type_("ghbdtn ")
        self.undo()
        raw = (Path(self.tmp.name) / "layout_state.json").read_text(encoding="utf-8")
        self.assertNotIn("ghbdtn", raw)
        self.assertEqual(list(json.loads(raw)["undo"].values()), [1])
        undo = self.me.layout_state["undo"]
        for i in range(A.LAYOUT_STATE_MAX + 5):
            undo["%016x" % i] = 1
        self.type_(" rfr ")
        self.undo()
        self.assertEqual(len(self.me.layout_state["undo"]), A.LAYOUT_STATE_MAX)

    def test_old_plaintext_layout_state_dropped_on_load(self):
        (Path(self.tmp.name) / "layout_state.json").write_text(
            json.dumps({"undo": {"ghbdtn": 1, "0123456789abcdef": 1}}), encoding="utf-8")
        with mock.patch.object(A, "layout_pair", lambda: LayoutPair(reason="нет")):
            self.me._init_layout()
        self.assertEqual(self.me.layout_state["undo"], {"0123456789abcdef": 1})

    def test_gate_only_where_auto_fix_runs(self):
        self.me._update_gate()
        self.assertTrue(self.me.shared.layout_gate)
        self.exe_name = "windowsterminal.exe"         # программа без автозамены
        A.user32.GetForegroundWindow = lambda: 999
        self.me._handle("reset", "x")
        self.assertFalse(self.me.shared.layout_gate)
        self.exe_name = "notepad.exe"
        A.user32.GetForegroundWindow = lambda: 1000
        self.me._handle("reset", "x")
        self.assertTrue(self.me.shared.layout_gate)
        self.me.need_check = True
        self.me.caret = SimpleNamespace(is_password=lambda h: True, text_before_caret=lambda n: "")
        self.me._handle("char", "x")
        self.assertFalse(self.me.shared.layout_gate)  # поле пароля

    def test_auto_skipped_after_gate_watchdog_released_input(self):
        self.me.shared.gate_expired = True
        self.type_("ghbdtn ")
        self.assertEqual(self.field.text, "ghbdtn ")
        self.assertEqual(self.field.ops, [])

    def test_poll_releases_gate_only_after_its_delimiter(self):
        released = []
        self.me.hook = SimpleNamespace(release_held=lambda force=False: released.append(self.me.shared.handling_seq))
        self.me.events = queue.Queue()
        self.me.cmds = queue.Queue()
        self.me.root = SimpleNamespace(after=lambda *a: None)
        self.me.llm = SimpleNamespace(running=True, cancel=lambda: None, ready=False)
        self.me.llm_was_ready = False
        self.me.cfg.llm_delay_ms = self.me.cfg.llm_pause_ms = 0
        self.me.power_checked = self.me.last_save = 1e18
        self.me.tray = None
        self.me._tick = lambda: None
        self.me._show_now = lambda: None
        self.me.shared.inserting = self.me.shared.gated = True
        self.me.shared.gate_seq = 3                   # хук придержал ввод на пробеле с seq 3
        for seq, ch in ((1, "x"), (2, "y")):
            self.me.events.put((seq, "char", ch))
        self.me._poll()
        self.assertEqual(released, [])               # ранние буквы гейт не отпускают
        self.me.events.put((3, "char", " "))
        self.me._poll()
        self.assertEqual(released, [3])
    # --- хук и приложение вместе: придержанные после пробела нажатия повторяются в окно ---
    REPLAY_VK = {"y": 0x59, "e": 0x45, "b": 0x42, "n": 0x4E, "s": 0x53, " ": 0x20}
    REPLAY_CH = {EN: {0x59: "y", 0x45: "e", 0x42: "b", 0x4E: "n", 0x53: "s", 0x20: " "},
          RU: {0x59: "н", 0x45: "у", 0x42: "и", 0x4E: "т", 0x53: "ы", 0x20: " "}}

    def _wire_hook(self, lag, before="она написала мне "):
        """Поле Electron (UIA) отдаёт текст с отставанием на lag символов."""
        self.exe_name = "electronapp.exe"
        self.me = me = self.make("auto")
        q, sh = queue.Queue(), W.Shared(enabled=True, layout_hotkey="none")
        self.hook = hook = W.Hook(q, sh)
        me.shared, me.hook, me.events = sh, hook, q
        field = self.field

        def deliver(vk, extra):
            kb = W.KBDLLHOOKSTRUCT(vkCode=vk, scanCode=0, dwExtraInfo=extra)
            if not hook._handle_key(kb, W.WM_KEYDOWN):
                field.text += self.REPLAY_CH[self.hkl][vk]
            hook._handle_key(W.KBDLLHOOKSTRUCT(vkCode=vk, scanCode=0, dwExtraInfo=extra), W.WM_KEYUP)
        self.deliver = deliver
        for p in (mock.patch.object(hook, "_translate", lambda vk, sc, shift, ag: self.REPLAY_CH[sh.hkl_override or self.hkl][vk]),
                  mock.patch.object(hook, "_watch_gate", lambda seq: None),
                  mock.patch.object(W, "_down", lambda vk: False),
                  mock.patch.object(W, "send_key_shifted", lambda vk, sc, ext, shift: deliver(vk, W.REPLAY))):
            p.start()
            self.addCleanup(p.stop)
        self.hkl = RU
        for ch in before:
            field.text += ch
            me._handle("char", ch)
        self.hkl = EN
        me._update_gate()
        me.caret = SimpleNamespace(is_password=lambda h: False, locate=lambda h: (1, 1, 1, "t"),
                                   text_before_caret=lambda n: field.text[:len(field.text) - lag][-n:])

    def _pump(self):
        me, sh = self.me, self.me.shared
        while not me.events.empty():
            ev = me.events.get()
            me.last_seq = sh.handling_seq = ev[0]
            try:
                me._handle(ev[1], *ev[2:])
            finally:
                if sh.gated and ev[0] >= sh.gate_seq:
                    self.hook.release_held()

    def test_replay_after_space_waits_for_next_word_decision(self):
        """Фраза из коротких слов в чужой раскладке набрана быстрее, чем главный поток решает: после решения по
        первому слову хук повторял всё придержанное разом, вместе со вторым пробелом и буквами за ним. Решение по
        второму слову (стереть оба) приходило, когда в поле уже была следующая буква, и стирало не то, а поле
        с отставанием это прятало: выходило «yну и ы » или «yeну и  » вместо «ну и ты »."""
        for lag in (0, 1, 2):
            with self.subTest(lag=lag):
                if lag:
                    self.doCleanups()
                    self.setUp()
                self._wire_hook(lag)
                keys = "ye b ns "
                woke = 4 + lag   # после этой клавиши главный поток разбирает очередь
                for i, k in enumerate(keys):
                    self.deliver(self.REPLAY_VK[k], 0)
                    if i == woke:
                        self._pump()
                self._pump()
                self.assertEqual(self.field.text, "она написала мне ну и ты ")
                self.assertEqual(self.me.buf, "она написала мне ну и ты ")
                self.assertFalse(self.me.shared.inserting or self.me.shared.gated)


    def test_no_erase_when_window_already_has_newer_keys(self):
        """Главный поток думал дольше сторожа гейта: придержанное ушло в окно, а поле с отставанием на 2 символа
        совпадает с буфером. Стирание по буферу задевало уже набранное («yeну ты »): исправление пропускаем."""
        self._wire_hook(2, before="открой release ")
        for i, k in enumerate("ye b ns "):
            self.deliver(self.REPLAY_VK[k], 0)
            if i == 2:
                self.hook._gate_timeout(self.me.shared.gate_seq)
        self._pump()
        self.assertNotIn("ye", self.field.text.replace("ye b ns", ""))  # порча — смесь латиницы и исправления
        self.assertIn(self.field.text, ("открой release ye b ns ", "открой release ну и ты "))
        self.assertEqual(self.me.buf, self.field.text)

class ConfigCompatTest(unittest.TestCase):
    def load(self, d: dict) -> C.Config:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            path.write_text(json.dumps(d), encoding="utf-8")
            with mock.patch.object(C, "CONFIG_FILE", path):
                return C.Config.load()

    def test_old_layout_fix_false_means_off(self):
        self.assertEqual(self.load({"layout_fix": False}).layout_mode, "off")
        self.assertEqual(self.load({"layout_fix": True}).layout_mode, "suggest")
        self.assertEqual(self.load({}).layout_mode, "suggest")
        self.assertEqual(self.load({"layout_fix": False, "layout_mode": "auto"}).layout_mode, "auto")

    def test_defaults_and_bad_values(self):
        cfg = self.load({"layout_mode": "всегда", "layout_hotkey": "F13", "layout_auto_off": ["Code.EXE"]})
        self.assertEqual((cfg.layout_mode, cfg.layout_hotkey), ("suggest", "pause"))
        self.assertEqual(cfg.layout_auto_off, ["code.exe"])
        d = C.Config()
        for exe in ("windowsterminal.exe", "wt.exe", "code.exe", "cmd.exe", "cursor.exe"):
            self.assertIn(exe, d.layout_auto_off)
        self.assertEqual((d.layout_hotkey, d.layout_never), ("pause", []))


class WindowsLayoutsTest(unittest.TestCase):
    """Раскладки из настоящей Windows; на машине без русской или английской раскладки тесты пропускаются."""

    def test_pair_and_keymap_from_toUnicodeEx(self):
        pair = W.layout_pair()
        if not pair.ok:
            self.skipTest(pair.reason)
        self.assertEqual((W.primary_lang(pair.ru), W.primary_lang(pair.en)), (W.LANG_RUSSIAN, W.LANG_ENGLISH))
        km = pair.keymap
        self.assertEqual(len(km.en), len(km.ru))
        self.assertEqual(len(set(km.en)), len(km.en))
        self.assertEqual(len(set(km.ru)), len(km.ru))
        if pair.keymap_from == "windows" and pair.en & 0xFFFF == 0x0409 and pair.ru & 0xFFFFFFFF == 0x04190419:
            from halfword.layout import EN_KEYS, RU_KEYS
            self.assertEqual(sorted(zip(km.en, km.ru)), sorted(zip(EN_KEYS, RU_KEYS)))  # стандартные раскладки

    def test_no_russian_layout_disables_detector(self):
        with mock.patch.object(W, "installed_layouts", lambda: [EN, KA]):
            pair = W.layout_pair()
        self.assertFalse(pair.ok)
        self.assertIn("русской", pair.reason)
        me = A.App.__new__(A.App)
        me.pair = pair
        self.assertIn("русской", me.layout_status())
        self.assertFalse(me._layout_blocked())


class HookLayoutKeysTest(unittest.TestCase):
    def setUp(self):
        self.q = queue.Queue()
        self.sh = W.Shared(enabled=True, layout_hotkey="pause")
        self.hook = W.Hook(self.q, self.sh)
        p = mock.patch.object(W, "_down", lambda vk: False)
        p.start()
        self.addCleanup(p.stop)

    def key(self, vk, up=False):
        kb = W.KBDLLHOOKSTRUCT(vkCode=vk, scanCode=0)
        return self.hook._handle_key(kb, W.WM_KEYUP if up else W.WM_KEYDOWN)

    def events(self):
        out = []
        while not self.q.empty():
            out.append(self.q.get()[1:])
        return out

    def test_pause_swallowed_and_reported(self):
        self.assertTrue(self.key(W.VK_PAUSE))
        self.assertTrue(self.key(W.VK_PAUSE, up=True))
        self.assertEqual(self.events(), [("layout_key", W.VK_PAUSE)])

    def test_scroll_lock_hotkey_and_other_key_untouched(self):
        self.sh.layout_hotkey = "scroll_lock"
        self.assertTrue(self.key(W.VK_SCROLL))
        self.assertFalse(self.key(W.VK_PAUSE))
        self.assertEqual(self.events(), [("layout_key", W.VK_SCROLL)])

    def test_none_and_disabled(self):
        self.sh.layout_hotkey = "none"
        self.assertFalse(self.key(W.VK_PAUSE))
        self.sh.layout_hotkey, self.sh.enabled = "pause", False
        self.assertFalse(self.key(W.VK_PAUSE))

    def test_armed_backspace_is_swallowed_once(self):
        self.sh.undo_armed = True
        self.assertTrue(self.key(W.VK_BACK))
        self.assertEqual(self.events(), [("layout_undo",)])
        self.assertFalse(self.sh.undo_armed)
        self.assertFalse(self.key(W.VK_BACK))     # дальше обычный Backspace
        self.assertEqual(self.events(), [("bs",)])

    def test_caps_follows_system_not_presses(self):
        # хук пропустил CapsLock (экран блокировки, окно администратора): регистр всё равно по системе
        self.sh.enabled = False
        for caps in (False, True, False):
            with mock.patch.object(W, "caps_on", lambda c=caps: c):
                self.key(W.VK_CAPITAL)
                self.key(0x41)
            ch = self.events()[-1][1]
            self.assertTrue(ch.isalpha())
            self.assertEqual(ch.isupper(), caps)

    def test_other_key_disarms_undo(self):
        self.sh.undo_armed = True
        self.key(W.VK_RETURN)
        self.assertFalse(self.sh.undo_armed)
        self.assertFalse(self.key(W.VK_BACK))

    def test_double_shift(self):
        self.sh.layout_hotkey = "double_shift"
        clock = SimpleNamespace(t=10.0)
        fake_time = SimpleNamespace(perf_counter=lambda: clock.t, sleep=lambda s: None)
        with mock.patch.object(W, "time", fake_time):
            for dt in (0.0, 0.2):
                clock.t = 10.0 + dt
                self.assertFalse(self.key(0xA0))          # Shift окну не мешаем
                self.assertFalse(self.key(0xA0, up=True))
            self.assertEqual(self.events(), [("layout_key", 0)])
            clock.t = 20.0                                  # медленные тапы — не двойной
            self.key(0xA0), self.key(0xA0, up=True)
            clock.t = 20.6
            self.key(0xA0), self.key(0xA0, up=True)
            self.assertEqual(self.events(), [])
            clock.t = 30.0                                  # Shift+буква между тапами — не тап
            self.key(0xA0), self.key(W.VK_RETURN), self.key(0xA0, up=True)
            clock.t = 30.1
            self.key(0xA0), self.key(0xA0, up=True)
            self.assertEqual([e for e in self.events() if e[0] == "layout_key"], [])


    def test_enter_held_while_last_word_is_decided(self):
        # T-158: при автозамене Enter придерживается до решения по последнему слову, повтор уходит как обычный Enter
        sent = []
        with mock.patch.object(W, "send_key_shifted", lambda *a: sent.append(a)), \
                mock.patch.object(self.hook, "_watch_gate", lambda seq: None):
            self.assertFalse(self.key(W.VK_RETURN))           # без автозамены Enter не трогаем
            self.assertEqual(self.events(), [("enter",)])
            self.sh.layout_gate = True
            self.assertTrue(self.key(W.VK_RETURN))
            self.assertTrue(self.key(W.VK_RETURN, up=True))
            self.assertEqual(self.events(), [("enter_fix",)])
            self.assertTrue(self.sh.inserting and self.sh.gated)
            self.sh.handling_seq = self.sh.gate_seq
            self.hook.release_held()
            self.assertEqual([a[0] for a in sent], [W.VK_RETURN])
            self.assertFalse(self.sh.inserting or self.sh.gated)
            kb = W.KBDLLHOOKSTRUCT(vkCode=W.VK_RETURN, scanCode=0, dwExtraInfo=W.REPLAY)
            self.assertFalse(self.hook._handle_key(kb, W.WM_KEYDOWN))   # повтор: обычный Enter
            self.assertEqual(self.events(), [("enter",)])

    def test_held_after_gate_waits_for_its_event(self):
        sent = []
        with mock.patch.object(W, "send_key_shifted", lambda *a: sent.append(a)):
            self.sh.layout_gate = True
            with mock.patch.object(self.hook, "_watch_gate", lambda seq: None), \
                    mock.patch.object(self.hook, "_translate", lambda vk, sc, sh, ag: " " if vk == 0x20 else "a"):
                self.key(0x20)                        # пробел: гейт
                self.assertTrue(self.key(0x41))       # буква придержана
            gate = self.sh.gate_seq
            self.assertEqual(gate, 1)
            self.sh.handling_seq = gate - 1
            self.hook.release_held()                  # главный поток ещё на прежнем событии
            self.assertEqual(sent, [])
            self.assertTrue(self.sh.inserting)
            self.sh.handling_seq = gate
            self.hook.release_held()
            self.assertEqual(len(sent), 1)
            self.assertFalse(self.sh.inserting or self.sh.gated)

    def test_gate_watchdog_releases_stalled_input(self):
        sent = []
        with mock.patch.object(W, "send_key_shifted", lambda *a: sent.append(a)):
            self.sh.layout_gate = True
            with mock.patch.object(self.hook, "_watch_gate", lambda seq: None), \
                    mock.patch.object(self.hook, "_translate", lambda vk, sc, sh, ag: " " if vk == 0x20 else "a"):
                self.key(0x20)
                self.key(0x41)
            self.hook._gate_timeout(self.sh.gate_seq + 1)   # чужой гейт — не трогаем
            self.assertEqual(sent, [])
            with self.assertLogs("halfword.winhook", "INFO"):
                self.hook._gate_timeout(self.sh.gate_seq)
            self.assertTrue(self.sh.gate_expired)
            self.assertEqual(len(sent), 1)
            self.assertFalse(self.sh.gated)

    def test_stalled_main_thread_turns_gate_off(self):
        # T-166: главный поток стоит часами, сторож отпускает придержанное на каждом пробеле, текст портится.
        # После 3 истёкших гейтов подряд ввод не придерживаем.
        sent = []
        with mock.patch.object(W, "send_key_shifted", lambda *a: sent.append(a)), \
                mock.patch.object(self.hook, "_watch_gate", lambda seq: None), \
                mock.patch.object(self.hook, "_translate", lambda vk, sc, sh, ag: " " if vk == 0x20 else "a"), \
                mock.patch.object(W, "main_stack", lambda: "стек"):
            self.sh.layout_gate = True
            self.sh.handling_seq = 0                      # главный поток стоит
            for _ in range(W.STALL_GATES):
                self.key(0x20)
                self.assertTrue(self.key(0x41))           # пока не понятно, что висит: придерживаем
                with self.assertLogs("halfword.winhook", "INFO"):
                    self.hook._gate_timeout(self.sh.gate_seq)
            self.assertFalse(self.key(0x20))              # висит: пробел и буква идут сразу, без придерживания
            self.assertFalse(self.key(0x41))
            self.assertFalse(self.sh.inserting or self.sh.gated)
            self.assertFalse(self.key(W.VK_RETURN))       # Enter тоже не придерживаем
            self.sh.handling_seq = self.hook.seq          # ожил
            with self.assertLogs("halfword.winhook", "INFO"):
                self.key(0x20)
            self.assertTrue(self.sh.gated)                # гейт снова работает

    def test_slow_but_alive_main_thread_keeps_gate(self):
        # редкие медленные решения (несколько в день) не выключают гейт: поток доходит до гейтов
        with mock.patch.object(W, "send_key_shifted", lambda *a: None), \
                mock.patch.object(self.hook, "_watch_gate", lambda seq: None), \
                mock.patch.object(self.hook, "_translate", lambda vk, sc, sh, ag: " " if vk == 0x20 else "a"):
            self.sh.layout_gate = True
            for _ in range(W.STALL_GATES + 2):
                self.key(0x20)
                with self.assertLogs("halfword.winhook", "INFO"):
                    self.hook._gate_timeout(self.sh.gate_seq)
                self.sh.handling_seq = self.hook.seq      # главный поток догнал
            self.key(0x20)
            self.assertTrue(self.sh.gated)

    def test_replayed_shift_keeps_physically_held_shift(self):
        calls = []

        def send_input(n, arr, size):
            calls.append([(arr[j].ki.wVk, arr[j].ki.dwFlags & 0x0002) for j in range(n)])
            return n

        with mock.patch.object(W, "user32", SimpleNamespace(SendInput=send_input)):
            with mock.patch.object(W, "_down", lambda vk: vk == W.VK_LSHIFT):
                W.send_key_shifted(0x41, 0, False, False)   # строчная, а человек уже держит левый Shift
                W.send_key_shifted(0x42, 0, False, True)    # заглавная под зажатым Shift — Shift не трогаем
            with mock.patch.object(W, "_down", lambda vk: False):
                W.send_key_shifted(0x43, 0, False, True)
        self.assertEqual(calls[0], [(W.VK_LSHIFT, 2), (0x41, 0), (0x41, 2), (W.VK_LSHIFT, 0)])  # Shift вернули
        self.assertEqual(calls[1], [(0x42, 0), (0x42, 2)])
        self.assertEqual(calls[2], [(W.VK_SHIFT, 0), (0x43, 0), (0x43, 2), (W.VK_SHIFT, 2)])

    def test_replayed_shift_is_not_a_tap(self):
        self.sh.layout_hotkey = "double_shift"
        for _ in range(2):
            for up in (False, True):
                kb = W.KBDLLHOOKSTRUCT(vkCode=0xA0, scanCode=0, dwExtraInfo=W.REPLAY)
                self.hook._handle_key(kb, W.WM_KEYUP if up else W.WM_KEYDOWN)
        self.assertEqual(self.events(), [])


class SelectionTest(unittest.TestCase):
    """caret.selected_text: длинное или составное выделение не обрезается молча."""

    def locator(self, text, parts=1):
        from halfword.caret import CaretLocator
        loc = CaretLocator.__new__(CaretLocator)
        rng = SimpleNamespace(GetText=lambda n: text[:n])
        sel = SimpleNamespace(Length=parts, GetElement=lambda i: rng)
        pat = SimpleNamespace(QueryInterface=lambda iface: SimpleNamespace(GetSelection=lambda: sel))
        el = SimpleNamespace(CurrentIsPassword=False, GetCurrentPattern=lambda pid: pat)
        loc._uia = SimpleNamespace(GetFocusedElement=lambda: el)
        loc._mod = SimpleNamespace(UIA_TextPatternId=10014, IUIAutomationTextPattern=object)
        return loc

    def test_short_selection(self):
        self.assertEqual(self.locator("ghbdtn\r\nvbh").selected_text(20), "ghbdtn\nvbh")

    def test_long_or_multi_selection_raises(self):
        with self.assertRaises(SelectionTooLong):
            self.locator("x" * 30).selected_text(20)
        with self.assertRaises(SelectionTooLong):
            self.locator("abc", parts=2).selected_text(20)
        self.assertEqual(self.locator("x" * 20).selected_text(20), "x" * 20)

if __name__ == "__main__":
    unittest.main()
