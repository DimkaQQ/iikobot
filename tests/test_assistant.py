from datetime import date
from types import SimpleNamespace as NS

from iikobot.assistant import Assistant, Conversation
from tests.fake_iiko import FakeIiko
from tests.test_tools import ORG


class FakeMessages:
    def __init__(self, script):
        self.script = list(script)
        self.calls = []

    async def create(self, **kw):
        self.calls.append(kw)
        return self.script.pop(0)


def fake_client(script):
    msgs = FakeMessages(script)
    return NS(beta=NS(messages=msgs)), msgs


def text(t):
    return NS(content=[NS(type="text", text=t)], stop_reason="end_turn")


def tool(name, inp, id_="t1"):
    return NS(content=[NS(type="tool_use", id=id_, name=name, input=inp)], stop_reason="tool_use")


async def test_tool_loop_and_footer():
    client, msgs = fake_client([
        tool("sales_summary", {"date_from": "2026-12-04", "date_to": "2026-12-04"}),
        text("Выручка вчера 100 000 ₽"),
    ])
    a = Assistant(FakeIiko().client(), ORG, client=client)
    conv = Conversation()
    ans = await a.ask(conv, "выручка вчера?", today=date(2026, 12, 5))
    assert ans.text == "Выручка вчера 100 000 ₽"
    assert "Данные из iiko" in ans.sources_footer()
    assert "2026-12-05, суббота" in msgs.calls[0]["messages"][0]["content"]
    tr = msgs.calls[1]["messages"][2]["content"][0]  # список общий, смотрим по индексу
    assert tr["type"] == "tool_result" and not tr["is_error"]
    assert msgs.calls[0]["fallbacks"] == "default"


async def test_guard_flags_numbers_without_data():
    client, _ = fake_client([text("Выручка примерно 250000")])
    a = Assistant(FakeIiko().client(), ORG, client=client)
    ans = await a.ask(Conversation(), "сколько выручка?")
    assert "не подтверждены" in ans.text


async def test_error_reported_in_footer():
    client, _ = fake_client([
        tool("sales_summary", {"date_from": "2026-12-01", "date_to": "2026-12-01", "departments": ["Чужой ресторан"]}),
        text("Нет доступа к этому ресторану."),
    ])
    a = Assistant(FakeIiko().client(), ORG, client=client)
    ans = await a.ask(Conversation(), "выручка чужого ресторана")
    assert "Ошибки запросов" in ans.sources_footer()


async def test_model_and_effort_settings(monkeypatch):
    monkeypatch.setenv("CLAUDE_EFFORT", "medium")
    client, msgs = fake_client([text("ок")])
    await Assistant(FakeIiko().client(), ORG, model="claude-haiku-5-5", client=client).ask(Conversation(), "привет")
    assert msgs.calls[0]["output_config"] == {"effort": "medium"}
    assert "fallbacks" not in msgs.calls[0] and "betas" not in msgs.calls[0]  # у Haiku нет подстраховки
    client, msgs = fake_client([text("ок")])
    await Assistant(FakeIiko().client(), ORG, model="claude-sonnet-5-5", client=client).ask(Conversation(), "привет")
    assert msgs.calls[0]["fallbacks"] == "default"
