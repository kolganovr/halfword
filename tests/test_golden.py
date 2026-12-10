"""Золотой тест: ускорения suggest не меняют подсказки. Эталон снят до ускорений на выдуманном корпусе (шаблоны).

Переснять эталон (только если подсказки меняются намеренно): python -X utf8 -m tests.test_golden --write
"""
import json
import random
import sys
import unittest
from pathlib import Path

from halfword import bench
from halfword.model import BaseModel, Predictor, UserModel

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "golden_suggest.json"
# второй эталон (T-136): текущие умолчания (решающая модель, словарь, основа 0.5, порог 3 символа), без сети;
# переснимать только при намеренной смене подсказок, с записью D-xxx: python -X utf8 -m tests.test_golden --write-now
FIXTURE_NOW = Path(__file__).resolve().parent / "fixtures" / "golden_suggest_now.json"
SYL = ["ка", "ро", "ми", "ту", "ле", "ша", "до", "ви", "на", "пе", "зо", "лу", "ти", "го", "ры"]


def _made_up_words(rng: random.Random, n: int) -> list[str]:
    return ["".join(rng.choice(SYL) for _ in range(rng.randint(2, 4))) for _ in range(n)]


OLD = {"min_conf_word": 0.35, "short_penalty": 0.07, "max_extra_words": 2, "min_insert": 2, "lex_weight": 0.0,
       "stem_cover": 0.6, "min_conf_next": 0.4, "rerank": None, "ev_prior": 0.0}


def cases(overrides: dict | None = None) -> list:
    """2000+ позиций: дописывание, следующее слово, основа; личный словарь растёт по ходу, есть запрет и кэш поля.
    overrides None — настройки первого эталона (OLD), {} — умолчания Config без сети (FIXTURE_NOW)."""
    cfg = bench._load_cfg(synthetic=True)
    train, tests, _meta = bench.load_corpora(cfg, None, synthetic="template")
    base = BaseModel.train(train)
    p = bench.make_predictor(base, cfg, OLD if overrides is None else overrides)  # настройки эталона (основа и след. слово — до T-115) (min_insert 2 — до D-046; словарь — после)
    rng = random.Random(7)
    words = _made_up_words(rng, 300)
    # личный словарь: выдуманные слова и фразы из корпуса
    for i in range(1500):
        ctx = " ".join(rng.choice(words) for _ in range(rng.randint(0, 3)))
        p.learn_from((ctx + " " + rng.choice(words) + " ").strip() + " ")
        if i % 3 == 0:
            p.learn_from(rng.choice(tests["claude"].split("\n")) + " ")
    out = []
    text = tests["claude"][:1400] + "\n" + tests["telegram"][:600]
    mixed = " ".join(rng.choice(words) for _ in range(120))
    for phase, src in (("plain", text), ("made_up", mixed)):
        buf = ""
        for ch in src:
            if ch == "\n":
                buf = ""
                continue
            if not ch.isalpha() and buf:
                p.learn_from(buf)  # обучение по ходу: индекс личного словаря должен успевать
            buf += ch
            s = p.suggest(buf)
            out.append([phase, None] if s is None else
                       [phase, s.insert, s.word, round(s.confidence, 9), s.level, s.whole_word])
    p.banned = {"отчёт", "сервер"}
    p.doc_weight = 3.0
    for i in range(1, 300):
        s = p.suggest(text[:i])
        out.append(["doc", None] if s is None else
                   ["doc", s.insert, s.word, round(s.confidence, 9), s.level, s.whole_word])
    p.user.forget(words[0])
    p.user.unlearn("<s>", "<s>", words[1])
    for w in words[:40]:
        s = p.suggest("ну " + w[:3])
        out.append(["forget", None] if s is None else
                   ["forget", s.insert, s.word, round(s.confidence, 9), s.level, s.whole_word])
    return out


class GoldenTest(unittest.TestCase):
    def test_suggestions_unchanged(self):
        want = json.loads(FIXTURE.read_text(encoding="utf-8"))
        got = json.loads(json.dumps(cases(), ensure_ascii=False))
        self.assertGreater(len(want), 2000)
        self.assertEqual(len(got), len(want))
        diff = [i for i, (a, b) in enumerate(zip(got, want)) if a != b]
        self.assertEqual(diff[:10], [], f"{len(diff)} подсказок отличаются от эталона")

    def test_current_defaults_unchanged(self):
        want = json.loads(FIXTURE_NOW.read_text(encoding="utf-8"))
        got = json.loads(json.dumps(cases({}), ensure_ascii=False))
        self.assertEqual(len(got), len(want))
        self.assertTrue(any(r[0] != "doc" and len(r) > 2 and r[4] == "rr" for r in want))  # решающая модель в деле
        diff = [i for i, (a, b) in enumerate(zip(got, want)) if a != b]
        self.assertEqual(diff[:10], [], f"{len(diff)} подсказок отличаются от эталона на текущих умолчаниях")


if __name__ == "__main__":
    if "--write-now" in sys.argv:
        FIXTURE_NOW.write_text(json.dumps(cases({}), ensure_ascii=False), encoding="utf-8")
        print("эталон на текущих умолчаниях записан")
    elif "--write" in sys.argv:
        FIXTURE.write_text(json.dumps(cases(), ensure_ascii=False), encoding="utf-8")
        print("эталон записан")
    else:
        unittest.main()
