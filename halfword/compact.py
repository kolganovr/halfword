"""Компактная замороженная модель (T-092 шаг 3): те же счёты, что у BaseModel, но в плоских массивах.

Зачем: общая модель clean_k8 в словарях Python занимает ~420 МБ памяти, в массивах ~60 МБ, и читается
без pickle (pickle при загрузке может выполнить чужой код — для раздаваемого файла это недопустимо).
Интерфейс тот же, что нужен Predictor: uni / bi / tri / case как словари на чтение, vocab, cum,
prefix_range, top_words. Ответы совпадают с BaseModel до бита (tests/test_compact.py, сверка на стенде).

Файл: строка MAGIC, строка JSON с описанием массивов, затем сами массивы подряд (little-endian).
Слова — один utf-8 блоб со смещениями; поиск слова — хеш-таблица по crc32 (стабилен между запусками).
Порядок слов: сначала vocab (слова униграмм без «<», по алфавиту), потом служебные слова униграмм
(<num>), потом слова, которых нет в униграммах (<s> из контекстов) — номер слова < n_uni значит «есть в uni».
"""
from __future__ import annotations

import bisect
import heapq
import json
import sys
import zlib
from array import array
from pathlib import Path

MAGIC = b"HALFWORD-COMPACT-1\n"
_CACHE_MAX = 4096


def _pick_code(values, signed=True) -> str:
    """Самый узкий тип array, в который влезают все значения (целые); дробные — 'd'."""
    if any(isinstance(v, float) for v in values):
        return "d"
    lo, hi = (min(values), max(values)) if values else (0, 0)
    for code in ("i", "q"):
        a = array(code)
        bits = a.itemsize * 8
        if -(1 << (bits - 1)) <= lo and hi < (1 << (bits - 1)):
            return code
    raise OverflowError("счёт не влезает в 64 бита")


def _arr(code: str, values) -> array:
    return array(code, values)


class _Words:
    """Слова одним блобом: номер → слово, слово → номер (хеш-таблица)."""

    def __init__(self, blob: bytes, off: array, table: array):
        self.blob, self.off, self.table = blob, off, table
        self.mask = len(table) - 1
        self.n = len(off) - 1

    def word(self, i: int) -> str:
        off = self.off
        return self.blob[off[i]:off[i + 1]].decode("utf-8")

    def find(self, w: str) -> int:
        """Номер слова или -1."""
        try:
            b = w.encode("utf-8")
        except UnicodeEncodeError:  # одиночный суррогат из буфера обмена: такого слова в модели нет
            return -1
        mask, table, off, blob = self.mask, self.table, self.off, self.blob
        s = zlib.crc32(b) & mask
        while True:
            j = table[s]
            if j == 0:
                return -1
            j -= 1
            if blob[off[j]:off[j + 1]] == b:
                return j
            s = (s + 1) & mask


class _Uni:
    """Словарь униграмм на чтение: слово → счёт."""

    def __init__(self, words: _Words, counts: array, n_uni: int):
        self._w, self._c, self._n = words, counts, n_uni

    def get(self, w, default=None):
        i = self._w.find(w)
        return self._c[i] if 0 <= i < self._n else default

    def __getitem__(self, w):
        i = self._w.find(w)
        if 0 <= i < self._n:
            return self._c[i]
        raise KeyError(w)

    def __contains__(self, w):
        return 0 <= self._w.find(w) < self._n

    def __len__(self):
        return self._n


