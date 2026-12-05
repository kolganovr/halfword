"""Набор «смешанный текст» для стенда раскладки: русские фразы с английскими словами и наоборот.

Фразы собираются из выдуманных шаблонов и публичных фраз `tests/fixtures/layout/clean_*.txt`; личных текстов нет.
Детерминирован по зерну. Главное в наборе — короткие слова на стыке языков («с language на language»,
«это bug или feature», «i need помощь чтобы»): их детектор раскладки пропускает чаще всего.
"""
from __future__ import annotations

import random
import re
from pathlib import Path

FIXTURES = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "layout"

EN_WORDS = (
    "language", "bug", "feature", "deploy", "commit", "branch", "merge", "release", "layout", "prompt", "token",
    "server", "backend", "frontend", "update", "review", "design", "meeting", "deadline", "issue", "script", "cache",
    "build", "test", "code", "model", "agent", "workflow", "pipeline", "dashboard", "python", "docker", "linux",
    "chat", "stream", "feedback", "sprint", "task", "team", "project", "file", "link", "page", "button", "account",
    "email", "price", "sale", "game", "level", "story", "music", "video", "movie", "coffee", "weekend", "party",
    "laptop", "keyboard", "mouse", "screen", "phone", "app", "backup", "database", "query", "request", "response",
    "error", "warning", "log", "patch", "fix", "hotfix", "refactor", "framework", "library", "package", "plugin",
    "browser", "tab", "window", "cloud", "storage", "upload", "download", "login", "password", "user", "admin",
)
RU_WORDS = (
    "привет", "спасибо", "ладно", "давай", "конечно", "вообще", "кстати", "сегодня", "завтра", "работа", "дача",
    "борщ", "пельмени", "мама", "друзья", "отпуск", "квартира", "машина", "погода", "магазин", "ужин", "обед",
    "дорога", "поезд", "билет", "праздник", "подарок", "кошка", "собака", "море", "горы", "лес", "река", "город",
    "деревня", "бабушка", "чай", "хлеб", "сыр", "суп", "каша", "блины", "пирог", "ремонт", "соседи", "школа",
)
# шаблоны с короткими словами на стыке языков: {en} — английское слово, {ru} — русское
TEMPLATES = (
    "с {en} на {en}", "переходить с {en} на {en}", "это {en} или {en}", "это {en} а не {en}",
    "у нас {en} и {en}", "в {en} и в {en}", "из {en} в {en}", "по {en} и {en}", "на {en} не надо",
    "я в {en} уже", "а {en} где", "и {en} и {en}", "но {en} не работает", "за {en} ок", "от {en} до {en}",
    "не {en} а {en}", "я про {en} и {en}", "мы с {en} да", "он на {en} или нет", "то {en} то {en}",
    "без {en} никак", "к {en} и к {en}", "до {en} ещё рано", "вот {en} и всё", "ну {en} же",
    "i need {ru} чтобы", "i need {ru} and {ru}", "it is {ru} or {ru}", "we go to {ru} on {ru}",
    "my {ru} is ok", "so {ru} at {ru}", "do it {ru} if {ru}", "a {ru} on a {ru}", "to {ru} or not",
    "is it {ru} or {ru}", "in {ru} we go", "at {ru} or in {ru}", "by {ru} or {ru}", "for {ru} and {ru}",
)
_RU_WORD = re.compile(r"^[а-яё]{3,}$")
_EN_WORD = re.compile(r"^[a-z]{3,}$")


def _fill(tpl: str, rng: random.Random) -> str:
    return re.sub(r"\{(en|ru)\}", lambda m: rng.choice(EN_WORDS if m.group(1) == "en" else RU_WORDS), tpl)


def _swap(sentence: str, pool: tuple, word_re: re.Pattern, rng: random.Random) -> str | None:
    """Заменить 1–3 слова фразы (не короче 3 букв) словами другого языка."""
    words = sentence.split()
    idx = [i for i, w in enumerate(words) if word_re.match(w)]
    if not idx or len(words) < 3:
        return None
    for i in rng.sample(idx, min(len(idx), rng.randint(1, 3))):
        words[i] = rng.choice(pool)
    return " ".join(words)


def mixed_messages(seed: int = 1, n_templates: int = 400) -> list[str]:
    """Сообщения набора: шаблоны со стыками + публичные фразы с подменёнными словами. Без повторов, по порядку."""
    rng = random.Random(f"mixed:{seed}")
    out = [_fill(t, rng) for t in TEMPLATES for _ in range(max(1, n_templates // len(TEMPLATES)))]
    for fn, pool, word_re in (("clean_ru.txt", EN_WORDS, _RU_WORD), ("clean_en.txt", RU_WORDS, _EN_WORD)):
        for line in (FIXTURES / fn).read_text(encoding="utf-8").splitlines():
            s = line.strip()
            m = _swap(s, pool, word_re, rng) if s else None
            if m:
                out.append(m)
    seen, uniq = set(), []
    for m in out:
        if m not in seen:
            seen.add(m)
            uniq.append(m)
    return uniq
