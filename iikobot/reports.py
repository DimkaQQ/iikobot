"""Конструктор отчётов (как сводные отчёты в iikoOffice, но проще) и рассылка по расписанию.

Шаблон — это строки (группировки), показатели, фильтры и период. Отчёт по шаблону собирает код: те же OLAP-запросы
к iiko, что и остальные отчёты (прошлые дни — из своей базы), без ИИ — поэтому он бесплатный и быстрый.

Итоги и подытоги не складываются из строк, а запрашиваются отдельно: чек с двумя блюдами — один чек, хотя он есть
в строке каждого блюда. Поэтому «чеков» в подытоге по ресторану — настоящее число чеков ресторана.

Шаблоны бывают общими (видят все; встроенные и те, что открыл администратор) и своими. Рассылка — у каждого своя:
что присылать (части готового отчёта и шаблоны), когда (каждый день, по будням, раз в неделю, раз в месяц, время)
и за какой период. Всё хранится в data/reports.json.
"""
from __future__ import annotations

import json
import logging
import os
import re
import secrets
import time
from copy import deepcopy
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from .access import restricted_departments
from .quick import MONTHS, WD_SHORT, plural, compare_range, money, num, pct, period_name, resolve_name
from .tools import (CHECKS, COST, DISCOUNT, GROSS, GROUPINGS, GUESTS, ORDER_LEVEL, QTY, REVENUE, ToolContext,
                    ToolInputError, ToolRun, _available, _dept_filter, resolve_departments)

log = logging.getLogger(__name__)

# ------------------------------------------------------------------ из чего собирается отчёт
DIMENSIONS: dict[str, str] = {
    "department": "Ресторан",
    "day": "Дата",
    "weekday": "День недели",
    "hour": "Час",
    "waiter": "Официант",
    "cashier": "Кассир",
    "dish_group": "Группа блюд",
    "dish_category": "Категория блюд",
    "dish": "Блюдо",
    "pay_type": "Тип оплаты",
    "order_type": "Тип заказа",
    "discount_type": "Вид скидки",
}
TIME_DIMS = ("day", "weekday", "hour")       # строки по порядку времени, а не по сумме

# показатель: (название, вид, что нужно из iiko)
METRICS: dict[str, tuple[str, str, list[str]]] = {
    "revenue": ("Выручка", "money", [REVENUE]),
    "gross": ("Сумма без скидки", "money", [GROSS]),
    "discount": ("Скидки", "money", [DISCOUNT]),
    "checks": ("Чеков", "int", [CHECKS]),
    "guests": ("Гостей", "int", [GUESTS]),
    "avg_check": ("Средний чек", "money", [REVENUE, CHECKS]),
    "per_guest": ("На гостя", "money", [REVENUE, GUESTS]),
    "qty": ("Количество, шт", "int", [QTY]),
    "cost": ("Себестоимость", "money", [COST]),
    "foodcost": ("Фудкост, %", "pct", [COST, REVENUE]),
    "profit": ("Валовая прибыль", "money", [REVENUE, COST]),
    "share": ("Доля выручки, %", "pct", [REVENUE]),
    "prev_revenue": ("Выручка в прошлом периоде", "money", [REVENUE]),
    "change": ("Изменение выручки, %", "change", [REVENUE]),
}
GUEST_METRICS = ("guests", "per_guest")       # только если строка = заказ целиком
COMPARE_METRICS = ("prev_revenue", "change")
# коротко — для текста в Telegram
SHORT = {"revenue": "", "gross": "без скидки ", "discount": "скидки ", "checks": "чеков ", "guests": "гостей ",
         "avg_check": "ср. чек ", "per_guest": "на гостя ", "qty": "шт ", "cost": "себест. ", "foodcost": "фудкост ",
         "profit": "валовая ", "share": "доля ", "prev_revenue": "было ", "change": ""}

FILTERS: dict[str, tuple[str, str]] = {     # фильтр: (название, поле OLAP)
    "dish_groups": ("Группы блюд", "DishGroup"),
    "waiters": ("Официанты", "OrderWaiter.Name"),
    "dishes": ("Блюда", "DishName"),
}

PERIODS: dict[str, str] = {
    "today": "Сегодня",
    "yesterday": "Вчера",
    "last7": "Последние 7 дней",
    "this_week": "Эта неделя",
    "prev_week": "Прошлая неделя",
    "this_month": "Этот месяц",
    "prev_month": "Прошлый месяц",
    "last30": "Последние 30 дней",
}


