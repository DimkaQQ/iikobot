"""Конструктор отчётов, шаблоны (общие и свои), рассылка по расписанию — в боте и в приложении."""
from datetime import date, datetime, timedelta
from types import SimpleNamespace as NS

import pytest

from iikobot.reports import (BUILTIN, ReportBook, clean_spec, due, next_run, parse_time, period_dates, pivot_text,
                             run_pivot)
from iikobot.tools import ResultStore, ToolContext, ToolInputError, call_tool
from tests.test_confirm import FakeTg, bot  # noqa: F401  (фикстура)
from tests.test_quick import ORG, Fake, svc  # noqa: F401  (фикстура)
from tests.test_web import client, login  # noqa: F401  (фикстура)

CHAIN = ["Ресторан А", "Ресторан Б"]
Y = date.today() - timedelta(days=1)
WEEK = (Y - timedelta(days=6), Y)


def ctx(sv):
    return ToolContext(iiko=sv.iiko, org=ORG, store=ResultStore())


# ---------------------------------------------------------------- сборка отчёта
async def test_totals_and_subtotals_are_real_numbers(svc):
    """Итог и подытоги не складываются из строк: чек с двумя блюдами — один чек."""
    summ = await call_tool(ctx(svc), "sales_summary", {"date_from": WEEK[0].isoformat(), "date_to": Y.isoformat(),
                                                        "departments": CHAIN, "compare_previous": False})
    res = await run_pivot(ctx(svc), {"rows": ["department", "dish"], "metrics": ["revenue", "checks", "avg_check"]},
                          *WEEK, CHAIN)
    p = res["_pivot"]
    assert p["total"]["revenue"] == pytest.approx(summ["итого"]["выручка_со_скидкой"], abs=0.01)
    assert p["total"]["checks"] == summ["итого"]["чеков"]
    by_dep = {d["подразделение"]: d for d in summ["по_подразделениям"]}
    for g in p["groups"]:
        assert g["values"]["checks"] == by_dep[g["key"]]["чеков"]
        assert sum(r["values"]["checks"] for r in g["rows"]) > g["values"]["checks"]   # строки «с позицией»
        assert sum(r["values"]["revenue"] for r in g["rows"]) == pytest.approx(g["values"]["revenue"], abs=0.05)
    assert any("«Чеков» в строке" in n for n in p["notes"])
    # таблица для Excel: подытоги, строки и итог с русскими заголовками
    t = res["таблица"]
    assert t[0]["Ресторан"].endswith("— итого") and t[-1]["Ресторан"] == "Итого"
    assert list(t[-1]) == ["Ресторан", "Блюдо", "Выручка", "Чеков", "Средний чек"]


async def test_guests_only_for_whole_orders_and_compare(svc):
    res = await run_pivot(ctx(svc), {"rows": ["dish_group"], "metrics": ["revenue", "guests", "change"]}, *WEEK, CHAIN)
    p = res["_pivot"]
    assert [m["key"] for m in p["metrics"]] == ["revenue", "change"]          # гости по блюдам не считаются
    assert p["compare"] and all(r["values"]["change"] is not None for r in p["groups"][0]["rows"])
    res = await run_pivot(ctx(svc), {"rows": ["waiter"], "metrics": ["guests", "per_guest"], "sort": "guests"},
                          *WEEK, CHAIN)
    rows = res["_pivot"]["groups"][0]["rows"]
    assert [r["values"]["guests"] for r in rows] == sorted((r["values"]["guests"] for r in rows), reverse=True)


async def test_filters_top_and_time_order(svc):
    res = await run_pivot(ctx(svc), {"rows": ["hour"], "metrics": ["revenue"],
                                     "filters": {"dish_groups": ["Десерты"]}}, *WEEK, CHAIN)
    hours = [r["keys"][0] for r in res["_pivot"]["groups"][0]["rows"]]
    assert hours == sorted(hours) and hours[0].endswith(":00")               # часы — по порядку
    grp = await call_tool(ctx(svc), "sales_breakdown", {"date_from": WEEK[0].isoformat(), "date_to": Y.isoformat(),
                                                         "departments": CHAIN, "group_by": "dish_group"})
    want = next(r for r in grp["строки"] if r["dish_group"] == "Десерты")["выручка_со_скидкой"]
    assert res["_pivot"]["total"]["revenue"] == pytest.approx(want, abs=0.01)
    res = await run_pivot(ctx(svc), {"rows": ["dish_group", "dish"], "metrics": ["revenue"], "top": 2}, *WEEK, CHAIN)
    assert all(len(g["rows"]) <= 2 for g in res["_pivot"]["groups"])
    assert any("ещё" in n for n in res["_pivot"]["notes"])


