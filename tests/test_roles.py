"""Роли: директор видит всю сеть и управляет доступом, управляющий — только свои рестораны."""
from datetime import date, timedelta

import pytest

from iikobot.access import AccessBook, org_for
from tests.test_web import ORG, client, login  # noqa: F401 — фикстура веб-приложения


@pytest.fixture(autouse=True)
def _access_file(monkeypatch, tmp_path):
    monkeypatch.setenv("ACCESS_PATH", str(tmp_path / "access.json"))
    monkeypatch.setenv("REPORTS_PATH", str(tmp_path / "reports.json"))
    monkeypatch.setenv("DB_ENABLED", "false")


def week():
    y = date.today() - timedelta(days=1)
    return {"date_from": (y - timedelta(days=6)).isoformat(), "date_to": y.isoformat()}


def test_org_for_roles():
    d = org_for(ORG, "director")
    assert d.restaurant == "" and d.allowed_departments == ORG.allowed_departments
    m = org_for(ORG, "manager", ["Ресторан Б"])
    assert m.restaurant == "Ресторан Б" and m.allowed_departments == ["Ресторан Б"] and m.chain_departments == []


def test_book_rules(tmp_path):
    b = AccessBook(tmp_path / "a.json")
    b.save(1, "Директор", "director", [], ["Ресторан А"])
    with pytest.raises(ValueError):
        b.save(1, "", "manager", ["Ресторан А"], ["Ресторан А"])   # единственного директора не понизить
    with pytest.raises(ValueError):
        b.save(2, "", "manager", [], ["Ресторан А"])               # управляющему нужен ресторан
    with pytest.raises(ValueError):
        b.save(2, "", "manager", ["Чужой"], ["Ресторан А"])
    code = b.invite("manager", ["Ресторан А"], "Олег", 1, ["Ресторан А"])
    assert b.accept(code, 7, "Олег Т.").restaurants == ["Ресторан А"]
    assert b.accept(code, 8, "Второй") is None                     # ссылка одноразовая
    assert AccessBook(tmp_path / "a.json").get(7).name == "Олег"   # сохранилось на диск


async def test_manager_sees_only_own_restaurant(client):  # noqa: F811
    director = await login(client, 111)
    r = await client.post("/api/access/invites", json={"role": "manager", "restaurants": ["Ресторан Б"], "name": "Олег"},
                          headers=director)
    assert r.status == 200, await r.text()
    inv = await r.json()
    assert inv["url"].startswith("https://t.me/test_bot?start=inv_")
    client.svc.access.accept(inv["code"], 222, "Олег")
    client.svc.s.telegram_allowed_users.discard(222)              # пускает только список доступа

    # директор первым заполняет кэш тем же запросом — управляющему он не должен достаться
    r = await client.post("/api/data/sales_summary", json=week(), headers=director)
    assert set((await r.json())["подразделения"]) == {"Ресторан А", "Ресторан Б"}

    manager = await login(client, 222)
    me = await (await client.get("/api/me", headers=manager)).json()
    assert me["org"]["departments"] == ["Ресторан Б"] and me["user"]["role"] == "manager" and not me["user"]["admin"]
    r = await client.post("/api/data/sales_summary", json=week(), headers=manager)
    assert (await r.json())["подразделения"] == ["Ресторан Б"]
    r = await client.post("/api/data/sales_summary", json={**week(), "departments": ["Ресторан А"]}, headers=manager)
    assert r.status == 400
    assert (await client.get("/api/access", headers=manager)).status == 403


async def test_director_manages_people(client):  # noqa: F811
    director = await login(client, 111)
    r = await client.post("/api/access/members", json={"id": "333", "name": "Анна", "role": "manager",
                                                        "restaurants": ["Ресторан А"]}, headers=director)
    assert r.status == 200, await r.text()
    people = {m["id"]: m for m in (await r.json())["members"]}
    assert people[333]["restaurants"] == ["Ресторан А"] and people[111]["legacy"]
    assert (await client.get("/api/me", headers=await login(client, 333))).status == 200
    r = await client.delete("/api/access/members/333", headers=director)
    assert r.status == 200
    r = await client.post("/api/auth/telegram", json={"init_data": __import__("tests.test_web", fromlist=["x"]).init_data(333)})
    assert r.status == 403                                          # доступ убран


async def test_bot_lets_in_invited_manager(monkeypatch, tmp_path):
    from types import SimpleNamespace as NS

    from iikobot.config import Settings
    from iikobot.telegram_bot import IikoBot
    s = Settings("", "", "", True, "claude-opus-5-5", "123456:TEST", {1}, ORG, demo=True)
    b = IikoBot(s)
    try:
        assert not b.allowed(NS(from_user=NS(id=42)))
        b.svc.access.save(42, "Олег", "manager", ["Ресторан Б"], ["Ресторан А", "Ресторан Б"])
        assert b.allowed(NS(from_user=NS(id=42))) and not b.svc.is_admin(42)
        b.svc.act_as(42)
        assert b.svc.org.allowed_departments == ["Ресторан Б"] and b.svc.default_deps() == ["Ресторан Б"]
        assert b.svc.quick.org.restaurant == "Ресторан Б" and b.svc.assistant.org.restaurant == "Ресторан Б"
        b.svc.act_as(1)                                   # 1 — из .env, ADMIN_USERS пуст → директор
        assert b.svc.is_admin(1) and b.svc.default_deps() == ["Ресторан А", "Ресторан Б"]
    finally:
        await b.svc.close()
