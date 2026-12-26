"""Склейка: хук → буфер текста → предсказатель → плашка у каретки; иконка в трее."""
from __future__ import annotations

import ctypes
import gc
import hashlib
import json
import logging
import logging.handlers
import math
import os
import queue
import re
import sys
import threading
import time
import tkinter as tk
import traceback
import webbrowser
from collections import deque
from dataclasses import replace as dc_replace

from . import config as C
from . import autocorrect as AC
from . import lm, phrase, rerank
from . import panel
from . import startup
from . import updater as U
from . import version
from .caret import CaretLocator, SelectionTooLong
from .compact import load_frozen, load_pub
from .layout import LayoutDetector, LayoutFix
from .llm import LLM, on_ac_power
from .model import DOC_WEIGHT, PUB_STEM_COVER, WORD_CH, WORD_RE, BaseModel, Predictor, Suggestion, UserModel, lex_best, parse_context
from .overlay import Overlay
from .stats import Stats
from .trainer import Trainer
from .usage import MissWatch, Usage, layout_info, place
from .winhook import (GATE_DELIMS, LANG_ENGLISH, LANG_RUSSIAN, MAGIC, VK_BACK, VK_RIGHT, VK_TAB, Hook, Shared, main_stack,
                      focus_hkl, layout_pair, primary_lang, process_name, send_key, send_text, switch_layout,
                      user32, window_header, winmm)

log = logging.getLogger("halfword")
DEBUG = os.environ.get("HALFWORD_DEBUG") == "1"  # в лог пишется и текст подсказок — только для отладки
PASSWORD_RETRY = 0.5  # с: как часто переспрашивать про поле пароля (зависшее окно отвечает до 0,4 с)
WORD_END_RE = re.compile(rf"[{WORD_CH}]$")
_WORD_CH_RE = re.compile(rf"[{WORD_CH}\-'’]")


def _word_ch(c: str) -> bool:
    return bool(_WORD_CH_RE.fullmatch(c))
SHOW_DELAY_MS = 20     # потом уточняем позицию, когда приложение передвинет каретку
SAVE_EVERY_S = 120
ERROR_LOG_S = 60       # одну и ту же ошибку главного цикла писать в лог не чаще
BUF_MAX = 2000
SYNC_CHARS = 64        # сколько текста поля сверять с концом буфера после нажатия
# темп вставки по программам: (пауза после каждого Backspace, пауза после стирания, пауза между буквами), с.
# Новый Блокнот (WinUI) при быстром стирании пачкой путает следующие юникод-нажатия: начало слова заменяется
# повтором одного символа или пробелами. Стенд Документация: 0 искажений из 120 слов на этих паузах, 8-16 из 20 на
# прежних (Backspace без пауз, 2 мс между буквами).
INSERT_PACE = {"notepad.exe": (0.005, 0.02, 0.015)}
SYNC_LAG = 3           # поле может отставать от буфера на столько символов (приложение ещё не вставило)
TERMINAL_LAG = 12      # в терминале (Claude Code рисует ввод сам) поле отстаёт сильнее: до 5–6 символов на быстром наборе (T-108)
RESPACE_MIN = 4        # пробелы из поля возвращаем в буфер, если совпало не меньше стольких букв
RETYPE_S = 10.0        # слово набрали заново в стольких секундах после исправления: человек настаивает на своём
TERMINAL_EXES = {"windowsterminal.exe", "conhost.exe", "openconsole.exe", "wezterm-gui.exe", "alacritty.exe", "mintty.exe"}
RECENT_MAX = 32        # сколько недавних состояний буфера помнить
FIELD_STALE_S = 1.5    # столько поле может показывать прежнее состояние буфера: стёртую букву, текст до замены
TERMINAL_SETTLE_S = 0.4  # столько после замены поле терминала не сверяем: оно ещё показывает старый текст
SYNC_GIVE_UP = 5       # столько расхождений подряд — поле отдаёт не тот текст, в этом окне больше не сверяем
CYR_RE = re.compile(r"[А-Яа-яЁё]")
LAYOUT_TAIL = 400      # сколько символов текста отдаём детектору раскладки (смотрит на последние слова)
SWITCH_CHECK_MS = 150  # через сколько проверить, что окно сменило раскладку
SWITCH_OVERRIDE_S = 0.4  # столько хук переводит нажатия в новой раскладке, не спрашивая окно
MANUAL_UNDO_S = 3.0    # повторная ручная клавиша за это время откатывает перевод
SELECTION_MAX = 2000   # выделение длиннее ручная клавиша не переводит: целиком его из поля не прочитать
PHRASE_BACK = 120      # перерешение фразы: заменять слова не дальше стольких символов от курсора
PHRASE_BACK_PACED = 40  # то же там, где вставка идёт с паузами (INSERT_PACE)
PHRASE_MS = 180        # не успели решить за столько — фразу не трогаем (хук держит ввод до GATE_MAX_S)
USER_KNOWN = 3          # автоисправление: своё слово, набранное столько раз, исправлять нельзя
PUB_KNOWN = 3           # и слово общей модели с таким счётом
LAYOUT_STATE_MAX = 500  # столько слов со счётчиком отказов храним (самые давние забываем)
EXIT_WAIT_S = 3.0       # «Выход» из трея: главный поток столько не начинает выход, значит, висит, завершаем сами (T-168)
SHUTDOWN_WAIT_S = 10.0  # и столько ждём сам выход (остановка llama-server до 5 с, сохранение)
EXIT_CLEAN_S = 1.0      # уборка перед принудительным выходом не дольше: её замки может держать зависший поток
POLL_FAST_MS = 8       # шаг главного цикла, пока печатают
POLL_STEPS = ((2.0, POLL_FAST_MS), (5.0, 25), (15.0, 50))  # секунд без нажатий → шаг, мс
POLL_IDLE_MS = 100     # шаг в простое: событие из хука или потока будит цикл сразу (WakeQueue)


def poll_delay(idle_s: float) -> int:
    """Шаг главного цикла: часто, пока печатают, и всё реже в простое."""
    for limit, ms in POLL_STEPS:
        if idle_s < limit:
            return ms
    return POLL_IDLE_MS


class WakeQueue(queue.Queue):
    """Очередь, которая будит главный цикл: положивший (хук, поток) не ждёт следующего круга _poll и не трогает tk."""

    def __init__(self, wake: threading.Event):
        super().__init__()
        self.wake = wake

    def put(self, item, block=True, timeout=None):
        super().put(item, block, timeout)
        self.wake.set()


def typed_after(buf: str, buf_off: int, text: str, off: int) -> str | None:
    """Что напечатано после text, если буфер его продолжает; None — текст уже другой.

    text и буфер заданы с абсолютным смещением начала: буфер — скользящее окно, его начало уезжает,
    поэтому buf.startswith(text) после BUF_MAX символов перестал бы совпадать на первом же нажатии.
    """
    cut = off + len(text) - buf_off  # где кончается text в нынешнем буфере
    if buf_off < off or not 0 <= cut <= len(buf) or buf[:cut] != text[buf_off - off:]:
        return None
    return buf[cut:]


_LINE_PAD_RE = re.compile(r"[ \t]*\n[ \t]*")


def line_pad_free(s: str) -> str:
    """Убрать пробелы у переводов строк: многострочный ввод Claude Code в терминале приходит из UIA со строками,
    добитыми пробелами до ширины окна, и с отступом в 2 пробела у каждой следующей строки (T-131)."""
    return _LINE_PAD_RE.sub("\n", s)


def field_agrees(buf: str, field: str, lag_max: int = SYNC_LAG, ahead: int = 0) -> bool:
    """Конец буфера совпадает с текстом поля перед курсором (поле может отставать на lag_max символов).

    ahead — поле может и опережать буфер: в терминале нажатие уже нарисовано, а его событие ещё в очереди
    главного потока. Без этого сверка «чинила» буфер полем, и очередное событие дописывало ту же букву второй
    раз («воппро», «вопросо поводу»); после 5 таких расхождений сверка выключалась с испорченным буфером, и
    автозамена раскладки пропускала каждое слово (поле с буфером не совпадает).

    Пробелы и переводы строк не сравниваем совсем: терминал отдаёт строку без пробелов в конце («❯ » как «❯»),
    многострочный ввод Claude Code приходит с добивкой строк и отступами (T-131), а длинная строка ввода
    переносится по словам: в поле «сохранил\n  на D», в буфере «сохранил на D». Каждое такое нажатие
    считалось расхождением, через 5 сверка выключалась, а до того буфер «чинился» полем и терял буквы:
    в слове пропадали две буквы, и плашка предлагала не то слово (T-141).
    """
    b0, f = _ws_free(buf), _ws_free(field)
    if not f:
        return True
    for lag in range(lag_max + 1):
        b = b0[:len(b0) - lag]
        if not b:
            if lag == 0:
                return True  # буфер пуст: сверять не с чем
            break  # отставание съело весь буфер — совпадение было бы пустым, не верим ему («ащк » и «for »)
        n = min(len(b), len(f))
        if b[-n:] == f[-n:]:
            return True
    for j in range(1, min(ahead, len(f) - 1) + 1):
        fj = f[:len(f) - j]
        n = min(len(b0), len(fj))
        if n >= 2 and b0[-n:] == fj[-n:]:
            return True
    if "\n" not in buf:
        return False
    line = _ws_free(buf[buf.rindex("\n") + 1:])
    if "\n" in field and _last_line_agrees(line, _ws_free(field[field.rindex("\n") + 1:]), lag_max, ahead):
        return True
    return _line_agrees(line, f, lag_max, ahead)


def _last_line_agrees(line: str, last: str, lag_max: int, ahead: int) -> bool:
    """Браузер отдаёт перед полем чата текст страницы, и начало нового сообщения стоит сразу после перевода строки.
    Строка буфера и последняя строка поля сравниваются целиком: так верим и одной-двум буквам."""
    if any(line[:len(line) - lag] == last for lag in range(min(lag_max, len(line)) + 1)):
        return True
    return bool(line) and any(line == last[:len(last) - j] for j in range(1, min(ahead, len(last) - 1) + 1))


def _line_agrees(line: str, f: str, lag_max: int, ahead: int) -> bool:
    """После Enter поле чата или терминала пустое, а буфер помнит прошлое сообщение: сверяем только новую строку.

    Прежде начало нового сообщения сравнивалось с хвостом прошлого, и каждая буква была расхождением: буфер «чинился»
    отстающим полем и терял буквы, сверка выключалась, а автозамена пропускала первые слова (T-176).
    Короткое совпадение засчитываем, только если перед ним начало поля или приглашение: одна буква совпадёт и случайно.
    """
    def same(b: str, g: str) -> bool:
        if len(b) >= len(g):
            return b.endswith(g)
        return g.endswith(b) and (g[-len(b) - 1] in PROMPT_CHARS or len(b) >= 4)

    for lag in range(min(lag_max, len(line)) + 1):
        b = line[:len(line) - lag]
        if not b:
            return f[-1] in PROMPT_CHARS  # новая строка ещё не нарисована
        if same(b, f):
            return True
    return any(same(line, f[:len(f) - j]) for j in range(1, min(ahead, len(f) - 1) + 1))


def _ws_free(s: str) -> str:
    """Текст без пробелов и переводов строк: сверяем только видимые символы."""
    return _WS_RE.sub("", s)


_WS_RE = re.compile(r"\s+")


PROMPT_CHARS = set("❯>$#%")


def respace(buf: str, field: str, lag_max: int = SYNC_LAG) -> str:
    """Вернуть в конец буфера пробелы, которые в поле есть, а в буфере потеряны; буквы не меняются.

    Терминал отдаёт строку без пробела в конце. Буфер, перечитанный из поля сразу после «кот », получает «кот», и
    следующее слово приклеивается: «котспит». Замена такого «слова» стирает на символ меньше, чем стоит в поле.
    Поле может отставать или опережать на lag_max букв. Перенос строки пробелом не считаем: длинное слово терминал
    рвёт где угодно."""
    b = [i for i, c in enumerate(buf) if not c.isspace()]
    f = [i for i, c in enumerate(field) if not c.isspace()]
    shifts = [(0, 0)] + [(k, 0) for k in range(1, lag_max + 1)] + [(0, k) for k in range(1, lag_max + 1)]
    for lag, ahead in shifts:
        bi, fi = b[:len(b) - lag], f[:len(f) - ahead]
        n = min(len(bi), len(fi))
        if n < RESPACE_MIN or any(buf[bi[-k]] != field[fi[-k]] for k in range(1, n + 1)):
            continue
        cuts = [bi[-k] + 1 for k in range(2, n + 1)
                if bi[-k + 1] == bi[-k] + 1 and fi[-k + 1] > fi[-k] + 1
                and buf[bi[-k]].isalpha() and buf[bi[-k] + 1].isalpha()
                and "\n" not in field[fi[-k]:fi[-k + 1]]]
        for i in cuts:  # справа налево: позиции левее не сдвигаются
            buf = buf[:i] + " " + buf[i:]
        return buf
    return buf


def join_field(field: str, tail: str) -> str:
    """Текст поля + набранное, которого в поле ещё нет. Терминал отдаёт строку без пробела в конце: «❯ » приходит
    как «❯», и склейка давала «❯lf vj;tim»: приглашение входило в слово, а замена стирала на символ меньше (T-141)."""
    if tail and field and field[-1] in PROMPT_CHARS and not tail[0].isspace():
        return field + " " + tail
    return field + tail


def _nospace(s: str) -> str:
    return _ws_free(s)


def field_merge(buf: str, field: str, lag_max: int = SYNC_LAG, keyed: str = "") -> str:
    """Буфер разошёлся с полем: взять поле, но дописать набранное, которого в нём ещё нет.

    Поле отстаёт (Claude Code в терминале рисует нажатие с опозданием, на быстром наборе до 5–6 символов),
    а прежде расхождение лечилось заменой буфера на поле — и каждый раз терялись последние набранные буквы
    (T-106, T-108: «halfword» в буфере стало «halfrd»). Если конец поля совпадает с буфером без k последних
    символов (сравниваем до 8 непробельных символов, не меньше 2), эти k символов дописываем.
    Иначе поле — правда целиком (буквы в буфере другой раскладки после Alt+Shift: «ащк» вместо «for»).

    keyed — последние буквы, набранные клавишами подряд (не из буфера). Буфер, уже испорченный прошлой пересверкой,
    с полем не сходится ни при каком k, и каждое следующее нажатие снова брало отстающее поле: терялась очередная
    буква, «cvjnhb» в буфере становилось «cvj», плашка устаревала, через 5 расхождений сверка выключалась, а
    автозамена потом стирала по испорченному буферу: «cvсмотреть» (T-142). Конец поля совпал с началом keyed —
    дописываем остаток keyed.
    """
    f = field.rstrip(" ")
    fs = _nospace(f)
    ks = _nospace(keyed)
    if len(ks) >= 2 and not fs.endswith(ks):
        for j in range(1, min(lag_max, len(f) - 1) + 1):
            if _nospace(f[:len(f) - j]).endswith(ks):
                # поле впереди: события последних букв (и пробела перед ними) ещё в очереди и допишут их сами
                return f[:len(f) - j].rstrip(" ") + keyed[len(keyed.rstrip(" ")):]
    for k in range(1, min(lag_max, len(buf)) + 1):
        head = buf[:len(buf) - k].rstrip(" ")
        hs = _nospace(head)
        m = min(8, len(hs), len(fs))
        if m >= 2 and fs[-m:] == hs[-m:]:
            return join_field(f, buf[len(head):])
    if ks and not fs.endswith(ks):
        for k in range(1, len(keyed)):
            head = keyed[:len(keyed) - k]
            hs = _nospace(head)
            if hs and fs.endswith(hs):
                return join_field(f, keyed[len(head.rstrip(" ")):])  # пробел в конце поля срезан выше — вернуть его
        if fs and fs[-1] in PROMPT_CHARS:
            return join_field(f, keyed)  # в поле одно приглашение: не нарисовано ещё ничего из набранного
    return field


NO_SPACE_BEFORE = set(".,!?:;…)]}»\"'-")  # перед ними пробел после принятого слова не нужен


def space_needed(after: str | None) -> bool:
    """Ставить ли пробел после принятого слова, если сразу за курсором стоит after.

    Правка слова в середине фразы: за курсором уже пробел или знак препинания — свой пробел дал бы «слово  дальше»
    или «слово ,». None (поле не отдаёт текст) и конец поля — пробел как раньше. Одиночный \xa0 в конце Chromium
    дорисовывает сам (см. caret.text_before_caret): это не пробел пользователя.
    """
    if not after or after == "\xa0":
        return True
    ch = after[0]
    return not (ch.isspace() or ch in NO_SPACE_BEFORE)


def accept_chunk(insert: str) -> str:
    """Ctrl+→: пробелы перед словом + слово со знаками препинания."""
    m = re.match(r"\s*\S+", insert)
    return m.group(0) if m else insert


