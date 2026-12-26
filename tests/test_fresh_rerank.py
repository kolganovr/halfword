"""T-199: решающая модель новой установки (rerank_trees_fresh.py): когда включается, порог по длине, признаки, деревья.
Фразы и векторы выдуманные."""
import math
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from halfword import bench as B
from halfword import config as C
from halfword import lm as L
from halfword import rerank as RR
from halfword.app import App
from halfword.model import BaseModel, Predictor, UserModel
from tests.test_lm import DLL, make_weights
from tests.test_model import CORPUS

KNOWN_X = [[(i * 7 + j * 3) % 11 / 10 for j in range(39)] for i in range(4)]


class FakeLM:
    """Сеть без dll: признаки нулевые, вероятность варианта задаётся по числу дописываемых букв."""

    def __init__(self, p_by_rest):
        self.p, self.rows = p_by_rest, []

    def cols(self, text, pre, ss, words):
        return [[0.0] * L.NCOL for _ in words]

    def score(self, X):
        return [-9.0] * len(X)

    def fresh_score(self, X):
        self.rows = X
        q = [self.p.get(round(x[23] * 8), 0.01) for x in X]
        return [math.log(v / (1 - v)) for v in q]


def newcomer(p_by_rest, **kw):
    user = UserModel()
    p = Predictor(kw.pop("base", BaseModel.train([])), user)
    p.pub = kw.pop("pub", Predictor(BaseModel.train(CORPUS), user))
    p.rerank, p.lm, p.rr_fresh = (lambda x: -9.0), FakeLM(p_by_rest), True
    for k, v in kw.items():
        setattr(p, k, v)
    return p


class FreshPickTest(unittest.TestCase):
    TEXT = "Привет, ка"  # «казань»: дописать 4 буквы

    def test_threshold_falls_with_length(self):
        """Дописать 4 буквы: порог 0.45 − 0.05 = 0.40; 3 буквы: 0.45."""
        self.assertIsNone(newcomer({4: 0.39}).suggest(self.TEXT))
        s = newcomer({4: 0.41}).suggest(self.TEXT)
        self.assertEqual((s.insert, s.level, s.whole_word), ("зань", "rr", True))
        self.assertAlmostEqual(s.confidence, 0.41)
        self.assertIsNone(newcomer({3: 0.44}).suggest("Привет, каз"))
        self.assertEqual(newcomer({3: 0.46}).suggest("Привет, каз").insert, "ань")

    def test_threshold_stops_falling(self):
        p = newcomer({4: 0.41}, rr_fresh_max=3)  # предел длины 3: для 4 букв порог как для трёх
        self.assertIsNone(p.suggest(self.TEXT))

    def test_short_rest_is_silent(self):
        self.assertIsNone(newcomer({2: 0.99}).suggest("Привет, каза"))

    def test_hides_what_rules_would_show(self):
        """Обычная логика подсказывает, а вероятность мала: молчим (прежняя решающая модель показала бы)."""
        text = "Поездка в Ка"
        old = newcomer({}, rr_fresh=False)
        self.assertEqual(old.suggest(text).insert, "зань")
        self.assertIsNone(newcomer({4: 0.1}).suggest(text))

    def test_only_without_own_texts_and_with_shared_model(self):
        self.assertEqual(newcomer({4: 0.9}).suggest(self.TEXT).level, "rr")
        for name, kw in (("есть свои тексты", dict(base=BaseModel.train(CORPUS))), ("нет общей модели", dict(pub=None)),
                         ("выключено", dict(rr_fresh=False))):
            with self.subTest(name):
                p = newcomer({4: 0.9}, **kw)
                p.suggest(self.TEXT)
                self.assertEqual(p.lm.rows, [])
        p = newcomer({4: 0.9})
        p.lm = None  # модуля нет: признаки сети взять неоткуда, работают прежние правила
        p.suggest(self.TEXT)

    def test_names_keep_capital_letter_of_shared_model(self):
        p = newcomer({4: 0.9})
        p.pub.base.case["казань"] = "Казань"
        self.assertEqual(p.suggest("Поездка в ка").word, "Казань")  # начало набрано строчными

    def test_columns(self):
        p = newcomer({4: 0.9})
        for _ in range(3):
            p.learn_from("Скоро казань ")
        p.suggest(self.TEXT)
        self.assertTrue(p.lm.rows)
        x = p.lm.rows[0]
        self.assertEqual(len(x), RR.NF + L.NCOL + 5)
        self.assertAlmostEqual(x[34], math.log1p(9))      # своё под «ка»: 3 набранных слова с весом 3
        self.assertGreater(x[35], 0)                      # общая модель
        self.assertAlmostEqual(x[36], math.log1p(9))      # всего набрано
        self.assertEqual(x[37], 2.0)                      # длина начала


class FreshConfigTest(unittest.TestCase):
    def test_app_and_bench_set_it(self):
        self.assertTrue(C.FRESH["rerank_fresh"])
        self.assertFalse(C.Config().rerank_fresh)  # ключа нет в старом config.json: всё как раньше
        for on in (False, True):
            cfg = C.Config()
            cfg.rerank_fresh, cfg.lm = on, False
            self.assertEqual(B.make_predictor(BaseModel.train([]), cfg).rr_fresh, on)
            p = Predictor(BaseModel.train([]), UserModel())
            app = SimpleNamespace(cfg=cfg, predictor=p, layout=None, _layout_mode=lambda: "off", _init_typo=lambda: None,
                                  _update_gate=lambda: None)
            App._apply_predictor_cfg(app)
            self.assertEqual(p.rr_fresh, on)


@unittest.skipUnless(DLL, "hwlm.dll не собрана")
class FreshTreesTest(unittest.TestCase):
    def test_module_scores_like_plain_walk(self):
        """Модуль считает деревья так же, как прямой обход массивов."""
        from halfword import rerank_trees_fresh as T
        self.assertEqual(T.NCOL, RR.NF + L.NCOL + 5)

        def walk(x):
            out = 0.0
            for r in T.ROOTS:
                while r >= 0:
                    r = T.LEFT[r] if x[T.FEAT[r]] <= T.THR[r] else T.RIGHT[r]
                out += T.VAL[-r - 1]
            return out
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "t.hwl"
            make_weights(path, ["<unk>", "<s>", "<num>", "кот"])
            m = L.LM(DLL, path, norm=4, trees=False)
            try:
                for got, x in zip(m.fresh_score(KNOWN_X), KNOWN_X):
                    self.assertAlmostEqual(got, walk(x), places=6)
            finally:
                m._fresh.close()
                m.close()


if __name__ == "__main__":
    unittest.main()