def period_dates(key: str, today: date) -> tuple[date, date]:
    """Даты периода по названию. «Этот месяц» и «эта неделя» — по вчера (сегодня ещё не закончился),
    но если сегодня первый день — то сегодняшний день."""
    y = today - timedelta(days=1)
    if key == "today":
        return today, today
    if key == "last7":
        return y - timedelta(days=6), y
    if key == "last30":
        return y - timedelta(days=29), y
    if key == "this_week":
        start = today - timedelta(days=today.weekday())
        return (start, max(start, y)) if start <= y else (today, today)
    if key == "prev_week":
        end = today - timedelta(days=today.weekday() + 1)
        return end - timedelta(days=6), end
    if key == "this_month":
        start = today.replace(day=1)
        return (start, y) if start <= y else (today, today)
    if key == "prev_month":
        end = today.replace(day=1) - timedelta(days=1)
        return end.replace(day=1), end
    return y, y                                   # yesterday и всё непонятное


# ------------------------------------------------------------------ шаблон
def clean_spec(spec: dict[str, Any]) -> dict[str, Any]:
    """Проверяет и приводит шаблон к порядку. Ошибка — ToolInputError с понятным текстом."""
    if not isinstance(spec, dict):
        raise ToolInputError("Шаблон должен быть объектом")
    rows = [r for r in dict.fromkeys(spec.get("rows") or []) if r]
    bad = [r for r in rows if r not in DIMENSIONS]
    if bad:
        raise ToolInputError(f"Нет такой группировки: {', '.join(map(str, bad))}")
    if not rows:
        raise ToolInputError("Выберите хотя бы одну строку (группировку)")
    if len(rows) > 3:
        raise ToolInputError("Не больше трёх группировок в строках")
    metrics = [m for m in dict.fromkeys(spec.get("metrics") or []) if m]
    bad = [m for m in metrics if m not in METRICS]
    if bad:
        raise ToolInputError(f"Нет такого показателя: {', '.join(map(str, bad))}")
    if not metrics:
        raise ToolInputError("Выберите хотя бы один показатель")
    flt_in = spec.get("filters") or {}
    if not isinstance(flt_in, dict):
        raise ToolInputError("filters должен быть объектом")
    filters: dict[str, list[str]] = {}
    for k in ("departments", *FILTERS):
        vals = [str(v).strip() for v in (flt_in.get(k) or []) if str(v).strip()]
        if vals:
            filters[k] = vals[:200]
    period = spec.get("period") or "yesterday"
    if period not in PERIODS:
        raise ToolInputError(f"Период: {', '.join(PERIODS)}")
    sort = spec.get("sort") or ""
    if sort and sort not in METRICS:
        sort = ""
    try:
        top = max(0, min(int(spec.get("top") or 0), 500))
    except (TypeError, ValueError):
        top = 0
    name = re.sub(r"\s+", " ", str(spec.get("name") or "")).strip()[:60]
    return {"name": name or "Без названия", "rows": rows, "metrics": metrics, "filters": filters,
            "period": period, "sort": sort, "top": top}


def describe_spec(spec: dict[str, Any]) -> str:
    """«Официант → Блюдо: выручка, чеков, ср. чек · прошлая неделя»."""
    rows = " → ".join(DIMENSIONS.get(r, r) for r in spec.get("rows") or [])
    # «количество, шт» → «количество»: иначе запятые единиц путаются с запятыми между показателями
    ms = ", ".join(re.sub(r",\s*(шт|%|₸|руб)\.?$", "", METRICS[m][0]).lower()
                   for m in spec.get("metrics") or [] if m in METRICS)
    out = f"{rows}: {ms} · {PERIODS.get(spec.get('period', ''), '').lower()}"
    f = spec.get("filters") or {}
    extra = [", ".join(f["departments"])] if f.get("departments") else []
    extra += [f"{FILTERS[k][0].lower()}: {', '.join(v[:3])}{'…' if len(v) > 3 else ''}"
              for k, v in f.items() if k in FILTERS]
    return out + (f" · {'; '.join(extra)}" if extra else "")


# ------------------------------------------------------------------ сборка
def _n(v: Any) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def _div(a: float, b: float) -> float | None:
    return round(a / b, 2) if b else None


