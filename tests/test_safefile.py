"""Испорченный config.json или user_model.json не мешает запуску: берётся последняя целая копия."""
import json
import os
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

from halfword import config as C
from halfword import panel
from halfword.model import UserModel

try:
    from halfword import safefile as SF
except ImportError:  # на прежней версии тесты краснеют каждый сам, а не весь файл разом
    SF = None

ZEROS = b"\0" * 300
BAD_CONFIG = {"нули": ZEROS, "пустой": b"", "лишняя запятая": b'{"layout_mode": "auto",}', "не объект": b"[1]",
              "не UTF-8": '{"font": "Шрифт"}'.encode("cp1251")}


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.cfg_file, self.user_file = self.dir / "config.json", self.dir / "user_model.json"
        for k, v in {"DATA_DIR": self.dir, "CONFIG_FILE": self.cfg_file, "USER_MODEL": self.user_file,
                     "BASE_MODEL": self.dir / "base_model.pkl"}.items():
            p = mock.patch.object(C, k, v)
            p.start()
            self.addCleanup(p.stop)

    def _user(self, *words) -> UserModel:
        m = UserModel()
        for w in words:
            m.uni[w] = 3
        m.save(self.user_file)
        return m


class ConfigCase(Case):
    def _settings(self):
        c = C.Config.load(repair=True)
        c.blacklist, c.layout_mode = ["bank.exe"], "auto"
        c.save()

    def test_broken_config_takes_last_good(self):
        for name, raw in BAD_CONFIG.items():
            with self.subTest(name):
                self._settings()
                self.cfg_file.write_bytes(raw)
                c = C.Config.load(repair=True)
                self.assertEqual((c.blacklist, c.layout_mode), (["bank.exe"], "auto"))
                self.assertIn("испорчен", c.recovered)
                self.assertEqual(SF.broken_copy(self.cfg_file).read_bytes(), raw)  # правка человека не пропала
                again = C.Config.load(repair=True)
                self.assertEqual((again.recovered, again.blacklist), ("", ["bank.exe"]))

    def test_no_copy_starts_with_defaults(self):
        self.cfg_file.write_bytes(ZEROS)
        c = C.Config.load(repair=True)
        self.assertEqual(c.blacklist, C.Config().blacklist)
        self.assertIn("сброшены", c.recovered)

    def test_both_broken(self):
        self.cfg_file.write_bytes(ZEROS)
        SF.last_copy(self.cfg_file).write_bytes(ZEROS)
        self.assertEqual(C.Config.load(repair=True).layout_mode, "suggest")

    def test_bom_is_not_damage(self):
        self.cfg_file.write_bytes(b"\xef\xbb\xbf" + b'{"layout_mode": "auto"}')
        c = C.Config.load(repair=True)
        self.assertEqual((c.layout_mode, c.recovered), ("auto", ""))

    def test_hand_edit_reaches_copy(self):
        self._settings()
        d = json.loads(self.cfg_file.read_text(encoding="utf-8"))
        self.cfg_file.write_text(json.dumps({**d, "layout_mode": "off"}), encoding="utf-8")
        C.Config.load(repair=True)
        self.cfg_file.write_bytes(ZEROS)
        self.assertEqual(C.Config.load(repair=True).layout_mode, "off")

    def test_other_processes_read_but_do_not_repair(self):
        self._settings()
        self.cfg_file.write_bytes(ZEROS)
        self.assertEqual(C.Config.load().blacklist, ["bank.exe"])
        self.assertEqual(self.cfg_file.read_bytes(), ZEROS)

    def test_broken_while_running_is_kept(self):
        self._settings()
        c = C.Config.load(repair=True)
        raw = BAD_CONFIG["лишняя запятая"]
        self.cfg_file.write_bytes(raw)
        c.save()
        self.assertEqual(SF.broken_copy(self.cfg_file).read_bytes(), raw)
        self.assertEqual(C.Config.load().blacklist, ["bank.exe"])


