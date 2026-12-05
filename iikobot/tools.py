"""Инструменты, через которые Claude получает данные из iiko.

Принцип: модель ничего не считает «в уме» и не берёт цифры из головы — все суммы, средние,
доли и сравнения считает этот код, а модель только выбирает нужный отчёт и пересказывает результат.
Ограничение по подразделениям (access.allowed_departments) применяется здесь, в коде.
"""
from __future__ import annotations

import ast
import json
import operator
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Awaitable, Callable

from .config import OrgConfig
from .iiko_client import IikoClient, IikoError

# Стандартные поля OLAP-отчёта по продажам iiko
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


@dataclass
class ToolRun:
    name: str
    args: dict[str, Any]
    ok: bool
    summary: str


@dataclass
class ToolContext:
    iiko: IikoClient
    org: OrgConfig
    runs: list[ToolRun] = field(default_factory=list)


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
    req = [d for d in (requested or []) if d]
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


# ---------------------------------------------------------------- tools
async def get_org_structure(ctx: ToolContext, args: dict) -> dict:
    deps = await ctx.iiko.departments()
    items = [
        {k: d.get(k) for k in ("id", "parentId", "code", "name", "type") if k in d}
        for d in deps
    ]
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


async def sales_breakdown(ctx: ToolContext, args: dict) -> dict:
    d1, d2 = _period(args)
    depts = resolve_departments(ctx, args.get("departments"))
    by = args.get("group_by")
    if by not in GROUPINGS:
        raise ToolInputError(f"group_by должен быть одним из: {', '.join(GROUPINGS)}")
    field_name = GROUPINGS[by]
    order_level = by in ORDER_LEVEL
    wanted = [REVENUE, GROSS, DISCOUNT, QTY, CHECKS, COST] + ([GUESTS] if order_level else [])
    aggs, missing = await _available(ctx, "SALES", wanted)
    filters = _dept_filter(depts)
    if args.get("dish_groups"):
        filters["DishGroup"] = {"filterType": "IncludeValues", "values": list(args["dish_groups"])}
    rows = await ctx.iiko.olap("SALES", [field_name], aggs, d1, d2, filters)

    total_rev = sum(_num(r.get(REVENUE)) for r in rows)
    items = []
    for r in rows:
        m = _metrics(r, order_level)
        m["доля_выручки_%"] = _div(_num(r.get(REVENUE)) * 100, total_rev)
        items.append({by: r.get(field_name), **m})
    sort_key = {"revenue": "выручка_со_скидкой", "qty": "блюд_шт", "checks": "чеков"}.get(
        args.get("sort_by", "revenue"), "выручка_со_скидкой")
    if by in ("hour", "day", "weekday"):
        items.sort(key=lambda x: str(x[by]))
    else:
        items.sort(key=lambda x: x[sort_key] or 0, reverse=not args.get("ascending", False))
    limit = max(1, min(int(args.get("limit", 30)), 300))
    result = {
        "source": f"iiko OLAP: продажи (SALES) в разрезе {field_name}",
        "период": f"{d1} — {d2}",
        "подразделения": depts or "все",
        "всего_строк": len(items),
        "показано_строк": min(limit, len(items)),
        "итого_по_всем_строкам": _metrics(_sum_rows(rows, aggs), order_level),
        "строки": items[:limit],
    }
    if not order_level:
        result["примечание_чеки"] = "«чеков» в строке = число чеков, где была эта позиция"
    if missing:
        result["примечание"] = f"На этом сервере iiko нет полей: {', '.join(missing)}"
    return result


