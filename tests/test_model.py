import unittest

from halfword.model import BaseModel, Predictor, UserModel, parse_context

CORPUS = ["Привет, как дела? Привет, как дела у тебя. Привет, как дела сегодня.",
          "Документ готов. Документы на визу. Документов много. Документа нет.",
          "Поездка в Казань. Поездка в Казань скоро. Поездка в Казань весной."] * 3


class ModelTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.p = Predictor(BaseModel.train(CORPUS), UserModel())
        cls.p.ev_prior = 0.0  # игрушечный корпус: под префиксом единицы слов, поправка T-121 (ev_prior) погасила бы проверяемое

    def test_parse_context(self):
        self.assertEqual(parse_context("Привет, как де"), ("привет", "как", "де", False, False))
        self.assertEqual(parse_context("Конец. Нов")[:3], ("<s>", "<s>", "Нов"))

    def test_complete_word_in_context(self):
        s = self.p.suggest("Привет, как де")
        self.assertIsNotNone(s)
        self.assertEqual((s.insert, s.level), ("ла", "tri"))

    def test_next_word_after_space(self):
        s = self.p.suggest("Поездка в ")
        self.assertIsNotNone(s)
        self.assertEqual(s.insert, "Казань")

    def test_no_next_word_without_space(self):
        self.assertIsNone(self.p.suggest("Поездка в,"))

    def test_stem(self):
        s = self.p.suggest("докум")
        self.assertEqual((s.insert, s.whole_word), ("ент", False))

    def test_email_is_one_word(self):
        # T-180: адрес учится и подсказывается целиком, после имени не подсказывается домен
        self.assertEqual(parse_context("пиши на ivan.test77@mail.com")[2], "ivan.test77@mail.com")
        self.assertEqual(parse_context("пиши на ivan.test77@mail.c")[2], "ivan.test77@mail.c")
        self.assertEqual(parse_context("пиши на ivan.test77@")[2], "ivan.test77@")
        self.assertEqual(parse_context("готово. Нов")[:3], ("<s>", "<s>", "Нов"))
        p = Predictor(BaseModel.train(["Моя почта ivan.test77@mail.com, пиши. Почта ivan.test77@mail.com есть."] * 5),
                      UserModel())
        p.ev_prior = 0.0
        self.assertIn("ivan.test77@mail.com", p.base.uni)
        self.assertNotIn("mail", p.base.uni)
        for typed in ("почта iva", "почта ivan.test77@", "почта ivan.test77@ma"):
            s = p.suggest(typed)
            self.assertIsNotNone(s, typed)
            self.assertEqual(s.word.lower(), "ivan.test77@mail.com", typed)
        s = p.suggest("почта ivan.test77 ")  # после имени без @ домен не подсказываем
        self.assertFalse(s is not None and s.word.lower() in ("mail", "com"), s)

    def test_email_learned_from_typing_whole(self):
        u = UserModel()
        p = Predictor(BaseModel.train(CORPUS), u)
        for part in ("пиши на box", "пиши на box@post", "пиши на box@post.org"):
            p.learn_from(part)
        self.assertIn("box@post.org", u.uni)
        self.assertNotIn("box@post", u.uni)
        self.assertNotIn("post", u.uni)

    def test_case_follows_prefix(self):
        s = self.p.suggest("ПРИВ")
        self.assertEqual(s.word, "ПРИВЕТ")

    def test_user_learning_wins(self):
        p = Predictor(BaseModel.train(CORPUS), UserModel())
        for _ in range(5):
            p.learn_from("Привет, как делишки ")
        self.assertTrue(p.suggest("Привет, как де").insert.startswith("лишки"))

    def test_incremental_caches_match_fresh(self):
        """Кэши личного словаря догоняются по журналу правок — подсказки как у построенных заново."""
        import random
        rng = random.Random(3)
        words = ["дела", "делишки", "делать", "документ", "домой", "дом", "казань", "кот", "котик", "как"]
        p = Predictor(BaseModel.train(CORPUS), UserModel())
        fresh = Predictor(p.base, p.user)
        for i in range(400):
            w = rng.choice(words)
            if rng.random() < 0.8:
                p.learn_from(f"{rng.choice(words)} {w} ")
            else:
                p.user.unlearn("<s>", rng.choice(words), w)
            text = rng.choice(["Привет, как ", "Поездка в ", "", "ну "]) + rng.choice(words)[:rng.randint(0, 3)]
            if not text.strip():
                continue
            fresh._ckey = None  # заставить строить кэши заново
            a, b = p.suggest(text), fresh.suggest(text)
            self.assertEqual(a and (a.insert, a.confidence), b and (b.insert, b.confidence), (i, text))

    def test_learning_one_word_does_not_reread_whole_vocabulary(self):
        """После каждого слова правятся записи его префиксов, а не суммируется заново весь личный словарь."""
        from collections import Counter

        class Reads(Counter):
            n = 0

            def __getitem__(self, w):
                Reads.n += 1
                return super().__getitem__(w)
        letters = "абвгдежзик"
        words = ["слово" + a + b + c for a in letters for b in letters for c in letters]
        u = UserModel()
        for w in words:
            u.learn("<s>", "<s>", w)
        u.uni = Reads(u.uni)
        p = Predictor(BaseModel.train(CORPUS), u)
        p.suggest("как сло"), p.suggest("как ")
        Reads.n = 0
        for w in words[:20]:
            u.learn("<s>", "как", w)
            p.suggest("как сло"), p.suggest("как ")
        self.assertLess(Reads.n / 20, len(words))

    def test_incremental_mass_is_exact_with_fractional_counts(self):
        """Дробные счёты (забывание, испытательный срок): пополняемая масса та же до бита, что посчитанная заново."""
        import random
        rng = random.Random(5)
        words = ["дела", "делишки", "делать", "дом", "домой", "кот", "котик", "котёнок"]
        u = UserModel()
        u.suspect = lambda w: w in ("делишки", "котёнок")
        for w in words[:6]:
            u.uni[w] = round(rng.uniform(0.3, 9), 3)
        p = Predictor(BaseModel.train(CORPUS), u)
        for i in range(600):
            w, r = rng.choice(words), rng.random()
            if r < 0.6:
                u.learn("<s>", rng.choice(words), w)
            elif r < 0.9:
                u.unlearn("<s>", rng.choice(words), w)
            else:
                u.confirm(w)
            fresh = Predictor(p.base, u)
            for q in (p, fresh):
                q._caches()
            for k in ("", "д", "дел", "ко", "кот"):
                self.assertEqual(p._user_entry(k, 10)[:3], fresh._user_entry(k, 10)[:3], (i, k))

    def test_case_from_user_typing(self):
        """Разовый капс частого слова не делает подсказки капсом; набор строчными стирает запомненную форму."""
        p = Predictor(BaseModel.train(["ну как дела"] * 25), UserModel())
        p.learn_from("ну КАК ")
        self.assertEqual(p.surface("как"), "как")  # корпус знает слово строчным
        p.learn_from("ну Котик ")
        self.assertEqual(p.surface("котик"), "Котик")  # редкое слово — как набрал
        p.learn_from("ну котик ")
        self.assertEqual(p.surface("котик"), "котик")
        self.assertNotIn("котик", p.user.case)

    def test_roundtrip(self):
        import tempfile, pathlib
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        d = pathlib.Path(tmp.name)
        self.p.base.save(d / "b.pkl")
        u = UserModel(); u.learn("<s>", "<s>", "Тест"); u.save(d / "u.json")
        p2 = Predictor(BaseModel.load(d / "b.pkl"), UserModel.load(d / "u.json"))
        self.assertEqual(p2.suggest("докум").insert, "ент")
        self.assertEqual(p2.user.uni["тест"], 1)