async def test_text_for_telegram(svc):
    res = await run_pivot(ctx(svc), BUILTIN[2], *WEEK, CHAIN)       # официанты
    text = pivot_text(res, "₸", "Сеть", date.today())
    assert text.startswith("📋 Официанты · Сеть") and "Итого: " in text and "1. " in text and "₸" in text
    assert "доля 100" not in text


def test_spec_is_checked():
    with pytest.raises(ToolInputError):
        clean_spec({"rows": [], "metrics": ["revenue"]})
    with pytest.raises(ToolInputError):
        clean_spec({"rows": ["dish"], "metrics": ["nonsense"]})
    with pytest.raises(ToolInputError):
        clean_spec({"rows": ["dish", "waiter", "hour", "day"], "metrics": ["revenue"]})
    s = clean_spec({"rows": ["dish", "dish"], "metrics": ["revenue"], "top": "9999", "filters": {"waiters": ["", "Анна"]}})
    assert s["rows"] == ["dish"] and s["top"] == 500 and s["filters"] == {"waiters": ["Анна"]}


def test_periods():
    wed = date(2026, 12, 9)
    assert period_dates("yesterday", wed) == (date(2026, 12, 8),) * 2
    assert period_dates("prev_week", wed) == (date(2026, 11, 30), date(2026, 12, 6))
    assert period_dates("this_week", wed) == (date(2026, 12, 7), date(2026, 12, 8))
    assert period_dates("prev_month", wed) == (date(2026, 11, 1), date(2026, 11, 30))
    assert period_dates("this_month", date(2026, 12, 1)) == (date(2026, 12, 1),) * 2


# ---------------------------------------------------------------- шаблоны
def test_shared_and_own_templates(tmp_path):
    book = ReportBook(tmp_path / "r.json")
    spec = {"name": "Бар по часам", "rows": ["hour"], "metrics": ["revenue"], "filters": {"dish_groups": ["Напитки"]}}
    mine = book.save_template(5, False, spec)
    assert mine["owner"] == 5 and not mine["shared"]
    assert mine["id"] in {t["id"] for t in book.templates(5)}
    assert mine["id"] not in {t["id"] for t in book.templates(6)}            # чужой свой шаблон не виден
    with pytest.raises(PermissionError):
        book.save_template(5, False, {**spec, "shared": True}, mine["id"])     # открыть всем — только админ
    shared = book.save_template(1, True, {**spec, "name": "Общий бар", "shared": True})
    assert shared["id"] in {t["id"] for t in book.templates(6)}
    with pytest.raises(PermissionError):
        book.save_template(6, False, spec, shared["id"])                       # общий меняет только админ
    with pytest.raises(PermissionError):
        book.save_template(1, True, spec, BUILTIN[0]["id"])                    # встроенный — никто
    assert book.save_template(2, True, {**spec, "name": "Общий бар 2"}, shared["id"])["name"] == "Общий бар 2"
    # всё сохраняется в файл
    again = ReportBook(tmp_path / "r.json")
    assert again.template(mine["id"], 5)["filters"] == {"dish_groups": ["Напитки"]}
    # по названию — сначала свои
    assert again.find_template("бар по часам", 5)["id"] == mine["id"]
    assert again.find_template("официанты")["id"] == "b_waiters"
    # удалённый шаблон пропадает и из рассылок
    sub = again.save_subscription(5, {"parts": ["report", f"tpl:{mine['id']}"]})
    again.delete_template(5, False, mine["id"])
    assert again.subscription(sub["id"], 5)["parts"] == ["report"]


