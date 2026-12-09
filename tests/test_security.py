"""Защита: сессии и демо-вход, роли и сырой API iiko, лимиты на ИИ, перегрузка, заголовки, Excel."""
import io
import json
import time

import pytest
from openpyxl import load_workbook

from iikobot.access import NO_ACCESS, org_for
from iikobot.limits import RateLimit
from iikobot.services import build_xlsx
from iikobot.tools import ResultStore, ToolContext, ToolInputError, call_tool
from iikobot.usage import UsageLog
from tests.test_web import ORG, client, login  # noqa: F401 — фикстура веб-приложения


@pytest.fixture(autouse=True)
def _files(monkeypatch, tmp_path):
    monkeypatch.setenv("ACCESS_PATH", str(tmp_path / "access.json"))
    monkeypatch.setenv("REPORTS_PATH", str(tmp_path / "reports.json"))
    monkeypatch.setenv("DB_ENABLED", "false")
    monkeypatch.setenv("DB_PATH", str(tmp_path / "db.sqlite"))      # отозванные сессии — во временной папке
    monkeypatch.setenv("SECURITY_LOG", str(tmp_path / "security.log"))


async def demo_login(c):
    r = await c.post("/api/auth/dev")
    assert r.status == 200
    return {"Authorization": "Bearer " + (await r.json())["token"]}


async def test_demo_session_dies_when_server_goes_live(client):
    demo = await demo_login(client)
    real = await login(client)
    assert (await client.get("/api/me", headers=demo)).status == 200
    client.web.s.demo = False                    # переключили на настоящий iiko
    assert (await client.get("/api/me", headers=demo)).status == 401
    # и обычная сессия из демо-режима тоже: данные другие — вход заново
    assert (await client.get("/api/me", headers=real)).status == 401
    assert (await client.post("/api/auth/dev")).status == 403


async def test_demo_login_cannot_grant_access(client):
    h = await demo_login(client)
    for path, body in (("/api/access/members", {"id": "555", "role": "director"}),
                       ("/api/access/invites", {"role": "director"})):
        r = await client.post(path, json=body, headers=h)
        assert r.status == 403, path
    assert client.svc.access.get(555) is None and not client.svc.access.pending_invites()
    lst = await (await client.get("/api/access", headers=h)).json()
    assert lst["readonly"] and lst["members"] == [] and lst["invites"] == []   # чужие id не видны


async def test_demo_visitors_do_not_share_chat(client):
    a, b = await demo_login(client), await demo_login(client)
    ua, ub = client.web.verify(a["Authorization"][7:]), client.web.verify(b["Authorization"][7:])
    assert client.web._conv_key(ua) != client.web._conv_key(ub)
    # но лимит на ИИ у всех демо-посетителей общий
    assert client.svc._user(client.web._conv_key(ua), None) == client.svc._user(client.web._conv_key(ub), None) == "0"


async def test_manager_has_no_raw_iiko_api(client):
    mgr = org_for(ORG, "manager", ["Ресторан Б"])
    ctx = ToolContext(iiko=client.svc.iiko, org=mgr, store=ResultStore())
    with pytest.raises(ToolInputError, match="только директору"):
        await call_tool(ctx, "iiko_api_call", {"endpoint_id": "employees_list"})
    struct = await call_tool(ctx, "get_org_structure", {})
    names = {d.get("name") for d in struct["подразделения_в_iiko"] if d.get("type") == "DEPARTMENT"}
    assert names == {"Ресторан Б"}
    assert org_for(ORG, "director").raw_api


def test_manager_without_restaurants_sees_nothing():
    m = org_for(ORG, "manager", [])
    assert m.allowed_departments == [NO_ACCESS] and m.restaurant == "" and not m.raw_api


async def test_manager_cannot_confirm_iiko_changes(client):
    client.svc.access.save(444, "Олег", "manager", ["Ресторан А"], client.svc.all_departments())
    client.svc.writes.writers = {444}
    assert not client.svc.can_write(444)


async def test_rate_limit_and_body_size(client):
    h = await login(client)
    client.web.limits["expensive"] = RateLimit(2)

    async def ask(key, text):
        from iikobot.assistant import Answer
        return Answer("ок", [])
    client.svc.ask = ask
    codes = [(await client.post("/api/chat", json={"text": "привет"}, headers=h)).status for _ in range(3)]
    assert codes == [200, 200, 429]
    big = {"text": "x" * 600_000}
    assert (await client.post("/api/data/sales_summary", json=big, headers=h)).status == 413
    client.web.limits["expensive"] = RateLimit(50)
    r = await client.post("/api/chat", json={"text": "я" * 3000}, headers=h)
    assert r.status == 400 and "длинный" in (await r.json())["error"]


