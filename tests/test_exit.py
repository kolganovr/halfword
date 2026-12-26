"""Выход из трея: обычный и при зависшем главном потоке (T-168)."""
import queue
import subprocess
import sys
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from halfword import app as A

HUNG = """
import queue, threading, time
from types import SimpleNamespace
from halfword import app as A
A.EXIT_WAIT_S = 0.3
me = A.App.__new__(A.App)
me.cmds, me.tray, me.trainer = queue.Queue(), None, SimpleNamespace(cancel=lambda: None)
me.root = SimpleNamespace(quit=lambda: None)
me._stopping, me._stopped = threading.Event(), threading.Event()
threading.Thread(target=me._request_exit).start()
time.sleep(60)
"""


class ExitTests(unittest.TestCase):
    def app(self):
        me = A.App.__new__(A.App)
        me.cmds, me.tray = queue.Queue(), SimpleNamespace(visible=True)
        me.trainer = SimpleNamespace(cancel=mock.Mock())
        me.root = SimpleNamespace(quit=mock.Mock())
        me._stopping, me._stopped = threading.Event(), threading.Event()
        return me

    def test_normal_exit_is_not_forced(self):
        me = self.app()
        me._stopping.set()
        me._stopped.set()
        with mock.patch.object(A.os, "_exit") as kill:
            me._exit_guard()
        kill.assert_not_called()

    def test_hang_before_and_during_shutdown_is_forced(self):
        for started in (False, True):
            me = self.app()
            if started:
                me._stopping.set()
            with mock.patch.object(A.os, "_exit") as kill, mock.patch.object(A, "EXIT_WAIT_S", 0.05), \
                    mock.patch.object(A, "SHUTDOWN_WAIT_S", 0.05), self.assertLogs(A.log, "ERROR"):
                me._exit_guard()
            kill.assert_called_once_with(1)
            me.trainer.cancel.assert_called_once()
            self.assertFalse(me.tray.visible)

    def test_forced_exit_survives_stuck_cleanup(self):
        """Главный поток завис с замком обучения: остановка обучения ждёт тот же замок, выход её не ждёт."""
        me = self.app()
        lock = threading.Event()
        me.trainer.cancel = lambda: lock.wait(30)
        with mock.patch.object(A.os, "_exit") as kill, mock.patch.object(A, "EXIT_WAIT_S", 0.05), \
                mock.patch.object(A, "EXIT_CLEAN_S", 0.1, create=True), self.assertLogs(A.log, "ERROR"):
            t = threading.Thread(target=me._exit_guard, daemon=True)
            t.start()
            t.join(3)
            killed = kill.call_count
            lock.set()      # поток закончить под подменой os._exit
            t.join(3)
        self.assertEqual(killed, 1)

    def test_hung_process_really_exits(self):
        r = subprocess.run([sys.executable, "-X", "utf8", "-c", HUNG], cwd=Path(__file__).resolve().parents[1],
                           timeout=40, capture_output=True)
        self.assertEqual(r.returncode, 1)


if __name__ == "__main__":
    unittest.main()
