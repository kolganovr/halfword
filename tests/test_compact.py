"""Компактная модель (T-092 шаг 3) отвечает так же, как BaseModel, и читается без pickle."""
import os
import tempfile
import time
import unittest
from pathlib import Path

from halfword.compact import MAGIC, CompactBase, convert, load_base, load_pub
from halfword.model import BaseModel, Predictor, UserModel

CORPUS = ["Привет, как дела? Привет, как дела у тебя. Привет, как дела сегодня.",
          "Документ готов. Документы на визу. Документов много. Документа нет. 12 документов.",
          "Поездка в Казань. Поездка в Казань скоро. Поездка в Казань весной.",
          "Ещё всё готово, ещё немного. Hello world, hello there. Hello World again."] * 3
TYPING = ["Привет, как дела у тебя", "Документы на визу готовы", "Поездка в Казань весной",
          "Ещё немного", "hello wor", "Ghbdtn", "Дкументы на ", "12 доку"]


class CompactTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base = BaseModel.train(CORPUS)
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.tmp.name)
        cls.pkl = cls.dir / "pub_model.pkl"
        cls.base.save(cls.pkl)
        cls.hwc = cls.dir / "pub_model.hwc"
        convert(cls.pkl, cls.hwc)
        cls.c = CompactBase.load(cls.hwc)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_file_is_not_pickle(self):
        self.assertTrue(self.hwc.read_bytes().startswith(MAGIC))
        self.assertIsInstance(load_base(self.hwc), CompactBase)
        self.assertIsInstance(load_base(self.pkl), BaseModel)

    def test_all_entries_match(self):
        b, c = self.base, self.c
        self.assertEqual(len(c.uni), len(b.uni))
        for w, n in b.uni.items():
            self.assertEqual(c.uni[w], n)
            self.assertIn(w, c.uni)
        for name in ("bi", "tri"):
            for k, (tot, lst) in getattr(b, name).items():
                self.assertEqual(getattr(c, name)[k], (tot, list(lst)), k)
        for k, v in b.case.items():
            self.assertEqual(c.case.get(k), v)
        self.assertEqual(c.vocab[:], b.vocab)
        self.assertEqual(list(c.cum), b.cum)
        self.assertEqual(c.tokens, b.tokens)

    def test_missing_keys(self):
        c = self.c
        for w in ("нетакого", "", "<s>", "a b", "\ud800"):
            self.assertIsNone(c.uni.get(w))
            self.assertEqual(c.uni.get(w, 0), 0)
            self.assertNotIn(w, c.uni)
        self.assertIn("<s>", c.bi)  # контекст начала фразы есть, хотя в униграммах его нет
        self.assertIsNone(c.tri.get("нет такого"))
        self.assertIsNone(c.tri.get("привет"))  # ключ триграммы — два слова
        with self.assertRaises(KeyError):
            c.uni["нетакого"]

    def test_prefix_and_top(self):
        b, c = self.base, self.c
        for p in ("", "д", "до", "докум", "hel", "я", "￿"):
            self.assertEqual(c.prefix_range(p), b.prefix_range(p), p)
            lo, hi = b.prefix_range(p)
            self.assertEqual(c.top_words(lo, hi, 40), b.top_words(lo, hi, 40), p)

    def test_suggestions_match_on_every_keystroke(self):
        pb, pc = Predictor(self.base, UserModel()), Predictor(self.c, UserModel())
        for line in TYPING:
            for i in range(1, len(line) + 1):
                self.assertEqual(pb.suggest(line[:i]), pc.suggest(line[:i]), line[:i])

    def test_load_pub_converts_pickle_once(self):
        with tempfile.TemporaryDirectory() as d:
            pkl = Path(d) / "pub_model.pkl"
            self.base.save(pkl)
            m = load_pub(pkl)
            hwc = pkl.with_suffix(".hwc")
            self.assertIsInstance(m, CompactBase)
            self.assertTrue(hwc.exists())
            stamp = hwc.stat().st_mtime_ns
            load_pub(pkl)
            self.assertEqual(hwc.stat().st_mtime_ns, stamp)  # второй раз не переводит
            later = time.time() + 5
            os.utime(pkl, (later, later))  # pickle обновили — переводим заново
            load_pub(pkl)
            self.assertNotEqual(hwc.stat().st_mtime_ns, stamp)


if __name__ == "__main__":
    unittest.main()
