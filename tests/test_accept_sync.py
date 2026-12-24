"""скользящий буфер и ответы LLM, сверка с полем (раскладка), Tab после смены окна, дообучение при приёме,
отложенные нажатия во время вставки, перезапуск упавшего сервера, атомарная базовая модель."""
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from halfword import app as A
from halfword import llm as L
from halfword import winhook as W
from halfword.llm import LLMResult
from halfword.model import BaseModel, Suggestion
from tests.test_app_usage import make_app


class TypedAfterTest(unittest.TestCase):
    def test_plain(self):
        self.assertEqual(A.typed_after("ab cd", 0, "ab ", 0), "cd")
        self.assertIsNone(A.typed_after("ax cd", 0, "ab ", 0))

    def test_buffer_start_moved(self):
        # буфер обрезан с начала на 2 символа: ответ на старый текст всё ещё подходит
        self.assertEqual(A.typed_after("cdef", 2, "abcde", 0), "f")
        self.assertIsNone(A.typed_after("cdxf", 2, "abcde", 0))

    def test_after_reset(self):
        self.assertIsNone(A.typed_after("ab", 10, "ab", 0))  # тот же текст, но после сброса буфера


class FieldAgreesTest(unittest.TestCase):
    def test_cases(self):
        self.assertTrue(A.field_agrees("for ", "for "))
        self.assertTrue(A.field_agrees("old\nHi", "Hi"))       # Enter не стирает буфер, поле — новое сообщение
        self.assertTrue(A.field_agrees("for i", "for "))       # поле ещё не вставило последний символ
        self.assertFalse(A.field_agrees("ащк ", "for "))       # не та раскладка
        self.assertFalse(A.field_agrees("ащк ", "for ", 12))   # большое отставание (терминал) не делает их «согласными»
        self.assertTrue(A.field_agrees("❯ gj readmes", "❯ gj re", 12))  # терминал отстал на 5 символов

    def test_field_ahead_of_buffer(self):
        # терминал уже нарисовал нажатие, событие ещё в очереди: не расхождение
        self.assertTrue(A.field_agrees("❯ nfr у нас ка", "❯ nfr у нас кам", 12, ahead=12))
        self.assertTrue(A.field_agrees("❯ djghjc", "❯ djghjc gj", 12, ahead=12))
        self.assertFalse(A.field_agrees("❯ djghjc", "❯ djghjc gj", 12))  # без ahead как раньше
        self.assertFalse(A.field_agrees("ащк ", "for d", 12, ahead=12))  # другая раскладка остаётся расхождением

    def test_field_agrees_multiline_terminal(self):
        # T-131: многострочный ввод Claude Code — строки добиты пробелами, следующие с отступом 2, поле отстаёт на 2
        pad = " " * 40
        self.assertTrue(A.field_agrees("first line\nsecond line\n\nдув", pad + "\n  second line" + pad + "\n" + pad + "\n  д", 12))
        self.assertTrue(A.field_agrees("one\nдув", "❯ one" + pad + "\n  дув"))
        self.assertFalse(A.field_agrees("one\nдув", "❯ one" + pad + "\n  led", 12))  # другое слово остаётся расхождением

    def test_field_agrees_soft_wrap(self):
        # T-141: длинная строка ввода Claude Code переносится по словам, пробел в поле становится переводом строки
        pad = " " * 30
        buf = "копию положила на D b dct hf,jnbdf"
        self.assertTrue(A.field_agrees(buf, "❯ копию положила" + pad + "\n  на D b dct hf,jnbdf", 12, ahead=12))
        self.assertTrue(A.field_agrees(buf, "❯ копию положила" + pad + "\n  на D b dct hf,jnb", 12, ahead=12))
        self.assertTrue(A.field_agrees(buf[:-2], "❯ копию положила" + pad + "\n  на D b dct hf,jnbdf", 12, ahead=12))
        self.assertFalse(A.field_agrees(buf, "❯ копию положила" + pad + "\n  на D b dct hf,jnbtn", 12, ahead=12))

    def test_sync_keeps_buffer_on_soft_wrap(self):
        me = make_app(Path(tempfile.mkdtemp()))
        me._handle("char", "x")
        me._reset_buf("копию положила на D b dct hf,jnbdf")
        me.pending_reload = False
        me.exe = "windowsterminal.exe"
        me.caret.text_before_caret = lambda n=0: "❯ копию положила" + " " * 30 + "\n  на D b dct hf,jnb"
        for _ in range(A.SYNC_GIVE_UP + 1):
            me._sync_field()
        self.assertEqual(me.buf, "копию положила на D b dct hf,jnbdf")
        self.assertTrue(me.sync_ok)


class AppFixesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.me = make_app(Path(self.tmp.name))
        self.me.cfg.context_read_chars = 1500
        self.me._handle("char", "x")  # фиксирует активное окно
        self.me.exe = "notepad.exe"   # а не то, что открыто на машине: в терминале сверка с полем другая
        self.me._reset_buf()
        self.me.pending_reload = False

    def tearDown(self):
        self.tmp.cleanup()

    def test_llm_answer_survives_full_buffer(self):
        me = self.me
        me._append("я" * A.BUF_MAX)
        me._on_llm(LLMResult(1, me.buf, " привет мир", 0.9), me.buf_off)
        me._handle("char", " ")
        me._handle("char", "п")
        self.assertEqual(len(me.buf), A.BUF_MAX)
        s = me._llm_suggestion()
        self.assertIsNotNone(s)
        self.assertEqual(s.insert, "ривет мир")

    def test_wrong_layout_resynced_from_field(self):
        me = self.me
        me.caret = SimpleNamespace(is_password=lambda h: False, text_before_caret=lambda n: "for ")
        for ch in "ащк ":
            me._handle("char", ch)
        me._sync_field()
        self.assertEqual(me.buf, "for ")

    def test_sync_with_field_ahead_does_not_double_letters(self):
        me = self.me
        for ch in "у меня во":
            me._handle("char", ch)
        me.exe = "windowsterminal.exe"
        me.caret = SimpleNamespace(is_password=lambda h: False, text_before_caret=lambda n: "у меня воп")
        me._sync_field()
        me._handle("char", "п")  # событие, которое поле уже показало
        self.assertEqual(me.buf, "у меня воп")

    def chat_after_enter(self, before: str, lines: list[str]):
        """Поле-чат: Enter отправил прошлое сообщение, перед полем в чтении стоит текст страницы (before)."""
        me = self.me
        me.exe = "chrome.exe"
        for ch in lines[0]:
            me._handle("char", ch)
        me._handle("enter")
        me.need_check = False
        shown = [""]
        me.caret = SimpleNamespace(is_password=lambda h: False, text_before_caret=lambda n: before + shown[0])
        return me, shown

    def test_new_line_field_ahead_with_page_text_before(self):
        """После Enter поле показывает букву, событие которой ещё в очереди: буква не удваивается, сверка жива."""
        me, shown = self.chat_after_enter("Заголовок страницы\n", ["тест"])
        word = "ghbdtn"
        for i, ch in enumerate(word):
            me._handle("char", ch)
            shown[0] = word[:i + 2]     # поле опережает буфер на одну букву
            me._sync_field()
            self.assertEqual(me.buf.rsplit("\n", 1)[-1], word[:i + 1])
        self.assertTrue(me.sync_ok)
        self.assertEqual(me.sync_miss, 0)

    def test_new_line_field_behind_with_page_text_before(self):
        me, shown = self.chat_after_enter("Заголовок страницы\n", ["тест"])
        word = "ghbdtn"
        for i, ch in enumerate(word):
            me._handle("char", ch)
            shown[0] = word[:i]         # поле отстаёт на одну букву
            me._sync_field()
            self.assertEqual(me.buf.rsplit("\n", 1)[-1], word[:i + 1])
        self.assertEqual(me.sync_miss, 0)

    def test_new_line_wrong_layout_still_resynced(self):
        me, shown = self.chat_after_enter("Заголовок страницы\n", ["тест"])
        for ch in "ащк":
            me._handle("char", ch)
        shown[0] = "for"
        me._sync_field()
        self.assertEqual(me.buf, "Заголовок страницы\nfor")

    def test_merge_drops_letters_whose_events_are_queued(self):
        """Буфер уже испорчен, поле впереди набранного: лишние буквы поля придут событиями, их не берём."""
        self.assertEqual(A.field_merge("ghbbd", "x\nghbdt", 3, "ghbd"), "x\nghbd")
        self.assertEqual(A.field_merge("ghbbd", "x\nghbd", 3, "ghbd"), "x\nghbd")
        self.assertEqual(A.field_merge("zz", "текст поля", 3, "я"), "текст поля")   # одной буквы мало
        self.assertEqual(A.field_merge("ащк", "for", 3, "ащк"), "for")
        # пробел перед лишней буквой тоже ещё в очереди: остался бы, слово закрылось бы двумя пробелами
        self.assertEqual(A.field_merge("слоово", "слово п", 3, "слово"), "слово")
        self.assertEqual(A.field_merge("слоово ", "слово п", 3, "слово "), "слово ")

    def test_reload_after_click_takes_field_and_lagging_char(self):
        me = self.me
        me.need_check = True
        me.caret = SimpleNamespace(is_password=lambda h: False, text_before_caret=lambda n: "Мой клас")
        me._handle("char", "с")
        self.assertTrue(me.pending_reload)
        me._sync_field()
        self.assertEqual(me.buf, "Мой клас")  # символ уже в поле — не дублируем
        me.need_check, me.buf = True, ""
        me.caret = SimpleNamespace(is_password=lambda h: False, text_before_caret=lambda n: "Привет")
        me._handle("char", ",")
        me._handle("char", " ")
        me._sync_field()
        self.assertEqual(me.buf, "Привет, ")  # поле отстаёт на два символа — дописали их

    def test_tab_after_window_change_goes_to_window(self):
        me = self.me
        me.suggestion = Suggestion("ент", "документ", .9, "tri")
        me.history[7] = me.suggestion
        me.fg = -1  # окно сменилось без клика и без нажатий
        with mock.patch.object(A, "send_text") as st, mock.patch.object(A, "send_key") as sk:
            me._handle("accept", W.VK_TAB, 7)
        st.assert_not_called()
        sk.assert_called_once_with(W.VK_TAB, extended=False)

    def test_accept_inserts_what_was_shown(self):
        me = self.me
        me._append("до")
        shown = Suggestion("кумент", "документ", .9, "tri")
        me.history[3] = shown
        me.suggestion = Suggestion("кумент сегодня", "документ", .9, "llm")  # сменилась после нажатия
        with mock.patch.object(A, "send_text") as st:
            me._handle("accept", W.VK_TAB, 3)
        self.assertEqual((st.call_count, st.call_args.args), (1, ("кумент ",)))

    def test_overlay_gets_typed_part_of_word(self):
        me = self.me
        me.overlay = mock.Mock()
        me._append("Сделай доку")
        me._show(Suggestion("мент", "документ", .9, "stem"), 10, 10, 20, 1)
        self.assertEqual(me.overlay.show.call_args.kwargs["prefix"], "доку")
        me._show(Suggestion("шаг", "шаг", .9, "tri", replace=4), 10, 10, 20, 2)  # замена стирает набранное
        self.assertEqual(me.overlay.show.call_args.kwargs["prefix"], "")
        me.cfg.overlay_prefix = False
        me._show(Suggestion("ент", "документ", .9, "stem"), 10, 10, 20, 3)
        self.assertEqual(me.overlay.show.call_args.kwargs["prefix"], "")

    def test_accept_learns_only_finished_words(self):
        me = self.me
        me.cfg.learn = True
        learned = []
        me.predictor = SimpleNamespace(learn_from=learned.append, suggest=lambda t: None)
        me._append("Сделай доку")
        me.suggestion = Suggestion("мент", "документ", .9, "stem", whole_word=False)
        with mock.patch.object(A, "send_text"):
            me._handle("accept")
        self.assertEqual(learned, [])  # основа «документ» — ещё не слово
        me._handle("char", "ы")
        me._handle("char", " ")
        self.assertEqual(learned, ["Сделай документы"])
        learned.clear()
        me.suggestion = Suggestion("и ещё", "", .9, "long")
        with mock.patch.object(A, "send_text"):
            me._handle("accept_word")  # Ctrl+→: «и» без пробела после
        me._handle("char", " ")
        self.assertEqual(learned, ["Сделай документы и"])  # один раз, когда поставил пробел


    def _accept_then(self, steps):
        me = self.me
        me.cfg.learn = True
        log = []
        me.predictor = SimpleNamespace(
            learn_from=lambda t: log.append(("learn", t.split()[-1])) or ("a", "b", t.split()[-1]),
            suggest=lambda *a, **k: None,
            user=SimpleNamespace(unlearn=lambda c2, c1, w: log.append(("unlearn", w))))
        me._append("у слова оконч")
        me.suggestion = Suggestion("ания", "окончания", .9, "tri", whole_word=True)
        with mock.patch.object(A, "send_text"), mock.patch.object(A, "send_key"):
            me._handle("accept")
            for s in steps:
                me._handle(*s)
        return log

    def test_accepted_form_fixed_by_backspace_is_unlearned(self):
        log = self._accept_then([("bs",), ("bs",), ("char", "е"), ("char", " ")])
        self.assertEqual(log, [("learn", "окончания"), ("unlearn", "окончания"), ("learn", "окончание")])

    def test_accepted_word_erased_by_ctrl_backspace_is_unlearned(self):
        log = self._accept_then([("reset", "ctrl-bs")])
        self.assertEqual(log, [("learn", "окончания"), ("unlearn", "окончания")])

    def test_ctrl_backspace_later_keeps_learned_word(self):
        log = self._accept_then([("char", "н"), ("char", "е"), ("reset", "ctrl-bs")])
        self.assertEqual(log, [("learn", "окончания")])  # стёрто уже следующее слово