def _calc(metrics: list[str], raw: dict[str, Any], total_rev: float, prev: dict[str, Any] | None) -> dict[str, Any]:
    rev, checks, guests, cost = _n(raw.get(REVENUE)), _n(raw.get(CHECKS)), _n(raw.get(GUESTS)), _n(raw.get(COST))
    out: dict[str, Any] = {}
    for m in metrics:
        if m == "revenue":
            v: Any = round(rev, 2)
        elif m == "gross":
            v = round(_n(raw.get(GROSS)), 2)
        elif m == "discount":
            v = round(_n(raw.get(DISCOUNT)), 2)
        elif m == "checks":
            v = int(checks)
        elif m == "guests":
            v = int(guests)
        elif m == "avg_check":
            v = _div(rev, checks)
        elif m == "per_guest":
            v = _div(rev, guests)
        elif m == "qty":
            v = round(_n(raw.get(QTY)), 2)
        elif m == "cost":
            v = round(cost, 2) if COST in raw else None
        elif m == "foodcost":
            v = _div(cost * 100, rev) if COST in raw else None
        elif m == "profit":
            v = round(rev - cost, 2) if COST in raw else None
        elif m == "share":
            v = _div(rev * 100, total_rev)
        elif m == "prev_revenue":
            v = round(_n(prev.get(REVENUE)), 2) if prev is not None else None
        elif m == "change":
            p = _n(prev.get(REVENUE)) if prev is not None else 0
            v = round((rev - p) / abs(p) * 100, 1) if prev is not None and p else None
        else:
            v = None
        out[m] = v
    return out


def _sum(rows: list[dict], aggs: list[str]) -> dict[str, float]:
    return {a: sum(_n(r.get(a)) for r in rows) for a in aggs}


def _label(dim: str, v: Any) -> str:
    s = "" if v is None else str(v)
    if dim == "day" and re.match(r"\d{4}-\d{2}-\d{2}", s):
        d = date.fromisoformat(s[:10])
        return f"{d.day:02d}.{d.month:02d}.{d.year} {WD_SHORT[d.weekday()]}"
    if dim == "weekday":
        return re.sub(r"^\d+\.\s*", "", s) or "—"
    if dim == "hour" and s.isdigit():
        return f"{int(s):02d}:00"
    return s or "—"