class _Ngram:
    """Словарь би- или триграмм на чтение: контекст → (сумма, [(слово, счёт)] по убыванию)."""

    def __init__(self, words: _Words, keys: array, tot: array, off: array, w: array, n: array, order: int):
        self._words, self._keys, self._tot, self._off, self._wid, self._n = words, keys, tot, off, w, n
        self._order = order
        self._cache: dict[str, tuple] = {}

    def _row(self, key: str) -> int:
        find = self._words.find
        if self._order == 1:
            k = find(key)
            if k < 0:
                return -1
        else:
            a, sep, b = key.partition(" ")
            if not sep or " " in b:
                return -1
            ia = find(a)
            if ia < 0:
                return -1
            ib = find(b)
            if ib < 0:
                return -1
            k = (ia << 32) | ib
        keys = self._keys
        j = bisect.bisect_left(keys, k)
        return j if j < len(keys) and keys[j] == k else -1

    def get(self, key, default=None):
        hit = self._cache.get(key)
        if hit is not None:
            return hit
        j = self._row(key)
        if j < 0:
            return default
        s, e = self._off[j], self._off[j + 1]
        word, wid, n = self._words.word, self._wid, self._n
        val = (self._tot[j], [(word(wid[i]), n[i]) for i in range(s, e)])
        if len(self._cache) >= _CACHE_MAX:
            self._cache.clear()
        self._cache[key] = val
        return val

    def __getitem__(self, key):
        val = self.get(key)
        if val is None:
            raise KeyError(key)
        return val

    def __contains__(self, key):
        return key in self._cache or self._row(key) >= 0

    def __len__(self):
        return len(self._keys)


class _Case:
    """Словарь «нижний регистр → как писать» на чтение."""

    def __init__(self, words: _Words, keys: array, off: array, blob: bytes):
        self._w, self._keys, self._off, self._blob = words, keys, off, blob

    def get(self, w, default=None):
        i = self._w.find(w)
        if i < 0:
            return default
        keys = self._keys
        j = bisect.bisect_left(keys, i)
        if j < len(keys) and keys[j] == i:
            return self._blob[self._off[j]:self._off[j + 1]].decode("utf-8")
        return default

    def __contains__(self, w):
        return self.get(w) is not None

    def __len__(self):
        return len(self._keys)


class _Vocab:
    """vocab как у BaseModel (отсортированные слова без «<»), но слова достаются из блоба по запросу."""

    def __init__(self, words: _Words, n: int):
        self._w, self._n = words, n

    def __len__(self):
        return self._n

    def __getitem__(self, i):
        if isinstance(i, slice):
            return [self._w.word(j) for j in range(*i.indices(self._n))]
        if i < 0:
            i += self._n
        if not 0 <= i < self._n:
            raise IndexError(i)
        return self._w.word(i)


class CompactBase:
    """Замороженная модель в массивах; для Predictor неотличима от BaseModel."""

    compact = True

    def __init__(self, arrays: dict, meta: dict):
        blob = arrays["words_blob"].tobytes()
        words = _Words(blob, arrays["words_off"], arrays["words_hash"])
        self._words = words
        self._counts = arrays["uni"]
        self.uni = _Uni(words, arrays["uni"], meta["n_uni"])
        self.bi = _Ngram(words, arrays["bi_keys"], arrays["bi_tot"], arrays["bi_off"], arrays["bi_w"],
                         arrays["bi_n"], 1)
        self.tri = _Ngram(words, arrays["tri_keys"], arrays["tri_tot"], arrays["tri_off"], arrays["tri_w"],
                          arrays["tri_n"], 2)
        self.case = _Case(words, arrays["case_keys"], arrays["case_off"], arrays["case_blob"].tobytes())
        self.vocab = _Vocab(words, meta["n_vocab"])
        self.cum = arrays["cum"]
        self.tokens = meta["tokens"]
        self.meta = meta

    # --- запросы, как у BaseModel ---
    def prefix_range(self, prefix: str) -> tuple[int, int]:
        lo = bisect.bisect_left(self.vocab, prefix)
        hi = bisect.bisect_left(self.vocab, prefix + "￿")
        return lo, hi

    def top_words(self, lo: int, hi: int, k: int) -> list[str]:
        """k самых частых слов vocab[lo:hi], при равенстве — раньше по алфавиту (как heapq.nlargest по списку)."""
        idx = heapq.nlargest(k, range(lo, hi), key=self._counts.__getitem__)
        word = self._words.word
        return [word(i) for i in idx]

    # --- файл ---
    @classmethod
    def load(cls, path: Path) -> "CompactBase":
        with open(path, "rb") as f:
            if f.readline() != MAGIC:
                raise ValueError(f"не компактная модель Halfword: {path}")
            head = json.loads(f.readline().decode("utf-8"))
            arrays = {}
            for name, code, n in head["arrays"]:
                a = array(code)
                if n:
                    a.fromfile(f, n)
                if sys.byteorder != "little":
                    a.byteswap()
                arrays[name] = a
        return cls(arrays, head["meta"])

    @staticmethod
    def write(path: Path, arrays: dict, meta: dict):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        head = {"meta": meta, "arrays": [[k, a.typecode, len(a)] for k, a in arrays.items()]}
        with open(tmp, "wb") as f:
            f.write(MAGIC)
            f.write(json.dumps(head, ensure_ascii=False).encode("utf-8") + b"\n")
            for a in arrays.values():
                if sys.byteorder != "little":
                    a = array(a.typecode, a)
                    a.byteswap()
                a.tofile(f)
        tmp.replace(path)

    @classmethod
    def from_base(cls, base) -> "CompactBase":
        """Собрать компактную модель из BaseModel (в памяти, без файла)."""
        arrays, meta = build_arrays(base)
        return cls(arrays, meta)


