"""ТЗ «AI Restaurant Manager»: псевдонимы, планы, прогноз, ежедневный отчёт, ABC, Excel, «Пульс»."""
import io
import json
from datetime import date, timedelta

import pytest

from iikobot.config import OrgConfig, Settings, make_iiko_client
from iikobot.outputs import SheetsExporter, _same_day, pulse_sheet_name
from iikobot.quick import QuickAnswers, Route
from iikobot.services import build_xlsx
from iikobot.tools import ToolContext, ToolInputError, call_tool, pulse_values, resolve_departments

DEPS = ["Ресторан А", "Ресторан Б"]
TODAY = date.today()
MONTH = TODAY.strftime("%Y-%m")


def org(**kw):
    base = dict(restaurant="", chain_departments=DEPS, allowed_departments=DEPS, upsell_groups=["Десерты"],
                set_groups=["Напитки"], aliases={"Альфа": "Ресторан А"},
                plans={MONTH: {"Альфа": 30_000_000, "Ресторан Б": 25_000_000}})
    base.update(kw)
    return OrgConfig(**base)


@pytest.fixture
async def demo():
    o = org()
    iiko = make_iiko_client(Settings("", "", "", True, "m", "", set(), o, demo=True))
    yield ToolContext(iiko=iiko, org=o), o, iiko
    await iiko.close()


def test_aliases_and_plans():
    o = org()
    assert o.canonical("альфа") == "Ресторан А" and o.canonical("Ресторан Б") == "Ресторан Б"
    assert resolve_departments(ToolContext(iiko=None, org=o), ["Альфа"]) == ["Ресторан А"]
    assert o.plan_for(MONTH, DEPS) == 55_000_000          # план под псевдонимом тоже считается
    assert o.plan_for(MONTH, ["Ресторан А"]) == 30_000_000
    assert o.plan_for("2000-01", DEPS) is None
    assert org(plans={MONTH: {"Ресторан А": 1}}).plan_for(MONTH, DEPS) is None   # нет плана у одного — нет общего


def test_org_toml_sections(tmp_path):
    p = tmp_path / "org.toml"
    p.write_text('[me]\nrestaurant = "A"\n[analysis]\nupsell_dishes = ["Сироп"]\nset_groups = ["Комбо"]\nabc_a = 70\n'
                 '[aliases]\n"Pasta" = "A"\n[plans."2026-12"]\n"Pasta" = 100\n[waiter_weights]\navg_check = 2\n'
                 '[pulse]\nspreadsheet_id = "x"\n[pulse.columns]\nB = "выручка"\n', encoding="utf-8")
    o = OrgConfig.load(p)
    assert o.upsell_dishes == ["Сироп"] and o.set_groups == ["Комбо"] and o.abc_a == 70 and o.abc_b == 95
    assert o.plan_for("2026-12", ["A"]) == 100 and o.waiter_weights == {"avg_check": 2.0}
    assert o.pulse["columns"] == {"B": "выручка"}


async def test_month_forecast(demo):
    ctx, o, _ = demo
    d = await call_tool(ctx, "month_forecast", {})
    t = d["итого"]
    p = t["прогноз"]
    assert p["консервативный"] <= p["базовый"] <= p["оптимистичный"]
    assert p["консервативный"] >= t["факт"]
    assert t["план"] == 55_000_000
    assert t["выполнение_%"] == pytest.approx(t["факт"] * 100 / t["план"], abs=0.01)
    if t["осталось_дней"]:
        assert t["нужно_в_день"] == pytest.approx(max(0, t["план"] - t["факт"]) / t["осталось_дней"], abs=0.01)
    per = d["по_ресторанам"]
    assert sum(x["факт"] for x in per.values()) == pytest.approx(t["факт"], abs=1)
    # прошлый месяц — весь факт, прогнозировать нечего
    last = (TODAY.replace(day=1) - timedelta(days=1)).strftime("%Y-%m")
    d2 = await call_tool(ctx, "month_forecast", {"month": last})
    assert d2["итого"]["осталось_дней"] == 0 and d2["план_задан"] is False


