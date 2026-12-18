"""Poster: мост «как iiko» по документации dev.joinposter.com (поддельный Poster отвечает форматом из документации)."""
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
import pytest

from iikobot.iiko_client import IikoClient
from iikobot.poster import BRIDGE_URL, PosterBridge, probe_poster
from tests.test_saas import login, saas, saas_env  # noqa: F401 — фикстуры

TOKEN = "687409:4164553abf6a031302898da7800b59fb"
TZ = "Asia/Almaty"
DAY = date.today() - timedelta(days=1)


def ms(d: date, hour: int) -> str:
    return str(int(datetime(d.year, d.month, d.day, hour, 15, tzinfo=ZoneInfo(TZ)).timestamp() * 1000))


class FakePoster:
    """Ответы в формате документации: суммы чека в копейках, строки — строками."""

    def __init__(self):
        self.calls = []
        self.paid = 1450000          # оплаты за DAY в копейках: 10 000 ₸ + 4 500 ₸

    def receipts(self, d: date):
        if d != DAY:
            return []
        return [
            {"transaction_id": "101", "date_start": ms(d, 13), "date_close": ms(d, 14), "status": "2", "guests_count": "2",
             "discount": "0", "pay_type": "2", "payed_cash": "0", "payed_card": "1000000", "payed_bonus": "0",
             "payed_cert": "0", "payed_third_party": "0", "payed_sum": "1000000", "tip_sum": "0", "sum": "1000000",
             "spot_id": "1", "name": "Айгерим", "user_id": "3", "service_mode": "1",
             "products": [{"product_id": "10", "num": "2", "product_price": "300000", "payed_sum": "600000"},
                          {"product_id": "20", "num": "1", "product_price": "400000", "payed_sum": "400000"}]},
            {"transaction_id": "102", "date_start": ms(d, 20), "date_close": ms(d, 21), "status": "2", "guests_count": "1",
             "discount": "10", "pay_type": "3", "payed_cash": "180000", "payed_card": "270000", "payed_bonus": "0",
             "payed_cert": "0", "payed_third_party": "0", "payed_sum": "450000", "tip_sum": "0", "sum": "500000",
             "spot_id": "2", "name": "Ержан", "user_id": "4", "service_mode": "3",
             "products": [{"product_id": "20", "num": "1", "product_price": "400000"},
                          {"product_id": "30", "num": "1", "product_price": "100000"}]},
        ]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        m, q = request.url.path.rsplit("/", 1)[-1], request.url.params
        self.calls.append((m, dict(q)))
        if q.get("token") != TOKEN:
            return httpx.Response(200, json={"error": {"code": 11, "message": "Bad access token"}})
        if m == "access.getSpots":
            return httpx.Response(200, json={"response": [{"spot_id": "1", "spot_name": "Кофейня на Абая", "storages": []},
                                                          {"spot_id": "2", "spot_name": "Кофейня на Достык", "storages": []}]})
        if m == "access.getEmployees":
            return httpx.Response(200, json={"response": [{"user_id": 3, "name": "Айгерим", "user_type": 0},
                                                          {"user_id": 4, "name": "Ержан", "user_type": 0}]})
        if m == "menu.getWorkshops":
            return httpx.Response(200, json={"response": [{"workshop_id": "1", "workshop_name": "Кухня"},
                                                          {"workshop_id": "2", "workshop_name": "Бар"}]})
        if m == "menu.getProducts":
            return httpx.Response(200, json={"response": [
                {"product_id": "10", "product_name": "Лагман", "category_name": "Горячее", "workshop": "1", "cost": "90000",
                 "spots": [{"spot_id": "1", "price": "300000"}]},
                {"product_id": "20", "product_name": "Капучино", "category_name": "Кофе", "workshop": "2", "cost": "40000",
                 "spots": [{"spot_id": "1", "price": "400000"}]},
                {"product_id": "30", "product_name": "Круассан", "category_name": "Выпечка", "workshop": "1", "cost": "30000",
                 "spots": [{"spot_id": "1", "price": "100000"}]}]})
        if m == "dash.getPaymentsReport":
            return httpx.Response(200, json={"response": {"days": [{"date": DAY.isoformat(), "payed_sum_sum": str(self.paid)}],
                                                          "total": {"payed_sum_sum": self.paid}}})
        if m == "dash.getSpotsSales":
            return httpx.Response(200, json={"response": {"revenue": 0}})
        if m == "dash.getTransactions":
            d = datetime.strptime(q["dateFrom"], "%Y%m%d").date()
            assert q["dateFrom"] == q["dateTo"] and q["include_products"] == "true" and q["status"] == "2"
            return httpx.Response(200, json={"response": self.receipts(d)})
        return httpx.Response(200, json={"error": {"code": 20, "message": "no rights"}})


