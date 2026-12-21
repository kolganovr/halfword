"""Стенд автоисправления опечаток: пары "чистое предложение / с опечатками" -> по типам опечаток доля исправленных
верно, неверно и пропущенных, плюс ложные замены верных слов на 1000 слов.

Источники пар: файлы TSV (id, предложение) — чистый и испорченный с теми же id (--pairs "чистый|испорченный", можно
несколько), и синтетический шум halfword.noise по открытому корпусу стенда (--noise доля, --seeds N).
Запуск: python -m halfword.evaluate_autocorrect [--pairs "a.tsv|b.tsv" ...] [--noise 0.15] [--vibe light medium heavy] [--seeds 3] [--set k=v ...]
"""
from __future__ import annotations

import argparse
import difflib
import gzip
import json
import random
import re
import time
from collections import Counter, defaultdict
from pathlib import Path

from . import autocorrect as AC
from . import noise, typo

TOK_RE = re.compile(r"[^\W\d_]+(?:-[^\W\d_]+)*")
END_RE = re.compile(r"(^|[.!?…])[\"»)\s]*$")
OPEN = Path(__file__).resolve().parent.parent / "tests" / "fixtures" / "bench_open_ru.tsv.gz"


def classify(clean: str, bad: str, zipf) -> str:
    c, b = clean.lower(), bad.lower()
    if zipf(b) > 0:
        return "real_word"
    if typo.is_edit1(c, b):
        if len(c) == len(b):
            diff = [i for i in range(len(c)) if c[i] != b[i]]
            if len(diff) == 2:
                return "swap"
            return "near" if b[diff[0]] in typo.neighbors(c[diff[0]]) else "sub"
        if len(b) < len(c):
            return "omit"
        i = next((k for k in range(len(c)) if c[k] != b[k]), len(c))
        ins = b[i]
        if (i and b[i - 1] == ins) or (i + 1 < len(b) and b[i + 1] == ins):
            return "double"
        return "extra"
    return "two+"


def sentence_starts(text: str) -> list[bool]:
    """Для каждого слова: начинает ли оно предложение (начало текста или перед ним . ! ? …)."""
    return [m.start() == 0 or bool(END_RE.search(text[:m.start()])) for m in TOK_RE.finditer(text)]


def load_pairs(spec: str) -> list[tuple[str, str]]:
    a, b = spec.split("|", 1)
    def read(p):
        out = {}
        for line in Path(p).read_text(encoding="utf-8").splitlines():
            k, _, s = line.partition("\t")
            if s:
                out[k.strip()] = s.strip()
        return out
    A, B = read(a), read(b)
    return [(A[k], B[k]) for k in A if k in B]


def open_sentences() -> list[str]:
    with gzip.open(OPEN, "rt", encoding="utf-8") as f:
        return [line.rstrip("\n").split("\t")[-1] for line in f]


def noise_pairs(sents: list[str], rate: float, seed: int) -> list[tuple[str, str]]:
    out = []
    for i, s in enumerate(sents):
        pl = noise.plan(s, rate, seed=seed * 100003 + i)
        bad = s
        for pos in sorted(pl, reverse=True):
            w, t = pl[pos]
            bad = bad[:pos] + t + bad[pos + len(w):]
        out.append((s, bad))
    return out


def vibe_pairs(sents: list[str], level: str, seed: int) -> list[tuple[str, str]]:
    return [(s, noise.vibe(s, level, seed=seed * 100003 + i)) for i, s in enumerate(sents)]


def norm(w: str) -> str:
    return w.lower().replace("ё", "е")


def simulate(bad: str, corr) -> tuple[str, list[tuple[str, str]], list[float]]:
    """Прогоняет текст слева направо через исправитель, подавая в контекст уже исправленные слова."""
    starts = sentence_starts(bad)
    ctx: list[str] = []
    pairs: list[tuple[str, str]] = []
    times_ms: list[float] = []
    parts: list[str] = []
    prev_end = 0
    for i, m in enumerate(TOK_RE.finditer(bad)):
        tok = m.group()
        t = time.perf_counter()
        fx = corr.correct(tok, list(ctx), start=starts[i])
        times_ms.append((time.perf_counter() - t) * 1000)
        out = fx.word if fx and fx.word else tok
        parts.append(bad[prev_end:m.start()])
        parts.append(out)
        prev_end = m.end()
        pairs.append((tok, out))
        ctx.append(out.lower())
    parts.append(bad[prev_end:])
    return "".join(parts), pairs, times_ms


def _typo_stats(c: Counter) -> dict:
    n = c["fixed"] + c["wrong"] + c["missed"]
    return {
        "n": n,
        "fixed%": round(100 * c["fixed"] / max(n, 1), 1),
        "wrong%": round(100 * c["wrong"] / max(n, 1), 1),
        "missed%": round(100 * c["missed"] / max(n, 1), 1),
    }


