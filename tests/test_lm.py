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

# выдуманные векторы (30 признаков решающей модели + 4 сети) и логиты деревьев rerank_trees_lm на них, сняты 07.12
KNOWN_X = [[0,0,0,0,0,0,0,0,0.243,1,1,0.188,4.105,6.759,5.144,2.236,0.153,3.422,0,1,0,0,0,0.875,0,0,1,0,0,0,-4.524,0.5,-1.246,0],[0.722,0.3333,1,0.473,0.185,0.1667,1,0.807,0.051,0.5,1,0.837,6.389,3.407,5.829,1.356,4.031,6.79,0,0,0,0,1,0.125,0,1,0,0,1.75,0.0222,-7.172,0.5,-3.134,0],[0,0,0,0,0.208,0.2,1,0.249,0,0,0,0,4.888,0.088,5.446,0.119,2.33,6.331,0,0,0,0,1,1.25,0,0,0,1,0,0,-13.3,0.1429,-3.249,0],[0.403,1,1,0.898,0.802,0.25,1,0.795,0.078,0.25,1,0.497,4.94,2.863,0.602,5.226,1.861,3.414,0,1,0,0,0,0.125,1,1,0,0,1.629,0.0286,-10.688,0.1429,-0.585,0],[0.546,0.1667,1,0.505,0.346,0.3333,1,0.653,0.336,0.5,1,0.972,6.462,2.632,4.221,2.241,2.788,3.416,0,1,0,0,0,0.625,0,0,0,1,0,0,-6.593,0.1667,-5.104,0],[0,0,0,0,0.181,0.3333,1,0.633,0.706,0.2,1,0.517,3.282,0.701,2.534,1.015,4.379,4.246,0,1,0,0,0,0.125,0,1,1,0,0,0,-2.305,1,-2.389,0],[0,0,0,0,0.56,0.3333,1,0.912,0,0,0,0,3.164,4.857,5.539,0.96,6.604,6.361,0,0,0,1,0,1,0,0,1,0,2.5,0.04,-10.281,1,-7.331,0],[0.87,0.25,1,0.472,0.645,0.5,1,0.826,0.487,1,1,0.752,2.355,0.224,6.663,5.179,5.259,1.464,0,0,0,1,0,0.75,0,1,0,0,2.358,0.0238,-13.023,0.5,-5.197,0]]
KNOWN_SCORE = [-3.706594,1.054978,-2.613512,1.475659,-0.132066,-0.198836,-0.881183,0.796221]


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
        self.assertEqual(L.doc_words("пиши на ivan.test77@mail.com. Ок"),
                         ["<s>", "пиши", "на", "ivan.test77@mail.com", "<s>", "ок"])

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
        lp = self.m.logp(L.context("Кот спит. Пёс е", "е", False), ["ест", "дом", "нетслова"])
        self.assertEqual([x[0] for x in c], lp)  # первый столбец — логарифм вероятности от сети
        self.assertEqual([x[2] for x in c], [v - max(lp) for v in lp])
        best = max(range(3), key=lambda i: lp[i])
        self.assertEqual(c[best][1], 1.0)  # первое место — у самого вероятного

    def test_real_trees_known_scores(self):
        """Деревья rerank_trees_lm.py (их считает модуль Rust) на выдуманных векторах дают снятые 07.12 логиты."""
        m = L.LM(DLL, self.path, norm=len(self.vocab), trees=True)
        try:
            self.assertEqual(m.ncol, 34)
            for got, want in zip(m.score(KNOWN_X), KNOWN_SCORE):
                self.assertAlmostEqual(got, want, places=5)
        finally:
            m.close()

    def test_predictor_uses_lm(self):
        """Сеть в цепочке подсказки: её 4 признака доходят до деревьев, и оценку даёт она, а не rerank."""
        from tests.test_model import CORPUS
        p = M.Predictor(M.BaseModel.train(CORPUS), M.UserModel())
        p.rerank = lambda x: -9.0  # без сети решающая модель молчит
        self.assertIsNone(p.suggest("Привет, ка"))
        tree = dict(feat=[33], thr=[0.5], left=[-1], right=[-2], val=[5.0, -5.0], roots=[0], ncol=34)  # есть в словаре сети: +5
        for known, want in (("казань", "зань"), ("как", None)):
            path = Path(self.tmp.name) / f"{known}.hwl"
            make_weights(path, ["<unk>", "<s>", "<num>", "привет", known])
            m = L.LM(DLL, path, norm=5, trees=False)
            m.set_trees(**tree)
            p.lm = m
            s = p.suggest("Привет, ка")
            self.assertEqual(s and s.insert, want, known)  # «как»: дописать 1 букву, меньше rr_min_rest
            if s:
                self.assertEqual(s.level, "rr")
            p.lm = None
            m.close()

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