class StatsTest(unittest.TestCase):
    def test_counts_and_report(self):
        import tempfile, pathlib
        from halfword.stats import Stats
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = pathlib.Path(tmp.name) / "s.json"
        st = Stats(path)
        for _ in range(10):
            st.typed()
        st.shown("ент")
        st.shown("нт")        # та же подсказка, укоротилась при наборе — не новый показ
        st.shown("ачем")
        st.accepted("ачем ")
        st.save()
        d = Stats(path)._today()
        self.assertEqual((d["typed"], d["shown"], d["accepted"], d["saved"]), (10, 2, 1, 4))
        self.assertIn("сэкономлено нажатий: 4", Stats(path).report())


class TypoPrefixTest(unittest.TestCase):
    CORPUS = ["Документ готов. Документы на визу. Документов много. Документа нет.",
              "Поездка в Казань. Поездка в Казань скоро. Поездка в Казань весной."] * 6

    @classmethod
    def setUpClass(cls):
        cls.base = BaseModel.train(cls.CORPUS)

    def make(self, penalty):
        p = Predictor(self.base, UserModel())
        p.typo_penalty = penalty
        p.typo_min_count = 5  # корпус теста мал
        return p

    def test_off_at_zero(self):
        p = self.make(0.0)
        self.assertIsNone(p.suggest("Скоро поедзка"))
        self.assertEqual(Predictor(self.base, UserModel()).typo_penalty, 1.0)  # по умолчанию включено

    def test_swapped_letters(self):
        s = self.make(0.9).suggest("Скоро поедзка")
        self.assertIsNotNone(s)
        self.assertEqual((s.level, s.replace, s.insert), ("fix", len("поедзка"), "поездка"))

    def test_neighbor_key_and_case(self):
        s = self.make(0.9).suggest("Это Поездуа")
        self.assertIsNotNone(s)
        self.assertEqual((s.level, s.replace), ("fix", len("Поездуа")))
        self.assertEqual(s.insert, "Поездка")

    def test_exact_prefix_wins(self):
        p = self.make(0.9)
        self.assertEqual(p.suggest("Скоро поезд").level, "uni")
        self.assertIsNone(p.suggest("Скоро поездка"))  # слово набрано целиком

    def test_short_prefix_untouched(self):
        p = self.make(0.9)
        self.assertNotEqual(getattr(p.suggest("Скоро пое"), "level", None), "fix")
        # «пл» = «по» с соседней клавишей: исправлялось бы, но префикс короче typo_min_prefix (3)
        self.assertIsNone(p.suggest("Скоро пл"))
        p.typo_min_prefix = 2
        self.assertEqual(getattr(p.suggest("Скоро пл"), "level", None), "fix")


if __name__ == "__main__":
    unittest.main()
