"""Демо-режим: встроенный сервер iiko отвечает так, что все основные инструменты работают."""
import json
from datetime import date, timedelta

from iikobot.config import OrgConfig, Settings, make_iiko_client
from iikobot.tools import ResultStore, ToolContext, run_tool


def demo_settings() -> Settings:
    org = OrgConfig(restaurant="Ресторан А", chain_departments=["Ресторан А", "Ресторан Б"],
                    allowed_departments=["Ресторан А", "Ресторан Б"], upsell_groups=["Десерты", "Напитки"])
    return Settings("", "", "", True, "m", "", set(), org, demo=True)


async def test_demo_tools_return_data():
    s = demo_settings()
    iiko = make_iiko_client(s)
    ctx = ToolContext(iiko=iiko, org=s.org, store=ResultStore())
    d2 = date.today() - timedelta(days=1)
    d1 = d2 - timedelta(days=6)
    period = {"date_from": d1.isoformat(), "date_to": d2.isoformat()}
    try:
        text, err = await run_tool(ctx, "sales_summary", period)
        assert not err, text
        data = json.loads(text)
        assert "R" in data.get("result_id", "")
        for name, args in [("waiter_performance", period), ("menu_abc", period), ("deleted_items", period),
                           ("employee_attendance", period), ("cash_shifts", period),
                           ("list_employees", {}), ("store_balances", {})]:
            text, err = await run_tool(ctx, name, args)
            assert not err, f"{name}: {text}"
        text, err = await run_tool(ctx, "sales_summary", {**period, "departments": ["Другой ресторан группы"]})
        assert err  # чужой ресторан недоступен и в демо
    finally:
        await iiko.close()
