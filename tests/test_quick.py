"""Быстрые ответы: дешёвая модель только понимает вопрос, цифры подставляет код из iiko."""
import json
from datetime import date, timedelta
from types import SimpleNamespace as NS

import pytest

from iikobot.config import OrgConfig, Settings
from iikobot.quick import Route, comment_is_grounded, compare_range
from iikobot.services import Services

ORG = OrgConfig(restaurant="Ресторан А", chain_name="Сеть", chain_departments=["Ресторан А", "Ресторан Б"],
                allowed_departments=["Ресторан А", "Ресторан Б"], upsell_groups=["Десерты"], currency="₸")
USAGE = {"input_tokens": 1500, "output_tokens": 60, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}


def msg(text, model="claude-haiku-5-5"):
    return NS(content=[NS(type="text", text=text)], stop_reason="end_turn", usage=USAGE, model=model)


class Fake:
    """Отвечает по сценарию: маршрутизатор (messages.create с output_config.format), комментарий, ассистент (beta)."""

    def __init__(self, routes=(), comments=(), agent=()):
        self.routes, self.comments, self.agent = list(routes), list(comments), list(agent)
        self.calls = []
        self.messages = NS(create=self._create)
        self.beta = NS(messages=NS(create=self._agent))

    async def _create(self, **kw):
        self.calls.append(kw)
        if "format" in kw.get("output_config", {}):
            return msg(json.dumps(self.routes.pop(0), ensure_ascii=False))
        return msg(self.comments.pop(0) if self.comments else "")

    async def _agent(self, **kw):
        self.calls.append({"agent": True, **kw})
        return msg(self.agent.pop(0), model="claude-opus-5-5")


@pytest.fixture
async def svc(monkeypatch, tmp_path):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    monkeypatch.setenv("QUICK_COMMENTS", "true")   # комментарий ИИ проверяется здесь (по умолчанию выключен)
    monkeypatch.chdir(tmp_path)
    s = Settings("", "", "", True, "claude-opus-5-5", "", {1}, ORG, demo=True)
    sv = Services(s)
    sv.quick.escalate_model = ""        # переспрос старшей модели проверяется отдельно
    yield sv
    await sv.close()


def route(intent, d1, d2=None, scope="my", restaurants=()):
    return {"intent": intent, "date_from": d1.isoformat(), "date_to": (d2 or d1).isoformat(),
            "scope": scope, "restaurants": list(restaurants)}


async def test_question_answered_by_code_with_grounded_comment(svc):
    y = date.today() - timedelta(days=1)
    fake = Fake(routes=[route("summary", y)])
    svc.quick.client = fake
    # комментарий ссылается на число из отчёта — его пропустим, когда узнаем это число
    from iikobot.tools import ToolContext, call_tool, ResultStore
    t = (await call_tool(ToolContext(iiko=svc.iiko, org=ORG, store=ResultStore()), "sales_summary",
                         {"date_from": y.isoformat(), "date_to": y.isoformat(), "compare_previous": False}))["итого"]
    fake.comments.append(f"Средний чек {round(t['средний_чек']):,} ₸ держится, стоит посмотреть на фудкост.".replace(",", " "))
    ans = await svc.ask(1, "сколько заработали вчера?")
    assert ans.kind == "quick"
    assert f"{round(t['выручка_со_скидкой']):,} ₸".replace(",", " ") in ans.text
    assert "💬 Средний чек" in ans.text and "Прошлый период (" in ans.text
    assert not any(c.get("agent") for c in fake.calls)       # дорогая модель не вызывалась
    assert ans.cost < 0.002                                  # маршрут + комментарий на Haiku — доли цента
    d = ans.sources_detail(demo=True)
    assert "за " + y.strftime("%d.%m.%Y") in d and "Ресторан А" in d
    assert svc.conversation(1).last_route[0].intent == "summary"
    assert "готовый отчёт" in svc.conversation(1).notes[-1]


