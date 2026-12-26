"""Скачивание моделей и откаты обновления (T-136, аудит 06.12): сверка sha256 в обеих ветках загрузки,
откат при падении новой версии, автообновление не ставит упавший коммит, первое включение общей модели."""
import hashlib
import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from halfword import app as A
from halfword import setup_llm as S
from halfword import updater as U

DATA = b"halfword test model " * 50


def sha(b):
    return hashlib.sha256(b).hexdigest()


class FetchTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.d = Path(self.tmp.name)
        self.src = self.d / "src.bin"
        self.src.write_bytes(DATA)
        self.url = self.src.as_uri()
        self.up = U.Updater(lambda: None, repo=self.d, state_file=self.d / "update.json", pip=False)

    def curl(self, payload):
        """curl.exe, который «скачивает» payload в .part."""
        return lambda url, part, *a: part.write_bytes(payload)

    def no_python(self, *a, **k):
        raise IOError("сертификат не прошёл")

    def test_pub_python_branch_checks_sha(self):
        dest = self.d / "pub.hwc"
        with mock.patch.object(U, "PUB_FILE", (self.url, sha(b"other"), len(DATA))):
            with self.assertRaises(U.UpdateError):
                self.up.fetch_pub(dest)
        self.assertFalse(dest.exists())
        self.assertFalse(dest.with_name(dest.name + ".part").exists())
        with mock.patch.object(U, "PUB_FILE", (self.url, sha(DATA), len(DATA))):
            self.assertEqual(self.up.fetch_pub(dest), dest)
        self.assertEqual(dest.read_bytes(), DATA)

    def test_pub_curl_branch_checks_sha(self):
        dest = self.d / "pub.hwc"
        with mock.patch.object(U, "PUB_FILE", (self.url, sha(DATA), len(DATA))), \
                mock.patch.object(S, "_fetch_py", self.no_python):
            bad = DATA[:-1] + b"X"  # тот же размер, другое содержимое
            with mock.patch.object(S, "_fetch_curl", self.curl(bad)), self.assertRaises(U.UpdateError):
                self.up.fetch_pub(dest)
            self.assertFalse(dest.exists())
            self.assertFalse(dest.with_name(dest.name + ".part").exists())
            self.assertGreater(self.up.state["pub_failed_at"], time.time() - 60)  # файл не тот: снова через сутки
            with mock.patch.object(S, "_fetch_curl", self.curl(DATA)):
                self.up.fetch_pub(dest)
        self.assertEqual(dest.read_bytes(), DATA)

    def test_no_link_retries_in_ten_minutes(self):
        self.up.cfg_get = lambda: SimpleNamespace(pub_model="", update_pub=True)
        with mock.patch.object(U, "PUB_FILE", ("http://127.0.0.1:9/x", sha(DATA), len(DATA))), \
                mock.patch.object(S, "RETRY_PAUSE_S", 0), mock.patch.object(U.C, "PUB_SMALL", self.d / "pub.hwc"):
            with self.assertRaises(U.UpdateError):
                self.up.fetch_pub()
            self.assertFalse(self.up.need_pub())
            self.up.state["pub_failed_at"] -= U.NET_RETRY_S
            self.assertTrue(self.up.need_pub())

    def test_lm_both_branches_check_sha(self):
        home = self.d / "home"
        files = [(self.url, sha(b"other"), len(DATA), "hwlm.dll")]
        with mock.patch.object(U, "LM_FILES", files), self.assertRaises(U.UpdateError):
            self.up.fetch_lm(home)
        self.assertFalse((home / "hwlm.dll").exists())
        files = [(self.url, sha(DATA), len(DATA), "hwlm.dll")]
        with mock.patch.object(U, "LM_FILES", files), mock.patch.object(S, "_fetch_py", self.no_python):
            with mock.patch.object(S, "_fetch_curl", self.curl(DATA[:-1] + b"X")), self.assertRaises(U.UpdateError):
                self.up.fetch_lm(home)
            self.assertFalse((home / "hwlm.dll").exists())
            self.assertFalse((home / "hwlm.dll.part").exists())
            with mock.patch.object(S, "_fetch_curl", self.curl(DATA)):
                self.up.fetch_lm(home)
        self.assertEqual((home / "hwlm.dll").read_bytes(), DATA)


class RelaunchTest(unittest.TestCase):
    def run_relaunch(self, code):
        with tempfile.TemporaryDirectory() as d:
            state = Path(d) / "update.json"
            state.write_text(json.dumps({"prev": "a" * 40, "pending": "b" * 40, "req_before": None}), encoding="utf-8")
            started, rolled = [], []
            proc = SimpleNamespace(poll=lambda: code)
            with mock.patch.object(U, "_start_app", lambda open_panel=False: started.append(open_panel) or proc), \
                    mock.patch.object(U.Updater, "rollback", lambda self, prev, req: rolled.append(prev)), \
                    mock.patch.object(U, "VERIFY_S", 0.2), mock.patch("halfword.app.setup_logging", lambda: None):
                U.relaunch(0, verify=True, state_file=state)
            return started, rolled, json.loads(state.read_text(encoding="utf-8"))

    def test_crash_rolls_back_and_starts_old(self):
        started, rolled, st = self.run_relaunch(3)
        self.assertEqual(rolled, ["a" * 40])
        self.assertEqual(len(started), 2)  # новая упала — запущена прежняя
        self.assertIsNone(st["pending"])
        self.assertIn("упала", st["error"])

    def test_running_new_version_kept(self):
        started, rolled, st = self.run_relaunch(None)
        self.assertEqual((rolled, len(started)), ([], 1))
        self.assertEqual(st["pending"], "b" * 40)


class AppUpdateTest(unittest.TestCase):
    def app(self, state):
        me = A.App.__new__(A.App)
        me.updater = SimpleNamespace(busy="", due=lambda: False, state=state, save=lambda: None,
                                     need_pub=lambda: False, need_lm=lambda: False)
        me.cfg = SimpleNamespace(auto_update=True, pub_fallback=False)
        me._activity = time.monotonic() - 10 ** 6
        me.trainer = SimpleNamespace(state={"running": False})
        me.llm_installing = False
        me.applied, me.toggled, me.told = [], [], []
        me._update_apply = lambda manual=True: me.applied.append(manual)
        me._toggle_pub = lambda: me.toggled.append(1)
        me._notify = lambda text: me.told.append(text)
        me._sync_pub = me._refresh_tray = lambda: None
        return me

    def test_auto_update_skips_failed_commit(self):
        me = self.app({"available": {"full": "c1"}, "failed": "c1"})
        me._update_tick()
        self.assertEqual(me.applied, [])
        me.updater.state["available"] = {"full": "c2"}  # вышла следующая версия — ставим
        me._update_tick()
        self.assertEqual(me.applied, [False])

    def test_pub_enabled_once(self):
        me = self.app({})
        me._on_pub_ready(Path("pub.hwc"))
        self.assertEqual(len(me.toggled), 1)
        self.assertEqual(len(me.told), 1)
        self.assertTrue(me.updater.state["pub_enabled_once"])
        me._on_pub_ready(Path("pub.hwc"))  # человек выключил после первого раза — не включаем снова
        self.assertEqual(len(me.toggled), 1)


if __name__ == "__main__":
    unittest.main()
