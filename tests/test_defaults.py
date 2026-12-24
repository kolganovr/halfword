"""Умолчания, за которыми стоят решения на стенде (T-136, аудит 06.12): возврат к старому значению должен
ронять тест. Меняешь умолчание намеренно — правь здесь вместе с записью D-xxx."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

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
            "rr_fresh": False,        # T-199: только новая установка (C.FRESH)
            "rr_fresh_t": 0.45,
            "rr_fresh_step": 0.05,
            "rr_fresh_max": 9,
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
            "rerank_fresh": False,    # новая установка — True (C.FRESH)
            "stem_min_conf": 0.0,     # новая установка — 0.5 (C.FRESH)
            "pub_min_conf_word": 0.6,  # D-048
            "pub_min_conf_next": 0.6,
            "layout_mode": "suggest",
            "typo_mode": "off",
            "auto_update": False,
            "update_branch": "stable",
        }
        self.assertEqual({k: getattr(c, k) for k in want}, want)

    def test_fresh_install_only(self):
        """Свои умолчания только у новой установки: есть config.json или своя модель — всё как раньше."""
        cases = (("пусто", {}, 0.5, True),
                 ("старый config.json без ключа", {"config.json": '{"enabled": true}'}, 0.0, False),
                 ("config.json удалили, модель набора есть", {"user_model.json": "{}"}, 0.0, False),
                 ("config.json удалили, модель текстов есть", {"base_model.pkl": ""}, 0.0, False))
        for name, files, stem, pub in cases:
            with self.subTest(name), tempfile.TemporaryDirectory() as tmp:
                d = Path(tmp)
                for f, text in files.items():
                    (d / f).write_text(text, encoding="utf-8")
                with mock.patch.multiple(C, DATA_DIR=d, CONFIG_FILE=d / "config.json",
                                         USER_MODEL=d / "user_model.json", BASE_MODEL=d / "base_model.pkl"):
                    c = C.Config.load()
                    self.assertEqual((c.stem_min_conf, c.pub_fallback, c.rerank_fresh), (stem, pub, pub))
                    self.assertEqual(c.typo_mode, "careful" if pub else "off")
                    c.save()
                    again = C.Config.load()  # второй запуск: значения записаны и не меняются
                self.assertEqual((again.stem_min_conf, again.pub_fallback, again.rerank_fresh), (stem, pub, pub))
                self.assertEqual(again.typo_mode, "careful" if pub else "off")
                self.assertEqual("putty.exe" in again.blacklist, pub)  # терминалы сверх прежнего списка: только новым

    def test_chosen_typo_mode_survives_update(self):
        """Кто сам включил или выключил исправление опечаток, у того режим прежний."""
        for mode in ("off", "auto"):
            with self.subTest(mode), tempfile.TemporaryDirectory() as tmp:
                d = Path(tmp)
                (d / "config.json").write_text('{"typo_mode": "%s"}' % mode, encoding="utf-8")
                with mock.patch.multiple(C, DATA_DIR=d, CONFIG_FILE=d / "config.json"):
                    self.assertEqual(C.Config.load().typo_mode, mode)

    def test_stem_threshold(self):
        """Порог общей основы гасит неуверенную основу и пропускает уверенную; 0 — прежнее поведение."""
        def stem(threshold, times):
            p = Predictor(BaseModel.train(["документ", "документа", "документы"] * times), UserModel())
            p.rerank, p.stem_min_conf = None, threshold
            return p.suggest("доку")
        few, many = stem(0.0, 1), stem(0.5, 40)
        self.assertEqual((few.level, many.level), ("stem", "stem"))
        self.assertLess(few.confidence, 0.5)
        s = stem(0.5, 1)
        self.assertTrue(s is None or s.level != "stem")


if __name__ == "__main__":
    unittest.main()