async def test_made_up_number_in_comment_is_dropped(svc):
    y = date.today() - timedelta(days=1)
    svc.quick.client = Fake(routes=[route("summary", y)], comments=["Выручка выросла на 37,4% — отличный день."])
    ans = await svc.ask(1, "выручка вчера")
    assert "💬" not in ans.text and "37,4" not in ans.text


def test_comment_grounding():
    facts = {"выручка": 1459100.0, "изменение_выручки_%": -12.7, "средний_чек": 14738.38}
    assert comment_is_grounded("Выручка 1 459 100 ₸, это на 12,7% меньше.", facts)
    assert comment_is_grounded("Средний чек 14 738 ₸, 2 смены с расхождением.", facts)
    assert not comment_is_grounded("Выручка выросла на 15%.", facts)


async def test_other_questions_go_to_assistant_and_limit_applies(svc, monkeypatch):
    svc.usage.daily_limit = 1
    fake = Fake(routes=[{"intent": "other", "date_from": "2026-01-01", "date_to": "2026-01-01", "scope": "my",
                         "restaurants": []}] * 2, agent=["Потому что пришло меньше гостей."])
    svc.quick.client = fake
    svc.assistant.client = fake
    a1 = await svc.ask(1, "почему упала выручка?")
    assert a1.kind == "smart" and "меньше гостей" in a1.text and a1.cost > 0
    a2 = await svc.ask(1, "а что посоветуешь?")
    assert "лимит сложных вопросов исчерпан" in a2.text
    assert "сложные вопросы (ИИ): 1" in svc.usage.summary()


async def test_same_question_within_a_minute_uses_cache(svc):
    y = date.today() - timedelta(days=1)
    fake = Fake(routes=[route("dishes", y), route("dishes", y)], comments=["", ""])
    svc.quick.client = fake
    first = await svc.ask(1, "топ блюд вчера")
    n_calls = len(fake.calls)
    second = await svc.ask(2, "что лучше всего продавалось вчера")
    assert second.text == first.text
    assert len(fake.calls) == n_calls + 1          # только маршрутизатор, без комментария и без iiko


async def test_daily_report_without_expensive_model(svc):
    fake = Fake(comments=[""])
    svc.quick.client = fake
    svc.assistant.client = fake
    ans = await svc.report(1, "day")
    for part in ("📊 Отчёт за день · Сеть", "▸ Ресторан А", "К тому же дню прошлой недели", "Категории:",
                 "официант"):
        assert part in ans.text
    assert "Требует внимания" in ans.text or "без замечаний" in ans.text
    assert not any(c.get("agent") for c in fake.calls)
    week = await svc.report(1, "week")
    assert week.attachments, "к недельному отчёту прикладывается график по дням"


async def test_router_rejects_foreign_restaurant_and_future_dates(svc):
    t = date.today()
    svc.quick.client = Fake(routes=[route("summary", t, scope="list", restaurants=["Другой ресторан группы"]),
                                    route("summary", t + timedelta(days=1))])
    r1, _ = await svc.quick.route("выручка другого ресторана", None, t)
    r2, _ = await svc.quick.route("выручка завтра", None, t)
    assert r1 is None and r2 is None


def test_compare_ranges():
    assert compare_range(date(2026, 12, 6), date(2026, 12, 6)) == (date(2026, 11, 29), date(2026, 11, 29))
    assert compare_range(date(2026, 12, 1), date(2026, 12, 7)) == (date(2026, 11, 1), date(2026, 11, 7))  # месяц на дату
    assert compare_range(date(2026, 12, 2), date(2026, 12, 8)) == (date(2026, 11, 25), date(2026, 12, 1))  # 7 дней
    assert compare_range(date(2026, 3, 1), date(2026, 3, 31)) == (date(2026, 2, 1), date(2026, 2, 28))
    assert compare_range(date(2026, 12, 1), date(2026, 12, 3)) == (date(2026, 11, 1), date(2026, 11, 3))
    assert Route("summary", date(2026, 1, 1), date(2026, 1, 1), []).intent == "summary"