async def test_daily_report_numbers(demo):
    ctx, o, _ = demo
    y = TODAY - timedelta(days=1)
    d = await call_tool(ctx, "daily_report", {"date": y.isoformat()})
    t, per = d["итого"], d["по_ресторанам"]
    assert set(per) == set(DEPS)
    assert sum(x["выручка_со_скидкой"] for x in per.values()) == pytest.approx(t["выручка_со_скидкой"], abs=1)
    assert t["валовая_прибыль"] == pytest.approx(t["выручка_со_скидкой"] - t["себестоимость"], abs=1)
    assert sum(v["выручка"] for v in t["кухня_бар"].values()) == pytest.approx(t["выручка_со_скидкой"], abs=1)
    assert sum(c["выручка"] for c in t["категории"]) == pytest.approx(t["выручка_со_скидкой"], abs=1)
    ndays = ((y.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)).day
    if y.month == TODAY.month:
        assert t["план_дня"] == pytest.approx(55_000_000 / ndays, abs=0.01)
    assert t["допродажи"]["доля_выручки_%"] == pytest.approx(t["допродажи"]["выручка"] * 100 / t["выручка_со_скидкой"],
                                                              abs=0.01)
    assert d["данные_полные"] is True and d["официанты"]
    today = await call_tool(ctx, "daily_report", {"date": TODAY.isoformat()})
    assert today["данные_полные"] is False and "неполные" in today["предупреждения"][0]


async def test_daily_report_is_the_report_for_a_closed_day(demo):
    ctx, o, iiko = demo
    q = QuickAnswers(None, iiko, o)
    y = TODAY - timedelta(days=1)
    head, body, facts = await q._report(ctx, Route("report", y, y, DEPS, None, ""), TODAY)
    assert "Отчёт за день" in head
    for s in ("план дня", "Себестоимость", "Кухня", "Допродажи", "К тому же дню прошлой недели", "▸ Ресторан А",
              "Категории"):
        assert s in body
    head, body, _ = await q._forecast(ctx, Route("forecast", TODAY.replace(day=1), TODAY, DEPS, None, ""), TODAY)
    assert "План" in body


async def test_abc_cumulative_and_thresholds(demo):
    ctx, o, _ = demo
    y = TODAY - timedelta(days=1)
    args = {"date_from": (y - timedelta(days=29)).isoformat(), "date_to": y.isoformat(), "limit": 300}
    d = await call_tool(ctx, "menu_abc", args)
    rows = sorted(d["блюда"], key=lambda x: -x["выручка"])
    assert rows[-1]["накопительная_доля_выручка_%"] == pytest.approx(100, abs=0.1)
    acc = 0
    for x in rows:
        assert x["ABC_выручка"] == ("A" if acc < 80 else "B" if acc < 95 else "C")
        acc = x["накопительная_доля_выручка_%"]
    strict = await call_tool(ctx, "menu_abc", {**args, "abc_a": 50, "abc_b": 70})
    count = lambda dd, c: sum(1 for x in dd["блюда"] if x["ABC_выручка"] == c)
    assert count(strict, "A") <= count(d, "A") and strict["пороги"] == {"A": 50, "B": 70}
    with pytest.raises(ToolInputError):
        await call_tool(ctx, "menu_abc", {**args, "abc_a": 90, "abc_b": 80})


async def test_waiter_rating_fields(demo):
    ctx, o, _ = demo
    y = TODAY - timedelta(days=1)
    d = await call_tool(ctx, "waiter_performance", {"date_from": (y - timedelta(days=6)).isoformat(),
                                                     "date_to": y.isoformat()})
    ws = d["официанты"]
    rated = sorted([w for w in ws if w.get("место")], key=lambda w: w["место"])
    assert rated and rated[0]["рейтинг_баллы"] >= rated[-1]["рейтинг_баллы"]
    for w in ws:
        assert w["смен"] >= 1
        assert w["выручка_на_смену"] == pytest.approx(w["выручка_со_скидкой"] / w["смен"], abs=0.01)
    assert "не предлагал" not in json.dumps(d, ensure_ascii=False)


def test_excel_filters_and_sum_formulas():
    from openpyxl import load_workbook
    data = {"период": "2026-12-01 — 2026-12-02", "строки": [
        {"dish": "=cmd|' /C calc'!A0", "выручка_со_скидкой": 100, "блюд_шт": 2, "доля_выручки_%": 25.0},
        {"dish": "Борщ", "выручка_со_скидкой": 300, "блюд_шт": 3, "доля_выручки_%": 75.0}]}
    wb = load_workbook(io.BytesIO(build_xlsx("t", [("Блюда", data)])))
    ws = wb["Блюда"]
    assert ws.auto_filter.ref == "A1:D3" and ws.freeze_panes == "A2"
    assert ws["A2"].data_type == "s"                                  # данные iiko — не формула
    assert ws["A5"].value == "Итого" and ws["B5"].value == "=SUM(B2:B3)" and ws["C5"].value == "=SUM(C2:C3)"
    assert ws["D5"].value is None                                     # проценты не суммируются


