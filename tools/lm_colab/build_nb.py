"""Собирает halfword_lm.ipynb из halfword_lm.py (ячейки разделены строками '# %%')."""
import json
from pathlib import Path

here = Path(__file__).parent
src = (here / "halfword_lm.py").read_text(encoding="utf-8")
cells = []
for part in src.split("# %%")[1:]:
    head, _, body = part.partition("\n")
    if head.strip() == "[markdown]":
        lines = [ln[2:] if ln.startswith("# ") else ln.lstrip("#") for ln in body.strip().splitlines()]
        cells.append({"cell_type": "markdown", "metadata": {}, "source": "\n".join(lines)})
    else:
        code = ("# " + head.strip() + "\n" + body).rstrip() + "\n"
        cells.append({"cell_type": "code", "metadata": {}, "execution_count": None, "outputs": [], "source": code})
nb = {"cells": cells, "metadata": {"colab": {"provenance": []}, "accelerator": "GPU",
                                   "kernelspec": {"name": "python3", "display_name": "Python 3"},
                                   "language_info": {"name": "python"}}, "nbformat": 4, "nbformat_minor": 5}
out = here / "halfword_lm.ipynb"
out.write_text(json.dumps(nb, ensure_ascii=False, indent=1), encoding="utf-8")
print(out.name, len(cells), "ячеек", out.stat().st_size, "байт")
