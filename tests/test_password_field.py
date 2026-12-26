"""Поле пароля: не знаем точно, что поле обычное, значит, ничего не запоминаем."""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from halfword import app as A
from halfword import caret as K
from tests.test_app_usage import make_app

SECRET = "тайнослов"


def locator(answers):
    """CaretLocator без окна: UI Automation отвечает по списку, последний ответ повторяется."""
    loc = K.CaretLocator.__new__(K.CaretLocator)
    left = list(answers)

    def focused():
        a = left.pop(0) if len(left) > 1 else left[0]
        if isinstance(a, Exception):
            raise a
        return None if a is None else SimpleNamespace(CurrentIsPassword=a)

    loc._uia = SimpleNamespace(GetFocusedElement=focused)
    return loc


class LocatorTest(unittest.TestCase):
    def ask(self, answer):
        with mock.patch.object(K, "_gti", lambda hwnd: None):
            return locator([answer]).is_password(1)

    def test_three_answers(self):
        self.assertIs(self.ask(True), True)
        self.assertIs(self.ask(False), False)
        self.assertIsNone(self.ask(OSError("timeout")))
        self.assertIsNone(self.ask(None))

    def test_no_uia_at_all_is_unknown(self):
        loc = K.CaretLocator.__new__(K.CaretLocator)
        loc._uia = None
        with mock.patch.object(K, "_gti", lambda hwnd: None):
            self.assertIsNone(loc.is_password(1))


class LearnTest(unittest.TestCase):
    def learned(self, answers, text=SECRET, end="enter", step=1.0):
        clock = [1000.0]

        def now():
            return clock[0]

        with tempfile.TemporaryDirectory() as d, mock.patch.object(A, "send_text"), \
                mock.patch.object(K, "_gti", lambda hwnd: None), mock.patch.object(A.time, "time", now):
            me = make_app(Path(d), learn=True)
            loc = locator(answers)
            loc.text_before_caret = lambda n: ""
            loc.locate = lambda h: (100, 100, 20, "test")
            me.caret = loc
            me.need_check = True
            for ch in text:
                clock[0] += step
                me._handle("char", ch)
            me._handle(end) if end == "enter" else me._handle("char", end)
            return dict(me.predictor.user.uni)

    def test_plain_field_learns_as_before(self):
        self.assertIn(SECRET, self.learned([False]))
        self.assertIn(SECRET, self.learned([False], end=" "))

    def test_password_field_learns_nothing(self):
        self.assertFalse(self.learned([True]))

    def test_uia_error_learns_nothing(self):
        self.assertFalse(self.learned([OSError("timeout")]))
        self.assertFalse(self.learned([None]))

    def test_error_then_password(self):
        self.assertFalse(self.learned([OSError("timeout"), True]))

    def test_error_then_plain_field_learns(self):
        self.assertIn(SECRET, self.learned([OSError("timeout"), False]))


if __name__ == "__main__":
    unittest.main()
