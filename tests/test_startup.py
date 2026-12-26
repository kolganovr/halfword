"""Установка и первый запуск (T-190): окна в .venv, окно вместо тихого падения, ярлыки, порядок загрузки моделей."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from halfword import app as A
from halfword import startup as ST
from halfword import updater as U

ROOT = Path(__file__).resolve().parents[1]


class TclTest(unittest.TestCase):
    def test_broken_library_path_is_fixed(self):
        """Tcl не находит init.tcl (так ведёт себя .venv на Python 3.13.0): fix_tcl показывает папку основного Python."""
        code = ("from halfword import startup as s; import os;"
                "assert s._tcl_ok(); assert s.fix_tcl(); assert not s._tcl_ok();"
                "import tkinter; tkinter.Tk().destroy(); print('ok', os.environ['TCL_LIBRARY'])")
        with tempfile.TemporaryDirectory() as d:
            env = {**os.environ, "TCL_LIBRARY": d, "TK_LIBRARY": d}
            r = subprocess.run([sys.executable, "-X", "utf8", "-c", code], cwd=ROOT, env=env, capture_output=True,
                               text=True, encoding="utf-8", errors="replace")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(r.stdout.startswith("ok"))

    def test_no_tcl_at_all_says_what_to_do(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(ST, "_tcl_ok", lambda: "Can't find init.tcl"), \
                mock.patch.object(sys, "base_prefix", d):
            before = os.environ.get("TCL_LIBRARY")
            self.assertFalse(ST.fix_tcl())
            self.assertEqual(os.environ.get("TCL_LIBRARY"), before)
            text = ST.check()
        self.assertIn("init.tcl", text)
        self.assertIn("install.bat", text)

    def test_missing_library(self):
        with mock.patch.dict(sys.modules, {"pystray": None}):
            self.assertIn("pystray", ST.check())

    def test_ok(self):
        self.assertEqual(ST.check(), "")


class ShortcutTest(unittest.TestCase):
    def test_letters_outside_codepage(self):
        """Кириллица, пробел и буквы, которых нет ни в одной однобайтовой кодовой странице сразу."""
        with tempfile.TemporaryDirectory() as d:
            repo = Path(d) / "Мои программы ąあ" / "halfword"
            exe = repo / ".venv" / "Scripts" / "pythonw.exe"
            exe.parent.mkdir(parents=True)
            exe.write_bytes(b"")
            lnk = ST.shortcut(str(Path(d) / "Рабочий стол"), repo=repo, target=exe)
            self.assertEqual(lnk.name, "Halfword.lnk")
            from comtypes import GUID, CoCreateInstance
            from comtypes.persist import IPersistFile
            from comtypes.shelllink import IShellLinkW
            link = CoCreateInstance(GUID("{00021401-0000-0000-C000-000000000046}"), interface=IShellLinkW)
            link.QueryInterface(IPersistFile).Load(str(lnk), 0)
            self.assertTrue(os.path.samefile(link.GetPath(0), exe))
            self.assertTrue(os.path.samefile(link.GetWorkingDirectory(), repo))
            self.assertEqual(link.GetArguments(), "-X utf8 -m halfword run")

    def test_known_folders(self):
        self.assertTrue(ST.folder("desktop").is_dir())
        self.assertEqual(ST.folder("startup").name, "Startup")


class CrashWindowTest(unittest.TestCase):
    def run_main(self, first=True, stderr=None, fail=None, log_fail=None):
        shown = []

        def app():
            if fail:
                raise fail
            return SimpleNamespace(run=lambda: None)
        A.single_instance.handle = None
        with mock.patch.object(A, "setup_logging", side_effect=log_fail), mock.patch.object(A, "set_dpi_aware"), \
                mock.patch.object(A, "single_instance", mock.Mock(return_value=first, handle=None)), \
                mock.patch.object(A.startup, "fix_tcl"), mock.patch.object(A, "App", app), \
                mock.patch.object(A.log, "exception"), mock.patch.object(sys, "stderr", stderr), \
                mock.patch.object(ST, "message", lambda text, error=True: shown.append((text, error))):
            try:
                A.main()
                err = None
            except Exception as e:  # noqa: BLE001
                err = e
        return shown, err

    def test_crash_shows_reason_and_log(self):
        shown, err = self.run_main(fail=RuntimeError("нет init.tcl"))
        self.assertIsInstance(err, RuntimeError)  # код выхода остаётся ненулевым: по нему откатывает relaunch
        self.assertIn("нет init.tcl", shown[0][0])
        self.assertIn("halfword.log", shown[0][0])

    def test_data_folder_not_writable(self):
        shown, err = self.run_main(log_fail=PermissionError("отказано в доступе"))
        self.assertIsInstance(err, PermissionError)
        self.assertIn("Перенесите папку", shown[0][0])

    def test_console_has_no_window(self):
        self.assertEqual(self.run_main(stderr=mock.Mock(), fail=RuntimeError("x"))[0], [])

    def test_pythonw_with_inherited_streams(self):
        with mock.patch.object(sys, "executable", r"C:\x\.venv\Scripts\pythonw.exe"):
            self.assertEqual(len(self.run_main(stderr=mock.Mock(), fail=RuntimeError("x"))[0]), 1)

    def test_second_start_says_already_running(self):
        shown, err = self.run_main(first=False)
        self.assertIsNone(err)
        self.assertIn("уже работает", shown[0][0])
        self.assertFalse(shown[0][1])

    def test_quiet_after_update(self):
        """Окно держало бы упавший процесс, и relaunch не увидел бы падения и не откатил версию."""
        with mock.patch.object(U.subprocess, "Popen") as popen:
            U._start_app()
        self.assertEqual(popen.call_args.kwargs["env"]["HALFWORD_QUIET"], "1")
        box = mock.Mock()
        with mock.patch.dict(os.environ, {"HALFWORD_QUIET": "1"}), \
                mock.patch.object(ST.ctypes, "windll", SimpleNamespace(user32=SimpleNamespace(MessageBoxW=box))):
            ST.message("x")
            box.assert_not_called()
            os.environ.pop("HALFWORD_QUIET")
            ST.message("x")
            box.assert_called_once()


class ModelsFirstTest(unittest.TestCase):
    def app(self, pub, lm, due=True):
        me = A.App.__new__(A.App)
        me.updater = SimpleNamespace(busy="", due=lambda: due, state={}, save=lambda: None, need_pub=lambda: pub,
                                     need_lm=lambda: lm, check="check", fetch_pub="pub", fetch_lm="lm")
        me.cfg = SimpleNamespace(auto_update=False, pub_fallback=True)
        me.ran, me.told = [], []
        me._bg = lambda work, done=None, fail=None: me.ran.append(work)
        me._notify = me.told.append
        me._sync_pub = me._refresh_tray = lambda: None
        return me

    def test_models_before_version_check(self):
        for pub, lm, want in ((True, True, "pub"), (False, True, "lm"), (False, False, "check")):
            me = self.app(pub, lm)
            me._update_tick()
            self.assertEqual(me.ran, [want])

    def test_told_once_and_next_step_without_pause(self):
        me = self.app(True, True)
        me._update_tick()
        me._update_tick()
        self.assertEqual(len(me.told), 1)
        me._on_pub_fail("нет связи")
        me._on_pub_fail("нет связи")
        self.assertEqual(len(me.told), 2)
        me._update_at = 1e12
        me._on_pub_ready("pub.hwc")
        self.assertEqual(me._update_at, 0.0)
        self.assertTrue(me.cfg.pub_fallback)  # у новой установки уже включена: не выключаем
        self.assertEqual(len(me.told), 3)


class InstallBatTest(unittest.TestCase):
    def test_steps_and_answers(self):
        bat = (ROOT / "install.bat").read_text(encoding="utf-8")
        order = ["-m venv", "-r requirements.txt", "halfword check || goto :broken", "halfword models", "halfword setup",
                 "halfword shortcut desktop", "halfword shortcut startup", "halfword run", ":no_python", ":broken", ":fail"]
        pos = [bat.find(x if not x.startswith(":") else "\n" + x) for x in order]
        self.assertTrue(all(p > 0 for p in pos), dict(zip(order, pos)))
        self.assertEqual(pos, sorted(pos))
        self.assertIn("winget install", bat[pos[8]:])


if __name__ == "__main__":
    unittest.main()
