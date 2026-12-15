import json
from datetime import date

import pytest

from iikobot import iiko_api
from iikobot.iiko_api import WriteGuard
from iikobot.iiko_client import month_chunks
from iikobot.tools import ToolContext, run_tool
from tests.fake_iiko import FakeIiko
from tests.test_tools import ORG


def ctx_for(fake, guard=None):
    return ToolContext(iiko=fake.client(), org=ORG, write_guard=guard)


def test_catalog_sane():
    ids = [e["id"] for e in iiko_api.CATALOG]
    assert len(ids) == len(set(ids)) and len(ids) >= 180
    assert all(e["path"].startswith("/") and e["method"] in ("GET", "POST", "PUT", "DELETE") for e in iiko_api.CATALOG)
    assert not any(e["write"] for e in iiko_api.CATALOG if e["method"] == "GET")
    by_path = {(e["method"], e["path"]): e for e in iiko_api.CATALOG}
    assert not by_path[("GET", "/employees/attendance")]["write"]
    assert by_path[("POST", "/v2/documents/writeoff")]["write"]
    assert by_path[("POST", "/documents/import/incomingInvoice")]["write"]
    assert not by_path[("POST", "/v2/entities/products/list")]["write"]


def test_search_finds_russian_words():
    assert "get_v2_cashshifts_list" in [x["endpoint_id"] for x in iiko_api.search("кассовые смены")]
    assert "get_suppliers_code_pricelist" == iiko_api.search("прайс-лист поставщика")[0]["endpoint_id"]


def test_month_chunks():
    assert month_chunks(date(2026, 10, 15), date(2026, 12, 3)) == [
        (date(2026, 10, 15), date(2026, 10, 31)), (date(2026, 11, 1), date(2026, 11, 30)), (date(2026, 12, 1), date(2026, 12, 3))]


async def test_olap_long_period_split_and_summed():
    fake = FakeIiko()
    ctx = ctx_for(fake)
    text, err = await run_tool(ctx, "sales_summary", {"date_from": "2026-12-01", "date_to": "2027-01-31",
                                                      "compare_previous": False})
    assert not err
    assert len(fake.olap_requests) == 2                      # декабрь и январь отдельно
    assert json.loads(text)["итого"]["выручка_со_скидкой"] == 200000


async def test_unknown_endpoint_refused():
    _, err = (await run_tool(ctx_for(FakeIiko()), "iiko_api_call", {"endpoint_id": "get_secret_admin"}))
    assert err


async def test_generic_read_injects_allowed_departments():
    fake = FakeIiko()
    ctx = ctx_for(fake)
    text, err = await run_tool(ctx, "iiko_api_call", {"endpoint_id": "get_v2_cashshifts_list",
                                                      "query": {"openDateFrom": "2026-12-01", "openDateTo": "2026-12-02", "status": "ANY"}})
    assert not err, text
    q = fake.calls[-1][1]
    assert sorted(v for k, v in q if k == "departmentId") == ["d1", "d2"]   # чужой d3 не запрошен
    data = json.loads(text)
    assert data["result_id"] == "R1" and data["всего_строк"] == 3


async def test_generic_foreign_department_refused():
    fake = FakeIiko()
    text, err = await run_tool(ctx_for(fake), "iiko_api_call", {
        "endpoint_id": "get_employees_attendance_department_departmentId",
        "path_params": {"departmentId": "d3"}, "query": {"from": "2026-12-01", "to": "2026-12-01"}})
    assert err and "Нет доступа" in text
    assert fake.calls == []


async def test_write_disabled_by_default(monkeypatch):
    monkeypatch.delenv("IIKO_ALLOW_WRITE", raising=False)
    text, err = await run_tool(ctx_for(FakeIiko(), WriteGuard()), "iiko_api_call", {
        "endpoint_id": "post_v2_documents_writeoff", "body": {"x": 1}, "description": "Списать 2 кг лосося"})
    assert err and "отключено" in text


async def test_write_needs_confirmation_and_does_not_call_iiko(monkeypatch):
    monkeypatch.setenv("IIKO_ALLOW_WRITE", "true")
    fake, guard = FakeIiko(), WriteGuard()
    ctx = ctx_for(fake, guard)
    text, err = await run_tool(ctx, "iiko_api_call", {"endpoint_id": "post_v2_documents_writeoff", "body": {"x": 1}})
    assert err and "description" in text
    text, err = await run_tool(ctx, "iiko_api_call", {
        "endpoint_id": "post_v2_documents_writeoff", "body": {"x": 1},
        "description": "Акт списания: лосось 2 кг, склад Кухня, 01.12"})
    assert not err and "ОЖИДАЕТ ПОДТВЕРЖДЕНИЯ" in text
    assert fake.calls == [] and len(ctx.new_actions) == 1
    a = ctx.new_actions[0]
    assert "лосось" in a.summary() and guard.pop(a.action_id) is a and guard.pop(a.action_id) is None


async def test_attendance_hours():
    fake = FakeIiko()
    text, err = await run_tool(ctx_for(fake), "employee_attendance", {"date_from": "2026-12-01", "date_to": "2026-12-02"})
    assert not err, text
    data = json.loads(text)
    anna = data["по_сотрудникам"][0]
    assert anna["сотрудник"] == "Иванова Анна" and anna["должность"] == "Официант"
    assert anna["смен"] == 2 and anna["часов"] == 8.5 and anna["открытых_смен"] == 1 and anna["начислено"] == 2550
    assert fake.calls[0][0] == "/employees/attendance/department/d1"     # по умолчанию — свой ресторан


async def test_cash_shifts():
    fake = FakeIiko()
    text, err = await run_tool(ctx_for(fake), "cash_shifts", {"date_from": "2026-12-01", "date_to": "2026-12-02"})
    data = json.loads(text)
    assert data["итого"]["смен"] == 3 and data["итого"]["заказы_со_скидкой"] == 56351
    assert data["смены_с_расхождением"][0]["расхождение"] == -150
    assert data["смены"][0]["кассир"] == "Иванова Анна"
    # непересчитанная смена — не недостача
    s3 = next(x for x in data["смены"] if x["смена_№"] == 585)
    assert s3["расхождение"] is None and s3["кассир"] == "Иванова Анна"
    assert data["итого"]["недостача"] == -150 and data["итого"]["смен_без_пересчёта_наличных"] == 1


async def test_generic_rows_exportable():
    fake = FakeIiko()
    ctx = ctx_for(fake)
    text, _ = await run_tool(ctx, "iiko_api_call", {"endpoint_id": "get_v2_documents_writeoff",
                                                    "query": {"dateFrom": "2026-12-01", "dateTo": "2026-12-02"}})
    data = json.loads(text)
    assert data["строки"][0]["documentNumber"] == "17"
    assert ctx.store.get("R1")["строки"][0]["id"] == "w1"
