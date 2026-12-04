"""Общая модель для веб-песочницы (docs/): тот же .hwc без потерь, в формате, который удобно читать в браузере.

python -X utf8 tools/export_web_model.py [путь к pub_model.hwc] [docs/model/pub.hwm.gz]

Отличия от .hwc: слова одной строкой через \n (браузер делит её сам, хеш-таблица не нужна: поиск бинарный
по трём отсортированным кускам словаря), ключи триграмм двумя массивами int32 вместо int64, всё сжато gzip.
Счёты, топы и порядок слов те же, поэтому подсказки совпадают с Python (tools/compare_web.py).
"""
from __future__ import annotations

import gzip
import json
import os
import sys
from array import array
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from halfword.compact import CompactBase  # noqa: E402

MAGIC = b"HALFWORD-WEB-1\n"
I32 = (-(1 << 31), (1 << 31) - 1)


def i32(a) -> array:
    lo, hi = (min(a), max(a)) if len(a) else (0, 0)
    if lo < I32[0] or hi > I32[1]:
        raise OverflowError("значение не влезает в int32")
    return a if isinstance(a, array) and a.typecode == "i" else array("i", a)


def build(src: Path) -> tuple[dict, dict]:
    m = CompactBase.load(src)
    w = m._words
    words = [w.word(i) for i in range(w.n)]
    assert not any("\n" in x for x in words)
    meta = dict(m.meta)
    # три куска словаря, каждый по алфавиту: vocab, служебные (<num>), прочие (<s>)
    assert words[:meta["n_vocab"]] == sorted(words[:meta["n_vocab"]])
    assert words[meta["n_vocab"]:meta["n_uni"]] == sorted(words[meta["n_vocab"]:meta["n_uni"]])
    assert words[meta["n_uni"]:] == sorted(words[meta["n_uni"]:])
    tk = m.tri._keys
    case_off, case_blob = m.case._off, m.case._blob
    cases = [case_blob[case_off[j]:case_off[j + 1]].decode("utf-8") for j in range(len(case_off) - 1)]
    assert not any("\n" in x for x in cases)
    arrays = {
        "words": array("B", "\n".join(words).encode("utf-8")),
        "uni": i32(m._counts), "cum": i32(m.cum),
        "bi_keys": i32(m.bi._keys), "bi_tot": i32(m.bi._tot), "bi_off": i32(m.bi._off),
        "bi_w": i32(m.bi._wid), "bi_n": i32(m.bi._n),
        "tri_ka": array("i", (k >> 32 for k in tk)), "tri_kb": array("i", (k & 0xFFFFFFFF for k in tk)),
        "tri_tot": i32(m.tri._tot), "tri_off": i32(m.tri._off), "tri_w": i32(m.tri._wid), "tri_n": i32(m.tri._n),
        "case_keys": i32(m.case._keys), "case": array("B", "\n".join(cases).encode("utf-8")),
    }
    return arrays, meta


DELTA = ("cum", "bi_keys", "bi_off", "tri_ka", "tri_off", "case_keys")  # неубывающие: храним разности


def delta(a: array) -> array:
    out = array("i", a)
    for i in range(len(out) - 1, 0, -1):
        out[i] -= out[i - 1]
    return out


def write(path: Path, arrays: dict, meta: dict) -> int:
    dl = [k for k in DELTA if k in arrays and list(arrays[k]) == sorted(arrays[k])]
    arrays = {k: delta(a) if k in dl else a for k, a in arrays.items()}
    head = {"meta": meta, "delta": dl, "arrays": [[k, a.typecode, len(a)] for k, a in arrays.items()]}
    parts = [MAGIC, json.dumps(head, ensure_ascii=False).encode("utf-8") + b"\n"]
    pos = sum(len(p) for p in parts)
    for a in arrays.values():
        pad = (-pos) % 4  # массивы int32 с границы 4 байт: браузер читает их без копии
        parts.append(b"\0" * pad)
        if sys.byteorder != "little":
            a = array(a.typecode, a)
            a.byteswap()
        b = a.tobytes()
        parts.append(b)
        pos += pad + len(b)
    raw = b"".join(parts)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "wb") as f:
        f.write(gzip.compress(raw, 9, mtime=0))
    os.replace(tmp, path)
    return len(raw)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    src = Path(argv[0]) if argv else Path(os.environ.get("USERPROFILE", str(Path.home()))) / ".halfword" / "pub_model.hwc"
    dst = Path(argv[1]) if len(argv) > 1 else Path(__file__).resolve().parents[1] / "docs" / "model" / "pub.hwm.gz"
    arrays, meta = build(src)
    raw = write(dst, arrays, meta)
    man = {"file": dst.name, "bytes": dst.stat().st_size, "raw": raw, "words": meta["words"]}
    dst.with_name("pub.json").write_text(json.dumps(man), encoding="utf-8")  # размер для полоски загрузки
    print(f"{dst}: {raw / 1e6:.1f} МБ без сжатия, {dst.stat().st_size / 1e6:.1f} МБ gzip; слов {meta['words']:,}")


if __name__ == "__main__":
    main()
