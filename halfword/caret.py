"""Где каретка и не поле ли это пароля.

1) GetGUIThreadInfo — классические Win32-поля (Блокнот, Word, многие Qt-приложения).
2) UI Automation (TextPattern2.GetCaretRange) — Chrome/Electron/WinUI.
Вызывать из потока, где инициализирован COM (главный поток tk).
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import logging

log = logging.getLogger(__name__)


class SelectionTooLong(Exception):
    """Выделение длиннее max_chars или из нескольких кусков: прочитать его целиком нельзя."""
user32 = ctypes.WinDLL("user32", use_last_error=True)


class GUITHREADINFO(ctypes.Structure):
    _fields_ = [("cbSize", wt.DWORD), ("flags", wt.DWORD), ("hwndActive", wt.HWND),
                ("hwndFocus", wt.HWND), ("hwndCapture", wt.HWND), ("hwndMenuOwner", wt.HWND),
                ("hwndMoveSize", wt.HWND), ("hwndCaret", wt.HWND), ("rcCaret", wt.RECT)]


user32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
user32.GetGUIThreadInfo.argtypes = [wt.DWORD, ctypes.POINTER(GUITHREADINFO)]
user32.ClientToScreen.argtypes = [wt.HWND, ctypes.POINTER(wt.POINT)]
user32.GetClassNameW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
user32.GetWindowLongW.argtypes = [wt.HWND, ctypes.c_int]

ES_PASSWORD = 0x20


def _gti(hwnd) -> GUITHREADINFO | None:
    tid = user32.GetWindowThreadProcessId(hwnd, None)
    info = GUITHREADINFO(cbSize=ctypes.sizeof(GUITHREADINFO))
    return info if user32.GetGUIThreadInfo(tid, ctypes.byref(info)) else None


def pick_caret(here, prev):
    """Позиция пустого диапазона каретки (here) или правый край символа перед ней (prev).

    Адресная строка Chrome (OmniboxViewViews) отдаёт для пустого диапазона прямоугольник
    у левого края поля, хотя текст перед курсором читается верно: плашка вставала поверх текста.
    В строке слева направо каретка не бывает левее конца предыдущего символа той же строки;
    так вышло — верим символу. Другая строка (перенос) — верим диапазону.
    """
    if here is None or prev is None:
        return here or prev
    hx, hy, hh, _ = here
    px, py, _ph, _ = prev
    if abs(py - hy) < max(hh, 1) / 2 and hx < px - 2:
        return prev
    return here


class CaretLocator:
    def __init__(self):
        self._uia = None
        self._mod = None
        try:
            import comtypes
            import comtypes.client
            comtypes.CoInitialize()
            comtypes.client.GetModule("UIAutomationCore.dll")
            from comtypes.gen import UIAutomationClient as m
            self._mod = m
            self._uia = comtypes.CoCreateInstance(m.CUIAutomation._reg_clsid_, interface=m.IUIAutomation,
                                                  clsctx=comtypes.CLSCTX_INPROC_SERVER)
            try:  # не виснуть на зависших приложениях
                u2 = self._uia.QueryInterface(m.IUIAutomation2)
                u2.ConnectionTimeout = 400
                u2.TransactionTimeout = 400
            except Exception:
                pass
        except Exception:
            log.warning("UI Automation недоступна, только GetGUIThreadInfo", exc_info=True)

    # --- позиция ---
    def locate(self, hwnd) -> tuple[int, int, int, str] | None:
        """→ (x, y, высота строки, источник) в экранных пикселях."""
        info = _gti(hwnd)
        if info and info.hwndCaret:
            r = info.rcCaret
            h = r.bottom - r.top
            if h > 0:
                pt = wt.POINT(r.right, r.top)
                user32.ClientToScreen(info.hwndCaret, ctypes.byref(pt))
                if not (pt.x == 0 and pt.y == 0):
                    return pt.x, pt.y, h, "gti"
        return self._uia_caret()

    def _uia_caret(self):
        if not self._uia:
            return None
        m = self._mod
        try:
            el = self._uia.GetFocusedElement()
            if not el:
                return None
            rng = None
            pat = el.GetCurrentPattern(m.UIA_TextPattern2Id)
            if pat:
                tp2 = pat.QueryInterface(m.IUIAutomationTextPattern2)
                _active, rng = tp2.GetCaretRange()
            else:
                pat = el.GetCurrentPattern(m.UIA_TextPatternId)
                if pat:
                    sel = pat.QueryInterface(m.IUIAutomationTextPattern).GetSelection()
                    if sel and sel.Length:
                        rng = sel.GetElement(0)
            if rng is None:
                return None
            rects = rng.GetBoundingRectangles()
            here = None
            if rects and len(rects) >= 4 and rects[3] > 0:
                x, y, w, h = rects[0], rects[1], rects[2], rects[3]
                here = (int(x + w), int(y), int(h), "uia")
                if rng.GetText(1):
                    return here  # непустое выделение: его правый край
            # пустой диапазон: сверяем с правым краем предыдущего символа
            r2 = rng.Clone()
            r2.MoveEndpointByUnit(m.TextPatternRangeEndpoint_Start, m.TextUnit_Character, -1)
            prev = None
            if r2.GetText(1) not in ("", "\r", "\n"):
                rects = r2.GetBoundingRectangles()
                if rects and len(rects) >= 4 and rects[-1] > 0:
                    x, y, w, h = rects[-4:]
                    prev = (int(x + w), int(y), int(h), "uia-prev")
            return pick_caret(here, prev)
        except Exception as e:
            log.debug("UIA caret: %s", e)
        return None

    # --- контекст ---
    def text_before_caret(self, max_chars: int = 200) -> str | None:
        """Текст перед курсором в поле с фокусом (UIA). None — поле не отдаёт текст."""
        if not self._uia:
            return None
        m = self._mod
        try:
            el = self._uia.GetFocusedElement()
            if not el or el.CurrentIsPassword:
                return None
            rng = None
            pat = el.GetCurrentPattern(m.UIA_TextPattern2Id)
            if pat:
                _active, rng = pat.QueryInterface(m.IUIAutomationTextPattern2).GetCaretRange()
            else:
                pat = el.GetCurrentPattern(m.UIA_TextPatternId)
                if pat:
                    sel = pat.QueryInterface(m.IUIAutomationTextPattern).GetSelection()
                    if sel and sel.Length:
                        rng = sel.GetElement(0)
            if rng is None:
                return None
            r = rng.Clone()
            r.MoveEndpointByRange(m.TextPatternRangeEndpoint_End, rng, m.TextPatternRangeEndpoint_Start)
            r.MoveEndpointByUnit(m.TextPatternRangeEndpoint_Start, m.TextUnit_Character, -max_chars)
            text = r.GetText(max_chars)
            # \xa0 — Chromium ставит неразрывный пробел в конец редактируемого текста
            return text.replace("\r\n", "\n").replace("\r", "\n").replace("\xa0", " ")
        except Exception as e:
            log.debug("UIA text: %s", e)
        return None

    def text_after_caret(self, max_chars: int = 1) -> str | None:
        """Текст сразу после курсора (UIA). None — поле не отдаёт текст; пустая строка — курсор в конце."""
        if not self._uia:
            return None
        m = self._mod
        try:
            el = self._uia.GetFocusedElement()
            if not el or el.CurrentIsPassword:
                return None
            rng = None
            pat = el.GetCurrentPattern(m.UIA_TextPattern2Id)
            if pat:
                _active, rng = pat.QueryInterface(m.IUIAutomationTextPattern2).GetCaretRange()
            else:
                pat = el.GetCurrentPattern(m.UIA_TextPatternId)
                if pat:
                    sel = pat.QueryInterface(m.IUIAutomationTextPattern).GetSelection()
                    if sel and sel.Length:
                        rng = sel.GetElement(0)
            if rng is None:
                return None
            r = rng.Clone()
            r.MoveEndpointByRange(m.TextPatternRangeEndpoint_Start, rng, m.TextPatternRangeEndpoint_End)
            r.MoveEndpointByUnit(m.TextPatternRangeEndpoint_End, m.TextUnit_Character, max_chars)
            return r.GetText(max_chars).replace("\r", "\n")
        except Exception as e:
            log.debug("UIA text after: %s", e)
        return None

    def selected_text(self, max_chars: int = 2000) -> str | None:
        """Выделенный текст в поле с фокусом (UIA TextPattern). Пустая строка — выделения нет;
        None — UIA недоступна или поле не отдаёт текст (тогда считаем, что выделения нет).
        Длиннее max_chars или несколько кусков — SelectionTooLong: перевод части стёр бы остальное."""
        if not self._uia:
            return None
        m = self._mod
        try:
            el = self._uia.GetFocusedElement()
            if not el or el.CurrentIsPassword:
                return None
            pat = el.GetCurrentPattern(m.UIA_TextPatternId)
            if not pat:
                return None
            sel = pat.QueryInterface(m.IUIAutomationTextPattern).GetSelection()
            if not sel or not sel.Length:
                return ""
            parts = sel.Length
            text = sel.GetElement(0).GetText(max_chars + 1)  # на символ больше: так видно, что выделение длиннее
        except Exception as e:
            log.debug("UIA selection: %s", e)
            return None
        if parts > 1 or len(text) > max_chars:
            raise SelectionTooLong(len(text))
        return text.replace("\r\n", "\n").replace("\r", "\n")

    # --- пароль ---
    def is_password(self, hwnd) -> bool | None:
        """None — узнать не удалось (ошибка или таймаут UI Automation): считать поле обычным нельзя."""
        plain_edit = False
        info = _gti(hwnd)
        if info and info.hwndFocus:
            cls = ctypes.create_unicode_buffer(64)
            user32.GetClassNameW(info.hwndFocus, cls, 64)
            if "edit" in cls.value.lower() and user32.GetWindowLongW(info.hwndFocus, -16) & ES_PASSWORD:
                return True
            plain_edit = cls.value.lower() == "edit"  # у стандартного поля Windows признак пароля виден и без UIA
        if self._uia:
            try:
                el = self._uia.GetFocusedElement()
                if el:
                    return bool(el.CurrentIsPassword)
            except Exception as e:
                log.debug("UIA password: %s", e)
        return False if plain_edit else None