class ValuesCase(Case):
    """Файл читается, но значение в нём не того вида: README советует править config.json руками."""
    def _load(self, **bad):
        c = C.Config()
        c.blacklist, c.layout_mode, c.min_conf_word = ["bank.exe"], "auto", 0.45
        c.save()
        d = json.loads(self.cfg_file.read_text(encoding="utf-8"))
        self.raw = json.dumps({**d, "чужой ключ": 7, **bad}, ensure_ascii=False)
        self.cfg_file.write_text(self.raw, encoding="utf-8")
        return C.Config.load(repair=True)

    def test_understood(self):
        for key, given, want in (("learn", "false", False), ("enabled", 0, False), ("learn", "Да", True),
                                 ("min_conf_word", "0,5", 0.5), ("min_insert_chars", "3", 3), ("llm_max_words", 4.0, 4),
                                 ("blacklist", "Notes.exe", ["notes.exe"]), ("levels_off", "uni", ["uni"]),
                                 ("layout_mode", "Off", "off")):
            with self.subTest(key=key, given=given):
                c = self._load(**{key: given})
                self.assertEqual((getattr(c, key), getattr(c, "recovered", "")), (want, ""))

    def test_not_understood_keeps_previous(self):
        for key, given, want in (("blacklist", None, ["bank.exe"]), ("blacklist", ["bank.exe", 5], ["bank.exe"]),
                                 ("blacklist", "a.exe, b.exe", ["bank.exe"]), ("min_conf_word", "много", 0.45),
                                 ("min_conf_word", None, 0.45), ("layout_mode", ["off"], "auto"),
                                 ("layout_mode", "иногда", "auto"), ("learn", "", True), ("snippets", [], {}),
                                 ("font", 5, "Segoe UI"), ("panel_port", float("inf"), 8768)):
            with self.subTest(key=key, given=given):
                c = self._load(**{key: given})
                self.assertEqual(getattr(c, key), want)
                self.assertIn(key, c.recovered)
                self.assertEqual(SF.broken_copy(self.cfg_file).read_text(encoding="utf-8"), self.raw)
                d = json.loads(self.cfg_file.read_text(encoding="utf-8"))
                self.assertEqual((d[key], d["чужой ключ"]), (want, 7))
                self.assertEqual(C.Config.load(repair=True).recovered, "")

    def test_no_copy_takes_default(self):
        self.cfg_file.write_text('{"blacklist": null, "layout_mode": "auto"}', encoding="utf-8")
        c = C.Config.load(repair=True)
        self.assertEqual((c.blacklist, c.layout_mode), (C.Config().blacklist, "auto"))

    def test_bad_edit_while_running(self):
        c = self._load()
        d = json.loads(self.cfg_file.read_text(encoding="utf-8"))
        self.cfg_file.write_text(json.dumps({**d, "blacklist": None, "min_conf_next": "0,7"}), encoding="utf-8")
        c.save()
        self.assertEqual((c.blacklist, c.min_conf_next), (["bank.exe"], 0.7))
        self.assertEqual(C.Config.load().blacklist, ["bank.exe"])

    def test_capital_letter_stays_banned_after_save(self):
        c = self._load(blacklist=["Notes.exe"])
        c.min_conf_word = 0.5
        c.save()
        self.assertEqual(c.blacklist, ["notes.exe"])

    def test_good_values_unchanged(self):
        d = C.asdict(C.Config())
        self.assertEqual(C._values(d), (d, []))


class UserModelCase(Case):
    def test_broken_model_takes_last_good(self):
        for raw in (ZEROS, b"", b'{"uni": {"a', b"[]", b'{"uni": 5}', b'{"uni": {}, "bi": []}'):
            with self.subTest(raw[:12]):
                self._user("ромашка")
                self.user_file.write_bytes(raw)
                m = UserModel.load(self.user_file, repair=True)
                self.assertEqual(m.uni["ромашка"], 3)
                self.assertTrue(m.recovered)
                self.assertEqual(SF.broken_copy(self.user_file).read_bytes(), raw)

    def test_recovered_words_survive_crash_before_autosave(self):
        """Программа упала сразу после восстановления: следующий запуск не должен принять это за удалённый файл."""
        self._user("ромашка")
        self.user_file.write_bytes(ZEROS)
        for start in (1, 2, 3):
            with self.subTest(start=start):
                m = UserModel.load(self.user_file, repair=True)
                self.assertEqual(m.uni["ромашка"], 3)
                self.assertEqual(bool(m.recovered), start == 1)
                self.assertTrue(self.user_file.exists() and SF.last_copy(self.user_file).exists())

    def test_recovered_words_not_written_do_not_stop_start(self):
        self._user("ромашка")
        self.user_file.write_bytes(ZEROS)
        with mock.patch("os.fsync", side_effect=OSError("диск")), self.assertLogs("halfword", "ERROR"):
            m = UserModel.load(self.user_file, repair=True)
        self.assertEqual(m.uni["ромашка"], 3)
        self.assertTrue(m.dirty)  # запишет автосохранение

    def test_no_copy_starts_empty(self):
        self.user_file.write_bytes(ZEROS)
        m = UserModel.load(self.user_file, repair=True)
        self.assertEqual(sum(m.uni.values()), 0)
        self.assertIn("заново", m.recovered)

    def test_copy_once_a_day(self):
        self._user("ромашка")
        last = SF.last_copy(self.user_file)
        self._user("василёк")
        self.assertIn("ромашка", last.read_text(encoding="utf-8"))
        old = time.time() - 2 * 86400
        os.utime(last, (old, old))
        self._user("василёк")
        self.assertIn("василёк", last.read_text(encoding="utf-8"))

    def test_deleted_model_is_not_resurrected(self):
        self._user("ромашка")
        self.user_file.unlink()
        self.assertEqual(sum(UserModel.load(self.user_file, repair=True).uni.values()), 0)
        self.assertFalse(SF.last_copy(self.user_file).exists())

    def test_forgotten_word_leaves_copy(self):
        m = self._user("ромашка", "василёк")
        app = types.SimpleNamespace(predictor=types.SimpleNamespace(user=m))
        panel.dict_forget(app, "ромашка")
        self.assertFalse(SF.last_copy(self.user_file).exists())
        m.save(self.user_file)
        self.assertNotIn("ромашка", SF.last_copy(self.user_file).read_text(encoding="utf-8"))

    def test_failed_write_keeps_old_file(self):
        self._user("ромашка")
        with mock.patch("os.fsync", side_effect=OSError("диск")), self.assertRaises(OSError):
            self._user("василёк")
        self.assertEqual(UserModel.load(self.user_file).uni["ромашка"], 3)


class TellCase(unittest.TestCase):
    def test_user_is_told_after_tray_appears(self):
        from halfword.app import App
        app, told, waits = App.__new__(App), [], []
        app.cfg = types.SimpleNamespace(recovered="настройки")
        app.predictor = types.SimpleNamespace(user=types.SimpleNamespace(recovered="слова"))
        app.root = types.SimpleNamespace(after=lambda ms, f: (waits.append(ms), f()))
        app._notify = told.append
        app._tell_recovered()
        self.assertEqual(told, ["настройки", "слова"])
        self.assertGreaterEqual(min(waits), 1000)


if __name__ == "__main__":
    unittest.main()