def run_text(pairs, corr) -> dict:
    """Оценка исправителя на целых текстах: точность до/после, опечатки по длине слова, ложные замены и пробелы."""
    clean_total = 0
    eq_before = 0
    eq_after = 0
    clean_words = 0
    false = 0
    typo_tot: Counter = Counter()
    by_len: dict[str, Counter] = {b: Counter() for b in ("<=6", "7-9", "10+")}
    space_n = 0
    space_fixed = 0
    t_ms: list[float] = []

    for clean, bad in pairs:
        ct = TOK_RE.findall(clean)
        out_text, tok_pairs, times = simulate(bad, corr)
        t_ms.extend(times)
        bt = [typed for typed, _ in tok_pairs]
        ot = TOK_RE.findall(out_text)
        cn = [norm(w) for w in ct]
        bn = [norm(w) for w in bt]
        on = [norm(w) for w in ot]
        clean_total += len(cn)

        sm_out = difflib.SequenceMatcher(a=cn, b=on, autojunk=False)
        out_eq: set[int] = set()
        for op, a0, a1, _b0, _b1 in sm_out.get_opcodes():
            if op == "equal":
                out_eq.update(range(a0, a1))
        eq_after += len(out_eq)

        sm_bad = difflib.SequenceMatcher(a=cn, b=bn, autojunk=False)
        for op, a0, a1, b0, b1 in sm_bad.get_opcodes():
            if op == "equal":
                eq_before += a1 - a0
                for k in range(b1 - b0):
                    typed, out = tok_pairs[b0 + k]
                    clean_words += 1
                    if out != typed:
                        false += 1
            elif op == "replace" and a1 - a0 == b1 - b0:
                for k in range(a1 - a0):
                    c = ct[a0 + k]
                    typed, out = tok_pairs[b0 + k]
                    bkt = "<=6" if len(c) <= 6 else ("7-9" if len(c) <= 9 else "10+")
                    if out == typed:
                        res = "missed"
                    elif norm(out) == norm(c):
                        res = "fixed"
                    else:
                        res = "wrong"
                    typo_tot[res] += 1
                    by_len[bkt][res] += 1
            else:
                space_n += a1 - a0
                space_fixed += sum(1 for i in range(a0, a1) if i in out_eq)

    t_ms.sort()
    acc_before = round(100 * eq_before / max(clean_total, 1), 1)
    acc_after = round(100 * eq_after / max(clean_total, 1), 1)
    return {
        "acc_before": acc_before,
        "acc_after": acc_after,
        "delta": round(acc_after - acc_before, 1),
        "clean_tokens": clean_total,
        "typo": _typo_stats(typo_tot),
        "by_len": {b: _typo_stats(by_len[b]) for b in ("<=6", "7-9", "10+")},
        "false_per_1000": round(1000 * false / max(clean_words, 1), 2),
        "clean_words": clean_words,
        "false": false,
        "space_n": space_n,
        "space_fixed%": round(100 * space_fixed / max(space_n, 1), 1),
        "p50_ms": round(t_ms[len(t_ms) // 2], 2) if t_ms else 0,
        "p95_ms": round(t_ms[int(len(t_ms) * 0.95)], 2) if t_ms else 0,
    }


def run(pairs, corr: AC.Corrector) -> dict:
    st = defaultdict(Counter)
    words = 0
    false = 0
    t_ms = []
    examples = defaultdict(list)
    for clean, bad in pairs:
        ct, bt = TOK_RE.findall(clean), TOK_RE.findall(bad)
        starts = sentence_starts(clean)
        sm = difflib.SequenceMatcher(a=[w.lower() for w in ct], b=[w.lower() for w in bt], autojunk=False)
        ctx_all = [w.lower() for w in ct]
        for op, a0, a1, b0, b1 in sm.get_opcodes():
            if op == "equal":
                for k in range(b1 - b0):
                    w = bt[b0 + k]
                    words += 1
                    t = time.perf_counter()
                    fx = corr.correct(w, ctx_all[:a0 + k], start=starts[a0 + k])
                    t_ms.append((time.perf_counter() - t) * 1000)
                    if fx and fx.word:
                        false += 1
                        if len(examples["false"]) < 30:
                            examples["false"].append((w, fx.word))
            elif op == "replace" and a1 - a0 == b1 - b0:
                for k in range(a1 - a0):
                    c, w = ct[a0 + k], bt[b0 + k]
                    kind = classify(c, w, corr.zipf)
                    t = time.perf_counter()
                    fx = corr.correct(w, ctx_all[:a0 + k], start=starts[a0 + k])
                    t_ms.append((time.perf_counter() - t) * 1000)
                    got = fx.word if fx and fx.word else ""
                    if not got:
                        res = "missed"
                    elif got.lower().replace("ё", "е") == c.lower().replace("ё", "е"):
                        res = "fixed"
                    else:
                        res = "wrong"
                    st[kind][res] += 1
                    if res != "fixed" and kind != "real_word" and len(examples[kind]) < 12:
                        examples[kind].append((c, w, got))
            else:
                st["space"]["n"] += max(a1 - a0, b1 - b0)
    t_ms.sort()
    tot = Counter()
    for k, v in st.items():
        if k not in ("real_word", "space"):
            tot.update(v)
    n = sum(tot.values())
    return {
        "nonword": {"n": n, "fixed%": round(100 * tot["fixed"] / max(n, 1), 1),
                    "wrong%": round(100 * tot["wrong"] / max(n, 1), 1),
                    "missed%": round(100 * tot["missed"] / max(n, 1), 1)},
        "false_per_1000": round(1000 * false / max(words, 1), 2), "clean_words": words, "false": false,
        "by_type": {k: dict(v) for k, v in sorted(st.items())},
        "p50_ms": round(t_ms[len(t_ms) // 2], 2) if t_ms else 0,
        "p95_ms": round(t_ms[int(len(t_ms) * 0.95)], 2) if t_ms else 0,
        "examples": {k: v for k, v in examples.items()},
    }


def make_corrector(params: AC.Params, pub: bool = True, use_lm: bool = True, morph: bool = True) -> AC.Corrector:
    from . import config as C
    known = None
    if pub:
        try:
            from .compact import load_base
            base = load_base(C.pub_model_path(C.Config.load()))
            uni = base.uni
            import math
            def known(w, uni=uni):
                c = uni.get(w, 0)
                return 1.5 + math.log10(c) if c >= params_pub_min else 0.0
        except Exception as e:  # нет общей модели — только словари
            print("общая модель не загрузилась:", e)
    lmod = None
    if use_lm:
        from . import lm
        lmod = lm.load()
    is_word = None
    if morph:
        from . import morph as M
        is_word = M.is_word if M.available() else None
    return AC.Corrector(typo.default_lexicons(), known=known, lm=lmod, params=params, is_word=is_word)


params_pub_min = 3


def main(argv=None):
    global params_pub_min
    ap = argparse.ArgumentParser()
    ap.add_argument("--pairs", nargs="*", default=[])
    ap.add_argument("--noise", type=float, default=0.15)
    ap.add_argument("--vibe", choices=tuple(noise.VIBE), nargs="*", default=[])
    ap.add_argument("--seeds", type=int, default=3)
    ap.add_argument("--sents", type=int, default=1500)
    ap.add_argument("--set", nargs="*", default=[])
    ap.add_argument("--no-pub", action="store_true")
    ap.add_argument("--no-lm", action="store_true")
    ap.add_argument("--pub-min", type=int, default=3)
    ap.add_argument("--examples", action="store_true")
    a = ap.parse_args(argv)
    params_pub_min = a.pub_min
    p = AC.Params()
    for kv in a.set:
        k, v = kv.split("=")
        cur = getattr(p, k)
        setattr(p, k, v.lower() in ("1", "true", "yes", "on") if isinstance(cur, bool) else type(cur)(v))
    corr = make_corrector(p, pub=not a.no_pub, use_lm=not a.no_lm)
    t = time.time()
    corr.index()
    print(f"индекс двух правок: {len(corr.index().words)} слов, {len(corr.index().keys)} записей, {time.time() - t:.1f} с")
    sets = {}
    for spec in a.pairs:
        sets[Path(spec.split("|")[-1]).stem] = load_pairs(spec)
    sents = None
    if (a.noise > 0 or a.vibe) and a.seeds:
        sents = open_sentences()
        random.Random(11).shuffle(sents)
        sents = sents[-a.sents:]
    if a.noise > 0 and sents is not None:
        for s in range(1, a.seeds + 1):
            sets[f"noise_s{s}"] = noise_pairs(sents, a.noise, s)
    vibe_sets = {}
    if a.vibe and sents is not None:
        for level in a.vibe:
            for s in range(1, a.seeds + 1):
                vibe_sets[f"vibe_{level}_s{s}"] = vibe_pairs(sents, level, s)
    out = {}
    for name, pairs in sets.items():
        r = run(pairs, corr)
        if not a.examples:
            r.pop("examples")
        out[name] = r
        print(name, json.dumps(r, ensure_ascii=False))
    for name, pairs in vibe_sets.items():
        r = run_text(pairs, corr)
        out[name] = r
        print(name, json.dumps(r, ensure_ascii=False))
    return out


if __name__ == "__main__":
    main()
