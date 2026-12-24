from __future__ import annotations

import json
import logging
import math
import os
import re
from dataclasses import dataclass, field, fields, asdict
from pathlib import Path

from . import safefile as SF

log = logging.getLogger("halfword.config")

TOOL_DIR = Path(__file__).resolve().parents[1]
DATA_DIR = Path(os.environ.get("HALFWORD_DATA") or TOOL_DIR / "data")  # переопределение — для тестов
BASE_MODEL = DATA_DIR / "base_model.pkl"
USER_MODEL = DATA_DIR / "user_model.json"
CONFIG_FILE = DATA_DIR / "config.json"
STATS_FILE = DATA_DIR / "stats.json"
USAGE_FILE = DATA_DIR / "usage.jsonl"  # журнал подсказок без текста
DEV_DIR = DATA_DIR / "dev"  # режим разработчика: журнал автоисправления с текстом слов (typo_dev_log)
LAYOUT_STATE_FILE = DATA_DIR / "layout_state.json"  # сколько раз отменяли исправление раскладки для слова
PREDICTOR_KEYS = ("min_conf_word", "min_conf_next", "min_support", "short_penalty", "max_extra_words", "min_conf_extra",
                  "levels_off", "tri_min_conf", "ev_prior", "stem_min_conf")
# Умолчания новой установки (нет ни config.json, ни своей модели). У тех, кто уже пользуется, остаются прежние:
# ключа нет в их config.json, значит, берётся умолчание поля Config.
FRESH = {"stem_min_conf": 0.5, "pub_fallback": True, "rerank_fresh": True, "typo_mode": "careful"}


TEXTS_DIR = DATA_DIR / "texts"          # сюда можно просто положить свои .txt и .md
TELEGRAM_DIR = DATA_DIR / "telegram"    # сюда класть папку экспорта Telegram (result.json)
CLAUDE_DIR = Path.home() / ".claude" / "projects"  # сообщения пользователя в Claude Code
PUB_MODEL = Path(os.environ.get("USERPROFILE", str(Path.home()))) / ".halfword" / "pub_model.pkl"  # не личное
PUB_SMALL = PUB_MODEL.with_name("pub_model_s.hwc")  # ужатая общая модель (D-058): по умолчанию, если скачана


def pub_model_path(cfg: "Config") -> Path:
    """Файл общей модели (T-091): из настройки pub_model или по умолчанию в %USERPROFILE%/.halfword."""
    if not cfg.pub_model and PUB_SMALL.exists():
        return PUB_SMALL  # ужатая вдвое легче в памяти при той же экономии (D-058, D-060)
    p = Path(os.path.expandvars(cfg.pub_model)).expanduser() if cfg.pub_model else PUB_MODEL
    if p.suffix == ".pkl" and not p.exists() and p.with_suffix(".hwc").exists():
        return p.with_suffix(".hwc")  # T-092: раздаётся компактный файл, pickle может и не быть
    return p


def text_roots(cfg: "Config") -> list[Path]:
    """Папки с текстами для обучения: data/texts и папки из настройки text_dirs."""
    roots, seen = [], set()
    for d in [TEXTS_DIR, *cfg.text_dirs]:
        p = Path(os.path.expandvars(str(d))).expanduser()
        key = os.path.normcase(str(p))
        if key not in seen:
            seen.add(key)
            roots.append(p)
    return roots


def text_files_cfg(cfg: "Config"):
    """Файлы-источники с учётом text_skip."""
    from .corpus import text_files
    return text_files(text_roots(cfg), cfg.text_skip)


def train_texts(cfg: "Config"):
    """Корпус базовой модели: тексты из папок-источников, сообщения Telegram с весом по давности, сообщения Claude Code."""
    from itertools import chain
    from .corpus import iter_claude, iter_telegram, iter_texts
    return chain(iter_texts(text_roots(cfg), cfg.text_skip),
                 iter_telegram(TELEGRAM_DIR, cfg.tg_half_life_years, cfg.tg_weight),
                 iter_claude(CLAUDE_DIR, cfg.claude_weight))


