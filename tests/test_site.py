"""Сайт для клиентов: «/» — лендинг (в режиме сервиса), приложение — на /app, заявки уходят владельцу в Telegram."""
import json

from tests.test_saas import ADMIN, saas, saas_env  # noqa: F401 — фикстуры
from tests.test_web import client  # noqa: F401 — фикстура


async def test_landing_and_app(saas):
    r = await saas.get("/")
    html = await r.text()
    assert r.status == 200 and "Mirelli Studio" in html and "__V__" not in html
    assert "—" not in html                                     # без длинных тире в текстах сайта
    r = await saas.get("/app")
    assert r.status == 200 and "/assets/js/app.js" in await r.text()
    for path in ("/site/site.css", "/site/site.js", "/site/brand/mirelli-logo.svg", "/site/brand/mirelli-card-back.png",
                 "/site/img/og.jpg"):
        assert (await saas.get(path)).status == 200, path
    r = await saas.get("/site/brand/")
    assert r.status == 200 and "mirelli-logo-2048.png" in await r.text()
    assert "Content-Security-Policy" in r.headers


async def test_site_info(saas, monkeypatch):
    monkeypatch.setenv("SITE_TELEGRAM", "@mirelli")
    monkeypatch.setenv("SITE_PHONE", "+7 700 000 00 00")
    d = await (await saas.get("/api/site")).json()
    assert d["contacts"] == {"telegram": "@mirelli", "phone": "+7 700 000 00 00"}
    assert d["trial_days"] > 0 and d["plans"] and all(p["price"] > 0 for p in d["plans"])


async def test_lead_delivered_and_saved(saas):
    got = []

    async def send_text(uid, text):
        got.append((uid, text))
    saas.web.bot.send_text = send_text
    r = await saas.post("/api/lead", json={"name": "Айгерим", "contact": "@aigerim_cafe", "restaurant": "Кофейня",
                                           "message": "<b>Хотим</b> попробовать"})
    assert r.status == 200
    assert got and got[0][0] == ADMIN and "@aigerim_cafe" in got[0][1] and "<b>Хотим</b>" in got[0][1]
    rows = [json.loads(x) for x in (saas.hub.root / "leads.jsonl").read_text(encoding="utf-8").splitlines()]
    assert rows[-1]["name"] == "Айгерим"


async def test_lead_validation_honeypot_and_limit(saas, monkeypatch):
    monkeypatch.setenv("SITE_LEADS_PER_MIN", "5")              # неверные попытки тоже считаются
    got = []

    async def send_text(uid, text):
        got.append(uid)
    saas.web.bot.send_text = send_text
    assert (await saas.post("/api/lead", json={"name": "", "contact": "@x12345"})).status == 400
    assert (await saas.post("/api/lead", json={"name": "Бот", "contact": "12"})).status == 400
    assert (await saas.post("/api/lead", data="не json")).status == 400
    r = await saas.post("/api/lead", json={"name": "Бот", "contact": "+77000000000", "website": "spam.example"})
    assert r.status == 200 and not got                         # ловушка: делаем вид, что приняли, но не пересылаем
    statuses = [(await saas.post("/api/lead", json={"name": "Гость", "contact": "+77000000000"})).status for _ in range(3)]
    assert 429 in statuses                                     # не больше нескольких заявок в минуту с одного адреса


async def test_without_saas_root_is_app(client, monkeypatch):
    monkeypatch.delenv("SITE_LANDING", raising=False)
    r = await client.get("/")
    assert r.status == 200 and "Mirelli Studio" not in await r.text()
    monkeypatch.setenv("SITE_LANDING", "true")
    assert "Mirelli Studio" in await (await client.get("/")).text()