async def run_pivot(ctx: ToolContext, spec: dict[str, Any], d1: date, d2: date,
                    departments: list[str] | None = None) -> dict[str, Any]:
    """Собрать отчёт по шаблону за d1–d2. departments — переопределить рестораны шаблона."""
    spec = clean_spec(spec)
    if d1 > d2:
        raise ToolInputError("Начало периода позже конца")
    if (d2 - d1).days > 400:
        raise ToolInputError("Период больше 400 дней — разбейте на части")
    dims = spec["rows"]
    fields = [GROUPINGS[k] for k in dims]
    order_level = all(k in ORDER_LEVEL for k in dims)
    metrics = [m for m in spec["metrics"] if order_level or m not in GUEST_METRICS]
    dropped = [m for m in spec["metrics"] if m not in metrics]
    wanted = list(dict.fromkeys(a for m in metrics for a in METRICS[m][2]))
    if REVENUE not in wanted:
        wanted.append(REVENUE)                     # нужна для доли и сортировки
    aggs, missing = await _available(ctx, "SALES", wanted)
    f = spec["filters"]
    deps = resolve_departments(ctx, departments or f.get("departments"))
    filters = _dept_filter(deps)
    for k, (_, field) in FILTERS.items():
        if f.get(k):
            filters[field] = {"filterType": "IncludeValues", "values": list(f[k])}
    compare = any(m in COMPARE_METRICS for m in metrics)
    c1, c2 = compare_range(d1, d2) if compare else (None, None)
    olap = ctx.iiko.olap

    async def query(group: list[str], a: date, b: date) -> list[dict]:
        return await olap("SALES", group, aggs, a, b, filters)

    leaf = await query(fields, d1, d2)
    # итог — по ресторанам и сложить: заказ всегда в одном ресторане, так чеки и гости не задваиваются
    total_raw = _sum(await query(["Department"], d1, d2), aggs)
    sub_raw: dict[Any, dict] = {}
    if len(dims) > 1:
        sub_raw = {r.get(fields[0]): r for r in await query([fields[0]], d1, d2)}
    prev_leaf: dict[tuple, dict] = {}
    prev_sub: dict[Any, dict] = {}
    prev_total: dict[str, float] | None = None
    if compare:
        prev_total = _sum(await query(["Department"], c1, c2), aggs)
        if "day" not in dims:                       # даты в прошлом периоде другие — по строкам не сравнить
            prev_leaf = {tuple(r.get(x) for x in fields): r for r in await query(fields, c1, c2)}
            if len(dims) > 1:
                prev_sub = {r.get(fields[0]): r for r in await query([fields[0]], c1, c2)}
        elif len(dims) > 1 and dims[0] != "day":
            prev_sub = {r.get(fields[0]): r for r in await query([fields[0]], c1, c2)}
    total_rev = total_raw.get(REVENUE, 0.0)
    row_compare = compare and "day" not in dims

    def make(raw: dict, prev: dict | None, with_prev: bool) -> dict:
        return _calc(metrics, raw, total_rev, (prev or {}) if with_prev else None)

    sort = spec["sort"] if spec["sort"] in metrics else ("revenue" if "revenue" in metrics else metrics[0])

    def order(items: list[dict], dim: str) -> list[dict]:
        if dim in TIME_DIMS and not spec["sort"]:
            return sorted(items, key=lambda x: str(x["raw_key"]))
        return sorted(items, key=lambda x: (x["values"].get(sort) is None, -(x["values"].get(sort) or 0)))

    leaves = [{"keys": [r.get(x) for x in fields], "raw_key": r.get(fields[-1]),
               "values": make(r, prev_leaf.get(tuple(r.get(x) for x in fields)), row_compare)} for r in leaf]
    top = spec["top"]
    if len(dims) == 1:
        rows = order(leaves, dims[0])
        hidden = max(0, len(rows) - top) if top else 0
        groups = [{"key": None, "values": None, "rows": rows[:top] if top else rows}]
    else:
        by_first: dict[Any, list[dict]] = {}
        for x in leaves:
            x["raw_key"] = tuple(str(k) for k in x["keys"][1:])
            by_first.setdefault(x["keys"][0], []).append(x)
        groups, hidden = [], 0
        for k, items in by_first.items():
            items = order(items, dims[-1] if len(dims) == 2 else dims[1])
            if top and len(items) > top:
                hidden += len(items) - top
                items = items[:top]
            with_prev = compare and dims[0] != "day"
            groups.append({"key": k, "raw_key": k, "values": make(sub_raw.get(k, {}), prev_sub.get(k), with_prev),
                           "rows": items})
        groups = order(groups, dims[0])
    total = _calc(metrics, total_raw, total_rev, prev_total)

    # для выгрузки: плоская таблица с подытогами и итогом, колонки по-русски
    titles = [DIMENSIONS[d] for d in dims] + [METRICS[m][0] for m in metrics]
    table: list[dict[str, Any]] = []
    for g in groups:
        if g["key"] is not None:
            table.append(dict(zip(titles, [f"{_label(dims[0], g['key'])} — итого"] + [""] * (len(dims) - 1)
                                  + [g["values"][m] for m in metrics])))
        for x in g["rows"]:
            table.append(dict(zip(titles, [_label(d, k) for d, k in zip(dims, x["keys"])]
                                  + [x["values"][m] for m in metrics])))
    table.append(dict(zip(titles, ["Итого"] + [""] * (len(dims) - 1) + [total[m] for m in metrics])))

    notes = []
    if dropped:
        notes.append("Гости и «на гостя» есть только в разрезах по заказу целиком (ресторан, дата, час, официант…), "
                     "не по блюдам и оплатам — эти показатели убраны.")
    if not order_level and "checks" in metrics:
        notes.append("«Чеков» в строке — сколько чеков, где была эта позиция; в итоге — настоящее число чеков.")
    if compare and "day" in dims:
        notes.append("При разбивке по датам сравнение с прошлым периодом — только в итоге.")
    if missing:
        notes.append(f"На этом сервере iiko нет полей: {', '.join(missing)}.")
    if hidden:
        where = " в каждой группе" if len(spec.get("rows") or []) > 1 else ""
        notes.append(f"Показаны первые {plural(top, 'строка', 'строки', 'строк')}{where}, "
                     f"ещё {hidden} скрыто (настройка «Топ»).")
    result = {
        "source": "iiko OLAP: продажи (SALES), конструктор: " + " × ".join(fields),
        "отчёт": spec["name"],
        "период": f"{d1} — {d2}",
        "подразделения": deps or "все",
        "итого": {METRICS[m][0]: total[m] for m in metrics},
        "таблица": table,
        "_pivot": {
            "name": spec["name"],
            "dims": [{"key": d, "title": DIMENSIONS[d]} for d in dims],
            "metrics": [{"key": m, "title": METRICS[m][0], "kind": METRICS[m][1]} for m in metrics],
            "groups": [{"key": None if g["key"] is None else _label(dims[0], g["key"]), "values": g["values"],
                        "rows": [{"keys": [_label(d, k) for d, k in zip(dims, x["keys"])], "values": x["values"]}
                                 for x in g["rows"]]} for g in groups],
            "total": total,
            "period": [d1.isoformat(), d2.isoformat()],
            "compare": [c1.isoformat(), c2.isoformat()] if compare else None,
            "notes": notes,
        },
    }
    if compare:
        result["сравнение_с"] = f"{c1} — {c2}"
    if notes:
        result["примечание"] = " ".join(notes)
    ctx.runs.append(ToolRun("olap_report", {"шаблон": spec["name"]}, True,
                            f"{result['source']}, {result['период']}",
                            {"period": result["период"], "deps": result["подразделения"],
                             **({"compare": result["сравнение_с"]} if compare else {})}))
    return result


