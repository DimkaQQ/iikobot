"""Инструменты, через которые Claude получает данные из iiko.

Принцип: модель ничего не считает «в уме» и не берёт цифры из головы — все суммы, средние,
доли и сравнения считает этот код, а модель только выбирает нужный отчёт и пересказывает результат.
Ограничение по подразделениям (access.allowed_departments) применяется здесь, в коде.
"""
from __future__ import annotations

import ast
import json
import logging
import operator
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Awaitable, Callable

from .config import OrgConfig
from .iiko_client import IikoClient, IikoError

# Стандартные поля OLAP-отчёта по продажам iiko
log = logging.getLogger(__name__)

REVENUE = "DishDiscountSumInt"        # Сумма со скидкой (выручка)
GROSS = "DishSumInt"                  # Сумма без скидки
DISCOUNT = "DiscountSum"              # Сумма скидки
QTY = "DishAmountInt"                 # Количество блюд
CHECKS = "UniqOrderId.OrdersCount"    # Количество чеков (заказов)
GUESTS = "GuestNum"                   # Количество гостей
COST = "ProductCostBase.ProductCost"  # Себестоимость

GROUPINGS = {
    "dish": "DishName",
    "dish_group": "DishGroup",
    "dish_category": "DishCategory",
    "waiter": "OrderWaiter.Name",
    "cashier": "Cashier",
    "hour": "HourOpen",
    "weekday": "DayOfWeekOpen",
    "day": "OpenDate.Typed",
    "pay_type": "PayTypes",
    "order_type": "OrderType",
    "department": "Department",
    "discount_type": "OrderDiscount.Type",
}
# Группировки, где строка = заказ целиком (гости/чеки имеют смысл)
ORDER_LEVEL = {"waiter", "cashier", "hour", "weekday", "day", "order_type", "department"}

MAX_RESULT_CHARS = 40_000
FULL_KEY = "__full__"  # полные таблицы для выгрузки (модели не показываются)


@dataclass
class ToolRun:
    name: str
    args: dict[str, Any]
    ok: bool
    summary: str
    info: dict[str, Any] = field(default_factory=dict)   # период, сравнение, подразделения — для «Откуда данные»


class ResultStore:
    """Результаты запросов к iiko в разговоре — по ним строятся таблицы и графики."""
    MAX = 40

    def __init__(self) -> None:
        self.items: dict[str, dict[str, Any]] = {}
        self._n = 0

    def add(self, data: dict[str, Any]) -> str:
        self._n += 1
        rid = f"R{self._n}"
        self.items[rid] = data
        while len(self.items) > self.MAX:
            self.items.pop(next(iter(self.items)))
        return rid

    def get(self, rid: str) -> dict[str, Any]:
        if rid not in self.items:
            raise ToolInputError(f"Нет результата {rid}. Доступны: {', '.join(self.items) or 'нет'} — "
                                 "сначала запросите данные из iiko")
        return self.items[rid]


@dataclass
class Attachment:
    kind: str          # "photo" — картинка, "document" — файл (Excel)
    data: bytes
    caption: str
    filename: str = ""


@dataclass
class ToolContext:
    iiko: IikoClient
    org: OrgConfig
    store: ResultStore = field(default_factory=ResultStore)
    sheets: Any = None  # outputs.SheetsExporter
    runs: list[ToolRun] = field(default_factory=list)
    attachments: list[Attachment] = field(default_factory=list)
    links: list[str] = field(default_factory=list)
    write_guard: Any = None                      # iiko_api.WriteGuard
    new_actions: list[Any] = field(default_factory=list)


class ToolInputError(ValueError):
    pass


# ---------------------------------------------------------------- helpers
def _date(s: Any, name: str) -> date:
    try:
        return date.fromisoformat(str(s))
    except ValueError:
        raise ToolInputError(f"{name}: нужна дата в формате ГГГГ-ММ-ДД, получено {s!r}")


def _period(args: dict) -> tuple[date, date]:
    d1, d2 = _date(args.get("date_from"), "date_from"), _date(args.get("date_to"), "date_to")
    if d2 < d1:
        raise ToolInputError("date_to раньше date_from")
    if (d2 - d1).days > 400:
        raise ToolInputError("Период больше 400 дней — разбейте запрос")
    return d1, d2


def _num(v: Any) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def _r(v: float) -> float:
    return round(v, 2)


def _div(a: float, b: float) -> float | None:
    return _r(a / b) if b else None


def _pct_change(cur: float, prev: float) -> float | None:
    return _r((cur - prev) / prev * 100) if prev else None


def resolve_departments(ctx: ToolContext, requested: list[str] | None) -> list[str]:
    """Какие подразделения реально запрашивать. Пусто = без фильтра (только если доступ не ограничен)."""
    allowed = ctx.org.allowed_departments
    req = [ctx.org.canonical(d) for d in (requested or []) if d]
    if not req:
        # По умолчанию — свой ресторан; если он не задан — все разрешённые.
        return [ctx.org.restaurant] if ctx.org.restaurant else list(allowed)
    if allowed:
        bad = [d for d in req if d not in allowed]
        if bad:
            raise ToolInputError(
                f"Нет доступа к подразделениям: {', '.join(bad)}. Разрешены: {', '.join(allowed)}"
            )
    return req


def _dept_filter(depts: list[str]) -> dict[str, Any]:
    return {"Department": {"filterType": "IncludeValues", "values": depts}} if depts else {}


async def _available(ctx: ToolContext, report_type: str, wanted: list[str]) -> tuple[list[str], list[str]]:
    cols = await ctx.iiko.olap_columns(report_type)
    ok = [f for f in wanted if f in cols and cols[f].get("aggregationAllowed")]
    return ok, [f for f in wanted if f not in ok]


def _metrics(row: dict[str, Any], with_guests: bool) -> dict[str, Any]:
    rev, checks = _num(row.get(REVENUE)), _num(row.get(CHECKS))
    out: dict[str, Any] = {
        "выручка_со_скидкой": _r(rev),
        "сумма_без_скидки": _r(_num(row.get(GROSS))),
        "скидки": _r(_num(row.get(DISCOUNT))),
        "блюд_шт": _r(_num(row.get(QTY))),
        "чеков": int(checks),
        "средний_чек": _div(rev, checks),
    }
    if GROSS in row and DISCOUNT in row:
        # наценки (обслуживание и т. п.): выручка = без скидки − скидки + наценки; поле iiko IncreaseSum
        inc = rev - _num(row.get(GROSS)) + _num(row.get(DISCOUNT))
        if abs(inc) >= 1:
            out["наценки"] = _r(inc)
    if COST in row:
        cost = _num(row.get(COST))
        out["себестоимость"] = _r(cost)
        out["фудкост_%"] = _div(cost * 100, rev)
    if with_guests:
        guests = _num(row.get(GUESTS))
        out["гостей"] = int(guests)
        out["выручка_на_гостя"] = _div(rev, guests)
    return out


def _sum_rows(rows: list[dict[str, Any]], fields: list[str]) -> dict[str, float]:
    return {f: sum(_num(r.get(f)) for r in rows) for f in fields}


def _total(rows: list[dict[str, Any]], fields: list[str], order_level: bool) -> dict[str, Any]:
    """Итог по строкам. В разрезе по блюдам/группам/оплатам чек попадает в несколько строк —
    сумма «чеков» была бы завышена, поэтому чеки и средний чек в такой итог не входят."""
    m = _metrics(_sum_rows(rows, fields), order_level)
    if not order_level:
        m.pop("чеков", None)
        m.pop("средний_чек", None)
    return m


# ---------------------------------------------------------------- tools
async def get_org_structure(ctx: ToolContext, args: dict) -> dict:
    deps = await ctx.iiko.departments()
    items = [
        {k: d.get(k) for k in ("id", "parentId", "code", "name", "type") if k in d}
        for d in deps
    ]
    if not ctx.org.raw_api and ctx.org.allowed_departments:   # управляющему — только его рестораны
        mine = set(ctx.org.allowed_departments)
        items = [i for i in items if i.get("type") != "DEPARTMENT" or i.get("name") in mine]
    return {
        "source": "iiko: corporation/departments",
        "настройки_пользователя": {
            "мой_ресторан": ctx.org.restaurant,
            "сеть": ctx.org.chain_name,
            "подразделения_сети": ctx.org.chain_departments,
            "группа": ctx.org.group_name,
            "доступ_разрешён_к": ctx.org.allowed_departments or "все",
        },
        "подразделения_в_iiko": items,
    }


async def sales_summary(ctx: ToolContext, args: dict) -> dict:
    d1, d2 = _period(args)
    depts = resolve_departments(ctx, args.get("departments"))
    aggs, missing = await _available(ctx, "SALES", [REVENUE, GROSS, DISCOUNT, QTY, CHECKS, GUESTS, COST])

    async def one(a: date, b: date) -> tuple[dict, list[dict]]:
        rows = await ctx.iiko.olap("SALES", ["Department"], aggs, a, b, _dept_filter(depts))
        by_dep = [{"подразделение": r.get("Department"), **_metrics(r, True)} for r in rows]
        return _metrics(_sum_rows(rows, aggs), True), by_dep

    total, by_dep = await one(d1, d2)
    result: dict[str, Any] = {
        "source": "iiko OLAP: продажи (SALES), без удалённых заказов",
        "период": f"{d1} — {d2}",
        "подразделения": depts or "все",
        "итого": total,
        "по_подразделениям": by_dep,
    }
    if args.get("compare_previous", True):
        length = (d2 - d1).days + 1
        p2 = d1 - timedelta(days=1)
        p1 = p2 - timedelta(days=length - 1)
        prev, _ = await one(p1, p2)
        result["предыдущий_период"] = {"период": f"{p1} — {p2}", "итого": prev}
        result["изменение_%"] = {
            k: _pct_change(total[k], prev[k])
            for k in total
            if isinstance(total[k], (int, float)) and isinstance(prev.get(k), (int, float))
        }
    if missing:
        result["примечание"] = f"На этом сервере iiko нет полей: {', '.join(missing)}"
    return result


def _prev_period(d1: date, d2: date) -> tuple[date, date]:
    length = (d2 - d1).days + 1
    p2 = d1 - timedelta(days=1)
    return p2 - timedelta(days=length - 1), p2


async def sales_breakdown(ctx: ToolContext, args: dict) -> dict:
    d1, d2 = _period(args)
    depts = resolve_departments(ctx, args.get("departments"))
    by, by2 = args.get("group_by"), args.get("group_by2")
    for g in filter(None, (by, by2)):
        if g not in GROUPINGS:
            raise ToolInputError(f"group_by/group_by2 должны быть из: {', '.join(GROUPINGS)}")
    if not by:
        raise ToolInputError("Нужен group_by")
    keys = [by] + ([by2] if by2 and by2 != by else [])
    fields = [GROUPINGS[k] for k in keys]
    order_level = all(k in ORDER_LEVEL for k in keys)
    wanted = [REVENUE, GROSS, DISCOUNT, QTY, CHECKS, COST] + ([GUESTS] if order_level else [])
    aggs, missing = await _available(ctx, "SALES", wanted)
    filters = _dept_filter(depts)
    if args.get("dish_groups"):
        filters["DishGroup"] = {"filterType": "IncludeValues", "values": list(args["dish_groups"])}
    rows = await ctx.iiko.olap("SALES", fields, aggs, d1, d2, filters)

    def key(r: dict) -> tuple:
        return tuple(r.get(f) for f in fields)

    prev_rows: dict[tuple, dict] = {}
    p1 = p2 = None
    if args.get("compare_previous"):
        p1, p2 = _prev_period(d1, d2)
        prev_rows = {key(r): r for r in await ctx.iiko.olap("SALES", fields, aggs, p1, p2, filters)}

    total_rev = sum(_num(r.get(REVENUE)) for r in rows)
    items = []
    for r in rows:
        m = _metrics(r, order_level)
        m["доля_выручки_%"] = _div(_num(r.get(REVENUE)) * 100, total_rev)
        item = {k: r.get(f) for k, f in zip(keys, fields)}
        item.update(m)
        if p1:
            pr = prev_rows.get(key(r), {})
            item["выручка_прошлый_период"] = _r(_num(pr.get(REVENUE)))
            item["блюд_шт_прошлый_период"] = _r(_num(pr.get(QTY)))
            item["изменение_выручки_%"] = _pct_change(_num(r.get(REVENUE)), _num(pr.get(REVENUE)))
        items.append(item)
    if p1:  # позиции, которые продавались раньше, а сейчас — нет
        current = {key(r) for r in rows}
        for k, pr in prev_rows.items():
            if k not in current:
                items.append({**dict(zip(keys, k)), "выручка_со_скидкой": 0.0, "блюд_шт": 0.0, "чеков": 0,
                              "выручка_прошлый_период": _r(_num(pr.get(REVENUE))),
                              "блюд_шт_прошлый_период": _r(_num(pr.get(QTY))),
                              "изменение_выручки_%": -100.0})
    sort_key = {"revenue": "выручка_со_скидкой", "qty": "блюд_шт", "checks": "чеков",
                "change": "изменение_выручки_%"}.get(args.get("sort_by", "revenue"), "выручка_со_скидкой")
    if by in ("hour", "day", "weekday") and not args.get("sort_by"):
        items.sort(key=lambda x: tuple(str(x.get(k)) for k in keys))
    else:
        items.sort(key=lambda x: x.get(sort_key) if x.get(sort_key) is not None else 0,
                   reverse=not args.get("ascending", False))
    limit = max(1, min(int(args.get("limit", 30)), 300))
    result = {
        "source": f"iiko OLAP: продажи (SALES) в разрезе {' × '.join(fields)}",
        "период": f"{d1} — {d2}",
        "подразделения": depts or "все",
        "всего_строк": len(items),
        "показано_строк": min(limit, len(items)),
        "итого_по_всем_строкам": _total(rows, aggs, order_level),
        "строки": items[:limit],
        FULL_KEY: {"строки": items},
    }
    if p1:
        result["сравнение_с"] = f"{p1} — {p2}"
        result["итого_прошлый_период"] = _total(list(prev_rows.values()), aggs, order_level)
    if not order_level:
        result["примечание_чеки"] = "«Чеков» в строке — число чеков, где была эта позиция"
    if missing:
        result["примечание"] = f"На этом сервере iiko нет полей: {', '.join(missing)}"
    return result