DEFAULT_BLACKLIST = [
    # пароли и системные окна ввода
    "keepass.exe", "keepassxc.exe", "1password.exe", "bitwarden.exe", "lockapp.exe",
    "logonui.exe", "consent.exe", "credentialuibroker.exe",
    # там Tab занят своим автодополнением
    "code.exe", "antigravity.exe", "cursor.exe", "devenv.exe", "idea64.exe", "pycharm64.exe",
    "windowsterminal.exe", "cmd.exe", "powershell.exe", "pwsh.exe", "conhost.exe", "mintty.exe",
    "openconsole.exe", "excel.exe",
]
# терминалы и удалённый стол: пароль там запрашивают обычным текстом, признака поля пароля у окна нет
FRESH["blacklist"] = DEFAULT_BLACKLIST + ["putty.exe", "kitty.exe", "alacritty.exe", "wezterm-gui.exe", "mstsc.exe"]

# автозамена раскладки молчит в терминалах и редакторах кода: там ввод часто и есть «не слово»
DEFAULT_AUTO_OFF = [
    "code.exe", "antigravity.exe", "cursor.exe", "devenv.exe", "idea64.exe", "pycharm64.exe",
    "windowsterminal.exe", "wt.exe", "cmd.exe", "powershell.exe", "pwsh.exe", "conhost.exe", "mintty.exe",
    "openconsole.exe",
]
LAYOUT_MODES = ("off", "suggest", "auto")
TYPO_MODES = ("off", "careful", "auto")
TYPO_INDEX_FILE = Path(os.environ.get("USERPROFILE", str(Path.home()))) / ".halfword" / "typo_index.bin"
LAYOUT_HOTKEYS = ("pause", "scroll_lock", "double_shift", "none")
CHOICES = {"layout_mode": LAYOUT_MODES, "typo_mode": TYPO_MODES, "layout_hotkey": LAYOUT_HOTKEYS}
LOWER = ("blacklist", "layout_auto_off", "layout_never", "typo_never")  # сравниваются в нижнем регистре
RENAMED_EXE_RE = re.compile(r"^(.+?\.exe)(?!.*\.exe$)[.~_-].*$")


def base_exe(name: str) -> str:
    """Имя программы в нижнем регистре. Обновляясь на ходу, программа переименовывает свой запущенный файл
    («app.exe.old»), и до перезапуска Windows отдаёт это имя: чёрный список и правила программ её бы не узнали."""
    return RENAMED_EXE_RE.sub(r"\1", name.strip().lower())


YES_NO = {"true": True, "yes": True, "да": True, "1": True, "false": False, "no": False, "нет": False, "0": False}


def _value(key: str, kind: str, v):
    """Значение из config.json, который правят руками: "false" и "0,5" в кавычках понимаем, строку вместо списка тоже.
    Непонятное — ValueError: иначе опечатка молча снимала бы запрет на программу или роняла запуск."""
    if kind == "bool":
        if isinstance(v, bool):
            return v
        got = YES_NO.get(str(v).strip().lower())
        if got is None:
            raise ValueError(key)
        return got
    if kind in ("int", "float"):
        if isinstance(v, str):
            v = float(v.strip().replace(",", "."))
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
            raise ValueError(key)
        return round(v) if kind == "int" else v
    if kind == "str":
        if not isinstance(v, str):
            raise ValueError(key)
        if key not in CHOICES:
            return v
        if v.strip().lower() not in CHOICES[key]:
            raise ValueError(key)
        return v.strip().lower()
    if kind.startswith("dict"):
        if not isinstance(v, dict) or not all(isinstance(x, str) for x in v.values()):
            raise ValueError(key)
        return v
    if isinstance(v, str) and v.strip() and not any(c in v for c in ",;"):
        v = [v.strip()]  # одно имя без скобок; несколько через запятую не угадываем
    if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
        raise ValueError(key)
    if key == "blacklist":
        return list(dict.fromkeys(map(base_exe, v)))
    return [x.lower() for x in v] if key in LOWER else v


