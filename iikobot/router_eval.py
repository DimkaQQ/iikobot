"""Проверка, насколько хорошо модель понимает вопросы: живые фразы, в том числе «как из голосового».

    python -m iikobot.router_eval                                   # Haiku, как в боте
    python -m iikobot.router_eval --models claude-haiku-5-5,claude-opus-5-5
    python -m iikobot.router_eval --escalate                         # с переспросом старшей модели, как в боте
    python -m iikobot.router_eval --effort low,medium                # сравнить глубину размышления
    docker compose exec iikobot python -m iikobot.router_eval --models claude-haiku-5-5,claude-opus-5-5

Тратит настоящие деньги: прогон Haiku ≈ $0,05–0,1, Opus ≈ $0,5–1. Нужен ANTHROPIC_API_KEY.
Мир — демо-сеть («Ресторан А», «Ресторан Б»), меню и официанты из демо. Свои фразы можно дописать в CASES.
"""
from __future__ import annotations

import argparse
import asyncio
import os
import time
from datetime import date, timedelta

from .config import OrgConfig
from .demo import MENU, WAITERS
from .quick import Chat, Clarify, QuickAnswers
from .reports import ReportBook

# фраза → ожидаемые отчёты (порядок не важен), блюдо/сотрудник (если есть), период (если важно)
CASES: list[tuple[str, list[str], str | None, str | None]] = [
    # обычные
    ("сколько заработали вчера", ["summary"], None, "yesterday"),
    ("отчёт за вчера", ["report"], None, "yesterday"),
    ("сделай мне отчет за прошлую неделю", ["report"], None, "prev_week"),
    ("какой средний чек сегодня", ["summary"], None, "today"),
    ("топ блюд за неделю", ["dishes"], None, "last7"),
    ("что хуже всего продается в меню, что убрать", ["abc"], None, None),
    ("кто из официантов лучше допродает", ["waiters"], None, None),
    ("в какое время пик", ["hours"], None, None),
    ("какой день недели самый слабый", ["weekdays"], None, None),
    ("сколько вчера оплатили наличными", ["paytypes"], None, "yesterday"),
    ("были ли расхождения в кассе вчера", ["cash"], None, "yesterday"),
    ("сколько скидок дали за неделю", ["discounts"], None, "last7"),
    ("кто удалял блюда вчера", ["deleted"], None, "yesterday"),
    ("что в минусе на складе", ["stock"], None, None),
    ("кто сейчас на смене", ["on_shift"], None, None),
    ("почему вчера упала выручка", ["why"], None, "yesterday"),
    ("из-за чего вырос средний чек на этой неделе", ["why"], None, None),
    ("как продается тирамису за месяц", ["dish"], "Тирамису", None),
    ("сколько продал Олег за неделю", ["waiter"], "Петров Олег", "last7"),
    ("сколько продали напитков вчера", ["groups"], None, "yesterday"),
    ("какой десерт больше всего продали в штуках за прошлый месяц", ["dishes"], "Десерты", "prev_month"),
    ("сравни прошлый месяц с позапрошлым", ["summary"], None, "prev_month"),
    ("выручка по сети за вчера", ["summary"], None, "yesterday"),
    ("сравни рестораны за неделю", ["summary"], None, "last7"),
    ("сколько в среднем в день заработали по сети за прошлую неделю", ["summary"], None, "prev_week"),
    ("на сколько процентов изменилась выручка за прошлую неделю по сравнению с позапрошлой", ["summary"], None,
     "prev_week"),
    # несколько вопросов
    ("выручка за вчера и топ блюд", ["summary", "dishes"], None, "yesterday"),
    ("кто на смене и есть ли минус на складе", ["on_shift", "stock"], None, None),
    ("покажи оплаты и скидки за вчера и кто удалял", ["paytypes", "discounts", "deleted"], None, "yesterday"),
    # как из голосового: без знаков, разговорно, с ошибками распознавания
    ("э слушай а скока мы вчера сделали по деньгам", ["summary"], None, "yesterday"),
    ("ну чё там по выручке седня", ["summary"], None, "today"),
    ("а чё по кэшу вчера", ["paytypes"], None, "yesterday"),
    ("как там ребай продается последнюю неделю", ["dish"], "Стейк рибай", None),
    ("сколько цезаря ушло вчера", ["dish"], "Цезарь с курицей", "yesterday"),
    ("покажи как работала маша на этой неделе", ["waiter"], "Смирнова Мария", None),
    ("денис ким сколько сделал вчера", ["waiter"], "Ким Денис", "yesterday"),
    ("ээ короче дай сводку за вчера ну типа отчёт для меня", ["report"], None, "yesterday"),
    ("почему упало то вчера по деньгам", ["why"], None, "yesterday"),
    ("скока карбонары продали за три дня", ["dish"], "Паста карбонара", None),
    ("эбиси анализ меню за месяц", ["abc"], None, None),
    ("слушай а кто вышел сегодня на работу и касса норм вчера была", ["on_shift", "cash"], None, None),
    ("пиковые часы вчера и сколько гостей было", ["hours", "summary"], None, "yesterday"),
    # шаблоны конструктора по названию
    ("пришли отчёт официанты за прошлую неделю", ["template"], "Официанты", "prev_week"),
    ("скинь шаблон выручка по часам за вчера", ["template"], "Выручка по часам", "yesterday"),
    # уходит полному ассистенту
    ("что сделать чтобы поднять средний чек", ["other"], None, None),
    ("нарисуй график выручки по дням за месяц", ["other"], None, None),
    ("выгрузи продажи в гугл таблицу", ["other"], None, None),
    ("поставь цезарь в стоп-лист", ["other"], None, None),
    ("сколько осталось лосося на складе", ["other"], None, None),
    ("какая доля выручки за прошлую неделю пришлась на выходные", ["other"], None, None),
    # просто разговор — короткий ответ сразу
    ("привет привет", ["chat"], None, None),
    ("спасибо, всё понятно", ["chat"], None, None),
    ("что ты умеешь?", ["chat"], None, None),
    ("добрый вечер, как там выручка за вчера", ["summary"], None, "yesterday"),
]