async def menu_abc(ctx: ToolContext, args: dict) -> dict:
    """ABC-анализ меню: A — первые 80% показателя, B — следующие 15%, C — последние 5%."""
    d1, d2 = _period(args)
    depts = resolve_departments(ctx, args.get("departments"))
    aggs, missing = await _available(ctx, "SALES", [REVENUE, QTY, COST])
    filters = _dept_filter(depts)
    if args.get("dish_groups"):
        filters["DishGroup"] = {"filterType": "IncludeValues", "values": list(args["dish_groups"])}
    rows = await ctx.iiko.olap("SALES", [GROUPINGS["dish"], GROUPINGS["dish_group"]], aggs, d1, d2, filters)
    has_cost = COST in aggs
    items = []
    for r in rows:
        rev, qty = _num(r.get(REVENUE)), _num(r.get(QTY))
        it = {"блюдо": r.get("DishName"), "группа": r.get("DishGroup"), "выручка": _r(rev), "продано_шт": _r(qty)}
        if has_cost:
            cost = _num(r.get(COST))
            it["себестоимость"] = _r(cost)
            it["валовая_прибыль"] = _r(rev - cost)
            it["фудкост_%"] = _div(cost * 100, rev)
        items.append(it)

    a_lim = float(args.get("abc_a") or ctx.org.abc_a)
    b_lim = float(args.get("abc_b") or ctx.org.abc_b)
    if not 0 < a_lim < b_lim <= 100:
        raise ToolInputError("Пороги ABC: 0 < A < B ≤ 100, например 80 и 95")
    by_group = bool(args.get("by_group"))

    def classify(metric: str, label: str) -> None:
        pools: dict[Any, list] = {}
        for i in items:
            pools.setdefault(i["группа"] if by_group else None, []).append(i)
        for pool in pools.values():
            total = sum(max(i[metric], 0) for i in pool)
            acc = 0.0
            for i in sorted(pool, key=lambda x: x[metric], reverse=True):
                share = max(i[metric], 0) / total * 100 if total else 0
                i[f"доля_{metric}_%"] = _r(share)
                i[label] = "A" if acc < a_lim else "B" if acc < b_lim else "C"
                acc += share
                i[f"накопительная_доля_{metric}_%"] = _r(acc)

    classify("выручка", "ABC_выручка")
    classify("продано_шт", "ABC_количество")
    if has_cost:
        classify("валовая_прибыль", "ABC_прибыль")
    for i in items:
        i["класс"] = i["ABC_выручка"] + i["ABC_количество"] + (i.get("ABC_прибыль") or "")
    items.sort(key=lambda x: x["выручка"], reverse=True)
    counts: dict[str, int] = {}
    for i in items:
        counts[i["класс"]] = counts.get(i["класс"], 0) + 1
    limit = max(1, min(int(args.get("limit", 60)), 300))
    return {
        "source": "iiko OLAP: продажи (SALES) по блюдам, ABC-анализ",
        "период": f"{d1} — {d2}",
        "подразделения": depts or "все",
        "метод": f"Блюда сортируются по показателю, накопительная доля — сумма долей сверху вниз. "
                 f"A — пока накопительная доля до этого блюда меньше {a_lim:g}%, B — меньше {b_lim:g}%, C — остальные"
                 + (" (внутри каждой группы меню)" if by_group else "")
                 + ". Класс: буквы по выручке, количеству" + (", прибыли" if has_cost else ""),
        "пороги": {"A": a_lim, "B": b_lim},
        "блюд_по_классам": dict(sorted(counts.items())),
        "всего_блюд": len(items),
        "показано": min(limit, len(items)),
        "блюда": items[:limit],
        "худшие_CC": [i["блюдо"] for i in items if i["класс"].startswith("CC")][:40],
        FULL_KEY: {"блюда": items},
        **({"примечание": f"На этом сервере iiko нет полей: {', '.join(missing)}"} if missing else {}),
    }


async def deleted_items(ctx: ToolContext, args: dict) -> dict:
    """Удалённые блюда и заказы (со списанием и без) — для контроля персонала."""
    d1, d2 = _period(args)
    depts = resolve_departments(ctx, args.get("departments"))
    by = args.get("group_by", "waiter")
    if by not in GROUPINGS:
        raise ToolInputError(f"group_by: {', '.join(GROUPINGS)}")
    cols = await ctx.iiko.olap_columns("SALES")
    if "DeletedWithWriteoff" not in cols:
        raise ToolInputError("На этом сервере iiko нет поля DeletedWithWriteoff — удаления не посчитать")
    aggs, _ = await _available(ctx, "SALES", [GROSS, QTY])
    filters = {
        **_dept_filter(depts),
        "DeletedWithWriteoff": {"filterType": "IncludeValues",
                                "values": ["DELETED_WITH_WRITEOFF", "DELETED_WITHOUT_WRITEOFF"]},
    }
    if "OrderDeleted" in cols:
        filters["OrderDeleted"] = {"filterType": "IncludeValues", "values": ["NOT_DELETED", "DELETED"]}
    rows = await ctx.iiko.olap("SALES", [GROUPINGS[by], "DeletedWithWriteoff"], aggs, d1, d2, filters)
    items = [{by: r.get(GROUPINGS[by]), "тип_удаления": r.get("DeletedWithWriteoff"),
              "сумма": _r(_num(r.get(GROSS))), "шт": _r(_num(r.get(QTY)))} for r in rows]
    items.sort(key=lambda x: x["сумма"], reverse=True)
    return {
        "source": "iiko OLAP: продажи (SALES), только удалённые позиции",
        "период": f"{d1} — {d2}",
        "подразделения": depts or "все",
        "итого_сумма": _r(sum(i["сумма"] for i in items)),
        "итого_шт": _r(sum(i["шт"] for i in items)),
        "строки": items[:100],
        FULL_KEY: {"строки": items},
    }


# показатели рейтинга официантов: ключ → (название, поле строки). Веса — org.toml [waiter_weights]
WAITER_SCORE = {
    "revenue_per_shift": ("выручка за смену", "выручка_на_смену"),
    "avg_check": ("средний чек", "средний_чек"),
    "upsell_qty": ("допродажи, шт", "допродажи_шт"),
    "upsell_share": ("доля чеков с допродажами", "доля_чеков_с_допродажами_%"),
    "upsell_revenue": ("выручка допродаж", "допродажи_выручка"),
    "upsell_per_check": ("допродаж на чек", "допродажи_шт_на_чек"),
    "revenue": ("выручка", "выручка_со_скидкой"),
}
MIN_CHECKS_FOR_RATING = 20      # меньше чеков — в рейтинг не попадает (мало данных для сравнения)


async def _attendance_shifts(ctx: ToolContext, deps: list[dict], d1: date, d2: date) -> dict[str, int]:
    """Число явок (рабочих смен) по id сотрудника, начавшихся в периоде. Нет доступа — пусто."""
    out: dict[str, int] = {}
    for dep in deps:
        try:
            _, _, data = await ctx.iiko.call(
                "GET", f"/employees/attendance/department/{dep['id']}",
                [("from", d1.isoformat()), ("to", d2.isoformat())])
        except Exception as e:          # нет прав на явки — смены посчитаем по дням с продажами
            log.info("явки недоступны: %s", e)
            return {}
        att = data.get("attendances") if isinstance(data, dict) else None
        for a in _listify(att.get("attendance") if isinstance(att, dict) else None):
            start = _dt(a.get("dateFrom"))
            if start and d1 <= start.date() <= d2:
                out[a.get("employeeId")] = out.get(a.get("employeeId"), 0) + 1
    return out


def _upsell_filters(ctx: ToolContext, args: dict) -> list[dict]:
    """Фильтры справочника допродаж: группы и отдельные позиции (в OLAP это два запроса — «или»)."""
    groups = list(args.get("upsell_groups") or ctx.org.upsell_groups)
    dishes = list(args.get("upsell_dishes") or ctx.org.upsell_dishes)
    out = []
    if groups:
        out.append({"DishGroup": {"filterType": "IncludeValues", "values": groups}})
    if dishes:
        out.append({"DishName": {"filterType": "IncludeValues", "values": dishes}})
    return out


