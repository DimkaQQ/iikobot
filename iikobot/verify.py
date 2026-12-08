"""Сверка: те же ли цифры у бота, что в iiko.

    python -m iikobot.verify                      # вчера, прошлая неделя, прошлый месяц
    python -m iikobot.verify --from 2026-11-01 --to 2026-11-30
    docker compose exec iikobot python -m iikobot.verify

Что делает:
1. Считает отчёты так, как отвечает бот (прошлые дни — из своей базы, свежие — из iiko), и те же отчёты
   напрямую из iiko, без базы. Сравнивает до тенге: итоги, рестораны, блюда, группы, официанты, часы.
2. Печатает итоги по ресторанам за вчера в виде, удобном для проверки руками в iikoOffice:
   «Отчёты → OLAP-отчёт по продажам», те же поля и период — цифры должны совпасть.

ИИ не используется, денег не тратит. Нагрузка на iiko — как у нескольких обычных отчётов.
"""
from __future__ import annotations

import argparse
import asyncio
import os
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from .config import Settings, make_iiko_client
from .quick import money, num, pct
from .reports import period_dates
from .tools import ResultStore, ToolContext, call_tool

OK, BAD = "✅", "❌"
CHECKS = [   # (что, инструмент, параметры, ключ строки)
    ("итоги и рестораны", "sales_summary", {"compare_previous": False}, "подразделение"),
    ("блюда", "sales_breakdown", {"group_by": "dish", "limit": 300}, "dish"),
    ("группы блюд", "sales_breakdown", {"group_by": "dish_group", "limit": 300}, "dish_group"),
    ("официанты", "sales_breakdown", {"group_by": "waiter", "limit": 300}, "waiter"),
    ("часы", "sales_breakdown", {"group_by": "hour", "limit": 300}, "hour"),
    ("удаления", "deleted_items", {"group_by": "dish"}, "dish"),
]
NUMS = ("выручка_со_скидкой", "сумма_без_скидки", "скидки", "чеков", "гостей", "блюд_шт", "себестоимость",
        "итого_сумма", "итого_шт", "сумма", "шт")


def _rows(d: dict, key: str) -> dict[Any, dict]:
    rows = d.get("по_подразделениям") or d.get("строки") or []
    return {r.get(key): r for r in rows if isinstance(r, dict)}


def diff(a: dict, b: dict, key: str) -> list[str]:
    """Расхождения между ответом бота (a) и iiko напрямую (b)."""
    out = []
    ta, tb = a.get("итого") or a.get("итого_по_всем_строкам") or a, b.get("итого") or b.get("итого_по_всем_строкам") or b
    for k in NUMS:
        if isinstance(ta.get(k), (int, float)) and abs(ta[k] - (tb.get(k) or 0)) > 0.01:
            out.append(f"итого «{k}»: бот {ta[k]}, iiko {tb.get(k)}")
    ra, rb = _rows(a, key), _rows(b, key)
    for name in sorted(set(ra) | set(rb), key=str):
        x, y = ra.get(name), rb.get(name)
        if x is None or y is None:
            out.append(f"«{name}» есть только {'в iiko' if x is None else 'у бота'}")
            continue
        for k in NUMS:
            if isinstance(x.get(k), (int, float)) and abs(x[k] - (y.get(k) or 0)) > 0.01:
                out.append(f"«{name}» {k}: бот {x[k]}, iiko {y.get(k)}")
    return out


