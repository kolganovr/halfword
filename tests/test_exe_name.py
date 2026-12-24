"""Программа, обновившаяся на ходу (файл стал app.exe.old), остаётся той же программой."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from halfword import config as C
from halfword import winhook as W


class RenamedExeCase(unittest.TestCase):
    def test_running_process_renamed(self):
        # Настоящий процесс: Windows отдаёт новое имя файла, пока программу не перезапустят
        import ctypes
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            exe = Path(tmp) / "Demo.exe"
            shutil.copy(Path(os.environ["SystemRoot"]) / "System32" / "ping.exe", exe)
            p = subprocess.Popen([str(exe), "-n", "30", "127.0.0.1"], stdout=subprocess.DEVNULL,
                                 creationflags=subprocess.CREATE_NO_WINDOW)
            try:
                def pid_of(_hwnd, out):
                    ctypes.cast(out, ctypes.POINTER(ctypes.c_ulong))[0] = p.pid
                    return 1
                with mock.patch.object(W, "user32", mock.Mock(GetWindowThreadProcessId=pid_of)):
                    self.assertEqual(W.process_name(1), "demo.exe")
                    exe.rename(Path(tmp) / "Demo.exe.old")
                    self.assertEqual(W.process_name(1), "demo.exe")
            finally:
                p.kill()
                p.wait()
                time.sleep(0.1)

    def test_names(self):
        for name, want in {"App.exe.old": "app.exe", "app.exe.old2": "app.exe", "app.exe~": "app.exe",
                           "app.exe_1700000000": "app.exe", " App.EXE ": "app.exe", "app.old.exe": "app.old.exe",
                           "setup.exe.exe": "setup.exe.exe", "my.exec.exe": "my.exec.exe", "app": "app", "": ""}.items():
            self.assertEqual(C.base_exe(name), want, name)

    def test_ban_saved_under_the_temporary_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / "config.json"
            f.write_text(json.dumps({"blacklist": ["app.exe.old", "app.exe", "b.exe"]}), encoding="utf-8")
            with mock.patch.object(C, "DATA_DIR", Path(tmp)), mock.patch.object(C, "CONFIG_FILE", f):
                self.assertEqual(C.Config.load().blacklist, ["app.exe", "b.exe"])


if __name__ == "__main__":
    unittest.main()
