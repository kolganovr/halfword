# lm_colab: языковая модель на уровне слов для замера T-086 (пункт 3)

Блокнот `halfword_lm.ipynb` учит в Google Colab три маленькие сети GRU (small, medium, tiny) только на открытых корпусах (FineWeb-2 rus_Cyrl, Tatoeba). Личных текстов в нём нет.
Исходник блокнота: `halfword_lm.py` (ячейки разделены `# %%`), сборка: `python -X utf8 build_nb.py`.

Запуск в Colab: Файл > Загрузить блокнот, Среда выполнения > Сменить среду > T4 GPU, Среда выполнения > Выполнить все, разрешить доступ к Диску.
Всё лежит в Мой диск/halfword_lm. Повторное "Выполнить все" продолжает с последнего чекпойнта (раз в 15 минут).
Итог: `halfword_lm_result.zip`: веса (`models/*.pt`, fp16, плюс копии на 25/50/75% обучения), `vocab.tsv`, журналы замеров `log_*.json`, `summary.json`, `SOURCES.txt`.

Пробный прогон локально на CPU (несколько минут):
`HWLM_SMOKE=1 HWLM_OUT=<папка> HWLM_WORK=<папка> python -X utf8 halfword_lm.py`

Слова режутся как в `halfword/model.py` (WORD_RE, SENT_SPLIT_RE, norm): нижний регистр, числа в `<num>`, `<s>` перед каждым предложением, номер 0 = `<unk>`.