@pytest.fixture
def poster(monkeypatch):
    fake = FakePoster()
    monkeypatch.setenv("REPORT_TZ", TZ)
    monkeypatch.setattr(PosterBridge, "default_transport", httpx.MockTransport(fake))
    return fake


def olap_body(gb, aggs, d1=DAY, d2=DAY, filters=None):
    f = {"OpenDate.Typed": {"filterType": "DateRange", "periodType": "CUSTOM", "from": d1.isoformat(),
                            "to": d2.isoformat(), "includeHigh": True}}
    f.update(filters or {})
    return gb, aggs, f


async def test_bridge_answers_like_iiko(poster):
    c = IikoClient(BRIDGE_URL, "poster", "poster", transport=PosterBridge(TOKEN))
    try:
        deps = await c.departments()
        assert sorted(x["name"] for x in deps) == ["Кофейня на Абая", "Кофейня на Достык"]
        assert {e["name"] for e in await c.employees()} == {"Айгерим", "Ержан"}
        rows = await c.olap("SALES", ["Department"], ["DishSumInt", "DishDiscountSumInt", "UniqOrderId.OrdersCount",
                                                      "GuestNum", "ProductCostBase.ProductCost"], DAY, DAY)
        by = {r["Department"]: r for r in rows}
        a, b = by["Кофейня на Абая"], by["Кофейня на Достык"]
        assert a["DishDiscountSumInt"] == 10000 and a["UniqOrderId.OrdersCount"] == 1 and a["GuestNum"] == 2
        assert a["ProductCostBase.ProductCost"] == 900 * 2 + 400                # себестоимость из меню
        assert b["DishSumInt"] == 5000 and b["DishDiscountSumInt"] == 4500      # скидка 10%
        dishes = {r["DishName"]: r for r in await c.olap("SALES", ["DishName", "DishGroup", "DishCategory"],
                                                        ["DishAmountInt", "DishDiscountSumInt"], DAY, DAY)}
        assert dishes["Лагман"]["DishAmountInt"] == 2 and dishes["Лагман"]["DishCategory"] == "Кухня"
        assert dishes["Лагман"]["DishDiscountSumInt"] == 6000
        assert dishes["Капучино"]["DishAmountInt"] == 2 and dishes["Капучино"]["DishGroup"] == "Кофе"
        pays = {r["PayTypes"]: r["DishDiscountSumInt"] for r in await c.olap("SALES", ["PayTypes"], ["DishDiscountSumInt"], DAY, DAY)}
        assert pays == {"Банковские карты": 10000 + 2700, "Наличные": 1800}     # смешанная оплата делится
        hours = {r["HourOpen"] for r in await c.olap("SALES", ["HourOpen"], ["DishDiscountSumInt"], DAY, DAY)}
        assert hours == {"13", "20"}                                            # время — по часовому поясу отчётов
        w = await c.olap("SALES", ["OrderWaiter.Name"], ["DishDiscountSumInt"], DAY, DAY,
                         {"Department": {"filterType": "IncludeValues", "values": ["Кофейня на Достык"]}})
        assert w == [{"OrderWaiter.Name": "Ержан", "DishDiscountSumInt": 4500}]
        with pytest.raises(Exception, match="Poster"):
            await c.call("GET", "/v2/cashshifts/list")                          # чего в Poster нет — понятная ошибка
    finally:
        await c.close()


async def test_probe_poster(poster):
    assert (await probe_poster(TOKEN))["departments"] == ["Кофейня на Абая", "Кофейня на Достык"]
    with pytest.raises(ValueError, match="токен"):
        await probe_poster("1:wrong")
    with pytest.raises(ValueError, match="Токен|токен"):
        await probe_poster("без двоеточия")


