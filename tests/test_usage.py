"""Журнал подсказок: исходы, расхождения, правки после принятия."""
import tempfile
import unittest
from pathlib import Path

from halfword import usage as U


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        self.t += 0.1
        return self.t


def tracker():
    return U.Usage(None, clock=Clock())


def type_(u, text):
    for ch in text:
        u.char(ch)


class PlaceTest(unittest.TestCase):
    def test_places(self):
        self.assertEqual(U.place("Нужно сделать докум"), "word")
        self.assertEqual(U.place("Нужно сделать "), "space")
        self.assertEqual(U.place("Готово. "), "sent")
        self.assertEqual(U.place("Готово.\n"), "line")
        self.assertEqual(U.place(""), "line")
        self.assertEqual(U.place("Итак,"), "punct")


class DiffKindTest(unittest.TestCase):
    def test_kinds(self):
        self.assertEqual(U.diff_kind("пошли домой", "пошёл "), "form")
        self.assertEqual(U.diff_kind("пошли домой", "сидим "), "word")
        self.assertEqual(U.diff_kind("мы пошли", "мы, "), "punct")
        self.assertEqual(U.diff_kind("мы пошли", "мы."), "short")
        self.assertEqual(U.diff_kind("мы пошли", "мы\n"), "short")
        self.assertEqual(U.diff_kind("Мы пошли", "мы пошли"), "case")