# ------------------------------------------------------------------ текст для Telegram
def _fmt(m: str, v: Any, cur: str) -> str:
    kind = METRICS[m][1]
    if v is None:
        return "—"
    if kind == "money":
        return money(v, cur)
    if kind == "pct":
        return pct(v)
    if kind == "change":
        return ("▲ " if v > 0 else "▼ " if v < 0 else "= ") + pct(abs(v))
    return num(v)


def _vals(metrics: list[str], values: dict, cur: str, total: bool = False) -> str:
    out = []
    for i, m in enumerate(metrics):
        if total and m == "share":
            continue                                   # в итоге доля всегда 100%
        label = SHORT.get(m, "") or ("выручка " if m == "revenue" and i else "")
        out.append(f"{label}{_fmt(m, values.get(m), cur)}")
    return " · ".join(out)


def pivot_text(result: dict[str, Any], cur: str, scope: str, today: date, max_lines: int = 40) -> str:
    p = result["_pivot"]
    d1, d2 = date.fromisoformat(p["period"][0]), date.fromisoformat(p["period"][1])
    metrics = [m["key"] for m in p["metrics"]]
    head = f"📋 {p['name']} · {scope}\n{period_name(d1, d2, today)}"
    if p.get("compare"):
        c1, c2 = date.fromisoformat(p["compare"][0]), date.fromisoformat(p["compare"][1])
        head += f" (сравнение с {period_name(c1, c2, today)})"
    lines = [head, "", "Итого: " + _vals(metrics, p["total"], cur, total=True), ""]
    shown, total_rows = 0, sum(len(g["rows"]) for g in p["groups"])
    for g in p["groups"]:
        if shown >= max_lines:
            break
        if g["key"] is not None:
            lines.append(f"▸ {g['key']} — {_vals(metrics, g['values'], cur)}")
        for i, x in enumerate(g["rows"], 1):
            if shown >= max_lines:
                break
            name = " · ".join(x["keys"][1:] if g["key"] is not None else x["keys"])
            lines.append(f"{'   •' if g['key'] is not None else f'{i}.'} {name} — {_vals(metrics, x['values'], cur)}")
            shown += 1
        if g["key"] is not None:
            lines.append("")
    if total_rows > shown:
        lines.append(f"…и ещё {total_rows - shown} строк — все в Excel-файле.")
    for n in p.get("notes") or []:
        lines.append(f"ℹ️ {n}")
    return "\n".join(lines).strip()


# ------------------------------------------------------------------ рассылка
# что можно прислать: части готового отчёта (их собирает quick.QuickAnswers) и шаблоны конструктора
PARTS: dict[str, str] = {
    "report": "📊 Полный отчёт (всё главное)",
    "summary": "💰 Выручка, чеки, средний чек",
    "forecast": "🎯 План и прогноз месяца",
    "why": "📉 Почему изменилась выручка",
    "dishes": "🍽 Топ блюд",
    "groups": "📂 Группы блюд",
    "waiters": "👤 Официанты",
    "hours": "🕐 По часам",
    "paytypes": "💳 Оплаты",
    "discounts": "🏷 Скидки",
    "cash": "💵 Кассовые смены",
    "deleted": "🗑 Удаления",
    "stock": "📦 Минус на складе",
    "on_shift": "🧑‍🍳 Кто на смене",
}
WHEN: dict[str, str] = {
    "daily": "каждый день",
    "weekdays": "по будням",
    "weekly": "раз в неделю",
    "monthly": "1-го числа",
}
WEEKDAYS_IN = ["в понедельник", "во вторник", "в среду", "в четверг", "в пятницу", "в субботу", "в воскресенье"]
CATCH_UP = timedelta(hours=3)      # бот был выключен в момент рассылки — пришлём, если прошло не больше


