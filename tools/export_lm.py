"""Веса языковой модели из Colab (tools/lm_colab, файл .pt) -> формат HWL1 для native/hwlm (T-122).

python -X utf8 tools/export_lm.py <model.pt> <vocab.tsv> <out.hwl>
"""
import struct
import sys

import numpy as np
import torch


def main(pt, vocab, out):
    c = torch.load(pt, map_location="cpu", weights_only=False)
    cfg, st = c["cfg"], c["state"]
    assert cfg["layers"] == 1, "формат HWL1 только для однослойной GRU"
    words = [ln.split("\t", 1)[0] for ln in open(vocab, encoding="utf-8").read().splitlines()]
    v, e, h = len(words), cfg["emb"], cfg["hid"]
    assert v == c["vocab"] and st["emb.weight"].shape == (v, e)
    vb = "\n".join(words).encode("utf-8")
    with open(out, "wb") as f:
        f.write(b"HWL1" + struct.pack("<4I", v, e, h, len(vb)) + vb)
        for k in ("emb.weight", "rnn.weight_ih_l0", "rnn.weight_hh_l0", "rnn.bias_ih_l0", "rnn.bias_hh_l0",
                  "proj.weight", "proj.bias", "bias"):
            f.write(st[k].to(torch.float16).numpy().astype("<f2").tobytes())
    print(out, v, e, h)


if __name__ == "__main__":
    main(*sys.argv[1:4])
