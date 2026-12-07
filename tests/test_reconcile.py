"""Сверка: цифры бота против сырых заказов демо-iiko, посчитанных независимо, «руками».

Бот ходит к демо-серверу по HTTP тем же кодом, что к настоящему iiko. Здесь те же показатели считаются
напрямую по каждой строке заказов (без кода бота) — расхождение хоть на копейку означает ошибку в логике.
"""
import json
from collections import defaultdict
from datetime import date, timedelta

import pytest

from iikobot.config import OrgConfig
from iikobot.demo import DemoIiko, DemoServer
from iikobot.iiko_client import IikoClient
from iikobot.tools import ResultStore, ToolContext, run_tool

ORG = OrgConfig(restaurant="Ресторан А", chain_departments=["Ресторан А", "Ресторан Б"],
                allowed_departments=["Ресторан А", "Ресторан Б"], upsell_groups=["Десерты", "Напитки", "Алкоголь"])


@pytest.fixture
async def env():
    demo = DemoIiko(["Ресторан А", "Ресторан Б"])
    srv = DemoServer(demo)
    iiko = IikoClient(srv.url, "demo", "demo")
    yield demo, ToolContext(iiko=iiko, org=ORG, store=ResultStore())
    await iiko.close()
    srv.stop()


def by_hand(demo: DemoIiko, deps: list[str], d1: date, d2: date, key=lambda r: None) -> dict:
    """Независимый расчёт по сырым строкам: без удалённых блюд и заказов, чеки и гости — по уникальным заказам."""
    acc = defaultdict(lambda: {"rev": 0.0, "gross": 0.0, "disc": 0.0, "cost": 0.0, "qty": 0.0, "orders": {}})
    d = d1
    while d <= d2:
        for dep in deps:
            for r in demo._day(dep, d):
                if r["DeletedWithWriteoff"] != "NOT_DELETED" or r["OrderDeleted"] != "NOT_DELETED":
                    continue
                a = acc[key(r)]
                a["rev"] += r["DishDiscountSumInt"]
                a["gross"] += r["DishSumInt"]
                a["disc"] += r["DiscountSum"]
                a["cost"] += r["ProductCostBase.ProductCost"]
                a["qty"] += r["DishAmountInt"]
                a["orders"][r["_order"]] = r["_guests"]
        d += timedelta(days=1)
    return {k: {"выручка": round(v["rev"], 2), "без_скидки": round(v["gross"], 2), "скидки": round(v["disc"], 2),
                "себестоимость": round(v["cost"], 2), "блюд": v["qty"], "чеков": len(v["orders"]),
                "гостей": sum(v["orders"].values())} for k, v in acc.items()}


async def tool(ctx, name, args):
    text, err = await run_tool(ctx, name, args)
    assert not err, text
    return json.loads(text)


def assert_same(bot: dict, hand: dict):
    assert bot["выручка_со_скидкой"] == pytest.approx(hand["выручка"], abs=0.01)
    assert bot["сумма_без_скидки"] == pytest.approx(hand["без_скидки"], abs=0.01)
    assert bot["скидки"] == pytest.approx(hand["скидки"], abs=0.01)
    assert bot["чеков"] == hand["чеков"]
    assert bot["средний_чек"] == pytest.approx(hand["выручка"] / hand["чеков"], abs=0.01)
    if "гостей" in bot:
        assert bot["гостей"] == hand["гостей"]
        assert bot["выручка_на_гостя"] == pytest.approx(hand["выручка"] / hand["гостей"], abs=0.01)
    if "фудкост_%" in bot:
        assert bot["фудкост_%"] == pytest.approx(hand["себестоимость"] * 100 / hand["выручка"], abs=0.01)


async def test_one_day_and_previous_day(env):
    demo, ctx = env
    d = demo.today - timedelta(days=1)
    r = await tool(ctx, "sales_summary", {"date_from": d.isoformat(), "date_to": d.isoformat()})
    hand = by_hand(demo, ["Ресторан А"], d, d)[None]
    assert_same(r["итого"], hand)
    prev = by_hand(demo, ["Ресторан А"], d - timedelta(days=1), d - timedelta(days=1))[None]
    assert_same(r["предыдущий_период"]["итого"], prev)
    assert r["изменение_%"]["выручка_со_скидкой"] == pytest.approx(
        (hand["выручка"] - prev["выручка"]) / prev["выручка"] * 100, abs=0.01)


async def test_long_period_whole_chain_split_into_month_chunks(env):
    demo, ctx = env
    d2 = demo.today - timedelta(days=1)
    d1 = d2 - timedelta(days=44)   # больше месяца: бот разобьёт запрос на части и сложит
    deps = ["Ресторан А", "Ресторан Б"]
    r = await tool(ctx, "sales_summary", {"date_from": d1.isoformat(), "date_to": d2.isoformat(),
                                          "departments": deps, "compare_previous": False})
    assert_same(r["итого"], by_hand(demo, deps, d1, d2)[None])
    per_dep = by_hand(demo, deps, d1, d2, key=lambda x: x["Department"])
    for row in r["по_подразделениям"]:
        assert_same(row, per_dep[row["подразделение"]])


async def test_waiters_and_dishes_add_up(env):
    demo, ctx = env
    d2 = demo.today - timedelta(days=1)
    d1 = d2 - timedelta(days=6)
    hand = by_hand(demo, ["Ресторан А"], d1, d2, key=lambda x: x["OrderWaiter.Name"])
    r = await tool(ctx, "sales_breakdown", {"date_from": d1.isoformat(), "date_to": d2.isoformat(),
                                            "group_by": "waiter", "limit": 300})
    rows = {x["waiter"]: x for x in r["строки"]}
    assert set(rows) == set(hand)
    for name, h in hand.items():
        assert rows[name]["выручка_со_скидкой"] == pytest.approx(h["выручка"], abs=0.01)
        assert rows[name]["чеков"] == h["чеков"]
    dishes = by_hand(demo, ["Ресторан А"], d1, d2, key=lambda x: x["DishName"])
    r = await tool(ctx, "sales_breakdown", {"date_from": d1.isoformat(), "date_to": d2.isoformat(),
                                            "group_by": "dish", "limit": 300})
    got = {x["dish"]: x for x in r["строки"]}
    for name, h in dishes.items():
        assert got[name]["выручка_со_скидкой"] == pytest.approx(h["выручка"], abs=0.01)
        assert got[name]["блюд_шт"] == pytest.approx(h["блюд"])
    total = by_hand(demo, ["Ресторан А"], d1, d2)[None]
    assert sum(x["выручка_со_скидкой"] for x in got.values()) == pytest.approx(total["выручка"], abs=0.05)
