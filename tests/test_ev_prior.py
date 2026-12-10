"""T-121, D-072: уверенность дописывания с поправкой на массу слов под префиксом."""
import unittest
import unittest.mock

from halfword import config as C
from halfword.model import BaseModel, Predictor, UserModel

# «зубр» встречается 2 раза — единственное слово на «зуб»: без поправки уверенность 1.0
CORPUS = ["Документ готов. Документы на визу. Документов много. Документа нет."] * 10 + \
         ["Привет, как дела? Привет, как дела у тебя."] * 10 + ["Видели зубра в лесу."] * 2


class EvPriorTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base = BaseModel.train(CORPUS)

    def make(self, ev):
        p = Predictor(self.base, UserModel())
        p.ev_prior = ev
        return p

    def test_config_key(self):
        self.assertIn("ev_prior", C.PREDICTOR_KEYS)
        self.assertEqual(C.Config().ev_prior, Predictor(self.base, UserModel()).ev_prior)

    def test_rare_prefix_loses_confidence(self):
        s0 = self.make(0).suggest("Видели зуб")
        self.assertIsNotNone(s0)
        self.assertGreaterEqual(s0.confidence, 0.99)
        p = self.make(20)
        s = p.suggest("Видели зуб")
        m = p._last_m1
        self.assertLess(m, 20)  # редкое начало: масса меньше поправки
        self.assertTrue(s is None or s.confidence < 0.5 * s0.confidence)
        if s is not None:  # не прошло порог целиком — показывается началом слова, без пробела
            self.assertEqual((s.level, s.whole_word), ("stem", False))

    def test_shrink_formula(self):
        p = self.make(20)
        s0 = self.make(0).suggest("Привет, как де")
        s = p.suggest("Привет, как де")
        m = p._last_m1
        self.assertGreater(m, 0)
        self.assertAlmostEqual(s.confidence, s0.confidence * m / (m + 20), places=6)

    def test_next_word_untouched(self):
        a, b = self.make(0).suggest("Привет, как "), self.make(1000).suggest("Привет, как ")
        self.assertEqual((a.insert, a.confidence), (b.insert, b.confidence))

    def test_zero_is_off(self):
        a, b = self.make(0).suggest("Привет, как де"), self.make(0.0).suggest("Привет, как де")
        self.assertEqual(a.confidence, b.confidence)


    def test_lex_single_word_silent(self):
        from halfword import model as M
        p = self.make(20)
        p.lexicons = (object(), None)
        with unittest.mock.patch.object(M, "lex_best", return_value=[("кортавель", 1.0)]):
            p._lex_cache.clear()
            self.assertIsNone(p._lex("корт", False))
            p.lex_max_conf = 1.0
            p._lex_cache.clear()
            self.assertEqual(p._lex("корт", False).level, "lex")


if __name__ == "__main__":
    unittest.main()
