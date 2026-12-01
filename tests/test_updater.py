"""Обновление из git (T-088): расписание, проверка, fast-forward, откат, рабочая копия разработчика, ZIP."""
import os
import shutil
import subprocess
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from halfword import config as C
from halfword import updater as U

GIT = shutil.which("git")


def git(repo, *args):
    r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, encoding="utf-8")
    if r.returncode:
        raise RuntimeError(r.stderr)
    return r.stdout.strip()


class DueTest(unittest.TestCase):
    def test_slot_today_after_hour(self):
        now = datetime(2026, 12, 1, 13, 5)
        self.assertEqual(U.last_slot(now, 12), datetime(2026, 12, 1, 12, 0))

    def test_slot_yesterday_before_hour(self):
        now = datetime(2026, 12, 1, 9, 0)
        self.assertEqual(U.last_slot(now, 12), datetime(2026, 11, 30, 12, 0))

    def test_due(self):
        now = datetime(2026, 12, 1, 12, 30)
        self.assertTrue(U.check_due(now, 0, 12))                                            # ни разу не проверяли
        self.assertTrue(U.check_due(now, datetime(2026, 12, 1, 11, 59).timestamp(), 12))   # до 12:00
        self.assertFalse(U.check_due(now, datetime(2026, 12, 1, 12, 1).timestamp(), 12))   # уже сегодня после 12
        # ноутбук был выключен в 12:00 — утром следующего дня проверяем сразу
        self.assertTrue(U.check_due(datetime(2026, 12, 2, 8, 0), datetime(2026, 11, 30, 12, 1).timestamp(), 12))
        self.assertFalse(U.check_due(datetime(2026, 12, 2, 8, 0), datetime(2026, 12, 1, 12, 1).timestamp(), 12))