def _time(s: Any) -> str:
    m = re.fullmatch(r"\s*(\d{1,2})\s*[:.\-ч ]?\s*(\d{2})?\s*", str(s or ""))
    if not m:
        raise ToolInputError("Время — в виде ЧЧ:ММ, например 09:30")
    hh, mm = int(m.group(1)), int(m.group(2) or 0)
    if hh > 23 or mm > 59:
        raise ToolInputError("Время — в виде ЧЧ:ММ, например 09:30")
    return f"{hh:02d}:{mm:02d}"


def parse_time(s: Any) -> str | None:
    try:
        return _time(s)
    except ToolInputError:
        return None


def default_period(when: str) -> str:
    return {"weekly": "prev_week", "monthly": "prev_month"}.get(when, "yesterday")


def _deps_ok(t: dict) -> bool:
    """Шаблон не завязан на рестораны, недоступные тому, кто спрашивает."""
    mine = restricted_departments()
    deps = ((t.get("spec") or t).get("filters") or {}).get("departments") or []
    return mine is None or all(d in mine for d in deps)


def clean_subscription(sub: dict[str, Any], templates: dict[str, dict]) -> dict[str, Any]:
    when = sub.get("when") or "daily"
    if when not in WHEN:
        raise ToolInputError(f"Когда: {', '.join(WHEN)}")
    try:
        weekday = max(0, min(int(sub.get("weekday") or 0), 6))
    except (TypeError, ValueError):
        weekday = 0
    period = sub.get("period") or default_period(when)
    if period not in PERIODS:
        raise ToolInputError(f"Период: {', '.join(PERIODS)}")
    parts = []
    for p in dict.fromkeys(sub.get("parts") or []):
        if p in PARTS or (isinstance(p, str) and p.startswith("tpl:") and p[4:] in templates):
            parts.append(p)
    deps = [str(d) for d in sub.get("departments") or [] if str(d).strip()]
    name = re.sub(r"\s+", " ", str(sub.get("name") or "")).strip()[:60]
    return {"name": name or "Моя рассылка", "enabled": bool(sub.get("enabled", True)), "when": when,
            "weekday": weekday, "time": _time(sub.get("time") or "09:30"), "period": period, "parts": parts,
            "departments": deps, "excel": bool(sub.get("excel")), "sheets": bool(sub.get("sheets"))}


def describe_schedule(sub: dict[str, Any]) -> str:
    when = WEEKDAYS_IN[sub.get("weekday", 0)] if sub.get("when") == "weekly" else WHEN.get(sub.get("when"), "")
    return f"{when} в {sub.get('time')}, за период: {PERIODS.get(sub.get('period'), '').lower()}"


def scheduled_today(sub: dict[str, Any], day: date) -> bool:
    when = sub.get("when")
    if when == "weekdays":
        return day.weekday() < 5
    if when == "weekly":
        return day.weekday() == sub.get("weekday", 0)
    if when == "monthly":
        return day.day == 1
    return True


def due(sub: dict[str, Any], now: datetime) -> str | None:
    """Ключ отправки (дата и время), если рассылку пора прислать, иначе None. now — местное время."""
    if not sub.get("enabled") or not sub.get("parts"):
        return None
    hh, mm = map(int, sub["time"].split(":"))
    at = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if now < at or now - at > CATCH_UP or not scheduled_today(sub, now.date()):
        return None
    key = f"{now.date().isoformat()} {sub['time']}"
    return None if sub.get("last") == key else key


def next_run(sub: dict[str, Any], now: datetime) -> datetime | None:
    if not sub.get("enabled") or not sub.get("parts"):
        return None
    hh, mm = map(int, sub["time"].split(":"))
    for i in range(0, 40):
        d = now.date() + timedelta(days=i)
        at = now.replace(year=d.year, month=d.month, day=d.day, hour=hh, minute=mm, second=0, microsecond=0)
        if at >= now - timedelta(minutes=1) and scheduled_today(sub, d) and sub.get("last") != f"{d} {sub['time']}":
            return at
    return None


