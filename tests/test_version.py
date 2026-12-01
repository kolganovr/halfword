import unittest
from unittest import mock

from halfword import version as V


class VersionTest(unittest.TestCase):
    def test_label(self):
        self.assertEqual(V.label({"commit": "5900734", "date": "2026-11-27", "dirty": False, "code": "abc1234"}),
                         "27.11 · 5900734")
        self.assertEqual(V.label({"commit": "5900734", "date": "2026-11-27", "dirty": True, "code": "abc1234"}),
                         "27.11 · 5900734+правки")
        self.assertEqual(V.label({"commit": None, "date": None, "dirty": False, "code": "abc1234"}), "код abc1234")

    def test_running_has_code(self):
        self.assertEqual(len(V.RUNNING["code"]), 7)
        self.assertIn(V.RUNNING["source"], ("git", "build", "none"))

    def test_stale_when_code_on_disk_changes(self):
        with mock.patch.object(V._disk, "code_now", return_value=V.RUNNING["code"]):
            self.assertFalse(V.status()["stale"])
        with mock.patch.object(V._disk, "code_now", return_value="0000000"):
            st = V.status()
        self.assertTrue(st["stale"])
        self.assertEqual(st["disk_code"], "0000000")

    def test_build_file_without_git(self):
        with mock.patch.object(V, "REPO", V.PKG / "нет_такой_папки"), \
                mock.patch.object(V.Path, "read_text", return_value='{"commit": "eb6925d", "date": "2026-11-20"}'):
            info = V.read()
        self.assertEqual((info["commit"], info["source"]), ("eb6925d", "build"))
