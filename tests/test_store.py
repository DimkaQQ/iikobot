"""Своя база истории: отчёты из базы должны совпадать с отчётами напрямую из iiko — до копейки."""
from datetime import date, timedelta

import pytest

from iikobot.config import OrgConfig
from iikobot.demo import DemoIiko, DemoServer
from iikobot.iiko_client import IikoClient
from iikobot.store import HistoryStore, HistorySync
from iikobot.tools import ResultStore, ToolContext, call_tool

ORG = OrgConfig(restaurant="Ресторан А", chain_name="Сеть", chain_departments=["Ресторан А", "Ресторан Б"],
                allowed_departments=["Ресторан А", "Ресторан Б"], upsell_groups=["Десерты", "Напитки"])
CHAIN = ["Ресторан А", "Ресторан Б"]


@pytest.fixture
async def env(tmp_path, monkeypatch):
    monkeypatch.setenv("HISTORY_DAYS", "100")
    monkeypatch.setenv("HISTORY_PAUSE_SECONDS", "0")
    demo = DemoIiko(CHAIN)
    srv = DemoServer(demo)
    plain = IikoClient(srv.url, "demo", "demo")            # всегда напрямую из iiko
    local = IikoClient(srv.url, "demo", "demo")            # с базой
    local.local = HistoryStore(tmp_path / "h.db")
    sync = HistorySync(local, local.local, CHAIN)
    loaded = await sync.run_once()
    assert loaded["orders"] > 0 and loaded["items"] > 0
    yield demo, plain, local, sync
    await plain.close()
    await local.close()
    local.local.close()
    srv.stop()


def same(a, b, path=""):
    """Рекурсивное сравнение результатов инструментов; числа — до 0,01, порядок строк таблиц не важен."""
    if isinstance(a, dict):
        assert set(a) - {"result_id"} == set(b) - {"result_id"}, path
        for k in a:
            if k != "result_id":
                same(a[k], b[k], f"{path}.{k}")
    elif isinstance(a, list):
        assert len(a) == len(b), path
        key = lambda x: repr(sorted(x.items())) if isinstance(x, dict) else repr(x)
        if a and isinstance(a[0], dict):
            a, b = sorted(a, key=key), sorted(b, key=key)
        for i, (x, y) in enumerate(zip(a, b)):
            same(x, y, f"{path}[{i}]")
    elif isinstance(a, float) or isinstance(b, float):
        assert a == pytest.approx(b, abs=0.011), path
    else:
        assert a == b, path


CASES = [
    ("sales_summary", {}),
    ("sales_summary", {"departments": CHAIN}),
    ("sales_breakdown", {"group_by": "dish", "limit": 300}),
    ("sales_breakdown", {"group_by": "dish_group", "departments": CHAIN}),
    ("sales_breakdown", {"group_by": "dish_category"}),
    ("sales_breakdown", {"group_by": "waiter", "limit": 300}),
    ("sales_breakdown", {"group_by": "hour"}),
    ("sales_breakdown", {"group_by": "day", "limit": 300}),
    ("sales_breakdown", {"group_by": "order_type"}),
    ("sales_breakdown", {"group_by": "department", "departments": CHAIN}),
    ("sales_breakdown", {"group_by": "dish", "group_by2": "waiter", "limit": 300}),
    ("sales_breakdown", {"group_by": "dish", "dish_groups": ["Десерты"], "compare_previous": True, "limit": 300}),
    ("waiter_performance", {}),
    ("menu_abc", {}),
    ("deleted_items", {}),
    ("deleted_items", {"group_by": "dish", "departments": CHAIN}),
]


@pytest.mark.parametrize("name,extra", CASES)
async def test_reports_from_database_equal_reports_from_iiko(env, name, extra):
    demo, plain, local, _ = env
    d2 = date.today() - timedelta(days=3)
    d1 = d2 - timedelta(days=40)                          # больше месяца, весь период окончательный
    args = {"date_from": d1.isoformat(), "date_to": d2.isoformat(), **extra}
    a = await call_tool(ToolContext(iiko=plain, org=ORG, store=ResultStore()), name, dict(args))
    before = len(demo.olap_bodies)
    b = await call_tool(ToolContext(iiko=local, org=ORG, store=ResultStore()), name, dict(args))
    same(a, b)
    if name != "waiter_performance":                    # допродажи считаются по чекам с фильтром — не из базы
        assert len(demo.olap_bodies) == before, f"{name}: должен был ответить из базы, без запроса в iiko"