# ---------------------------------------------------------------- расписание
def test_schedule():
    sub = {"enabled": True, "parts": ["report"], "when": "daily", "time": "09:30"}
    at = datetime(2026, 12, 9, 9, 30)
    assert due(sub, at - timedelta(minutes=1)) is None
    key = due(sub, at)
    assert key == "2026-12-09 09:30"
    assert due({**sub, "last": key}, at + timedelta(minutes=5)) is None        # не дважды
    assert due(sub, at + timedelta(hours=2)) == key                            # бот перезапускался — догоняем
    assert due(sub, at + timedelta(hours=4)) is None                           # но не через полдня
    assert due({**sub, "enabled": False}, at) is None and due({**sub, "parts": []}, at) is None
    assert due({**sub, "when": "weekdays"}, datetime(2026, 12, 12, 10)) is None          # суббота
    assert due({**sub, "when": "weekly", "weekday": 2}, at) == key                         # среда
    assert due({**sub, "when": "weekly", "weekday": 0}, at) is None
    assert due({**sub, "when": "monthly"}, at) is None and due({**sub, "when": "monthly"}, datetime(2027, 1, 1, 9, 31))
    assert next_run({**sub, "last": key}, at + timedelta(minutes=1)) == datetime(2026, 12, 10, 9, 30)
    assert next_run({**sub, "when": "weekly", "weekday": 0}, at) == datetime(2026, 12, 14, 9, 30)
    assert parse_time("8:45") == "08:45" and parse_time("9") == "09:00" and parse_time("25:00") is None


def test_old_daily_setting_becomes_subscription(tmp_path):
    book = ReportBook(tmp_path / "r.json")
    assert book.migrate_daily("9:15", [1, 2])
    subs = sorted(book.subscriptions(), key=lambda s: s["owner"])
    assert [(s["owner"], s["time"], s["parts"]) for s in subs] == [(1, "09:15", ["report"]), (2, "09:15", ["report"])]
    assert not book.migrate_daily("9:15", [1, 2]) and len(book.subscriptions()) == 2     # только один раз


# ---------------------------------------------------------------- бот
class Tg(FakeTg):
    async def send_document(self, chat, file, caption=None, **kw):
        self.sent.append(NS(chat=chat, text=f"[файл {file.filename}] {caption}", kb=None, id=0))


def cb(data, edits, uid=1):
    async def edit_text(text, reply_markup=None, **kw):
        edits.append(NS(text=text, kb=reply_markup))

    async def answer(text=None, show_alert=False):
        edits.append(NS(text=f"[alert] {text}", kb=None)) if text else None

    return NS(data=data, from_user=NS(id=uid), message=NS(chat=NS(id=uid), edit_text=edit_text), answer=answer)


def btns(view):
    return [b.callback_data for row in view.kb.inline_keyboard for b in row if b.callback_data]