def build_arrays(base) -> tuple[dict, dict]:
    """BaseModel → (массивы, meta) для CompactBase."""
    uni = base.uni
    vocab = sorted(w for w in uni if not w.startswith("<"))
    service = sorted(w for w in uni if w.startswith("<"))
    extra = set()
    for k in base.bi:
        extra.add(k)
    for k in base.tri:
        extra.update(k.split(" "))
    for table in (base.bi, base.tri):
        for _t, lst in table.values():
            extra.update(w for w, _n in lst)
    extra.update(base.case)
    extra = sorted(w for w in extra if w not in uni)
    words = vocab + service + extra
    wid = {w: i for i, w in enumerate(words)}

    enc = [w.encode("utf-8") for w in words]
    off = [0]
    for b in enc:
        off.append(off[-1] + len(b))
    size = 1
    while size < 2 * len(words) + 1:
        size *= 2
    table = array("i", bytes(4 * size))
    mask = size - 1
    for i, b in enumerate(enc):
        s = zlib.crc32(b) & mask
        while table[s]:
            s = (s + 1) & mask
        table[s] = i + 1

    counts = [uni[w] for w in vocab + service]
    cum = [0]
    for w in vocab:
        cum.append(cum[-1] + uni[w])

    def pack(tbl, order):
        rows = []
        for k, (tot, lst) in tbl.items():
            if order == 1:
                key = wid[k]
            else:
                a, b = k.split(" ")
                key = (wid[a] << 32) | wid[b]
            rows.append((key, tot, lst))
        rows.sort(key=lambda r: r[0])
        keys = [r[0] for r in rows]
        tots = [r[1] for r in rows]
        offs, ws, ns = [0], [], []
        for _k, _t, lst in rows:
            for w, n in lst:
                ws.append(wid[w])
                ns.append(n)
            offs.append(len(ws))
        return (_arr("q" if order == 2 else "i", keys), _arr(_pick_code(tots), tots), _arr(_pick_code(offs), offs),
                _arr("i", ws), _arr(_pick_code(ns), ns))

    bi = pack(base.bi, 1)
    tri = pack(base.tri, 2)
    case_rows = sorted((wid[k], v) for k, v in base.case.items())
    cblob = [v.encode("utf-8") for _k, v in case_rows]
    coff = [0]
    for b in cblob:
        coff.append(coff[-1] + len(b))

    arrays = {
        "words_blob": array("B", b"".join(enc)), "words_off": _arr(_pick_code(off), off), "words_hash": table,
        "uni": _arr(_pick_code(counts), counts), "cum": _arr(_pick_code(cum), cum),
        "bi_keys": bi[0], "bi_tot": bi[1], "bi_off": bi[2], "bi_w": bi[3], "bi_n": bi[4],
        "tri_keys": tri[0], "tri_tot": tri[1], "tri_off": tri[2], "tri_w": tri[3], "tri_n": tri[4],
        "case_keys": _arr("i", [k for k, _v in case_rows]), "case_off": _arr(_pick_code(coff), coff),
        "case_blob": array("B", b"".join(cblob)),
    }
    meta = {"n_vocab": len(vocab), "n_uni": len(vocab) + len(service), "tokens": base.tokens,
            "words": len(words)}
    return arrays, meta