def when_text(at: datetime | None, now: datetime) -> str:
    if at is None:
        return "не придёт: выключена или пусто"
    if at.date() == now.date():
        day = "сегодня"
    elif at.date() == now.date() + timedelta(days=1):
        day = "завтра"
    else:
        day = f"{WD_SHORT[at.weekday()]}, {at.day} {MONTHS[at.month - 1]}"
    return f"{day} в {at:%H:%M}"


# ------------------------------------------------------------------ хранилище
BUILTIN: list[dict[str, Any]] = [
    {"id": "b_days", "name": "Выручка по дням", "rows": ["day"],
     "metrics": ["revenue", "checks", "avg_check", "guests", "foodcost"], "period": "this_month"},
    {"id": "b_rest_days", "name": "Рестораны по дням", "rows": ["department", "day"],
     "metrics": ["revenue", "checks", "avg_check", "guests"], "period": "last7"},
    {"id": "b_waiters", "name": "Официанты", "rows": ["waiter"],
     "metrics": ["revenue", "checks", "avg_check", "guests", "share", "change"], "period": "prev_week"},
    {"id": "b_hours", "name": "Выручка по часам", "rows": ["hour"],
     "metrics": ["revenue", "checks", "avg_check", "guests", "share"], "period": "last7"},
    {"id": "b_menu", "name": "Блюда по группам", "rows": ["dish_group", "dish"],
     "metrics": ["revenue", "qty", "share", "foodcost", "change"], "period": "last7", "top": 10},
    {"id": "b_waiter_dishes", "name": "Что продают официанты", "rows": ["waiter", "dish_group"],
     "metrics": ["revenue", "qty", "share"], "period": "prev_week"},
    {"id": "b_pay", "name": "Оплаты по ресторанам", "rows": ["department", "pay_type"],
     "metrics": ["revenue", "checks", "share"], "period": "yesterday"},
    {"id": "b_discounts", "name": "Скидки", "rows": ["discount_type"],
     "metrics": ["gross", "discount", "revenue", "checks"], "period": "last7"},
]
for _t in BUILTIN:
    _t.update({"builtin": True, "shared": True, "owner": None, "filters": _t.get("filters", {}),
               "sort": _t.get("sort", ""), "top": _t.get("top", 0)})


