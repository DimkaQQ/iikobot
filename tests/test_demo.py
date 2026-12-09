"""Демо-режим: настоящий HTTP-сервер «iiko», строгий как iiko. Бот ходит в него тем же кодом, что и в прод."""
import json
from datetime import date, timedelta

import httpx
import pytest

from iikobot.config import OrgConfig, Settings, make_iiko_client
from iikobot.demo import OTHER_DEP, DemoIiko, DemoServer
from iikobot.iiko_client import IikoClient, IikoError
from iikobot.tools import ResultStore, ToolContext, run_tool

ORG = OrgConfig(restaurant="Ресторан А", chain_departments=["Ресторан А", "Ресторан Б"],
                allowed_departments=["Ресторан А", "Ресторан Б"], upsell_groups=["Десерты", "Напитки"])


@pytest.fixture
def server():
    srv = DemoServer(DemoIiko(["Ресторан А", "Ресторан Б"]))
    yield srv
    srv.stop()


def period(days=7):
    d2 = date.today() - timedelta(days=1)
    return {"date_from": (d2 - timedelta(days=days - 1)).isoformat(), "date_to": d2.isoformat()}


async def test_demo_mode_uses_real_http_client():
    s = Settings("", "", "", True, "m", "", set(), ORG, demo=True)
    iiko = make_iiko_client(s)
    try:
        assert iiko._http._base_url.host == "127.0.0.1"  # обычный клиент, никаких подмен транспорта
        deps = await iiko.departments()
        assert {d["name"] for d in deps if d.get("type") == "DEPARTMENT"} == {"Ресторан А", "Ресторан Б", OTHER_DEP}
    finally:
        await iiko.close()


async def test_all_tools_work_and_never_leak_other_restaurant(server):
    iiko = IikoClient(server.url, "demo", "demo")
    ctx = ToolContext(iiko=iiko, org=ORG, store=ResultStore())
    p = period()
    calls = [("sales_summary", p), ("sales_breakdown", {**p, "group_by": "waiter", "compare_previous": True}),
             ("sales_breakdown", {**p, "group_by": "department", "departments": ["Ресторан А", "Ресторан Б"]}),
             ("waiter_performance", p), ("menu_abc", p), ("deleted_items", p), ("employee_attendance", p),
             ("cash_shifts", {**p, "departments": ["Ресторан А", "Ресторан Б"]}), ("list_employees", {}),
             ("store_balances", {"departments": ["Ресторан А", "Ресторан Б"]}), ("list_products", {})]
    try:
        for name, args in calls:
            text, err = await run_tool(ctx, name, args)
            assert not err, f"{name}: {text}"
            for bad in (OTHER_DEP, "Чужой Официант", "Посторонний Иван", "Чужой Кассир"):
                assert bad not in text, f"{name} показал данные чужого ресторана: {bad}"
        text, err = await run_tool(ctx, "sales_summary", {**p, "departments": [OTHER_DEP]})
        assert err
    finally:
        await iiko.close()
    assert server.demo.max_parallel == 1, "запросы к iiko должны идти строго по очереди"
    assert not server.demo.tokens, "после close() лицензия должна освобождаться (logout)"


async def test_long_period_is_split_by_month(server):
    iiko = IikoClient(server.url, "demo", "demo")
    ctx = ToolContext(iiko=iiko, org=ORG, store=ResultStore())
    try:
        text, err = await run_tool(ctx, "sales_summary", {**period(75), "compare_previous": False})
        assert not err, text
    finally:
        await iiko.close()
    for b in server.demo.olap_bodies:
        dr = b["filters"]["OpenDate.Typed"]
        span = date.fromisoformat(dr["to"][:10]) - date.fromisoformat(dr["from"][:10])
        assert span.days <= 31


async def test_server_is_strict_like_iiko(server):
    async with httpx.AsyncClient(base_url=server.url + "/resto/api") as h:
        assert (await h.get("/corporation/departments")).status_code == 401          # без токена
        assert (await h.get("/auth", params={"login": "demo", "pass": "x"})).status_code == 401
    iiko = IikoClient(server.url, "demo", "demo")
    try:
        with pytest.raises(IikoError, match="Unknown OLAP field"):
            await iiko.call("POST", "/v2/reports/olap", body={
                "reportType": "SALES", "groupByRowFields": ["NoSuchField"], "aggregateFields": [],
                "filters": {"OpenDate.Typed": {"filterType": "DateRange", "periodType": "CUSTOM",
                                               "from": "2026-01-01", "to": "2026-01-02"}}})
        with pytest.raises(IikoError, match="DateRange"):
            await iiko.call("POST", "/v2/reports/olap", body={
                "reportType": "SALES", "groupByRowFields": ["Department"], "aggregateFields": ["DishSumInt"],
                "filters": {}})
        with pytest.raises(IikoError, match="404"):
            await iiko.call("GET", "/v2/documents/export/outgoingInvoice")
    finally:
        await iiko.close()


async def test_token_expiry_triggers_reauth(server):
    iiko = IikoClient(server.url, "demo", "demo")
    try:
        await iiko.departments()
        server.demo.tokens.clear()  # сервер «забыл» токен, как iiko через час простоя
        assert await iiko.departments()
    finally:
        await iiko.close()


async def test_license_limit(server):
    clients = [IikoClient(server.url, "demo", "demo") for _ in range(DemoIiko.MAX_SESSIONS + 1)]
    try:
        for c in clients[:-1]:
            await c.departments()
        with pytest.raises(IikoError, match="403"):
            await clients[-1].departments()
    finally:
        for c in clients:
            await c.close()


async def test_empty_answers_from_iiko_are_handled(server):
    """Пустой ответ iiko (нет явок/смен за период) не должен ронять отчёты."""
    iiko = IikoClient(server.url, "demo", "demo")
    ctx = ToolContext(iiko=iiko, org=ORG, store=ResultStore())
    future = (date.today() + timedelta(days=30)).isoformat()
    try:
        for name in ("employee_attendance", "cash_shifts", "sales_summary", "deleted_items", "waiter_performance"):
            text, err = await run_tool(ctx, name, {"date_from": future, "date_to": future,
                                                   "departments": ["Ресторан А", "Ресторан Б"]})
            assert not err, f"{name}: {text}"
    finally:
        await iiko.close()


async def test_employees_filtered_by_chosen_restaurant(server):
    iiko = IikoClient(server.url, "demo", "demo")
    ctx = ToolContext(iiko=iiko, org=ORG, store=ResultStore())
    try:
        both = json.loads((await run_tool(ctx, "list_employees", {"departments": ["Ресторан А", "Ресторан Б"]}))[0])
        only_b = json.loads((await run_tool(ctx, "list_employees", {"departments": ["Ресторан Б"]}))[0])
        assert 0 < only_b["всего"] < both["всего"]
        assert all(not e["подразделения"] or "Ресторан Б" in e["подразделения"] for e in only_b["сотрудники"])
        text, err = await run_tool(ctx, "list_employees", {"departments": [OTHER_DEP]})
        assert err
    finally:
        await iiko.close()


def test_excel_headers_are_human():
    from iikobot.outputs import human_header
    assert human_header("итого.выручка_со_скидкой") == "Итого: выручка"
    assert human_header("доля_выручки_%") == "Доля выручки, %"