async def run(s: Settings, periods: list[tuple[str, date, date]]) -> int:
    bot_iiko = make_iiko_client(s)                 # как бот: с базой истории
    raw_iiko = make_iiko_client(s)                 # напрямую из iiko
    raw_iiko.cache_live_seconds = 0
    store = None
    db = Path(os.getenv("DB_PATH", "data/iikobot.db"))
    if os.getenv("DB_ENABLED", "true").lower() not in ("0", "false", "no") and db.exists():
        from .store import HistoryStore
        store = HistoryStore(db)
        bot_iiko.local = store
    org = s.org
    deps = org.allowed_departments or org.chain_departments or ([org.restaurant] if org.restaurant else [])
    bad = 0
    print("Сверка: бот (" + ("база истории + iiko" if store else "без базы, всё из iiko") + ") против iiko напрямую")
    print("Рестораны: " + (", ".join(deps) or "все") + "\n")
    try:
        for label, d1, d2 in periods:
            print(f"— {label}: {d1:%d.%m.%Y} – {d2:%d.%m.%Y}")
            for what, tool, extra, key in CHECKS:
                args = {"date_from": d1.isoformat(), "date_to": d2.isoformat(), **extra,
                        **({"departments": deps} if deps else {})}
                try:
                    a = await call_tool(ToolContext(iiko=bot_iiko, org=org, store=ResultStore()), tool, dict(args))
                    b = await call_tool(ToolContext(iiko=raw_iiko, org=org, store=ResultStore()), tool, dict(args))
                except Exception as e:
                    print(f"   ⚠️ {what}: не получилось запросить ({type(e).__name__}: {e})")
                    continue
                problems = diff(a, b, key)
                bad += bool(problems)
                print(f"   {BAD if problems else OK} {what}" + ("" if problems else f" — совпадает ({len(_rows(b, key))} строк)"))
                for p in problems[:8]:
                    print(f"      {p}")
            print()
        # для проверки руками в iikoOffice
        y = date.today() - timedelta(days=1)
        d = await call_tool(ToolContext(iiko=bot_iiko, org=org, store=ResultStore()), "sales_summary",
                            {"date_from": y.isoformat(), "date_to": y.isoformat(), "compare_previous": False,
                             **({"departments": deps} if deps else {})})
        cur = org.currency
        print(f"Проверка руками: iikoOffice → Отчёты → OLAP-отчёт по продажам, период {y:%d.%m.%Y}–{y:%d.%m.%Y},")
        print("строки «Торговое предприятие», поля «Сумма со скидкой», «Сумма без скидки», «Заказов», «Количество гостей»,")
        print("фильтр «Удалён» = нет. Должно совпасть с этим:")
        for r in d.get("по_подразделениям") or []:
            print(f"   {r['подразделение']}: со скидкой {money(r.get('выручка_со_скидкой'), cur)}, без скидки "
                  f"{money(r.get('сумма_без_скидки'), cur)}, заказов {num(r.get('чеков'))}, гостей {num(r.get('гостей'))}, "
                  f"фудкост {pct(r.get('фудкост_%'))}")
        t = d["итого"]
        print(f"   Итого: со скидкой {money(t.get('выручка_со_скидкой'), cur)}, заказов {num(t.get('чеков'))}, "
              f"гостей {num(t.get('гостей'))}")
        if s.demo:
            print("\n🧪 Сейчас демо-режим (IIKO_DEMO=true): сверяется выдуманный iiko. С настоящим — после IIKO_DEMO=false.")
    finally:
        await bot_iiko.close()
        await raw_iiko.close()
        if store is not None:
            store.close()
    print("\n" + (f"{OK} Всё совпадает до тенге." if not bad else f"{BAD} Есть расхождения: {bad}. Пришлите этот вывод разработчику."))
    return bad


def main() -> None:
    ap = argparse.ArgumentParser(description="Сверка цифр бота с iiko")
    ap.add_argument("--from", dest="d1", default="")
    ap.add_argument("--to", dest="d2", default="")
    a = ap.parse_args()
    s = Settings.from_env()
    today = date.today()
    if a.d1 and a.d2:
        periods = [("период", date.fromisoformat(a.d1), date.fromisoformat(a.d2))]
    else:
        periods = [(name, *period_dates(k, today)) for name, k in
                   (("вчера", "yesterday"), ("прошлая неделя", "prev_week"), ("прошлый месяц", "prev_month"))]
    raise SystemExit(1 if asyncio.run(run(s, periods)) else 0)


if __name__ == "__main__":
    main()