async def test_login_link_flood_is_limited(client):
    codes = [(await client.post("/api/auth/link")).status for _ in range(25)]
    assert 429 in codes and codes[0] == 200


def test_client_ip_uses_proxy_address_not_client_header():
    from types import SimpleNamespace

    from iikobot.web.server import WebApp
    req = SimpleNamespace(remote="172.18.0.1", headers={"X-Forwarded-For": "6.6.6.6, 5.5.5.5"})
    assert WebApp.client_ip(req) == "5.5.5.5"                    # последний — тот, что дописал наш прокси
    req = SimpleNamespace(remote="8.8.8.8", headers={"X-Forwarded-For": "1.1.1.1"})
    assert WebApp.client_ip(req) == "8.8.8.8"                    # не через прокси — заголовку не верим


async def test_security_headers(client):
    r = await client.get("/")
    csp = r.headers["Content-Security-Policy"]
    assert "script-src 'self' https://telegram.org 'sha256-" in csp and "unsafe-eval" not in csp
    assert "frame-ancestors 'self' https://web.telegram.org" in csp
    assert r.headers["X-Content-Type-Options"] == "nosniff"
    r = await client.get("/api/config", headers={"X-Forwarded-Proto": "https"})
    assert "max-age" in r.headers["Strict-Transport-Security"]


def test_excel_never_runs_formulas_from_iiko():
    data = {"период": "2026-12-01 — 2026-12-02",
            "строки": [{"dish": '=HYPERLINK("http://evil","x")', "выручка_со_скидкой": 10}]}
    wb = load_workbook(io.BytesIO(build_xlsx("=1+1", [("Блюда", data)])))
    cells = [c for ws in wb.worksheets for row in ws.iter_rows() for c in row
             if isinstance(c.value, str) and c.value.startswith("=")]
    assert cells and all(c.data_type == "s" for c in cells)


