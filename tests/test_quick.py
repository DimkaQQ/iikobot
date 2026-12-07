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
    monkeypatch.chdir(tmp_path)
    s = Settings("", "", "", True, "claude-opus-5-5", "", {1}, ORG, demo=True)
    sv = Services(s)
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
    assert "💬 Средний чек" in ans.text and "Сравнение: с " in ans.text
    assert not any(c.get("agent") for c in fake.calls)       # дорогая модель не вызывалась
    assert ans.cost < 0.002                                  # маршрут + комментарий на Haiku — доли цента
    d = ans.sources_detail(demo=True)
    assert "за " + y.strftime("%d.%m.%Y") in d and "Ресторан А" in d
    assert svc.conversation(1).last_route.intent == "summary"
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
    for part in ("📊 Отчёт · Сеть", "По ресторанам:", "🍽 Топ-5 блюд:", "👤 Официанты:"):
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