@unittest.skipUnless(GIT, "нужен git")
class GitUpdateTest(unittest.TestCase):
    """origin — голый репозиторий с ветками main и stable; dev — «разработчик», user — установка пользователя."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.origin = self.tmp / "origin.git"
        self.dev = self.tmp / "dev"
        git(self.tmp, "init", "-q", "--bare", "-b", "main", str(self.origin))
        git(self.tmp, "init", "-q", "-b", "main", str(self.dev))
        for k, v in (("user.email", "t@example.com"), ("user.name", "t")):
            git(self.dev, "config", k, v)
        self.commit("halfword/__init__.py", "v = 1\n", "first")
        self.write(self.dev / "requirements.txt", "comtypes\n")
        self.write(self.dev / ".gitignore", "data/\n.venv/\n")
        git(self.dev, "add", "-A")
        git(self.dev, "commit", "-q", "-m", "files")
        git(self.dev, "remote", "add", "origin", str(self.origin))
        git(self.dev, "push", "-q", "origin", "main", "main:stable")
        self.user = self.tmp / "user"
        git(self.tmp, "clone", "-q", str(self.origin), str(self.user))
        (self.user / "data").mkdir()
        self.write(self.user / "data" / "user_model.json", "{}")  # личные данные: обновление не трогает
        self.cfg = C.Config()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    @staticmethod
    def write(p, text):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")

    def commit(self, path, text, msg):
        self.write(self.dev / path, text)
        git(self.dev, "add", "-A")
        git(self.dev, "commit", "-q", "-m", msg)

    def release(self):
        git(self.dev, "push", "-q", "origin", "main", "main:stable")

    def up(self, repo=None, smoke=()):
        return U.Updater(lambda: self.cfg, repo=repo or self.user, state_file=self.tmp / "update.json", smoke=smoke, pip=False)

    def head(self, repo=None):
        return git(repo or self.user, "rev-parse", "HEAD")

    def test_none_when_up_to_date(self):
        st = self.up().check()
        self.assertIsNone(st["available"])
        self.assertIsNone(st["error"])
        self.assertGreater(st["last_check"], 0)

    def test_main_push_does_not_reach_user(self):
        self.commit("halfword/__init__.py", "v = 2\n", "wip")
        git(self.dev, "push", "-q", "origin", "main")  # только main, stable не двигали
        self.assertIsNone(self.up().check()["available"])

    def test_available_and_apply_ff_with_deleted_file(self):
        git(self.dev, "rm", "-q", "requirements.txt")
        self.commit("halfword/new.py", "x = 1\n", "second")
        self.release()
        up = self.up()
        st = up.check()
        self.assertEqual(st["available"]["subject"], "second")
        self.assertEqual(st["available"]["count"], 1)
        prev = self.head()
        st = up.apply()
        self.assertEqual(self.head(), self.head(self.dev))
        self.assertEqual(st["prev"], prev)
        self.assertEqual(st["pending"], self.head(self.dev))
        self.assertTrue((self.user / "halfword" / "new.py").exists())
        self.assertFalse((self.user / "requirements.txt").exists())      # удалённое в новой версии ушло
        self.assertTrue((self.user / "data" / "user_model.json").exists())
        self.assertEqual(git(self.user, "rev-parse", "--abbrev-ref", "HEAD"), "stable")
        # новая версия запустилась: отметка «обновлено»
        done = self.up().started(self.head())
        self.assertEqual(done["subject"], "second")
        self.assertIsNone(self.up().state["pending"])

    def test_smoke_failure_rolls_back(self):
        self.commit("halfword/__init__.py", "v = 3\n", "broken")
        self.release()
        prev = self.head()
        up = self.up(smoke=("-c", "import sys; sys.exit(3)"))
        up.check()
        with self.assertRaises(U.UpdateError):
            up.apply()
        self.assertEqual(self.head(), prev)
        self.assertIn("не запускается", up.state["error"])
        self.assertEqual(up.state["failed"], self.head(self.dev))  # автообновление на эту версию больше не пойдёт
        self.assertEqual((self.user / "halfword" / "__init__.py").read_text(), "v = 1\n")

    def test_dirty_tree_is_dev(self):
        self.commit("halfword/__init__.py", "v = 4\n", "next")
        self.release()
        self.write(self.user / "halfword" / "__init__.py", "v = 'мои правки'\n")
        st = self.up().check()
        self.assertIsNone(st["available"])
        self.assertIn("правки", st["dev"])
        with self.assertRaises(U.UpdateError):
            self.up().apply()
        self.assertEqual((self.user / "halfword" / "__init__.py").read_text(), "v = 'мои правки'\n")

    def test_developer_ahead_is_up_to_date(self):
        self.commit("halfword/__init__.py", "v = 5\n", "local")  # локальный коммит сверх stable
        st = self.up(repo=self.dev).check()
        self.assertIsNone(st["available"])
        self.assertIsNone(st["dev"])

    def test_diverged_is_dev(self):
        self.commit("halfword/__init__.py", "v = 6\n", "remote")
        self.release()
        for k, v in (("user.email", "u@example.com"), ("user.name", "u")):
            git(self.user, "config", k, v)
        self.write(self.user / "halfword" / "x.py", "1\n")
        git(self.user, "add", "-A")
        git(self.user, "commit", "-q", "-m", "mine")
        st = self.up().check()
        self.assertIsNone(st["available"])
        self.assertIn("свои коммиты", st["dev"])

    def test_zip_install_adopted(self):
        """Установка из архива: без .git, лишний старый файл, данные; обновление делает её рабочей копией."""
        z = self.tmp / "zip"
        shutil.copytree(self.dev, z, ignore=shutil.ignore_patterns(".git"))
        self.write(z / "halfword" / "old_module.py", "gone = 1\n")
        self.write(z / "data" / "config.json", "{}")
        self.commit("halfword/__init__.py", "v = 7\n", "zip-next")
        self.release()
        up = self.up(repo=z)
        up.state_file = self.tmp / "zip.json"
        U.REMOTE_URL, old = str(self.origin), U.REMOTE_URL
        try:
            self.assertEqual(up.check()["available"]["subject"], "zip-next")
            up.apply()
        finally:
            U.REMOTE_URL = old
        self.assertEqual(self.head(z), self.head(self.dev))
        self.assertEqual((z / "halfword" / "__init__.py").read_text(), "v = 7\n")
        self.assertFalse((z / "halfword" / "old_module.py").exists())
        self.assertTrue((z / "data" / "config.json").exists())

    def test_rollback_restores_previous(self):
        prev = self.head()
        self.commit("halfword/__init__.py", "v = 8\n", "next")
        self.release()
        up = self.up()
        up.check()
        up.apply()
        up.rollback(prev)
        self.assertEqual(self.head(), prev)
        self.assertTrue((self.user / "data" / "user_model.json").exists())


if __name__ == "__main__":
    unittest.main()
