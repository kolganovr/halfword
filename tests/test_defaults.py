"""Умолчания, за которыми стоят решения на стенде (T-136, аудит 06.12): возврат к старому значению должен
ронять тест. Меняешь умолчание намеренно — правь здесь вместе с записью D-xxx."""
import unittest

from halfword import config as C
from halfword import model as M
from halfword.model import BaseModel, Predictor, UserModel


class PredictorDefaultsTest(unittest.TestCase):
    def test_levels(self):
        p = Predictor(BaseModel.train(["кот спит дома"] * 3), UserModel())
        want = {
            "stem_cover": 0.50,       # D-058 (было 0.60)
            "lex_weight": 1.0,        # D-050: словарь включён
            "lex_min_conf": 0.5,      # D-050
            "lex_min_prefix": 3,
            "lex_max_conf": 0.9,      # D-072
            "lex_before_pub": False,
            "typo_penalty": 1.0,
            "typo_min_prefix": 3,
            "typo_min_conf": 0.6,
            "rr_t_rep": 0.4,          # D-060
            "rr_margin": 0.05,
            "rr_t_new": 0.4,
            "rr_min_rest": 3,
            "min_conf_word": 0.41,
            "short_penalty": 0.02,
            "max_extra_words": 0,     # D-040
            "ev_prior": 20.0,         # D-072
        }
        self.assertEqual({k: getattr(p, k) for k in want}, want)
        self.assertEqual(M.PUB_STEM_COVER, 0.60)  # у общей модели основа по прежнему порогу (T-115)


class ConfigDefaultsTest(unittest.TestCase):
    def test_config(self):
        c = C.Config()
        want = {
            "min_insert_chars": 3,    # D-046
            "max_extra_words": 0,     # D-040
            "min_conf_word": 0.41,
            "min_conf_next": 0.50,    # D-058 (было 0.40)
            "min_support": 2,
            "short_penalty": 0.02,
            "next_min_tri": 2,
            "fast_min_insert": 4,
            "rerank": True,           # D-060
            "lm": True,               # D-063
            "pub_fallback": False,    # включает _on_pub_ready после скачивания
            "ev_prior": 20.0,         # D-072
            "pub_min_conf_word": 0.6,  # D-048
            "pub_min_conf_next": 0.6,
            "layout_mode": "suggest",
            "auto_update": False,
            "update_branch": "stable",
        }
        self.assertEqual({k: getattr(c, k) for k in want}, want)


if __name__ == "__main__":
    unittest.main()