class HeldKeysTest(unittest.TestCase):
    def test_keys_during_insert_replayed_after(self):
        sh = W.Shared()
        hook = W.Hook(None, sh)
        sh.inserting = True
        kb = W.KBDLLHOOKSTRUCT(vkCode=W.VK_PACKET, scanCode=ord("ж"))
        self.assertTrue(hook._hold(kb, W.VK_PACKET, False))
        kb2 = W.KBDLLHOOKSTRUCT(vkCode=W.VK_BACK, scanCode=14)
        self.assertTrue(hook._hold(kb2, W.VK_BACK, False))
        sent = []
        with mock.patch.object(W, "send_text", lambda s, gap_s=0, extra=0: sent.append(("t", s, extra))), \
                mock.patch.object(W, "send_key", lambda vk, scan=0, ext=False: sent.append(("k", vk))):
            hook.release_held()
        self.assertEqual(sent, [("t", "ж", W.REPLAY), ("k", W.VK_BACK)])
        self.assertFalse(sh.inserting)
        self.assertFalse(hook._hold(kb, W.VK_PACKET, False))  # вставка кончилась — не откладываем


class CtrlDuringInsertTest(unittest.TestCase):
    """Ctrl+→: на время вставки Ctrl снимаем (с ним часть программ не вставляет символы), потом возвращаем."""

    def setUp(self):
        self.sh = W.Shared()
        self.hook = W.Hook(None, self.sh)
        self.ev = []

    def _run(self, down, between=None):
        with mock.patch.object(W, "_down", lambda vk: vk in down), \
                mock.patch.object(W, "key_event", lambda vk, up, extended=False: self.ev.append((vk, up))), \
                mock.patch.object(W.time, "sleep", lambda s: None):
            held = self.hook.release_ctrl()
            if between:
                between()
            self.hook.restore_ctrl(held)
        return held

    def test_released_and_pressed_back(self):
        held = self._run({W.VK_LCONTROL})
        self.assertEqual(held, [W.VK_LCONTROL])
        self.assertEqual(self.ev, [(W.VK_LCONTROL, True), (W.VK_LCONTROL, False)])

    def test_not_pressed_back_if_human_released_it(self):
        self._run({W.VK_LCONTROL}, between=lambda: setattr(self.sh, "ctrl_up_seen", True))
        self.assertEqual(self.ev, [(W.VK_LCONTROL, True)])  # без возврата: Ctrl не залипнет

    def test_released_again_if_human_let_go_while_pressing_back(self):
        # отпустили ровно в момент возврата: после нажатия ещё раз снимаем
        with mock.patch.object(W, "_down", lambda vk: vk == W.VK_RCONTROL), \
                mock.patch.object(W, "key_event",
                                  lambda vk, up, extended=False: (self.ev.append((vk, up)),
                                                                  setattr(self.sh, "ctrl_up_seen", True) if not up else None)), \
                mock.patch.object(W.time, "sleep", lambda s: None):
            self.hook.restore_ctrl(self.hook.release_ctrl())
        self.assertEqual(self.ev, [(W.VK_RCONTROL, True), (W.VK_RCONTROL, False), (W.VK_RCONTROL, True)])

    def test_nothing_held_nothing_sent(self):
        self.assertEqual(self._run(set()), [])
        self.assertEqual(self.ev, [])

    def test_hook_marks_human_ctrl_up(self):
        kb = W.KBDLLHOOKSTRUCT(vkCode=W.VK_LCONTROL)
        self.sh.ctrl_up_seen = False
        self.hook._handle_key(kb, W.WM_KEYUP)
        self.assertTrue(self.sh.ctrl_up_seen)

    def test_word_accept_wraps_insert_in_ctrl_release(self):
        from tests.test_app_usage import make_app
        with tempfile.TemporaryDirectory() as d:
            me = make_app(Path(d))
            me._handle("char", "x")  # фиксирует активное окно
            me._reset_buf()
            order = []
            me.hook = SimpleNamespace(release_held=lambda force=False: None,
                                      release_ctrl=lambda: order.append("up") or [W.VK_LCONTROL],
                                      restore_ctrl=lambda held: order.append(("down", held)))
            me._append("и")
            me.suggestion = Suggestion("и ещё", "", .9, "long")
            with mock.patch.object(A, "send_text", lambda t, **k: order.append("text")):
                me._handle("accept_word")
            self.assertEqual(order, ["up", "text", ("down", [W.VK_LCONTROL])])
            order.clear()
            me.suggestion = Suggestion("слово", "", .9, "tri")
            with mock.patch.object(A, "send_text", lambda t, **k: order.append("text")):
                me._handle("accept")  # Tab: Ctrl не трогаем
            self.assertEqual(order[0], "text")


