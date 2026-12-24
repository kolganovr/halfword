"""python -X utf8 -m halfword [run|check|models|setup [--light]|shortcut desktop|startup|train|stats|usage [дней]|suggest "текст"|version|update [--check]]"""
from __future__ import annotations

import argparse
import sys
import time

from . import config as C
from .model import BaseModel, Predictor, UserModel


def cmd_train(_):
    t0 = time.time()
    texts = C.train_texts(C.Config.load())
    m = BaseModel.train(texts)
    m.save(C.BASE_MODEL)
    size = C.BASE_MODEL.stat().st_size / 1e6
    print(f"токенов: {m.tokens:,.0f}  слов: {len(m.uni):,}  биграмм-контекстов: {len(m.bi):,}  "
          f"триграмм-контекстов: {len(m.tri):,}  файл: {size:.1f} МБ  за {time.time() - t0:.1f} с")


def load_predictor() -> Predictor:
    if not C.BASE_MODEL.exists():
        print("Модели нет — обучаю на ваших текстах…")
        cmd_train(None)
    return Predictor(BaseModel.load(C.BASE_MODEL), UserModel.load(C.USER_MODEL))


def cmd_suggest(args):
    p = load_predictor()
    text = " ".join(args.text)
    t0 = time.perf_counter()
    s = p.suggest(text)
    dt = (time.perf_counter() - t0) * 1000
    print(f"{text!r} → {s.insert!r} ({s.level}, {s.confidence:.2f})" if s else f"{text!r} → —", f"[{dt:.1f} мс]")


def cmd_stats(_):
    from .stats import Stats
    print(Stats(C.STATS_FILE).report())


def cmd_usage(args):
    from . import usage
    print(usage.report(usage.load(C.USAGE_FILE, args.days)))


def _progress():
    """Строка с процентами для консоли."""
    last = [None, -1]

    def progress(label, done, total):
        pct = done * 100 // total
        if [label, pct] != last:
            last[:] = [label, pct]
            print(f"\r  {label}: {pct}% ({done / 1e6:.0f} из {total / 1e6:.0f} МБ)   ", end="", flush=True)
    return progress


def cmd_check(_):
    """Запустится ли программа (install.bat): библиотеки и окна."""
    from . import startup
    err = startup.check()
    if err:
        print(err)
        return 1


def cmd_shortcut(args):
    from . import startup
    try:
        print("Ярлык:", startup.shortcut(args.where))
    except Exception as e:  # noqa: BLE001 — COM, права, антивирус: установка идёт дальше
        print("Ярлык не создан:", e)
        return 1


def cmd_models(_):
    """Общая и языковая модели (около 33 МБ) сразу при установке, а не с первым обновлением."""
    from . import updater as U
    cfg = C.Config.load()
    up = U.Updater(lambda: cfg)
    for key in ("pub_failed_at", "lm_failed_at"):
        up.state.pop(key, None)  # человек сам запустил: не ждём срока повтора
    try:
        if up.need_pub():
            up.fetch_pub(progress=_progress())
            if not up.state.get("pub_enabled_once"):  # как после первой загрузки из программы
                up.state["pub_enabled_once"] = True
                up.save()
                cfg.pub_fallback = True
                cfg.save()
            print()
        if up.need_lm():
            up.fetch_lm(progress=_progress())
            print()
    except U.UpdateError as e:
        print(f"\n{e}")
        return 1
    print("Модели подсказок на месте.")


def cmd_setup(args):
    from . import setup_llm as S
    model = "gemma-3-270m-q8_0.gguf" if args.light else C.Config.load().llm_model
    if S.installed(model):
        print("ИИ-модель уже установлена.")
        return
    print(f"Скачиваю ИИ-модель ({S.download_size(model) / 1e6:.0f} МБ). Gemma распространяется по {S.GEMMA_TERMS}")
    try:
        S.install(model, _progress())
    except OSError as e:
        print(f"\n{e}")
        return 1
    if args.light:
        cfg = C.Config.load()
        cfg.llm_model = model
        cfg.save()
    print("\nГотово.")


def cmd_run(_):
    try:
        from .app import main
    except Exception as e:  # нет библиотек: под pythonw иначе тишина
        from . import startup
        if startup.windowed():
            startup.message(startup.crash_text(e, C.DATA_DIR / "halfword.log"))
        raise
    main()


def cmd_version(args):
    from . import version
    v = version.RUNNING
    print(f"{version.label(v)}  (код {v['code']}, источник {v['source']})")


def cmd_update(args):
    from . import updater as U
    up = U.Updater(C.Config.load)
    st = up.check()
    if st.get("error"):
        print("Ошибка:", st["error"])
        return 1
    if st.get("dev"):
        print("Обновление выключено:", st["dev"])
        return 0
    if not st.get("available"):
        print("Стоит последняя версия.")
        return 0
    a = st["available"]
    print(f"Новая версия {a['commit']} от {a['date']}: {a['subject']}")
    if args.check:
        return 0
    up.apply()
    print("Обновлено. Перезапустите Halfword (трей → «Выход», затем ярлык).")


def cmd_relaunch(args):
    from . import updater as U
    U.relaunch(args.wait, args.verify, args.open)


def main():
    ap = argparse.ArgumentParser(prog="halfword")
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("run")
    sub.add_parser("check", help="проверить, запустится ли программа: библиотеки и окна")
    sub.add_parser("models", help="скачать общую и языковую модели подсказок (33 МБ)")
    sc = sub.add_parser("shortcut", help="ярлык Halfword: desktop (рабочий стол), startup (автозагрузка) или папка")
    sc.add_argument("where")
    st = sub.add_parser("setup", help="скачать локальную ИИ-модель")
    st.add_argument("--light", action="store_true", help="лёгкая модель 270M (~0.3 ГБ) вместо 1B")
    sub.add_parser("train")
    sub.add_parser("stats")
    u = sub.add_parser("usage")
    u.add_argument("days", nargs="?", type=int, default=None)
    sub.add_parser("version", help="версия кода на диске (коммит, правки, отпечаток)")
    up = sub.add_parser("update", help="проверить и поставить новую версию из GitHub (ветка stable)")
    up.add_argument("--check", action="store_true", help="только проверить")
    rl = sub.add_parser("relaunch", help="служебная: перезапуск после обновления")
    rl.add_argument("--wait", type=int, default=0)
    rl.add_argument("--verify", action="store_true")
    rl.add_argument("--open", action="store_true")
    s = sub.add_parser("suggest")
    s.add_argument("text", nargs="+")
    args = ap.parse_args()
    return {"check": cmd_check, "models": cmd_models, "shortcut": cmd_shortcut, "update": cmd_update, "relaunch": cmd_relaunch, "version": cmd_version, "setup": cmd_setup, "train": cmd_train, "suggest": cmd_suggest, "stats": cmd_stats, "usage": cmd_usage, "run": cmd_run, None: cmd_run}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