class EpisodeTest(unittest.TestCase):
    def test_accept_then_kept(self):
        u = tracker()
        u.shown("Нужно сделать докум", "ент", "ngram", "notepad.exe")
        u.accept("ент ")
        self.assertEqual(u.rows, [])  # ждём, поправит ли
        type_(u, "и отправить его сегодня")
        r = u.rows[-1]
        self.assertEqual((r["out"], r["fix"], r["src"], r["pos"], r["acc"]), ("accepted", "kept", "ngram", "word", 4))

    def test_calibration_fields(self):
        """Уверенность, уровень и длина префикса — числа для калибровки порогов, без текста."""
        u = tracker()
        u.shown("Нужно сделать докум", "ент", "tri", "notepad.exe", conf=0.61234)
        u.accept("ент ")
        type_(u, "и отправить его сегодня")
        r = u.rows[-1]
        self.assertEqual((r["conf"], r["lvl"], r["plen"]), (0.612, "tri", 5))
        u2 = tracker()
        u2.shown("Нужно ", "сделать", "llm", "notepad.exe")  # без уверенности — полей нет
        u2.dismiss()
        u2.reset("x")
        self.assertNotIn("conf", u2.rows[-1])

    def test_typed_by_hand(self):
        u = tracker()
        u.shown("Нужно сделать докум", "ент", "ngram", "x.exe")
        type_(u, "е")
        u.shown("Нужно сделать докуме", "нт", "ngram", "x.exe")  # та же подсказка, короче
        type_(u, "нт")
        self.assertEqual(len(u.rows), 1)
        self.assertEqual((u.rows[0]["out"], u.rows[0]["match"]), ("typed", 3))

    def test_diverged_form_after_matching_word(self):
        u = tracker()
        u.shown("Ну всё. ", "Мы пошли домой.", "long", "telegram.exe", variants=3)
        type_(u, "Мы пошёл ")
        r = u.rows[0]
        self.assertEqual((r["out"], r["miss"], r["match"], r["pos"], r["var"]), ("diverged", "form", 6, "sent", 3))

    def test_typo_recovered(self):
        u = tracker()
        u.shown("Ну ", "пошли", "llm", "x.exe")
        type_(u, "пл")
        u.bs()
        type_(u, "ошли")
        self.assertEqual(u.rows[0]["out"], "typed")

    def test_partial_by_words(self):
        u = tracker()
        u.shown("Ну всё. ", "Мы пошли домой вместе.", "long", "x.exe")
        u.accept("Мы")
        u.shown("Ну всё. Мы", " пошли домой вместе.", "long", "x.exe")
        u.accept(" пошли")
        type_(u, " домой,")
        r = u.rows[0]
        self.assertEqual((r["out"], r["miss"], r["acc"]), ("partial", "punct", 8))

    def test_growth_and_extension_same_episode(self):
        u = tracker()
        u.shown("Ну ", "мы", "ngram", "x.exe")
        u.shown("Ну ", "мы пошли", "long", "x.exe")
        u.shown("Ну ", "мы пошли домой", "long", "x.exe")
        u.accept("мы пошли домой ")
        u.reset("mouse")
        r = u.rows[0]
        self.assertEqual((len(u.rows), r["src"], r.get("src0"), r["words"]), (1, "long", "ngram", 1))

    def test_variant_cycle(self):
        u = tracker()
        u.shown("Ну ", "мы пошли", "long", "x.exe", variants=3)
        u.cycle()
        u.shown("Ну ", "давай уже", "long", "x.exe", variants=3)
        u.accept("давай уже ")
        u.reset("window")
        r = u.rows[0]
        self.assertEqual((len(u.rows), r["out"], r["cyc"]), (1, "accepted", 1))

    def test_dismiss_reset_erase(self):
        u = tracker()
        u.shown("Ну ", "мы", "ngram", "x.exe")
        u.dismiss()
        u.shown("Ну ", "мы", "ngram", "x.exe")
        u.reset("nav")
        u.shown("Ну ", "мы", "ngram", "x.exe")
        u.bs()
        self.assertEqual([r["out"] for r in u.rows], ["dismissed", "lost", "erased"])

    def test_fix_cut_tail(self):
        u = tracker()
        u.shown("Ну всё. ", "Мы пошли домой вместе.", "long", "x.exe")
        u.accept("Мы пошли домой вместе. ")
        for _ in range(9):
            u.bs()  # → «Мы пошли домой»
        type_(u, ". Потом мы пошли ")
        r = u.rows[-1]
        self.assertEqual((r["fix"], r["fix_kind"], r["fix_del"]), ("cut", "short", 9))

    def test_fix_edit_form(self):
        u = tracker()
        u.shown("Ну ", "пошли домой", "long", "x.exe")
        u.accept("пошли домой ")
        for _ in range(3):
            u.bs()  # «пошли дом»
        type_(u, "ма и там поужинали ")
        r = u.rows[-1]
        self.assertEqual((r["fix"], r["fix_kind"], r["fix_del"]), ("edit", "form", 3))

    def test_fix_ctrl_backspace(self):
        u = tracker()
        u.shown("Ну ", "пошли домой", "long", "x.exe")
        u.accept("пошли домой ")
        u.reset("ctrl-bs")
        self.assertEqual(u.rows[-1]["fix"], "ctrlbs")

    def test_flush_load_report(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "usage.jsonl"
            u = U.Usage(path, clock=Clock())
            for src in ("ngram", "llm", "long"):
                for _ in range(3):
                    u.shown("Ну ", "мы пошли", src, "x.exe")
                    type_(u, "мы пошёл ")
                    u.shown("Ну ", "мы", src, "x.exe")
                    u.accept("мы ")
                    u.reset("window")
            u.flush()
            rows = U.load(path)
            self.assertEqual(len(rows), 18)
            text = U.report(rows)
            self.assertIn("пауза ✦✦", text)
            # по источнику: 6 показов, 3 принято («мы», 2 зн × 3), 3 разошлись в форме слова
            self.assertEqual(text.count("  всего                 6      50%     0%    0%   50%"), 3)
            self.assertEqual(text.count("форма слова 100%"), 3)
            self.assertIn("x.exe                  n-граммы 6/3  LLM ✦ 6/3  пауза ✦✦ 6/3", text)


class TypoFixOutcomeTest(unittest.TestCase):
    """T-149: исправление опечатки (lvl fix) сверяется по слову целиком, когда его закончат разделителем."""

    def fix_rows(self, u):
        return [r for r in u.rows if r.get("lvl") == "fix"]

    def test_typed_after_manual_correction(self):
        u = tracker()
        u.shown("Скоро крот", "кортавель", "fix", "x.exe", conf=0.91)
        for _ in range(3):
            u.bs()  # → «к»
        u.shown("Скоро к", "как", "tri", "x.exe", conf=0.5)  # другая подсказка не закрывает исправление
        type_(u, "ортавель ")
        r = self.fix_rows(u)[0]
        self.assertEqual((r["out"], r["match"], r["conf"], r["plen"]), ("typed", 9, 0.91, 4))
        self.assertNotIn("miss", r)

    def test_diverged_when_typo_kept(self):
        u = tracker()
        u.shown("Скоро кро", "кортавель", "fix", "x.exe", conf=0.7)
        u.char("т")
        u.shown("Скоро крот", "кортавель", "fix", "x.exe", conf=0.7)  # то же исправление: один показ
        type_(u, "авель.")
        rows = self.fix_rows(u)
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["out"], rows[0]["miss"], rows[0]["match"]), ("diverged", "word", 1))

    def test_diverged_other_form(self):
        u = tracker()
        u.shown("Скоро кортв", "кортавель", "fix", "x.exe", conf=0.8)
        for _ in range(1):
            u.bs()
        type_(u, "авели\n")
        r = self.fix_rows(u)[0]
        self.assertEqual((r["out"], r["miss"]), ("diverged", "form"))

    def test_case_ignored(self):
        u = tracker()
        u.shown("кротав", "кортавель", "fix", "x.exe", conf=0.8)
        for _ in range(6):
            u.bs()
        type_(u, "Кортавель ")
        self.assertEqual(self.fix_rows(u)[0]["out"], "typed")

    def test_short_word(self):
        u = tracker()
        u.shown("Скоро крот", "кортавель", "fix", "x.exe", conf=0.8)
        for _ in range(3):
            u.bs()
        type_(u, "орт ")  # дописал только начало исправления
        r = self.fix_rows(u)[0]
        self.assertEqual((r["out"], r["miss"]), ("diverged", "short"))

    def test_erased_whole_word_and_more(self):
        u = tracker()
        u.shown("Скоро кр", "кортавель", "fix", "x.exe", conf=0.8)
        for _ in range(3):
            u.bs()
        self.assertEqual(self.fix_rows(u)[0]["out"], "erased")

    def test_completed_by_other_suggestion(self):
        u = tracker()
        u.shown("Скоро крот", "кортавель", "fix", "x.exe", conf=0.8)
        for _ in range(3):
            u.bs()
        type_(u, "орт")
        u.shown("Скоро корт", "авель", "tri", "x.exe", conf=0.8)
        u.accept("авель ")
        self.assertEqual(self.fix_rows(u)[0]["out"], "typed")

    def test_accepted_fix_unchanged(self):
        u = tracker()
        u.shown("Скоро кротавел", "кортавель", "fix", "x.exe", conf=0.8)
        u.accept("кортавель ")
        u.reset("mouse")
        r = self.fix_rows(u)[0]
        self.assertEqual((r["out"], r["fix"]), ("accepted", "kept"))

    def test_reset_is_lost(self):
        u = tracker()
        u.shown("Скоро крот", "кортавель", "fix", "x.exe", conf=0.8)
        u.char("а")
        u.reset("mouse")
        self.assertEqual(self.fix_rows(u)[0]["out"], "lost")

    def test_ngram_rows_unchanged_by_open_fix(self):
        """Открытое исправление не мешает n-граммам: их исходы и вытеснение как раньше."""
        u = tracker()
        u.shown("Скоро крот", "кортавель", "fix", "x.exe", conf=0.8)
        for ins in ["ик", "ок", "ук", "ек", "як"][:U.MAX_OPEN + 1]:
            u.shown("Скоро крот", ins, "tri", "x.exe", conf=0.8)  # разные n-граммы, не продолжение
        self.assertEqual(len([r for r in u.rows if r["lvl"] == "tri"]), 1)  # вытеснена самая старая
        self.assertEqual(self.fix_rows(u), [])  # исправление ещё ждёт конца слова
        type_(u, " ")
        self.assertEqual(self.fix_rows(u)[0]["out"], "diverged")

    def test_word_text_not_in_row(self):
        u = tracker()
        u.shown("Скоро крот", "кортавель", "fix", "x.exe", conf=0.8)
        type_(u, "авель ")
        r = self.fix_rows(u)[0]
        self.assertFalse(any("крот" in str(v) for v in r.values()))