class LLMBackoffTest(unittest.TestCase):
    def test_no_restart_right_after_crash(self):
        llm = L.LLM("нет.gguf")
        llm._failed("сервер завершился")
        with mock.patch.object(L.subprocess, "Popen", side_effect=AssertionError("перезапуск")):
            llm.start()
        self.assertGreater(llm.retry_at, time.time() + 10)
        self.assertEqual(llm.fails, 1)

    def test_ready_ignored_after_stop(self):
        llm = L.LLM("нет.gguf")
        old = SimpleNamespace(poll=lambda: None)
        llm.proc = None  # выгрузили, пока ждали /health
        llm._wait_ready(old)
        self.assertFalse(llm.ready)


class BaseModelFileTest(unittest.TestCase):
    def test_atomic_save_and_corrupt_file_starts_trainer(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "base_model.pkl"
            m = BaseModel.train(["раз два три"] * 3)
            m.save(path)
            self.assertFalse(path.with_suffix(".tmp").exists())
            self.assertEqual(BaseModel.load(path).uni, m.uni)
            path.write_bytes(b"\x80\x05oborvano")
            me = A.App.__new__(A.App)
            me.trainer = mock.Mock(apply_pending=lambda: False)
            with mock.patch.object(A.C, "BASE_MODEL", path):
                # битая модель: до готовности работает пустая, переобучение идёт в отдельном процессе
                self.assertEqual(me._load_base().uni, {})
            me.trainer.start.assert_called_once_with("first")


if __name__ == "__main__":
    unittest.main()
