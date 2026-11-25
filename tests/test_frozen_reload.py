"""T-104: своя модель грузится компактной копией, копия обновляется после переобучения и отката."""
import os
import tempfile
import time
import unittest
from pathlib import Path

from halfword.compact import CompactBase, is_fresh, load_frozen
from halfword.model import BaseModel


def _model(text: str) -> BaseModel:
    return BaseModel.train([text] * 3)


class FrozenReloadTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.pkl = Path(self.tmp.name) / "base_model.pkl"
        self.hwc = self.pkl.with_suffix(".hwc")

    def tearDown(self):
        self.tmp.cleanup()

    def test_loads_compact_and_matches(self):
        m = _model("кошка спит на окне")
        m.save(self.pkl)
        c = load_frozen(self.pkl)
        self.assertIsInstance(c, CompactBase)
        self.assertTrue(is_fresh(self.pkl, self.hwc))
        self.assertEqual(c.uni.get("кошка"), m.uni["кошка"])
        self.assertEqual(c.bi.get("кошка"), m.bi["кошка"])

    def test_retrain_and_rollback_refresh_copy(self):
        old = _model("кошка спит на окне")
        old.save(self.pkl)
        prev = self.pkl.with_name("base_model.prev.pkl")
        old.save(prev)
        past = time.time() - 3600
        os.utime(prev, (past, past))  # откат вернёт файл со старым mtime
        load_frozen(self.pkl)
        _model("собака бежит по снегу").save(self.pkl)  # переобучение
        self.assertFalse(is_fresh(self.pkl, self.hwc))
        self.assertIn("собака", load_frozen(self.pkl).uni)
        os.replace(prev, self.pkl)  # откат: старая модель, mtime старше копии
        self.assertFalse(is_fresh(self.pkl, self.hwc))
        c = load_frozen(self.pkl)
        self.assertIn("кошка", c.uni)
        self.assertNotIn("собака", c.uni)


if __name__ == "__main__":
    unittest.main()