def setup_logging():
    C.DATA_DIR.mkdir(parents=True, exist_ok=True)
    h = logging.handlers.RotatingFileHandler(C.DATA_DIR / "halfword.log", maxBytes=1_000_000,
                                             backupCount=1, encoding="utf-8")
    h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.addHandler(h)
    root.setLevel(logging.DEBUG if DEBUG else logging.INFO)
    if sys.stderr:
        root.addHandler(logging.StreamHandler())


def set_dpi_aware():
    try:
        user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))  # per-monitor v2
    except Exception:
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except Exception:
            pass


def single_instance() -> bool:
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateMutexW.restype = ctypes.c_void_p
    single_instance.handle = k32.CreateMutexW(None, False, "Local\\halfword_single")
    return ctypes.get_last_error() != 183  # ERROR_ALREADY_EXISTS


class App:
    # значения по умолчанию для полей, которые появились позже (тесты собирают App через __new__)
    gaps: list = []
    learned = None
    unsure, unsure_at = False, 0.0  # не удалось узнать, пароль ли это: до ответа слова не запоминаем
    panel = None
    layout = None          # LayoutDetector; пока грузятся словари — None, работает прежнее правило в слове
    pair = None            # winhook.LayoutPair: установленные русская и английская раскладки
    layout_floor = 0       # абсолютная позиция: текст раньше неё детектору раскладки не отдаём (отменено, отклонено)
    undo = None            # автозамена, которую ещё можно отменить Backspace
    manual = None          # последний ручной перевод — повторная клавиша откатит
    _pub_told = _pub_fail_told = False  # уже сказали, что общая модель качается или не скачалась
    miss = None            # MissWatch: пропуски раскладки для журнала
    layout_state = None    # счётчики отмен по словам (data/layout_state.json)
    unsure_state = None    # те же счётчики из полей, где пароль не исключён: только в памяти, до выхода
    _poll_job = None       # запланированный круг _poll (after id)
    _poll_ms = POLL_FAST_MS
    _activity = 0.0        # monotonic последнего события хука
    updater = None         # U.Updater (T-088)
    _update_at = 0.0
    _update_told = None
    _morph_busy = False    # ставится pymorphy3 для режима «только явные опечатки»
    _morph_error = ""      # почему он не поставился; пусто — не пробовали или всё хорошо

    def __init__(self):
        self.cfg = C.Config.load(repair=True)
        self._wake = threading.Event()
        self.cmds: queue.Queue = WakeQueue(self._wake)  # команды из трея и потоков
        self.trainer = Trainer(lambda ev: self.cmds.put(lambda: self._on_train(ev)))
        self._base_seq = 0        # какая загрузка базовой модели последняя (старые ответы выбрасываем)
        self.predictor = Predictor(self._load_base(), UserModel.load(C.USER_MODEL, repair=True))
        self._apply_predictor_cfg()
        self.predictor.user.decay(time.time())  # набранное руками тает: полураспад год
        self.stats = Stats(C.STATS_FILE)
        self.usage = Usage(C.USAGE_FILE)
        self.events: queue.Queue = WakeQueue(self._wake)
        self.shared = Shared(enabled=self.cfg.enabled, accept_right=self.cfg.accept_key == "right",
                             layout_hotkey=self.cfg.layout_hotkey)
        self.hook = Hook(self.events, self.shared)
        self.root = tk.Tk()
        self.root.withdraw()
        self.caret = CaretLocator()
        self.overlay = Overlay(self.root, self.cfg.font, theme=self.cfg.overlay_theme)
        self.key_hint = "→" if self.shared.accept_right else "Tab"
        self.buf = ""
        self.keyed = ""       # последние буквы, набранные клавишами подряд: пересверка с отстающим полем (T-142)
        self.recent: deque = deque(maxlen=RECENT_MAX)  # недавние концы буфера: поле могло отстать до любого из них
        self.buf_off = 0      # абсолютная позиция начала buf (буфер — скользящее окно BUF_MAX)
        self.history: dict[int, Suggestion] = {}  # показанные подсказки по id: Tab вставляет ту, что была на плашке
        self.shown_id = 0
        self.shown_end: dict[int, int] = {}  # id подсказки → конец буфера при показе: замена с плашки по устаревшему тексту
        self.hold = None  # (буфер, смещение, вставка) показанной подсказки n-грамм: держим, пока печатают ровно её (T-116)
        self.pending_reload = False  # перечитать текст поля перед курсором (после клика, стрелок, смены окна)
        self.sync_due = False        # после нажатия сверить буфер с полем: раскладка, автозамена
        self.sync_ok = True          # поле отдаёт честный текст (иначе в этом окне не сверяем)
        self.sync_miss = 0
        self.fg = None
        self.exe = ""
        self.blocked = False
        self.password = False
        self.need_check = True
        self.caret_moved = True      # курсор ставили мышью, стрелками или сменой окна: может стоять внутри слова
        self.dismissed = False
        self.suggestion = None
        self.last_seq = 0
        # последняя точно найденная позиция каретки: (x, y, h, длина буфера в тот момент)
        self.anchor = None
        self.cw_ratio = 0.5   # ширина символа / высота строки, подстраивается по ходу
        self.last_save = time.time()
        self.tray = None
        self._stopping, self._stopped = threading.Event(), threading.Event()  # выход начат, выход закончен
        cfg = self.cfg
        self.llm = LLM(cfg.llm_model, cfg.llm_threads, ctx=cfg.llm_ctx)
        self.llm_installing = None  # строка прогресса, пока скачивается модель
        self.llm.configure(keep_long=cfg.llm_prompt_chars, long_tokens=cfg.llm_long_tokens,
                           long_words=cfg.llm_long_words, long_min_tok_p=cfg.llm_long_min_tok_p,
                           variants=cfg.llm_variants)
        self.llm_res = None       # последний ответ LLM в режиме набора
        self.variants = []        # варианты длинной подсказки (режим паузы) для одного текста
        self.vi = 0               # какой вариант показан
        self.partial = False      # подсказку уже начали принимать по словам
        self.last_key = 0.0       # для выгрузки LLM по простою
        self.gaps: list[float] = []  # паузы между последними нажатиями, мс — быстрый набор
        self.learned = None       # (абс. конец слова, c2, c1, слово) последнего выученного — откатить, если стёрли
        self.erase = None         # журнал разработчика: [буфер, смещение, докуда стёрли] до серии Backspace
        self.panel = None
        self.on_ac = True
        self.power_checked = 0.0
        self.llm_was_ready = False
        # трей
        self.pause_until = 0.0    # подсказки на паузе до этого времени (в config.enabled не пишется)
        self.typed_exe = ""       # последняя программа, где печатали (self.exe прыгает на трей при клике)
        self._tick_at = 0.0
        self._train_check = 0.0
        self._llm_warned = False
        self._icons: dict = {}
        self._icon_state = None
        self._menu_key = None
        self._pair_check = 0.0
        self._typo_careful = False  # у исправителя пороги осторожного режима
        self.corrector = None       # автоисправление опечаток (T-167): грузится в потоке после словарей раскладки
        self._typo_loading = False
        self._init_layout()
        self._pub_seq = 0        # какая загрузка общей модели последняя
        self._pub_path = None    # файл общей модели, загруженной или грузящейся сейчас (None — выключена)
        self._sync_pub()
        self.updater = U.Updater(lambda: self.cfg)  # T-088: обновление из ветки stable на GitHub
        self._update_at = 0.0
        self._update_told = None  # о какой новой версии уже сказали уведомлением

    def _apply_predictor_cfg(self):
        """Пороги и переключатели предсказателя из config (при запуске и после правки в панели)."""
        cfg, p = self.cfg, self.predictor
        for k in C.PREDICTOR_KEYS:
            setattr(p, k, getattr(cfg, k))
        p.min_insert = cfg.min_insert_chars
        p.next_min_tri = cfg.next_min_tri
        p.doc_weight = DOC_WEIGHT if cfg.doc_cache else 0.0
        p.rerank = rerank.load_score() if getattr(cfg, "rerank", True) else None  # T-086, D-060
        p.lm = lm.load() if p.rerank is not None and getattr(cfg, "lm", True) else None  # T-122
        p.rr_fresh = getattr(cfg, "rerank_fresh", False)  # T-199
        if p.rr_fresh and p.lm is not None and not p.base.uni:
            p.lm.load_fresh()
        p.layout_fix = self._layout_mode() != "off"
        if self.layout:
            self.layout.never = {w.lower() for w in cfg.layout_never}
            self.layout._cache.clear()  # в кэше слова с прежними исключениями
        if getattr(self, "shared", None) is not None:
            self.shared.layout_hotkey = getattr(cfg, "layout_hotkey", "none")
        p.snippets = {k.lower(): v for k, v in cfg.snippets.items()}
        p.banned = {w.lower() for w in cfg.banned_words}
        if p.pub is not None:
            self._apply_pub_cfg(p.pub)
        if getattr(self, "corrector", None) is not None:
            self.corrector.never = {w.lower() for w in cfg.typo_never}
            self._typo_params()
        if hasattr(self, "layout"):
            self._init_typo()
            self._update_gate()
        if hasattr(self, "_pub_path"):
            self._sync_pub()

    # --- общая модель (T-091): запасной уровень, когда своя молчит ---
    def _apply_pub_cfg(self, pub: Predictor):
        """Пороги общего уровня — свои, остальное как у своей модели."""
        cfg, p = self.cfg, self.predictor
        pub.min_conf_word, pub.min_conf_next = cfg.pub_min_conf_word, cfg.pub_min_conf_next
        pub.min_support = cfg.pub_min_support
        pub.short_penalty, pub.min_insert, pub.next_min_tri = p.short_penalty, p.min_insert, p.next_min_tri
        pub.doc_weight, pub.banned = p.doc_weight, p.banned
        pub.ev_prior = p.ev_prior  # T-121: поправка на малую массу под префиксом — и у общей модели

    def _sync_pub(self):
        """Включить, выключить или сменить общую модель по настройкам; файл читается в потоке."""
        path = C.pub_model_path(self.cfg) if self.cfg.pub_fallback else None
        if path is not None and not path.exists():
            if self._pub_path != path:
                log.warning("общая модель включена, но файла нет: %s", path)
            path = None
        if path == self._pub_path:
            return
        self._pub_path = path
        self._pub_seq += 1
        seq = self._pub_seq
        if path is None:
            self.predictor.pub = None
            return

        def work():
            t0 = time.perf_counter()
            try:
                pub = Predictor(load_pub(path), self.predictor.user)  # тот же UserModel: учится один раз
                pub.stem_cover = PUB_STEM_COVER
            except Exception:
                log.exception("не загрузил общую модель %s", path)
                return
            log.info("общая модель загружена за %.1f с: %s слов", time.perf_counter() - t0, f"{len(pub.base.uni):,}")
            self.cmds.put(lambda: self._set_pub(pub, seq))

        threading.Thread(target=work, daemon=True, name="pub-load").start()

    def _toggle_pub(self):
        """Общая модель (трей, панель): выключение освобождает память, включение читает файл в потоке."""
        self.cfg.pub_fallback = not self.cfg.pub_fallback
        self.cfg.save()
        self._sync_pub()
        if not self.cfg.pub_fallback:
            gc.collect()
        log.info("общая модель %s", "включена" if self.cfg.pub_fallback else "выключена")
        self._refresh_tray()

    def _pub_state(self) -> str:
        """off — выключена, loading — грузится, on — работает, missing — включена, но файла нет."""
        if not getattr(self.cfg, "pub_fallback", False):
            return "off"
        if getattr(self, "_pub_path", None) is None:
            return "missing"
        return "on" if getattr(self.predictor, "pub", None) is not None else "loading"

    def _set_pub(self, pub: Predictor, seq: int):
        if seq != self._pub_seq:
            return  # настройку успели поменять
        self._apply_pub_cfg(pub)
        self.predictor.pub = pub

    def _load_base(self) -> BaseModel:
        """Модель с диска; нет или битая — пустая, а обучение идёт в отдельном процессе."""
        if not C.BASE_MODEL.exists():
            self.trainer.apply_pending()  # осталась отложенная — берём её
        if C.BASE_MODEL.exists():
            try:
                return load_frozen(C.BASE_MODEL)  # T-104: массивы вместо словарей pickle
            except Exception:
                log.exception("base_model.pkl не читается — обучаю заново")
        else:
            log.info("модели нет — обучаю на текстах из источников")
        self.trainer.start("first")
        base = BaseModel()
        base._index()
        return base

    # --- исправление раскладки ---
    def _layout_mode(self) -> str:
        return getattr(self.cfg, "layout_mode", "off")

    def _update_gate(self):
        """Хук придерживает ввод после разделителя только при автозамене и готовом детекторе."""
        if getattr(self, "shared", None) is None:
            return  # ещё в __init__: выставится, когда загрузится детектор
        layout = self._layout_mode() == "auto" and self.layout is not None and self.pair is not None and self.pair.ok
        typo = self._typo_mode() != "off" and getattr(self, "corrector", None) is not None
        self.shared.layout_gate = (layout or typo) and not self._auto_off()

    def _auto_off(self) -> bool:
        """Автозамены в этом окне нет: программа в списке без автозамены, чёрный список или поле пароля."""
        return (getattr(self, "blocked", False) or getattr(self, "password", False)
                or getattr(self, "exe", "") in getattr(self.cfg, "layout_auto_off", ()))

    def _init_layout(self):
        """Раскладки из Windows и детектор: словари грузятся ~1.4 с, поэтому в потоке; объект живёт до выхода."""
        try:
            st = json.loads(C.LAYOUT_STATE_FILE.read_text(encoding="utf-8"))
            self.layout_state = st if isinstance(st, dict) else {}
        except (OSError, ValueError):
            self.layout_state = {}
        undo = self.layout_state.get("undo")
        if isinstance(undo, dict):  # ключи до T-059 были самим текстом — их не храним
            self.layout_state["undo"] = {k: v for k, v in undo.items() if re.fullmatch(r"[0-9a-f]{16}", k)}
        self.pair = layout_pair()
        if not self.pair.ok:
            log.warning("исправление раскладки выключено: %s", self.pair.reason)
            return
        pair, never = self.pair, list(self.cfg.layout_never)

        def work():
            try:
                det = LayoutDetector(known=self.predictor.word_count, never=never, keymap=pair.keymap,
                                     bigram=self.predictor.bigram_prob)
                lex_best(det.ru, "а"), lex_best(det.en, "a")  # накопленные частоты словаря — не на главном потоке
            except Exception:
                log.exception("не загрузил словари раскладки")
                return
            self.cmds.put(lambda: self._set_layout(det))

        threading.Thread(target=work, daemon=True, name="layout-load").start()

    def _set_layout(self, det: LayoutDetector):
        self.layout = self.predictor.layout = det
        self.predictor.lexicons = (det.ru, det.en)  # частотные словари — и для дописывания слова
        self.miss = MissWatch(det.convert_text, lambda text: det.detect(text) is None)
        det.never = {w.lower() for w in self.cfg.layout_never}
        det._cache.clear()
        self._init_typo()
        self._update_gate()
        log.info("детектор раскладки готов (таблица клавиш: %s)", self.pair.keymap_from if self.pair else "?")

    # --- автоисправление опечаток (T-167) ---
    def _typo_mode(self) -> str:
        return getattr(self.cfg, "typo_mode", "off")

    def _typo_params(self):
        """Пороги исправителя под режим: осторожный или обычный."""
        mode = self._typo_mode()  # исправитель без pymorphy3 остался от обычного режима: осторожному он не годится
        if self.corrector is not None and mode == "careful" and self.corrector.is_word is None:
            self.corrector = None
        if self.corrector is None or mode == "off" or (mode == "careful") == self._typo_careful:
            return
        self._typo_careful = mode == "careful"
        self.corrector.p = AC.careful() if self._typo_careful else AC.Params()

    def _init_typo(self):
        """Исправитель опечаток строится в потоке (индекс двух правок ~12 с, потом из кэша на диске) и только при
        включённом режиме: словари берёт у детектора раскладки."""
        det = getattr(self, "layout", None)
        if self._typo_mode() == "off" or det is None or self.corrector is not None or self._typo_loading:
            return
        from . import morph
        if self._typo_mode() == "careful" and not morph.available():
            log.warning("осторожное исправление опечаток не работает: нет pymorphy3, без него задевались бы редкие формы")
            if not self._morph_error:
                self._install_morph()  # сами, как и модели, — один раз за запуск, дальше кнопкой в панели
            return
        self._typo_loading = True
        never = list(self.cfg.typo_never)

        def work():
            try:
                is_word = morph.is_word if morph.available() else None
                if is_word is not None:
                    is_word("тест")  # словарь pymorphy3 грузится здесь, а не на первом слове
                corr = AC.Corrector((det.ru, det.en), lm=lm.load(), never=never, is_word=is_word)
                corr.index(C.TYPO_INDEX_FILE)
            except Exception:
                log.exception("не загрузил исправитель опечаток")
                self.cmds.put(lambda: setattr(self, "_typo_loading", False))
                return
            self.cmds.put(lambda: self._set_corrector(corr))

        threading.Thread(target=work, daemon=True, name="typo-load").start()

    def _install_morph(self) -> bool:
        """Поставить pymorphy3 в фоне. False — уже ставится, уже стоит или ставить нечем."""
        from . import morph
        if self.updater is None or self._morph_busy or morph.available():
            return False
        if getattr(self.updater, "busy", "") == "updating":
            return False  # обновление пишет в то же окружение; после перезапуска модуль поставится сам
        self._morph_busy, self._morph_error = True, ""

        def work():
            try:
                self.updater.install_morph()
                morph.refresh()
                err = "" if morph.available() else "модуль поставлен, но не находится"
            except U.UpdateError as e:
                err = str(e)
            except Exception as e:  # noqa: BLE001 — иначе панель навсегда осталась бы с «ставится»
                log.exception("установка pymorphy3")
                err = str(e) or type(e).__name__
            self.cmds.put(lambda: self._on_morph(err))

        threading.Thread(target=work, daemon=True, name="morph-install").start()
        return True

    def _on_morph(self, err: str):
        self._morph_busy, self._morph_error = False, err
        if err:
            log.warning("pymorphy3: %s", err)
        else:
            self._init_typo()

    def typo_status(self) -> str:
        """Что с исправлением опечаток на самом деле: off, on, loading, installing, no_module, failed, no_layout, error."""
        from . import morph
        if self._typo_mode() == "off":
            return "off"
        if self.corrector is not None:
            return "on"
        if self._morph_busy:
            return "installing"
        if self._typo_mode() == "careful" and not morph.available():
            return "failed" if self._morph_error else "no_module"
        if self.pair is not None and not self.pair.ok:
            return "no_layout"  # словари берутся у детектора раскладки, а он без пары раскладок не грузится
        return "loading" if self.layout is None or self._typo_loading else "error"

    def _set_corrector(self, corr):
        self.corrector, self._typo_loading, self._typo_careful = corr, False, False
        self._typo_params()
        corr.extra = self._typo_known
        corr.context_cands = self._typo_likely
        corr.other = self._other_keys
        self.predictor.user.suspect = self._typo_suspect
        self._update_gate()
        log.info("исправитель опечаток готов")

    def _other_keys(self, w: str) -> str:
        """Те же клавиши в другой раскладке ("" - таблицы клавиш нет)."""
        det = getattr(self, "layout", None)
        return det.keys.convert(w, not CYR_RE.search(w)).lower() if det is not None else ""

    def _other_layout_word(self) -> bool:
        """Детектор раскладки узнал в последнем слове другую раскладку: на плашке будет ⇄, буквы менять нельзя."""
        det = getattr(self, "layout", None)
        text = self._layout_text() if det is not None else ""
        return bool(text and det.detect(text))

    def _typo_likely(self, ctx: list[str]) -> list[str]:
        """Вероятные следующие слова по двум предыдущим (кандидаты исправителю, Params.ctx_cands)."""
        if not ctx:
            return []
        n = self.corrector.p.ctx_n if self.corrector is not None else 200
        dist, _support, _g3 = self.predictor._dist(ctx[-2] if len(ctx) > 1 else "", ctx[-1], "", top=n)
        return [w for w, _p in dist[:n]]

    def _typo_suspect(self, w: str) -> bool:
        """Новое слово похоже на опечатку: исправитель без контекста заменил бы его (тогда испытательный срок)."""
        if self._typo_mode() == "off" or self.corrector is None:
            return False
        fx = self.corrector.correct(w, [], start=True)
        return bool(fx and fx.word)

    def _typo_known(self, w: str) -> float:
        """Слово известно по своим счётам или общей модели (частота в Zipf; 0 — нет). Слово на испытательном сроке
        (UserModel.trial) своим не считается, пока не наберётся."""
        n = self.predictor.user.uni.get(w, 0)
        if n >= USER_KNOWN:
            return 3.0
        pub = getattr(self.predictor, "pub", None)
        c = pub.base.uni.get(w, 0) if pub is not None else 0
        return 1.5 + math.log10(c) if c >= PUB_KNOWN else 0.0

    def _typo_auto(self, ch: str):
        """Слово закрыто разделителем и это опечатка — исправить и взвести отмену Backspace, как у раскладки."""
        if (self._typo_mode() == "off" or self.corrector is None or self._auto_off() or self.password
                or not (ch.isspace() or ch in GATE_DELIMS) or self.undo is not None):
            return  # undo взведён — это слово только что исправила раскладка
        if self.pending_reload:
            self._sync_field()
            if self.pending_reload:
                return  # поле ещё не показало набранное: где начало слова, неизвестно
        t0 = time.perf_counter()
        got = AC.last_word(self.buf[:-1])
        if got is not None and self.exe in TERMINAL_EXES and not self.corrector.known(got[0].lower()):
            self._unglue()
        got, glued = AC.last_word(self.buf[:-1]), False
        if got is None:
            got, glued = AC.glued_word(self.buf[:-1]), True
        if got is None:
            return
        if glued and self._typo_mode() == "careful" and self.buf[-2 - len(got[0])] in ".:":
            return  # после точки и двоеточия бывают адреса и сокращения
        word, ctx, start = got
        if self._end() - 1 - len(word) < getattr(self, "layout_floor", 0):
            return  # отменённое не трогаем
        fx = self.corrector.correct(word, ctx, start)
        if fx is not None and fx.word and self._other_layout_word():
            fx = dc_replace(fx, word="")
        dev = getattr(self.cfg, "typo_dev_log", False)
        if glued:
            fx = self._glue_fix(word, fx)
        elif ch in phrase.END_CHARS and self._phrase_auto(ch, word, fx, t0):
            return
        insist = not glued and fx is not None and bool(fx.word) and self._typo_insist(word, ctx)
        if dev:
            rec = self._dev_decision(word, ctx, start, fx)
            self._dev({**rec, "why": "retyped"} if insist else rec)
        if fx is None or not fx.word or insist:
            return
        field = self.caret.text_before_caret(len(word) + 1 + SYNC_LAG + 1)
        if field and not self._field_ok(field):
            log.debug("автоисправление пропущено: поле не совпадает с буфером")
            if dev:
                self._dev({"ev": "skip", "typed": word, "why": "field"})
            return
        if self.shared.gate_expired or self._typed_ahead():
            if dev:
                self._dev({"ev": "skip", "typed": word, "why": "late"})
            return
        cyr = any("а" <= c <= "я" or c == "ё" for c in fx.word.lower())
        fix = LayoutFix(erase=len(word) + 1, insert=fx.word + ch, original=word + ch, to_cyr=cyr, words=1,
                        margin=fx.score, auto=True, closed=True, switch=False)
        learned = self.learned
        if glued and fx.word.strip().lower() == word.lower():
            learned = None  # добавлен только пробел: слово выучено верно
        elif learned and learned[0] == self._end() - 1 and learned[-1].lower() == word.lower() and " " in fx.word.strip():
            self.predictor.user.unlearn(*learned[1:])  # склейку забываем, два слова не учим
            learned = None
        elif learned and learned[0] == self._end() - 1 and learned[-1].lower() == word.lower():
            # набранное уже выучено на разделителе: учим задуманное слово вместо опечатки
            self.predictor.user.unlearn(*learned[1:])
            self.predictor.user.learn(learned[1], learned[2], fx.word.strip())
            learned = self.learned = (learned[0] - len(word) + len(fx.word), learned[1], learned[2], fx.word.strip())
        else:
            learned = None
        if not glued:
            self._typo_note(self._end() - 1 - len(word), word, fx.word)
        self._typo_apply(fix, [len(word)], learned=learned, plain=glued)
        # последнее поле: где кончается исправленное, пока оно стоит на месте; None: стёрли или неизвестно
        self.typo_last = None if glued else (word.lower(), tuple(ctx[-2:]), time.monotonic(), self._end() - 1)
        log.debug("автоисправление опечатки (%s правки)", fx.edits)

    def _unglue(self):
        """Слово склеилось с предыдущим, потому что буфер потерял пробел: взять пробел из поля и выучить слово заново."""
        field = self.caret.text_before_caret(SYNC_CHARS)
        new = respace(self.buf, field, self._sync_lag()) if field else self.buf
        if new == self.buf:
            return
        learned = self.learned
        if learned and learned[0] == self._end() - 1:
            self.predictor.user.unlearn(*learned[1:])
        self.learned = None
        self._reset_buf(new)
        self._learn(self.buf[:-1])

    def _typo_insist(self, word: str, ctx: list[str]) -> bool:
        """Исправленное слово стёрли и сразу набрали так же после тех же слов: это отказ от исправления, как Backspace.
        Слово учится с полным весом, без испытательного срока."""
        last = getattr(self, "typo_last", None)
        low = word.lower()
        if last is None or last[:2] != (low, tuple(ctx[-2:])) or time.monotonic() - last[2] > RETYPE_S:
            return False
        if last[3] is not None:
            return False  # исправленное не стирали: это та же опечатка в другом месте, а не отказ (T-203)
        self.typo_last = None
        learned = self.learned
        fresh = learned and learned[0] == self._end() - 1 and learned[-1].lower() == low
        if fresh:
            self.predictor.user.unlearn(*learned[1:])
            self.predictor.user.learn(learned[1], learned[2], low)
            self.learned = None
        trial = getattr(self.predictor.user, "confirm", None)
        if trial is not None and not self.unsure:
            trial(low)
        self.undone_words = (getattr(self, "undone_words", []) + [low])[-50:]
        return True

    def _typo_moved(self):
        """Исправленное слово начали стирать или позиции в буфере сменились: повторный набор может быть отказом."""
        last = getattr(self, "typo_last", None)
        if last is not None:
            self.typo_last = (*last[:3], None)

    def _typo_apply(self, fix, lens: list[int], learned=None, plain: bool = False):
        """Заменить хвост буфера и поля и взвести отмену. plain — отмена ничему не учит (фраза, пробел после знака)."""
        self._hide()
        for n in lens:
            self.usage.typo_done("accepted", n, self.exe)
        self.buf = self.buf[:max(0, len(self.buf) - fix.erase)]
        self._append(fix.insert)
        self.sync_due = self.pending_reload = False
        self.suggestion = None
        self.undo = {"fix": fix, "prev": 0, "end": self._end(), "typo": True, "learned": learned, "plain": plain,
                     "lens": lens, "trusted": self.sync_ok and self.exe not in TERMINAL_EXES}
        self.shared.undo_armed = True
        self._insert(fix.insert, erase=fix.erase)

    def _typo_note(self, pos: int, typed: str, now: str):
        """Запомнить (в памяти), что было набрано на месте исправленного слова: нужно перерешению фразы."""
        if getattr(self, "typo_hist", None) is None:
            self.typo_hist = deque(maxlen=50)
        self.typo_hist.append((pos, typed, now))

    def _glue_fix(self, word: str, fx):
        """Пробел, пропущенный после знака: известное слово (или уже исправленное) с пробелом перед ним."""
        now = fx.word if fx is not None and fx.word else word
        if self.corrector.zipf_any(now.lower()) <= 0 and " " not in now:
            return None
        if fx is None:
            return AC.Fix(word=" " + now, typed=word, score=0.0, gap=0.0, cost=0.0, edits=1)
        return dc_replace(fx, word=" " + now)

    def _phrase_auto(self, ch: str, word: str, fx, t0: float) -> bool:
        """Предложение закрыто знаком: выбрать слова заново с учётом соседей справа (phrase.rescore) и заменить
        хвост одной вставкой вместе с исправлением последнего слова. False — менять нечего."""
        if not getattr(self.cfg, "typo_phrase", False) or self._typo_mode() != "auto":
            return False  # замена настоящих слов по соседям осторожному режиму не подходит
        text = self.buf[:-1]
        spans = phrase.tokens(text)
        if len(spans) < 2 or spans[-1][1] != len(text) or text[spans[-1][0]:] != word:
            return False
        if self._other_layout_word():
            return False  # последнее слово в другой раскладке: по нему нельзя судить и о соседях
        was = {(pos, now): typed for pos, typed, now in getattr(self, "typo_hist", None) or ()}
        undone = set(getattr(self, "undone_words", []))
        floor = getattr(self, "layout_floor", 0)
        back = PHRASE_BACK_PACED if (self.exe or "") in INSERT_PACE else PHRASE_BACK
        toks, free = [], []
        for k, (a, b, plain) in enumerate(spans):
            now = text[a:b]
            typed = was.get((self.buf_off + a, now), now)
            if k == len(spans) - 1 and fx is not None and fx.word:
                now = fx.word
            toks.append((typed, now, k == 0))
            free.append(plain and len(text) - a <= back and self.buf_off + a >= floor
                        and typed.lower() not in undone)
        left = PHRASE_MS - (time.perf_counter() - t0) * 1000
        if left <= 0:
            return False
        got = phrase.rescore(self.corrector, toks, movable=free.__getitem__, max_ms=left)
        new = {i: AC._recase(toks[i][1], w) for i, w, _g in got}
        if not new:
            return False
        if fx is not None and fx.word:
            new.setdefault(len(spans) - 1, fx.word)
        new = {i: w for i, w in new.items() if w != text[spans[i][0]:spans[i][1]]}
        if not new:
            return True   # фраза вернула последнее слово как набрано: одиночное исправление не нужно
        first = spans[min(new)][0]
        out, at = "", first
        for i in sorted(new):
            a, b, _plain = spans[i]
            out += text[at:a] + new[i]
            at = b
        out += text[at:] + ch
        old = text[first:] + ch
        field = self.caret.text_before_caret(len(old) + SYNC_LAG + 1)
        if (field and not self._field_ok(field)) or self.shared.gate_expired or self._typed_ahead():
            self._dev({"ev": "skip", "typed": word, "why": "phrase"})
            return True   # решать по устаревшему тексту нельзя и одному слову
        learned = self.learned
        last = len(spans) - 1
        if last in new and " " not in new[last] and learned and learned[0] == self._end() - 1 \
                and learned[-1].lower() == word.lower():
            self.predictor.user.unlearn(*learned[1:])
            self.predictor.user.learn(learned[1], learned[2], new[last])
        self.learned = None
        self._dev({"ev": "phrase", "was": old, "now": out,
                   "words": [[toks[i][0], toks[i][1], w] for i, w in sorted(new.items())]})
        cyr = any("а" <= c <= "я" or c == "ё" for c in out.lower())
        self.typo_hist = None
        self._typo_apply(LayoutFix(erase=len(old), insert=out, original=old, to_cyr=cyr, words=len(new), margin=0.0,
                                   auto=True, closed=True, switch=False),
                         [spans[i][1] - spans[i][0] for i in sorted(new)], plain=True)
        log.debug("перерешение фразы (%s слов)", len(new))
        return True

    def _self_fix(self, ch: str):
        """Журнал разработчика: слово стёрли Backspace и набрали заново. На разделителе после новой версии пишется
        пара: что было набрано (typed) и что стало (final), closed — стёртое слово уже было закрыто разделителем.
        was и now — весь стёртый и весь новый кусок, если стирали больше одного слова."""
        e = getattr(self, "erase", None)
        if e is None or _word_ch(ch):
            return
        self.erase = None
        snap, off, low = e
        i = low - off
        if not 0 <= i <= len(snap):
            return
        ws = i
        while ws > 0 and _word_ch(snap[ws - 1]):
            ws -= 1
        we = i
        while we < len(snap) and _word_ch(snap[we]):
            we += 1
        a = off + ws - self.buf_off
        keep = min(ws, 20)
        if a < keep or a > len(self.buf) or snap[ws - keep:ws] != self.buf[a - keep:a]:
            return  # текст перед словом другой: курсор уходил или буфер перечитан
        j = a
        while j < len(self.buf) and _word_ch(self.buf[j]):
            j += 1
        old, new = snap[ws:we], self.buf[a:j]
        if not old or not new or old == new:
            return
        got = AC.last_word(self.buf[:j])
        self._dev({"ev": "self_fix", "typed": old, "final": new, "closed": we < len(snap),
                   "ctx": got[1][-2:] if got else [], "was": snap[ws:][:80], "now": self.buf[a:][:80]})

    def _dev_decision(self, word: str, ctx: list[str], start: bool, fx) -> dict:
        """Запись журнала разработчика о закрытом слове: что набрано и почему исправлено или оставлено."""
        corr = self.corrector
        rec = {"ev": "word", "typed": word, "ctx": ctx[-2:], "start": start}
        if fx is None:
            low = word.lower()
            rec["why"] = ("skip" if not corr.correctable(word) else "known" if corr.known(low)
                          else "layout" if corr.other_layout(low) else "no_cands")
            return rec
        if fx.word:
            why = "fix"
        elif fx.score < corr.p.margin:
            why = "keep"
        else:
            why = "ambiguous"
        rec.update(why=why, fix=fx.word, score=round(fx.score, 2), gap=round(fx.gap, 2), cost=round(fx.cost, 2),
                   edits=fx.edits, cands=fx.candidates[:3])
        return rec

    def _dev(self, rec: dict):
        """Режим разработчика (typo_dev_log): журнал решений исправителя с текстом слов, DEV_DIR/typo-ДАТА.jsonl.
        Только при явном включении; обычный журнал usage.jsonl текста не содержит."""
        if not getattr(self.cfg, "typo_dev_log", False) or self.unsure:
            return
        try:
            C.DEV_DIR.mkdir(parents=True, exist_ok=True)
            row = {"t": round(time.time(), 2), "app": self.exe, **rec}
            with (C.DEV_DIR / time.strftime("typo-%Y-%m-%d.jsonl")).open("a", encoding="utf-8") as f:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
        except OSError:
            log.exception("не записал журнал разработчика")

    def _typo_undone(self, u: dict):
        """Отмена автоисправления: набранное слово — настоящее. Учим его (с полным весом, без испытательного
        срока), вторая отмена того же слова — в исключения typo_never. В поле, где пароль не исключён, ничего не
        учим и на диск не пишем: исключение действует до выхода."""
        fix = u.get("full", u["fix"])
        if u.get("plain"):
            for n in u.get("lens", ()):
                self.usage.typo_done("undone", n, self.exe)
            self._dev({"ev": "undone", "typed": fix.original.strip()})
            return
        word = fix.original.strip().strip("".join(GATE_DELIMS)).lower()
        learned = u.get("learned")
        if learned:
            self.predictor.user.unlearn(*learned[1:])
            self.predictor.user.learn(learned[1], learned[2], word)
            self.learned = None
        trial = getattr(self.predictor.user, "confirm", None)
        if trial is not None and not self.unsure:
            trial(word)
        self.usage.typo_done("undone", len(word), self.exe)
        self._dev({"ev": "undone", "typed": word})
        if not u.get("trusted", True):
            return
        key = self._reject_key("typo " + word)
        undo = self._reject_counts("typo_undo")
        n = undo.pop(key, 0) + 1
        undo[key] = n
        while len(undo) > LAYOUT_STATE_MAX:
            undo.pop(next(iter(undo)))
        if n >= 2:
            undo.pop(key)
            if word not in self.cfg.typo_never:
                if not self.unsure:
                    self.cfg.typo_never.append(word)
                    self.cfg.save()
                if self.corrector is not None:
                    self.corrector.never.add(word)
            self.usage.typo_done("never", len(word), self.exe)
            log.info("слово ушло в исключения автоисправления (после второй отмены)")
        self._save_rejects()

    def layout_status(self) -> str:
        """Для панели: почему исправление раскладки не работает или что оно работает."""
        if self.pair is None:
            return ""
        if not self.pair.ok:
            return "выключено: " + self.pair.reason
        if self.layout is None:
            return "словари загружаются"
        return "работает" + ("" if self.pair.keymap_from == "windows" else " (запасная таблица клавиш)")

    def _layout_blocked(self) -> bool:
        """Сейчас активна не русская и не английская раскладка (например, грузинская): детектор молчит."""
        if self.pair is None or not self.pair.ok:
            return False
        return primary_lang(focus_hkl(self.fg)) not in (LANG_RUSSIAN, LANG_ENGLISH)

    def _layout_text(self, manual: bool = False) -> str | None:
        """Текст для детектора: после «нижней границы» (отменённое и отклонённое не берём), не длиннее LAYOUT_TAIL.

        None — детектора нет (грузится), Predictor применит прежнее правило; "" — раскладку сейчас не проверяем.
        """
        if self.layout is None:
            return None
        if self._layout_blocked():
            return ""
        if manual:  # ручная клавиша: явная просьба, «нижняя граница» от отката её не останавливает (T-155)
            return self.buf[-LAYOUT_TAIL:]
        return self.buf[max(0, self.layout_floor - self.buf_off):][-LAYOUT_TAIL:]

    def _later(self, ms: int, fn, *args):
        self.root.after(ms, fn, *args)

    def _switch(self, cyr: bool, row: dict | None = None):
        if self.pair is not None and self.pair.ok:
            self._switch_hkl(self.pair.hkl(cyr), row)

    def _switch_hkl(self, hkl: int, row: dict | None = None):
        """Попросить окно с фокусом сменить раскладку и через SWITCH_CHECK_MS проверить, что сменилась.

        Не сменилась — повтор в окно верхнего уровня и ещё одна проверка; итог — row["switch_ok"].
        """
        if not hkl:
            return
        if focus_hkl(self.fg) & 0xFFFFFFFF == hkl & 0xFFFFFFFF:
            if row is not None:
                row["switch_ok"] = True
            return
        switch_layout(hkl, self.fg)
        # окно применит просьбу позже, а придержанные нажатия повторяются сразу: хук переводит их уже в новой
        self.shared.hkl_override, self.shared.hkl_override_until = hkl, time.perf_counter() + SWITCH_OVERRIDE_S
        self._later(SWITCH_CHECK_MS, self._check_switch, hkl, 0, row)

    def _check_switch(self, hkl: int, attempt: int, row: dict | None):
        if focus_hkl(self.fg) & 0xFFFFFFFF == hkl & 0xFFFFFFFF:
            ok = True
        elif attempt == 0:
            switch_layout(hkl, self.fg, top=True)
            self._later(SWITCH_CHECK_MS, self._check_switch, hkl, 1, row)
            return
        else:
            ok = False
            log.warning("раскладка не переключилась в %s", self.exe or "?")
        if row is not None:
            row["switch_ok"] = ok

    def _disarm_undo(self):
        self.undo = None
        self.shared.undo_armed = False

    def _apply_layout(self, fix, how: str, before_insert=None) -> tuple[dict, int]:
        """Стереть fix.erase символов, вставить fix.insert, переключить раскладку. → (строка журнала, прежняя HKL).

        Раскладку просим сменить до вставки: в конце вставки хук повторяет придержанные нажатия, и они должны
        попасть в окно уже в новой раскладке. before_insert(prev) — успеть взвести отмену до этих повторов.
        """
        prev = focus_hkl(self.fg) if self.pair is not None and self.pair.ok else 0
        self._hide()
        info = layout_info(fix.original, fix.to_cyr, fix.words, self._layout_mode(), how)
        row = self.usage.layout_done("accepted", info, self.exe)
        self.usage.reset("layout")
        self.stats.layout_fixed(fix.erase, len(fix.insert))
        if getattr(fix, "switch", True):
            self._switch(fix.to_cyr, row)  # «main b stable»: «b» исправлено задним числом, окно уже в нужной
        elif row is not None:
            row["switch_ok"] = True
        self._remember()
        self.buf = self.buf[:max(0, len(self.buf) - fix.erase)]
        self._append(fix.insert)
        self.sync_due = self.pending_reload = False  # поле ещё обрабатывает замену: сверять с ним рано
        self.suggestion = None
        if before_insert:
            before_insert(prev)
        self._insert(fix.insert, erase=fix.erase)
        return row, prev

    def _layout_auto(self, ch: str):
        """Автозамена: слово закрыто разделителем, детектор уверен — исправить и взвести отмену Backspace."""
        if (self._layout_mode() != "auto" or self.layout is None or self.pair is None or not self.pair.ok
                or self._auto_off() or not (ch.isspace() or ch in GATE_DELIMS)):
            return
        if self.pending_reload:
            self._sync_field()  # контекст после клика: сначала настоящий текст поля
        part, self.inword = getattr(self, "inword", None), None
        text = self._layout_text()
        fix = self.layout.detect(text) if text else None
        if not fix or not (fix.auto and fix.closed):
            if part is not None:
                self._rearm_inword(part)
            return
        field = self.caret.text_before_caret(fix.erase + SYNC_LAG + 1)
        if field and not self._field_ok(field):
            log.debug("автозамена раскладки пропущена: поле не совпадает с буфером")
            if DEBUG:
                log.debug("  буфер %r, поле %r", self.buf[-16:], field[-16:])
            return
        if self.shared.gate_expired:
            return  # сторож гейта уже отпустил набранное после разделителя: стирать вслепую нельзя
        if self._typed_ahead():
            return
        # отмена считается отказом от слова (две — в исключения) только там, где поле сверяется с набором:
        # в терминале и при выключенной сверке Backspace после замены ничего не подтверждает (T-105)
        trusted = self.sync_ok and self.exe not in TERMINAL_EXES

        def arm(prev):  # Backspace, придержанный с пробела, повторится в конце вставки — он уже отмена
            self.undo = {"fix": fix, "prev": prev or self.pair.hkl(not fix.to_cyr), "end": self._end(),
                         "trusted": trusted}
            self.shared.undo_armed = True

        self._apply_layout(fix, "auto", before_insert=arm)
        log.debug("автозамена раскладки (%s слов)", fix.words)

    def _rearm_inword(self, part: dict):
        """Слово, исправленное посреди набора, дописано: отмена двумя Backspace — как после замены на пробеле."""
        done = self.buf[max(0, part["start"] - self.buf_off):]
        fix = part["fix"]
        rest = done[len(fix.insert):-1]
        if part["start"] < self.buf_off or not done.startswith(fix.insert) or any(c.isspace() for c in rest):
            return
        orig = fix.original + self.layout.keys.convert(rest, not fix.to_cyr) + done[-1]
        full = dc_replace(fix, erase=len(orig), insert=done, original=orig, closed=True)
        self.undo = {"fix": full, "prev": part["prev"], "end": self._end(),
                     "counted": (fix.erase, len(fix.insert)),  # в статистику попало только начало слова
                     "trusted": self.sync_ok and self.exe not in TERMINAL_EXES}
        self.shared.undo_armed = True

    def _layout_inword(self, ch: str):
        """Автозамена посреди слова (T-176): начало слова однозначно набрано не в той раскладке — переводим его и
        переключаем окно, не дожидаясь пробела. Следующие клавиши придерживаем на время решения; если новые уже ушли
        в окно, пропускаем: решим на следующей букве."""
        if (not getattr(self.cfg, "layout_inword", True) or ch.isspace() or self._layout_mode() != "auto"
                or self.layout is None or self.pair is None or not self.pair.ok or self._auto_off()
                or self.pending_reload):
            return
        text = self._layout_text()
        fix = self.layout.detect_inword(text) if text else None
        if not fix or self._undone_inword(fix.original.split()[-1].lower()):
            return  # это слово уже отменяли: до пробела не трогаем
        sh = self.shared
        hold = getattr(self.hook, "hold_input", None)
        if hold is not None and not hold(sh.handling_seq):
            return
        try:
            field = self.caret.text_before_caret(fix.erase + self._sync_lag() + 1)
            if field and not self._field_ok(field):
                log.debug("замена посреди слова пропущена: поле не совпадает с буфером")
                return
            if sh.gate_expired or self._typed_ahead():
                return

            def arm(prev):
                # обрывок слова в исключения не годится: отмену не считаем
                self.undo = {"fix": fix, "prev": prev or self.pair.hkl(not fix.to_cyr), "end": self._end(),
                             "trusted": False}
                self.inword = {"start": self._end() - len(fix.insert), "fix": fix, "prev": self.undo["prev"]}
                sh.undo_armed = True

            self._apply_layout(fix, "auto", before_insert=arm)
            log.debug("автозамена раскладки посреди слова (%s слов)", fix.words)
        finally:
            if hold is not None:
                self.hook.release_held()

    def _undone_inword(self, start: str) -> bool:
        """Начало слова совпадает с отменённым. Отменить могли и обрывок («cgti»): его продолжение — то же слово.
        Короткие слова цепочки («yt») продолжением не считаем: с них начинается слишком много других слов."""
        least = self.layout.p.inword_letters
        return any(w.startswith(start) or (len(w) >= least and start.startswith(w))
                   for w in getattr(self, "undone_words", ()))

    def _layout_enter(self) -> bool:
        """Enter при автозамене (T-158): последнее слово исправить без пробела после него. → True, если слово набрано
        в чужой раскладке (исправлено или нарочно оставлено): опечатку в нём не ищем.

        Хук придержал сам Enter и повторит его после решения; отмену Backspace не взводим: сообщение уже уйдёт.
        """
        if getattr(self, "layout", None) is None or self._auto_off() or self.password:
            return False
        if self.pending_reload:
            self._sync_field()
        text = self._layout_text()
        fix = self.layout.detect_end(text) if text else None
        if not fix or not fix.auto or self._layout_mode() != "auto" or self.pair is None or not self.pair.ok:
            return bool(fix)
        if self._undone_before(fix.original):
            log.debug("исправление перед Enter пропущено: это слово уже отменяли")
            return True
        why = self._enter_refused(fix.erase)
        if why:
            log.debug("исправление раскладки перед Enter пропущено: %s", why)
            return True
        try:
            self._apply_layout(fix, "auto")
        finally:
            self.shared.typing = False
        log.debug("автозамена раскладки перед Enter (%s слов)", fix.words)
        return True

    def _enter_refused(self, erase: int) -> str:
        """Последняя проверка перед заменой на Enter: почему нельзя стирать erase символов ("" — можно).

        «Можно» занимает гейт (shared.typing): сторож уже не отпустит Enter между проверкой и стиранием. Снимает его
        конец вставки, вызывающий обязан сделать это и при ошибке."""
        field = self.caret.text_before_caret(erase + SYNC_LAG + 1)
        if field and not self._field_ok(field):
            return "field"
        if getattr(self, "caret_moved", False) and _word_ch((self._after_caret() or " ")[0]):
            return "inside"  # курсор поставили внутрь слова: перед ним только его начало
        if self._typed_ahead():
            return "late"
        claim = getattr(self.hook, "claim_gate", None)
        return "" if (claim() if claim else not self.shared.gate_expired) else "late"  # Enter уже отпущен: сообщение ушло

    def _typo_enter(self):
        """Enter придержан хуком: опечатка в последнем слове исправляется без разделителя после него.

        Отменить нельзя (сообщение сразу уходит), поэтому строже, чем на пробеле: перевес над вторым кандидатом не
        меньше Params.enter_gap, слова с большой буквы посреди предложения и уже отменённые не трогаются, в терминале
        только кириллица (латиница там чаще команда)."""
        if self._typo_mode() == "off" or self.corrector is None or self._auto_off() or self.password:
            return
        if self.pending_reload:
            self._sync_field()
        got = AC.last_word(self.buf)
        if got is None:
            return
        word, ctx, start = got
        low = word.lower()
        marks = "".join(GATE_DELIMS)  # отменённое помнится вместе со знаком, на котором исправляли
        undone = any(low == w.strip(marks) for w in getattr(self, "undone_words", ()))
        counts = {**((self.layout_state or {}).get("typo_undo") or {}), **((self.unsure_state or {}).get("typo_undo") or {})}
        cyr = any("а" <= c <= "я" or c == "ё" for c in low)
        if (self._end() - len(word) < getattr(self, "layout_floor", 0) or undone
                or self._reject_key("typo " + low) in counts
                or (not cyr and self.exe in TERMINAL_EXES)):
            return
        fx = self.corrector.correct(word, ctx, start)
        rec = {**self._dev_decision(word, ctx, start, fx), "enter": True}
        weak = fx is None or not fx.word or fx.gap < self.corrector.p.enter_gap or (word[:1].isupper() and not start)
        if weak and rec["why"] == "fix":
            rec["why"] = "enter_weak"
        self._dev(rec)
        if weak:
            return
        why = self._enter_refused(len(word))
        if why:
            self._dev({"ev": "skip", "typed": word, "why": why})
            return
        try:
            self._hide()
            self.usage.typo_done("accepted", len(word), self.exe)
            self.buf = self.buf[:len(self.buf) - len(word)]
            self._append(fx.word)
            self.sync_due = self.pending_reload = False
            self.suggestion = None
            self._insert(fx.word, erase=len(word))
        finally:
            self.shared.typing = False
        log.debug("автоисправление опечатки перед Enter (%s правки)", fx.edits)

    def _typed_ahead(self) -> bool:
        """В окно уже ушли нажатия новее того, по которому решаем (T-174): стирание по буферу снесло бы их, а
        поле с отставанием (UIA в Electron) этого не покажет, сверка с ним не спасает."""
        sh = self.shared
        if getattr(sh, "passed_seq", 0) > sh.handling_seq:
            log.debug("автозамена раскладки пропущена: в окне уже набрано дальше")
            return True
        return False

    def _layout_undo(self) -> bool:
        """Backspace, который хук проглотил после автозамены.

        Первый стирает только пробел или знак после исправленного слова (поставить запятую вместо пробела —
        не повод отменять исправление), раскладка остаётся новой и отмена взведена дальше. Следующий Backspace,
        уже по самому слову, возвращает написанное и прежнюю раскладку.
        """
        u, self.undo = self.undo, None
        self.shared.undo_armed = False
        if u is None or u["end"] != self._end():
            send_key(VK_BACK, extra=MAGIC)  # отменять уже нечего — это был обычный Backspace
            return self._handle("bs")
        self.inword = None
        fix = u["fix"]
        if not u.get("soft") and fix.insert and not fix.insert[-1].isalnum() and len(fix.insert) > 1:
            send_key(VK_BACK, extra=MAGIC)
            self._handle("bs")  # закрывает окно отмены — взводим снова, уже без разделителя
            cut = 1 if fix.original and not fix.original[-1].isalnum() else 0
            self.undo = {**u, "fix": dc_replace(fix, insert=fix.insert[:-1], erase=fix.erase - cut,
                                                original=fix.original[:len(fix.original) - cut]),
                         "full": fix, "end": self._end(), "soft": True}
            self.shared.undo_armed = True
            return True
        fix = u["fix"]
        words = u.get("full", fix).original.lower().split()
        self.undone_words = (getattr(self, "undone_words", []) + words)[-50:]  # только в памяти, до выхода
        full = u.get("full", fix)  # исправление целиком, с разделителем: для журнала, статистики и исключений
        self._hide()
        if not u.get("typo"):
            self._switch_hkl(u["prev"])  # до вставки: придержанные нажатия повторятся уже в прежней раскладке
        self.buf = self.buf[:max(0, len(self.buf) - len(fix.insert))]
        self._append(fix.original)
        self.layout_floor = self._end()  # отменённое детектор больше не трогает
        self.sync_due = False
        self._insert(fix.original, erase=len(fix.insert))
        if u.get("typo"):
            self._typo_undone(u)
            return True
        info = layout_info(full.original, full.to_cyr, full.words, self._layout_mode(), "auto")
        self.usage.layout_done("undone", info, self.exe)
        self.stats.layout_fixed(*u.get("counted", (full.erase, len(full.insert))), undo=True)
        if u.get("trusted", True):
            self._count_reject(full, info)
        else:
            log.debug("отмена автозамены без сверки поля: в исключения не считаю")
        return True

    def _never_words(self, original: str) -> list[str]:
        """Слова исправления в том виде, как их узнаёт детектор: у слова с , . ; ' [ ] в латинице это часть слова."""
        words = []
        for tok in original.split():
            core = self.layout.never_key(tok)
            if core and (len(core) >= 3 or len(original.split()) == 1) and core not in words:
                words.append(core)
        return words

    @staticmethod
    def _reject_key(text: str) -> str:
        return hashlib.sha1("".join(text.lower().split()).encode("utf-8")).hexdigest()[:16]

    def _undone_before(self, original: str) -> bool:
        """Исправление этого текста (или одного из его слов) уже отменяли: есть счёт отказов в layout_state."""
        undo = {**((self.layout_state or {}).get("undo") or {}), **((self.unsure_state or {}).get("undo") or {})}
        return any(self._reject_key(t) in undo for t in [original, *original.split()] if t.strip())

    def _reject_counts(self, name: str) -> dict:
        """Счётчики отказов по хэшу слова. Не знаем, пароль ли это, — отдельные, которые на диск не попадут."""
        attr = "unsure_state" if self.unsure else "layout_state"
        if getattr(self, attr) is None:
            setattr(self, attr, {})
        return getattr(self, attr).setdefault(name, {})

    def _save_rejects(self):
        if self.unsure:
            return
        try:
            C.LAYOUT_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
            C.LAYOUT_STATE_FILE.write_text(json.dumps(self.layout_state, ensure_ascii=False), encoding="utf-8")
        except OSError:
            log.exception("не сохранил layout_state.json")

    def _count_reject(self, fix, info: dict):
        """Второй отказ от исправления того же слова (отмена автозамены или Esc на плашке) — в исключения (layout_never).

        Счётчики хранятся по хэшу слова, а не по тексту, и не больше LAYOUT_STATE_MAX: набранное на диск не пишем.
        В поле, где пароль не исключён, и счёт, и исключение только в памяти.
        """
        key = self._reject_key(fix.original)
        undo = self._reject_counts("undo")
        n = undo.pop(key, 0) + 1   # заново в конец: самые давние отказы забываются первыми
        undo[key] = n
        while len(undo) > LAYOUT_STATE_MAX:
            undo.pop(next(iter(undo)))
        if n >= 2:
            undo.pop(key)
            new = [w for w in self._never_words(fix.original) if w not in self.cfg.layout_never]
            if new:
                if not self.unsure:
                    self.cfg.layout_never.extend(new)
                    self.cfg.save()
                self.layout.never |= set(new)
                self.layout._cache.clear()
            self.usage.layout_done("never", info, self.exe)
            log.info("слово ушло в исключения раскладки (после второй отмены)")
        self._save_rejects()

    def _layout_key(self, vk: int) -> bool:
        """Ручная клавиша: повтор сразу после перевода откатывает; есть выделение — переводит его; иначе последнюю цепочку."""
        prev_manual, self.manual = self.manual, None
        det = self.layout
        if det is None or self.pair is None or not self.pair.ok or self.password:
            self._pass_through("layout_key", (vk,))
            return True
        mode = self._layout_mode()
        if prev_manual and time.time() - prev_manual["t"] <= MANUAL_UNDO_S and prev_manual["fg"] == self.fg:
            m = prev_manual
            self._hide()
            self._switch_hkl(m["prev"])  # до вставки, как и при исправлении
            self._insert(m["original"], erase=len(m["insert"]))
            self.buf = self.buf[:max(0, len(self.buf) - len(m["insert"]))]
            self._append(m["original"])
            self.layout_floor = self._end()
            self.sync_due = False
            info = layout_info(m["original"], m["to_cyr"], m["words"], mode, "hotkey")
            self.usage.layout_done("undone", info, self.exe)
            self.stats.layout_fixed(len(m["original"]), len(m["insert"]), undo=True)
            return True
        get_sel = getattr(self.caret, "selected_text", None)
        try:
            sel = get_sel(SELECTION_MAX) if get_sel else None  # нет UIA или поле не отдаёт текст — выделения нет
        except SelectionTooLong:
            log.info("выделение длиннее %s симв. или из нескольких кусков — раскладку не перевожу", SELECTION_MAX)
            return True  # набор поверх стёр бы непрочитанный остаток
        if sel:
            conv, to_cyr = det.convert_text(sel)
            if conv == sel:
                return True
            prev = focus_hkl(self.fg)
            self._hide()
            info = layout_info(sel, to_cyr, len(sel.split()), mode, "hotkey")
            row = self.usage.layout_done("accepted", info, self.exe)
            self.usage.reset("layout")
            self.stats.layout_fixed(len(sel), len(conv))
            self._switch(to_cyr, row)  # до вставки, как и при исправлении
            self._insert(conv)  # набор поверх выделения заменяет его
            self._reset_buf()
            self.pending_reload = True   # текст вокруг выделения неизвестен — перечитаем из поля
            self.sync_due = False
            self.manual = {"t": time.time(), "insert": conv, "original": sel, "to_cyr": to_cyr,
                           "words": len(sel.split()), "prev": prev, "fg": self.fg}
            return True
        text = self._layout_text(manual=True)
        fix = det.convert_last(text) if text else None
        if fix is None or fix.insert == fix.original:
            return True
        _row, prev = self._apply_layout(fix, "hotkey")
        self.manual = {"t": time.time(), "insert": fix.insert, "original": fix.original, "to_cyr": fix.to_cyr,
                       "words": fix.words, "prev": prev, "fg": self.fg}
        return True

    def _pass_through(self, kind: str, args: tuple):
        """Клавишу проглотил хук, а действовать не нужно (выключено, чёрный список, пароль): вернуть её окну."""
        if kind == "layout_undo":
            send_key(VK_BACK, extra=MAGIC)
        elif kind == "layout_key" and args and args[0]:
            send_key(args[0], extra=MAGIC)

    def _miss_bs(self, removed: str):
        if self.miss is not None and removed and self._layout_mode() != "off":
            self.miss.bs(removed)

    def _miss_char(self, ch: str):
        if self.miss is None or self._layout_mode() == "off":
            return
        ev = self.miss.char(ch)
        if ev:
            self.usage.layout_missed(self.exe, ev["dir"], ev["len"])

    # --- цикл ---
    def run(self):
        self.hook.start()
        try:
            self.panel = panel.start(self)
            log.info("панель: http://127.0.0.1:%s", self.panel.url.split(":")[2].split("/")[0])
        except Exception:
            log.exception("веб-панель не запустилась")
        self._start_tray()
        self._tell_recovered()
        self._update_started()
        if os.environ.pop("HALFWORD_OPEN_PANEL", None):
            self._open_panel()  # перезапуск после «Обновить» в панели: старая вкладка уже не пустит (новый ключ)
        log.info("запущено; вкл/выкл — Ctrl+Alt+F12 или иконка в трее; версия %s (код %s)",
                 version.label(version.RUNNING), version.RUNNING["code"])
        self.root.bind("<<HalfwordWake>>", self._wake_poll)
        self._poll_job = self.root.after(10, self._poll)
        threading.Thread(target=self._waker, daemon=True, name="poll-wake").start()
        try:
            self.root.mainloop()
        finally:
            self._shutdown()

    def _waker(self):
        """Поток: в очереди событие, а цикл спит длинным шагом — будим его виртуальным событием tk.

        Сам хук tk не трогает (вызов tk из чужого потока ждёт главный поток), он только взводит флаг."""
        while True:
            self._wake.wait()
            self._wake.clear()
            if self._poll_ms <= POLL_FAST_MS:
                continue  # и так проснётся через 8 мс
            try:
                self.root.event_generate("<<HalfwordWake>>", when="tail")
            except RuntimeError:
                time.sleep(0.05)  # главный цикл ещё не запущен или уже остановлен
            except tk.TclError:
                return  # окно уничтожено — выход

    def _wake_poll(self, _ev=None):
        """Круг цикла сейчас, а не по долгому таймеру простоя."""
        if self._poll_job is None:
            return
        self.root.after_cancel(self._poll_job)
        self._poll()

    def _poll(self):
        """Круг главного цикла. Следующий ставим и после ошибки: иначе программа висела бы до перезапуска (T-168)."""
        self._poll_job = None
        try:
            self._poll_round()
        except Exception as e:  # noqa: BLE001
            self._log_error("круг главного цикла прервался", e)
        finally:
            self._poll_job = self.root.after(self._poll_ms, self._poll)

    def _log_error(self, what: str, e: Exception):
        """Ошибка и место в коде. Текст пишем только у ошибок диска: в остальных бывает набранное слово."""
        seen, now = self.__dict__.setdefault("_errors_at", {}), time.monotonic()
        key = (what, type(e))
        if key in seen and now - seen[key] < ERROR_LOG_S:
            return
        seen[key] = now
        log.error("%s: %s%s\n%s", what, type(e).__name__, f": {e}" if isinstance(e, OSError) else "",
                  "".join(traceback.format_tb(e.__traceback__)))

    def _poll_round(self):
        changed = typed = False
        try:
            while True:
                ev = self.events.get_nowait()
                self.last_seq = self.shared.handling_seq = ev[0]
                try:
                    typed = self._handle(ev[1], *ev[2:]) or typed
                finally:
                    # решение по разделителю, на котором хук придержал ввод, принято — отпускаем; ранние события — нет
                    if self.shared.gated and ev[0] >= self.shared.gate_seq:
                        self.hook.release_held()
                if ev[1] == "char":
                    self.typed_exe = self.exe  # для пунктов трея «выключить в <программе>»
                changed = True
        except queue.Empty:
            pass
        try:
            while True:
                self.cmds.get_nowait()()
        except queue.Empty:
            pass
        if changed:
            usage, hook = getattr(self, "usage", None), getattr(self, "hook", None)
            cur0 = usage.cur if usage else None
            self._show_now()
            if usage and self.shared.visible and getattr(hook, "emit_seq", -1) == self.last_seq:
                self.root.after_idle(self._lat_done, hook.emit_t, usage.cur if usage.cur is not cur0 else None)
            self.root.after(SHOW_DELAY_MS, self._refresh, self.last_seq)
        if typed:  # текст изменился: генерацию по старому тексту бросаем, по новому — заново
            self.llm.cancel()
            self.root.after(self.cfg.llm_delay_ms, self._ask_llm, self.last_seq)
            self.root.after(self.cfg.llm_pause_ms, self._ask_long, self.last_seq)
        if time.time() - self.power_checked > 15:
            self._manage_llm()
        if self.llm.ready != self.llm_was_ready:
            self.llm_was_ready = self.llm.ready
            if self.tray:
                self.tray.update_menu()
        if time.time() - self.last_save > SAVE_EVERY_S:
            self._save()
        self._tick()
        now = time.monotonic()
        if changed:
            self._activity = now
        self._poll_ms = poll_delay(now - self._activity)

    def _lat_done(self, t0: float, ep):
        """T-120: от нажатия (хук) до отрисовки плашки, мс; новому показу пишем в журнал, сводка в лог (только числа)."""
        ms = (time.perf_counter() - t0) * 1000
        if ep is not None and ep.lat is None:
            ep.lat = int(ms)
        lat = self.__dict__.setdefault("_lat", [])
        lat.append(ms)
        if len(lat) >= 300:
            s = sorted(lat)
            log.info("задержка показа, мс: p50 %.0f p90 %.0f p95 %.0f max %.0f (n %d)",
                     s[len(s) // 2], s[int(len(s) * .9)], s[int(len(s) * .95)], s[-1], len(s))
            lat.clear()

    def _save(self):
        """Каждый файл отдельно и при любой ошибке, не только диска: на модель в несколько МБ может не хватить памяти.
        Несохранённое остаётся в памяти, повтор через SAVE_EVERY_S."""
        self.last_save = time.time()
        user, stats = self.predictor.user, self.stats
        user.decay(time.time())  # раз в неделю, если приложение не перезапускали
        for what, due, write in (("модель", user.dirty, lambda: user.save(C.USER_MODEL)),
                                 ("статистику", stats.dirty, stats.save), ("журнал", True, self.usage.flush)):
            if not due:
                continue
            try:
                write()
            except Exception as e:  # noqa: BLE001
                self._log_error(f"не сохранил {what}", e)

    def _check_password(self, hwnd):
        """Поле пароля? Не удалось узнать — подсказки работают, но слова не запоминаем, пока не выясним."""
        got = self.caret.is_password(hwnd)
        self.password = bool(got)
        self.unsure = got is None
        self.unsure_at = time.time()
        self._update_gate()

    def _learn(self, text: str):
        if self.cfg.learn and not self.unsure and WORD_END_RE.search(text):
            got = self.predictor.learn_from(text)
            if got:
                self.learned = (self._end() - len(self.buf) + len(text), *got)

    def _unlearn_if_erased(self):
        """Курсор ушёл назад внутрь только что выученного слова — его исправляют: счёт откатываем."""
        if self.learned and self._end() < self.learned[0]:
            self.predictor.user.unlearn(*self.learned[1:])
            log.debug("исправленное слово разучено")
            self.learned = None

    def _handle(self, kind: str, *args) -> bool:
        """→ True, если событие могло изменить текст (тогда LLM спрашиваем заново)."""
        self._remember()
        if kind != "layout_undo":
            self._disarm_undo()  # любое событие, кроме самой отмены, закрывает окно отмены автозамены
        if kind != "layout_key":
            self.manual = None
        if kind in ("enter", "reset", "dismiss", "layout_undo", "layout_key") and self.miss is not None:
            self.miss.other()
        if kind == "toggle":
            self._set_enabled(not self.shared.enabled)
            return True
        if kind == "variant":
            if len(self.variants) > 1:
                self.usage.cycle()
            self._cycle(args[0])
            return False
        hwnd = user32.GetForegroundWindow()
        if hwnd != self.fg:
            self.fg = hwnd
            self._reset_buf()
            self.typo_last = None  # в другом окне повтор опечатки не отказ
            self._hide()  # подсказка была для другого окна: по Tab в новом её вставлять нельзя
            self.need_check = True
            self.pending_reload = False
            self.sync_ok, self.sync_miss = True, 0
            self.keyed = ""
            self.caret_moved = True
            self.exe = process_name(hwnd)
            self.blocked = self.exe in self.cfg.blacklist
            self.password = self.unsure = False
            self._update_gate()
            self.usage.reset("window")
            log.debug("окно: %s%s", self.exe, " (чёрный список)" if self.blocked else "")
        if not self.shared.enabled or self.blocked:
            self._pass_through(kind, args)  # хук проглотил клавишу раскладки, а мы здесь молчим
            if self.buf:
                self._reset_buf()
            self.usage.reset("off")
            return True
        self.sync_due = kind in ("char", "bs")  # после набора сверим буфер с полем (_sync_field)
        if kind in ("char", "bs", "enter", "reset"):
            self.partial = False
        if kind == "char":
            ch = args[0]
            if not self.llm.running:
                self._manage_llm()
            if self.need_check:
                self.need_check = False
                self._check_password(hwnd)
                if self.password:
                    log.debug("поле пароля — пропускаю")
                elif not self.buf:
                    # после клика/стрелок/смены окна текст перед курсором перечитаем из поля в _refresh:
                    # там приложение уже вставило символ и не надо гадать, есть ли он в поле
                    self.pending_reload = True
            elif self.unsure and time.time() - self.unsure_at >= PASSWORD_RETRY:
                self._check_password(hwnd)
            if self.password:
                if self.buf:
                    self._reset_buf()
                self.usage.reset("password")
                return True
            now = time.time()
            if self.last_key and now - self.last_key < 1.5:
                self.gaps = (self.gaps + [(now - self.last_key) * 1000])[-6:]
            self.last_key = now
            self.stats.typed()
            self.usage.char(ch)
            self._miss_char(ch)
            if not re.match(rf"[{WORD_CH}\-'’@]", ch):  # «name@» — начало адреса почты, не слово (T-180)
                self._learn(self.buf)
            self._append(ch)
            self.keyed = (self.keyed + ch)[-TERMINAL_LAG:]
            self.dismissed = False
            self._layout_auto(ch)
            self._layout_inword(ch)
            self._typo_auto(ch)
            self._self_fix(ch)
        elif kind == "bs":
            self.inword = None
            if getattr(self.cfg, "typo_dev_log", False) and getattr(self, "erase", None) is None:
                self.erase = [self.buf, self.buf_off, self._end()]
            self._miss_bs(self.buf[-1:])
            self.buf = self.buf[:-1]
            self.keyed = self.keyed[:-1]
            self._unlearn_if_erased()
            last = getattr(self, "typo_last", None)
            if last is not None and last[3] is not None and self._end() < last[3]:
                self._typo_moved()
            if getattr(self, "erase", None) is not None:
                self.erase[2] = min(self.erase[2], self._end())
            self.usage.bs()
            self.dismissed = False
        elif kind == "enter_fix":
            if not self._layout_enter():  # хук придержал Enter: решить по последнему слову, Enter повторится после
                self._typo_enter()
            return True
        elif kind == "enter":
            # буфер не стираем: предыдущие абзацы и сообщения — контекст для LLM
            self._learn(self.buf)
            self.usage.char("\n")
            if self.buf:
                self._append("\n")
            self.need_check = True
            self.caret_moved = False  # дальше набор идёт с начала новой строки: внутри слова курсор не стоит
            self.anchor = None
            self.dismissed = False
            self.erase = None
            self.typo_last = None  # сообщение ушло или началась новая строка: повтор опечатки там не отказ
            self.keyed = ""  # набранное до Enter в новой строке поля не стоит: с ним пересверка не сходилась (T-176)
            if self.exe in TERMINAL_EXES:
                self.sync_ok, self.sync_miss = True, 0  # новая строка ввода: сверке новая попытка
        elif kind == "reset":
            if args and args[0] == "ctrl-bs" and self.learned and self._end() - self.learned[0] <= 1:
                # Ctrl+Backspace сразу после выученного слова (принятой подсказки) стирает его целиком: откатить счёт
                self.predictor.user.unlearn(*self.learned[1:])
                log.debug("стёртое Ctrl+Backspace слово разучено")
                self.learned = None
            self.usage.reset(args[0] if args else "")
            self._reset_buf()
            self.keyed = ""
            self.inword = None
            self.need_check = self.caret_moved = True
            self.pending_reload = False
        elif kind == "dismiss":
            s = self.suggestion
            if s is not None and s.level == "layout":
                self.layout_floor = self._end()  # отклонённое исправление детектор не предлагает снова
                if s.fix is not None and self.layout is not None:
                    # слово, которое детектор считает опечаткой, не учится: без счёта отказов плашка была бы вечной
                    self._count_reject(s.fix, self._layout_info(s, s.fix.to_cyr))
            self.dismissed = True
            self.hold = None
            self.usage.dismiss()
        elif kind == "layout_undo":
            return self._layout_undo()
        elif kind == "layout_key":
            return self._layout_key(*args)
        elif kind in ("accept", "accept_word"):
            self._accept(kind == "accept_word", *args)
        return True

    # --- буфер: скользящее окно BUF_MAX с абсолютным смещением начала ---
    def _end(self) -> int:
        """Абсолютная позиция курсора: не сбивается, когда начало буфера обрезается."""
        return self.buf_off + len(self.buf)

    def _append(self, s: str):
        self.buf += s
        over = len(self.buf) - BUF_MAX
        if over > 0:
            self.buf = self.buf[over:]
            self.buf_off += over

    def _reset_buf(self, text: str = ""):
        """Другой текст вместо прежнего: старые ответы LLM, позиция каретки и показанные подсказки к нему не относятся."""
        end = self._end()
        self.buf_off += len(self.buf) + 1
        self.buf = text[-BUF_MAX:]
        last = getattr(self, "typo_last", None)
        at = last[3] + self._end() - end if text and last is not None and last[3] is not None else 0
        if at > self.buf_off:
            self.typo_last = (*last[:3], at)  # сверка с полем: исправленное стоит, где стояло
        else:
            self._typo_moved()
        self.erase = None
        self.anchor = None
        self.hold = None
        self.recent = None     # прежние состояния к новому тексту не относятся
        self.history.clear()

    def _accept(self, word: bool = False, vk: int = VK_TAB, sid: int | None = None):
        """Tab — вся подсказка; Ctrl+→ (word) — до конца следующего слова, остаток остаётся на плашке.

        sid — какую подсказку хук видел на плашке при нажатии: вставляем её, а не ту, что успела смениться.
        Нет её (окно сменилось, плашку уже спрятали) — клавишу хук проглотил зря: возвращаем её в окно.
        """
        s = self.history.get(sid) if sid is not None else self.suggestion
        if not s:
            send_key(vk, extended=vk == VK_RIGHT)
            return
        if s.replace:
            if self.shown_end.get(self.shown_id if sid is None else sid, self._end()) != self._end():
                s = self._fresh_replace(s)
            s = self._check_replace(s) if s is not None else None
            if s is None:
                self.overlay.hide()
                self.suggestion = None
                return  # стирать вслепую нельзя: Tab проглочен, в поле ничего не меняем
        word = word and not s.replace  # замену слова (раскладка, сниппет) по кускам не принимаем
        chunk = accept_chunk(s.insert) if word else s.insert
        last = chunk == s.insert.rstrip()
        text = chunk + (" " if last and s.whole_word and space_needed(self._after_caret()) else "")
        self.overlay.hide()
        if s.level == "layout":
            cyr = s.fix.to_cyr if s.fix else bool(CYR_RE.search(text))
            info = self._layout_info(s, cyr)
            row = self.usage.layout_done("accepted", info, self.exe)
            self.usage.reset("layout")
            self.stats.layout_fixed(s.replace, len(text))
            # до вставки, как в _apply_layout: нажатия во время вставки хук переведёт уже в новой раскладке
            if s.fix is None or getattr(s.fix, "switch", True):
                self._switch(cyr, row)
        held_ctrl = self.hook.release_ctrl() if word else []  # Ctrl+→: с зажатым Ctrl часть программ не вставляет символы
        try:
            self._insert(text, erase=s.replace)
        finally:
            self.hook.restore_ctrl(held_ctrl)
        if s.replace:
            self.buf = self.buf[:max(0, len(self.buf) - s.replace)]
        if s.level != "layout":
            self.usage.accept(text)
        # учим только слова, после которых уже стоит пробел; недописанное (основа, кусок по Ctrl+→)
        # выучится, когда допечатаешь его и поставишь разделитель
        tmp = self.buf
        pieces = re.split(r"(\s+)", text)
        for i, piece in enumerate(pieces):
            tmp += piece
            if piece.strip() and i + 1 < len(pieces) and pieces[i + 1]:
                self._learn(tmp)
        self._append(text)
        self.suggestion = None
        saved = text if s.level == "layout" else text[s.replace:]  # сокращение напечатано руками
        self.stats.accepted(saved, llm=s.level in ("llm", "long"), long=s.level == "long",
                            new=not self.partial, word=word)
        self.partial = word and not last
        log.debug("принято (%s%s)", s.level, ", слово" if word else "")

    def _after_caret(self) -> str | None:
        """Что стоит в поле сразу за курсором: 2 символа (так одиночный \xa0 в конце отличим). None — не знаем."""
        get = getattr(self.caret, "text_after_caret", None)
        try:
            return get(2) if get else None
        except Exception as e:
            log.debug("after caret: %s", e)
            return None

    def _fresh_replace(self, s):
        """Замена показана для более короткого текста: после неё допечатаны буквы, а плашка не успела смениться.

        Стереть s.replace символов теперь значит стереть не то: «рфтв» → «hand» по Tab после «ща» дало «рфhand» (T-130).
        Раскладку пересчитываем по тексту сейчас, остальные замены (сниппет, опечатка) не применяем.
        """
        if s.level != "layout" or self.layout is None:
            return None
        text = self._layout_text()
        return self.predictor._layout_fix(text) if text else None

    def _check_replace(self, s):
        """Перед тем как стереть s.replace символов, сверить их с концом поля.

        Буфер в терминале теряет буквы (поле отстаёт, пересверка), и замена стирала по буферу: «gj halfword (ye…»
        дало «gjпо halfrd (ну…» — буфер был без «wo», стёрлось на 2 символа меньше (T-107). Поле разошлось с
        буфером — берём поле и заново спрашиваем детектор; не нашёл исправления — None, ничего не стираем.
        """
        gone = self.buf[-s.replace:].rstrip(" ")
        field = self.caret.text_before_caret(max(SYNC_CHARS, s.replace + self._sync_lag() + 1))
        if not field or not gone or _ws_free(field).endswith(_ws_free(gone)):
            return s
        if field_agrees(self.buf, field, self._sync_lag()):
            # поле отстаёт (терминал не дорисовал последние буквы): это не расхождение, буфер вернее. Пересчёт по полю
            # «…рфтв» вместо «…рфтвща» дал «hand» со стиранием 4 букв из 6 — «рфhand» (T-130)
            return s
        if DEBUG:
            log.debug("  замена: буфер %r, поле %r", self.buf[-24:], field[-24:])
        if s.level != "layout" or self.layout is None:
            log.debug("замена отменена: поле не совпадает с буфером")
            return None
        full = self._consistent(self.caret.text_before_caret(self.cfg.context_read_chars) or field)
        if not full.rstrip(" ").endswith(field.rstrip(" ")):
            full = field
        tail = self.buf[len(self.buf.rstrip(" ")):]
        if tail and self.exe in TERMINAL_EXES and not full.endswith(" "):
            # терминал отдаёт строку без пробелов в конце: «…ghjtrn » приходит как «…ghjtrn». Без пробела детектор
            # видит недописанное слово и стирает на символ меньше: «у нас новый прое » по Tab дало «gпроект» (T-140)
            full += tail
        self._reset_buf(full)
        self.usage.reset("resync")
        text = self._layout_text()
        s2 = self.predictor._layout_fix(text) if text else None
        log.info("замена по полю: буфер разошёлся с полем, показано стереть %s, стало %s", s.replace, s2 and s2.replace)
        log.debug("замена по полю: %s", "пересчитана" if s2 else "исправления нет, отменена")
        return s2

    def _layout_info(self, s, cyr: bool) -> dict:
        """Форма показанного исправления для журнала. Прежнее правило (детектор ещё грузится) — слово в одно «слово»."""
        if s.fix is not None:
            how = "delim" if s.fix.closed else "inword"
            return layout_info(s.fix.original, s.fix.to_cyr, s.fix.words, self._layout_mode(), how)
        return layout_info("x" * s.replace, cyr, 1, self._layout_mode(), "inword")

    def _can_suggest(self) -> bool:
        return (self.shared.enabled and not self.blocked and not self.password
                and not self.dismissed and bool(self.buf.strip()))

    def _suggest(self):
        if not self._can_suggest():
            return None
        t0 = time.perf_counter()
        # длинная подсказка из паузы, пока печатаешь ровно её, важнее коротких
        s = self._long_suggestion()
        if not s:
            lt = self._layout_text()
            ng = self.predictor.suggest(self.buf, layout_text=lt)
            s = ng if ng and ng.level == "layout" else self._merge(ng, self._llm_suggestion())
        if s and s.level not in ("long", "layout", "snippet") and not self._worth_showing(s):
            s = None
        if s is None:
            s = self._held()
        if DEBUG:
            log.debug("suggest %.1f мс → %r (%s)", (time.perf_counter() - t0) * 1000, s and s.insert, s and s.level)
        return s

    HOLD_SKIP = ("long", "layout", "snippet", "fix")

    def _held(self):
        """Остаток уже показанной подсказки, пока пользователь печатает ровно по ней (T-116).

        Порог длины (min_insert_chars, fast_min_insert) отсекает новые короткие подсказки, но применялся и к
        остатку на каждой букве: угаданное слово исчезало за 2 буквы до конца. Показанное не гасим, пока совпадает.
        """
        h = getattr(self, "hold", None)
        if not h:
            return None
        text, off, s = h
        typed = typed_after(self.buf, self.buf_off, text, off)
        if typed is None or not s.insert.startswith(typed) or len(s.insert) <= len(typed):
            self.hold = None
            return None
        rest = s.insert[len(typed):]
        if not rest.strip():
            return None  # осталась одна пробельная часть: нечего принимать
        return Suggestion(insert=rest, word=s.word, confidence=s.confidence, level=s.level,
                          whole_word=s.whole_word)

    def _fast(self) -> bool:
        """Быстрый набор: медиана последних пауз меньше порога и печатаешь прямо сейчас."""
        if len(self.gaps) < 3 or time.time() - self.last_key > 1.0:
            return False
        return sorted(self.gaps)[len(self.gaps) // 2] < self.cfg.fast_typing_ms

    def _worth_showing(self, s) -> bool:
        """На быстром наборе подсказку обычно не успевают заметить: показываем только длинные и без следующего слова."""
        n = len(s.insert.strip())
        if n < self.cfg.min_insert_chars:
            return False
        if not self._fast():
            return True
        if s.level != "llm" and not parse_context(self.buf)[2]:
            return False  # следующее слово n-грамм без префикса — 73% мимо вживую
        return n >= self.cfg.fast_min_insert

    @staticmethod
    def _merge(ng, ls):
        if not ls:
            return ng
        if not ng:
            return ls
        if ls.insert.startswith(ng.insert):
            return ls  # согласны, LLM видит дальше
        if ng.insert.startswith(ls.insert):
            return ng
        return ls if ls.confidence > ng.confidence else ng

    def _llm_suggestion(self):
        """Ответ LLM, если пользователь печатает ровно то, что она предлагала."""
        r = self.llm_res
        if not r:
            return None
        typed = typed_after(self.buf, self.buf_off, r.text, r.off)
        if typed is None or not r.insert.startswith(typed):
            self.llm_res = None
            return None
        rest = r.insert[len(typed):]
        if len(rest.strip()) < 2:
            return None
        return Suggestion(insert=rest, word="", confidence=r.prob, level="llm", whole_word=True)

    # --- LLM ---
    def _manage_llm(self, refresh_power: bool = False):
        now = time.time()
        if refresh_power or now - self.power_checked > 15:
            self.on_ac = on_ac_power()
            self.power_checked = now
        cfg = self.cfg
        idle = now - self.last_key > cfg.llm_idle_unload_min * 60
        want = (cfg.llm_enabled and self.shared.enabled and self.llm.available
                and (self.on_ac or not cfg.llm_only_on_ac) and not idle)
        if want and not self.llm.running:
            self.llm.start()
        elif not want and self.llm.running:
            reason = ("батарея" if not self.on_ac else "простой" if idle else "выключена")
            self.llm.stop(reason)
            self.llm_res = None
            self.variants = []
        else:
            return
        if self.tray:
            self.tray.update_menu()

    def _ask_llm(self, seq: int):
        if seq != self.last_seq or not self.llm.ready or not self._can_suggest():
            return
        _c2, _c1, prefix, _start, ends_space = parse_context(self.buf)
        if not prefix and not ends_space:
            return
        off = self.buf_off
        cb = lambda r: self.cmds.put(lambda: self._on_llm(r, off))
        self.llm.request(seq, self.buf, prefix, self.cfg.llm_min_prob, self.cfg.llm_max_words, cb,
                         self._header())

    def _banned_in(self, r) -> bool:
        """В ответе LLM запрещённое слово (Словарь → «Запрещённые»): недописанное слово перед курсором + вставка."""
        if not self.predictor.banned:
            return False
        tail = re.search(r"\S*$", r.text).group(0)
        return any(w in self.predictor.banned for w in WORD_RE.findall((tail + r.insert).lower()))

    def _on_llm(self, r, off: int = 0):
        r.off = off
        if self._banned_in(r):
            return
        self.llm_res = r
        if DEBUG:
            log.debug("LLM %.0f мс → %r p=%.2f", self.llm.last_ms, r.insert, r.prob)
        if self._llm_suggestion():
            self._refresh(self.last_seq)

    def _header(self) -> str:
        return window_header(self.fg, self.exe) if self.cfg.llm_header and self.fg else ""

    # --- режим паузы ---
    def _ask_long(self, seq: int):
        if seq != self.last_seq or not self.llm.ready or not self._can_suggest():
            return
        cur = self._long_suggestion()
        if cur and len(cur.insert.split()) >= 3:
            return  # ещё есть что принимать — не перезапрашиваем
        _c2, _c1, prefix, _start, ends_space = parse_context(self.buf)
        if not prefix and not ends_space:
            return  # сразу после знака без пробела не гадаем
        if self.buf.endswith("\n") and not self.cfg.llm_after_enter:
            return
        if place(self.buf) == "sent" and not getattr(self.cfg, "llm_after_sentence", True):
            return
        off = self.buf_off
        cb = lambda r: self.cmds.put(lambda: self._on_long(r, off))
        self.llm.request_long(seq, self.buf, prefix, cb, self._header())

    def _on_long(self, r, off: int = 0):
        r.off = off
        if typed_after(self.buf, self.buf_off, r.text, r.off) is None:
            return  # текст уже другой
        if self.variants and (self.variants[0].off, self.variants[0].text) != (r.off, r.text):
            self.variants, self.vi = [], 0  # ответ на новый текст вытесняет старые варианты
        if self._banned_in(r):  # вариант дорос до запрещённого слова — убираем его
            cur = self.variants[self.vi] if self.vi < len(self.variants) else None
            self.variants = [v for v in self.variants if v.variant != r.variant]
            # показанный вариант остаётся на месте, даже если убрали стоящий перед ним
            self.vi = next((i for i, v in enumerate(self.variants) if v is cur), 0)
            self._refresh(self.last_seq)
            return
        for i, v in enumerate(self.variants):
            if v.variant == r.variant:
                self.variants[i] = r
                break
        else:
            self.variants.append(r)
        if r.variant > 0 and self.cfg.llm_rank:
            cur = self.variants[self.vi] if self.vi < len(self.variants) else None
            self.variants.sort(key=lambda v: -v.prob)
            self.vi = self.variants.index(cur) if self.vi and cur in self.variants else 0
        if DEBUG:
            log.debug("LLM пауза → [%s%s] %r (%.2f)", r.variant, "" if r.done else "…", r.insert, r.prob)
        self._refresh(self.last_seq)

    def _long_suggestion(self):
        """Показанный вариант из паузы, если пользователь печатает ровно его; несовпавшие варианты выбрасываются."""
        if not self.variants:
            self.shared.variants = 0
            return None
        def rest_of(v):  # что осталось допечатать из варианта; None — пишут уже не его
            t = typed_after(self.buf, self.buf_off, v.text, v.off)
            return v.insert[len(t):] if t is not None and v.insert.startswith(t) and len(v.insert) > len(t) else None

        cur = self.variants[min(self.vi, len(self.variants) - 1)]
        live = [v for v in self.variants if rest_of(v) is not None]
        if len(live) != len(self.variants):
            self.variants = live
            self.vi = live.index(cur) if cur in live else 0
        self.shared.variants = len(self.variants)
        if not self.variants:
            return None
        r = self.variants[self.vi]
        rest = rest_of(r)
        if len(rest.strip()) < 2:
            return None
        return Suggestion(insert=rest, word="", confidence=r.prob, level="long", whole_word=True)

    def _cycle(self, d: int):
        if len(self.variants) > 1:
            self.vi = (self.vi + d) % len(self.variants)

    def _install_llm(self):
        """Скачать llama-server и модель в фоне; прогресс — в строке статуса трея."""
        from . import setup_llm as S
        if self.llm_installing or self.llm.available:
            return
        self.llm_installing = "0%"
        self._notify(f"Скачиваю ИИ-модель, {S.download_size(self.cfg.llm_model) / 1e6:.0f} МБ")

        def progress(label, done, total):
            self.llm_installing = f"{label} {done * 100 // total}%"

        def work():
            try:
                S.install(self.cfg.llm_model, progress)
                self._notify("ИИ-модель установлена ✦")
            except Exception as e:  # сеть, диск, битый файл — сообщить и дать повторить
                log.exception("установка ИИ-модели")
                self._notify(f"Не удалось скачать ИИ-модель: {e}")
            finally:
                self.llm_installing = None
                self._refresh_tray()

        threading.Thread(target=work, daemon=True, name="llm-setup").start()

    def _llm_status(self) -> str:
        if self.llm_installing:
            return f"ИИ: загрузка, {self.llm_installing}"
        if not self.cfg.llm_enabled:
            return "LLM: выключена"
        if not self.llm.available:
            return "LLM: нет модели"
        if not self.llm.running and self.llm.fails:
            return "LLM: сервер падает, см. server.log"
        if self.llm.ready:
            return "LLM: работает ✦"
        if self.llm.running:
            return "LLM: загружается…"
        if self.cfg.llm_only_on_ac and not self.on_ac:
            return "LLM: ждёт зарядку"
        return "LLM: выгружена до набора"

    def _toggle_llm(self):
        self.cfg.llm_enabled = not self.cfg.llm_enabled
        self.cfg.save()
        self._manage_llm(refresh_power=True)
        self._refresh_tray()

    def _show(self, s, x, y, h, seq):
        long = s.level == "long"
        llm = long or s.level == "llm"
        hint = self.key_hint + (" ✦✦" if long else " ✦" if llm else " ⇄" if s.level == "layout"
                                else " ✎" if s.level in ("snippet", "fix") else "")  # ✎ — набранное заменится
        if long and len(self.variants) > 1:
            hint += f" {self.vi + 1}/{len(self.variants)}"
        # слово целиком: набранная часть бледно перед дописываемой (замены и сниппеты стирают набранное — показываем как есть)
        prefix = ""
        if getattr(self.cfg, "overlay_prefix", True) and not s.replace and s.level not in ("layout", "fix", "snippet"):
            prefix = parse_context(self.buf)[2][-24:]
        self.overlay.show(s.insert, x, y, h, hint, long=long, prefix=prefix)
        if s != self.suggestion:
            self.shown_id += 1
            self.history[self.shown_id] = s
            self.history.pop(self.shown_id - 8, None)
            self.shown_end[self.shown_id] = self._end()
            self.shown_end.pop(self.shown_id - 8, None)
        self.shared.shown_id = self.shown_id
        self.suggestion = s
        self.hold = None if s.replace or s.level in self.HOLD_SKIP else (self.buf, self.buf_off, s)
        self.shared.variants = len(self.variants) if long else 0  # Alt+↓ — только когда видна ✦✦
        self.shared.shown_seq = seq
        self.shared.visible = True
        self.stats.shown(s.insert, llm=llm, long=long)
        if s.level == "layout":
            self.usage.layout_shown(self._layout_info(s, bool(CYR_RE.search(s.insert))), self.exe)
        else:
            self.usage.shown(self.buf, s.insert, s.level, self.exe, len(self.variants) if long else 0, conf=s.confidence)

    def _hide(self):
        self.overlay.hide()
        self.suggestion = None
        self.shared.visible = False

    def _show_now(self):
        """Сразу после нажатия: позицию прикидываем по последней точной + ширина символов."""
        s = self._suggest()
        if not s:
            self._hide()
            return
        if self.anchor:
            x, y, h, n0 = self.anchor
            n = self._end() - n0
            if 0 <= n <= 40:
                self._show(s, int(x + n * self.cw_ratio * h), y, h, self.last_seq)
                return
        self._hide()  # позиции нет — ждём точную

    def _refresh(self, seq: int):
        if seq != self.last_seq:
            return  # пришли новые нажатия — посчитаем по ним
        if (self.sync_due or self.pending_reload) and getattr(self, "events", None) is not None \
                and not self.events.empty():
            pass  # в очереди ещё нажатия: поле их уже показывает, буфер нет — сверим на следующем круге
        elif self.sync_due or self.pending_reload:
            self._sync_field()
        s = self._suggest()
        if not s:
            self._hide()
            return
        pos = self.caret.locate(self.fg)
        if not pos:
            log.debug("каретка не найдена (%s)", self.exe)
            self.stats.no_caret(self.exe or "?")
            self._hide()
            return
        x, y, h, src = pos
        if self.anchor:
            ax, ay, ah, an = self.anchor
            dn = self._end() - an
            if abs(y - ay) < 3 and ah == h and 0 < dn <= 40:
                r = (x - ax) / dn / h
                if 0.2 < r < 1.2:
                    self.cw_ratio = 0.7 * self.cw_ratio + 0.3 * r
        self.anchor = (x, y, h, self._end())
        if DEBUG:
            log.debug("каретка %s: %s,%s h=%s", src, x, y, h)
        self._show(s, x, y, h, seq)

    def _sync_field(self):
        """Сверить буфер с текстом поля перед курсором (UIA), когда приложение уже обработало нажатие.

        Хук переводит клавиши в буквы по раскладке в момент нажатия; сразу после Alt+Shift она бывает ещё
        старой — в буфер попадало «ащк» вместо «for», и LLM продолжала «ш шт кфтпу». Поле — источник правды.
        """
        reload, self.pending_reload = self.pending_reload, False
        self.sync_due = False
        if not reload and time.perf_counter() < getattr(self, "settle_until", 0.0):
            return  # терминал ещё перерисовывает замену: старый текст поля испортил бы буфер
        if not self.sync_ok or self.password or self.blocked or not self.shared.enabled:
            return
        field = self.caret.text_before_caret(self.cfg.context_read_chars if reload else SYNC_CHARS)
        if not field:
            return
        if reload:
            field = self._consistent(field)
            # контекст после клика/смены окна; набранное после сброса, которого в поле ещё нет, — дописываем
            typed = self.buf
            lag = next((k for k in range(min(self._sync_lag(), len(typed)) + 1)
                        if field.rstrip(" ").endswith(typed[:len(typed) - k].rstrip(" "))), 0)
            seen = typed[:len(typed) - lag].strip()      # что из набранного поле уже показало
            left = field.rstrip(" ")
            left = left[:len(left) - len(seen)]
            if typed.strip() and len(seen) < 3 and self.exe in TERMINAL_EXES and left[-1:].isalpha():
                # пробел в конце строки терминал не отдаёт: «кот» это «кот », где новой буквы ещё нет, или «ко» + «т»
                self.pending_reload = True
                return
            rest = typed[len(typed) - lag:] if lag else ""
            if not lag and typed.strip() and not field.endswith(" ") and field.endswith(typed.rstrip(" ")):
                rest = typed[len(typed.rstrip(" ")):]  # перечитали на самом пробеле, а в поле его не видно
            self._reset_buf(join_field(field, rest))
            self.usage.reset("reload")
            log.debug("контекст из поля: %s симв.", len(field))
            return
        lag = self._sync_lag()
        if field_agrees(self.buf, field, lag, ahead=lag):
            self.sync_miss = 0
            if self.exe in TERMINAL_EXES and (new := respace(self.buf, field, lag)) != self.buf:
                self._reset_buf(new)  # буквы те же, потерян только пробел между словами
            return
        if self._field_stale(field):
            return  # поле ещё показывает стёртую букву или текст до замены: сверим на следующем нажатии
        self.sync_miss += 1
        if self.sync_miss >= SYNC_GIVE_UP:
            self.sync_ok = False
            log.info("поле в %s не совпадает с набором — сверку в этом окне выключаю", self.exe)
            return
        full = self.caret.text_before_caret(self.cfg.context_read_chars) or field
        if not full.rstrip(" ").endswith(field.rstrip(" ")):
            full = field  # длинное чтение в терминале теряет строку ввода (T-106): верим короткому
        log.debug("буфер разошёлся с полем — перечитал %s симв.", len(full))
        if DEBUG:
            log.debug("  буфер %r, поле %r, полное %r", self.buf[-16:], field[-16:], full[-16:])
        self._reset_buf(field_merge(self.buf, full, self._sync_lag(), self.keyed))
        self.usage.reset("resync")

    def _remember(self):
        """Конец буфера перед изменением: поле, отставшее от набора, показывает одно из этих состояний."""
        if getattr(self, "recent", None) is None:
            self.recent = deque(maxlen=RECENT_MAX)
        tail = self.buf[-SYNC_CHARS:]
        if tail and (not self.recent or self.recent[-1][1] != tail):
            self.recent.append((time.perf_counter(), tail))

    def _field_stale(self, field: str) -> bool:
        """Поле равно недавнему состоянию буфера. Отставание в буквах (_sync_lag) покрывает только дописанное в конец,
        а после Backspace или замены старый текст поля началом нового не является."""
        if len(_ws_free(field)) < 3:
            return False  # одна-две буквы совпадут с концом старого текста и случайно
        now = time.perf_counter()
        return any(now - t <= FIELD_STALE_S and len(_ws_free(tail)) >= 3 and field_agrees(tail, field, 0)
                   for t, tail in getattr(self, "recent", None) or ())

    def _field_ok(self, field: str) -> bool:
        """Поле подтверждает буфер: совпадает с ним или только отстаёт."""
        return field_agrees(self.buf, field, self._sync_lag()) or self._field_stale(field)

    def _sync_lag(self) -> int:
        """На сколько символов поле может отставать от набора в этом окне."""
        return TERMINAL_LAG if self.exe in TERMINAL_EXES else SYNC_LAG

    def _consistent(self, long: str) -> str:
        """Длинное чтение поля сверить с коротким: Windows Terminal на 1500 символов отдаёт экран без последней
        строки — без строки ввода, а на 64 — правильно (T-106). Не сходятся — берём короткое."""
        short = self.caret.text_before_caret(SYNC_CHARS)
        if short and not long.rstrip(" ").endswith(short.rstrip(" ")):
            return short
        return long

    def _insert(self, text: str, erase: int = 0):
        """Вставка по символу; нажатия за это время хук откладывает и повторяет после, а не вперемешку с текстом.

        erase — сначала стереть столько символов (Backspace с меткой MAGIC: хук их не считает набором).
        """
        self.shared.inserting = self.shared.typing = True
        self.keyed = ""  # дальше в поле наша вставка, а не набранное клавишами
        bs_gap, settle, ch_gap = INSERT_PACE.get(self.exe or "", (0.0, 0.0, 0.002))
        try:
            if erase and (bs_gap or settle):
                winmm.timeBeginPeriod(1)  # sleep с точностью 1 мс, а не тик таймера ~15.6 мс
                try:
                    for _ in range(erase):
                        send_key(VK_BACK, extra=MAGIC)
                        time.sleep(bs_gap)
                    time.sleep(settle)
                finally:
                    winmm.timeEndPeriod(1)
            else:
                for _ in range(erase):
                    send_key(VK_BACK, extra=MAGIC)
            if (self.exe or "") in INSERT_PACE:
                send_text(text, gap_s=ch_gap)
            else:
                send_text(text)
        finally:
            if erase and self.exe in TERMINAL_EXES:
                self.settle_until = time.perf_counter() + TERMINAL_SETTLE_S
            self.shared.typing = False
            self.hook.release_held()

    # --- управление ---
    def _set_enabled(self, on: bool):
        self.shared.enabled = on
        self.cfg.enabled = on
        self.cfg.save()
        self._reset_buf()
        self._hide()
        log.info("подсказки %s", "включены" if on else "выключены")
        self._refresh_tray()

    # --- обучение: считает дочерний процесс, здесь только запуск и подмена модели ---
    def _retrain(self) -> bool:
        if not self.trainer.start("manual"):
            log.info("переобучение уже идёт")
            return False
        return True

    def _on_train(self, ev: dict):
        """Событие Trainer (через cmds, главный поток)."""
        t = ev["type"]
        if t != "stage":
            log.info("обучение: %s", ev)
        if t == "stage":
            if ev["stage"] == "start":
                self._notify("Переобучение началось")
        elif t == "done":
            if ev["accepted"]:
                self._reload_base()
                self._notify(self._done_text(ev))
            else:
                self._notify(f"новая модель хуже: {ev['metric']:.1f} против {ev['prev_metric']:.1f}% — оставил прежнюю")
        elif t == "error":
            self._notify("Переобучение не удалось: " + ev["error"][:120])
        elif t == "cancelled":
            self._notify("Переобучение отменено")
        if t != "stage":
            self._refresh_tray()

    @staticmethod
    def _done_text(ev: dict) -> str:
        text = f"готово за {ev['secs']:.0f} с: {ev['words']:,} слов".replace(",", " ")
        if ev["metric"] is None:
            return text
        if ev["prev_metric"] is None:
            return f"{text}, экономия {ev['metric']:.1f}%"
        return f"{text}, экономия {ev['prev_metric']:.1f} → {ev['metric']:.1f}%"

    def _reload_base(self):
        """Прочитать свою модель в потоке и подменить. pickle переводится в компактный файл отдельным процессом
        (T-104): словари ~200 МБ не проходят через кучу программы и не дробят её при каждом переобучении."""
        self._base_seq += 1
        seq = self._base_seq

        def work():
            try:
                base = load_frozen(C.BASE_MODEL)  # перевод pickle в отдельном процессе
                warm = Predictor(base, UserModel())  # прогрев самого дорогого запроса — тоже не на главном потоке
            except Exception:
                log.exception("не загрузил базовую модель")
                return
            self.cmds.put(lambda: self._set_base(base, warm._uni_cache, seq))

        threading.Thread(target=work, daemon=True, name="base-load").start()

    def _set_base(self, base: BaseModel, uni_cache: dict, seq: int):
        if seq != self._base_seq:
            return  # успела начаться более новая загрузка
        self.predictor.base = base
        self.predictor._uni_cache = uni_cache
        if self.layout is not None:
            self.layout._cache.clear()  # оценки слов зависят от счётов базовой модели
        log.info("базовая модель подменена: %s слов", f"{len(base.uni):,}")

    def _train_apply(self) -> bool:
        """Применить отложенную модель (её отклонили ворота)."""
        if not self.trainer.apply_pending():
            return False
        self._reload_base()
        self._notify("Отложенная модель применена")
        self._refresh_tray()
        return True

    def _train_rollback(self) -> bool:
        if not self.trainer.rollback():
            return False
        self._reload_base()
        self._notify("Вернул предыдущую модель")
        self._refresh_tray()
        return True

    def _auto_train(self, now: float):
        """Раз в сутки на зарядке и в простое, если корпус изменился (проверка — не чаще раза в 5 мин)."""
        self._train_check = now
        if (not self.cfg.train_auto or self.trainer.state["running"] or not self.on_ac
                or now - self.last_key < 600 or now - self.trainer.last_run_ts() < 86400):
            return

        def work():  # обход заметок и экспорта — не на главном потоке
            try:
                if self.trainer.corpus_changed():
                    self.cmds.put(lambda: self.trainer.start("auto"))
            except Exception:
                log.exception("проверка корпуса")

        threading.Thread(target=work, daemon=True, name="corpus-check").start()

    # --- трей ---
    STAGE_NAMES = {"start": "запуск", "notes": "Тексты", "telegram": "Telegram",
                   "claude": "Claude", "count": "Подсчёт слов", "prune": "Отсев", "write": "Запись",
                   "check": "Проверка"}

    def _tray_state(self) -> tuple:
        if not self.shared.enabled:
            base = "off"
        elif self.typed_exe and self.typed_exe in self.cfg.blacklist:
            base = "blocked"
        else:
            base = "on"
        if self.trainer.state["running"]:
            dot = "train"
        elif self.llm.running and not self.llm.ready:
            dot = "llm"
        else:
            dot = None
        return base, dot

    def _menu_state(self) -> tuple:
        """Всё, из чего собраны подписи меню: pystray на Windows перестраивает меню только по update_menu()."""
        return (self._state_line(), self._llm_status(),
                self.trainer.state["running"] and self._train_status(),
                self.typed_exe, self.llm.available, self.llm_installing, self.cfg.llm_enabled, self._pub_state(),
                self.updater and (bool(self.updater.state.get("available")), self.updater.busy))

    def _refresh_tray(self):
        """Иконку, подсказку и меню трогаем только при смене состояния."""
        if not self.tray or not self._icons:
            return
        key, menu = self._tray_state(), self._menu_state()
        if key == self._icon_state and menu == self._menu_key:
            return
        self._menu_key = menu
        try:
            if key != self._icon_state:
                self._icon_state = key
                self.tray.icon = self._icons[key]
                self.tray.title = self._tray_title(*key)
            self.tray.update_menu()
        except Exception:
            log.exception("не обновил трей")

    def _tray_title(self, base: str, dot: str | None) -> str:
        title = "Halfword: подсказки при наборе"
        if self.pause_until:
            title += f" (пауза до {time.strftime('%H:%M', time.localtime(self.pause_until))})"
        elif base == "off":
            title += " (выключено)"
        elif base == "blocked":
            title += f" (выключено в {self.typed_exe})"
        if dot == "train":
            title += ", идёт переобучение"
        elif dot == "llm":
            title += ", загружается ИИ"
        return title

    def _tell_recovered(self):
        """Файл настроек или выученных слов был испорчен: сказать, что взяли взамен."""
        for i, text in enumerate((getattr(self.cfg, "recovered", ""), self.predictor.user.recovered)):
            if text:
                log.warning("%s", text)
                # иконка появляется в трее не сразу, до неё уведомление Windows теряет
                self.root.after(3000 + 6000 * i, lambda t=text: self._notify(t))

    def _notify(self, text: str):
        if not self.tray:
            return
        try:
            self.tray.notify(text, "Halfword")
        except Exception:
            log.exception("не показал уведомление")

    def _tick(self):
        """Из _poll раз в секунду: конец паузы, падение LLM-сервера, иконка, автообучение."""
        now = time.time()
        if now - self._tick_at < 1.0:
            return
        self._tick_at = now
        if self.pause_until:
            if self.shared.enabled:     # включили вручную посреди паузы
                self.pause_until = 0.0
                self._icon_state = None
            elif now >= self.pause_until:
                self._end_pause()
        if self.llm.fails == 0:
            self._llm_warned = False
        elif not self.llm.running and not self._llm_warned:
            self._llm_warned = True
            self._notify("LLM-сервер не запускается, см. server.log")
        self._refresh_tray()
        if self.pair is not None and not self.pair.ok and now - self._pair_check > 30:
            self._pair_check = now  # поставили русскую или английскую раскладку — подхватываем без перезапуска
            if layout_pair().ok:
                self._init_layout()
        if now - self._train_check > 300:
            self._auto_train(now)
        if self.updater is not None and now - self._update_at > 60:
            self._update_at = now
            self._update_tick()

    # --- обновление (T-088) ---
    def _bg(self, work, done=None, fail=None):
        """work() в потоке; результат — done(r) на главном потоке, UpdateError — fail(e)."""
        def run():
            try:
                r = work()
            except U.UpdateError as e:
                if fail:
                    self.cmds.put(lambda: fail(e))
                return
            except Exception:
                log.exception("обновление: сбой в потоке")
                return
            if done:
                self.cmds.put(lambda: done(r))
        threading.Thread(target=run, daemon=True, name="update").start()

    def _update_started(self):
        """После перезапуска: это та версия, что ставили? — сказать «обновлён»."""
        try:
            head = self.updater.git.run("rev-parse", "HEAD", check=False) if self.updater.state.get("pending") else None
            done = self.updater.started(head)
        except U.UpdateError:
            return
        if done:
            self._notify("Halfword обновлён" + (f": {done['subject']}" if done.get("subject") else ""))

    def _update_tick(self):
        """Раз в минуту: пора проверять (12:00 или пропущено)? есть новая версия и можно ставить само? нет общей модели?"""
        up = self.updater
        if up.busy:
            return
        # модели раньше проверки версии: без общей модели у нового человека подсказок почти нет
        if up.need_pub():
            if not up.state.get("pub_enabled_once") and not self._pub_told:
                self._pub_told = True
                self._notify("Скачиваю общую модель, 25 МБ. Пока её нет, подсказок мало")
            self._bg(up.fetch_pub, self._on_pub_ready, self._on_pub_fail)
            return
        if up.need_lm():
            self._bg(up.fetch_lm, self._on_lm_ready, lambda e: log.warning("языковая модель: %s", e))
            return
        if up.due():
            self._bg(up.check, self._on_update_check)
            return
        a = up.state.get("available")
        if a and self.cfg.auto_update and up.state.get("failed") != a.get("full"):
            idle = time.monotonic() - self._activity >= U.IDLE_BEFORE_RESTART_S
            if idle and not self.trainer.state["running"] and not self.llm_installing:
                self._update_apply(manual=False)

    def _on_pub_fail(self, e):
        log.warning("общая модель: %s", e)
        if not self.updater.state.get("pub_enabled_once") and not self._pub_fail_told:
            self._pub_fail_told = True  # один раз за запуск; дальше повторяем молча
            self._notify("Общая модель не скачалась, повторю через 10 минут. Пока подсказок мало. " + str(e)[:120])

    def _update_check_now(self) -> bool:
        if self.updater.busy:
            return False
        self._bg(self.updater.check, lambda st: self._on_update_check(st, manual=True))
        return True

    def _on_update_check(self, st: dict, manual: bool = False):
        a = st.get("available")
        if a and not self.cfg.auto_update and self._update_told != a["full"]:
            self._update_told = a["full"]
            self._notify("Есть новая версия Halfword: панель → «Обновить»")
        elif manual and st.get("error"):
            self._notify("Обновление: " + st["error"][:150])
        self._refresh_tray()

    def _update_apply(self, manual: bool = True) -> bool:
        """Поставить новую версию и перезапуститься (кнопка, трей или автообновление в простое)."""
        if self.updater.busy or self._morph_busy:
            return False  # модуль для опечаток ставится в то же окружение: два pip сразу мешают друг другу
        log.info("ставлю обновление")
        self._bg(self.updater.apply, lambda st: self._update_restart(st, manual),
                 lambda e: self._notify("Обновление не удалось: " + str(e)[:150]))
        return True

    def _update_restart(self, st: dict, manual: bool = False):
        if not st.get("pending"):
            self._refresh_tray()
            return  # ставить было нечего
        log.info("перезапуск после обновления")
        try:
            U.spawn_relaunch(os.getpid(), verify=True, open_panel=manual)
        except OSError:
            log.exception("не запустил перезапуск")
            self._notify("Halfword обновлён: перезапустите его (трей → «Выход», затем ярлык)")
            return
        self.root.quit()

    def _on_lm_ready(self, home):
        """Языковая модель скачана (T-122): подключить без перезапуска."""
        log.info("языковая модель скачана: %s", home)
        lm._loaded.clear()
        self._apply_predictor_cfg()
        self._update_at = 0.0  # следующий шаг (проверка версии) — без минутной паузы

    def _on_pub_ready(self, path):
        """Общая модель скачана: один раз включить (дальше выключатель в трее и панели — за пользователем)."""
        log.info("общая модель скачана: %s", path)
        if not self.updater.state.get("pub_enabled_once"):
            self.updater.state["pub_enabled_once"] = True
            self.updater.save()
            if not self.cfg.pub_fallback:
                self._toggle_pub()
            self._notify("Общая модель установлена: подсказок станет больше")
        self._update_at = 0.0  # следом языковая модель, без минутной паузы
        self._sync_pub()  # уже включена (была полная) — перейти на скачанную ужатую
        self._refresh_tray()

    def _toggle_pause(self):
        """Пауза на 1 час: подсказки выключены, config.enabled не трогаем; повторный клик снимает."""
        if self.pause_until:
            self._end_pause()
            return
        self.pause_until = time.time() + 3600
        self.shared.enabled = False
        self._reset_buf()
        self._hide()
        self._icon_state = None
        log.info("пауза до %s", time.strftime("%H:%M", time.localtime(self.pause_until)))
        self._refresh_tray()

    def _end_pause(self):
        self.pause_until = 0.0
        self.shared.enabled = self.cfg.enabled
        self._icon_state = None
        log.info("пауза закончена")
        self._refresh_tray()

    def _toggle_exe(self):
        """«Выключить/Включить в <exe>» для программы, где печатали последний раз."""
        exe = self.typed_exe
        if not exe:
            return
        bl = self.cfg.blacklist
        if exe in bl:
            bl[:] = [x for x in bl if x != exe]
        else:
            bl.append(exe)
        self.cfg.save()
        self.blocked = self.exe in bl
        if self.blocked:
            self._reset_buf()
            self._hide()
        log.info("%s: %s", exe, "в чёрном списке" if exe in bl else "убрана из чёрного списка")
        self._icon_state = None
        self._refresh_tray()

    def _train_status(self) -> str:
        st = self.trainer.state
        name = self.STAGE_NAMES.get(st["stage"], st["label"])
        return f"Переобучение: {name}, {st['pct']}%…"

    def _state_line(self) -> str:
        """Первая строка меню: что сейчас с подсказками."""
        if self.pause_until:
            return "Пауза до " + time.strftime("%H:%M", time.localtime(self.pause_until))
        if not self.shared.enabled:
            return "Подсказки выключены"
        if self.typed_exe and self.typed_exe in self.cfg.blacklist:
            return f"Выключено в {self.typed_exe}"
        return "Подсказки работают"

    def _start_tray(self):
        try:
            import pystray
            from . import icon
        except ImportError:
            log.warning("pystray/Pillow не установлены — без иконки в трее")
            return
        self._icons = icon.all_states()
        M, SEP = pystray.MenuItem, pystray.Menu.SEPARATOR
        put = lambda f: (lambda: self.cmds.put(f))
        running = lambda _: self.trainer.state["running"]
        menu = pystray.Menu(
            # клик по иконке — панель; пункт по умолчанию показан жирным
            M("Открыть панель", lambda: self._open_panel(), default=True, enabled=lambda _: self.panel is not None),
            # строки состояния — серые, без действия
            M(lambda _: self._state_line(), None, enabled=False),
            M(lambda _: self._llm_status(), None, enabled=False),
            M(lambda _: self._train_status(), None, enabled=False, visible=running),
            SEP,
            M("Подсказки", put(lambda: self._set_enabled(not self.shared.enabled)),
              checked=lambda _: self.shared.enabled and not self.pause_until),
            M(lambda _: "Снять паузу" if self.pause_until else "Пауза на 1 час", put(self._toggle_pause)),
            M(lambda _: ("Включить в " if self.typed_exe in self.cfg.blacklist else "Выключить в ") + self.typed_exe,
              put(self._toggle_exe), visible=lambda _: bool(self.typed_exe)),
            SEP,
            M("ИИ-подсказки ✦", put(self._toggle_llm), checked=lambda _: self.cfg.llm_enabled,
              visible=lambda _: self.llm.available),
            M(lambda _: "Общая модель (загружается…)" if self._pub_state() == "loading" else "Общая модель",
              put(self._toggle_pub), checked=lambda _: self._pub_state() != "off",
              visible=lambda _: self._pub_state() != "off" or C.pub_model_path(self.cfg).exists()),
            M("Установить ИИ-модель…", put(self._install_llm),
              visible=lambda _: not self.llm.available and not self.llm_installing),
            M("Переобучить сейчас", put(self._retrain), visible=lambda _: not self.trainer.state["running"]),
            M("Обновить Halfword", put(lambda: self._update_apply(manual=False)),
              visible=lambda _: bool(self.updater.state.get("available")) and not self.updater.busy),
            M("Отменить переобучение", lambda: self.trainer.cancel(), visible=running),
            SEP,
            M("Папка данных", lambda: os.startfile(C.DATA_DIR)),
            M("Выход", self._request_exit),
        )
        self._icon_state = self._tray_state()
        self.tray = pystray.Icon("halfword", self._icons[self._icon_state], "Halfword: подсказки при наборе", menu)
        self.tray.run_detached()
        if self.cfg.llm_enabled and not self.llm.available:
            self._notify("ИИ-подсказки ✦ не установлены: трей → «Установить ИИ-модель…»")

    def _open_panel(self, tab: str = ""):
        """Панель в браузере; tab — вкладка (overview, usage, train, settings…)."""
        if self.panel:
            webbrowser.open(self.panel.url + ("#" + tab if tab else ""))

    def _request_exit(self):
        """«Выход» из трея (поток трея): просим главный цикл, а если он висит, завершаем процесс сами."""
        self.cmds.put(self.root.quit)
        threading.Thread(target=self._exit_guard, daemon=True, name="exit-guard").start()

    def _exit_guard(self):
        if self._stopping.wait(EXIT_WAIT_S) and self._stopped.wait(SHUTDOWN_WAIT_S):
            return
        # модель и статистику отсюда не сохраняем: главный поток мог зависнуть посреди записи; теряется набранное
        # после последнего автосохранения (SAVE_EVERY_S). llama-server закроется сам (Job Object)
        try:
            t = threading.Thread(target=self._exit_clean, daemon=True, name="exit-clean")
            t.start()
            t.join(EXIT_CLEAN_S)
        finally:
            os._exit(1)

    def _exit_clean(self):
        try:
            log.error("главный поток не отвечает, завершаю процесс принудительно\n%s", main_stack())
            if self.tray:
                self.tray.visible = False  # иначе мёртвая иконка висит, пока на неё не наведут мышь
            self.trainer.cancel()
        except Exception:
            log.exception("принудительный выход")

    def _shutdown(self):
        self._stopping.set()
        if self.panel:
            self.panel.stop()
        self.trainer.cancel()  # дочерний процесс обучения не должен пережить приложение
        self.hook.stop()
        self.llm.stop("выход")
        self.usage.reset("exit")
        self._save()
        if self.tray:
            self.tray.stop()
        log.info("остановлено")
        self._stopped.set()


def main():
    try:
        setup_logging()
    except OSError as e:  # папка только для чтения (Program Files), диск полон
        if startup.windowed():
            startup.message(f"Halfword не может писать в папку данных:\n{C.DATA_DIR}\n\n{e}\n\n"
                            "Перенесите папку программы туда, где у вас есть права, например в папку пользователя, "
                            "и запустите install.bat оттуда.")
        raise
    if not single_instance():
        log.info("уже запущено")
        if startup.windowed():  # щёлкнули ярлык второй раз
            startup.message("Halfword уже работает. Его иконка в трее, у часов; если не видно, нажмите стрелку "
                            "рядом с часами.", error=False)
        return
    set_dpi_aware()
    try:
        startup.fix_tcl()
        App().run()
    except Exception as e:
        log.exception("упало")  # под pythonw иначе ошибку не увидеть
        ctypes.WinDLL("kernel32").CloseHandle(ctypes.c_void_p(single_instance.handle))  # окно не мешает запустить снова
        if startup.windowed():
            startup.message(startup.crash_text(e, C.DATA_DIR / "halfword.log"))
        raise
