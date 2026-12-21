"""T-091: общая модель запасным уровнем — подсказывает, только когда своя молчит."""
import queue
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from halfword import app as A
from halfword import bench as B
from halfword import config as C
from halfword.model import BaseModel, Predictor, UserModel
from halfword.panel import explain

OWN = ["Поездка в Казань. Поездка в Казань скоро. Поездка в Казань весной."] * 4
PUB = ["Кошка спит на диване. Кошка спит на окне. Кошка спит весь день.",
       "Поездка в горы. Поездка в горы летом."] * 4


def pair(user=None):
    own = Predictor(BaseModel.train(OWN), user or UserModel())
    own.pub = Predictor(BaseModel.train(PUB), own.user)
    own.ev_prior = own.pub.ev_prior = 0.0  # игрушечный корпус: под префиксом единицы слов, поправка T-121 (ev_prior) погасила бы проверяемое
    return own


class PubFallbackTest(unittest.TestCase):
    def test_off_by_default(self):
        self.assertIsNone(Predictor(BaseModel.train(OWN), UserModel()).pub)
        self.assertFalse(C.Config().pub_fallback)

    def test_pub_speaks_when_own_silent(self):
        p = pair()
        s = p.suggest("Кошка сп")
        self.assertIsNotNone(s)
        self.assertEqual((s.insert, s.level), ("ит", "pub"))

    def test_own_wins(self):
        s = pair().suggest("Поездка в ")
        self.assertTrue(s.insert.startswith("Казань"))
        self.assertNotEqual(s.level, "pub")

    def test_pub_own_thresholds(self):
        p = pair()
        p.pub.min_conf_word = 0.99
        p.pub.stem_cover = 1.01
        self.assertIsNone(p.suggest("Кошка сп"))

    def test_learns_once_shared_user(self):
        p = pair()
        p.learn_from("Котик мурчит ")
        self.assertIs(p.pub.user, p.user)
        self.assertEqual(p.user.uni["мурчит"], 1)

    def test_explain(self):
        p = pair()
        s = p.suggest("Кошка сп")
        self.assertIn("общая", explain(p, "Кошка сп", s)["why"])


class BenchPubTest(unittest.TestCase):
    def test_make_predictor_attaches_pub(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "pub.pkl"
            BaseModel.train(PUB).save(path)
            cfg = C.Config()
            cfg.pub_fallback, cfg.pub_model = True, str(path)
            cfg.pub_min_conf_word = 0.3
            cfg.ev_prior = 0.0  # игрушечный корпус: под префиксом единицы слов, поправка T-121 (ev_prior) погасила бы проверяемое
            p = B.make_predictor(BaseModel.train(OWN), cfg, {"pub.min_conf_next": 0.7})
            self.assertIsNotNone(p.pub)
            self.assertIs(p.pub.user, p.user)
            self.assertEqual((p.pub.min_conf_word, p.pub.min_conf_next), (0.3, 0.7))
            self.assertEqual(p.suggest("Кошка спит на ди").level, "pub")
            B._PUB.clear()

    def test_make_predictor_without_pub(self):
        self.assertIsNone(B.make_predictor(BaseModel.train(OWN), C.Config()).pub)

    def test_pub_model_path(self):
        cfg = C.Config()
        with tempfile.TemporaryDirectory() as d, mock.patch.object(C, "PUB_SMALL", Path(d) / "pub_model_s.hwc"):
            self.assertEqual(C.pub_model_path(cfg), C.PUB_MODEL)
            C.PUB_SMALL.write_bytes(b"x")  # ужатая скачана — по умолчанию она
            self.assertEqual(C.pub_model_path(cfg), C.PUB_SMALL)
            cfg.pub_model = "x/pub.pkl"
            self.assertEqual(C.pub_model_path(cfg), Path("x/pub.pkl"))


class AppPubTest(unittest.TestCase):
    def app(self, path):
        me = A.App.__new__(A.App)
        me.cfg = C.Config()
        me.cfg.pub_model = str(path)
        me.predictor = Predictor(BaseModel.train(OWN), UserModel())
        me.cmds = queue.Queue()
        me._pub_seq, me._pub_path = 0, None
        return me

    def drain(self, me):
        for t in [t for t in threading.enumerate() if t.name == "pub-load"]:
            t.join(10)
        while not me.cmds.empty():
            me.cmds.get()()

    def test_toggle(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "pub.pkl"
            BaseModel.train(PUB).save(path)
            me = self.app(path)
            me._sync_pub()
            self.assertIsNone(me.predictor.pub)  # выключено по умолчанию
            me.cfg.pub_fallback, me.cfg.pub_min_conf_word = True, 0.33
            me._sync_pub()
            self.drain(me)
            self.assertIs(me.predictor.pub.user, me.predictor.user)
            self.assertEqual(me.predictor.pub.min_conf_word, 0.33)
            self.assertEqual(me.predictor.suggest("Кошка спит на ди").level, "pub")
            me.cfg.pub_fallback = False
            me._sync_pub()
            self.assertIsNone(me.predictor.pub)

    def test_stale_load_dropped(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "pub.pkl"
            BaseModel.train(PUB).save(path)
            me = self.app(path)
            me.cfg.pub_fallback = True
            me._sync_pub()
            me.cfg.pub_fallback = False
            me._sync_pub()  # выключили, пока грузилась
            self.drain(me)
            self.assertIsNone(me.predictor.pub)

    def test_missing_file(self):
        me = self.app(Path(tempfile.gettempdir()) / "нет-такой-модели.pkl")
        me.cfg.pub_fallback = True
        with self.assertLogs("halfword", "WARNING"):
            me._sync_pub()
        self.assertIsNone(me.predictor.pub)

    def test_toggle_from_tray_and_panel(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "pub.pkl"
            BaseModel.train(PUB).save(path)
            me = self.app(path)
            me.cfg.save = lambda: None
            me._refresh_tray = lambda: None
            self.assertEqual(me._pub_state(), "off")
            me._toggle_pub()                       # включили: файл читается в потоке
            self.assertEqual(me._pub_state(), "loading")
            self.drain(me)
            self.assertEqual(me._pub_state(), "on")
            me._toggle_pub()                       # выключили: модель отпущена
            self.assertEqual(me._pub_state(), "off")
            self.assertIsNone(me.predictor.pub)

    def test_state_missing_file(self):
        me = self.app(Path(tempfile.gettempdir()) / "нет-такой-модели.pkl")
        me.cfg.pub_fallback = True
        with self.assertLogs("halfword", "WARNING"):
            me._sync_pub()
        self.assertEqual(me._pub_state(), "missing")


class UsagePubTest(unittest.TestCase):
    def row(self, lvl, out):
        return dict(t=1, app="a.exe", src="ngram", pos="word", words=1, chars=4, out=out, match=4 if out == "accepted" else 0,
                    acc=4 if out == "accepted" else 0, keys=1, vis=100, gap=300, idle=0, conf=0.7, lvl=lvl, plen=2)

    def test_report_and_summary_split_pub(self):
        from halfword import usage as U
        rows = [self.row("pub", "accepted"), self.row("pub", "typed"), self.row("tri", "accepted")]
        text = U.report(rows)
        self.assertIn("Общая модель против своих n-грамм", text)
        self.assertIn("общая модель", text)
        s = U.summary(rows)
        self.assertEqual(s["pub"]["n"], 2)
        self.assertEqual(s["pub"]["accepted"], 1)
        self.assertIsNone(U.summary([self.row("tri", "accepted")])["pub"])


if __name__ == "__main__":
    unittest.main()