async def waiter_performance(ctx: ToolContext, args: dict) -> dict:
    """Эффективность официантов по фактическим продажам: смены, чеки, средний чек, допродажи по справочнику,
    кухня/бар, динамика к прошлому периоду, сравнение со средним по команде и рейтинг с весами."""
    d1, d2 = _period(args)
    depts = resolve_departments(ctx, args.get("departments"))
    waiter, wid = GROUPINGS["waiter"], "OrderWaiter.Id"
    flt = _dept_filter(depts)
    aggs, missing = await _available(ctx, "SALES", [REVENUE, QTY, CHECKS, GUESTS, DISCOUNT])
    cols = await ctx.iiko.olap_columns("SALES")
    has_id = wid in cols
    rows = await ctx.iiko.olap("SALES", [waiter] + ([wid] if has_id else []), aggs, d1, d2, flt)

    # допродажи: строки заказов с позициями из справочника (группы ИЛИ позиции), без двойного счёта
    ufl = _upsell_filters(ctx, args)
    upsell_lines: dict[tuple, dict] = {}
    if ufl:
        dims = [waiter, "UniqOrderId.Id", "DishName"] if "UniqOrderId.Id" in cols else [waiter, "DishName"]
        for f in ufl:
            for r in await ctx.iiko.olap("SALES", dims, [REVENUE, QTY], d1, d2, {**flt, **f}):
                upsell_lines[tuple(r.get(d) for d in dims)] = r
    up: dict[str, dict] = {}
    for key, r in upsell_lines.items():
        u = up.setdefault(key[0], {"rev": 0.0, "qty": 0.0, "orders": set(), "items": {}})
        u["rev"] += _num(r.get(REVENUE))
        u["qty"] += _num(r.get(QTY))
        if len(key) == 3:
            u["orders"].add(key[1])
        u["items"][key[-1]] = u["items"].get(key[-1], 0.0) + _num(r.get(QTY))

    # кухня / бар (по категории блюда или месту приготовления — настройка kitchen_bar_field)
    kb_field = ctx.org.kitchen_bar_field if ctx.org.kitchen_bar_field in cols else None
    kb: dict[str, dict[str, float]] = {}
    if kb_field:
        for r in await ctx.iiko.olap("SALES", [waiter, kb_field], [REVENUE], d1, d2, flt):
            kb.setdefault(r.get(waiter), {})[str(r.get(kb_field) or "—")] = _num(r.get(REVENUE))

    # смены: явки из iiko по id сотрудника; нет явок — дни, в которые у официанта были продажи
    deps_rec = await _allowed_department_records(ctx, args.get("departments"))
    shifts_by_id = await _attendance_shifts(ctx, deps_rec, d1, d2) if has_id else {}
    days: dict[str, int] = {}
    for r in await ctx.iiko.olap("SALES", [waiter, GROUPINGS["day"]], [REVENUE], d1, d2, flt):
        if _num(r.get(REVENUE)):
            days[r.get(waiter)] = days.get(r.get(waiter), 0) + 1

    # прошлый период — для динамики
    p1, p2 = _prev_period(d1, d2)
    prev = {r.get(waiter): r for r in await ctx.iiko.olap("SALES", [waiter], [REVENUE, CHECKS], p1, p2, flt)}

    out = []
    for r in rows:
        name = r.get(waiter)
        rev, checks, guests, qty = (_num(r.get(k)) for k in (REVENUE, CHECKS, GUESTS, QTY))
        sh = shifts_by_id.get(r.get(wid)) or days.get(name) or 0
        item: dict[str, Any] = {
            "официант": name,
            "выручка_со_скидкой": _r(rev),
            "чеков": int(checks),
            "гостей": int(guests),
            "смен": sh,
            "выручка_на_смену": _div(rev, sh),
            "чеков_на_смену": _div(checks, sh),
            "средний_чек": _div(rev, checks),
            "выручка_на_гостя": _div(rev, guests),
            "блюд_на_чек": _div(qty, checks),
            "скидки": _r(_num(r.get(DISCOUNT))),
        }
        if ufl:
            u = up.get(name, {"rev": 0.0, "qty": 0.0, "orders": set(), "items": {}})
            item["допродажи_выручка"] = _r(u["rev"])
            item["допродажи_шт"] = _r(u["qty"])
            item["допродажи_доля_выручки_%"] = _div(u["rev"] * 100, rev)
            item["допродажи_шт_на_чек"] = _div(u["qty"], checks)
            if u["orders"]:
                item["чеков_с_допродажами"] = len(u["orders"])
                item["доля_чеков_с_допродажами_%"] = _div(len(u["orders"]) * 100, checks)
            item["допродажи_на_смену"] = _div(u["rev"], sh)
            item["_up_items"] = u["items"]
        if kb_field:
            k = kb.get(name, {})
            for cat, v in sorted(k.items(), key=lambda x: -x[1])[:4]:
                item[f"выручка_{cat}"] = _r(v)
        pr = prev.get(name)
        if pr:
            item["выручка_прошлый_период"] = _r(_num(pr.get(REVENUE)))
            item["изменение_выручки_%"] = _pct_change(rev, _num(pr.get(REVENUE)))
            item["изменение_ср_чека_%"] = _pct_change(_div(rev, checks) or 0, _div(_num(pr.get(REVENUE)), _num(pr.get(CHECKS))) or 0)
        out.append(item)

    # средние по команде — на чек и на смену, а не «на человека»: нельзя сравнивать по общей выручке
    # команда — официанты с 20+ чеками: курьеры агрегаторов и случайные продажи не размывают среднее
    core = [x for x in out if x["чеков"] >= MIN_CHECKS_FOR_RATING] or out
    team_rev = sum(x["выручка_со_скидкой"] for x in core)
    team_checks = sum(x["чеков"] for x in core)
    team_shifts = sum(x["смен"] for x in core)
    team: dict[str, Any] = {"выручка_на_смену": _div(team_rev, team_shifts), "средний_чек": _div(team_rev, team_checks)}
    if ufl:
        tu_qty = sum(x.get("допродажи_шт") or 0 for x in core)
        tu_orders = sum(x.get("чеков_с_допродажами") or 0 for x in core)
        team.update({"допродажи_шт_на_чек": _div(tu_qty, team_checks),
                     "доля_чеков_с_допродажами_%": _div(tu_orders * 100, team_checks) if tu_orders else None,
                     "допродажи_на_смену": _div(sum(x.get("допродажи_выручка") or 0 for x in core), team_shifts)})
        team_items: dict[str, float] = {}
        for x in core:
            for it, q in (x.get("_up_items") or {}).items():
                team_items[it] = team_items.get(it, 0.0) + q

    # рейтинг: каждый показатель делится на лучший в команде, умножается на вес; мало чеков — вне рейтинга
    weights = {k: v for k, v in (ctx.org.waiter_weights or {}).items() if k in WAITER_SCORE} or \
        {"revenue_per_shift": 1, "avg_check": 1, "upsell_per_check": 1, "upsell_share": 1, "upsell_revenue": 1}
    rated = [x for x in out if x["чеков"] >= MIN_CHECKS_FOR_RATING]
    for k in list(weights):
        if not any(x.get(WAITER_SCORE[k][1]) for x in rated):
            weights.pop(k)                         # показателя нет в данных (например, нет справочника допов)
    wsum = sum(weights.values()) or 1
    best = {k: max((x.get(WAITER_SCORE[k][1]) or 0) for x in rated) if rated else 0 for k in weights}
    for x in rated:
        x["рейтинг_баллы"] = _r(sum(w * (x.get(WAITER_SCORE[k][1]) or 0) / best[k] for k, w in weights.items()
                                    if best[k]) / wsum * 100)
    rated.sort(key=lambda x: -x["рейтинг_баллы"])
    for i, x in enumerate(rated, 1):
        x["место"] = i

    # сильные и слабые стороны — только по фактическим продажам, относительно среднего по команде
    def vs_team(x: dict, field: str) -> float | None:
        t = team.get(field)
        return (x.get(field) or 0) / t * 100 - 100 if t else None
    labels = {"выручка_на_смену": "выручка за смену", "средний_чек": "средний чек",
              "допродажи_шт_на_чек": "допродажи на чек", "доля_чеков_с_допродажами_%": "доля чеков с допродажами",
              "допродажи_на_смену": "допродажи за смену"}
    for x in out:
        if x["чеков"] < MIN_CHECKS_FOR_RATING:
            continue
        strong, weak = [], []
        for f, title in labels.items():
            v = vs_team(x, f)
            if v is None:
                continue
            if v >= 15:
                strong.append(f"{title} на {v:.0f}% выше среднего")
            elif v <= -15:
                weak.append(f"{title} на {-v:.0f}% ниже среднего")
        x["сильные_стороны"] = strong
        x["слабые_стороны"] = weak
        if ufl and team_checks:
            mine = x.get("_up_items") or {}
            rel = []
            for it, tq in team_items.items():
                t_rate, m_rate = tq / team_checks, mine.get(it, 0.0) / x["чеков"]
                if tq >= 5:
                    rel.append((it, m_rate / t_rate if t_rate else 0, mine.get(it, 0.0)))
            x["лучше_других_продаёт"] = [f"{it} ({q:.0f} шт)" for it, k, q in sorted(rel, key=lambda t: -t[1]) if k >= 1.3][:3]
            x["почти_не_продаёт"] = [it for it, k, q in sorted(rel, key=lambda t: t[1]) if k <= 0.3][:3]
    for x in out:
        x.pop("_up_items", None)

    out.sort(key=lambda x: x["выручка_со_скидкой"], reverse=True)
    tot = _sum_rows(rows, aggs)
    result = {
        "source": "iiko OLAP: продажи (SALES) по официантам заказа; смены — явки iiko (нет явок — дни с продажами)",
        "период": f"{d1} — {d2}",
        "сравнение_с": f"{p1} — {p2}",
        "подразделения": depts or "все",
        "справочник_допродаж": {"группы": list(args.get("upsell_groups") or ctx.org.upsell_groups),
                                "позиции": list(args.get("upsell_dishes") or ctx.org.upsell_dishes)} if ufl else "не задан",
        "итого": {
            "выручка_со_скидкой": _r(tot.get(REVENUE, 0)),
            "чеков": int(tot.get(CHECKS, 0)),
            "средний_чек": _div(tot.get(REVENUE, 0), tot.get(CHECKS, 0)),
            "допродажи_выручка": _r(sum(u["rev"] for u in up.values())) if ufl else None,
        },
        "среднее_по_команде": team,
        "рейтинг": {"веса": weights, "показатели": {k: WAITER_SCORE[k][0] for k in weights},
                    "правило": f"каждый показатель / лучший в команде × вес, сумма в баллах из 100; "
                               f"меньше {MIN_CHECKS_FOR_RATING} чеков — вне рейтинга"},
        "официанты": out,
        "примечание_допродажи": "Анализ по оформленным продажам: что гостю предлагали, iiko не хранит",
    }
    if missing:
        result["примечание"] = f"На этом сервере iiko нет полей: {', '.join(missing)}"
    return result


def _month_bounds(d: date) -> tuple[date, date]:
    m1 = d.replace(day=1)
    return m1, (m1.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)


