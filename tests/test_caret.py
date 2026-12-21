"""Позиция каретки из UI Automation: пустой диапазон против правого края предыдущего символа."""
import unittest

from halfword import caret as C


class FakeRange:
    """Строка текста с моноширинными символами: символ i занимает [left + i*cw, left + (i+1)*cw)."""

    def __init__(self, text, start, end, left=100, top=50, cw=10, h=20, empty_rect=None):
        self.text, self.start, self.end = text, start, end
        self.left, self.top, self.cw, self.h = left, top, cw, h
        self.empty_rect = empty_rect  # что поле отдаёт для пустого диапазона

    def Clone(self):
        return FakeRange(self.text, self.start, self.end, self.left, self.top, self.cw, self.h, self.empty_rect)

    def MoveEndpointByUnit(self, endpoint, unit, count):
        if endpoint == 0:
            self.start = max(0, self.start + count)
        else:
            self.end = min(len(self.text), self.end + count)

    def GetText(self, n):
        return self.text[self.start:self.end][:n]

    def GetBoundingRectangles(self):
        if self.start == self.end:
            if self.empty_rect is None:
                return [self.left + self.start * self.cw, self.top, 0, self.h]
            return list(self.empty_rect)
        out = []
        for i in range(self.start, self.end):
            out += [self.left + i * self.cw, self.top, self.cw, self.h]
        return out


class FakeMod:
    UIA_TextPattern2Id, UIA_TextPatternId = 2, 1
    TextPatternRangeEndpoint_Start, TextPatternRangeEndpoint_End = 0, 1
    TextUnit_Character = 0
    IUIAutomationTextPattern = IUIAutomationTextPattern2 = object


class FakeSel:
    def __init__(self, rng):
        self.rng, self.Length = rng, 1

    def GetElement(self, i):
        return self.rng


class FakePattern:
    def __init__(self, rng):
        self.rng = rng

    def QueryInterface(self, _iface):
        return self

    def GetSelection(self):
        return FakeSel(self.rng)


class FakeElement:
    def __init__(self, rng):
        self.rng = rng

    def GetCurrentPattern(self, pid):
        return FakePattern(self.rng) if pid == FakeMod.UIA_TextPatternId else None


class FakeUIA:
    def __init__(self, rng):
        self.rng = rng

    def GetFocusedElement(self):
        return FakeElement(self.rng)


def locator(rng):
    loc = C.CaretLocator.__new__(C.CaretLocator)
    loc._mod, loc._uia = FakeMod, FakeUIA(rng)
    return loc


class UiaCaretTest(unittest.TestCase):
    def test_empty_range_at_field_left_edge_uses_previous_char(self):
        # Адресная строка Chrome: курсор в конце "the quick fox jumps over",
        # а пустой диапазон отдаёт прямоугольник у левого края поля.
        text = "the quick fox jumps over"
        rng = FakeRange(text, len(text), len(text), empty_rect=[100, 50, 1, 20])
        x, y, h, src = locator(rng)._uia_caret()
        self.assertEqual((x, y, h, src), (100 + len(text) * 10, 50, 20, "uia-prev"))

    def test_correct_empty_range_kept(self):
        text = "hello there"
        rng = FakeRange(text, len(text), len(text), empty_rect=[100 + len(text) * 10, 50, 1, 20])
        x, _y, _h, src = locator(rng)._uia_caret()
        self.assertEqual((x, src), (100 + len(text) * 10 + 1, "uia"))

    def test_start_of_field_keeps_range(self):
        rng = FakeRange("", 0, 0, empty_rect=[100, 50, 1, 20])
        self.assertEqual(locator(rng)._uia_caret(), (101, 50, 20, "uia"))

    def test_after_newline_keeps_range(self):
        # Курсор в начале новой строки: символ перед ним перевод строки, ему не верим.
        rng = FakeRange("abc\n", 4, 4, empty_rect=[100, 70, 1, 20])
        self.assertEqual(locator(rng)._uia_caret(), (101, 70, 20, "uia"))

    def test_nonempty_selection_right_edge(self):
        rng = FakeRange("abcdef", 1, 3, empty_rect=[100, 50, 1, 20])
        self.assertEqual(locator(rng)._uia_caret(), (120, 50, 20, "uia"))

    def test_empty_range_without_rect_uses_previous_char(self):
        rng = FakeRange("abc", 3, 3, empty_rect=[0, 0, 0, 0])
        self.assertEqual(locator(rng)._uia_caret(), (130, 50, 20, "uia-prev"))


class PickCaretTest(unittest.TestCase):
    def test_wrapped_line_keeps_range(self):
        # Мягкий перенос: предыдущий символ на строке выше, курсор у левого края новой строки.
        self.assertEqual(C.pick_caret((100, 70, 20, "uia"), (400, 50, 20, "uia-prev")), (100, 70, 20, "uia"))

    def test_small_difference_keeps_range(self):
        self.assertEqual(C.pick_caret((229, 50, 20, "uia"), (230, 50, 20, "uia-prev")), (229, 50, 20, "uia"))


if __name__ == "__main__":
    unittest.main()
