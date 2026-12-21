"""Решающая модель поверх вариантов (T-086, D-060): признаки, история, правило показа и замены."""
import math
import unittest

from halfword import rerank as RR
from halfword.model import BaseModel, Predictor, UserModel
from tests.test_model import CORPUS


# выдуманные векторы признаков (столбцы как в RR.features) и логиты деревьев на них, сняты 07.12
KNOWN_X = [[0.67,0.1667,1,0.945,0,0,0,0,0,0,0,0,0.203,3.259,6.603,4.543,6.306,0.792,0,0,0,1,0,0.5,0,1,1,0,0,0],[0.782,0.25,1,0.202,0,0,0,0,0.56,0.5,1,0.176,6.806,0.037,5.415,6.721,1.161,1.165,0,0,1,0,0,0.5,0,0,1,0,0,0],[0,0,0,0,0,0,0,0,0.331,0.5,1,0.939,1.847,2.323,5.722,4.103,4.172,4.954,1,0,0,0,0,0.625,0,0,0,1,0,0],[0.238,1,1,0.952,0.37,0.2,1,0.798,0.525,1,1,0.48,4.954,4.366,6.681,0.833,1.723,5.736,0,0,0,1,0,0.75,0,0,1,0,0,0],[0,0,0,0,0.273,0.25,1,0.949,0.313,0.2,1,0.394,1.037,1.93,4.918,0.645,4.802,2.143,1,0,0,0,0,0.375,0,0,0,0,2.002,0.037],[0.669,0.3333,1,0.835,0.385,1,1,0.98,0.723,0.3333,1,0.847,0.914,5.122,6.649,4.413,5.516,0.746,0,0,0,1,0,0.75,1,0,1,0,0,0],[0,0,0,0,0,0,0,0,0.444,0.1667,1,0.352,1.918,3.291,6.313,0.788,5.754,3.722,0,1,0,0,0,1,0,1,0,0,0,0],[0.066,0.3333,1,0.71,0.686,0.3333,1,0.581,0.753,0.3333,1,0.781,4.836,2.057,6.619,4.548,4.065,0.081,0,0,0,0,1,0.625,0,1,1,0,0,0]]
KNOWN_SCORE = [-1.123473,-0.442951,-3.548163,-1.322936,-2.08948,0.353469,-3.41592,-0.157483]


def fresh():
    p = Predictor(BaseModel.train(CORPUS), UserModel())
    p.ev_prior = 0.0  # игрушечный корпус: под префиксом единицы слов, поправка T-121 (ev_prior) погасила бы проверяемое
    return p


class HistoryTest(unittest.TestCase):
    def test_count_recency_and_eviction(self):
        h = RR.History(n=3)
        for w in ("кот", "дом", "кот", "лес"):
            h.add(w)
        self.assertEqual(h.cnt, {"дом": 1, "кот": 1, "лес": 1})  # первый «кот» вытеснен, второй остался
        self.assertEqual(h.last["кот"], 3)
        h.add("сад")
        self.assertNotIn("дом", h.cnt)
        self.assertNotIn("дом", h.last)


class FeaturesTest(unittest.TestCase):
    def test_pool_and_columns(self):
        p = fresh()
        p.learn_from("как дела ")
        text = "Привет, как де"
        s = p.suggest(text)
        words, X = RR.features(p, text, "привет", "как", "де", False, s)
        self.assertTrue(words)
        self.assertTrue(all(len(x) == RR.NF for x in X))
        self.assertTrue(all(w.startswith("де") and w != "де" for w in words))
        j = words.index("дела")
        self.assertEqual(X[j][24], 1.0)       # это слово сейчас подсказывает обычная логика
        self.assertEqual(X[j][18 + 2], 1.0)   # набрано 2 буквы
        self.assertGreater(X[j][28], 0)       # писали недавно
        self.assertGreater(X[j][29], 0)

    def test_score_file_loads(self):
        score = RR.load_score()
        self.assertIsNotNone(score)
        self.assertIsInstance(score([0.0] * RR.NF), float)

    def test_trees_known_scores(self):
        """Деревья rerank_trees.py на выдуманных векторах дают снятые 07.12 логиты (T-136): поломка деревьев
        или их генератора не уйдёт молча. Переснимать только вместе с переобучением деревьев (запись D-xxx)."""
        score = RR.load_score()
        self.assertEqual(RR.NF, 30)
        for x, want in zip(KNOWN_X, KNOWN_SCORE):
            self.assertAlmostEqual(score(x), want, places=5)


