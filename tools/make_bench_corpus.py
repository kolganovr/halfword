"""Открытый корпус для храповика стенда (T-138): русские предложения Tatoeba вместо шаблонов.

python -X utf8 tools/make_bench_corpus.py <rus_sentences.tsv.bz2> [--n 3000] [--seed 1]

Вход: выгрузка Tatoeba (id, язык, текст; https://tatoeba.org/downloads, CC BY 2.0 FR).
Выход: tests/fixtures/bench_open_ru.tsv.gz, строка на сообщение: стиль (chat/work), id предложений через запятую, текст.
Стили различаются чётностью id предложения (два непересекающихся корпуса), сообщение из 1-2 предложений.
По id автор каждого предложения находится на tatoeba.org/sentences/show/<id>.
"""
import argparse
import bz2
import gzip
import random
import re
from pathlib import Path

# латинская буква внутри русского слова (двойники «а», «о», «с»): в корпусе ломает замер набора (T-159)
MIXED_RE = re.compile(r"(?=\w*[А-Яа-яЁё])\w*[A-Za-z]\w*")
OUT = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "bench_open_ru.tsv.gz"


def load(path: str) -> list[tuple[int, str]]:
    out = []
    with bz2.open(path, "rt", encoding="utf-8") as f:
        for line in f:
            p = line.rstrip("\n").split("\t")
            if len(p) >= 3 and 12 <= len(p[2]) <= 140 and "\t" not in p[2] and not MIXED_RE.search(p[2]):
                out.append((int(p[0]), p[2]))
    return out


def build(sents: list[tuple[int, str]], n: int, seed: int) -> list[tuple[str, list[int], str]]:
    rows = []
    for style in ("chat", "work"):
        rng = random.Random(f"tat-{seed}")
        pool = [(i, s) for i, s in sents if (i % 2 == 0) == (style == "chat")]
        pick = rng.sample(pool, n * 2)
        k = 0
        for _ in range(n):
            m = rng.choice((1, 1, 2))
            part = pick[k:k + m]
            k += m
            rows.append((style, [i for i, _s in part], " ".join(s for _i, s in part)))
    return rows


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("src")
    ap.add_argument("--n", type=int, default=3000)
    ap.add_argument("--seed", type=int, default=1)
    a = ap.parse_args()
    rows = build(load(a.src), a.n, a.seed)
    data = "".join(f"{st}\t{','.join(map(str, ids))}\t{t}\n" for st, ids, t in rows).encode("utf-8")
    with open(OUT, "wb") as raw, gzip.GzipFile(fileobj=raw, mode="wb", mtime=0, compresslevel=9) as gz:
        gz.write(data)  # mtime=0: тот же вход даёт тот же файл
    print(f"{OUT.name}: {len(rows)} сообщений, {len(data)} байт текста, {OUT.stat().st_size} байт в файле")


if __name__ == "__main__":
    main()
