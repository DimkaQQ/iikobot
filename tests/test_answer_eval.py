"""Проверка ответов целиком: цифры и имена ищутся в тексте с допуском на округление."""
from datetime import date, timedelta

from iikobot import answer_eval as ae
from iikobot.tools import ResultStore, ToolContext
from tests.test_quick import ORG, Fake, route, svc  # noqa: F401  (фикстура)


def test_numbers_in_any_format():
    assert ae.has_number("Выручка 1 764 095 ₸", 1764095)
    assert ae.has_number("Выручка 1 764 095,40 ₸", 1764095.4)
    assert ae.has_number("около 1,76 млн ₸", 1764095)
    assert ae.has_number("1764 тыс. ₸", 1764095)
    assert not ae.has_number("1,8 млн ₸", 1764095)            # слишком грубо
    assert not ae.has_number("Выручка 1 746 095 ₸", 1764095)   # перепутаны цифры
    assert ae.has_number("рост на −9,5%", -9.497, "pct")
    assert not ae.has_number("рост на 10%", 9.497, "pct")


def test_names_and_hours():
    assert ae.Want("", "Волков Артём", "name").found("Лучше всех — Волков Артем: 3 млн")
    assert ae.Want("", "Стейк рибай", "name").found("стейков рибай продали больше всего")
    assert not ae.Want("", "Стейк рибай", "name").found("Цезарь с курицей")
    assert ae.Want("", 20, "hour").found("пик в 20:00")
    assert ae.Want("", 9, "hour").found("с 09:00 до 10:00")
    assert not ae.Want("", 20, "hour").found("пик в 21:00, 120 гостей")


def test_unknown_numbers_are_reported():
    pool = [{"итого": {"выручка_со_скидкой": 1764095.0}}]
    wants = [ae.Want("в среднем", 252013.6)]
    odd = ae.unknown_numbers("Выручка 1 764 095 ₸, в среднем 252 014 ₸ в день, а прогноз 2 500 000 ₸, 2026 год", pool, wants)
    assert odd == ["2 500 000"]


async def test_bot_answer_checked_against_iiko(svc):  # noqa: F811
    y = date.today() - timedelta(days=1)
    truth = ae.Truth(ToolContext(iiko=svc.iiko, org=ORG, store=ResultStore()), ["Ресторан А", "Ресторан Б"],
                     date.today(), ["Ресторан А", "Ресторан Б"])
    wants = await ae._revenue_y(truth)
    svc.quick.client = Fake(routes=[route("summary", y, scope="chain")], comments=[""])
    ans = await svc.ask("eval:1", "сколько заработали вчера по сети", user="eval")
    assert all(w.found(ans.text) for w in wants)
    await truth.repeat(ans.runs)
    assert not ae.unknown_numbers(ans.text, truth.pool, wants), ans.text
    assert ae.ai_text(ans) == ""                     # комментария не было — проверять у ИИ нечего
    svc.quick.client = Fake(routes=[route("summary", y, scope="chain")], comments=["Выручка 9 999 999 ₸ — рекорд."])
    ans = await svc.ask("eval:3", "сколько заработали вчера по сети", user="eval")
    assert "9 999 999" not in ans.text           # выдуманную цифру бот сам не пропустил
    # другой день — цифра не совпадёт, проверка это видит
    svc.quick.client = Fake(routes=[route("summary", y - timedelta(days=1), scope="chain")], comments=[""])
    ans = await svc.ask("eval:2", "сколько заработали позавчера по сети", user="eval")
    assert not all(w.found(ans.text) for w in wants)


async def test_cases_have_expected_answers(svc):  # noqa: F811
    names = await ae.restaurant_names(ToolContext(iiko=svc.iiko, org=ORG, store=ResultStore()), ["Ресторан А"])
    assert names == ["Ресторан А"]          # один ресторан — вопросы «А против Б» пропускаются
    for c in ae.cases(["Ресторан А", "Ресторан Б"]):
        t = ae.Truth(ToolContext(iiko=svc.iiko, org=ORG, store=ResultStore()), ["Ресторан А", "Ресторан Б"],
                     date.today(), ["Ресторан А", "Ресторан Б"])
        wants = await c.expect(t)
        assert wants and all(w.value not in (None, "") for w in wants), c.question


def test_comment_numbers_rounded_like_people_write():
    from iikobot.quick import comment_is_grounded
    facts = {"выручка": 2566800, "шт": 217, "доля_%": 42.7, "эффект": 243652.5, "Часы": {"19:00": -204830}}
    assert comment_is_grounded("≈2,57 млн ₸ за 217 порций, почти 43%, +243 653 ₸, провал в 19:00", facts)
    assert comment_is_grounded("около 2,6 млн ₸", facts)
    assert not comment_is_grounded("2,7 млн ₸", facts)
    assert not comment_is_grounded("доля 45%", facts)