def period(key: str, today: date) -> tuple[date, date]:
    y = today - timedelta(days=1)
    if key == "today":
        return today, today
    if key == "yesterday":
        return y, y
    if key == "last7":
        return y - timedelta(days=6), y
    if key == "prev_week":
        end = today - timedelta(days=today.weekday() + 1)
        return end - timedelta(days=6), end
    if key == "prev_month":
        end = today.replace(day=1) - timedelta(days=1)
        return end.replace(day=1), end
    raise ValueError(key)


def demo_org() -> OrgConfig:
    return OrgConfig(restaurant="Ресторан А", chain_name="Сеть", chain_departments=["Ресторан А", "Ресторан Б"],
                     allowed_departments=["Ресторан А", "Ресторан Б"], upsell_groups=["Десерты"], currency="₸")


async def run(model: str, escalate: bool, limit: int | None, effort: str | None = None) -> tuple[int, int, float, list[str]]:
    import anthropic
    qa = QuickAnswers(anthropic.AsyncAnthropic(), None, demo_org(), model=model)
    if effort:
        qa.router_effort = effort
    qa.escalate_model = qa.escalate_model if escalate else ""
    qa.names = {"блюда": [m[0] for m in MENU], "группы": sorted({m[1] for m in MENU}),
                "сотрудники": [w for k in ("Ресторан А", "Ресторан Б") for w in WAITERS[k]]}
    qa._names_at = time.monotonic()
    qa.book = ReportBook("/nonexistent/reports.json")     # только встроенные шаблоны, ничего не пишется
    today = date.today()
    sem = asyncio.Semaphore(4)
    cases = CASES[:limit] if limit else CASES

    async def one(case):
        q, want, item, per = case
        async with sem:
            try:
                res, cost = await qa.route(q, None, today)
            except Exception as e:
                return False, 0.0, f"«{q}»: ошибка {type(e).__name__}: {e}"
        if isinstance(res, Clarify):
            return False, cost, f"«{q}»: переспросил «{res.question}», ждали {want}"
        got = ["other"] if res is None else ["chat"] if isinstance(res, Chat) else [r.intent for r in res]
        problems = []
        if sorted(got) != sorted(want):
            problems.append(f"отчёты {got}, ждали {want}")
        if res and item:
            items = [r.item for r in res if r.intent in ("dish", "dishes", "waiter", "template")]
            if item not in items:
                problems.append(f"название {items}, ждали «{item}»")
        if res and per:
            d1, d2 = period(per, today)
            if not any((r.d1, r.d2) == (d1, d2) for r in res):
                problems.append(f"период {[(str(r.d1), str(r.d2)) for r in res]}, ждали {d1}—{d2}")
        return not problems, cost, (f"«{q}»: " + "; ".join(problems)) if problems else ""

    results = await asyncio.gather(*(one(c) for c in cases))
    ok = sum(1 for r in results if r[0])
    return ok, len(cases), sum(r[1] for r in results), [r[2] for r in results if r[2]]


async def main() -> None:
    from dotenv import load_dotenv
    load_dotenv(os.getenv("ENV_FILE", ".env"))
    ap = argparse.ArgumentParser(description="Насколько хорошо модель понимает вопросы")
    ap.add_argument("--models", default=os.getenv("CLAUDE_FAST_MODEL", "claude-haiku-5-5"))
    ap.add_argument("--escalate", action="store_true", help="с переспросом старшей модели, как в боте")
    ap.add_argument("--limit", type=int, default=None)
    ap.add_argument("--effort", default="", help="глубина размышления через запятую, например low,medium")
    a = ap.parse_args()
    efforts = [e.strip() for e in a.effort.split(",") if e.strip()] or [None]
    runs = [(m.strip(), e) for m in a.models.split(",") if m.strip() for e in efforts]
    for model, effort in runs:
        ok, n, cost, fails = await run(model, a.escalate, a.limit, effort)
        label = model + (f" effort={effort}" if effort else "")
        print(f"\n{label}{' + переспрос' if a.escalate else ''}: верно {ok} из {n} ({ok / n * 100:.0f}%), "
              f"≈${cost:.4f} всего, ≈${cost / n:.5f} за вопрос")
        for f in fails:
            print("  ✗", f)

if __name__ == "__main__":
    asyncio.run(main())
