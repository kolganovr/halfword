"""T-146: выключаемые уровни своей модели и порог tri — для слабой своей модели (мало набрано)."""
import unittest

from halfword import config as C
from halfword import typo
from halfword.model import BaseModel, Predictor, UserModel

CORPUS = ["Документ готов. Документы на визу. Документов много. Документа нет.",
          "Поездка в Казань. Поездка в Казань скоро. Поездка в Казань весной.",
          "Привет, как дела? Привет, как дела у тебя. Привет, как дела сегодня."] * 6


class LevelsOffTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base = BaseModel.train(CORPUS)

    def make(self, **kw):
        p = Predictor(self.base, UserModel())
        p.typo_min_count = 5  # корпус теста мал
        for k, v in kw.items():
            setattr(p, k, v)
        return p

    def test_defaults_change_nothing(self):
        cfg = C.Config()
        self.assertEqual((cfg.levels_off, cfg.tri_min_conf), ([], 0.0))
        self.assertIn("levels_off", C.PREDICTOR_KEYS)
        self.assertIn("tri_min_conf", C.PREDICTOR_KEYS)
        p = self.make()
        self.assertEqual(p.suggest("Скоро поезд").level, "uni")
        self.assertEqual(p.suggest("Привет, как де").level, "tri")
        self.assertEqual(p.suggest("Скоро поедзка").level, "fix")

    def test_uni_off(self):
        self.assertNotEqual(getattr(self.make(levels_off=["uni"]).suggest("Скоро поезд"), "level", None), "uni")
        self.assertEqual(self.make(levels_off=["uni"]).suggest("Привет, как де").level, "tri")  # tri не задет

    def test_fix_off(self):
        self.assertNotEqual(getattr(self.make(levels_off=["fix"]).suggest("Скоро поедзка"), "level", None), "fix")

    def test_tri_threshold(self):
        conf = self.make().suggest("Привет, как де").confidence
        self.assertEqual(self.make(tri_min_conf=conf - 0.01).suggest("Привет, как де").level, "tri")
        self.assertNotEqual(getattr(self.make(tri_min_conf=conf + 0.01).suggest("Привет, как де"), "level", None),
                            "tri")

    def test_lex_off(self):
        lexs = typo.default_lexicons()
        on = self.make(lexicons=lexs, lex_max_conf=1.0).suggest("Скоро пожалуйс")  # одно слово словаря под началом: T-121 молчит
        self.assertEqual(getattr(on, "level", None), "lex")
        off = self.make(lexicons=lexs, levels_off=["lex"], lex_max_conf=1.0).suggest("Скоро пожалуйс")
        self.assertNotEqual(getattr(off, "level", None), "lex")

    def test_pub_untouched(self):
        """Выключенный uni своей модели не выключает общую: её уровни идут как pub."""
        pub = Predictor(BaseModel.train(["Скоро поездка домой. Скоро поездка домой."] * 6), UserModel())
        p = self.make(levels_off=["uni", "tri"])
        p.pub = pub
        s = p.suggest("Скоро поез")
        self.assertEqual(getattr(s, "level", None), "pub")


if __name__ == "__main__":
    unittest.main()
