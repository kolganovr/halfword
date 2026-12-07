"""Живая принимаемость (halfword/accept.py, D-062): кривая "длина подсказки -> доля принятых" по журналу."""
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from halfword import accept as AC


def row(chars, out, src="ngram", match=None):
    return {"t": time.time(), "src": src, "chars": chars, "out": out,
            "match": chars if match is None else match}


class FitTest(unittest.TestCase):
    def test_share_among_correct_only(self):
        rows = ([row(5, "accepted")] * 30 + [row(5, "typed")] * 70        # верные: приняли 30 из 100
                + [row(5, "ignored", match=2)] * 500                       # неверные не считаются
                + [row(5, "accepted", src="llm")] * 100                    # не n-граммы не считаются
                + [row(5, "partial")] * 0)
        rows += [row(k, "accepted") for k in (3, 4, 6, 7, 8, 9) for _ in range(AC.MIN_N)]
        c = AC.fit(rows)
        self.assertEqual(c[5], 0.3)
        self.assertEqual(c[3], 1.0)

    def test_long_merged_and_small_buckets_borrow_neighbours(self):
        rows = [row(12, "accepted")] * 40 + [row(9, "typed")] * 40    # 12 букв идёт в корзину 9
        rows += [row(8, "accepted")] * 10                             # мало: окно 7-9 вместе
        c = AC.fit(rows)
        self.assertEqual(c[9], 0.5)
        self.assertEqual(c[8], round(50 / 90, 3))
        self.assertEqual(AC.fit([]), AC.DEFAULT)                      # данных нет совсем — умолчание


class LoadProbTest(unittest.TestCase):
    def test_load_needs_500_rows(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "usage.jsonl"
            p.write_text("\n".join(json.dumps(row(5, "accepted")) for _ in range(499)) + "\nне json\n", encoding="utf-8")
            self.assertEqual(AC.load(p), (AC.DEFAULT, "по умолчанию"))
            with p.open("a", encoding="utf-8") as f:
                f.write(json.dumps(row(5, "accepted")) + "\n")
                old = dict(row(5, "typed"), t=time.time() - 400 * 86400)  # старше окна — не берём
                f.write(json.dumps(old) + "\n")
            c, src = AC.load(p)
            self.assertEqual((c[5], src), (1.0, "журнал 60 дн."))

    def test_prob(self):
        curve = {k: k / 10 for k in range(3, AC.TOP + 1)}
        with mock.patch.object(AC, "_CURVE", curve):
            self.assertEqual(AC.prob(2), 0.0)          # короче min_insert не показывается
            self.assertEqual(AC.prob(4), 0.4)
            self.assertEqual(AC.prob(30), 0.9)         # длинные — как 9
            self.assertEqual(AC.prob(3, min_insert=4), 0.0)


if __name__ == "__main__":
    unittest.main()