async def test_summary_answers_average_per_day_and_a_vs_b(svc):  # noqa: F811
    from iikobot.reports import period_dates
    w = period_dates("prev_week", date.today())
    names = ["Ресторан А", "Ресторан Б"]
    svc.quick.client = Fake(routes=[route("summary", *w, scope="chain")], comments=[""])
    ans = await svc.ask("eval:9", "на сколько процентов А больше Б и сколько в среднем в день", user="eval")
    for c in (ae._a_vs_b, ae._avg_per_day_w, ae._week_vs_week):
        t = ae.Truth(ToolContext(iiko=svc.iiko, org=ORG, store=ResultStore()), names, date.today(), names)
        assert all(w_.found(ans.text) for w_ in await c(t)), (c.__name__, ans.text)
    assert "В среднем за день:" in ans.text and "выручка тогда" in ans.text and "% больше, чем Ресторан Б" in ans.text


async def test_wrong_last_week_goes_to_stronger_model(svc):  # noqa: F811
    from iikobot.quick import calendar_text, period_problem
    from iikobot.reports import period_dates
    today = date.today()
    w = period_dates("prev_week", today)
    y = today - timedelta(days=1)
    assert f"прошлая неделя = {w[0].isoformat()}…{w[1].isoformat()}" in calendar_text(today)
    last7 = (y - timedelta(days=6), y)
    svc.quick.escalate_model = "claude-opus-5-5"
    fake = Fake(routes=[route("summary", *last7, scope="chain"), route("summary", *w, scope="chain")], comments=[""])
    svc.quick.client = fake
    ans = await svc.ask("eval:w", "сколько в среднем в день заработали за прошлую неделю", user="eval")
    models = [c.get("model") for c in fake.calls if "format" in c.get("output_config", {})]
    assert models[-1] == "claude-opus-5-5" and len(models) == 2
    assert f"{w[0].day} " in ans.text.split("\n")[1]          # отчёт за календарную неделю, а не 7 дней по вчера
    # «позапрошлая» и день внутри прошлой недели — не ошибка
    from iikobot.quick import Route
    assert not period_problem("за позапрошлую неделю", [Route("summary", w[0] - timedelta(days=7), w[1] - timedelta(days=7), [])], today)
    assert not period_problem("в пятницу на прошлой неделе", [Route("summary", w[0] + timedelta(days=4), w[0] + timedelta(days=4), [])], today)


async def test_best_dessert_in_pieces(svc):  # noqa: F811
    from iikobot.reports import period_dates
    m = period_dates("prev_month", date.today())
    names = ["Ресторан А", "Ресторан Б"]
    t = ae.Truth(ToolContext(iiko=svc.iiko, org=ORG, store=ResultStore()), names, date.today(), names)
    wants = await ae._top_dessert_qty_b(t)
    svc.quick.names = {"группы": ["Горячее", "Десерты", "Напитки"]}
    svc.quick._names_at = 10 ** 12
    r = route("dishes", *m, scope="list", restaurants=["Ресторан Б"]) | {"item": "десерт"}
    svc.quick.client = Fake(routes=[r], comments=["Около 8% выручки дают десерты, топ-10 ниже."])
    ans = await svc.ask("eval:d", "какой десерт в Б продали больше всего в штуках", user="eval")
    assert "Топ блюд · Десерты" in ans.text and "Больше всего в штуках:" in ans.text
    assert all(w.found(ans.text) for w in wants), ans.text
    assert "Стейк" not in ans.text                      # только десерты


def test_comment_can_use_what_report_shows():
    from iikobot.quick import comment_is_grounded
    facts = {"группы": {"Напитки": 12.4, "Салаты": 11.2}}
    shown = "📂 Группы блюд · Сеть\n30 ноября – 6 декабря\n1. …"
    assert comment_is_grounded("за 30 ноября – 6 декабря Напитки около 13%, Салаты около 11%", [facts, shown])
    assert not comment_is_grounded("Напитки 13%", [facts, shown])          # без «около» — точнее
    assert not comment_is_grounded("Напитки около 15%", [facts, shown])


async def test_assistant_tool_calls_are_rechecked(svc):  # noqa: F811
    from iikobot.reports import period_dates
    from iikobot.tools import run_tool
    w = period_dates("prev_week", date.today())
    ctx = ToolContext(iiko=svc.iiko, org=ORG, store=ResultStore())
    args = {"date_from": w[0].isoformat(), "date_to": w[1].isoformat(), "departments": ["Ресторан А", "Ресторан Б"]}
    await run_tool(ctx, "sales_summary", args)
    s = await run_tool(ctx, "calculate", {"expressions": ["1000000-12345"]})
    assert ctx.runs[0].args == args and not s[1]
    t = ae.Truth(ToolContext(iiko=svc.iiko, org=ORG, store=ResultStore()), [], date.today(), [])
    await t.repeat(ctx.runs)
    import json
    a = json.loads((await run_tool(ctx, "sales_summary", args))[0])["по_подразделениям"][0]["выручка_со_скидкой"]
    txt = f"{a:,.0f} ₸, а разница 987 655 ₸, прогноз 5 555 555 ₸".replace(",", " ")
    assert ae.unknown_numbers(txt, t.pool, []) == ["5 555 555"]
