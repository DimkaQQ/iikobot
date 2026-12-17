"""Режим сервиса (SaaS): регистрация, изоляция компаний, подписка, панель владельца сервиса."""
from datetime import date, timedelta
from types import SimpleNamespace

import pytest
from aiohttp.test_utils import TestClient, TestServer

from iikobot.config import OrgConfig, Settings
from iikobot.saas import Hub, Vault, check_iiko_url, org_from_tenant
from iikobot.web.server import WebApp
from tests.test_web import TOKEN, init_data

ADMIN = 900


@pytest.fixture
def saas_env(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    monkeypatch.setenv("SAAS_MODE", "true")
    monkeypatch.setenv("SAAS_ADMINS", str(ADMIN))
    monkeypatch.setenv("SAAS_SUPPORT", "@support")
    monkeypatch.setenv("SAAS_SIGNUP_PER_MIN", "100")
    monkeypatch.setenv("DB_PATH", str(tmp_path / "iikobot.db"))
    monkeypatch.delenv("SAAS_SECRET_KEY", raising=False)
    monkeypatch.chdir(tmp_path)
    return tmp_path


def base_settings(org: OrgConfig | None = None, demo: bool = False, url: str = "") -> Settings:
    return Settings(url, "", "", True, "m", TOKEN, set(), org or OrgConfig(), demo=demo)


@pytest.fixture
async def saas(saas_env):
    hub = Hub(base_settings(), root=saas_env / "data")
    bot = SimpleNamespace(username="test_bot", sent=[])
    web = WebApp(hub.base, hub.proxy, bot=bot, hub=hub)
    c = TestClient(TestServer(web.app))
    await c.start_server()
    c.web, c.hub = web, hub
    yield c
    await c.close()
    await hub.close()


async def login(c, uid):
    r = await c.post("/api/auth/telegram", json={"init_data": init_data(uid)})
    assert r.status == 200, await r.text()
    return {"Authorization": "Bearer " + (await r.json())["token"]}


def test_vault_roundtrip(tmp_path, monkeypatch):
    monkeypatch.delenv("SAAS_SECRET_KEY", raising=False)
    v = Vault(tmp_path / "k" / "secret.key")
    token = v.encrypt("пароль")
    assert "пароль" not in token and v.decrypt(token) == "пароль"
    assert Vault(tmp_path / "k" / "secret.key").decrypt(token) == "пароль"       # ключ сохранён в файле
    monkeypatch.setenv("SAAS_SECRET_KEY", "другой")
    with pytest.raises(ValueError):
        Vault(tmp_path / "k" / "secret.key").decrypt(token)


@pytest.mark.parametrize("url", ["http://localhost:8080", "https://127.0.0.1", "http://10.0.0.5",
                                 "http://169.254.169.254/latest", "http://192.168.1.1", "https://[::1]",
                                 "ftp://iiko.example.com", "https://user:pw@example.com", "https://example.com?x=1"])
def test_iiko_url_rejects_internal(url, monkeypatch):
    monkeypatch.delenv("SAAS_ALLOW_PRIVATE_IIKO", raising=False)
    with pytest.raises(ValueError):
        check_iiko_url(url)


def test_iiko_url_normalized(monkeypatch):
    monkeypatch.setenv("SAAS_ALLOW_PRIVATE_IIKO", "true")
    assert check_iiko_url("rest.iiko.it/resto/api/") == "https://rest.iiko.it"
    assert check_iiko_url("http://10.0.0.5:8080") == "http://10.0.0.5:8080"


def test_org_from_tenant():
    from iikobot.saas import Tenant
    one = org_from_tenant(Tenant(id="a", name="Кафе", owner=1, departments=["Кафе 1"]))
    assert one.restaurant == "Кафе 1" and not one.chain_departments
    many = org_from_tenant(Tenant(id="b", name="Сеть", owner=1, departments=["А", "Б"],
                                  org={"upsell_groups": ["Десерты"], "abc_a": 70}))
    assert many.chain_departments == ["А", "Б"] and many.upsell_groups == ["Десерты"] and many.abc_a == 70


async def test_signup_demo_and_isolation(saas):
    a, b = await login(saas, 1), await login(saas, 2)
    me = await (await saas.get("/api/me", headers=a)).json()
    assert me["saas"]["tenant"] is None and me["saas"]["plans"]
    assert (await saas.get("/api/reports/templates", headers=a)).status == 409

    r = await saas.post("/api/signup", headers=a, json={"demo": True, "name": "Кафе Анны", "contact": "+7 700"})
    assert r.status == 200, await r.text()
    ta = (await r.json())["tenant"]
    assert ta["status"] == "trial" and ta["active"] and ta["days_left"] >= 1
    r = await saas.post("/api/signup", headers=b, json={"demo": True, "name": "Бар Бориса"})
    tb = (await r.json())["tenant"]
    assert ta["id"] != tb["id"]

    me_a = await (await saas.get("/api/me", headers=a)).json()
    assert me_a["saas"]["tenant"]["name"] == "Кафе Анны" and me_a["saas"]["director"]
    assert (await saas.get("/api/reports/templates", headers=a)).status == 200

    # у каждой компании свои люди: директор А не видит людей Б
    acc_a = await (await saas.get("/api/access", headers=a)).json()
    ids = {m["id"] for m in acc_a["members"]}
    assert 1 in ids and 2 not in ids
    assert saas.hub.services(ta["id"]) is not saas.hub.services(tb["id"])
    assert saas.hub.services(ta["id"]).data_dir != saas.hub.services(tb["id"]).data_dir

    # настройки компании меняет только её директор
    r = await saas.post("/api/tenant", headers=a, json={"name": "Кафе Анны 2", "settings": {"upsell_groups": ["Десерты"]}})
    assert r.status == 200, await r.text()
    assert saas.hub.tenant(ta["id"]).org["upsell_groups"] == ["Десерты"]
    assert saas.hub.tenant(tb["id"]).org.get("upsell_groups") is None
    r = await saas.post("/api/tenant", headers=a, json={"settings": {"plans": {"2026-13": {"А": 1}}}})
    assert r.status == 400


async def test_invite_joins_other_tenant(saas):
    a = await login(saas, 1)
    await saas.post("/api/signup", headers=a, json={"demo": True, "name": "Кафе"})
    tid = saas.hub.choose(1).id
    svc = saas.hub.services(tid)
    code = svc.access.invite("manager", ["Ресторан А"], "Олег", 1, ["Ресторан А", "Ресторан Б"])
    t, mem = saas.hub.accept_invite(code, 5, "Олег")
    assert t.id == tid and mem is not None
    assert saas.hub.choose(5).id == tid
    c = await login(saas, 5)
    me = await (await saas.get("/api/me", headers=c)).json()
    assert me["saas"]["tenant"]["id"] == tid and not me["saas"]["director"]
    assert "iiko_url" not in me["saas"]["tenant"]                  # управляющему — без адреса и логина iiko
    assert (await saas.post("/api/tenant", headers=c, json={"name": "x"})).status == 403


async def test_expired_and_admin(saas):
    a, boss, other = await login(saas, 1), await login(saas, ADMIN), await login(saas, 3)
    await saas.post("/api/signup", headers=a, json={"demo": True, "name": "Кафе"})
    tid = saas.hub.choose(1).id

    assert (await saas.get("/api/admin/tenants", headers=a)).status == 403
    assert (await saas.get("/api/admin/tenants", headers=other)).status == 403
    data = await (await saas.get("/api/admin/tenants", headers=boss)).json()
    assert [r["id"] for r in data["tenants"]] == [tid] and data["summary"]["на_пробном"] == 1

    yesterday = (date.today() - timedelta(days=1)).isoformat()
    r = await saas.post(f"/api/admin/tenants/{tid}", headers=boss, json={"action": "paid_until", "date": yesterday})
    assert r.status == 200
    r = await saas.get("/api/reports/templates", headers=a)
    assert r.status == 402 and "@support" in (await r.json())["error"]
    assert (await saas.get("/api/me", headers=a)).status == 200        # «Подписка» видна и после окончания

    r = await saas.post(f"/api/admin/tenants/{tid}", headers=boss, json={"action": "plan", "plan": "ai"})
    r = await saas.post(f"/api/admin/tenants/{tid}", headers=boss, json={"action": "extend", "days": 30})
    t = (await r.json())["tenant"]
    assert t["status"] == "active" and t["plan"] == "ai" and t["active"]
    assert t["paid_until"] == (date.today() + timedelta(days=29)).isoformat()
    assert (await saas.get("/api/reports/templates", headers=a)).status == 200
    assert saas.hub.services(tid).usage.daily_limit == 30

    r = await saas.post(f"/api/admin/tenants/{tid}", headers=boss, json={"action": "plan", "plan": "reports"})
    me = await (await saas.get("/api/me", headers=a)).json()
    assert me["features"]["assistant"] is False                       # на «Отчётах» ассистента нет

    await saas.post(f"/api/admin/tenants/{tid}", headers=boss, json={"action": "delete"})
    me = await (await saas.get("/api/me", headers=a)).json()
    assert me["saas"]["tenant"] is None


async def test_signup_check_rejects_internal_url(saas, monkeypatch):
    monkeypatch.delenv("SAAS_ALLOW_PRIVATE_IIKO", raising=False)
    a = await login(saas, 1)
    r = await saas.post("/api/signup/check", headers=a,
                        json={"iiko_url": "http://127.0.0.1:9000", "login": "x", "password": "y"})
    assert r.status == 400
    r = await saas.post("/api/signup", headers=a, json={"name": "Кафе", "iiko_url": "https://example.com",
                                                        "login": "x", "password": "y", "departments": ["А"]})
    assert r.status == 400 and "связи" in (await r.json())["error"]


async def test_password_encrypted_and_tenant_limit(saas_env, monkeypatch):
    monkeypatch.setenv("SAAS_MAX_TENANTS_PER_USER", "1")
    hub = Hub(base_settings(), root=saas_env / "data")
    try:
        t = hub.create(7, "Ира", "Кафе", iiko_url="https://x.iiko.it", iiko_login="u", iiko_password="секрет",
                       departments=["Зал"])
        raw = (saas_env / "data" / "saas" / "tenants.json").read_text(encoding="utf-8")
        assert "секрет" not in raw and t.iiko_password
        assert hub.settings_for(t).iiko_password == "секрет"
        with pytest.raises(ValueError):
            hub.create(7, "Ира", "Второе", demo=True, departments=["А"])
        # после перезапуска — те же компании и люди
        await hub.close()
        hub = Hub(base_settings(), root=saas_env / "data")
        assert hub.choose(7).id == t.id and hub.services(t.id).is_admin(7)
    finally:
        await hub.close()


async def test_import_legacy(saas_env):
    org = OrgConfig(restaurant="", chain_name="Моя сеть", chain_departments=["Ресторан А", "Ресторан Б"],
                    allowed_departments=["Ресторан А", "Ресторан Б"], upsell_groups=["Десерты"])
    hub = Hub(base_settings(org, demo=True), root=saas_env / "data")
    try:
        t = hub.import_legacy({11})
        assert t is not None and t.status == "active" and t.name == "Моя сеть"
        assert t.data_dir == str(saas_env / "data")                # прежние данные остаются на месте
        assert hub.choose(11).id == t.id and hub.services(t.id).is_admin(11)
        assert hub.import_legacy({11}) is None                     # второй раз — ничего
    finally:
        await hub.close()


async def test_demo_tenant_gets_data(saas):
    a = await login(saas, 1)
    await saas.post("/api/signup", headers=a, json={"demo": True, "name": "Кафе"})
    d2 = (date.today() - timedelta(days=1)).isoformat()
    d1 = (date.today() - timedelta(days=7)).isoformat()
    r = await saas.post("/api/data/sales_summary", headers=a,
                        json={"date_from": d1, "date_to": d2, "departments": ["Ресторан А", "Ресторан Б"]})
    assert r.status == 200, await r.text()
    assert (await r.json())["итого"]["выручка_со_скидкой"] > 0


async def test_bot_access_follows_tenant(saas_env):
    from iikobot.telegram_bot import IikoBot
    hub = Hub(base_settings(), root=saas_env / "data")
    try:
        bot = IikoBot(hub.base, hub=hub)
        hub.enter(1)
        assert not bot.user_allowed(1) and "регистрацию" in bot.saas_hint(1)
        t = hub.create(1, "Анна", "Кафе", demo=True, departments=["Ресторан А"])
        hub.enter(1)
        assert bot.user_allowed(1) and bot.svc.org.restaurant == "Ресторан А"
        hub.enter(2)
        assert not bot.user_allowed(2)                       # чужой человек — не в этой компании
        hub.update(t.id, paid_until=(date.today() - timedelta(days=1)).isoformat())
        hub.enter(1)
        assert not bot.user_allowed(1) and "закончился" in bot.saas_hint(1)
    finally:
        await hub.close()


async def test_catalog_from_own_iiko(saas):
    a = await login(saas, 1)
    await saas.post("/api/signup", headers=a, json={"demo": True, "name": "Кафе"})
    r = await saas.get("/api/tenant/catalog", headers=a)
    assert r.status == 200, await r.text()
    d = await r.json()
    assert d["groups"] and d["dishes"] and all("share" in g for g in d["groups"])
    b = await login(saas, 2)
    assert (await saas.get("/api/tenant/catalog", headers=b)).status == 409       # без компании — нельзя
