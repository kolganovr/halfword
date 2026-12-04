"""Ужатая общая модель (T-115): редкие слова и сочетания отсеяны, чтобы она занимала в памяти ~15-26 МБ вместо ~53.

python -X utf8 tools/prune_pub_model.py <pub_model.pkl> <выход.hwc> [--uni 20 --bi 25 --tri 25]

Почти всю память занимают униграммы (700 тыс. слов), поэтому слова режем мягко, а би- и триграммы жёстко:
без редких слов дописывание по префиксу становится самоувереннее (масса префикса делится на меньшее число слов).
Пресеты по стенду 04.12 (halfword.bench --pub): по умолчанию --uni 20 --bi 25 --tri 25 ≈ +26 МБ памяти (D-058),
--uni 12 --bi 300 --tri 250 ≈ +15 МБ, полная модель ≈ +53 МБ.
"""
from __future__ import annotations

import argparse
import pickle
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from halfword import compact  # noqa: E402
from halfword.model import BaseModel  # noqa: E402


def prune(d: dict, min_uni: float, min_bi: float, min_tri: float) -> BaseModel:
    uni = {w: c for w, c in d["uni"].items() if c >= min_uni or w.startswith("<")}

    def table(src: dict, min_total: float) -> dict:
        min_count = max(2, min_total / 4)
        out = {}
        for key, (total, top) in src.items():
            if total < min_total or not all(w in uni for w in key.split(" ")):
                continue
            kept = [(w, n) for w, n in top if n >= min_count and w in uni]
            if kept:
                out[key] = (total, kept)
        return out

    m = BaseModel()
    m.uni, m.bi, m.tri = uni, table(d["bi"], min_bi), table(d["tri"], min_tri)
    m.case = {k: v for k, v in d["case"].items() if k in uni}
    m.tokens = d["tokens"]
    return m


def main(argv=None):
    ap = argparse.ArgumentParser(prog="prune_pub_model")
    ap.add_argument("src", type=Path)
    ap.add_argument("dst", type=Path)
    ap.add_argument("--uni", type=float, default=20)
    ap.add_argument("--bi", type=float, default=25)
    ap.add_argument("--tri", type=float, default=25)
    a = ap.parse_args(argv)
    with open(a.src, "rb") as f:
        d = pickle.load(f)
    m = prune(d, a.uni, a.bi, a.tri)
    tmp = a.dst.with_suffix(".prune.pkl")
    m.save(tmp)
    compact.convert(tmp, a.dst)
    tmp.unlink()
    print(f"слов {len(d['uni']):,} -> {len(m.uni):,}, биграмм {len(d['bi']):,} -> {len(m.bi):,}, "
          f"триграмм {len(d['tri']):,} -> {len(m.tri):,}; {a.dst} {a.dst.stat().st_size / 2 ** 20:.1f} МБ")


if __name__ == "__main__":
    main()
