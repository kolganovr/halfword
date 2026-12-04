"""Сверка веб-песочницы с Python: подсказки hw.js и Predictor на общей модели на каждом шаге набора фраз.

python -X utf8 tools/compare_web.py            # фразы из tools/compare_phrases.json (выдуманные)
Нужны: ~/.halfword/pub_model.hwc, docs/model/pub.hwm.gz (tools/export_web_model.py), Node 18+.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from halfword.compact import load_base  # noqa: E402
from halfword.model import Predictor, UserModel  # noqa: E402
from halfword import typo  # noqa: E402


def sandbox_predictor(base) -> Predictor:
    """Общая модель и словарь языка, без опечаток и раскладки. Пороги ниже, чем у общего уровня в приложении
    (там 0.6/0.6/2, D-048): на стенде 04.12 0.25 со словарём дал в 4 раза больше подсказок и больше экономии."""
    p = Predictor(base, UserModel())
    p.min_conf_word, p.min_conf_next, p.min_support = 0.25, 0.25, 2
    p.short_penalty, p.min_insert, p.next_min_tri = 0.02, 2, 1
    p.doc_weight, p.typo_penalty, p.layout_fix = 0.0, 0.0, False
    p.lexicons = typo.default_lexicons()
    return p


def main():
    hwc = Path(os.environ.get("USERPROFILE", str(Path.home()))) / ".halfword" / "pub_model.hwc"
    phrases = json.loads((ROOT / "tools" / "compare_phrases.json").read_text(encoding="utf-8"))
    p = sandbox_predictor(load_base(hwc))
    ref = []
    for ph in phrases:
        for i in range(1, len(ph) + 1):
            s = p.suggest(ph[:i])
            ref.append([ph[:i], None if s is None else [s.insert, s.word, s.level, s.whole_word, s.confidence]])
    out = ROOT / "tools" / ".compare_ref.json"
    out.write_text(json.dumps(ref, ensure_ascii=False), encoding="utf-8")
    r = subprocess.run(["node", str(ROOT / "tools" / "compare_web.mjs"), str(out)], capture_output=True,
                       encoding="utf-8", errors="replace")
    print(r.stdout + r.stderr)
    out.unlink()
    sys.exit(r.returncode)


if __name__ == "__main__":
    main()