def _values(d: dict) -> tuple[dict, list[str]]:
    """Настройки из прочитанного файла и имена тех, что понять не удалось. Чужие ключи остаются как есть."""
    kinds = {f.name: f.type for f in fields(Config)}
    good, bad = {}, []
    for k, v in d.items():
        try:
            good[k] = _value(k, kinds[k], v) if k in kinds else v
        except (ValueError, OverflowError):
            bad.append(k)
    return good, bad


@dataclass
class Config:
    enabled: bool = True
    accept_key: str = "tab"                 # tab | right
    learn: bool = True                      # дообучаться на наборе
    font: str = "Segoe UI"
    # пороги предсказателя (подобраны симуляцией, см. halfword/evaluate.py)
    min_conf_word: float = 0.41     # уверенность, чтобы дописать слово (0.35 → 0.41 вместе с short_penalty, стенд)
    max_extra_words: int = 0        # продлить подсказку следующими словами (D-040 выкл. по потолку; D-062: вживую плюс)
    min_conf_extra: float = 0.6     # уверенность каждого слова продления
    min_conf_next: float = 0.50     # уверенность, чтобы предложить слово до начала набора (0.30 → 0.40 → 0.50, T-115)
    min_support: int = 2            # сколько раз пара/тройка слов должна встретиться
    short_penalty: float = 0.02     # +к порогу за каждый символ префикса короче 4 (было 0.07)
    # T-146: слабая своя модель (мало набрано) — шумные уровни выключить: uni (по одному слову), fix (опечатка), lex (словарь)
    levels_off: list[str] = field(default_factory=list)
    tri_min_conf: float = 0.0       # T-146: подсказка своей модели по двум словам (tri) — не ниже этой уверенности
    stem_min_conf: float = 0.0      # T-190: общая основа своей модели не ниже этой уверенности; новая установка 0.5 (FRESH)
    ev_prior: float = 20.0          # T-121, D-072: уверенность дописывания × m/(m+20), m — сколько раз встречались слова с этим началом
    # Telegram в базовой модели (подбор — halfword.evaluate_tg): свежие сообщения весомее старых
    tg_half_life_years: float = 2.0  # вес вдвое меньше на каждые 2 года назад (0 — без затухания)
    tg_weight: float = 4.0           # множитель к весу сообщения против строки заметок
    claude_weight: float = 0.0       # сообщения пользователя в Claude Code; 0 — не брать (на замерах лучше всего ×4)
    text_dirs: list[str] = field(default_factory=list)  # папки с вашими текстами (.md, .txt) для обучения
    text_skip: list[str] = field(default_factory=list)  # шаблоны имён папок и файлов, которые не брать (выгрузки логов, чатов)
    # LLM (llama.cpp): модель в %USERPROFILE%\.halfword\llm\models
    llm_enabled: bool = True
    llm_model: str = "gemma-3-1b-pt-q4_k_m.gguf"   # лёгкий вариант: gemma-3-270m-q8_0.gguf
    llm_only_on_ac: bool = True     # на батарее выгружать
    llm_min_prob: float = 0.40      # совокупная вероятность вставки (evaluate_llm: 0.35–0.45 оптимум)
    llm_max_words: int = 4
    llm_delay_ms: int = 120         # пауза в наборе перед запросом
    llm_threads: int = 4
    llm_idle_unload_min: int = 15   # выгрузить после простоя
    llm_ctx: int = 2048             # контекст сервера (токены)
    # режим «пауза»: длинное продолжение, когда перестал печатать
    llm_pause_ms: int = 600         # пауза в наборе перед длинной подсказкой
    llm_prompt_chars: int = 1000    # окно текста в промпте в паузе (быстрый режим — 350, пока окно не выросло)
    llm_long_tokens: int = 40       # максимум токенов продолжения
    llm_long_words: int = 20        # максимум слов
    llm_long_min_tok_p: float = 0.10  # обрезать на токене с p ниже (с 3-го слова): короче при той же точности
    llm_variants: int = 3           # жадный вариант + ветки (Alt+↓/↑)
    llm_rank: bool = False          # пересортировать варианты по оценке модели, когда ветки готовы
    llm_after_enter: bool = False   # ✦✦ в начале новой строки (журнал: 0 принятых из 32)
    llm_after_sentence: bool = False  # ✦✦ после конца предложения (журнал: 0 из 20)
    llm_header: bool = True         # приложение и заголовок окна первой строкой промпта
    context_read_chars: int = 1500  # сколько текста перед курсором читать из поля (UIA)
    # точность
    min_insert_chars: int = 3       # подсказку короче не показывать (D-046: из 2 символов вживую принимают 4%)
    next_min_tri: int = 2           # следующее слово без префикса: опора в триграмме не меньше
    fast_typing_ms: int = 180       # медиана пауз между нажатиями быстрее — набор «вслепую»
    fast_min_insert: int = 4        # на быстром наборе показывать только подсказки не короче
    morph_bonus: float = 0.0        # T-083: согласование формы слова с левым контекстом (pymorphy3); 0 — выключено
    doc_cache: bool = False         # слова и пары из текущего поля с повышенным весом (+0.1 п.п.)
    rerank: bool = True             # T-086, D-060: решающая модель выбирает из вариантов n-грамм, общей модели и словаря
    rerank_fresh: bool = False      # T-199: пока своих текстов нет, показом управляют деревья для новой установки (FRESH)
    lm: bool = True                 # T-122: признаки языковой модели в решающей модели (hwlm.dll и lm_t.hwl в .halfword)
    # T-091: общая модель на открытых текстах (Tatoeba и др.) подсказывает, когда своя молчит; файл — pub_model_path
    pub_fallback: bool = False
    pub_model: str = ""             # путь к .pkl общей модели; пусто — %USERPROFILE%\.halfword\pub_model.pkl
    pub_min_conf_word: float = 0.6  # свои пороги общего уровня: сетка на стенде, выбор чистая модель clean_k8 0.6/0.6 (D-048)
    pub_min_conf_next: float = 0.6
    pub_min_support: int = 2
    # «ghbdtn» → «привет»: off — не трогать, suggest — плашка ⇄ и Tab, auto — исправлять самому на разделителе
    layout_mode: str = "suggest"
    layout_inword: bool = True              # в режиме auto исправлять и посреди слова, с 4-й буквы, не дожидаясь пробела
    layout_hotkey: str = "pause"            # ручной перевод слова или выделения: pause | scroll_lock | double_shift | none
    layout_never: list[str] = field(default_factory=list)   # слова, которые не считать набранными не в той раскладке
    layout_auto_off: list[str] = field(default_factory=lambda: list(DEFAULT_AUTO_OFF))  # программы без автозамены
    # опечатка в законченном слове («напсиал » → «написал »): off — не трогать, careful — исправлять на разделителе только
    # явные опечатки, auto — всё, что похоже на опечатку
    typo_mode: str = "off"
    typo_phrase: bool = False       # на точке, ! и ? выбрать слова предложения заново с учётом соседей справа
    typo_never: list[str] = field(default_factory=list)     # слова, которые не исправлять (вторая отмена автозамены)
    typo_dev_log: bool = False      # режим разработчика: каждое закрытое слово и решение исправителя с текстом в DEV_DIR
    snippets: dict[str, str] = field(default_factory=dict)  # свои сокращения: «спс» → «спасибо»
    banned_words: list[str] = field(default_factory=list)   # не подсказывать эти слова
    # обучение
    train_auto: bool = True         # раз в сутки на зарядке и в простое, если корпус изменился
    train_gate_pp: float = 0.5      # новая модель хуже прежней на столько п.п. экономии — не подменять
    # интерфейс
    overlay_theme: str = "auto"     # auto (как Windows) | light | dark
    overlay_prefix: bool = True     # плашка показывает слово целиком: набранное бледно, дописываемое ярко (T-096)
    # обновление (T-088): из ветки stable на GitHub, проверка в update_hour по часам ноутбука
    auto_update: bool = False       # ставить само, когда не печатают; выкл (по умолчанию) — уведомление и кнопка «Обновить» на главной панели
    update_hour: int = 12
    update_branch: str = "stable"
    update_pub: bool = True         # скачать общую модель из релиза GitHub, если её нет, и один раз включить
    panel_port: int = 8768          # веб-панель на 127.0.0.1 (занят — пробуются следующие)
    blacklist: list[str] = field(default_factory=lambda: list(DEFAULT_BLACKLIST))

    @classmethod
    def load(cls, repair: bool = False) -> "Config":
        """repair — чинить файл на диске (только сама программа при запуске, а не её дочерние процессы и команды)."""
        cfg = cls()
        cfg.recovered = ""  # что сказать человеку, если файл оказался испорчен
        d = None
        if CONFIG_FILE.exists():
            d = cls._read(cfg, repair)
        if d is not None:
            for k, v in d.items():
                if hasattr(cfg, k):
                    setattr(cfg, k, v)
            if "layout_mode" not in d and d.get("layout_fix") is False:
                cfg.layout_mode = "off"  # прежняя настройка «исправлять раскладку: нет»
        else:
            if not USER_MODEL.exists() and not BASE_MODEL.exists():
                for k, v in FRESH.items():
                    setattr(cfg, k, v)
            cfg.save()
        cfg._seen = asdict(cfg)
        if repair and cfg.recovered:
            cfg.save()
        elif repair and CONFIG_FILE.exists():
            SF.keep_last(CONFIG_FILE, json.dumps(d or cfg._seen, ensure_ascii=False, indent=2))
        return cfg

    @staticmethod
    def _read(cfg: "Config", repair: bool) -> dict:
        """Настройки из файла; испорчен — из последней целой копии, нет и её — умолчания (пустой словарь)."""
        try:
            d, bad = _values(SF.read_dict(CONFIG_FILE))
        except SF.BAD as e:
            log.warning("config.json испорчен (%s)", e)
        else:
            if bad:
                log.warning("config.json: непонятные значения: %s", ", ".join(bad))
                try:
                    old = _values(SF.read_dict(SF.last_copy(CONFIG_FILE)))[0]
                except (OSError, *SF.BAD):
                    old = {}
                d.update({k: old[k] for k in bad if k in old})
                cfg.recovered = ("В файле настроек непонятное значение: " + ", ".join(bad[:5])
                                 + (" и другие" if len(bad) > 5 else "") + ". Взял прежнее или обычное.")
                if repair:
                    SF.copy_aside(CONFIG_FILE)
                    cfg.recovered += " Ваш файл: data/" + SF.broken_copy(CONFIG_FILE).name
            return d
        if repair:
            SF.set_aside(CONFIG_FILE)
        try:
            d = _values(SF.read_dict(SF.last_copy(CONFIG_FILE)))[0]
            cfg.recovered = "Файл настроек испорчен, взял последние рабочие."
        except (OSError, *SF.BAD):
            d = {}
            cfg.recovered = "Файл настроек испорчен, настройки сброшены: проверьте список программ, где Halfword молчит."
        if repair:
            cfg.recovered += " Прежний файл: data/" + SF.broken_copy(CONFIG_FILE).name
        return d

    def save(self):
        """Пишет настройки, изменённые в этом процессе. Остальные ключи берутся из файла: их могли поправить
        руками или другой копией программы, пока эта работала, — иначе запись из памяти их затирала бы."""
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        out = asdict(self)
        seen = getattr(self, "_seen", None)
        if seen is not None and CONFIG_FILE.exists():
            try:
                disk, bad = _values(SF.read_dict(CONFIG_FILE))
                if bad:  # непонятную правку не берём: остаётся то, с чем программа работает
                    log.warning("config.json: непонятные значения: %s", ", ".join(bad))
                    SF.copy_aside(CONFIG_FILE)
            except OSError:
                disk = {}
            except ValueError:  # испортили правкой, пока программа работала: её не затираем, а откладываем
                SF.set_aside(CONFIG_FILE)
                disk = {}
            for k, v in out.items():
                if k in disk and v == seen.get(k) and disk[k] != v:
                    out[k] = disk[k]
                    setattr(self, k, disk[k])
            out = {**{k: v for k, v in disk.items() if k not in out}, **out}  # чужие ключи не теряем
        text = json.dumps(out, ensure_ascii=False, indent=2)
        SF.write(CONFIG_FILE, text)
        SF.keep_last(CONFIG_FILE, text)
        self._seen = asdict(self)