class PickTest(unittest.TestCase):
    def test_off_changes_nothing(self):
        a, b = fresh(), fresh()
        a.rerank = lambda x: 5.0 if x[23] >= 0.5 else -5.0
        self.assertEqual(a.suggest("Привет, ка").level, "rr")  # включённая модель меняет подсказку
        self.assertIsNone(b.suggest("Привет, ка"))
        a.rerank = None  # выключили — подсказки как без неё
        for t in ("Привет, как де", "Поездка в ", "ну ", "Привет, ка"):
            sa, sb = a.suggest(t), b.suggest(t)
            self.assertEqual(sa and sa.insert, sb and sb.insert)

    def test_new_word_threshold(self):
        p = fresh()
        p.rerank = lambda x: -0.5 if x[23] >= 0.5 else -9.0  # p = 0.378 < rr_t_new 0.4
        self.assertIsNone(p.suggest("Привет, ка"))
        p.rerank = lambda x: -0.3 if x[23] >= 0.5 else -9.0  # p = 0.426
        self.assertEqual(p.suggest("Привет, ка").insert, "зань")

    def test_shows_confident_word_when_rules_silent(self):
        p = fresh()
        self.assertIsNone(p.suggest("Привет, ка"))  # обычная логика молчит: «как» или «казань»
        p.rerank = lambda x: 5.0 if x[23] >= 0.5 else -5.0  # модель уверена в длинном варианте
        s = p.suggest("Привет, ка")
        self.assertEqual((s.insert, s.level, s.whole_word), ("зань", "rr", True))
        p.rr_min_rest = 5  # дописать меньше 5 букв — не показывать новое
        self.assertIsNone(p.suggest("Привет, ка"))
        p.rr_min_rest = 3
        p.rerank = lambda x: -5.0  # модель не уверена — молчит
        self.assertIsNone(p.suggest("Привет, ка"))

    def test_replace_needs_margin(self):
        p = fresh()
        base = p.suggest("Поездка в Ка")
        self.assertEqual((base.insert, base.level), ("зань", "tri"))
        p.rerank = lambda x: 0.0  # все 0.5: перевеса нет — подсказка прежняя
        self.assertEqual(p.suggest("Поездка в Ка").insert, "зань")
        p.rerank = lambda x: -3.0 if x[24] else 3.0  # другое слово заметно вероятнее — замена
        s = p.suggest("Поездка в Ка")
        self.assertEqual((s.insert, s.level), ("к", "rr"))

    def test_replace_threshold_and_margin(self):
        p = fresh()
        lg = lambda q: math.log(q / (1 - q))
        for shown, other, replaced in ((0.50, 0.53, False),   # перевес 0.03 < rr_margin 0.05
                                       (0.20, 0.35, False),   # другое ниже rr_t_rep 0.4
                                       (0.30, 0.45, True),    # от 0.4 и выше на 0.15
                                       (0.40, 0.46, True)):
            a, b = lg(shown), lg(other)
            p.rerank = lambda x, a=a, b=b: a if x[24] else b
            s = p.suggest("Поездка в Ка")
            self.assertEqual(s.level == "rr", replaced, (shown, other, s.insert, s.level))
            if not replaced:
                self.assertEqual(s.insert, "зань")

    def test_learn_feeds_history(self):
        p = fresh()
        p.learn_from("Привет, как дела ")
        self.assertEqual(p.rr_hist.cnt.get("дела"), 1)


if __name__ == "__main__":
    unittest.main()