async def test_recent_days_come_from_iiko_and_are_added(env):
    demo, plain, local, _ = env
    d2 = date.today() - timedelta(days=1)                 # вчера и позавчера ещё не окончательные
    d1 = d2 - timedelta(days=20)
    args = {"date_from": d1.isoformat(), "date_to": d2.isoformat(), "departments": CHAIN}
    a = await call_tool(ToolContext(iiko=plain, org=ORG, store=ResultStore()), "sales_summary", dict(args))
    before = len(demo.olap_bodies)
    b = await call_tool(ToolContext(iiko=local, org=ORG, store=ResultStore()), "sales_summary", dict(args))
    same(a, b)
    asked = demo.olap_bodies[before:]
    assert asked, "свежие дни должны прийти из iiko"
    for body in asked:                                     # в iiko — только хвост, а не весь период
        assert body["filters"]["OpenDate.Typed"]["from"] >= (date.today() - timedelta(days=FINAL_DAYS)).isoformat()


FINAL_DAYS = 2


async def test_old_periods_work_when_iiko_is_down(env):
    demo, plain, local, _ = env
    d2 = date.today() - timedelta(days=5)
    d1 = d2 - timedelta(days=30)
    args = {"date_from": d1.isoformat(), "date_to": d2.isoformat(), "compare_previous": False}
    a = await call_tool(ToolContext(iiko=plain, org=ORG, store=ResultStore()), "sales_summary", dict(args))
    local._olap_columns.clear()                            # как после перезапуска
    local._http.base_url = "http://127.0.0.1:9/resto/api"  # iiko недоступен
    b = await call_tool(ToolContext(iiko=local, org=ORG, store=ResultStore()), "sales_summary", dict(args))
    same(a, b)


async def test_other_restaurant_is_not_stored_and_not_answered_from_db(env):
    demo, plain, local, _ = env
    assert local.local.plan("SALES", ["Department"], ["DishDiscountSumInt"],
                            {"Department": {"filterType": "IncludeValues", "values": ["Другой ресторан группы"]}}) is None
    assert local.local.plan("SALES", ["Department"], ["DishDiscountSumInt"], None) is None   # без фильтра = все


async def test_nightly_resync_is_incremental(env):
    demo, _, local, sync = env
    from iikobot.store import TABLES
    # окно перезагрузки (по умолчанию 45 дней) — не больше трёх месяцев на таблицу, старые не трогаются
    before = len(demo.olap_bodies)
    await sync.run_once()
    assert len(TABLES) <= len(demo.olap_bodies) - before <= 3 * len(TABLES)
    # с коротким окном — только последний неокончательный кусок, по одному запросу на таблицу
    sync.refresh = 2
    before = len(demo.olap_bodies)
    await sync.run_once()
    assert len(demo.olap_bodies) - before == len(TABLES)
    st = local.local.status()
    assert st["orders"]["дней"] >= 99 and st["items"]["строк"] > 0


async def test_services_use_history_and_report_status(monkeypatch, tmp_path):
    from iikobot.config import Settings
    from iikobot.services import Services
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    s = Settings("", "", "", True, "claude-opus-5-5", "", {1}, ORG, demo=True)
    sv = Services(s)
    try:
        assert sv.iiko.local is sv.history
        assert sv.history_sync.departments == CHAIN
        assert "загружается" in sv.history_status()
    finally:
        await sv.close()
    monkeypatch.setenv("DB_ENABLED", "false")
    sv = Services(s)
    assert sv.history is None and sv.iiko.local is None and "выключена" in sv.history_status()
    await sv.close()


async def test_switch_from_demo_to_real_iiko_wipes_history(env, tmp_path):
    from iikobot.store import HistoryStore
    _, _, local, _ = env
    st = local.local
    assert st.has_data()
    assert st.check_source("demo")                      # данные есть, а откуда — неизвестно: стираем
    assert not st.has_data()
    await env[3].run_once()
    assert not st.check_source("demo") and st.has_data()        # тот же источник — не трогаем
    assert st.check_source("https://my.iiko.it|user") and not st.has_data()   # другой iiko — стираем
    assert not HistoryStore(tmp_path / "new.db").check_source("demo")         # пустая база — нечего стирать