def test_ai_budget_and_limits_survive_restart(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_DAILY_LIMIT", "2")
    monkeypatch.setenv("AI_DAILY_BUDGET_USD", "1")
    path = tmp_path / "usage.jsonl"
    u = UsageLog(path)
    u.record("7", "smart", 0.1)
    assert u.smart_left("7") == 1
    u2 = UsageLog(path)                                   # перезапуск: счётчики из журнала
    assert u2.smart_left("7") == 1
    u2.record("8", "quick", 0.95)
    assert u2.over_budget() and u2.smart_left("9") == 0   # потолок трат — стоп для всех
    path.write_text(json.dumps({"ts": int(time.time()) - 3 * 86400, "user": "7", "kind": "smart", "cost": 5}) + "\n")
    assert UsageLog(path).smart_left("7") == 2            # вчерашнее не считается


async def test_report_text_respects_ai_limit(client):
    client.svc.usage.daily_limit = 1
    client.svc.usage._smart["111"] = 1
    with pytest.raises(ValueError, match="лимит"):
        await client.svc.report_text("Отчёт", [("Итоги", {"итого": {"выручка": 1}})], 111)


async def test_logout_revokes_stolen_token(client, tmp_path, monkeypatch):
    h = await login(client)
    assert (await client.get("/api/me", headers=h)).status == 200
    assert (await client.post("/api/auth/logout", headers=h)).status == 200
    r = await client.get("/api/me", headers=h)                  # тот же токен после «Выйти»
    assert r.status == 401
    assert client.web._load_revoked()                            # отзыв переживает перезапуск
    assert (await client.get("/api/me", headers=await login(client))).status == 200   # новый вход работает


async def test_login_link_shows_device_and_needs_confirmation(client):
    r = await (await client.post("/api/auth/link", headers={"User-Agent": "Mozilla/5.0 (iPhone) Safari"})).json()
    info = client.web.login_info(r["code"])
    assert "iPhone" in info and "IP:" in info
    client.web.deny_login(r["code"])                             # нажали «Нет»
    assert client.web.login_info(r["code"]) is None
    assert not client.web.approve_login(r["code"], 111, "Анна")
    assert (await (await client.get(f"/api/auth/link/{r['code']}")).json())["status"] == "denied"


async def test_server_version_hidden_and_security_log(client, tmp_path, monkeypatch):
    r = await client.get("/api/config")
    assert r.headers["Server"] == "iikobot"
    import logging
    log = tmp_path / "security.log"
    monkeypatch.setenv("SECURITY_LOG", str(log))
    logging.getLogger("iikobot.security").handlers.clear()
    await client.post("/api/auth/telegram", json={"init_data": "hash=bad&auth_date=1"})
    for h in logging.getLogger("iikobot.security").handlers:
        h.flush()
    assert "неверная подпись" in log.read_text(encoding="utf-8")
    logging.getLogger("iikobot.security").handlers.clear()


def test_calculator_and_path_params_cannot_be_abused():
    from iikobot.iiko_api import build_path
    from iikobot.tools import safe_eval
    assert safe_eval("2**10") == 1024
    for bad in ("9**9**9**9", "10**400", "1/0"):
        with pytest.raises(ToolInputError):
            safe_eval(bad)
    e = {"path": "/employees/byId/{id}"}
    assert build_path(e, {"id": "3fa85f64-5717-4562-b3fc-2c963f66afa6"}).endswith("afa6")
    for bad in ("x?key=1", "a%2Fb", "..", "a#b", "a/b", "a b"):
        with pytest.raises(ValueError):
            build_path(e, {"id": bad})


async def test_removed_person_loses_access_even_if_in_env(monkeypatch):
    """Убрали в «Доступе» человека, который есть и в TELEGRAM_ALLOWED_USERS: доступа нет, а не «вся сеть»."""
    from iikobot.config import Settings
    from iikobot.services import Services
    monkeypatch.setenv("ADMIN_USERS", "")
    svc = Services(Settings("", "", "", True, "claude-opus-5-5", "", {111, 555}, ORG, demo=True))
    try:
        svc.access.save(111, "Дир", "director", [], [])
        svc.access.save(555, "Олег", "manager", ["Ресторан Б"], ["Ресторан А", "Ресторан Б"])
        svc.access.remove(555)
        assert not svc.allowed(555) and not svc.is_admin(555)
        # новое приглашение возвращает доступ
        code = svc.access.invite("manager", ["Ресторан Б"], "Олег", 111, ["Ресторан А", "Ресторан Б"])
        svc.access.accept(code, 555, "Олег")
        assert svc.allowed(555) and svc.org_for(555).allowed_departments == ["Ресторан Б"]
    finally:
        await svc.close()


async def test_assistant_prompt_follows_role(monkeypatch):
    from iikobot.config import Settings
    from iikobot.services import Services
    svc = Services(Settings("", "", "", True, "claude-opus-5-5", "", {1}, ORG, demo=True))
    try:
        svc.access.save(42, "Олег", "manager", ["Ресторан Б"], ["Ресторан А", "Ресторан Б"])
        svc.act_as(42)
        assert "«Ресторан Б»" in svc.assistant.system and "«Ресторан А»" not in svc.assistant.system
        svc.act_as(1)
        assert "по всем доступным подразделениям" in svc.assistant.system
    finally:
        await svc.close()


async def test_breakdown_total_has_no_summed_checks():
    """В разрезе по блюдам чек попадает в несколько строк — сумма «чеков» была бы завышена."""
    from iikobot.config import Settings, make_iiko_client
    iiko = make_iiko_client(Settings("", "", "", True, "m", "", set(), ORG, demo=True))
    try:
        ctx = ToolContext(iiko=iiko, org=ORG, store=ResultStore())
        d = await call_tool(ctx, "sales_breakdown", {"group_by": "dish_group", "date_from": "2026-12-01",
                                                      "date_to": "2026-12-07"})
        assert "чеков" not in d["итого_по_всем_строкам"] and d["итого_по_всем_строкам"]["выручка_со_скидкой"] > 0
        cash = await call_tool(ctx, "cash_shifts", {"date_from": "2026-11-01", "date_to": "2026-12-07"})
        t = cash["итого"]
        assert round(t["недостача"] + t["излишек"], 2) == round(t["расхождение"], 2) and t["недостача"] <= 0
    finally:
        await iiko.close()


def test_manager_does_not_see_templates_of_other_restaurant(tmp_path):
    from iikobot.access import use_org
    from iikobot.reports import ReportBook
    book = ReportBook(tmp_path / "r.json")
    t = book.save_template(1, True, {"name": "А по группам", "rows": ["dish_group"], "metrics": ["revenue"],
                                     "filters": {"departments": ["Ресторан А"]}, "shared": True})
    try:
        use_org(org_for(ORG, "manager", ["Ресторан Б"]))
        assert all(x["id"] != t["id"] for x in book.templates(42))
        assert (book.find_template("А по группам", 42) or {}).get("id") != t["id"]
        with pytest.raises(ToolInputError):
            book.save_subscription(42, {"departments": ["Ресторан А"]})
        use_org(org_for(ORG, "director"))
        assert any(x["id"] == t["id"] for x in book.templates(42))
    finally:
        use_org(None)