async def daily_report(ctx: ToolContext, args: dict) -> dict:
    """Ежедневный отчёт по ТЗ: по каждому ресторану и итого — выручка, план/факт, чеки, гости, средний чек,
    себестоимость, валовая прибыль, кухня/бар, категории, допродажи, сеты, возвраты; сравнение с прошлым днём,
    тем же днём прошлой недели, тем же периодом прошлого месяца и планом; главные изменения; рейтинг официантов."""
    day = _date(args.get("date"), "date") if args.get("date") else date.today() - timedelta(days=1)
    depts = resolve_departments(ctx, args.get("departments"))
    flt = _dept_filter(depts)
    aggs, _ = await _available(ctx, "SALES", [REVENUE, GROSS, DISCOUNT, QTY, CHECKS, GUESTS, COST])
    cols = await ctx.iiko.olap_columns("SALES")
    m1, m2 = _month_bounds(day)
    pm1, pm2 = _month_bounds(m1 - timedelta(days=1))
    pmd = min(pm1 + timedelta(days=day.day - 1), pm2)          # тот же период прошлого месяца: 1–N число
    periods = {"день": (day, day), "прошлый_день": (day - timedelta(days=1),) * 2,
               "неделю_назад": (day - timedelta(days=7),) * 2, "месяц": (m1, day), "прошлый_месяц": (pm1, pmd)}

    async def by_dep(a: date, b: date) -> tuple[dict, dict[str, dict]]:
        rows = await ctx.iiko.olap("SALES", ["Department"], aggs, a, b, flt)
        per = {r.get("Department"): r for r in rows}
        return _sum_rows(rows, aggs), per

    raw = {k: await by_dep(*v) for k, v in periods.items()}

    def m(row: dict | None) -> dict[str, Any]:
        x = _metrics(row or {}, True)
        if "себестоимость" in x:
            x["валовая_прибыль"] = _r(x["выручка_со_скидкой"] - x["себестоимость"])
        return x

    # кухня/бар, категории (день и неделю назад — для главных изменений), возвраты
    kb_field = ctx.org.kitchen_bar_field if ctx.org.kitchen_bar_field in cols else None
    kb: dict[str, dict[str, float]] = {}
    if kb_field:
        for r in await ctx.iiko.olap("SALES", ["Department", kb_field], [REVENUE], day, day, flt):
            kb.setdefault(r.get("Department"), {})[str(r.get(kb_field) or "—")] = _num(r.get(REVENUE))
    cat_field = "DishGroup"
    cats: dict[str, dict[str, dict[str, float]]] = {"день": {}, "неделю_назад": {}}
    for k in cats:
        a, b = periods[k]
        for r in await ctx.iiko.olap("SALES", ["Department", cat_field], [REVENUE], a, b, flt):
            dd = cats[k].setdefault(r.get("Department"), {})
            dd[str(r.get(cat_field) or "—")] = dd.get(str(r.get(cat_field) or "—"), 0.0) + _num(r.get(REVENUE))
    returns: dict[str, float] = {}
    if "DishReturnSum" in cols and cols["DishReturnSum"].get("aggregationAllowed"):
        for r in await ctx.iiko.olap("SALES", ["Department"], ["DishReturnSum"], day, day, flt):
            returns[r.get("Department")] = _num(r.get("DishReturnSum"))

    # допродажи по справочнику (группы ИЛИ позиции, без двойного счёта) и сеты
    up: dict[str, dict[str, Any]] = {}
    ufl = _upsell_filters(ctx, args)
    if ufl:
        dims = ["Department", "UniqOrderId.Id", "DishName"] if "UniqOrderId.Id" in cols else ["Department", "DishName"]
        lines: dict[tuple, dict] = {}
        for f in ufl:
            for r in await ctx.iiko.olap("SALES", dims, [REVENUE, QTY], day, day, {**flt, **f}):
                lines[tuple(r.get(d) for d in dims)] = r
        for key, r in lines.items():
            u = up.setdefault(key[0], {"rev": 0.0, "qty": 0.0, "orders": set()})
            u["rev"] += _num(r.get(REVENUE))
            u["qty"] += _num(r.get(QTY))
            if len(key) == 3:
                u["orders"].add(key[1])
    sets: dict[str, float] = {}
    if ctx.org.set_groups:
        sf = {**flt, "DishGroup": {"filterType": "IncludeValues", "values": list(ctx.org.set_groups)}}
        if "DishType" in cols:                   # шапка комбо — блюдо, состав — модификаторы
            sf["DishType"] = {"filterType": "IncludeValues", "values": ["DISH"]}
        for r in await ctx.iiko.olap("SALES", ["Department"], [QTY], day, day, sf):
            sets[r.get("Department")] = _num(r.get(QTY))

    def block(dep: str | None) -> dict[str, Any]:
        pick = (lambda k: raw[k][0]) if dep is None else (lambda k: raw[k][1].get(dep))
        names = depts if dep is None else [dep]
        cur = m(pick("день"))
        out: dict[str, Any] = {**cur}
        for k in ("прошлый_день", "неделю_назад"):
            p = m(pick(k))
            out[k] = {x: p.get(x) for x in ("выручка_со_скидкой", "чеков", "средний_чек", "гостей", "фудкост_%")}
            out[f"изменение_к_{k}_%"] = {x: _pct_change(cur.get(x) or 0, p.get(x) or 0)
                                          for x in ("выручка_со_скидкой", "чеков", "средний_чек", "гостей")}
        mt, pm = m(pick("месяц")), m(pick("прошлый_месяц"))
        out["с_начала_месяца"] = _r(mt["выручка_со_скидкой"])
        out["прошлый_месяц_тот_же_период"] = _r(pm["выручка_со_скидкой"])
        out["изменение_месяца_%"] = _pct_change(mt["выручка_со_скидкой"], pm["выручка_со_скидкой"])
        plan = ctx.org.plan_for(day.strftime("%Y-%m"), names)
        if plan:
            ndays = (m2 - m1).days + 1
            out["план_месяца"] = _r(plan)
            out["план_дня"] = _r(plan / ndays)
            out["выполнение_плана_дня_%"] = _div(cur["выручка_со_скидкой"] * ndays * 100, plan)
            out["план_на_сегодня_нарастающим"] = _r(plan * day.day / ndays)
            out["выполнение_плана_месяца_%"] = _div(mt["выручка_со_скидкой"] * 100, plan)
            out["к_плану_нарастающим"] = _r(mt["выручка_со_скидкой"] - plan * day.day / ndays)
        rev = cur["выручка_со_скидкой"]
        sel = names if dep is None else [dep]
        if kb_field:
            agg: dict[str, float] = {}
            for d in sel:
                for k, v in kb.get(d, {}).items():
                    agg[k] = agg.get(k, 0.0) + v
            out["кухня_бар"] = {k: {"выручка": _r(v), "доля_%": _div(v * 100, rev)}
                                for k, v in sorted(agg.items(), key=lambda x: -x[1])}
        now_c: dict[str, float] = {}
        was_c: dict[str, float] = {}
        for d in sel:
            for k, v in cats["день"].get(d, {}).items():
                now_c[k] = now_c.get(k, 0.0) + v
            for k, v in cats["неделю_назад"].get(d, {}).items():
                was_c[k] = was_c.get(k, 0.0) + v
        out["категории"] = [{"категория": k, "выручка": _r(v), "доля_%": _div(v * 100, rev)}
                            for k, v in sorted(now_c.items(), key=lambda x: -x[1])]
        deltas = sorted(((k, now_c.get(k, 0.0) - was_c.get(k, 0.0)) for k in set(now_c) | set(was_c)),
                        key=lambda x: x[1])
        out["главные_изменения_к_неделе_назад"] = {
            "рост": [{"категория": k, "на_сумму": _r(v)} for k, v in reversed(deltas[-3:]) if v > 0],
            "падение": [{"категория": k, "на_сумму": _r(v)} for k, v in deltas[:3] if v < 0],
        }
        if ufl:
            urev = sum(up.get(d, {}).get("rev", 0.0) for d in sel)
            uqty = sum(up.get(d, {}).get("qty", 0.0) for d in sel)
            orders = sum(len(up.get(d, {}).get("orders", ())) for d in sel)
            out["допродажи"] = {"выручка": _r(urev), "шт": _r(uqty), "доля_выручки_%": _div(urev * 100, rev)}
            if orders:
                out["допродажи"]["чеков_с_допродажами"] = orders
                out["допродажи"]["доля_чеков_%"] = _div(orders * 100, cur.get("чеков") or 0)
        if ctx.org.set_groups:
            out["сетов_шт"] = _r(sum(sets.get(d, 0.0) for d in sel))
        if returns:
            out["возвраты"] = _r(sum(returns.get(d, 0.0) for d in sel))
        return out

    total = block(None)
    per = {d: block(d) for d in depts} if len(depts) > 1 else {}
    try:
        wp = await waiter_performance(ctx, {"date_from": day.isoformat(), "date_to": day.isoformat(),
                                            "departments": depts})
        waiters = [{k: w.get(k) for k in ("официант", "место", "рейтинг_баллы", "выручка_со_скидкой", "чеков",
                                          "средний_чек", "доля_чеков_с_допродажами_%", "допродажи_выручка")}
                   for w in wp.get("официанты") or []]
    except Exception as e:
        log.info("официанты для ежедневного отчёта: %s", e)
        waiters = []
    warnings = []
    if day >= date.today():
        warnings.append("День ещё не закончился — данные неполные, это не итог.")
    for d in depts:
        if not (raw["день"][1].get(d) or {}).get(REVENUE):
            warnings.append(f"Нет продаж по «{d}» за день — проверьте, закрыта ли смена и выгружены ли данные.")
    return {
        "source": "iiko OLAP: продажи (SALES), без удалённых заказов",
        "день": day.isoformat(),
        "сравнение": {k: f"{a} — {b}" if a != b else a.isoformat() for k, (a, b) in periods.items() if k != "день"},
        "подразделения": depts,
        "итого": total,
        "по_ресторанам": per or None,
        "официанты": waiters,
        "предупреждения": warnings,
        "данные_полные": not warnings,
    }


PULSE_METRICS = {
    "выручка": "выручка со скидкой за день",
    "план_дня": "план месяца / дней в месяце",
    "выполнение_плана_дня_%": "выручка / план дня × 100",
    "с_начала_месяца": "выручка с 1-го числа по день отчёта",
    "выполнение_плана_месяца_%": "выручка с начала месяца / план месяца × 100",
    "чеков": "число чеков (заказов)",
    "средний_чек": "выручка / чеков",
    "гостей": "число гостей",
    "выручка_на_гостя": "выручка / гостей",
    "себестоимость": "себестоимость проданного",
    "фудкост_%": "себестоимость / выручка × 100",
    "валовая_прибыль": "выручка − себестоимость",
    "скидки": "сумма скидок",
    "кухня": "выручка категории «Кухня» (поле kitchen_bar_field)",
    "бар": "выручка категории «Бар»",
    "допродажи": "выручка позиций из справочника допродаж",
    "допродажи_%": "допродажи / выручка × 100",
    "чеков_с_допродажами_%": "чеков с допродажами / чеков × 100",
    "сетов": "продано сетов/комбо, шт",
    "возвраты": "сумма возвратов",
}


def pulse_values(block: dict[str, Any]) -> dict[str, Any]:
    """Плоские показатели дня для «Пульса» из блока daily_report."""
    kb = {k.casefold(): v.get("выручка") for k, v in (block.get("кухня_бар") or {}).items()}
    u = block.get("допродажи") or {}
    out = {
        "выручка": block.get("выручка_со_скидкой"), "план_дня": block.get("план_дня"),
        "выполнение_плана_дня_%": block.get("выполнение_плана_дня_%"), "с_начала_месяца": block.get("с_начала_месяца"),
        "выполнение_плана_месяца_%": block.get("выполнение_плана_месяца_%"), "чеков": block.get("чеков"),
        "средний_чек": block.get("средний_чек"), "гостей": block.get("гостей"),
        "выручка_на_гостя": block.get("выручка_на_гостя"), "себестоимость": block.get("себестоимость"),
        "фудкост_%": block.get("фудкост_%"), "валовая_прибыль": block.get("валовая_прибыль"),
        "скидки": block.get("скидки"), "кухня": kb.get("кухня"), "бар": kb.get("бар"),
        "допродажи": u.get("выручка"), "допродажи_%": u.get("доля_выручки_%"),
        "чеков_с_допродажами_%": u.get("доля_чеков_%"), "сетов": block.get("сетов_шт"), "возвраты": block.get("возвраты"),
    }
    return {k: v for k, v in out.items() if v is not None}


async def fill_pulse(ctx: ToolContext, args: dict) -> dict:
    """Заполняет Google-таблицу «Пульс» показателями закрытого дня. Неполные данные не пишутся."""
    if ctx.sheets is None:
        raise ToolInputError("Google Таблицы не подключены")
    if not ctx.org.raw_api:
        raise ToolInputError("Заполнять «Пульс» может только директор")
    if not ctx.org.pulse:
        raise ToolInputError("«Пульс» не настроен: добавьте раздел [pulse] в org.toml")
    day = _date(args.get("date"), "date") if args.get("date") else date.today() - timedelta(days=1)
    if day >= date.today():
        raise ToolInputError("День ещё не закрыт — в «Пульс» пишутся только итоговые данные")
    rep = await daily_report(ctx, {"date": day.isoformat(), "departments": args.get("departments")})
    if rep.get("предупреждения") and not args.get("force"):
        raise ToolInputError("Не записал — данные неполные: " + " ".join(rep["предупреждения"]))
    values = {"": pulse_values(rep["итого"])}
    per = rep.get("по_ресторанам") or {}
    if per:
        values.update({d: pulse_values(b) for d, b in per.items()})
    elif rep["подразделения"]:
        values[rep["подразделения"][0]] = values[""]
    res = await ctx.sheets.fill_pulse(ctx.org.pulse, day, values, dry_run=bool(args.get("dry_run")))
    return {"source": "iiko OLAP → Google Таблица «Пульс»", **res,
            "журнал": "logs/sheets_writes.log", "пробный_запуск": bool(args.get("dry_run"))}


def _quantile(vals: list[float], q: float) -> float:
    v = sorted(vals)
    if not v:
        return 0.0
    k = (len(v) - 1) * q
    lo, hi = int(k), min(int(k) + 1, len(v) - 1)
    return v[lo] + (v[hi] - v[lo]) * (k - lo)


