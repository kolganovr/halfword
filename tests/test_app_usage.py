"""Склейка журнала подсказок с App: события хука → usage.jsonl, без окна и без набора в систему."""
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from halfword import app as A
from halfword import config as C
from halfword import overlay as O
from halfword import winhook as W
from halfword.model import BaseModel, Predictor, UserModel
from halfword.stats import Stats
from halfword.usage import Usage, load


def test_cfg(**over):
    """Настройки как по умолчанию (C.Config), кроме того, что тестам мешает: обучение, чтение поля, «быстрый набор»,
    чёрный список. Отступления от умолчаний — явно в over."""
    cfg = C.Config(blacklist=[], learn=False, context_read_chars=0, llm_after_enter=True, fast_typing_ms=0)
    for k, v in over.items():
        if not hasattr(cfg, k):
            raise AttributeError(k)
        setattr(cfg, k, v)
    cfg.save = lambda: None  # тесты не пишут config.json
    return cfg


test_cfg.__test__ = False


def make_app(d: Path, **over):
    me = A.App.__new__(A.App)
    me.cfg = test_cfg(**over)
    if "ev_prior" not in over:
        me.cfg.ev_prior = 0.0  # игрушечный корпус: под префиксом единицы слов, поправка T-121 (ev_prior) погасила бы проверяемое
    me.predictor = Predictor(BaseModel.train(["нужно сделать документ сегодня"] * 5), UserModel())
    for k in C.PREDICTOR_KEYS:
        setattr(me.predictor, k, getattr(me.cfg, k))
    me.predictor.min_insert = me.cfg.min_insert_chars
    me.stats = Stats(d / "stats.json")
    me.usage = Usage(d / "usage.jsonl")
    me.shared = W.Shared(enabled=True, shown_seq=0)
    me.overlay = SimpleNamespace(show=lambda *a, **k: None, hide=lambda: None)
    me.caret = SimpleNamespace(is_password=lambda h: False, text_before_caret=lambda n: "",
                               locate=lambda h: (100, 100, 20, "test"))
    me.llm = SimpleNamespace(running=True)
    me.hook = SimpleNamespace(release_held=lambda force=False: None, release_ctrl=lambda: [],
                              restore_ctrl=lambda held: None)
    me.key_hint = "Tab"
    me.buf, me.buf_off, me.fg, me.exe = "", 0, None, ""
    me.history, me.shown_id, me.shown_end = {}, 0, {}
    me.pending_reload = me.sync_due = False
    me.sync_ok, me.sync_miss = True, 0
    me.blocked = me.password = me.dismissed = me.partial = False
    me.need_check = False
    me.suggestion, me.last_seq, me.anchor = None, 0, (100, 100, 20, 0)
    me.cw_ratio, me.llm_res, me.variants, me.vi = 0.5, None, [], 0
    me.last_key = 0.0
    return me


