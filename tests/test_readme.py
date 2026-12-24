"""README: раздел "Как выбирается подсказка" и ссылки не расходятся с кодом.

Поменяли порог, файл модели или порядок уровней: поправьте README.md и значения здесь в том же коммите.
"""
import re
import unittest
from pathlib import Path

from halfword import autocorrect as AC, config as C, lm as L, model as M, rerank as RR, updater as U

ROOT = Path(__file__).resolve().parents[1]
README = (ROOT / "README.md").read_text(encoding="utf-8")


def predictor():
    return M.Predictor(M.BaseModel())


class ReadmeTest(unittest.TestCase):
    def test_links_exist(self):
        for link in re.findall(r"\]\(([^)#\s]+)\)", README):
            if "://" in link:
                continue
            with self.subTest(link=link):
                self.assertTrue((ROOT / link).exists(), link)

    def test_numbers_match_code(self):
        cfg, p = C.Config(), predictor()
        facts = [  # (текст в README, значение в коде, значение в тексте)
            ("вероятность от 0.41", cfg.min_conf_word, 0.41),
            ("следующее слово после пробела от 0.50", cfg.min_conf_next, 0.50),
            ("не меньше двух раз", (cfg.min_support, cfg.next_min_tri), (2, 2)),
            ("весит втрое больше", M.USER_WEIGHT, 3),
            ("умножается на m/(m+20)", (cfg.ev_prior, p.ev_prior), (20.0, 20.0)),
            ("со своими порогами 0.6", (cfg.pub_min_conf_word, cfg.pub_min_conf_next), (0.6, 0.6)),
            ("общая основа вариантов показывается от 0.5", C.FRESH["stem_min_conf"], 0.5),
            ("слово от 3 набранных букв", p.lex_min_prefix, 3),
            ("(доля выше 0.9)", p.lex_max_conf, 0.9),
            ("до 10 вариантов", RR.K, 10),
            ("по 30 числам", RR.NF, 30),
            ("вариант с вероятностью от 0.4, когда дописать нужно хотя бы 3 буквы", (p.rr_t_new, p.rr_min_rest), (0.4, 3)),
            ("другое вероятнее от 0.4 и выше показанного на 0.05", (p.rr_t_rep, p.rr_margin), (0.4, 0.05)),
            ("от 0.45, если дописать 3 буквы, и на 0.05 меньше за каждую следующую букву (до\n   9 букв)",
             (p.rr_fresh_t, p.rr_min_rest, p.rr_fresh_step, p.rr_fresh_max), (0.45, 3, 0.05, 9)),
            ("добавляет решающей модели 4 признака", L.NCOL, 4),
            ("`lm_t.hwl`", L.WEIGHTS.name, "lm_t.hwl"),
            ("`pub_model_s.hwc`", C.PUB_SMALL.name, "pub_model_s.hwc"),
            ("общую модель (около 25 МБ)", round(U.PUB_FILE[2] / 1e6), 25),
            ("языковая модель для решающей модели\n(около 8 МБ", round(sum(f[2] for f in U.LM_FILES) / 1e6), 8),
            ("после 120 мс без нажатий Gemma дописывает до 4 слов, если вероятность от 0.40",
             (cfg.llm_delay_ms, cfg.llm_max_words, cfg.llm_min_prob), (120, 4, 0.40)),
            ("после 600 мс без нажатий длинное продолжение до 20 слов, 3 варианта",
             (cfg.llm_pause_ms, cfg.llm_long_words, cfg.llm_variants), (600, 20, 3)),
            ("короче 3 символов не показываем", cfg.min_insert_chars, 3),
            ("меньше 180 мс) — только от 4 символов", (cfg.fast_typing_ms, cfg.fast_min_insert), (180, 4)),
            ("`max_extra_words`, по умолчанию 0", cfg.max_extra_words, 0),
            ("**только явные опечатки** (`careful`, в новой установке)", C.FRESH["typo_mode"], "careful"),
            ("Так остаётся у тех, кто обновился с прежней версии", cfg.typo_mode, "off"),
            ("перевес исправления не меньше 3, перевес над вторым кандидатом не меньше 2.5",
             (AC.careful().margin, AC.careful().ambiguity), (3.0, 2.5)),
            ("новая версия ставится\nтолько по нажатию", cfg.auto_update, False),
        ]
        for text, code, said in facts:
            with self.subTest(text=text):
                self.assertIn(text, README)
                self.assertEqual(code, said, "README устарел: поправьте текст и значение в этом тесте")

    def test_levels_order(self):
        """Порядок уровней в suggest как в README: сокращение, раскладка, свой словарь, опечатка, общая модель,
        частотный словарь, решающая модель."""
        import inspect
        src = inspect.getsource(M.Predictor.suggest)
        marks = ["_snippet", "_layout", "_complete", "_typo_fix", "self.pub.suggest", "and not self.lex_before_pub", "_rerank_pick"]
        pos = [src.find(m) for m in marks]
        self.assertTrue(all(x >= 0 for x in pos), dict(zip(marks, pos)))
        self.assertEqual(pos, sorted(pos))
        self.assertFalse(predictor().lex_before_pub)


if __name__ == "__main__":
    unittest.main()