async def test_fast_model_can_be_opus(svc):
    y = date.today() - timedelta(days=1)
    fake = Fake(routes=[route("summary", y)], comments=[""])
    svc.quick.client, svc.quick.model = fake, "claude-opus-5-5"
    ans = await svc.ask(1, "выручка вчера")
    assert ans.kind == "quick"
    assert all("thinking" not in c for c in fake.calls)   # Opus 5.5 не принимает thinking: disabled


# ---------------------------------------------------------------- несколько вопросов, новые отчёты, «почему»
from iikobot.quick import name_matches  # noqa: E402


def req(intent, d1, d2=None, scope="my", restaurants=(), cmp=None, item=""):
    return {"intent": intent, "date_from": d1.isoformat(), "date_to": (d2 or d1).isoformat(), "scope": scope,
            "restaurants": list(restaurants), "compare_from": cmp[0].isoformat() if cmp else "",
            "compare_to": cmp[1].isoformat() if cmp else "", "item": item}


async def test_several_questions_in_one_message_get_one_answer(svc):
    y = date.today() - timedelta(days=1)
    fake = Fake(routes=[{"requests": [req("summary", y), req("dishes", y), req("on_shift", y)]}], comments=[""])
    svc.quick.client = svc.assistant.client = fake
    ans = await svc.ask(1, "выручка и топ блюд за вчера, и кто сейчас на смене?")
    assert ans.kind == "quick"
    for part in ("💰 Выручка", "🍽 Топ блюд", "На смене"):
        assert part in ans.text
    assert ans.text.count("— — —") == 2
    assert [r.intent for r in svc.conversation(1).last_route] == ["summary", "dishes", "on_shift"]
    comment_calls = [c for c in fake.calls if "format" not in c.get("output_config", {}) and not c.get("agent")]
    assert len(comment_calls) == 1                      # один комментарий на весь ответ


async def test_one_unknown_part_sends_whole_question_to_assistant(svc):
    y = date.today() - timedelta(days=1)
    fake = Fake(routes=[{"requests": [req("summary", y), req("other", y)]}], agent=["Сделал график."])
    svc.quick.client = svc.assistant.client = fake
    ans = await svc.ask(1, "выручка за вчера и нарисуй график по часам")
    assert ans.kind == "smart"


@pytest.mark.parametrize("intent,item,expect", [
    ("paytypes", "", "Банковские карты"),
    ("weekdays", "", "Сильнее всего"),
    ("discounts", "", "Скидка 10% постоянным"),
    ("abc", "", "A — дают 80% выручки"),
    ("dish", "рибай", "Стейк рибай"),
    ("waiter", "Анну Иванову", "Иванова Анна"),
])
async def test_new_reports(svc, intent, item, expect):
    y = date.today() - timedelta(days=1)
    svc.quick.client = Fake(routes=[{"requests": [req(intent, y - timedelta(days=27), y, item=item)]}], comments=[""])
    ans = await svc.ask(1, "вопрос")
    assert ans.kind == "quick" and expect in ans.text, ans.text


async def test_unknown_dish_is_reported_honestly(svc):
    y = date.today() - timedelta(days=1)
    svc.quick.client = Fake(routes=[{"requests": [req("dish", y, item="борщ по-флотски")]}], comments=[""])
    ans = await svc.ask(1, "сколько продали борща")
    assert "нет" in ans.text and "💬" not in ans.text


