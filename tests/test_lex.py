"""Частотный словарь языка запасным уровнем: дописывает слово, которого нет в своих текстах."""
import unittest

from halfword.layout import Lexicon
from halfword.model import BaseModel, Predictor, UserModel, lex_best

OWN = ["Поездка в горы скоро. Поездка в горы весной. Мы любим горы."] * 4
RU = {"библиотека": 4.5, "библиотеки": 4.4, "библиотеку": 4.2, "библия": 3.9, "горизонт": 4.4,
      "горы": 4.9, "ещё": 5.7, "еще": 6.3, "всё": 5.7, "все": 6.5, "документ": 5.0, "документы": 4.0,
      "программа": 4.6, "программы": 4.6, "программу": 4.4, "программист": 4.0}
EN = {"understand": 5.0, "under": 5.5, "underground": 3.5, "brought": 4.5, "brown": 4.2}


def make(**kw):
    p = Predictor(BaseModel.train(OWN), UserModel())
    p.lexicons = (Lexicon(RU), Lexicon(EN))
    p.ev_prior, p.lex_max_conf = 0.0, 1.0  # игрушечные словари и корпус: одно слово под началом — норма, поправки T-121 погасили бы проверяемое
    p.lex_weight, p.lex_min_conf, p.lex_stem = 1.0, 0.3, False
    for k, v in kw.items():
        setattr(p, k, v)
    return p


class LexBestTest(unittest.TestCase):
    def test_share_and_order(self):
        got = lex_best(Lexicon(RU), "докум")
        self.assertEqual(got[0][0], "документ")
        self.assertAlmostEqual(sum(s for _w, s in got), 1.0, places=6)
        self.assertGreater(got[0][1], got[1][1])

    def test_skips_yo_and_banned(self):
        self.assertNotIn("ещё", [w for w, _ in lex_best(Lexicon(RU), "ещ")])
        self.assertEqual(lex_best(Lexicon(RU), "докум", {"документ"})[0][0], "документы")

    def test_empty(self):
        self.assertEqual(lex_best(Lexicon(RU), "щщщ"), [])


class LexLevelTest(unittest.TestCase):
    def test_switch_and_no_lexicons(self):
        self.assertIsNone(make(lex_weight=0.0).suggest("новый докум"))
        self.assertIsNone(make(lexicons=None).suggest("новый докум"))

    def test_completes_unknown_word(self):
        s = make().suggest("новый докум")
        self.assertEqual((s.insert, s.level, s.whole_word), ("ент", "lex", True))

    def test_english(self):
        s = make().suggest("I want to underst")
        self.assertEqual((s.insert, s.level), ("and", "lex"))

    def test_own_model_wins(self):
        s = make().suggest("Поездка в го")
        self.assertEqual(s.insert, "ры")
        self.assertNotEqual(s.level, "lex")

    def test_min_prefix_and_conf(self):
        self.assertIsNone(make(lex_min_prefix=6).suggest("новый докум"))
        self.assertIsNone(make(lex_min_conf=0.95).suggest("новый докум"))

    def test_case(self):
        self.assertEqual(make().suggest("Докум").insert, "ент")
        self.assertEqual(make().suggest("ДОКУМ").insert, "ЕНТ")

    def test_yo_from_own_texts(self):
        p = Predictor(BaseModel.train(["Ещё раз и ещё раз. Ещё немного."] * 3), UserModel())
        p.lexicons = (Lexicon(RU), Lexicon(EN))
        p.ev_prior, p.lex_max_conf = 0.0, 1.0  # игрушечные словари и корпус: одно слово под началом — норма, поправки T-121 погасили бы проверяемое
        p.lex_weight, p.lex_min_conf, p.lex_min_prefix, p.lex_stem = 1.0, 0.3, 2, False
        p.min_conf_word, p.min_insert = 2.0, 1  # своя модель молчит
        self.assertEqual(p.suggest("и ещ").word, "ещё")

    def test_stem(self):
        self.assertIsNone(make(lex_min_conf=0.5).suggest("новые прог"))
        s = make(lex_min_conf=0.5, lex_stem=True).suggest("новые прог")
        self.assertEqual((s.word, s.whole_word, s.level), ("программ", False, "lex"))

    def test_unknown_only(self):
        p = make(lex_unknown_only=True, min_conf_word=2.0, min_insert=1)  # своя знает «горы», но молчит
        self.assertIsNone(p.suggest("высокие гор"))
        self.assertIsNotNone(make(min_conf_word=2.0, min_insert=1).suggest("высокие гор"))

    def test_after_pub(self):
        p = make()
        p.pub = Predictor(BaseModel.train(["Новый документооборот. Новый документооборот."] * 4), p.user)
        p.pub.ev_prior = 0.0  # игрушечные словари и корпус: одно слово под началом — норма, поправки T-121 погасили бы проверяемое
        self.assertEqual(p.suggest("новый докум").level, "pub")
        p.lex_before_pub = True
        self.assertEqual(p.suggest("новый докум").level, "lex")


if __name__ == "__main__":
    unittest.main()