async def test_mailing_set_up_with_buttons(bot):  # noqa: F811
    bot.bot = Tg()
    bot.svc.quick.client = Fake(comments=["", "", ""])
    v = []
    await bot.on_report_button(cb("mn", v))
    sub = bot.svc.book.subscriptions(1)[0]
    assert sub["time"] == "09:30" and sub["parts"] == ["report"] and sub["enabled"]
    card = v[-1]
    assert "Утренний отчёт" in card.text and f"mt:{sub['id']}" in btns(card)
    sid = sub["id"]
    await bot.on_report_button(cb(f"mC:{sid}:on_shift", v))           # добавить «кто на смене»
    await bot.on_report_button(cb(f"mC:{sid}:cash", v))
    assert "✅ 🧑‍🍳 Кто на смене" in [b.text for row in v[-1].kb.inline_keyboard for b in row]
    await bot.on_report_button(cb(f"mW:{sid}:w0", v))                  # по понедельникам
    await bot.on_report_button(cb(f"mT:{sid}:0800", v))
    sub = bot.svc.book.subscription(sid)
    assert (sub["when"], sub["weekday"], sub["time"], sub["period"]) == ("weekly", 0, "08:00", "prev_week")
    assert sub["parts"] == ["report", "on_shift", "cash"]
    # своё время — текстом
    await bot.on_report_button(cb(f"mw:{sid}", v))
    msg = NS(text="7:45", chat=NS(id=1), from_user=NS(id=1))
    sent = []

    async def m_answer(text, reply_markup=None, **kw):
        sent.append(text)
    msg.answer = m_answer
    handler = next(h for h in bot.dp.message.handlers if h.callback.__name__ == "on_text")
    await handler.callback(msg)
    assert bot.svc.book.subscription(sid)["time"] == "07:45" and sent[-1].startswith("⏰ Время: 07:45")
    # выключить
    await bot.on_report_button(cb(f"mt:{sid}", v))
    assert not bot.svc.book.subscription(sid)["enabled"]
    # чужую рассылку не тронуть
    await bot.on_report_button(cb(f"mt:{sid}", v, uid=2))
    assert "[alert] Рассылка не найдена" in v[-1].text
    # прислать сейчас: отчёт и кто на смене одним сообщением
    await bot.on_report_button(cb(f"mr:{sid}", v))
    text = bot.bot.sent[-1].text
    assert "📊 Отчёт" in text and "На смене" in text and "💵 Касса" in text
    # удалить
    await bot.on_report_button(cb(f"mD:{sid}", v))
    assert bot.svc.book.subscriptions(1) == []


async def test_template_from_bot_and_by_name(bot):  # noqa: F811
    bot.bot = Tg()
    v = []
    text, kb = bot.templates_menu(1)
    assert "rt:b_waiters" in [b.callback_data for row in kb.inline_keyboard for b in row]
    await bot.on_report_button(cb("rt:b_waiters", v))
    assert "rp:b_waiters:-" in btns(v[-1])
    await bot.on_report_button(cb("rp:b_waiters:yesterday", v))
    texts = [m.text for m in bot.bot.sent]
    assert any(t.startswith("📋 Официанты") for t in texts) and any(t.startswith("[файл Официанты") for t in texts)
    # словами: роутер понял «шаблон», цифры собирает код, без комментария ИИ
    w = WEEK
    fake = Fake(routes=[{"requests": [{"intent": "template", "date_from": w[0].isoformat(), "date_to": w[1].isoformat(),
                                       "scope": "chain", "restaurants": [], "compare_from": "", "compare_to": "",
                                       "item": "выручка по часам"}], "clarify": ""}])
    bot.svc.quick.client = bot.svc.assistant.client = fake
    plan = await bot.svc.prepare(1, "пришли выручку по часам за неделю")
    assert plan.routes[0].item == "Выручка по часам" and "📋 Шаблон «Выручка по часам»" in bot.svc.describe(plan)
    ans = (await bot.svc.execute(plan))[0]
    assert ans.text.startswith("📋 Выручка по часам") and "Итого:" in ans.text
    assert [a.kind for a in ans.attachments] == ["document"] and len(fake.calls) == 1


async def test_mailing_loop_sends_once(svc, monkeypatch):  # noqa: F811
    got = []

    async def sender(chat, answers, title):
        got.append((chat, title, [a.text[:20] for a in answers]))
    svc.sender = sender
    svc.quick.client = Fake(comments=[""])
    now = datetime.now(svc.tz)
    tpl = svc.book.save_template(1, False, {"name": "Мои часы", "rows": ["hour"], "metrics": ["revenue"]})
    sub = svc.book.save_subscription(1, {"name": "Тест", "time": now.strftime("%H:%M"), "parts": ["summary", f"tpl:{tpl['id']}"],
                                         "excel": True})
    key = due(sub, now)
    assert key
    await svc.send_mailing(sub, now.date())
    assert got[0][0] == 1 and got[0][1] == "📬 Тест" and got[0][2][0].startswith("💰 Выручка")
    assert got[0][2][1].startswith("📋 Мои часы")