async def test_why_is_computed_by_code(svc):
    y = date.today() - timedelta(days=1)
    from iikobot.tools import ResultStore, ToolContext, call_tool
    ctx = ToolContext(iiko=svc.iiko, org=ORG, store=ResultStore())
    now = (await call_tool(ctx, "sales_summary", {"date_from": y.isoformat(), "date_to": y.isoformat(),
                                                   "departments": ["Ресторан А"], "compare_previous": False}))["итого"]
    w = y - timedelta(days=7)
    was = (await call_tool(ctx, "sales_summary", {"date_from": w.isoformat(), "date_to": w.isoformat(),
                                                   "departments": ["Ресторан А"], "compare_previous": False}))["итого"]
    fake = Fake(routes=[{"requests": [req("why", y)]}],
                comments=["Главная причина — число чеков, средний чек почти не изменился."])
    svc.quick.client = svc.assistant.client = fake
    ans = await svc.ask(1, "почему вчера упала выручка?")
    assert ans.kind == "quick" and "Почему" in ans.text
    assert not any(c.get("agent") for c in fake.calls)
    assert f"{round(now['выручка_со_скидкой']):,}".replace(",", " ") in ans.text
    assert f"{round(was['выручка_со_скидкой']):,}".replace(",", " ") in ans.text
    assert "из-за числа чеков" in ans.text and "из-за среднего чека" in ans.text
    assert "Официанты —" in ans.text and "💬 Главная причина" in ans.text


async def test_why_effects_add_up(svc):
    y = date.today() - timedelta(days=1)
    r = Route("why", y - timedelta(days=6), y, ["Ресторан А"])
    from iikobot.tools import ResultStore, ToolContext
    _, _, f = await svc.quick._why(ToolContext(iiko=svc.iiko, org=ORG, store=ResultStore()), r, date.today())
    assert f["эффект_чеков"] + f["эффект_среднего_чека"] == pytest.approx(f["разница"], abs=0.02)


async def test_explicit_comparison_period(svc):
    t = date.today()
    m1 = (t.replace(day=1) - timedelta(days=1)).replace(day=1)        # прошлый месяц
    m1_end = t.replace(day=1) - timedelta(days=1)
    m0_end = m1 - timedelta(days=1)
    m0 = m0_end.replace(day=1)                                         # позапрошлый
    svc.quick.client = Fake(routes=[{"requests": [req("summary", m1, m1_end, cmp=(m0, m0_end))]}], comments=[""])
    ans = await svc.ask(1, "сравни прошлый месяц с позапрошлым")
    from iikobot.quick import period_name
    assert f"Прошлый период ({period_name(m0, m0_end, t)})" in ans.text


def test_name_matching():
    assert name_matches("Анну", "Иванова Анна")
    assert name_matches("анна иванова", "Иванова Анна")
    assert name_matches("рибай", "Стейк рибай")
    assert name_matches("цезаря", "Салат Цезарь с курицей")
    assert not name_matches("Олег", "Иванова Анна")
    assert not name_matches("стейк", "Цезарь с курицей")
    assert not name_matches("", "Иванова Анна")


# ---------------------------------------------------------------- справочник для маршрутизатора
def test_router_guide_covers_every_report_and_examples_are_valid(svc):
    from iikobot.quick import EXAMPLES, EXAMPLES_TODAY, GUIDE, INTENTS, ROUTER_GUIDE, QuickAnswers
    assert EXAMPLES_TODAY.weekday() == 2                       # в подсказке написано «среда»
    for intent in GUIDE:
        assert f"- {intent}:" in ROUTER_GUIDE
        assert hasattr(QuickAnswers, f"_{intent}"), f"для {intent} нет отчёта в коде"
    assert set(INTENTS) == set(GUIDE) | {"other"}
    for q, reqs in EXAMPLES:
        for r in reqs:
            full = json.loads(__import__("iikobot.quick", fromlist=["_example_json"])._example_json([r]))["requests"][0]
            route = svc.quick._one(full, EXAMPLES_TODAY)
            assert (route is None) == (r["intent"] == "other"), f"пример «{q}» не разбирается: {r}"


async def test_router_guide_is_cached_and_date_goes_after_it(svc):
    y = date.today() - timedelta(days=1)
    fake = Fake(routes=[route("summary", y)], comments=[""])
    svc.quick.client = fake
    await svc.ask(1, "выручка вчера")
    system = fake.calls[0]["system"]
    assert "СПРАВОЧНИК ОТЧЁТОВ" in system[0]["text"] and "СПИСОК НАЗВАНИЙ" in system[1]["text"]
    assert system[1]["cache_control"] == {"type": "ephemeral"}   # справочник + названия — в кэше
    assert "Стейк рибай" in system[1]["text"] and "Иванова Анна" in system[1]["text"]
    for block in system[:2]:
        assert date.today().isoformat() not in block["text"]     # иначе кэш сбрасывался бы каждый день
    assert date.today().isoformat() in system[2]["text"]
    assert fake.calls[0]["output_config"]["effort"] == "medium" and "thinking" not in fake.calls[0]