async def test_saas_signup_with_poster(saas, poster):
    a = await login(saas, 1)
    r = await saas.post("/api/signup/check", headers=a, json={"system": "poster", "token": TOKEN})
    assert r.status == 200, await r.text()
    assert (await r.json())["departments"] == ["Кофейня на Абая", "Кофейня на Достык"]
    r = await saas.post("/api/signup", headers=a, json={"name": "Кофейни", "contact": "+77000000000", "system": "poster",
                                                       "token": TOKEN, "departments": ["Кофейня на Абая"]})
    assert r.status == 200, await r.text()
    t = saas.hub.registry.all()[0]
    assert t.iiko_url == "poster://" and TOKEN not in t.iiko_password       # токен хранится зашифрованным
    r = await saas.post("/api/data/sales_summary", headers=a,
                        json={"date_from": DAY.isoformat(), "date_to": DAY.isoformat(), "departments": ["Кофейня на Абая"]})
    assert r.status == 200, await r.text()
    assert (await r.json())["итого"]["выручка_со_скидкой"] == 10000
    # смена токена: пустое поле — остаётся прежний
    r = await saas.post("/api/tenant/iiko", headers=a, json={"system": "poster", "token": ""})
    assert r.status == 200, await r.text()


async def test_app_screens_on_poster(saas, poster):
    a = await login(saas, 1)
    await saas.post("/api/signup", headers=a, json={"name": "Кофейни", "contact": "+77000000000", "system": "poster",
                                                   "token": TOKEN, "departments": ["Кофейня на Абая", "Кофейня на Достык"]})
    span = {"date_from": (DAY - timedelta(days=6)).isoformat(), "date_to": DAY.isoformat()}
    out = {}
    for tool, extra in [("sales_breakdown", {"group_by": "waiter"}), ("sales_breakdown", {"group_by": "dish"}),
                        ("sales_breakdown", {"group_by": "pay_type"}), ("menu_abc", {}), ("waiter_performance", {}),
                        ("list_employees", {}), ("deleted_items", {}), ("cash_shifts", {}), ("store_balances", {}),
                        ("employee_attendance", {})]:
        r = await saas.post(f"/api/data/{tool}", headers=a, json={**span, **extra})
        out[f"{tool}{extra}"] = (r.status, (await r.text())[:300])
    for k in ("sales_breakdown{'group_by': 'waiter'}", "sales_breakdown{'group_by': 'dish'}", "sales_breakdown{'group_by': 'pay_type'}", "menu_abc{}", "waiter_performance{}"):
        assert out[k][0] == 200, (k, out[k])


async def test_reconcile_with_poster_report(poster):
    from iikobot.poster import reconcile
    b = PosterBridge(TOKEN)
    try:
        rows = await reconcile(b, DAY - timedelta(days=1), DAY)
        assert rows[-1] == {"дата": DAY.isoformat(), "чеков": 2, "выручка_бота": 14500, "оплаты_poster": 14500,
                            "разница": 0, "разница_%": 0, "ok": True}
        assert rows[0]["ok"] and rows[0]["чеков"] == 0          # пустой день: 0 = 0
        poster.paid = 1600000
        b._days.clear()
        assert not (await reconcile(b, DAY, DAY))[0]["ok"]       # расхождение больше 1% видно
    finally:
        await b.aclose()


async def test_poster_cli(poster, monkeypatch, capsys):
    from iikobot.poster import _main
    monkeypatch.setenv("POSTER_TOKEN", TOKEN)
    monkeypatch.setenv("ENV_FILE", "/nonexistent")
    assert await _main(["--days", "2"]) == 0
    out = capsys.readouterr().out
    assert "Кофейня на Абая" in out and "Всё сходится" in out and TOKEN not in out


async def test_poster_cli_by_tenant_name(saas, poster, monkeypatch, capsys):
    from iikobot.poster import _main
    a = await login(saas, 1)
    await saas.post("/api/signup", headers=a, json={"name": "Кофейни Тюльпан", "contact": "+77000000000", "system": "poster",
                                                   "token": TOKEN, "departments": ["Кофейня на Абая"]})
    monkeypatch.setenv("SAAS_DATA", str(saas.hub.root))
    monkeypatch.setenv("ENV_FILE", "/nonexistent")
    monkeypatch.delenv("POSTER_TOKEN", raising=False)
    assert await _main(["--days", "1", "--tenant", "кофейни тюльпан"]) == 0
    with pytest.raises(SystemExit, match="не найдена"):
        await _main(["--tenant", "Чужая"])