class TypoSummaryTest(unittest.TestCase):
    def test_report_and_summary_with_autofix_rows(self):
        from halfword import usage
        rows = [dict(t=0, app="a.exe", src="autofix", out="accepted", len="3-4"),
                dict(t=0, app="a.exe", src="autofix", out="accepted", len="5+"),
                dict(t=0, app="a.exe", src="autofix", out="undone", len="5+")]
        self.assertIn("Опечатки: исправлено 2, отменено 1 (50%)", usage.report(rows))
        rows.append(dict(t=0, app="a.exe", src="ngram", pos="word", out="accepted", match=5, acc=5))
        self.assertIn("Опечатки: исправлено 2", usage.report(rows))
        s = usage.summary(rows)
        self.assertEqual((s["total"], s["typo"]["fixed"], s["typo"]["undone"]), (1, 2, 1))
        self.assertEqual(usage.typo_summary([])["undo_share"], 0.0)

    def test_daily_by_calendar_day(self):
        from datetime import datetime
        from halfword import usage
        now = datetime(2026, 3, 10, 15).timestamp()
        rows = [dict(t=now, src="autofix", out="accepted"), dict(t=now - 86400, src="autofix", out="undone"),
                dict(t=now - 40 * 86400, src="autofix", out="accepted"), dict(t=now, src="autofix", out="never")]
        d = usage.typo_daily(rows, 7, now=now)
        self.assertEqual(len(d), 7)
        self.assertEqual(d[-1], {"day": "2026-03-10", "fixed": 1, "undone": 0})
        self.assertEqual(d[-2], {"day": "2026-03-09", "fixed": 0, "undone": 1})


if __name__ == "__main__":
    unittest.main()
