"""Проверка ответов целиком: правильные ли цифры и имена в тексте, который пишет бот (и ИИ).

    python -m iikobot.answer_eval                 # все вопросы
    python -m iikobot.answer_eval --only quick    # только готовые отчёты (дёшево)
    python -m iikobot.answer_eval --show          # печатать ответы целиком
    docker compose exec iikobot python -m iikobot.answer_eval

Как работает: бот получает обычные вопросы — так же, как от человека, через маршрутизатор; простые собирает код
с комментарием Haiku, сложные решает полный ассистент (Opus). Правильный ответ на каждый вопрос заранее и отдельно
считается напрямую из iiko (без базы истории и без ИИ). Затем в тексте ответа ищутся нужные числа и имена.
Числа ищутся с допуском на округление: «1 764 095 ₸», «1,76 млн» и «1764 тыс.» засчитываются.

Кроме того, крупные числа, которые написал сам ИИ (весь ответ ассистента или комментарий 💬 к готовому отчёту),
сверяются с данными iiko — с теми же запросами, что делал бот, но заново напрямую. Что не нашлось, печатается
«проверьте руками» (это может быть и честный расчёт: сумма, среднее).

Тратит настоящие деньги: готовые отчёты — доли цента, вопросы к ассистенту — несколько центов каждый
(весь прогон ≈ $0,2–0,5). Нужен ANTHROPIC_API_KEY.
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import os
import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Awaitable, Callable

from .config import Settings, make_iiko_client
from .quick import money, num
from .reports import period_dates
from .tools import READ_TOOLS_FOR_WEB, ResultStore, ToolContext, call_tool

_NUM = re.compile(r"(?<![\d.,])(\d{1,3}(?:[   ]\d{3})+|\d+)(?:[.,](\d+))?\s*(млн|миллион\w*|тыс\w*|k)?", re.I)


def numbers(text: str) -> list[tuple[float, bool]]:
    """Числа из текста: (значение, округлено ли словом «млн/тыс»)."""
    out = []
    for m in _NUM.finditer(text):
        whole = re.sub(r"[   ]", "", m.group(1))
        v = float(whole + ("." + m.group(2) if m.group(2) else ""))
        unit = (m.group(3) or "").lower()
        if unit.startswith(("млн", "миллион")):
            out.append((v * 1e6, True))
        elif unit.startswith(("тыс", "k")):
            out.append((v * 1e3, True))
        else:
            out.append((v, False))
    return out


def has_number(text: str, want: float, kind: str = "money") -> bool:
    for v, rounded in numbers(text):
        if kind == "pct":
            if abs(v - abs(want)) <= 0.15:
                return True
        elif rounded:
            if abs(v - want) <= max(1.0, abs(want) * 0.006):
                return True
        elif abs(v - want) <= max(1.0, abs(want) * 0.0005):
            return True
    return False


def has_name(text: str, name: str) -> bool:
    t = text.casefold().replace("ё", "е")
    parts = [p for p in name.casefold().replace("ё", "е").split() if len(p) > 2]
    return all(p[:-1] in t for p in parts) if parts else name.casefold() in t


@dataclass
class Want:
    label: str
    value: Any                 # число или имя
    kind: str = "money"        # money / int / pct / name / hour

    def found(self, text: str) -> bool:
        if self.kind == "name":
            return has_name(text, str(self.value))
        if self.kind == "hour":
            h = int(self.value)
            return bool(re.search(rf"(?<!\d)0?{h}(:00|\s*ч|\s*час)", text))
        return has_number(text, float(self.value), "pct" if self.kind == "pct" else "money")


@dataclass
class Case:
    question: str
    expect: Callable[["Truth"], Awaitable[list[Want]]]
    smart: bool = False         # ожидаем, что ответит полный ассистент


@dataclass
class Truth:
    """Правильные ответы — напрямую из iiko, без базы истории и без ИИ."""
    ctx: ToolContext
    deps: list[str]
    today: date
    names: list[str] = field(default_factory=list)     # два ресторана для вопросов «А против Б»
    pool: list[Any] = field(default_factory=list)      # все данные, полученные для проверки

    async def tool(self, name: str, d1: date, d2: date, **kw: Any) -> dict:
        deps = kw.pop("departments", self.deps)
        d = await call_tool(self.ctx, name, {"date_from": d1.isoformat(), "date_to": d2.isoformat(),
                                             **({"departments": deps} if deps else {}), **kw})
        self.pool.append(d)
        return d

    async def tool_raw(self, name: str, args: dict) -> dict:
        d = await call_tool(self.ctx, name, args)
        self.pool.append(d)
        return d

    async def repeat(self, runs: list[Any]) -> None:
        """Те же запросы, что делал бот, — заново напрямую из iiko (только чтение, ничего не меняют)."""
        for r in runs:
            if r.ok and r.name == "calculate":       # расчёты бота (сумма, доля, среднее) — по его же калькулятору
                self.pool.append([res for _, res in (r.info or {}).get("calcs") or []])
            if r.ok and r.name in READ_TOOLS_FOR_WEB:
                try:
                    await self.tool_raw(r.name, dict(r.args))
                except Exception:
                    pass

    def period(self, key: str) -> tuple[date, date]:
        return period_dates(key, self.today)


async def _revenue_y(t: Truth) -> list[Want]:
    y = t.period("yesterday")
    s = (await t.tool("sales_summary", *y, compare_previous=False))["итого"]
    return [Want("выручка вчера", s["выручка_со_скидкой"])]


async def _avg_check_y(t: Truth) -> list[Want]:
    s = (await t.tool("sales_summary", *t.period("yesterday"), compare_previous=False))["итого"]
    return [Want("средний чек вчера", s["средний_чек"])]


async def _guests_y(t: Truth) -> list[Want]:
    s = (await t.tool("sales_summary", *t.period("yesterday"), compare_previous=False))["итого"]
    return [Want("гостей вчера", s["гостей"], "int")]


async def _top_dish_w(t: Truth) -> list[Want]:
    d = await t.tool("sales_breakdown", *t.period("prev_week"), group_by="dish", sort_by="revenue", limit=5)
    top = d["строки"][0]
    return [Want("самое выручное блюдо", top["dish"], "name"), Want("его выручка", top["выручка_со_скидкой"])]


async def _top_waiter_w(t: Truth) -> list[Want]:
    d = await t.tool("sales_breakdown", *t.period("prev_week"), group_by="waiter", sort_by="revenue", limit=5)
    top = d["строки"][0]
    return [Want("лучший официант", top["waiter"], "name"), Want("его выручка", top["выручка_со_скидкой"])]


async def _peak_hour_y(t: Truth) -> list[Want]:
    d = await t.tool("sales_breakdown", *t.period("yesterday"), group_by="hour", sort_by="revenue", limit=30)
    top = d["строки"][0]
    return [Want("пиковый час", int(top["hour"]), "hour"), Want("выручка в пиковый час", top["выручка_со_скидкой"])]


async def _a_vs_b(t: Truth) -> list[Want]:
    s = await t.tool("sales_summary", *t.period("prev_week"), compare_previous=False)
    by = {r["подразделение"]: r["выручка_со_скидкой"] for r in s["по_подразделениям"]}
    x, y = t.names[:2]
    a, b = by.get(x, 0), by.get(y, 0)
    t.deps = [x, y]
    return [Want(f"выручка {x}", a), Want(f"выручка {y}", b),
            Want("на сколько % больше", (a / b - 1) * 100 if b else 0, "pct")]


async def _dessert_share_w(t: Truth) -> list[Want]:
    d = await t.tool("sales_breakdown", *t.period("prev_week"), group_by="dish_group", limit=50)
    row = next((r for r in d["строки"] if str(r["dish_group"]).casefold().startswith("десерт")), None)
    return [Want("доля десертов", row["доля_выручки_%"], "pct")] if row else []


async def _avg_per_day_w(t: Truth) -> list[Want]:
    d1, d2 = t.period("prev_week")
    s = (await t.tool("sales_summary", d1, d2, compare_previous=False))["итого"]
    return [Want("выручка за неделю", s["выручка_со_скидкой"]),
            Want("в среднем за день", s["выручка_со_скидкой"] / ((d2 - d1).days + 1))]


async def _foodcost_b_m(t: Truth) -> list[Want]:
    dep = t.names[1]
    s = (await t.tool("sales_summary", *t.period("prev_month"), departments=[dep], compare_previous=False))["итого"]
    return [Want(f"фудкост {dep}", s["фудкост_%"], "pct")]


async def _week_vs_week(t: Truth) -> list[Want]:
    d1, d2 = t.period("prev_week")
    p1, p2 = d1 - timedelta(days=7), d2 - timedelta(days=7)
    a = (await t.tool("sales_summary", d1, d2, compare_previous=False))["итого"]["выручка_со_скидкой"]
    b = (await t.tool("sales_summary", p1, p2, compare_previous=False))["итого"]["выручка_со_скидкой"]
    return [Want("прошлая неделя", a), Want("позапрошлая неделя", b), Want("изменение, %", (a / b - 1) * 100, "pct")]


async def _why_y(t: Truth) -> list[Want]:
    y = t.period("yesterday")
    a = (await t.tool("sales_summary", *y, compare_previous=False))["итого"]
    c = (y[0] - timedelta(days=7),) * 2
    b = (await t.tool("sales_summary", *c, compare_previous=False))["итого"]
    return [Want("выручка вчера", a["выручка_со_скидкой"]),
            Want("изменение к тому же дню неделю назад, %", (a["выручка_со_скидкой"] / b["выручка_со_скидкой"] - 1) * 100,
                 "pct")]


async def _weekend_share_w(t: Truth) -> list[Want]:
    d1, d2 = t.period("prev_week")
    d = await t.tool("sales_breakdown", d1, d2, group_by="day", limit=31)
    rows = d.get("строки") or []
    total = sum(r.get("выручка_со_скидкой") or 0 for r in rows)
    wk = sum(r.get("выручка_со_скидкой") or 0 for r in rows if date.fromisoformat(str(r["day"])[:10]).weekday() >= 5)
    return [Want("выручка в субботу и воскресенье", wk), Want("доля выходных", wk / total * 100 if total else 0, "pct")]


async def _top_dessert_qty_b(t: Truth) -> list[Want]:
    d = await t.tool("sales_breakdown", *t.period("prev_month"), departments=[t.names[1]], group_by="dish_group",
                     group_by2="dish", sort_by="qty", limit=500)
    rows = [r for r in d.get("строки") or [] if str(r.get("dish_group", "")).casefold().startswith("десерт")]
    if not rows:
        return []
    top = max(rows, key=lambda r: r.get("блюд_шт") or 0)
    return [Want("самый продаваемый десерт", top["dish"], "name"), Want("продано штук", top["блюд_шт"], "int")]


def cases(names: list[str]) -> list[Case]:
    a, b = (names + ["", ""])[:2]
    return [
        Case("сколько заработали вчера по сети", _revenue_y),
        Case("какой средний чек был вчера по сети", _avg_check_y),
        Case("сколько гостей было вчера по сети", _guests_y),
        Case("какое блюдо принесло больше всего выручки за прошлую неделю по сети", _top_dish_w),
        Case("кто из официантов сделал больше всего выручки за прошлую неделю по всей сети", _top_waiter_w),
        Case("в какой час вчера была самая большая выручка по сети", _peak_hour_y),
        Case("почему вчера упала выручка по сети", _why_y),
        Case(f"какой фудкост был у ресторана {b} за прошлый месяц", _foodcost_b_m),
        Case(f"на сколько процентов {a} сделал больше выручки, чем {b}, за прошлую неделю? посчитай точно",
             _a_vs_b, smart=True),
        Case("какая доля десертов в выручке всей сети за прошлую неделю, в процентах", _dessert_share_w, smart=True),
        Case("сколько в среднем выручки в день было у всей сети за прошлую неделю", _avg_per_day_w, smart=True),
        Case("на сколько процентов изменилась выручка сети за прошлую неделю по сравнению с позапрошлой",
             _week_vs_week, smart=True),
        Case("какая доля выручки сети за прошлую неделю пришлась на выходные — субботу и воскресенье? "
             "в процентах и в тенге", _weekend_share_w, smart=True),
        Case(f"какой десерт в ресторане {b} продали больше всего в штуках за прошлый месяц и сколько штук?",
             _top_dessert_qty_b, smart=True),
    ]


async def restaurant_names(ctx: ToolContext, deps: list[str]) -> list[str]:
    """Рестораны сети: из org.toml, а если там пусто — из продаж (самые крупные первыми)."""
    if len(deps) > 1:
        return list(deps)
    d1 = date.today() - timedelta(days=14)
    s = await call_tool(ctx, "sales_summary", {"date_from": d1.isoformat(), "date_to": date.today().isoformat(),
                                               "compare_previous": False})
    rows = sorted(s.get("по_подразделениям") or [], key=lambda r: -(r.get("выручка_со_скидкой") or 0))
    return [r["подразделение"] for r in rows]


def ai_text(ans: Any) -> str:
    """Что написал ИИ: у готового отчёта — только комментарий 💬 (цифры отчёта считает код, их сверяет verify),
    у ассистента — весь ответ."""
    if ans.kind != "quick":
        return ans.text
    return "\n".join(p for p in ans.text.split("\n\n") if p.startswith("💬"))


def unknown_numbers(text: str, pool: list[Any], wants: list[Want]) -> list[str]:
    """Крупные числа ответа, которых нет ни в данных iiko, ни среди ожидаемых, — для проверки руками."""
    from .quick import _facts_numbers
    known = [k for k in _facts_numbers(pool) if abs(k) >= 1]
    exact = {round(k) for k in known}
    out = []
    for v, rounded in numbers(text):
        if v < 1000 or (1900 < v < 2100 and v == int(v)):      # мелочь и годы не проверяем
            continue
        if any(abs(v - k) <= (max(1.0, k * 0.006) if rounded else 1.0) for k in known):
            continue
        if not rounded and any(round(k - v) + e in exact for k in known for e in (-1, 0, 1)):
            continue                                            # разница двух чисел из данных
        if any(w.kind in ("money", "int") and abs(v - float(w.value)) <= max(1.0, abs(float(w.value)) * 0.006)
               for w in wants):
            continue
        out.append(f"{v:,.0f}".replace(",", " "))
    return out


class _Dropped(logging.Handler):
    """Ловит «комментарий отброшен», чтобы напечатать под своим вопросом, а не вперемешку."""

    def __init__(self, out: list[str]):
        super().__init__(logging.WARNING)
        self.out = out

    def emit(self, record: logging.LogRecord) -> None:
        msg = record.getMessage()
        if msg.startswith("комментарий отброшен"):
            self.out.append(msg.split(": ", 2)[-1])


async def run(only: str = "", show: bool = False) -> int:
    from dotenv import load_dotenv
    load_dotenv(os.getenv("ENV_FILE", ".env"))
    from .services import Services
    s = Settings.from_env()
    org = s.org
    deps = org.chain_departments or org.allowed_departments or ([org.restaurant] if org.restaurant else [])
    svc = Services(s)
    raw = make_iiko_client(s)
    raw.cache_live_seconds = 0
    total = ok_n = n_dropped = 0
    spent = 0.0
    dropped: list[str] = []
    catcher = _Dropped(dropped)
    logging.getLogger("iikobot.quick").addHandler(catcher)
    try:
        names = await restaurant_names(ToolContext(iiko=raw, org=org, store=ResultStore()), deps)
        cs = [c for c in cases(names) if not only or (only == "smart") == c.smart]
        if len(names) < 2:
            cs = [c for c in cs if c.expect not in (_a_vs_b, _foodcost_b_m, _top_dessert_qty_b)]
        print(f"Проверяю ответы бота на {len(cs)} вопросов{' (демо-данные)' if s.demo else ''}. "
              f"Правильные ответы считаются напрямую из iiko.\n")
        for i, c in enumerate(cs, 1):
            truth = Truth(ToolContext(iiko=raw, org=org, store=ResultStore()), deps, date.today(), names)
            wants = await c.expect(truth)
            dropped.clear()
            try:
                ans = await svc.ask(f"eval:{i}", c.question, user="eval")
            except Exception as e:
                print(f"{i}. ❌ «{c.question}»\n   ошибка: {type(e).__name__}: {e}\n")
                total += 1
                continue
            spent += ans.cost
            missing = [w for w in wants if not w.found(ans.text)]
            who = "ассистент (Opus)" if ans.kind == "smart" else "готовый отчёт + Haiku"
            total += 1
            ok_n += not missing
            print(f"{i}. {'✅' if not missing else '❌'} «{c.question}» — отвечал: {who}, ≈${ans.cost:.4f}")
            for w in wants:
                val = {"name": lambda v: v, "hour": lambda v: f"{int(v):02d}:00", "int": num,
                       "pct": lambda v: f"{float(v):+.1f}%".replace(".", ",")}.get(w.kind, lambda v: money(v, org.currency))(w.value)
                print(f"   {'✓' if w not in missing else '✗ НЕТ В ОТВЕТЕ'} {w.label}: {val}")
            for msg in dropped:
                n_dropped += 1
                print(f"   ⚠️ комментарий ИИ не показан — в нём число, которого нет в отчёте:\n      {msg[:400]}")
            await truth.repeat(ans.runs)
            odd = unknown_numbers(ai_text(ans), truth.pool, wants)
            if odd:
                print(f"   ? в тексте ИИ есть числа, которых нет в данных iiko (может быть и честный расчёт — "
                      f"проверьте руками): {', '.join(odd[:6])}")
            if show or missing:
                body = ans.text.strip().replace("\n", "\n   │ ")
                print(f"   │ {body[:3000]}")
            print()
    finally:
        logging.getLogger("iikobot.quick").removeHandler(catcher)
        await raw.close()
        await svc.close()
    print(f"Итого: верно {ok_n} из {total}, потрачено ≈${spent:.3f}.")
    if n_dropped:
        print(f"Комментариев ИИ не показано: {n_dropped} (в них было число не из отчёта — бот их скрыл, ответ без них).")
    if ok_n < total:
        print("Где ✗ — нужной цифры или имени нет в ответе (ответ напечатан выше). Пришлите этот вывод разработчику.")
    return total - ok_n


def main() -> None:
    ap = argparse.ArgumentParser(description="Правильные ли цифры в ответах бота")
    ap.add_argument("--only", choices=["quick", "smart"], default="", help="quick — простые вопросы (доли цента), smart — вопросы с расчётом")
    ap.add_argument("--show", action="store_true", help="печатать ответы целиком")
    a = ap.parse_args()
    raise SystemExit(1 if asyncio.run(run(a.only, a.show)) else 0)


if __name__ == "__main__":
    main()