class ReportBook:
    """Шаблоны и рассылки в JSON-файле (немного записей, пишутся редко)."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.data: dict[str, Any] = {"templates": {}, "subscriptions": {}, "meta": {}}
        try:
            if self.path.exists():
                loaded = json.loads(self.path.read_text(encoding="utf-8"))
                for k in self.data:
                    self.data[k] = dict(loaded.get(k) or {})
        except Exception as e:
            log.warning("файл шаблонов %s не прочитан (%s) — начинаю с пустого", self.path, e)

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, self.path)

    # ---------- шаблоны
    def all_templates(self) -> dict[str, dict]:
        out = {t["id"]: t for t in BUILTIN}
        out.update(self.data["templates"])
        return out

    def templates(self, user: int) -> list[dict]:
        """Что видит пользователь: общие (встроенные и открытые администратором) и свои.
        Управляющему не показываются шаблоны с чужими ресторанами."""
        return [deepcopy(t) for t in self.all_templates().values()
                if (t.get("shared") or t.get("owner") == user) and _deps_ok(t)]

    def template(self, tid: str, user: int | None = None) -> dict:
        t = self.all_templates().get(tid)
        if t is None or (user is not None and not t.get("shared") and t.get("owner") != user):
            raise ToolInputError("Шаблон не найден — возможно, его удалили")
        return deepcopy(t)

    @staticmethod
    def can_edit(t: dict, user: int, admin: bool) -> bool:
        if t.get("builtin"):
            return False
        return t.get("owner") == user or (bool(t.get("shared")) and admin)

    def save_template(self, user: int, admin: bool, spec: dict, tid: str | None = None) -> dict:
        clean = clean_spec(spec)
        if tid:
            old = self.template(tid, user)
            if not self.can_edit(old, user, admin):
                raise PermissionError("Этот шаблон общий — изменить его может администратор. "
                                      "Сохраните копию, чтобы сделать свой.")
            t = {**old, **clean}
        else:
            t = {"id": "t_" + secrets.token_hex(4), "owner": user, "shared": False, **clean,
                 "created": datetime.now().isoformat(timespec="seconds")}
        if "shared" in spec:
            want = bool(spec["shared"])
            if want != bool(t.get("shared")) and not admin:
                raise PermissionError("Открыть шаблон для всех может только администратор")
            t["shared"] = want
        t["updated"] = datetime.now().isoformat(timespec="seconds")
        self.data["templates"][t["id"]] = t
        self.save()
        return deepcopy(t)

    def delete_template(self, user: int, admin: bool, tid: str) -> None:
        t = self.template(tid, user)
        if not self.can_edit(t, user, admin):
            raise PermissionError("Удалить общий шаблон может только администратор")
        self.data["templates"].pop(tid, None)
        for s in self.data["subscriptions"].values():     # из рассылок — тоже
            s["parts"] = [p for p in s.get("parts", []) if p != f"tpl:{tid}"]
        self.save()

    def template_names(self) -> list[str]:
        return [t["name"] for t in self.all_templates().values()]

    def find_template(self, name: str, user: int | None = None) -> dict | None:
        """По названию: сначала свои, потом общие (чужие личные — только без пользователя)."""
        ts = [t for t in self.all_templates().values()
              if (user is None or t.get("shared") or t.get("owner") == user) and _deps_ok(t)]
        ts.sort(key=lambda t: (t.get("owner") != user, not t.get("shared")))
        names = list(dict.fromkeys(t["name"] for t in ts))
        best, _ = resolve_name(name, names)
        if not best:
            return None
        return deepcopy(next(t for t in ts if t["name"] == best))

    # ---------- рассылки
    def subscriptions(self, user: int | None = None) -> list[dict]:
        subs = [deepcopy(s) for s in self.data["subscriptions"].values() if user is None or s.get("owner") == user]
        return sorted(subs, key=lambda s: (s.get("time", ""), s.get("id")))

    def subscription(self, sid: str, user: int | None = None) -> dict:
        s = self.data["subscriptions"].get(sid)
        if s is None or (user is not None and s.get("owner") != user):
            raise ToolInputError("Рассылка не найдена — возможно, её удалили")
        return deepcopy(s)

    def save_subscription(self, user: int, sub: dict, sid: str | None = None, chat: int | None = None) -> dict:
        old = self.subscription(sid, user) if sid else {}
        merged = {**old, **{k: v for k, v in sub.items() if k not in ("id", "owner", "chat", "last")}}
        clean = clean_subscription(merged, self.all_templates())
        mine = restricted_departments()
        if mine is not None:
            bad = [d for d in clean.get("departments") or [] if d not in mine]
            if bad:
                raise ToolInputError(f"Нет доступа к ресторанам: {', '.join(bad)}")
            for p in clean.get("parts") or []:
                t = self.all_templates().get(p[4:]) if str(p).startswith("tpl:") else None
                if t is not None and not _deps_ok(t):
                    raise ToolInputError(f"Шаблон «{t['name']}» — по ресторану, к которому нет доступа")
        s = {**old, **clean}
        if not sid:
            s.update(id="s_" + secrets.token_hex(4), owner=user, chat=chat if chat is not None else user,
                     created=datetime.now().isoformat(timespec="seconds"))
        s["updated"] = datetime.now().isoformat(timespec="seconds")
        self.data["subscriptions"][s["id"]] = s
        self.save()
        return deepcopy(s)

    def delete_subscription(self, user: int, sid: str) -> None:
        self.subscription(sid, user)
        self.data["subscriptions"].pop(sid, None)
        self.save()

    def mark_sent(self, sid: str, key: str) -> None:
        if sid in self.data["subscriptions"]:
            self.data["subscriptions"][sid]["last"] = key
            self.save()

    def migrate_daily(self, at: str, chats: list[int], now: datetime | None = None) -> bool:
        """Старая настройка DAILY_REPORT_TIME → рассылки, которые можно менять кнопками. Один раз.
        Если сегодняшнее время уже прошло — сегодня не присылаем (раньше бот после перезапуска тоже не присылал)."""
        if self.data["meta"].get("daily_migrated"):
            return False
        t = parse_time(at)
        if t:
            for chat in chats:
                if not any(s.get("owner") == chat for s in self.data["subscriptions"].values()):
                    sub = self.save_subscription(chat, {"name": "Утренний отчёт", "when": "daily", "time": t,
                                                        "period": "yesterday", "parts": ["report"]})
                    if now is not None and now.strftime("%H:%M") >= t:
                        self.data["subscriptions"][sub["id"]]["last"] = f"{now.date().isoformat()} {t}"
        self.data["meta"]["daily_migrated"] = time.time()
        self.save()
        return bool(t)