async def month_forecast(ctx: ToolContext, args: dict) -> dict:
    """План/факт и прогноз выручки на конец месяца. Факт — закрытые дни (по вчера), сегодня — в прогнозе.
    Каждый оставшийся день оценивается по тем же дням недели за последние 6 недель:
    консервативный — 25-й процентиль, оптимистичный — 75-й, базовый — среднее медианы и двух последних недель."""
    today = _date(args.get("today"), "today") if args.get("today") else date.today()
    month = str(args.get("month") or today.strftime("%Y-%m"))
    try:
        m1 = date.fromisoformat(month + "-01")
    except ValueError:
        raise ToolInputError("month: формат ГГГГ-ММ")
    m2 = (m1.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
    depts = resolve_departments(ctx, args.get("departments"))
    if not depts:
        raise ToolInputError("Не заданы рестораны")
    last_closed = min(today - timedelta(days=1), m2)
    hist_from = min(m1, today - timedelta(days=42))
    dims = ["Department", GROUPINGS["day"]]
    rows = await ctx.iiko.olap("SALES", dims, [REVENUE], hist_from, max(last_closed, hist_from), _dept_filter(depts)) \
        if last_closed >= hist_from else []
    by_day: dict[str, dict[date, float]] = {d: {} for d in depts}
    for r in rows:
        dd = date.fromisoformat(str(r.get(GROUPINGS["day"]))[:10])
        by_day.setdefault(r.get("Department"), {})[dd] = _num(r.get(REVENUE))

    remaining = [m1 + timedelta(days=i) for i in range((m2 - m1).days + 1) if m1 + timedelta(days=i) > last_closed]
    passed = max(0, (min(last_closed, m2) - m1).days + 1) if last_closed >= m1 else 0

    def one(dep_days: dict[date, float], plan: float | None) -> dict[str, Any]:
        fact = sum(v for d, v in dep_days.items() if m1 <= d <= last_closed)
        cons = base = opt = 0.0
        for d in remaining:
            same = [dep_days.get(d - timedelta(weeks=k), 0.0) for k in range(1, 7)
                    if d - timedelta(weeks=k) <= last_closed and d - timedelta(weeks=k) >= hist_from]
            same = [v for v in same if v > 0] or [0.0]
            # для дней дальше недели — те же недели истории (смещение по 7 дней от последнего закрытого)
            cons += _quantile(same, 0.25)
            recent = same[:2]
            base += (_quantile(same, 0.5) + sum(recent) / len(recent)) / 2
            opt += _quantile(same, 0.75)
        out: dict[str, Any] = {
            "факт": _r(fact),
            "прошло_дней": passed,
            "осталось_дней": len(remaining),
            "в_среднем_за_день": _div(fact, passed),
            "прогноз": {"консервативный": _r(fact + cons), "базовый": _r(fact + base), "оптимистичный": _r(fact + opt)},
        }
        if plan:
            out["план"] = _r(plan)
            out["выполнение_%"] = _div(fact * 100, plan)
            out["прогноз_выполнения_%"] = {k: _div(v * 100, plan) for k, v in out["прогноз"].items()}
            out["отклонение_от_плана"] = {k: _r(v - plan) for k, v in out["прогноз"].items()}
            out["нужно_в_день"] = _div(max(0.0, plan - fact), len(remaining)) if remaining else None
        return out

    per = {}
    for d in depts:
        per[d] = one(by_day.get(d, {}), ctx.org.plan_for(month, [d]))
    total_days: dict[date, float] = {}
    for d in depts:
        for k, v in by_day.get(d, {}).items():
            total_days[k] = total_days.get(k, 0.0) + v
    total = one(total_days, ctx.org.plan_for(month, depts))
    # прошлый год — тот же месяц целиком, если история есть
    try:
        ly1 = m1.replace(year=m1.year - 1)
        ly2 = (ly1.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
        ly = sum(_num(r.get(REVENUE)) for r in await ctx.iiko.olap("SALES", ["Department"], [REVENUE], ly1, ly2,
                                                                     _dept_filter(depts)))
        if ly:
            total["тот_же_месяц_год_назад"] = _r(ly)
    except Exception as e:                  # истории за прошлый год может не быть — это не ошибка
        log.info("прошлый год недоступен: %s", e)
    return {
        "source": "iiko OLAP: выручка по дням; прогноз — по тем же дням недели за 6 недель",
        "месяц": month,
        "факт_по": last_closed.isoformat() if passed else "нет закрытых дней",
        "подразделения": depts,
        "итого": total,
        "по_ресторанам": per if len(depts) > 1 else None,
        "план_задан": total.get("план") is not None,
        "метод": "Факт — закрытые дни по вчера. Каждый оставшийся день (включая сегодня) — по тем же дням недели "
                 "за 6 прошлых недель: консервативный — 25-й процентиль, оптимистичный — 75-й, "
                 "базовый — среднее медианы и двух последних недель. Нужно в день = (план − факт) / осталось дней.",
    }


async def olap_report(ctx: ToolContext, args: dict) -> dict:
    d1, d2 = _period(args)
    rtype = args.get("report_type", "SALES")
    if rtype not in ("SALES", "TRANSACTIONS", "DELIVERIES"):
        raise ToolInputError("report_type: SALES, TRANSACTIONS или DELIVERIES")
    group_by = list(args.get("group_by") or [])
    aggs = list(args.get("aggregates") or [])
    if not aggs:
        raise ToolInputError("Нужно хотя бы одно поле в aggregates")
    cols = await ctx.iiko.olap_columns(rtype)
    filters: dict[str, Any] = {}
    for f, values in (args.get("include_values") or {}).items():
        if f not in cols or not cols[f].get("filteringAllowed", True):
            raise ToolInputError(f"По полю «{f}» нельзя фильтровать")
        filters[f] = {"filterType": "IncludeValues", "values": list(values)}
    depts = resolve_departments(ctx, args.get("departments") or filters.get("Department", {}).get("values"))
    if depts:
        if "Department" not in cols:
            raise ToolInputError("В этом отчёте нет поля Department — нельзя ограничить подразделения")
        filters["Department"] = {"filterType": "IncludeValues", "values": depts}
    rows = await ctx.iiko.olap(rtype, group_by, aggs, d1, d2, filters)
    if group_by:
        rows.sort(key=lambda r: _num(r.get(aggs[0])), reverse=True)
    limit = max(1, min(int(args.get("limit", 50)), 300))
    return {
        "source": f"iiko OLAP: {rtype}",
        "период": f"{d1} — {d2}",
        "подразделения": depts or "все",
        "поля": {f: cols[f].get("name", f) for f in group_by + aggs},
        "всего_строк": len(rows),
        "показано_строк": min(limit, len(rows)),
        "суммы_по_всем_строкам": {f: _r(v) for f, v in _sum_rows(rows, aggs).items()},
        "строки": rows[:limit],
        FULL_KEY: {"строки": rows},
        "внимание": "Суммы средних/процентных полей по строкам не имеют смысла",
    }


async def list_olap_fields(ctx: ToolContext, args: dict) -> dict:
    rtype = args.get("report_type", "SALES")
    q = (args.get("search") or "").lower()
    cols = await ctx.iiko.olap_columns(rtype)
    items = [
        {"поле": k, "название": v.get("name"), "тип": v.get("type"),
         "группировка": v.get("groupingAllowed"), "агрегация": v.get("aggregationAllowed")}
        for k, v in cols.items()
        if not q or q in k.lower() or q in str(v.get("name", "")).lower()
        or any(q in str(t).lower() for t in v.get("tags") or [])
    ]
    return {"source": f"iiko: olap/columns {rtype}", "всего": len(items), "поля": items[:200]}


EMPLOYEE_FIELDS = ("id", "code", "name", "firstName", "middleName", "lastName", "mainRoleCode",
                   "rolesCodes", "roleCodes", "departmentCodes", "responsibilityDepartmentCodes",
                   "preferredDepartmentCode", "hireDate", "hireDocumentNumber", "fireDate", "deleted",
                   "employee", "note")


async def list_employees(ctx: ToolContext, args: dict) -> dict:
    emps, roles, deps = await ctx.iiko.employees(), await ctx.iiko.roles(), await ctx.iiko.departments()
    role_names = {r.get("code"): r.get("name") for r in roles}
    dep_code_to_name = {d.get("code"): d.get("name") for d in deps if d.get("code")}
    allowed = set(ctx.org.allowed_departments)
    if args.get("departments"):
        allowed = set(resolve_departments(ctx, args.get("departments")))
    q = (args.get("search") or "").lower()
    role_q = (args.get("role") or "").lower()
    out = []
    for e in emps:
        if str(e.get("deleted", "false")).lower() == "true" and not args.get("include_deleted"):
            continue
        if str(e.get("supplier", "false")).lower() == "true" or str(e.get("client", "false")).lower() == "true":
            if str(e.get("employee", "true")).lower() != "true":
                continue  # контрагенты-поставщики/клиенты, не сотрудники
        item = {k: e[k] for k in EMPLOYEE_FIELDS if k in e and e[k] not in ("", None)}
        item["должность"] = role_names.get(e.get("mainRoleCode"), e.get("mainRoleCode"))
        codes = e.get("departmentCodes")
        codes = codes if isinstance(codes, list) else [codes] if codes else []
        item["подразделения"] = [dep_code_to_name.get(c, c) for c in codes]
        if allowed and item["подразделения"] and not allowed & set(item["подразделения"]):
            continue
        if q and q not in str(item.get("name", "")).lower():
            continue
        if role_q and role_q not in str(item["должность"]).lower() and role_q != str(e.get("mainRoleCode", "")).lower():
            continue
        out.append(item)
    out.sort(key=lambda x: str(x.get("name", "")))
    return {"source": "iiko: employees + employees/roles", "всего": len(out), "сотрудники": out[:300],
            FULL_KEY: {"сотрудники": out}}


async def list_products(ctx: ToolContext, args: dict) -> dict:
    prods, groups = await ctx.iiko.products(), await ctx.iiko.product_groups()
    gname = {g.get("id"): g.get("name") for g in groups}
    q = (args.get("search") or "").lower()
    g_q = (args.get("group") or "").lower()
    t_q = (args.get("type") or "").upper()
    out = []
    for p in prods:
        if p.get("deleted"):
            continue
        group = gname.get(p.get("parent"))
        if q and q not in str(p.get("name", "")).lower() and q not in str(p.get("num", "")).lower():
            continue
        if g_q and g_q not in str(group or "").lower():
            continue
        if t_q and str(p.get("type", "")).upper() != t_q:
            continue
        item = {k: p.get(k) for k in ("name", "num", "code", "type", "mainUnit", "defaultSalePrice") if p.get(k) is not None}
        item["группа"] = group
        out.append(item)
    out.sort(key=lambda x: str(x.get("name", "")))
    limit = max(1, min(int(args.get("limit", 100)), 500))
    return {"source": "iiko: номенклатура (v2/entities/products)", "всего": len(out),
            "показано": min(limit, len(out)), "товары": out[:limit], FULL_KEY: {"товары": out}}


async def store_balances(ctx: ToolContext, args: dict) -> dict:
    ts = args.get("at") or datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
    try:
        datetime.fromisoformat(ts)
    except ValueError:
        raise ToolInputError("at: формат ГГГГ-ММ-ДДTЧЧ:ММ:СС")
    bal, stores = await ctx.iiko.store_balances(ts), await ctx.iiko.stores()
    try:
        prods = await ctx.iiko.products()
    except IikoError as e:
        if "403" in str(e):
            raise ToolInputError("У пользователя iiko нет права на номенклатуру (код B_EN) — без него не видно названий "
                                 "товаров. Попросите администратора iiko выдать это право пользователю бота.") from e
        raise
    pname = {p.get("id"): p.get("name") for p in prods}
    # в настоящем iiko mainUnit — id единицы измерения; показываем только читаемое название
    punit = {p.get("id"): u for p in prods
             if (u := str(p.get("mainUnit") or "")) and not re.fullmatch(r"[0-9a-fA-F-]{32,36}", u)}
    sname = {s.get("id"): s.get("name") for s in stores}
    # Склады чужих ресторанов не показываем: склад в iiko привязан к подразделению (parentId)
    allowed_stores: set | None = None
    if ctx.org.allowed_departments or ctx.org.restaurant or args.get("departments"):
        dep_ids = {d.get("id") for d in await _allowed_department_records(ctx, args.get("departments"))}
        allowed_stores = {s.get("id") for s in stores if s.get("parentId") in dep_ids}
    q = (args.get("search") or "").lower()
    st_q = (args.get("store") or "").lower()
    out = []
    for b in bal:
        if allowed_stores is not None and b.get("store") not in allowed_stores:
            continue
        prod, store = pname.get(b.get("product"), b.get("product")), sname.get(b.get("store"), b.get("store"))
        if q and q not in str(prod).lower():
            continue
        if st_q and st_q not in str(store).lower():
            continue
        out.append({"склад": store, "товар": prod, "остаток": _r(_num(b.get("amount"))),
                    "ед": punit.get(b.get("product"), ""), "сумма": _r(_num(b.get("sum")))})
    if args.get("only_negative"):
        out = [x for x in out if x["остаток"] < 0]
    out.sort(key=lambda x: (str(x["склад"]), str(x["товар"])))
    limit = max(1, min(int(args.get("limit", 100)), 500))
    return {"source": "iiko: v2/reports/balance/stores", "на_момент": ts, "всего": len(out),
            "сумма_по_всем": _r(sum(x["сумма"] for x in out)), "показано": min(limit, len(out)),
            "остатки": out[:limit], FULL_KEY: {"остатки": out}}


_OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
        ast.Div: operator.truediv, ast.USub: operator.neg, ast.UAdd: operator.pos, ast.Pow: lambda a, b: _pow(a, b)}


def _pow(a: float, b: float) -> float:
    """Степень с ограничением: 9**9**9**9 иначе повесит сервер."""
    if abs(b) > 64 or abs(a) > 1e15:
        raise ToolInputError("Слишком большая степень")
    return float(a) ** b


_FUNCS = {"abs": abs, "round": round, "min": min, "max": max}
_SPLIT = re.compile(r";|\n|,\s+")
_NORMALIZE = str.maketrans({"−": "-", "–": "-", "×": "*", "·": "*", "÷": "/", "\u00a0": "", "\u202f": "", " ": ""})


def safe_eval(expr: str) -> float:
    def ev(n: ast.AST) -> float:
        if isinstance(n, ast.Expression):
            return ev(n.body)
        if isinstance(n, ast.Constant) and isinstance(n.value, (int, float)):
            return n.value
        if isinstance(n, ast.BinOp) and type(n.op) in _OPS:
            return _OPS[type(n.op)](ev(n.left), ev(n.right))
        if isinstance(n, ast.UnaryOp) and type(n.op) in _OPS:
            return _OPS[type(n.op)](ev(n.operand))
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in _FUNCS and not n.keywords:
            return _FUNCS[n.func.id](*(ev(a) for a in n.args))
        raise ToolInputError("Разрешены только числа, + - * / **, скобки и abs/round/min/max")
    if len(expr) > 500:
        raise ToolInputError("Слишком длинное выражение")
    s = expr.translate(_NORMALIZE).replace(",", ".")
    if s.endswith("%"):
        s = f"({s[:-1]})/100"
    try:
        return ev(ast.parse(s, mode="eval"))
    except ToolInputError:
        raise
    except (OverflowError, ZeroDivisionError, SyntaxError, ValueError) as e:
        raise ToolInputError(f"Не удалось посчитать: {e}")


def _calc_one(expr: str) -> float:
    try:
        return round(safe_eval(expr), 4)
    except ZeroDivisionError:
        raise ToolInputError(f"Деление на ноль: {expr}")
    except (SyntaxError, TypeError, ValueError):
        raise ToolInputError(f"Не удалось разобрать «{expr}». Одно выражение — одна формула; "
                             "несколько считай через expressions")


async def calculate(ctx: ToolContext, args: dict) -> dict:
    exprs = [str(e) for e in (args.get("expressions") or []) if str(e).strip()]
    if args.get("expression"):
        # несколько формул в одной строке через «;», перенос строки или «, »
        exprs = [e for e in _SPLIT.split(str(args["expression"])) if e.strip()] + exprs
    if not exprs:
        raise ToolInputError("Передай expression или expressions")
    if len(exprs) > 30:
        raise ToolInputError("Не больше 30 формул за раз")
    results = [{"выражение": e.strip(), "результат": _calc_one(e)} for e in exprs]
    if len(results) == 1:
        return results[0]
    return {"результаты": results}


async def export_to_google_sheets(ctx: ToolContext, args: dict) -> dict:
    from .outputs import result_tables
    if ctx.sheets is None or not ctx.sheets.configured:
        raise ToolInputError("Google Таблицы не настроены на этом боте — сообщи пользователю")
    ids = list(args.get("result_ids") or [])
    if not ids:
        raise ToolInputError("Укажи result_ids — какие результаты выгрузить")
    blocks = []
    for rid in ids:
        data = ctx.store.get(rid)
        blocks.append((f"{rid}: {data.get('source', '')}, {data.get('период', data.get('на_момент', ''))}",
                       result_tables(data)))
    title = str(args.get("title") or "Отчёт iiko")[:90]
    url = await ctx.sheets.export(title, blocks)
    ctx.links.append(f"📄 Google Таблица «{title}»: {url}")
    return {"готово": True, "ссылка": url, "выгружено": ids,
            "примечание": "Ссылка будет приложена к ответу автоматически"}


async def make_chart(ctx: ToolContext, args: dict) -> dict:
    from .outputs import find_table, render_chart
    data = ctx.store.get(str(args.get("result_id", "")))
    name, rows = find_table(data, args.get("table"))
    values = list(args.get("value_fields") or [])
    try:
        png = render_chart(rows, str(args.get("label_field", "")), values,
                           title=str(args.get("title") or data.get("source", "")),
                           kind=args.get("kind", "auto"), top=int(args.get("top", 15)),
                           series_names=args.get("series_names"))
    except ValueError as e:
        raise ToolInputError(str(e))
    caption = f"{args.get('title') or ''}\n{data.get('период', '')} · {', '.join(map(str, data.get('подразделения') or [])) if isinstance(data.get('подразделения'), list) else data.get('подразделения', '')}".strip()
    ctx.attachments.append(Attachment("photo", png, caption[:1000]))
    return {"готово": True, "таблица": name, "строк": len(rows),
            "примечание": "График будет отправлен пользователю вместе с ответом"}


# ---------------------------------------------------------------- явки, кассовые смены

async def _allowed_department_records(ctx: ToolContext, requested: list[str] | None) -> list[dict[str, Any]]:
    names = resolve_departments(ctx, requested)
    deps = [d for d in await ctx.iiko.departments() if d.get("type") == "DEPARTMENT"]
    if not names:
        return deps
    found = [d for d in deps if d.get("name") in names]
    missing = set(names) - {d.get("name") for d in found}
    if missing:
        raise ToolInputError(f"В iiko нет подразделений: {', '.join(missing)}. Есть: "
                             + ", ".join(str(d.get('name')) for d in deps))
    return found


def _listify(v: Any) -> list:
    return v if isinstance(v, list) else [] if v in (None, "") else [v]


def _dt(s: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(str(s)) if s else None
    except ValueError:
        return None


async def employee_attendance(ctx: ToolContext, args: dict) -> dict:
    d1, d2 = _period(args)
    deps = await _allowed_department_records(ctx, args.get("departments"))
    emps = {e.get("id"): e.get("name") for e in await ctx.iiko.employees()}
    roles = {r.get("id"): r.get("name") for r in await ctx.iiko.roles()}
    q = (args.get("employee") or "").lower()
    rows, per_emp = [], {}
    for dep in deps:
        _, _, data = await ctx.iiko.call(
            "GET", f"/employees/attendance/department/{dep['id']}",
            [("from", d1.isoformat()), ("to", d2.isoformat()), ("withPaymentDetails", "true")])
        att = data.get("attendances") if isinstance(data, dict) else None
        # пустой ответ iiko — <attendances/>, после разбора это пустая строка, а не словарь
        items = _listify(att.get("attendance") if isinstance(att, dict) else None)
        for a in items:
            name = emps.get(a.get("employeeId"), a.get("employeeId"))
            if q and q not in str(name).lower():
                continue
            start, end = _dt(a.get("dateFrom")), _dt(a.get("dateTo"))
            if start and not end:  # смена идёт: часы — по текущий момент (забытую незакрытой не считаем)
                now = datetime.now(start.tzinfo) if start.tzinfo else datetime.now()
                gone = (now - start).total_seconds() / 3600
                hours = _r(gone) if 0 <= gone <= 24 else None
            else:
                hours = _r((end - start).total_seconds() / 3600) if start and end else None
            pay = a.get("paymentDetails") or {}
            paid = _num(pay.get("regularPayedMinutes")) + _num(pay.get("overtimePayedMinutes")) if pay else 0
            money = (_num(pay.get("regularPaymentSum")) + _num(pay.get("overtimePayedSum"))
                     + _num(pay.get("otherPaymentsSum"))) if pay else 0
            rows.append({"сотрудник": name, "должность": roles.get(a.get("roleId"), a.get("roleId")),
                         "подразделение": a.get("departmentName") or dep.get("name"),
                         "начало": a.get("dateFrom"), "конец": a.get("dateTo") or (f"на смене с {start:%H:%M}" if start else "на смене (не закрыта)"),
                         "часов": hours, "тип": a.get("attendanceType"),
                         "оплачено_часов": _r(paid / 60) if pay else None,
                         "начислено": _r(money) if pay else None})
            e = per_emp.setdefault(name, {"сотрудник": name, "должность": rows[-1]["должность"],
                                          "смен": 0, "часов": 0.0, "открытых_смен": 0, "начислено": 0.0})
            e["смен"] += 1
            e["часов"] = _r(e["часов"] + (hours or 0))
            e["открытых_смен"] += 0 if end else 1
            e["начислено"] = _r(e["начислено"] + money)
    summary = sorted(per_emp.values(), key=lambda x: -x["часов"])
    return {
        "source": "iiko: employees/attendance (явки) + employees + roles",
        "период": f"{d1} — {d2}",
        "подразделения": [d.get("name") for d in deps],
        "примечание": "Явки, пересекающие период (так отдаёт iiko). Начисления — по данным iiko; у сотрудников "
                      "на окладе или по расписанию iiko их не отдаёт",
        "итого": {"сотрудников": len(summary), "смен": len(rows), "часов": _r(sum(x["часов"] for x in summary)),
                  "начислено": _r(sum(x["начислено"] for x in summary))},
        "по_сотрудникам": summary[:100],
        # открытые смены — первыми, чтобы «кто сейчас на смене» не терялся за лимитом
        "явки": sorted(sorted(rows, key=lambda x: str(x["начало"] or ""), reverse=True),
                      key=lambda x: not str(x["конец"]).startswith("на смене"))[:60],
        FULL_KEY: {"по_сотрудникам": summary, "явки": rows},
    }


async def cash_shifts(ctx: ToolContext, args: dict) -> dict:
    d1, d2 = _period(args)
    deps = await _allowed_department_records(ctx, args.get("departments"))
    emps = {e.get("id"): e.get("name") for e in await ctx.iiko.employees()}
    status = args.get("status", "ANY")
    query = [("openDateFrom", d1.isoformat()), ("openDateTo", d2.isoformat()), ("status", status)]
    query += [("departmentId", d["id"]) for d in deps]
    _, _, data = await ctx.iiko.call("GET", "/v2/cashshifts/list", query)
    items = data if isinstance(data, list) else []
    rows = []
    for x in items:
        st = x.get("sessionStatus") or x.get("sessionStaus")
        diff: float | None = _r(_num(x.get("cashDiff")))
        expected = (_num(x.get("sessionStartCash")) + _num(x.get("salesCash"))
                    + _num(x.get("payIn")) - _num(x.get("payOut")))
        # Наличные при закрытии не пересчитали (остаток 0, «расхождение» = минус вся ожидаемая наличность):
        # это не недостача. Так бывает в сетях, где смены в iiko не принимают.
        uncounted = (st != "ACCEPTED" and "cashRemain" in x and abs(_num(x.get("cashRemain"))) < 0.01
                     and diff and diff < 0 and abs(diff + expected) < 1)
        if uncounted:
            diff = None
        user = x.get("responsibleUserId") or x.get("responsibleUser")
        rows.append({
            "смена_№": x.get("sessionNumber"), "касса_№": x.get("cashRegNumber"),
            "открыта": x.get("openDate"), "закрыта": x.get("closeDate"),
            "статус": st,
            "кассир": emps.get(user, user),
            "менеджер": emps.get(x.get("managerId"), x.get("managerId")),
            "заказы_со_скидкой": _r(_num(x.get("payOrders"))),
            "наличные": _r(_num(x.get("salesCash"))), "карты": _r(_num(x.get("salesCard"))),
            "в_кредит": _r(_num(x.get("salesCredit"))),
            "за_счёт_заведения": _r(_num(x.get("sumWriteoffOrders"))),
            "внесения": _r(_num(x.get("payIn"))), "изъятия": _r(_num(x.get("payOut"))),
            "расхождение": diff, "наличные_пересчитаны": not uncounted, "id": x.get("id"),
        })
    rows.sort(key=lambda r: str(r["открыта"]))
    tot = {k: _r(sum(r[k] for r in rows)) for k in
           ("заказы_со_скидкой", "наличные", "карты", "в_кредит", "за_счёт_заведения", "внесения", "изъятия")}
    tot["расхождение"] = _r(sum(r["расхождение"] or 0 for r in rows))
    skipped = sum(1 for r in rows if r["расхождение"] is None)
    return {
        "source": "iiko: v2/cashshifts/list (кассовые смены)",
        "период": f"{d1} — {d2}",
        "подразделения": [d.get("name") for d in deps],
        # недостача и излишек отдельно: в общей сумме они гасят друг друга
        "итого": {"смен": len(rows), **tot,
                  "недостача": _r(sum(r["расхождение"] for r in rows if (r["расхождение"] or 0) < 0)),
                  "излишек": _r(sum(r["расхождение"] for r in rows if (r["расхождение"] or 0) > 0)),
                  "смен_с_расхождением": sum(1 for r in rows if r["расхождение"]),
                  "смен_без_пересчёта_наличных": skipped},
        **({"примечание": f"В {skipped} сменах наличные при закрытии не пересчитаны (остаток в iiko — 0): "
                          "расхождение по ним неизвестно и в недостачу не входит"} if skipped else {}),
        "смены": rows[:60],
        "смены_с_расхождением": [r for r in rows if r["расхождение"]][:30],
        FULL_KEY: {"смены": rows},
    }


# ---------------------------------------------------------------- любой метод iiko API

def _find_rows(obj: Any, depth: int = 0) -> list[dict] | None:
    """Самый большой список словарей внутри ответа — его можно выгрузить таблицей."""
    if isinstance(obj, list) and obj and all(isinstance(x, dict) for x in obj):
        return obj
    best = None
    if isinstance(obj, dict) and depth < 4:
        for v in obj.values():
            cand = _find_rows(v, depth + 1)
            if cand and (best is None or len(cand) > len(best)):
                best = cand
    return best


def _flat_row(d: dict, prefix: str = "") -> dict:
    out = {}
    for k, v in d.items():
        if isinstance(v, dict):
            out.update(_flat_row(v, f"{prefix}{k}."))
        elif isinstance(v, list):
            out[f"{prefix}{k}"] = json.dumps(v, ensure_ascii=False)[:300]
        else:
            out[f"{prefix}{k}"] = v
    return out


async def iiko_api_search(ctx: ToolContext, args: dict) -> dict:
    from . import iiko_api
    found = iiko_api.search(str(args.get("query", "")), include_write=args.get("include_write", True))
    return {"source": "каталог iikoServer API (официальная документация)", "найдено": len(found), "методы": found}


async def iiko_api_docs(ctx: ToolContext, args: dict) -> dict:
    from . import iiko_api
    e = iiko_api.BY_ID.get(str(args.get("endpoint_id", "")))
    if not e:
        raise ToolInputError("Нет такого endpoint_id — найди через iiko_api_search")
    try:
        text = await iiko_api.fetch_docs(e)
    except Exception as ex:
        return {"метод": iiko_api.short(e), "документация": f"не удалось загрузить статью: {ex}", "ссылка": e["doc"]}
    return {"метод": iiko_api.short(e), "ссылка": e["doc"], "документация": text}


async def _department_scope(ctx: ToolContext) -> tuple[set[str], set[str], set[str]]:
    """(UUID, коды, названия) разрешённых подразделений; пустые множества = без ограничений."""
    allowed = set(ctx.org.allowed_departments)
    if not allowed:
        return set(), set(), set()
    deps = await ctx.iiko.departments()
    ok = [d for d in deps if d.get("name") in allowed]
    return {d.get("id") for d in ok}, {str(d.get("code")) for d in ok if d.get("code")}, allowed


async def iiko_api_call(ctx: ToolContext, args: dict) -> dict:
    from . import iiko_api
    if not ctx.org.raw_api:
        raise ToolInputError("Прямые запросы к API iiko доступны только директору. Ответь по готовым "
                             "инструментам (продажи, касса, явки, склад, OLAP) — они ограничены ресторанами "
                             "пользователя.")
    e = iiko_api.BY_ID.get(str(args.get("endpoint_id", "")))
    if not e:
        raise ToolInputError("Нет такого endpoint_id — вызывать можно только методы из документации "
                             "(найди через iiko_api_search)")
    path_params = dict(args.get("path_params") or {})
    try:
        path = iiko_api.build_path(e, path_params)
    except ValueError as ex:
        raise ToolInputError(str(ex))
    query: list[tuple[str, str]] = []
    for k, v in (args.get("query") or {}).items():
        for item in (v if isinstance(v, list) else [v]):
            query.append((str(k), "true" if item is True else "false" if item is False else str(item)))
    body = args.get("body")
    body_format = args.get("body_format", "json")

    # --- ограничение по подразделениям (если задано в org.toml)
    ids, codes, names = await _department_scope(ctx)
    if ids:
        for k, v in path_params.items():
            kl = k.lower()
            if kl.startswith("department") and (("code" in kl and str(v) not in codes)
                                                 or ("code" not in kl and str(v) not in ids)):
                raise ToolInputError(f"Нет доступа к подразделению {v}")
        dep_q = [v for k, v in query if k in ("departmentId", "department", "departments", "departmentIds")]
        if any(v not in ids for v in dep_q):
            raise ToolInputError("В запросе подразделение, к которому нет доступа")
        if not dep_q and any(p.startswith("departmentId ") or p.startswith("departmentId|") or p.startswith("department |")
                             for p in e["params"]):
            key = "departmentId" if any(p.startswith("departmentId") for p in e["params"]) else "department"
            query += [(key, i) for i in sorted(ids)]
        if isinstance(body, dict) and "reportType" in body:  # OLAP через общий метод
            f = body.setdefault("filters", {})
            dep = f.get("Department", {}).get("values")
            if dep and set(dep) - names:
                raise ToolInputError("В фильтре OLAP подразделение, к которому нет доступа")
            f["Department"] = {"filterType": "IncludeValues", "values": dep or sorted(names)}

    # --- запись: только с подтверждением пользователя
    if e["write"]:
        guard = ctx.write_guard
        if guard is None or not guard.enabled:
            raise ToolInputError("Изменение данных в iiko отключено (IIKO_ALLOW_WRITE=false). "
                                 "Скажи пользователю, что бот сейчас работает только на чтение.")
        desc = str(args.get("description") or "").strip()
        if len(desc) < 10:
            raise ToolInputError("Для изменения данных нужен description — понятное пользователю описание, "
                                 "что именно будет сделано")
        a = guard.add(endpoint_id=e["id"], method=e["method"], path=path, query=query, body=body,
                      body_format=body_format, description=desc)
        ctx.new_actions.append(a)
        return {"статус": "ОЖИДАЕТ ПОДТВЕРЖДЕНИЯ", "action_id": a.action_id,
                "примечание": "Пользователю будет показана кнопка «Выполнить». Ничего ещё не изменено. "
                              "Не утверждай, что действие выполнено."}

    status, ctype, data = await ctx.iiko.call(e["method"], path, query, body, body_format)
    rows = _find_rows(data)
    result: dict[str, Any] = {"source": f"iiko API: {e['method']} {e['path']} — {e['title']}",
                              "http_status": status}
    for k, v in query:
        if k in ("from", "to", "dateFrom", "dateTo", "openDateFrom", "openDateTo"):
            result.setdefault("параметры_периода", {})[k] = v
    if rows is not None:
        flat = [_flat_row(r) for r in rows]
        result["всего_строк"] = len(flat)
        result["строки"] = flat[: int(args.get("limit", 80))]
        result[FULL_KEY] = {"строки": flat}
    else:
        result["ответ"] = data
    return result


# ---------------------------------------------------------------- schemas
_PERIOD = {
    "date_from": {"type": "string", "description": "Начало периода, ГГГГ-ММ-ДД (включительно)"},
    "date_to": {"type": "string", "description": "Конец периода, ГГГГ-ММ-ДД (включительно)"},
}
_DEPTS = {"departments": {
    "type": "array", "items": {"type": "string"},
    "description": "Названия подразделений как в iiko. Не указывать = по умолчанию (см. системные инструкции).",
}}

TOOL_SPECS: list[tuple[dict, Callable[[ToolContext, dict], Awaitable[dict]]]] = [
    ({
        "name": "get_org_structure",
        "description": "Список подразделений (ресторанов, юрлиц, складов) из iiko и настройки пользователя: его ресторан, сеть, группа. Вызывай, когда нужно точное название подразделения.",
        "input_schema": {"type": "object", "properties": {}},
    }, get_org_structure),
    ({
        "name": "sales_summary",
        "description": "Итоги продаж за период: выручка со скидкой и без, скидки, чеки, гости, средний чек, выручка на гостя, блюд, себестоимость/фудкост — итого и по каждому подразделению, плюс сравнение с предыдущим периодом такой же длины. Основа для ежедневного/недельного отчёта руководителю.",
        "input_schema": {"type": "object", "properties": {
            **_PERIOD, **_DEPTS,
            "compare_previous": {"type": "boolean", "description": "Сравнить с предыдущим периодом той же длины (по умолчанию да)"},
        }, "required": ["date_from", "date_to"]},
    }, sales_summary),
    ({
        "name": "sales_breakdown",
        "description": "Продажи за период в разрезе (можно двух уровней: group_by и group_by2, например waiter × dish_group или department × dish_category). Разрезы: dish, dish_group, dish_category, waiter, cashier, hour, weekday, day, pay_type, order_type, department, discount_type. Строки с выручкой, количеством, чеками, долей выручки и итог. compare_previous=true добавляет к каждой строке прошлый период такой же длины и изменение % (рост/падение блюд, официантов и т.д.).",
        "input_schema": {"type": "object", "properties": {
            **_PERIOD, **_DEPTS,
            "group_by": {"type": "string", "enum": list(GROUPINGS)},
            "group_by2": {"type": "string", "enum": list(GROUPINGS)},
            "dish_groups": {"type": "array", "items": {"type": "string"}, "description": "Фильтр по группам блюд (как в iiko)"},
            "compare_previous": {"type": "boolean"},
            "sort_by": {"type": "string", "enum": ["revenue", "qty", "checks", "change"]},
            "ascending": {"type": "boolean", "description": "true = сначала худшие (антитоп)"},
            "limit": {"type": "integer", "description": "Сколько строк вернуть (по умолчанию 30)"},
        }, "required": ["date_from", "date_to", "group_by"]},
    }, sales_breakdown),
    ({
        "name": "waiter_performance",
        "description": "Эффективность официантов за период: выручка, чеки, гости, средний чек, выручка на гостя, блюд на чек, скидки и допродажи (выручка, штуки, доля и штук на чек по группам допродаж из настроек или переданным).",
        "input_schema": {"type": "object", "properties": {
            **_PERIOD, **_DEPTS,
            "upsell_groups": {"type": "array", "items": {"type": "string"}, "description": "Группы блюд, считать допродажами (по умолчанию из настроек)"},
        }, "required": ["date_from", "date_to"]},
    }, waiter_performance),
    ({
        "name": "daily_report",
        "description": "Ежедневный отчёт за один день по каждому ресторану и итого: выручка, план/факт и % плана (дня и с начала месяца), чеки, средний чек, гости, себестоимость и валовая прибыль, кухня/бар, категории, допродажи, сеты, возвраты; сравнение с прошлым днём, тем же днём прошлой недели, тем же периодом прошлого месяца; главные изменения; рейтинг официантов.",
        "input_schema": {"type": "object", "properties": {
            **_DEPTS,
            "date": {"type": "string", "description": "День ГГГГ-ММ-ДД, по умолчанию вчера"},
        }},
    }, daily_report),
    ({
        "name": "fill_pulse",
        "description": "Заполнить Google-таблицу «Пульс» показателями закрытого дня (по ресторанам и итого) по карте из настроек [pulse]. Формулы и оформление не трогает, каждое изменение пишет в журнал. Неполные данные не записывает. dry_run — показать, что будет записано, без записи.",
        "input_schema": {"type": "object", "properties": {
            **_DEPTS,
            "date": {"type": "string", "description": "День ГГГГ-ММ-ДД, по умолчанию вчера"},
            "dry_run": {"type": "boolean"},
        }},
    }, fill_pulse),
    ({
        "name": "month_forecast",
        "description": "План/факт и прогноз выручки на конец месяца: факт с начала месяца, % плана, три сценария прогноза (консервативный/базовый/оптимистичный), перевыполнение/недовыполнение, сколько нужно в среднем в день до плана. План берётся из настроек.",
        "input_schema": {"type": "object", "properties": {
            **_DEPTS,
            "month": {"type": "string", "description": "Месяц ГГГГ-ММ, по умолчанию текущий"},
        }},
    }, month_forecast),
    ({
        "name": "olap_report",
        "description": "Произвольный OLAP-отчёт iiko (как в iikoOffice): SALES (продажи), TRANSACTIONS (проводки: списания, закупки, инвентаризации, движение по складам), DELIVERIES (доставка). Имена полей бери ТОЛЬКО из list_olap_fields. Используй, когда готовых инструментов не хватает.",
        "input_schema": {"type": "object", "properties": {
            **_PERIOD, **_DEPTS,
            "report_type": {"type": "string", "enum": ["SALES", "TRANSACTIONS", "DELIVERIES"]},
            "group_by": {"type": "array", "items": {"type": "string"}, "description": "Поля группировки"},
            "aggregates": {"type": "array", "items": {"type": "string"}, "description": "Поля-показатели"},
            "include_values": {"type": "object", "additionalProperties": {"type": "array", "items": {"type": "string"}},
                               "description": "Фильтры: поле -> список допустимых значений"},
            "limit": {"type": "integer"},
        }, "required": ["date_from", "date_to", "report_type", "aggregates"]},
    }, olap_report),
    ({
        "name": "list_olap_fields",
        "description": "Список полей OLAP-отчёта на этом сервере iiko (код поля, название, можно ли группировать/агрегировать). Поиск по коду, названию или тегу.",
        "input_schema": {"type": "object", "properties": {
            "report_type": {"type": "string", "enum": ["SALES", "TRANSACTIONS", "DELIVERIES"]},
            "search": {"type": "string"},
        }, "required": ["report_type"]},
    }, list_olap_fields),
    ({
        "name": "list_employees",
        "description": "Сотрудники из iiko: ФИО, табельный код, должность, подразделения, даты приёма/увольнения. Фильтр по имени и должности.",
        "input_schema": {"type": "object", "properties": {
            "search": {"type": "string", "description": "Часть ФИО"},
            "role": {"type": "string", "description": "Часть названия или код должности"},
            "include_deleted": {"type": "boolean", "description": "Включить уволенных/удалённых"},
            **_DEPTS,
        }},
    }, list_employees),
    ({
        "name": "list_products",
        "description": "Номенклатура iiko: блюда, товары, заготовки, модификаторы, услуги — название, артикул, тип, группа, цена продажи по умолчанию.",
        "input_schema": {"type": "object", "properties": {
            "search": {"type": "string", "description": "Часть названия или артикул"},
            "group": {"type": "string", "description": "Часть названия группы"},
            "type": {"type": "string", "enum": ["DISH", "GOODS", "PREPARED", "MODIFIER", "SERVICE", "OUTER"]},
            "limit": {"type": "integer"},
        }},
    }, list_products),
    ({
        "name": "store_balances",
        "description": "Остатки товаров на складах ресторана на момент времени (количество и сумма). Можно отфильтровать склад, товар, только отрицательные остатки.",
        "input_schema": {"type": "object", "properties": {
            **_DEPTS,
            "at": {"type": "string", "description": "Момент, ГГГГ-ММ-ДДTЧЧ:ММ:СС. По умолчанию — сейчас"},
            "store": {"type": "string"}, "search": {"type": "string"},
            "only_negative": {"type": "boolean"}, "limit": {"type": "integer"},
        }},
    }, store_balances),
    ({
        "name": "menu_abc",
        "description": "ABC-анализ меню за период (с накопительной долей, настраиваемыми порогами, по группам): классы A/B/C по выручке, количеству и валовой прибыли (если в iiko есть себестоимость), фудкост по блюдам, список худших позиций. Для вопросов «что убрать из меню», «какие блюда тянут выручку».",
        "input_schema": {"type": "object", "properties": {
            **_PERIOD, **_DEPTS,
            "dish_groups": {"type": "array", "items": {"type": "string"}},
            "limit": {"type": "integer"},
            "abc_a": {"type": "number", "description": "Порог A в % (по умолчанию из настроек, обычно 80)"},
            "abc_b": {"type": "number", "description": "Порог B в % (по умолчанию из настроек, обычно 95)"},
            "by_group": {"type": "boolean", "description": "Считать ABC внутри каждой группы (категории) меню"},
        }, "required": ["date_from", "date_to"]},
    }, menu_abc),
    ({
        "name": "deleted_items",
        "description": "Удалённые после заказа блюда (со списанием и без) — суммы и количество в разрезе официанта, кассира, блюда и т.д. Для контроля злоупотреблений.",
        "input_schema": {"type": "object", "properties": {
            **_PERIOD, **_DEPTS,
            "group_by": {"type": "string", "enum": list(GROUPINGS)},
        }, "required": ["date_from", "date_to"]},
    }, deleted_items),
    ({
        "name": "export_to_google_sheets",
        "description": "Выгружает в Google Таблицу результаты ранее выполненных запросов (по их result_id) — полностью, со всеми строками. Цифры берутся прямо из iiko, не из твоего текста. Используй, когда пользователь просит таблицу/отчёт в Google, или для больших списков.",
        "input_schema": {"type": "object", "properties": {
            "result_ids": {"type": "array", "items": {"type": "string"}, "description": "Например [\"R1\", \"R3\"]"},
            "title": {"type": "string", "description": "Название отчёта"},
        }, "required": ["result_ids", "title"]},
    }, export_to_google_sheets),
    ({
        "name": "make_chart",
        "description": "Рисует график по результату запроса (result_id) и отправляет пользователю картинкой. label_field — поле подписей (например dish, waiter, day, hour), value_fields — 1 или 2 числовых поля одного масштаба (например выручка_со_скидкой и выручка_прошлый_период). Названия полей бери из строк результата.",
        "input_schema": {"type": "object", "properties": {
            "result_id": {"type": "string"},
            "table": {"type": "string", "description": "Имя таблицы в результате (по умолчанию самая большая)"},
            "label_field": {"type": "string"},
            "value_fields": {"type": "array", "items": {"type": "string"}},
            "series_names": {"type": "array", "items": {"type": "string"}, "description": "Подписи серий в легенде"},
            "kind": {"type": "string", "enum": ["auto", "bar", "line"]},
            "title": {"type": "string"},
            "top": {"type": "integer", "description": "Сколько строк показать для столбцов (по умолчанию 15)"},
        }, "required": ["result_id", "label_field", "value_fields", "title"]},
    }, make_chart),
    ({
        "name": "employee_attendance",
        "description": "Явки сотрудников за период (кто, когда пришёл/ушёл, часы, открытые смены, начисления по явкам) — итог по каждому сотруднику и список явок. Для вопросов «кто сколько отработал», «кто сейчас на смене», «табель».",
        "input_schema": {"type": "object", "properties": {
            **_PERIOD, **_DEPTS,
            "employee": {"type": "string", "description": "Часть ФИО, чтобы показать одного сотрудника"},
        }, "required": ["date_from", "date_to"]},
    }, employee_attendance),
    ({
        "name": "cash_shifts",
        "description": "Кассовые смены за период: номер, касса, кассир, менеджер, суммы заказов, наличные/карты/кредит, за счёт заведения, внесения, изъятия, расхождение, статус (открыта/закрыта/принята). Итоги и смены с расхождениями.",
        "input_schema": {"type": "object", "properties": {
            **_PERIOD, **_DEPTS,
            "status": {"type": "string", "enum": ["ANY", "OPEN", "CLOSED", "ACCEPTED", "UNACCEPTED", "HASWARNINGS"]},
        }, "required": ["date_from", "date_to"]},
    }, cash_shifts),
    ({
        "name": "iiko_api_search",
        "description": "Поиск по каталогу ВСЕХ методов iikoServer API из официальной документации iiko (188 методов: сотрудники, явки, смены, оклады, бригады, кассовые смены, изъятия, ведомости, накладные, списания, перемещения, инвентаризации, техкарты, номенклатура, приказы и цены, ценовые категории, поставщики и прайс-листы, остатки и балансы, отчёты по складу/выручке/доставке, преднастроенные OLAP, события, EDI, лицензии). Возвращает endpoint_id, путь, параметры. Используй, когда готовых инструментов не хватает.",
        "input_schema": {"type": "object", "properties": {
            "query": {"type": "string", "description": "Что ищем, по-русски или по пути: «прайс-лист поставщика», «техкарта», «writeoff»"},
            "include_write": {"type": "boolean", "description": "Показывать методы, меняющие данные (по умолчанию да)"},
        }, "required": ["query"]},
    }, iiko_api_search),
    ({
        "name": "iiko_api_docs",
        "description": "Официальная документация iiko по конкретному методу (параметры, формат тела, примеры). Читай перед вызовом незнакомого метода и всегда перед изменением данных.",
        "input_schema": {"type": "object", "properties": {
            "endpoint_id": {"type": "string"},
        }, "required": ["endpoint_id"]},
    }, iiko_api_docs),
    ({
        "name": "iiko_api_call",
        "description": "Вызов любого метода iikoServer API из каталога (по endpoint_id из iiko_api_search). Чтение выполняется сразу; ответ сохраняется с result_id (можно выгрузить в таблицу/график). Методы, меняющие данные, НЕ выполняются сразу: пользователю показывается кнопка подтверждения — обязательно передай description. Даты в query — в формате, указанном в параметрах метода.",
        "input_schema": {"type": "object", "properties": {
            "endpoint_id": {"type": "string"},
            "path_params": {"type": "object", "description": "Значения для {…} в пути, например {\"employeeUUID\": \"…\"}"},
            "query": {"type": "object", "description": "Параметры запроса; список значений = повтор параметра"},
            "body": {"description": "Тело запроса: объект/массив для JSON, строка для XML, объект для form"},
            "body_format": {"type": "string", "enum": ["json", "xml", "form"]},
            "description": {"type": "string", "description": "Для изменения данных: что именно будет сделано, по-человечески"},
            "limit": {"type": "integer", "description": "Сколько строк показать (по умолчанию 80; в таблицу выгружается всё)"},
        }, "required": ["endpoint_id"]},
    }, iiko_api_call),
    ({
        "name": "calculate",
        "description": "Калькулятор. Любую арифметику (разницы, доли, проценты, суммы нескольких чисел) делай только через него, подставляя числа из ответов iiko. Несколько формул — одним вызовом через expressions.",
        "input_schema": {"type": "object", "properties": {
            "expression": {"type": "string", "description": "Одна формула, например (125000-98000)/98000*100"},
            "expressions": {"type": "array", "items": {"type": "string"},
                            "description": "Несколько формул сразу, например [\"291820-334099\", \"(99-118)/118*100\"]"},
        }},
    }, calculate),
]

TOOLS = [spec for spec, _ in TOOL_SPECS]
_HANDLERS = {spec["name"]: fn for spec, fn in TOOL_SPECS}
DATA_TOOLS = {n for n in _HANDLERS if n not in ("calculate", "export_to_google_sheets", "make_chart",
                                                "iiko_api_search", "iiko_api_docs")}


READ_TOOLS_FOR_WEB = ("get_org_structure", "sales_summary", "sales_breakdown", "waiter_performance", "menu_abc",
                      "deleted_items", "employee_attendance", "cash_shifts", "store_balances", "list_employees",
                      "list_products", "olap_report", "list_olap_fields")


async def call_tool(ctx: ToolContext, name: str, args: dict) -> dict:
    """Тот же инструмент, что у бота, но результат целиком (для веб-приложения). Ошибки — исключением.
    Результат сохраняется в ctx.store под result_id — из него потом строятся выгрузки."""
    fn = _HANDLERS.get(name)
    if fn is None:
        raise ToolInputError(f"Неизвестный инструмент {name}")
    try:
        data = await fn(ctx, dict(args or {}))
    except Exception as e:
        ctx.runs.append(ToolRun(name, args, False, str(e)))
        raise
    full = data.pop(FULL_KEY, None) or {}
    data.update(full)  # полные таблицы вместо обрезанных
    data["result_id"] = ctx.store.add(dict(data))
    summary, info = _run_info(name, data)
    ctx.runs.append(ToolRun(name, args, True, summary, info))
    return data


def _run_info(name: str, data: Any) -> tuple[str, dict[str, Any]]:
    """Краткое описание запроса и его параметры (период, сравнение, рестораны) — для «Откуда данные»."""
    summary = data.get("source", name) if isinstance(data, dict) else name
    info: dict[str, Any] = {}
    if isinstance(data, dict):
        if "период" in data:
            summary += f", {data['период']}"
            info["period"] = data["период"]
        prev = data.get("предыдущий_период")
        compare = prev.get("период") if isinstance(prev, dict) else data.get("сравнение_с")
        if compare:
            info["compare"] = compare
        if data.get("подразделения"):
            info["deps"] = data["подразделения"]
        if data.get("на_момент"):
            info["at"] = data["на_момент"]
        if name == "calculate":
            calcs = data.get("результаты") or [data]
            info["calcs"] = [(c["выражение"], c["результат"]) for c in calcs]
    return summary, info


async def run_tool(ctx: ToolContext, name: str, args: dict) -> tuple[str, bool]:
    """Выполняет инструмент. Возвращает (текст результата для модели, is_error)."""
    fn = _HANDLERS.get(name)
    if fn is None:
        return f"Неизвестный инструмент {name}", True
    args = dict(args or {})          # инструмент может дописать в свою копию; в журнале — то, что просила модель
    try:
        data = await fn(ctx, dict(args))
    except (ToolInputError, IikoError) as e:
        ctx.runs.append(ToolRun(name, args, False, str(e)))
        return f"ОШИБКА: {e}", True
    except Exception as e:  # сеть, неожиданный формат ответа
        ctx.runs.append(ToolRun(name, args, False, f"{type(e).__name__}: {e}"))
        return f"ОШИБКА: {type(e).__name__}: {e}", True
    full = data.pop(FULL_KEY, None) if isinstance(data, dict) else None
    if name in DATA_TOOLS and isinstance(data, dict) and "source" in data:
        stored = {**data, **(full or {})}
        rid = ctx.store.add(stored)
        data = {"result_id": rid, **data}
    text = json.dumps(data, ensure_ascii=False, default=str)
    if len(text) > MAX_RESULT_CHARS:
        text = text[:MAX_RESULT_CHARS] + ' …[ОБРЕЗАНО: полные данные доступны для выгрузки по result_id; уточни фильтр или уменьши limit]'
    summary, info = _run_info(name, data)
    ctx.runs.append(ToolRun(name, args, True, summary, info))
    return text, False
