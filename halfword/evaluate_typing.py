"""Стенд набора с раскладкой окна: как человек печатает, переключая Alt+Shift, и как Halfword исправляет.

python -X utf8 -m halfword.evaluate_typing [--set scenarios|mixed|public|all] [--seed 1] [--show fail|all]
                                           [--enter] [--inword] [--try "a=1;b=2"] [--json]

В отличие от evaluate_layout (там исправленное слово считается набранным верно и дальше «всё хорошо»), здесь
живая модель: у окна своя раскладка, человек переключает её сам по своему представлению о ней, а Halfword
переключает её после автозамены. Поэтому видно, например, что исправление короткого «b» → «и» посреди
английских слов переводит окно на русский, и следующее английское слово набирается кириллицей.

Модель человека: перед словом другого языка он нажимает переключение (Alt+Shift, две раскладки по кругу), если
думает, что сейчас не та. Ошибки задаются метками (см. tests/fixtures/layout/scenarios.txt):
~ забыл нажать (думает, что нажал); ^ не переключался ради короткого слова; ! заметил и переключил сам;
раскладка окна в начале строки может отличаться от языка первого слова. С --enter сообщение кончается Enter:
последнее слово исправляется без пробела после него (как в приложении, T-158).

Итог сценария — «верно», если текст в поле совпал с задуманным. Печатаются доли по категориям; личных
текстов стенд не читает.
"""
from __future__ import annotations

import argparse
import json
import random
import re
import sys
from collections import defaultdict
from dataclasses import dataclass, replace
from pathlib import Path

from .layout import KeyMap, LayoutDetector, Lexicon, Params

FIXTURES = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "layout"
KM = KeyMap()
LAT_RE = re.compile(r"[A-Za-z]")
CYR_RE = re.compile(r"[А-Яа-яЁё]")
SHORT = 3  # «короткое» слово для острова: столько букв и меньше


@dataclass
class Scenario:
    cat: str
    start_ru: bool     # раскладка окна в начале
    words: list        # (слово как задумано, метка "" | "~" | "^" | "!")

    @property
    def want(self) -> str:
        return " ".join(w for w, _m in self.words)


def lang(word: str) -> bool | None:
    """True — русское слово, False — английское, None — без букв или смешанное."""
    cyr, lat = bool(CYR_RE.search(word)), bool(LAT_RE.search(word))
    return None if cyr == lat else cyr


def parse(line: str) -> Scenario | None:
    line = line.strip()
    if not line or line.startswith("#"):
        return None
    cat, start, text = (x.strip() for x in line.split("|", 2))
    words = []
    for w in text.split():
        m = w[0] if w[0] in "~^!" and len(w) > 1 else ""
        words.append((w[len(m):], m))
    return Scenario(cat, start == "ru", words)


def load_scenarios() -> list[Scenario]:
    text = (FIXTURES / "scenarios.txt").read_text(encoding="utf-8")
    return [s for s in map(parse, text.splitlines()) if s]


def type_word(text: str, w: str, want_ru: bool | None, actual: bool, det: LayoutDetector, trace: list | None):
    """Слово по буквам с автозаменой посреди слова (T-176) → (текст, раскладка окна)."""
    for ch in w:
        text += ch if want_ru is None or actual == want_ru else KM.convert(ch, actual)
        f = det.detect_inword(text)
        if f is not None:
            text, actual = text[:len(text) - f.erase] + f.insert, f.to_cyr
            if trace is not None:
                trace.append((f.original, f.insert, f.to_cyr))
    return text, actual


def type_message(sc: Scenario, det: LayoutDetector, trace: list | None = None, enter: bool = False,
                 inword: bool = False) -> str:
    """Набрать сообщение; после каждого пробела — автозамена детектора.

    enter=False: после последнего слова тоже пробел (сообщение будто продолжается — итог по всем словам);
    enter=True: последнее слово уходит с Enter: исправляется без пробела после него (detect_end), как в приложении."""
    actual, belief = sc.start_ru, None
    text = ""
    n = len(sc.words)
    for i, (w, mark) in enumerate(sc.words):
        lw = lang(w)
        if lw is not None:
            if belief is None:
                belief = lw  # первое слово: человек уверен, что раскладка нужная
            if mark == "!":
                actual = not actual
                belief = lw
            elif lw != belief:
                if mark == "~":
                    belief = lw          # забыл нажать, но думает, что нажал
                elif mark == "^":
                    pass                 # не переключался: после слова думает, что раскладка прежняя
                else:
                    actual = not actual
                    belief = lw
        want_ru = lw if lw is not None and mark != "^" else belief
        if mark == "^":
            want_ru = lw  # слово задумано на своём языке, но набрано в раскладке окна
        typed = w if want_ru is None or actual == want_ru else KM.convert(w, actual)
        if inword:
            text, actual = type_word(text, w, want_ru, actual, det, trace)
        else:
            text += typed
        if i == n - 1 and enter:
            f = det.detect_end(text)  # Enter: последнее слово исправляется без пробела (T-158), как в приложении
            if f is not None and f.auto:
                text = text[:len(text) - f.erase] + f.insert
                if trace is not None:
                    trace.append((f.original, f.insert, f.to_cyr if f.switch else None))
            break
        text += " "
        f = det.detect(text)
        if f is not None and f.auto:
            text = text[:len(text) - f.erase] + f.insert
            to = f.to_cyr if getattr(f, "switch", True) else None
            if to is not None:
                actual = to
            if trace is not None:
                trace.append((f.original, f.insert, to))
    return text.rstrip(" ") if not enter else text