async def waiter_performance(ctx: ToolContext, args: dict) -> dict:
    d1, d2 = _period(args)
    depts = resolve_departments(ctx, args.get("departments"))
    groups = list(args.get("upsell_groups") or ctx.org.upsell_groups)
    waiter = GROUPINGS["waiter"]
    aggs, missing = await _available(ctx, "SALES", [REVENUE, QTY, CHECKS, GUESTS, DISCOUNT])
    rows = await ctx.iiko.olap("SALES", [waiter], aggs, d1, d2, _dept_filter(depts))

    upsell: dict[str, dict[str, float]] = {}
    if groups:
        f = {**_dept_filter(depts), "DishGroup": {"filterType": "IncludeValues", "values": groups}}
        for r in await ctx.iiko.olap("SALES", [waiter], [REVENUE, QTY], d1, d2, f):
            upsell[r.get(waiter)] = {"rev": _num(r.get(REVENUE)), "qty": _num(r.get(QTY))}

    out = []
    for r in rows:
        name = r.get(waiter)
        rev, checks, guests, qty = (_num(r.get(k)) for k in (REVENUE, CHECKS, GUESTS, QTY))
        item = {
            "официант": name,
            "выручка_со_скидкой": _r(rev),
            "чеков": int(checks),
            "гостей": int(guests),
            "средний_чек": _div(rev, checks),
            "выручка_на_гостя": _div(rev, guests),
            "блюд_на_чек": _div(qty, checks),
            "скидки": _r(_num(r.get(DISCOUNT))),
        }
        if groups:
            u = upsell.get(name, {"rev": 0.0, "qty": 0.0})
            item["допродажи_выручка"] = _r(u["rev"])
            item["допродажи_шт"] = _r(u["qty"])
            item["допродажи_доля_выручки_%"] = _div(u["rev"] * 100, rev)
            item["допродажи_шт_на_чек"] = _div(u["qty"], checks)
        out.append(item)
    out.sort(key=lambda x: x["выручка_со_скидкой"], reverse=True)
    tot = _sum_rows(rows, aggs)
    result = {
        "source": "iiko OLAP: продажи (SALES) по официантам заказа",
        "период": f"{d1} — {d2}",
        "подразделения": depts or "все",
        "группы_допродаж": groups or "не заданы",
        "итого": {
            "выручка_со_скидкой": _r(tot.get(REVENUE, 0)),
            "чеков": int(tot.get(CHECKS, 0)),
            "средний_чек": _div(tot.get(REVENUE, 0), tot.get(CHECKS, 0)),
            "допродажи_выручка": _r(sum(u["rev"] for u in upsell.values())) if groups else None,
        },
        "официанты": out,
    }
    if missing:
        result["примечание"] = f"На этом сервере iiko нет полей: {', '.join(missing)}"
    return result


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
    return {"source": "iiko: employees + employees/roles", "всего": len(out), "сотрудники": out[:300]}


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
            "показано": min(limit, len(out)), "товары": out[:limit]}


async def store_balances(ctx: ToolContext, args: dict) -> dict:
    ts = args.get("at") or datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
    try:
        datetime.fromisoformat(ts)
    except ValueError:
        raise ToolInputError("at: формат ГГГГ-ММ-ДДTЧЧ:ММ:СС")
    bal, prods, stores = await ctx.iiko.store_balances(ts), await ctx.iiko.products(), await ctx.iiko.stores()
    pname = {p.get("id"): p.get("name") for p in prods}
    sname = {s.get("id"): s.get("name") for s in stores}
    q = (args.get("search") or "").lower()
    st_q = (args.get("store") or "").lower()
    out = []
    for b in bal:
        prod, store = pname.get(b.get("product"), b.get("product")), sname.get(b.get("store"), b.get("store"))
        if q and q not in str(prod).lower():
            continue
        if st_q and st_q not in str(store).lower():
            continue
        out.append({"склад": store, "товар": prod, "остаток": _r(_num(b.get("amount"))),
                    "сумма": _r(_num(b.get("sum")))})
    if args.get("only_negative"):
        out = [x for x in out if x["остаток"] < 0]
    out.sort(key=lambda x: (str(x["склад"]), str(x["товар"])))
    limit = max(1, min(int(args.get("limit", 100)), 500))
    return {"source": "iiko: v2/reports/balance/stores", "на_момент": ts, "всего": len(out),
            "сумма_по_всем": _r(sum(x["сумма"] for x in out)), "показано": min(limit, len(out)),
            "остатки": out[:limit]}


_OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
        ast.Div: operator.truediv, ast.USub: operator.neg, ast.UAdd: operator.pos, ast.Pow: operator.pow}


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
        raise ToolInputError("Разрешены только числа, + - * / ** и скобки")
    if len(expr) > 500:
        raise ToolInputError("Слишком длинное выражение")
    return ev(ast.parse(expr.replace(",", ".").replace(" ", ""), mode="eval"))


async def calculate(ctx: ToolContext, args: dict) -> dict:
    expr = str(args.get("expression", ""))
    try:
        return {"выражение": expr, "результат": round(safe_eval(expr), 4)}
    except ZeroDivisionError:
        raise ToolInputError("Деление на ноль")
    except SyntaxError:
        raise ToolInputError("Не удалось разобрать выражение")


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
        "description": "Продажи за период в одном разрезе: dish (блюда), dish_group, dish_category, waiter, cashier, hour, weekday, day, pay_type (типы оплат), order_type, department, discount_type. Возвращает строки с выручкой, количеством, чеками, долей выручки и итог по всем строкам. Для топов/антитопов блюд, продаж по часам, по дням, по оплатам и т.п.",
        "input_schema": {"type": "object", "properties": {
            **_PERIOD, **_DEPTS,
            "group_by": {"type": "string", "enum": list(GROUPINGS)},
            "dish_groups": {"type": "array", "items": {"type": "string"}, "description": "Фильтр по группам блюд (как в iiko)"},
            "sort_by": {"type": "string", "enum": ["revenue", "qty", "checks"]},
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
        "description": "Остатки товаров на складах на момент времени (количество и сумма). Можно отфильтровать склад, товар, только отрицательные остатки.",
        "input_schema": {"type": "object", "properties": {
            "at": {"type": "string", "description": "Момент, ГГГГ-ММ-ДДTЧЧ:ММ:СС. По умолчанию — сейчас"},
            "store": {"type": "string"}, "search": {"type": "string"},
            "only_negative": {"type": "boolean"}, "limit": {"type": "integer"},
        }},
    }, store_balances),
    ({
        "name": "calculate",
        "description": "Калькулятор. Любую арифметику (разницы, доли, проценты, суммы нескольких чисел) делай только через него, подставляя числа из ответов iiko.",
        "input_schema": {"type": "object", "properties": {
            "expression": {"type": "string", "description": "Например (125000-98000)/98000*100"},
        }, "required": ["expression"]},
    }, calculate),
]

TOOLS = [spec for spec, _ in TOOL_SPECS]
_HANDLERS = {spec["name"]: fn for spec, fn in TOOL_SPECS}
DATA_TOOLS = {n for n in _HANDLERS if n != "calculate"}


async def run_tool(ctx: ToolContext, name: str, args: dict) -> tuple[str, bool]:
    """Выполняет инструмент. Возвращает (текст результата для модели, is_error)."""
    fn = _HANDLERS.get(name)
    if fn is None:
        return f"Неизвестный инструмент {name}", True
    try:
        data = await fn(ctx, args or {})
    except (ToolInputError, IikoError) as e:
        ctx.runs.append(ToolRun(name, args, False, str(e)))
        return f"ОШИБКА: {e}", True
    except Exception as e:  # сеть, неожиданный формат ответа
        ctx.runs.append(ToolRun(name, args, False, f"{type(e).__name__}: {e}"))
        return f"ОШИБКА при обращении к iiko: {type(e).__name__}: {e}", True
    text = json.dumps(data, ensure_ascii=False, default=str)
    if len(text) > MAX_RESULT_CHARS:
        text = text[:MAX_RESULT_CHARS] + ' …[ОБРЕЗАНО: данных больше — уточни фильтр или уменьши limit]'
    summary = data.get("source", name) if isinstance(data, dict) else name
    if isinstance(data, dict) and "период" in data:
        summary += f", {data['период']}"
    ctx.runs.append(ToolRun(name, args, True, summary))
    return text, False
