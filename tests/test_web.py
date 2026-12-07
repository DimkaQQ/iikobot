"""Веб-приложение: вход (Telegram Mini App, ссылка через бота, демо), данные, выгрузки, ассистент."""
import hashlib
import hmac
import json
import time
from datetime import date, timedelta
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest
from aiohttp.test_utils import TestClient, TestServer

from iikobot.assistant import Answer
from iikobot.config import OrgConfig, Settings
from iikobot.demo import OTHER_DEP
from iikobot.services import Services
from iikobot.web.server import WebApp, check_init_data

TOKEN = "123456:TEST-TOKEN"
ORG = OrgConfig(restaurant="Ресторан А", chain_name="Сеть", chain_departments=["Ресторан А", "Ресторан Б"],
                allowed_departments=["Ресторан А", "Ресторан Б"], upsell_groups=["Десерты"])


def init_data(user_id: int, token: str = TOKEN, age: int = 0) -> str:
    pairs = {"auth_date": str(int(time.time()) - age), "query_id": "AAH",
             "user": json.dumps({"id": user_id, "first_name": "Анна", "last_name": "Иванова"}, ensure_ascii=False)}
    check = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    pairs["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return urlencode(pairs)


@pytest.fixture
async def client(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    s = Settings("", "", "", True, "m", TOKEN, {111}, ORG, demo=True)
    svc = Services(s)
    bot = SimpleNamespace(username="test_bot", sent=[])

    async def send_document(chat_id, data, name, caption=""):
        bot.sent.append((chat_id, name, len(data)))
    bot.send_document = send_document
    web = WebApp(s, svc, bot=bot)
    c = TestClient(TestServer(web.app))
    await c.start_server()
    c.web, c.svc, c.bot = web, svc, bot
    yield c
    await c.close()
    await svc.close()


async def login(c, uid=111):
    r = await c.post("/api/auth/telegram", json={"init_data": init_data(uid)})
    assert r.status == 200, await r.text()
    return {"Authorization": "Bearer " + (await r.json())["token"]}


def test_init_data_signature():
    assert check_init_data(init_data(5), TOKEN)["id"] == 5
    with pytest.raises(PermissionError):
        check_init_data(init_data(5, token="other:token"), TOKEN)
    with pytest.raises(PermissionError):
        check_init_data(init_data(5, age=3 * 86400), TOKEN)
    tampered = init_data(5).replace("%D0%90%D0%BD%D0%BD%D0%B0", "X")
    with pytest.raises(PermissionError):
        check_init_data(tampered, TOKEN)


async def test_auth_rules(client):
    assert (await client.get("/api/me")).status == 401
    r = await client.post("/api/auth/telegram", json={"init_data": init_data(999)})
    assert r.status == 403 and "999" in (await r.json())["error"]
    h = await login(client)
    me = await (await client.get("/api/me", headers=h)).json()
    assert me["user"]["id"] == 111 and me["org"]["departments"] == ["Ресторан А", "Ресторан Б"]
    assert me["features"]["telegram_send"] is True
    bad = h["Authorization"][:-3] + "abc"
    assert (await client.get("/api/me", headers={"Authorization": bad})).status == 401


async def test_login_via_bot_link(client):
    r = await (await client.post("/api/auth/link")).json()
    assert r["url"].startswith("https://t.me/test_bot?start=web_")
    assert (await (await client.get(f"/api/auth/link/{r['code']}")).json())["status"] == "pending"
    assert client.web.approve_login(r["code"], 111, "Анна")
    ok = await (await client.get(f"/api/auth/link/{r['code']}")).json()
    assert ok["status"] == "ok" and ok["token"]
    assert (await client.get("/api/me", headers={"Authorization": "Bearer " + ok["token"]})).status == 200
    assert (await (await client.get(f"/api/auth/link/{r['code']}")).json())["status"] == "expired"  # одноразовая


async def test_dev_login_only_local_demo(client):
    assert (await client.post("/api/auth/dev")).status == 200
    assert (await client.post("/api/auth/dev", headers={"X-Forwarded-For": "1.2.3.4"})).status == 403


async def test_data_same_tools_and_access(client):
    h = await login(client)
    d2 = (date.today() - timedelta(days=1)).isoformat()
    d1 = (date.today() - timedelta(days=7)).isoformat()
    r = await client.post("/api/data/sales_summary", headers=h,
                          json={"date_from": d1, "date_to": d2, "departments": ["Ресторан А", "Ресторан Б"]})
    d = await r.json()
    assert r.status == 200 and d["result_id"].startswith("R")
    total = d["итого"]["выручка_со_скидкой"]
    assert abs(sum(x["выручка_со_скидкой"] for x in d["по_подразделениям"]) - total) < 0.01
    r = await client.post("/api/data/sales_summary", headers=h,
                          json={"date_from": d1, "date_to": d2, "departments": [OTHER_DEP]})
    assert r.status == 400
    assert (await client.post("/api/data/iiko_api_call", headers=h, json={})).status == 404   # запись — только через бота
    r = await client.post("/api/data/sales_breakdown", headers=h,
                          json={"date_from": d1, "date_to": d2, "group_by": "dish", "limit": 3})
    rows = (await r.json())["строки"]
    assert len(rows) > 3  # веб получает полную таблицу, обрезка — только для модели


async def test_exports(client):
    h = await login(client)
    d2 = (date.today() - timedelta(days=1)).isoformat()
    d = await (await client.post("/api/data/menu_abc", headers=h, json={"date_from": d2, "date_to": d2})).json()
    body = {"title": "Меню", "sections": [{"title": "ABC", "result_id": d["result_id"]}]}
    r = await (await client.post("/api/export/xlsx", headers=h, json=body)).json()
    f = await client.get(r["url"])
    assert f.status == 200 and (await f.read())[:2] == b"PK"
    assert (await client.post("/api/export/telegram", headers=h, json=body)).status == 200
    assert client.bot.sent and client.bot.sent[0][0] == 111
    r = await client.post("/api/export/xlsx", headers=h, json={"title": "x", "sections": [{"result_id": "R999"}]})
    assert r.status == 400


async def test_chat_uses_shared_assistant(client, monkeypatch):
    h = await login(client)
    seen = []

    async def ask(key, text):
        seen.append((key, text))
        return Answer("Выручка 100 ₽", [])
    monkeypatch.setattr(client.svc, "ask", ask)
    r = await (await client.post("/api/chat", headers=h, json={"text": "сколько вчера", "voice": True})).json()
    assert r["text"] == "Выручка 100 ₽"
    assert seen == [("web:111", "(голосовое сообщение, расшифровка) сколько вчера")]
    await client.post("/api/chat", headers=h, json={"text": "отчёт", "thread": "report", "fresh": True})
    assert seen[-1][0] == "web:111:report"


async def test_static_and_pwa(client):
    html = await (await client.get("/")).text()
    assert "__V__" not in html and client.web.version in html
    m = await (await client.get("/manifest.webmanifest")).json()
    assert m["display"] == "standalone" and any(i["purpose"] == "maskable" for i in m["icons"])
    sw = await client.get("/sw.js")
    assert sw.status == 200 and client.web.version in await sw.text()
    for path in ("/assets/app.css", "/assets/js/app.js", "/assets/js/views.js", "/assets/vendor/charts.js",
                 "/assets/icons/icon-192.png", "/assets/fonts/onest-cyrillic-wght-normal.woff2"):
        assert (await client.get(path)).status == 200, path
