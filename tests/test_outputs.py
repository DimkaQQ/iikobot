import json

from iikobot.outputs import find_table, render_chart, result_tables, table_to_values
from iikobot.tools import ToolContext, run_tool
from tests.fake_iiko import FakeIiko
from tests.test_tools import ORG


class FakeSheets:
    configured = True

    def __init__(self):
        self.calls = []

    async def export(self, title, blocks):
        self.calls.append((title, blocks))
        return "https://docs.google.com/spreadsheets/d/x#gid=1"


async def test_result_ids_and_export_uses_full_stored_data():
    sheets = FakeSheets()
    ctx = ToolContext(iiko=FakeIiko().client(), org=ORG, sheets=sheets)
    text, _ = await run_tool(ctx, "sales_breakdown", {"date_from": "2026-12-01", "date_to": "2026-12-01",
                                                      "group_by": "dish", "limit": 1})
    data = json.loads(text)
    assert data["result_id"] == "R1" and len(data["строки"]) == 1 and "__full__" not in text
    text, err = await run_tool(ctx, "export_to_google_sheets", {"result_ids": ["R1"], "title": "Блюда"})
    assert not err
    title, blocks = sheets.calls[0]
    rows = dict(blocks[0][1])["строки"]
    assert len(rows) == 2                     # выгружены все строки, а не обрезанные 1
    assert {r["dish"] for r in rows} == {"Стейк", "Борщ"}
    assert any("Google Таблица" in l for l in ctx.links)


async def test_export_unknown_result():
    ctx = ToolContext(iiko=FakeIiko().client(), org=ORG, sheets=FakeSheets())
    text, err = await run_tool(ctx, "export_to_google_sheets", {"result_ids": ["R9"], "title": "x"})
    assert err and "Нет результата R9" in text


async def test_export_not_configured():
    ctx = ToolContext(iiko=FakeIiko().client(), org=ORG, sheets=None)
    text, err = await run_tool(ctx, "export_to_google_sheets", {"result_ids": ["R1"], "title": "x"})
    assert err and "не настроены" in text


async def test_chart_from_stored_result():
    ctx = ToolContext(iiko=FakeIiko().client(), org=ORG)
    await run_tool(ctx, "sales_breakdown", {"date_from": "2026-12-01", "date_to": "2026-12-01", "group_by": "dish"})
    text, err = await run_tool(ctx, "make_chart", {"result_id": "R1", "label_field": "dish",
                                                  "value_fields": ["выручка_со_скидкой"], "title": "Топ блюд"})
    assert not err, text
    assert ctx.attachments[0].data[:8] == b"\x89PNG\r\n\x1a\n"
    text, err = await run_tool(ctx, "make_chart", {"result_id": "R1", "label_field": "dish",
                                                  "value_fields": ["выдумка"], "title": "x"})
    assert err and "Нет поля" in text


def test_tables_and_values():
    data = {"source": "s", "период": "p", "итого": {"a": 1}, "строки": [{"x": 1}, {"x": 2, "y": 3}]}
    names = [n for n, _ in result_tables(data)]
    assert names == ["параметры", "итого", "строки"]
    assert find_table(data, None)[0] == "строки"
    assert table_to_values([{"x": 1}, {"x": 2, "y": 3}]) == [["x", "y"], [1, ""], [2, 3]]
    png = render_chart([{"d": f"2026-12-0{i}", "v": i * 1000} for i in range(1, 8)], "day_d" if False else "d",
                       ["v"], "t", kind="line")
    assert png[:4] == b"\x89PNG"