def make_generated(messages: list[str], seed: int) -> list[Scenario]:
    """Из сообщений: чистый набор, неверная раскладка в начале, забытое нажатие на стыке, остров."""
    rng = random.Random(f"typing:{seed}")
    out = []
    for msg in messages:
        ws = msg.split()
        if len(ws) < 3:
            continue
        langs = [lang(w) for w in ws]
        first = next((l for l in langs if l is not None), None)
        if first is None:
            continue
        base = [(w, "") for w in ws]
        out.append(Scenario("clean", first, base))
        if langs[0] is not None and len(ws) >= 3:
            out.append(Scenario("start", not first, base))
        prev, bounds, islands = None, [], []
        for i, l in enumerate(langs):
            if l is None:
                continue
            if prev is not None and l != prev and i < len(ws) - 1:
                bounds.append(i)
                nxt = next((x for x in langs[i + 1:] if x is not None), None)
                if nxt == prev and sum(ch.isalpha() for ch in ws[i]) <= SHORT:
                    islands.append(i)
            prev = l
        if bounds:
            i = rng.choice(bounds)
            out.append(Scenario("after" if sum(ch.isalpha() for ch in ws[i]) <= SHORT else "boundary", first,
                                [(w, "~" if k == i else "") for k, w in enumerate(ws)]))
        for i in islands:
            out.append(Scenario("island", first, [(w, "^" if k == i else "") for k, w in enumerate(ws)]))
    return out


def run(scs: list[Scenario], det: LayoutDetector, show: str | None = None, enter: bool = False,
        inword: bool = False) -> dict:
    by = defaultdict(lambda: [0, 0])
    fails = []
    for sc in scs:
        tr: list = []
        got = type_message(sc, det, tr, enter, inword)
        ok = got == sc.want
        by[sc.cat][0] += 1
        by[sc.cat][1] += ok
        if show == "all" or (show == "fail" and not ok):
            fails.append((sc.cat, sc.want, got, tr))
    errs = [k for k in by if k != "clean"]
    tot = sum(by[k][0] for k in errs)
    good = sum(by[k][1] for k in errs)
    return {"by_cat": {k: {"n": v[0], "ok": v[1], "rate": v[1] / v[0]} for k, v in sorted(by.items())},
            "errors_fixed": good / tot if tot else None,
            "clean_spoiled": (by["clean"][0] - by["clean"][1]) if "clean" in by else 0,
            "clean_n": by["clean"][0] if "clean" in by else 0, "shown": fails}


def main(argv=None):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, OSError):
        pass
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--set", default="scenarios", choices=("scenarios", "mixed", "public", "all"))
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--show", choices=("fail", "all"))
    ap.add_argument("--try", dest="tries", action="append", default=[])
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--enter", action="store_true", help="последнее слово с Enter: исправление без пробела (как в приложении)")
    ap.add_argument("--inword", action="store_true", help="автозамена и посреди слова (настройка layout_inword)")
    args = ap.parse_args(argv)
    ru, en = Lexicon.load("ru"), Lexicon.load("en")
    det = LayoutDetector(ru, en)
    sets = ["scenarios", "mixed", "public"] if args.set == "all" else [args.set]
    out = []
    for name in sets:
        if name == "scenarios":
            scs = load_scenarios()
        elif name == "mixed":
            from .mixed_text import mixed_messages
            scs = make_generated(mixed_messages(args.seed), args.seed)
        else:
            msgs = [l.strip() for fn in ("clean_ru.txt", "clean_en.txt", "hard_ru.txt", "hard_en.txt")
                    for l in (FIXTURES / fn).read_text(encoding="utf-8").splitlines() if l.strip()]
            scs = make_generated(msgs, args.seed)
        for spec in ["", *args.tries]:
            over = {k: json.loads(v) for k, v in (x.split("=", 1) for x in spec.split(";") if x)}
            det.p = replace(Params(), **over)
            det._cache.clear()
            r = run(scs, det, args.show, args.enter, args.inword) | {"set": name, "params": over}
            out.append(r)
            if args.json:
                continue
            cats = "  ".join(f"{k} {v['ok']}/{v['n']}" for k, v in r["by_cat"].items())
            ef = r["errors_fixed"]
            print(f"{name:9} {spec or 'как есть':28} ошибки исправлены {100 * ef:.1f}%  испорчено чистых "
                  f"{r['clean_spoiled']}/{r['clean_n']}  | {cats}")
            for cat, want, got, tr in r["shown"]:
                print(f"   [{cat}] {want!r}\n      -> {got!r}  {tr}")
    if args.json:
        print(json.dumps([{k: v for k, v in r.items() if k != "shown"} for r in out], ensure_ascii=False))


if __name__ == "__main__":
    main()