class AppUsageTest(unittest.TestCase):
    def _type(self, me, text):
        for ch in text:
            me._handle("char", ch)
            me.anchor = (100, 100, 20, me._end())
            me._show_now()

    def test_accept_and_typed_by_hand(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(A, "send_text"):
            me = make_app(Path(d), max_extra_words=2)  # подсказка из двух слов: журнал различает принятое и набранное
            me.predictor.max_extra_words = 2
            me._handle("char", "x")  # фиксирует активное окно, дальше оно не меняется
            me.buf = ""
            self._type(me, "нужно сделать докум")
            self.assertEqual(me.suggestion.insert, "ент сегодня")
            me._handle("accept")
            self._type(me, "и завтра, а потом ещё раз.")
            self._type(me, " Нужно сделать док")
            self._type(me, "умент сегодня")
            me._handle("reset", "mouse")
            me.usage.flush()
            rows = load(Path(d) / "usage.jsonl")
            # подсказка, которую n-граммы продлевали по ходу набора, — одна строка с места первого показа
            outs = [(r["out"], r.get("fix"), r["acc"], r["pos"]) for r in rows]
            self.assertEqual(outs, [("accepted", "kept", len("ент сегодня "), "word"), ("typed", None, 0, "sent")])
            self.assertGreater(rows[0]["match"] - rows[0]["acc"], len(" сделать докум"))  # до Tab печатал руками


class HeldSuggestionTest(unittest.TestCase):
    """T-116: показанная подсказка не гаснет, пока печатают ровно по ней, хотя остаток короче порога длины."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        me = self.me = make_app(Path(self.tmp.name))
        me.cfg.min_insert_chars = me.predictor.min_insert = 3
        me.predictor.max_extra_words = 0
        me._handle("char", "x")
        me._reset_buf()

    def tearDown(self):
        self.tmp.cleanup()

    def _type(self, text):
        for ch in text:
            self.me._handle("char", ch)
            self.me.anchor = (100, 100, 20, self.me._end())
            self.me._show_now()
        return self.me.suggestion and self.me.suggestion.insert

    def test_short_rest_stays_while_typing_it(self):
        self.assertEqual(self._type("нужно сделать докум"), "ент")
        self.assertEqual(self._type("е"), "нт")   # 2 < 3, но это продолжение показанной
        self.assertEqual(self._type("н"), "т")
        self.assertIsNone(self._type("т"))         # слово допечатано

    def test_new_short_suggestion_not_shown(self):
        me = self.me
        me.buf = "нужно сделать докуме"            # подсказку раньше не показывали
        self.assertIsNone(me._suggest())

    def test_diverged_drops_hold(self):
        self.assertEqual(self._type("нужно сделать докум"), "ент")
        self.assertIsNone(self._type("а"))         # пишут другое слово
        me = self.me
        me.buf = "нужно сделать докуме"
        self.assertIsNone(me._suggest())           # прежний показ не воскресает

    def test_dismissed_not_held(self):
        self.assertEqual(self._type("нужно сделать докум"), "ент")
        self.me._handle("dismiss")
        self.me.dismissed = False                  # следующее слово снимает отказ; прежний показ не вернётся
        self.assertIsNone(self.me._held())

    def test_fast_typing_keeps_shown(self):
        me = self.me
        self.assertEqual(self._type("нужно сделать доку"), "мент")
        me.cfg.fast_typing_ms, me.cfg.fast_min_insert = 10_000, 4
        me.gaps, me.last_key = [50, 50, 50], time.time()
        me._handle("char", "м")
        me.gaps, me.last_key = [50, 50, 50], time.time()
        me._show_now()
        self.assertEqual(me.suggestion.insert, "ент")   # 3 < 4 на быстром наборе, но уже показана


class FixSuggestionTest(unittest.TestCase):
    """Исправление опечатки в начале слова (level fix): плашка, принятие, журнал, фильтр быстрого набора."""
    CORPUS = ["Кортавель готов. Кортавели на визу. Кортавелей много. Кортавеля нет.",
              "Поездка в Казань. Поездка в Казань скоро. Поездка в Казань весной."] * 6

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.me = make_app(Path(self.tmp.name))
        p = self.me.predictor = Predictor(BaseModel.train(self.CORPUS), UserModel())
        p.typo_penalty, p.typo_min_count = 0.9, 5  # корпус теста мал
        self.shown = []
        self.me.overlay = SimpleNamespace(show=lambda *a, **k: self.shown.append(a), hide=lambda: None)
        self.me._handle("char", "x")  # фиксирует активное окно
        self.me._reset_buf()
        self.me.buf_off = 0

    def tearDown(self):
        self.tmp.cleanup()

    def _type(self, text):
        for ch in text:
            self.me._handle("char", ch)
            self.me.anchor = (100, 100, 20, self.me._end())
            self.me._show_now()

    def test_overlay_shows_whole_word_with_sign(self):
        self._type("Скоро кротавель")
        s = self.me.suggestion
        self.assertEqual((s.level, s.replace, s.insert), ("fix", len("кротавель"), "кортавель"))
        text, *_rest, hint = self.shown[-1][0], self.shown[-1][-1]
        self.assertEqual(text, "кортавель")
        self.assertEqual(O.parse_hint(hint), ("Tab", "✎", ""))

    def test_accept_erases_prefix_and_adds_space(self):
        calls = []
        with mock.patch.object(A, "send_text", side_effect=lambda t, **k: calls.append(("text", t))),                 mock.patch.object(A, "send_key", side_effect=lambda vk, **k: calls.append(("key", vk))):
            self._type("Скоро кротавель")
            self.me._handle("accept")
        self.assertEqual(calls, [("key", A.VK_BACK)] * len("кротавель") + [("text", "кортавель ")])
        self.assertEqual(self.me.buf, "Скоро кортавель ")
        self.assertIsNone(self.me.suggestion)

    def _accept_with_after(self, typed, after):
        """Набрать typed, принять подсказку; в поле за курсором стоит after (None — поле текст не отдаёт)."""
        self.me.caret = SimpleNamespace(is_password=lambda h: False, text_before_caret=lambda n: "",
                                        locate=lambda h: (100, 100, 20, "test"), text_after_caret=lambda n: after)
        with mock.patch.object(A, "send_text") as st, mock.patch.object(A, "send_key"):
            self._type(typed)
            self.me._handle("accept")
        return st.call_args[0][0]

    def test_no_double_space_when_editing_mid_sentence(self):
        self.assertEqual(self._accept_with_after("Скоро кротавель", " весной"), "кортавель")
        self.assertEqual(self.me.buf, "Скоро кортавель")

    def test_no_space_before_punctuation(self):
        for after in (",", ".", "!", "?", ":", ";", ")", "»", "\"", "-", "…", "\n", "\t"):
            with self.subTest(after=after):
                self.me._reset_buf()
                self.assertEqual(self._accept_with_after("Скоро кротавель", after + " дальше"), "кортавель")

    def test_space_kept_at_end_or_before_word(self):
        for after in ("", None, "\xa0", "весной", "(", "«"):
            with self.subTest(after=after):
                self.me._reset_buf()
                self.assertEqual(self._accept_with_after("Скоро кротавель", after), "кортавель ")

    def test_case_follows_typed(self):
        with mock.patch.object(A, "send_text") as st, mock.patch.object(A, "send_key"):
            self._type("Скоро Кротавель")
            self.me._handle("accept")
        self.assertEqual((st.call_count, st.call_args.args), (1, ("Кортавель ",)))

    def test_usage_logs_fix_level(self):
        with mock.patch.object(A, "send_text"), mock.patch.object(A, "send_key"):
            self._type("Скоро кротавел")  # на каждой букве исправление пересчитывается: один показ
            self._type("ь")
            self.me._handle("accept")
        self.me._handle("reset", "mouse")
        self.me.usage.flush()
        rows = load(Path(self.tmp.name) / "usage.jsonl")
        self.assertEqual([(r["out"], r["lvl"]) for r in rows if r["lvl"] == "fix"], [("accepted", "fix")])

    def test_unaccepted_fix_does_not_become_diverged_noise(self):
        self._type("Скоро кротавель")
        self._type(" и")  # исправление не приняли, слово закончили с опечаткой
        self.me._handle("reset", "mouse")
        self.me.usage.flush()
        rows = load(Path(self.tmp.name) / "usage.jsonl")
        self.assertEqual([(r["out"], r.get("miss")) for r in rows if r.get("lvl") == "fix"], [("diverged", "word")])

    def test_fix_typed_by_hand_through_app(self):
        """T-149: стёр опечатку и дописал слово как в исправлении — исход typed."""
        self._type("Скоро кротавель")
        for _ in range(len("ротавель")):
            self.me._handle("bs")
        self._type("ортавель ")
        self.me._handle("reset", "mouse")
        self.me.usage.flush()
        rows = load(Path(self.tmp.name) / "usage.jsonl")
        self.assertEqual([r["out"] for r in rows if r.get("lvl") == "fix"], ["typed"])

    def test_fast_typing_filter_uses_whole_word(self):
        me = self.me
        me.cfg.fast_typing_ms = 10_000  # весь набор в тесте — «быстрый»
        me.cfg.fast_min_insert = 8
        me.gaps = [50, 50, 50]
        me.last_key = time.time()
        self._type("Скоро кротавель")
        self.assertIsNotNone(me.suggestion)  # слово из 9 букв не короче порога, хотя «хвоста» нет
        me.cfg.fast_min_insert = 12
        me.last_key = time.time()
        self.assertFalse(me._worth_showing(me.suggestion))


class BannedLLMTest(unittest.TestCase):
    """Запрещённые слова не подсказывает и LLM: и короткая подсказка, и вариант длинной."""

    def test_banned_in_llm(self):
        from halfword.llm import LLMResult
        with tempfile.TemporaryDirectory() as d:
            me = make_app(Path(d))
            me.predictor.banned = {"блин"}
            me.cmds = None
            me._refresh = lambda seq: None
            me.buf = "ну бл"
            self.assertTrue(me._banned_in(LLMResult(seq=0, text="ну бл", insert="ин какой", prob=0.9)))  # дописывает слово
            self.assertFalse(me._banned_in(LLMResult(seq=0, text="ну бл", insert="агодарю", prob=0.9)))
            self.assertFalse(me._banned_in(LLMResult(seq=0, text="блин, ну ", insert="ладно", prob=0.9)))  # набрал сам — не наше дело
            me._on_llm(LLMResult(seq=0, text="ну бл", insert="ин какой", prob=0.9))
            self.assertIsNone(me.llm_res)
            me.variants = [LLMResult(seq=0, text="ну ", insert="и ладно", prob=0.5, kind="long", variant=0)]
            me._on_long(LLMResult(seq=0, text="ну ", insert="и ладно, блин", prob=0.5, kind="long", variant=0))
            self.assertEqual(me.variants, [])
            # убрали вариант перед показанным — на плашке остаётся тот же вариант
            v = [LLMResult(seq=0, text="ну ", insert=t, prob=0.5, kind="long", variant=i)
                 for i, t in enumerate(("и ладно", "и всё", "и хватит"))]
            me.variants, me.vi = list(v), 1
            me._on_long(LLMResult(seq=0, text="ну ", insert="и ладно, блин", prob=0.5, kind="long", variant=0))
            self.assertEqual((me.variants, me.variants[me.vi]), ([v[1], v[2]], v[1]))


if __name__ == "__main__":
    unittest.main()
