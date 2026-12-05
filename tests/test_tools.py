import json

import pytest

from iikobot.config import OrgConfig
from iikobot.iiko_client import IikoError
from iikobot.tools import ToolContext, run_tool, safe_eval
from tests.fake_iiko import FakeIiko

ORG = OrgConfig(restaurant="Ресторан А", chain_name="Сеть", chain_departments=["Ресторан А", "Ресторан Б"],
                allowed_departments=["Ресторан А", "Ресторан Б"], upsell_groups=["Десерты"])


@pytest.fixture
def fake():
    return FakeIiko()


async def call(fake, name, args):
    ctx = ToolContext(iiko=fake.client(), org=ORG)
    text, err = await run_tool(ctx, name, args)
    return ctx, text, err


async def test_wrong_password(fake):
    c = fake.client(password="wrong")
    with pytest.raises(IikoError):
        await c.departments()


async def test_token_reused_and_refreshed(fake):
    c = fake.client()
    await c.departments()
    await c.departments()
    assert fake.auth_calls == 1
    fake.expire_next = True
    await c.departments()
    assert fake.auth_calls == 2


async def test_sales_summary_defaults_to_own_restaurant_and_compares(fake):
    ctx, text, err = await call(fake, "sales_summary", {"date_from": "2026-12-01", "date_to": "2026-12-04"})
    assert not err
    data = json.loads(text)
    assert data["подразделения"] == ["Ресторан А"]
    assert data["итого"]["выручка_со_скидкой"] == 100000
    assert data["итого"]["средний_чек"] == 2000
    assert data["итого"]["выручка_на_гостя"] == 1250
    assert data["предыдущий_период"]["период"] == "2026-11-27 — 2026-11-30"
    assert data["изменение_%"]["выручка_со_скидкой"] == 100.0
    f = fake.olap_requests[0]["filters"]
    assert f["Department"]["values"] == ["Ресторан А"]
    assert f["OrderDeleted"]["values"] == ["NOT_DELETED"]
    assert ctx.runs[0].ok


async def test_chain_totals(fake):
    _, text, _ = await call(fake, "sales_summary", {"date_from": "2026-12-01", "date_to": "2026-12-01",
                                                     "departments": ["Ресторан А", "Ресторан Б"], "compare_previous": False})
    data = json.loads(text)
    assert data["итого"]["выручка_со_скидкой"] == 200000
    assert data["итого"]["чеков"] == 100
    assert len(data["по_подразделениям"]) == 2


async def test_foreign_department_refused(fake):
    ctx, text, err = await call(fake, "sales_summary", {"date_from": "2026-12-01", "date_to": "2026-12-01",
                                                         "departments": ["Чужой ресторан"]})
    assert err and "Нет доступа" in text
    assert fake.olap_requests == []
    assert not ctx.runs[0].ok


async def test_olap_report_cannot_bypass_access(fake):
    _, text, err = await call(fake, "olap_report", {
        "date_from": "2026-12-01", "date_to": "2026-12-01", "report_type": "SALES",
        "group_by": ["DishName"], "aggregates": ["DishDiscountSumInt"],
        "include_values": {"Department": ["Чужой ресторан"]}})
    assert err and "Нет доступа" in text


async def test_unknown_olap_field_rejected(fake):
    _, text, err = await call(fake, "olap_report", {
        "date_from": "2026-12-01", "date_to": "2026-12-01", "report_type": "SALES",
        "group_by": ["ВыдуманноеПоле"], "aggregates": ["DishDiscountSumInt"]})
    assert err and "ВыдуманноеПоле" in text


async def test_breakdown_shares_and_sort(fake):
    _, text, _ = await call(fake, "sales_breakdown", {"date_from": "2026-12-01", "date_to": "2026-12-01", "group_by": "dish"})
    data = json.loads(text)
    assert [r["dish"] for r in data["строки"]] == ["Стейк", "Борщ"]
    assert data["строки"][0]["доля_выручки_%"] == 70.0
    assert data["итого_по_всем_строкам"]["выручка_со_скидкой"] == 100000


async def test_waiter_upsell(fake):
    _, text, _ = await call(fake, "waiter_performance", {"date_from": "2026-12-01", "date_to": "2026-12-01"})
    data = json.loads(text)
    anna = data["официанты"][0]
    assert anna["официант"] == "Иванова Анна"
    assert anna["средний_чек"] == 2000
    assert anna["допродажи_доля_выручки_%"] == 25.0
    assert anna["допродажи_шт_на_чек"] == 1.0
    assert data["официанты"][1]["допродажи_выручка"] == 0


async def test_employees_filtered_and_no_pins(fake):
    _, text, _ = await call(fake, "list_employees", {})
    data = json.loads(text)
    names = [e["name"] for e in data["сотрудники"]]
    assert names == ["Иванова Анна", "Петров Олег"]   # чужой ресторан и уволенный скрыты
    assert "pinCode" not in text and "1234" not in text
    assert data["сотрудники"][0]["должность"] == "Официант"


async def test_bad_dates(fake):
    _, text, err = await call(fake, "sales_summary", {"date_from": "вчера", "date_to": "2026-12-01"})
    assert err and "ГГГГ-ММ-ДД" in text


def test_calculator():
    assert safe_eval("(125000-100000)/100000*100") == 25
    with pytest.raises(Exception):
        safe_eval("__import__('os')")


async def test_breakdown_compare_previous(fake):
    _, text, _ = await call(fake, "sales_breakdown", {"date_from": "2026-12-01", "date_to": "2026-12-01",
                                                       "group_by": "dish", "compare_previous": True, "sort_by": "change"})
    rows = {r["dish"]: r for r in json.loads(text)["строки"]}
    assert rows["Борщ"]["изменение_выручки_%"] == 0.0
    assert rows["Стейк"]["изменение_выручки_%"] is None          # в прошлом периоде не было — нет базы
    assert rows["Окрошка"]["изменение_выручки_%"] == -100.0       # пропало из продаж


async def test_menu_abc(fake):
    _, text, _ = await call(fake, "menu_abc", {"date_from": "2026-12-01", "date_to": "2026-12-01"})
    data = json.loads(text)
    by = {d["блюдо"]: d for d in data["блюда"]}
    assert by["Стейк"]["ABC_выручка"] == "A"          # 70% выручки
    assert by["Борщ"]["ABC_выручка"] == "A"           # пересекает границу 80% — ещё A
    assert by["Морс"]["ABC_выручка"] == "B"
    assert by["Салат"]["ABC_выручка"] == "C"
    assert by["Тартар"]["класс"] == "CC"
    assert "Тартар" in data["худшие_CC"]


async def test_deleted_items(fake):
    _, text, err = await call(fake, "deleted_items", {"date_from": "2026-12-01", "date_to": "2026-12-01"})
    assert not err
    data = json.loads(text)
    assert data["итого_сумма"] == 4500 and data["строки"][0]["waiter"] == "Петров Олег"
