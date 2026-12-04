"""Решающая модель поверх вариантов (T-086, D-060): признаки, история, правило показа и замены."""
import unittest

from halfword import rerank as RR
from halfword.model import BaseModel, Predictor, UserModel
from test_model import CORPUS


def fresh():
    return Predictor(BaseModel.train(CORPUS), UserModel())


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


class PickTest(unittest.TestCase):
    def test_off_changes_nothing(self):
        a, b = fresh(), fresh()
        b.rerank = None
        for t in ("Привет, как де", "Поездка в ", "ну ", "Привет, ка"):
            sa, sb = a.suggest(t), b.suggest(t)
            self.assertEqual(sa and sa.insert, sb and sb.insert)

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

    def test_learn_feeds_history(self):
        p = fresh()
        p.learn_from("Привет, как дела ")
        self.assertEqual(p.rr_hist.cnt.get("дела"), 1)


if __name__ == "__main__":
    unittest.main()