# ---------------------------------------------------------------- «Пульс»
class FakeWS:
    def __init__(self, cells):
        self.cells = dict(cells)
        self.updates = []

    def col_values(self, col):
        n = max([int(k[1:]) for k in self.cells if k[0] == chr(64 + col)] or [0])
        return [self.cells.get(f"{chr(64 + col)}{i}", "") for i in range(1, n + 1)]

    def row_values(self, row):
        return [self.cells.get(f"{chr(65 + i)}{row}", "") for i in range(10)]

    def batch_get(self, ranges, value_render_option=None):
        assert value_render_option == "FORMULA"
        return [[[self.cells[r]]] if r in self.cells else [] for r in ranges]

    def batch_update(self, updates, value_input_option=None):
        assert value_input_option == "RAW"
        self.updates += updates
        for u in updates:
            self.cells[u["range"]] = u["values"][0][0]


class FakeGC:
    def __init__(self, sheets):
        self.sheets = sheets

    def open_by_key(self, key):
        return self

    def worksheet(self, name):
        return self.sheets[name]


def test_pulse_helpers():
    d = date(2026, 12, 16)
    assert _same_day("16.12.2026", d, ["%d.%m.%Y"]) and _same_day("16", d, ["%d.%m.%Y"])
    assert not _same_day("15.12.2026", d, ["%d.%m.%Y"])
    assert pulse_sheet_name({"sheet": "{restaurant} {month}"}, "А", d) == "А Декабрь"
    assert pulse_sheet_name({"sheet": "x", "sheets": {"А": "Пульс А"}}, "А", d) == "Пульс А"
    assert pulse_sheet_name({"sheet": "x"}, "", d) is None


async def test_pulse_keeps_formulas_and_logs(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    ws = FakeWS({"A1": "Дата", "A2": "15.12.2026", "A3": "16.12.2026", "B3": "", "C3": "=B3/D3", "D3": 5})
    ex = SheetsExporter()
    ex.key_file, ex._gc = "key.json", FakeGC({"Пульс": ws})
    cfg = {"spreadsheet_id": "sid", "sheets": {"А": "Пульс"}, "date_format": "%d.%m.%Y",
           "columns": {"B": "выручка", "C": "средний_чек", "D": "чеков", "E": "сетов"}}
    res = await ex.fill_pulse(cfg, date(2026, 12, 16), {"А": {"выручка": 1000, "средний_чек": 200, "чеков": 5}})
    assert ws.cells["B3"] == 1000 and ws.cells["C3"] == "=B3/D3"            # формула цела
    assert [u["range"] for u in ws.updates] == ["B3"]                        # D3 не изменился — не пишем
    reasons = {x.get("ячейка"): x["причина"] for x in res["пропущено"]}
    assert reasons == {"C3": "формула", "E3": "нет данных"}
    log = [json.loads(line) for line in (tmp_path / "logs" / "sheets_writes.log").read_text().splitlines()]
    assert log[0]["ячейка"] == "B3" and log[0]["было"] == "" and log[0]["стало"] == 1000
    # пробный запуск ничего не пишет
    ws2 = FakeWS({"A3": "16.12.2026"})
    ex._gc = FakeGC({"Пульс": ws2})
    await ex.fill_pulse(cfg, date(2026, 12, 16), {"А": {"выручка": 1}}, dry_run=True)
    assert ws2.updates == []


async def test_fill_pulse_tool_refuses_partial_and_managers(demo):
    ctx, o, _ = demo

    class Sheets:
        called = None

        async def fill_pulse(self, cfg, day, values, dry_run=False):
            Sheets.called = values
            return {"день": day.isoformat(), "записано": [], "пропущено": [], "листы": []}

    ctx.sheets = Sheets()
    o.pulse = {"spreadsheet_id": "x"}
    with pytest.raises(ToolInputError, match="не закрыт"):
        await call_tool(ctx, "fill_pulse", {"date": TODAY.isoformat()})
    await call_tool(ctx, "fill_pulse", {})
    assert set(Sheets.called) == {"", *DEPS} and Sheets.called[""]["выручка"] > 0
    manager = ToolContext(iiko=ctx.iiko, org=org(raw_api=False, pulse={"spreadsheet_id": "x"}), sheets=Sheets())
    with pytest.raises(ToolInputError, match="директор"):
        await call_tool(manager, "fill_pulse", {})


def test_pulse_values_flat():
    v = pulse_values({"выручка_со_скидкой": 10, "кухня_бар": {"Кухня": {"выручка": 7}, "Бар": {"выручка": 3}},
                      "допродажи": {"выручка": 2, "доля_выручки_%": 20.0}})
    assert v == {"выручка": 10, "кухня": 7, "бар": 3, "допродажи": 2, "допродажи_%": 20.0}
