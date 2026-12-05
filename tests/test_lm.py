"""T-122: языковая модель (halfword/lm.py, native/hwlm). Веса и тексты выдуманные."""
import math
import os
import random
import struct
import tempfile
import unittest
from pathlib import Path

from halfword import lm as L
from halfword import model as M

ROOT = Path(__file__).resolve().parents[1]


def find_dll():
    for p in (os.environ.get("HALFWORD_LM_DLL"), ROOT / "native" / "hwlm" / "target" / "release" / "hwlm.dll", L.DLL):
        if p and Path(p).exists():
            return Path(p)
    return None


DLL = find_dll()


def make_weights(path, vocab, e=8, h=6, seed=0):
    rnd = random.Random(seed)
    v = len(vocab)
    arrs = {}
    for k, n in (("emb", v * e), ("w_ih", 3 * h * e), ("w_hh", 3 * h * h), ("b_ih", 3 * h), ("b_hh", 3 * h),
                 ("proj", e * h), ("proj_b", e), ("bias", v)):
        # значения, точно представимые в f16
        arrs[k] = [struct.unpack("<e", struct.pack("<e", rnd.uniform(-1, 1)))[0] for _ in range(n)]
    vb = "\n".join(vocab).encode("utf-8")
    with open(path, "wb") as f:
        f.write(b"HWL1" + struct.pack("<4I", v, e, h, len(vb)) + vb)
        for k in ("emb", "w_ih", "w_hh", "b_ih", "b_hh", "proj", "proj_b", "bias"):
            f.write(struct.pack(f"<{len(arrs[k])}e", *arrs[k]))
    return arrs, e, h


def ref_logits(arrs, e, h, vocab, ctx):
    """GRU как в PyTorch, на чистом Python."""
    ids = {w: i for i, w in enumerate(vocab)}
    sg = lambda x: 1 / (1 + math.exp(-x))
    hs = [0.0] * h
    for w in ctx:
        i = ids.get(w, 0)
        x = arrs["emb"][i * e:(i + 1) * e]
        g = lambda W, b, v, r, n: sum(W[r * n + k] * v[k] for k in range(n)) + b[r]
        gi = [g(arrs["w_ih"], arrs["b_ih"], x, r, e) for r in range(3 * h)]
        gh = [g(arrs["w_hh"], arrs["b_hh"], hs, r, h) for r in range(3 * h)]
        new = []
        for k in range(h):
            r = sg(gi[k] + gh[k]); z = sg(gi[h + k] + gh[h + k])
            n = math.tanh(gi[2 * h + k] + r * gh[2 * h + k])
            new.append((1 - z) * n + z * hs[k])
        hs = new
    o = [sum(arrs["proj"][k * h + j] * hs[j] for j in range(h)) + arrs["proj_b"][k] for k in range(e)]
    return [sum(arrs["emb"][i * e + k] * o[k] for k in range(e)) + arrs["bias"][i] for i in range(len(vocab))]


class TokenizeTest(unittest.TestCase):
    def test_same_as_model(self):
        self.assertEqual(L.WORD_RE.pattern, M.WORD_RE.pattern)
        self.assertEqual(L.SENT_SPLIT_RE.pattern, M.SENT_SPLIT_RE.pattern)
        self.assertEqual((L.BOS, L.NUM), (M.BOS, M.NUM))

    def test_context(self):
        self.assertEqual(L.context("Кот спит. Пёс 12 лап", "лап", False), ["<s>", "кот", "спит", "<s>", "пёс", "<num>"])
        self.assertEqual(L.context("Кот спит. ", "", True), ["<s>", "кот", "спит", "<s>"])
        self.assertEqual(L.context("", "", True), ["<s>"])

    def test_window_stable(self):
        rnd = random.Random(3)
        words = [f"слово{rnd.randint(0, 999)}" for _ in range(300)]
        starts = 0
        prev = None
        for n in range(30, 300):
            w = L.window(words[:n])
            self.assertLessEqual(len(w), L.WMAX + 1)
            self.assertGreaterEqual(len(w), min(n, L.WMIN))
            self.assertEqual(w, words[n - len(w):n])
            if prev is not None and w[0] is not prev:
                starts += 1
            prev = w[0]
        self.assertLess(starts, 270 / 3)  # окно двигается скачками, а не на каждом слове
        # обрезка спереди не двигает окно
        self.assertEqual(L.window(words[50:200]), L.window(words[100:200]))


@unittest.skipIf(DLL is None, "нет hwlm.dll (cargo build --release в native/hwlm)")
class RustTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.vocab = ["<unk>", "<s>", "<num>", "кот", "пёс", "спит", "ест", "дом", "лес", "тут"]
        self.path = Path(self.tmp.name) / "t.hwl"
        self.arrs, self.e, self.h = make_weights(self.path, self.vocab)
        self.m = L.LM(DLL, self.path, norm=len(self.vocab), trees=False)

    def tearDown(self):
        self.m.close()
        self.tmp.cleanup()

    def test_logp_matches_reference(self):
        for ctx in (["<s>"], ["<s>", "кот", "спит"], ["<s>", "кот", "спит", "<s>", "пёс", "zzz"], ["<s>", "кот"]):
            ref = ref_logits(self.arrs, self.e, self.h, self.vocab, ctx)
            z = max(ref) + math.log(sum(math.exp(x - max(ref)) for x in ref))
            got = self.m.logp(ctx, ["кот", "ест", "лес", "нетслова"])
            for w, g in zip(["кот", "ест", "лес"], got):
                self.assertAlmostEqual(g, ref[self.vocab.index(w)] - z, places=4)
            self.assertEqual(got[3], L.UNK_LP)

    def test_cols(self):
        c = self.m.cols("Кот спит. Пёс е", "е", False, ["ест", "дом", "нетслова"])
        self.assertEqual(len(c), 3)
        self.assertEqual(sorted(x[1] for x in c), [1 / 3, 1 / 2, 1.0])
        self.assertEqual(max(x[2] for x in c), 0.0)
        self.assertEqual([x[3] for x in c], [0.0, 0.0, 1.0])

    def test_trees(self):
        # дерево 1: x0 <= 0.5 ? 1.0 : (x1 <= 2 ? 2.0 : 3.0); дерево 2 — один лист 0.25
        self.m.set_trees(feat=[0, 1], thr=[0.5, 2.0], left=[-1, -2], right=[1, -3], val=[1.0, 2.0, 3.0, 0.25],
                         roots=[0, -4], ncol=2)
        self.assertEqual(self.m.score([[0.0, 9.0], [1.0, 2.0], [1.0, 2.5]]), [1.25, 2.25, 3.25])

    def test_bad_trees_rejected(self):
        with self.assertRaises(OSError):
            self.m.set_trees(feat=[5], thr=[0.0], left=[-1], right=[-1], val=[1.0], roots=[0], ncol=2)
        with self.assertRaises(OSError):
            self.m.set_trees(feat=[0], thr=[0.0], left=[0], right=[-1], val=[1.0], roots=[0], ncol=2)

    def test_bad_weights(self):
        bad = Path(self.tmp.name) / "bad.hwl"
        bad.write_bytes(b"HWL1" + b"\0" * 10)
        with self.assertRaises(OSError):
            L.LM(DLL, bad, trees=False)


class LoadTest(unittest.TestCase):
    def test_missing_files(self):
        self.assertIsNone(L.load(Path("нет") / "hwlm.dll", Path("нет") / "lm.hwl"))


if __name__ == "__main__":
    unittest.main()