# ---------------------------------------------------------------- приложение
async def test_web_builder_and_mailing(client):  # noqa: F811
    h = await login(client)
    meta = await (await client.get("/api/reports/meta", headers=h)).json()
    assert "dish" in meta["dimensions"] and meta["metrics"]["avg_check"]["kind"] == "money" and meta["can_mail"]
    ts = (await (await client.get("/api/reports/templates", headers=h)).json())["templates"]
    assert any(t["id"] == "b_waiters" and not t["editable"] and not t["mine"] for t in ts)
    r = await client.post("/api/reports/run", headers=h, json={"id": "b_waiters", "period": "last7"})
    d = await r.json()
    assert r.status == 200 and d["_pivot"]["groups"][0]["rows"] and d["result_id"]
    x = await client.post("/api/export/xlsx", headers=h, json={"title": "Официанты", "sections": [
        {"title": "Официанты", "result_id": d["result_id"]}]})
    assert x.status == 200
    spec = {"name": "Мой", "rows": ["waiter", "dish_group"], "metrics": ["revenue", "qty"], "period": "yesterday"}
    t = (await (await client.post("/api/reports/templates", headers=h, json=spec)).json())["template"]
    assert t["mine"] and t["editable"]
    r = await client.put(f"/api/reports/templates/{t['id']}", headers=h, json={**spec, "name": "Мой 2"})
    assert (await r.json())["template"]["name"] == "Мой 2"
    assert (await client.put("/api/reports/templates/b_days", headers=h, json=spec)).status == 403
    r = await client.post("/api/reports/run", headers=h, json={"spec": {"rows": [], "metrics": []}})
    assert r.status == 400 and "строку" in (await r.json())["error"]
    s = (await (await client.post("/api/reports/subscriptions", headers=h, json={
        "name": "Смены", "when": "weekdays", "time": "08:15", "parts": ["on_shift", "cash", f"tpl:{t['id']}"]})).json())["subscription"]
    assert s["schedule"].startswith("по будням в 08:15") and s["next"]
    r = await client.put(f"/api/reports/subscriptions/{s['id']}", headers=h, json={"enabled": False})
    assert (await r.json())["subscription"]["enabled"] is False
    assert (await client.put(f"/api/reports/subscriptions/{s['id']}", headers=h, json={"time": "99:00"})).status == 400
    subs = (await (await client.get("/api/reports/subscriptions", headers=h)).json())["subscriptions"]
    assert [x["name"] for x in subs] == ["Смены"]
    assert (await client.delete(f"/api/reports/subscriptions/{s['id']}", headers=h)).status == 200
    assert (await client.delete(f"/api/reports/templates/{t['id']}", headers=h)).status == 200


def test_comment_currency_is_fixed():
    from iikobot.quick import fix_currency
    assert fix_currency("упала до 1 764 095 ₽ при 135 чеках", "₸") == "упала до 1 764 095 ₸ при 135 чеках"
    assert fix_currency("средний чек 13 067 руб.", "₸") == "средний чек 13 067 ₸."
    assert fix_currency("135 чеков против 120", "₸") == "135 чеков против 120"


async def test_comment_gets_currency(svc):  # noqa: F811
    from iikobot.quick import Route
    fake = Fake(comments=["Выручка 1 ₽ — проверьте."])
    svc.quick.client = fake
    await svc.quick.answer([Route("summary", Y, Y, CHAIN)])
    assert "Валюта: ₸" in fake.calls[-1]["messages"][0]["content"]


def test_migrated_daily_does_not_fire_right_after_restart(tmp_path):
    book = ReportBook(tmp_path / "r.json")
    now = datetime(2026, 12, 8, 10, 5)
    book.migrate_daily("09:30", [1], now)
    sub = book.subscriptions()[0]
    assert due(sub, now) is None                                   # сегодняшние 09:30 уже прошли — не догоняем
    assert next_run(sub, now) == datetime(2026, 12, 9, 9, 30)


def test_verify_finds_differences():
    from iikobot.verify import diff
    a = {"итого": {"выручка_со_скидкой": 100.0, "чеков": 5}, "по_подразделениям": [{"подразделение": "А", "чеков": 5}]}
    assert diff(a, a, "подразделение") == []
    b = {"итого": {"выручка_со_скидкой": 101.0, "чеков": 5}, "по_подразделениям": [{"подразделение": "А", "чеков": 4}]}
    assert len(diff(a, b, "подразделение")) == 2