# ---------------------------------------------------------------- голосовые, названия, переспрос, уточнение
from iikobot.quick import resolve_name  # noqa: E402


def test_resolve_name_handles_voice_mistakes():
    dishes = ["Стейк рибай", "Цезарь с курицей", "Борщ с говядиной", "Лосось на гриле", "Стейк из лосося"]
    assert resolve_name("ребай", dishes)[0] == "Стейк рибай"            # ошибка распознавания
    assert resolve_name("цезаря", dishes)[0] == "Цезарь с курицей"      # падеж
    assert resolve_name("борщ", dishes)[0] == "Борщ с говядиной"
    best, cands = resolve_name("стейк", dishes)
    assert best is None and len(cands) == 2                              # два стейка — оставить как сказали
    assert resolve_name("пицца пепперони", dishes) == (None, [])
    staff = ["Иванова Анна", "Петров Олег", "Смирнова Мария"]
    assert resolve_name("аню", staff)[0] is None or resolve_name("аню", staff)[0] == "Иванова Анна"
    assert resolve_name("анну иванову", staff)[0] == "Иванова Анна"
    assert resolve_name("олегу", staff)[0] == "Петров Олег"


async def test_misheard_dish_is_mapped_to_real_name(svc):
    y = date.today() - timedelta(days=1)
    svc.quick.client = Fake(routes=[{"requests": [req("dish", y - timedelta(days=6), y, item="ребай")]}], comments=[""])
    ans = await svc.ask(1, "(голосовое сообщение, расшифровка) как там ребай продаётся")
    assert "Стейк рибай" in ans.text and "Выручка:" in ans.text


async def test_cheap_model_mistake_is_rechecked_by_stronger_model(svc):
    y = date.today() - timedelta(days=1)
    fake = Fake(routes=[{"requests": [req("summary", y, y + timedelta(days=5))], "clarify": ""},   # дата в будущем
                        {"requests": [req("summary", y)], "clarify": ""}], comments=[""])
    svc.quick.client = fake
    svc.quick.escalate_model = "claude-opus-5-5"
    ans = await svc.ask(1, "скока вчера по деньгам")
    assert ans.kind == "quick" and "💰 Выручка" in ans.text
    models = [c["model"] for c in fake.calls if "format" in c.get("output_config", {})]
    assert models == ["claude-haiku-5-5", "claude-opus-5-5"]


async def test_good_answer_is_not_rechecked(svc):
    y = date.today() - timedelta(days=1)
    fake = Fake(routes=[{"requests": [req("summary", y)], "clarify": ""}], comments=[""])
    svc.quick.client = fake
    svc.quick.escalate_model = "claude-opus-5-5"
    await svc.ask(1, "выручка вчера")
    assert [c["model"] for c in fake.calls if "format" in c.get("output_config", {})] == ["claude-haiku-5-5"]


async def test_clarifying_question_then_answer(svc):
    y = date.today() - timedelta(days=1)
    fake = Fake(routes=[{"requests": [], "clarify": "Какая Анна: Иванова или Смирнова?"},
                        {"requests": [req("waiter", y, item="Иванова Анна")], "clarify": ""}], comments=[""])
    svc.quick.client = fake
    a1 = await svc.ask(1, "как вчера отработала анна")
    assert "Какая Анна" in a1.text
    a2 = await svc.ask(1, "иванова")
    assert "Иванова Анна" in a2.text and "Выручка:" in a2.text
    second = [c for c in fake.calls if "format" in c.get("output_config", {})][1]
    assert "как вчера отработала анна" in second["messages"][0]["content"]   # разобран вместе с исходным вопросом
