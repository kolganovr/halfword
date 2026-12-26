"""Главный цикл: шаг 8 мс, пока печатают, до 100 мс в простое; событие из потока будит цикл сразу."""
import threading
import time
import unittest
from types import SimpleNamespace
from unittest import mock

from halfword import app as A


def stub_app(root):
    me = A.App.__new__(A.App)
    me._wake = threading.Event()
    me.events = A.WakeQueue(me._wake)
    me.cmds = A.WakeQueue(me._wake)
    me.root = root
    me.shared = SimpleNamespace(handling_seq=0, gated=False, gate_seq=0, visible=False)
    me.llm = SimpleNamespace(running=True, cancel=lambda: None, ready=False)
    me.llm_was_ready = False
    me.power_checked = me.last_save = 1e18
    me.tray = None
    me.exe = ""
    me._tick = lambda: None
    me._show_now = lambda: None
    me.handled = []
    me._handle = lambda kind, *a: me.handled.append(kind) or False
    me.cfg = SimpleNamespace(llm_delay_ms=0, llm_pause_ms=0)
    return me


class FakeRoot:
    def __init__(self):
        self.after_calls = []
        self.polls = 0  # сколько раз поставлен следующий круг цикла

    def after(self, ms, fn, *a):
        self.after_calls.append(ms)
        self.polls += getattr(fn, "__name__", "") == "_poll"
        return f"job{len(self.after_calls)}"

    def after_cancel(self, job):
        pass


class ScheduleTest(unittest.TestCase):
    def test_poll_delay_steps(self):
        self.assertEqual([A.poll_delay(s) for s in (0, 1.9, 2.5, 4.9, 6, 14, 15, 600)],
                         [8, 8, 25, 25, 50, 50, 100, 100])

    def test_step_follows_activity(self):
        root = FakeRoot()
        me = stub_app(root)
        me.events.put((1, "char", "a"))
        me._poll()
        self.assertEqual(root.after_calls[-1], 8)        # только что нажали
        me._activity = time.monotonic() - 3
        me._poll()
        self.assertEqual(root.after_calls[-1], 25)
        me._activity = time.monotonic() - 60
        me._poll()
        self.assertEqual(root.after_calls[-1], 100)      # простой
        me.cmds.put(lambda: None)                         # команда панели/потока — не нажатие: шаг не сбрасывает
        me._poll()
        self.assertEqual(root.after_calls[-1], 100)
        me.events.put((2, "char", "b"))
        me._poll()
        self.assertEqual((root.after_calls[-1], me.handled), (8, ["char", "char"]))

    def test_queue_put_sets_wake_flag(self):
        ev = threading.Event()
        q = A.WakeQueue(ev)
        q.put(1)
        self.assertTrue(ev.is_set())
        self.assertEqual(q.get_nowait(), 1)


class SurviveErrorTest(unittest.TestCase):
    """Ошибка внутри круга не останавливает цикл: иначе программа висит до перезапуска (T-168)."""

    def saving_app(self, **save):
        root = FakeRoot()
        me = stub_app(root)
        user = SimpleNamespace(dirty=True, decay=lambda now: None, save=mock.Mock(**save))
        me.predictor = SimpleNamespace(user=user)
        me.stats = SimpleNamespace(dirty=True, save=mock.Mock())
        me.usage = SimpleNamespace(flush=mock.Mock(), cur=None)
        me.last_save = 0
        return me, root

    def test_no_memory_on_autosave_keeps_loop_running(self):
        me, root = self.saving_app(side_effect=MemoryError())
        with self.assertLogs(A.log, "ERROR") as logs:
            me._poll()
        self.assertEqual(root.polls, 1)                  # следующий круг поставлен
        self.assertIn("MemoryError", logs.output[0])
        me.stats.save.assert_called_once()               # остальное сохраняется и без модели
        me.usage.flush.assert_called_once()
        self.assertTrue(me.predictor.user.dirty)
        me.events.put((1, "char", "a"))
        with mock.patch.object(me, "_log_error") as err:
            me._poll()
        err.assert_not_called()
        self.assertEqual((me.handled, root.polls), (["char"], 2))
        me.predictor.user.save.assert_called_once()      # повтор не каждый круг, а через SAVE_EVERY_S
        me.last_save = 0
        me.predictor.user.save.side_effect = None
        me._poll()
        self.assertEqual(me.predictor.user.save.call_count, 2)

    def test_disk_error_text_is_logged(self):
        me, root = self.saving_app(side_effect=OSError(28, "No space left on device"))
        with self.assertLogs(A.log, "ERROR") as logs:
            me._poll()
        self.assertIn("No space left", logs.output[0])

    def test_failed_event_does_not_stop_next_ones(self):
        root = FakeRoot()
        me = stub_app(root)
        handled = []

        def handle(kind, ch):
            if ch == "a":
                raise KeyError("сек" + "рет")
            handled.append(ch)

        me._handle = handle
        me.events.put((1, "char", "a"))
        me.events.put((2, "char", "b"))
        with self.assertLogs(A.log, "ERROR") as logs:
            me._poll()
            me._poll()
        self.assertEqual((handled, root.polls), (["b"], 2))
        self.assertIn("KeyError", logs.output[0])
        self.assertNotIn("секрет", logs.output[0])        # текст ошибки может быть набранным словом

    def test_repeating_error_is_logged_once(self):
        root = FakeRoot()
        me = stub_app(root)
        me._tick = mock.Mock(side_effect=ValueError())
        with self.assertLogs(A.log, "ERROR") as logs:
            for _ in range(5):
                me._poll()
        self.assertEqual((len(logs.output), root.polls), (1, 5))


class WakeTkTest(unittest.TestCase):
    """С настоящим tk (корень скрыт): цикл спит 100 мс, событие из чужого потока обрабатывается сразу."""

    def setUp(self):
        import tkinter as tk
        try:
            self.root = tk.Tk()
        except tk.TclError as e:
            self.skipTest(f"tk недоступен: {e}")
        self.root.withdraw()
        self.addCleanup(self.root.destroy)

    def test_event_from_thread_wakes_idle_loop(self):
        me = stub_app(self.root)
        me._activity = time.monotonic() - 600
        self.root.bind("<<HalfwordWake>>", me._wake_poll)
        me._poll()
        self.assertEqual(me._poll_ms, 100)
        me._poll_job = self.root.after(10_000, me._poll)  # следующий круг «нескоро»: успеть может только будильник
        threading.Thread(target=me._waker, daemon=True).start()
        t0 = time.monotonic()
        threading.Timer(0.05, lambda: me.events.put((1, "char", "x"))).start()
        while not me.handled and time.monotonic() - t0 < 2:
            self.root.update()
            time.sleep(0.001)
        self.assertEqual(me.handled, ["char"])
        # без будильника ждали бы 10 с; запас 0.3 с: на загруженном ноутбуке (весь набор тестов, Halfword рядом)
        # круг tk опаздывал на 10-20 мс сверх прежних 0.08 и тест падал через раз, не находя ошибки
        self.assertLess(time.monotonic() - t0, 0.05 + 0.3)
        self.assertEqual(me._poll_ms, 8)


if __name__ == "__main__":
    unittest.main()