def _src_stamp(path: Path) -> list[int]:
    st = Path(path).stat()
    return [st.st_size, st.st_mtime_ns]


def convert(src: Path, dst: Path) -> dict:
    """pickle BaseModel → компактный файл. → meta. pickle читается только здесь, один раз, из своего файла."""
    from .model import BaseModel
    stamp = _src_stamp(src)  # до чтения: подменили pickle во время перевода — следующая загрузка переведёт снова
    arrays, meta = build_arrays(BaseModel.load(Path(src)))
    meta["src"] = stamp
    CompactBase.write(Path(dst), arrays, meta)
    return meta


def read_meta(path: Path) -> dict:
    with open(path, "rb") as f:
        if f.readline() != MAGIC:
            raise ValueError(f"не компактная модель Halfword: {path}")
        return json.loads(f.readline().decode("utf-8"))["meta"]


def is_fresh(pkl: Path, hwc: Path) -> bool:
    """Компактная копия соответствует pickle. По отпечатку (размер, mtime) исходника: откат на prev.pkl
    возвращает файл со старым mtime, сравнение «копия новее» его бы пропустило (T-104)."""
    try:
        meta = read_meta(hwc)
    except (OSError, ValueError):
        return False
    if "src" in meta:
        return meta["src"] == _src_stamp(pkl)
    return hwc.stat().st_mtime >= pkl.stat().st_mtime  # копии до T-104 без отпечатка


def load_frozen(path: Path):
    """Замороженная модель для программы (общая и своя, T-104): рядом с pickle лежит компактная копия —
    берём её; нет или устарела — переводим pickle в отдельном процессе, дальше читается только она.
    Словари pickle в памяти программы: своя модель ~200 МБ, общая ~420 МБ; в массивах в разы меньше."""
    path = Path(path)
    if path.suffix == ".pkl":
        hwc = path.with_suffix(".hwc")
        if not is_fresh(path, hwc):
            convert_in_subprocess(path, hwc)
        path = hwc
    return load_base(path)


load_pub = load_frozen


def convert_in_subprocess(src: Path, dst: Path):
    """Перевод в отдельном процессе: словари pickle (~0.4 ГБ) уходят из памяти вместе с ним,
    а не остаются в куче программы до перезапуска. Не вышло — переводим здесь же."""
    import subprocess
    exe = Path(sys.executable)
    if exe.name.lower() == "pythonw.exe" and exe.with_name("python.exe").exists():
        exe = exe.with_name("python.exe")
    pkg_root = str(Path(__file__).resolve().parent.parent)
    try:
        r = subprocess.run([str(exe), "-X", "utf8", "-m", "halfword.compact", str(src), str(dst)], cwd=pkg_root,
                           capture_output=True, encoding="utf-8", errors="replace", timeout=600,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if r.returncode == 0 and Path(dst).exists():
            return
    except (OSError, subprocess.SubprocessError):
        pass
    convert(src, dst)


if __name__ == "__main__":
    if len(sys.argv) != 3:
        raise SystemExit("python -m halfword.compact <pub_model.pkl> <pub_model.hwc>")
    m = convert(Path(sys.argv[1]), Path(sys.argv[2]))
    print(f"готово: {m['words']:,} слов -> {sys.argv[2]}")


def load_base(path: Path):
    """Модель по файлу: компактная (по сигнатуре) или старый pickle."""
    path = Path(path)
    with open(path, "rb") as f:
        head = f.read(len(MAGIC))
    if head == MAGIC:
        return CompactBase.load(path)
    from .model import BaseModel
    return BaseModel.load(path)
