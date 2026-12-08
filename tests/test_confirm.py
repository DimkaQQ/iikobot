"""«Понял так: … Сделать?» — кнопки Да / Добавить / Отмена в Telegram."""
from datetime import date, timedelta
from types import SimpleNamespace as NS

import pytest

from iikobot.config import Settings
from iikobot.telegram_bot import IikoBot
from tests.test_quick import ORG, Fake, req


class FakeTg:
    def __init__(self):
        self.sent, self.edits, self._id = [], [], 100

    async def send_message(self, chat, text, reply_markup=None, **kw):
        self._id += 1
        self.sent.append(NS(chat=chat, text=text, kb=reply_markup, id=self._id))
        return NS(message_id=self._id)

    async def edit_message_text(self, text, chat_id=None, message_id=None, **kw):
        self.edits.append((message_id, text))

    async def edit_message_reply_markup(self, chat_id=None, message_id=None, reply_markup=None):
        self.edits.append((message_id, None))

    async def send_chat_action(self, *a, **kw):
        pass

    async def send_photo(self, *a, **kw):
        self.sent.append(NS(chat=a[0], text="[фото]", kb=None, id=0))


@pytest.fixture
async def bot(monkeypatch, tmp_path):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    monkeypatch.setenv("DB_ENABLED", "false")
    monkeypatch.chdir(tmp_path)
    s = Settings("", "", "", True, "claude-opus-5-5", "123456:TEST", {1}, ORG, demo=True)
    b = IikoBot(s)
    b.bot = FakeTg()
    yield b
    await b.svc.close()


def buttons(msg):
    return [x.callback_data for row in msg.kb.inline_keyboard for x in row]


async def test_asks_before_doing_and_does_after_yes(bot):
    y = date.today() - timedelta(days=1)
    fake = Fake(routes=[{"requests": [req("report", y)]}], comments=[""])
    bot.svc.quick.client = bot.svc.assistant.client = fake
    await bot.propose(1, "сделай мне отчёт за вчера")
    ask = bot.bot.sent[-1]
    assert ask.text.startswith("Понял так:") and "Отчёт для руководителя" in ask.text and "Сделать?" in ask.text
    assert "вчера" in ask.text
    pid = buttons(ask)[0].split(":")[1]
    assert buttons(ask) == [f"plan:{pid}:yes", f"plan:{pid}:add", f"plan:{pid}:no"]
    n = len(fake.calls)
    assert n == 1                                    # пока только понял вопрос, отчёт не собирал
    await bot.plan_choice(1, pid, "yes")
    assert any("📊 Отчёт" in m.text for m in bot.bot.sent[1:])
    assert (ask.id, None) not in bot.bot.edits and any(e[0] == ask.id and "✅ Делаю" in e[1] for e in bot.bot.edits)
    assert bot.plan_alert(1, pid)                    # второй раз нажать нельзя


async def test_add_more_then_yes(bot):
    y = date.today() - timedelta(days=1)
    fake = Fake(routes=[{"requests": [req("summary", y)]}, {"requests": [req("dishes", y)]}], comments=[""])
    bot.svc.quick.client = bot.svc.assistant.client = fake
    await bot.propose(1, "выручка за вчера")
    pid = buttons(bot.bot.sent[-1])[0].split(":")[1]
    await bot.plan_choice(1, pid, "add")
    assert "Что добавить" in bot.bot.sent[-1].text
    await bot.propose(1, "и топ блюд")
    ask = bot.bot.sent[-1]
    assert "Выручка, чеки" in ask.text and "Топ блюд" in ask.text
    pid2 = buttons(ask)[0].split(":")[1]
    assert pid2 != pid and bot.plan_alert(1, pid)    # старые кнопки больше не работают
    await bot.plan_choice(1, pid2, "yes")
    final = bot.bot.sent[-1].text
    assert "💰 Выручка" in final and "🍽 Топ блюд" in final


async def test_add_complex_part_goes_to_assistant_after_reports(bot):
    y = date.today() - timedelta(days=1)
    fake = Fake(routes=[{"requests": [req("summary", y)]}, {"requests": [req("other", y)]}],
                comments=[""], agent=["Совет: поставьте второго официанта в пятницу."])
    bot.svc.quick.client = bot.svc.assistant.client = fake
    await bot.propose(1, "выручка за вчера")
    pid = buttons(bot.bot.sent[-1])[0].split(":")[1]
    await bot.plan_choice(1, pid, "add")
    await bot.propose(1, "и что посоветуешь")
    ask = bot.bot.sent[-1]
    assert "Вопрос ИИ-ассистенту" in ask.text and "Выручка, чеки" in ask.text
    await bot.plan_choice(1, buttons(ask)[0].split(":")[1], "yes")
    texts = [m.text for m in bot.bot.sent]
    assert any("💰 Выручка" in t for t in texts) and any("Совет" in t for t in texts)


async def test_cancel_and_replace(bot):
    y = date.today() - timedelta(days=1)
    fake = Fake(routes=[{"requests": [req("summary", y)]}, {"requests": [req("dishes", y)]}])
    bot.svc.quick.client = bot.svc.assistant.client = fake
    await bot.propose(1, "выручка за вчера")
    first = bot.bot.sent[-1]
    pid = buttons(first)[0].split(":")[1]
    await bot.propose(1, "нет, лучше топ блюд")           # новый вопрос без нажатия — заменяет старый
    assert any(e[0] == first.id and "Заменено" in e[1] for e in bot.bot.edits) and bot.plan_alert(1, pid)
    pid2 = buttons(bot.bot.sent[-1])[0].split(":")[1]
    await bot.plan_choice(1, pid2, "no")
    assert any("Отменено" in (e[1] or "") for e in bot.bot.edits)
    assert len(fake.calls) == 2                           # ничего не собиралось, комментариев не было


async def test_confirm_can_be_turned_off(bot):
    y = date.today() - timedelta(days=1)
    bot.confirm = False
    bot.svc.quick.client = Fake(routes=[{"requests": [req("summary", y)]}], comments=[""])
    await bot.propose(1, "выручка за вчера")
    assert "💰 Выручка" in bot.bot.sent[-1].text


async def test_misunderstood_questions_are_logged(bot):
    y = date.today() - timedelta(days=1)
    fake = Fake(routes=[{"requests": [req("summary", y)]}, {"requests": [req("dishes", y)]},
                        {"requests": [req("hours", y)]}])
    bot.svc.quick.client = bot.svc.assistant.client = fake
    await bot.propose(1, "сколько вчера по кухне")
    await bot.propose(1, "нет, по группам блюд вчера")             # переписал — значит, понято не так
    pid = buttons(bot.bot.sent[-1])[0].split(":")[1]
    await bot.plan_choice(1, pid, "no")                           # отменил
    rows = bot.svc.feedback.rows()
    assert [r["kind"] for r in rows] == ["replaced", "cancel"]
    assert rows[0]["question"] == "сколько вчера по кухне" and rows[0]["then"] == "нет, по группам блюд вчера"
    assert "Выручка" in rows[0]["understood"][0]
    text = bot.svc.feedback.summary()
    assert "переписал" in text and "отменил" in text and "«сколько вчера по кухне»" in text


async def test_clarify_is_logged_with_answer(bot):
    y = date.today() - timedelta(days=1)
    fake = Fake(routes=[{"requests": [], "clarify": "Какая Анна?"},
                        {"requests": [req("waiter", y, item="Иванова Анна")], "clarify": ""}], comments=[""])
    bot.svc.quick.client = bot.svc.assistant.client = fake
    await bot.propose(1, "как анна")
    assert "Какая Анна" in bot.bot.sent[-1].text
    await bot.propose(1, "иванова")
    r = bot.svc.feedback.rows()[-1]
    assert r["kind"] == "clarify" and r["question"] == "как анна" and r["then"] == "иванова"


async def test_welcome_buttons_answer_right_away(bot):
    fake = Fake(comments=["", "", "", "", ""])
    bot.svc.quick.client = bot.svc.assistant.client = fake
    kb = bot.help_keyboard()
    names = [b.callback_data[4:] for row in kb.inline_keyboard for b in row if b.callback_data]
    assert names == ["revenue", "week", "dishes", "why", "shift"]
    expect = {"revenue": "💰 Выручка", "week": "📊 Отчёт", "dishes": "🍽 Топ блюд", "why": "Почему",
              "shift": "На смене"}
    for name in names:
        await bot.answer(1, "", preset=name)
        assert expect[name] in bot.bot.sent[-1].text or any(expect[name] in m.text for m in bot.bot.sent[-3:])
    assert not any("format" in c.get("output_config", {}) for c in fake.calls)   # без маршрутизатора
    assert not any(c.get("agent") for c in fake.calls)


def test_admin_list(bot, monkeypatch):
    assert bot.admins() == {1}                          # пусто — все разрешённые
    monkeypatch.setenv("ADMIN_USERS", "7, 8")
    assert bot.admins() == {7, 8}


async def test_small_talk_answers_at_once(bot):
    fake = Fake(routes=[{"requests": [], "clarify": "", "reply": "Здравствуйте! Спросите, например: «Сколько сделали вчера?»"}])
    bot.svc.quick.client = bot.svc.assistant.client = fake
    await bot.propose(1, "Привет привет")
    last = bot.bot.sent[-1]
    assert last.text.startswith("Здравствуйте!") and "Сделать?" not in last.text
    assert last.kb is None and "демо" not in last.text
    assert len(fake.calls) == 1                      # только маршрутизатор, ассистент не звали


async def test_chat_reply_with_numbers_goes_to_assistant(bot):
    fake = Fake(routes=[{"requests": [], "clarify": "", "reply": "Привет! Вчера было 1 500 000"}])
    bot.svc.quick.client = bot.svc.assistant.client = fake
    await bot.propose(1, "привет")
    assert "Сделать?" in bot.bot.sent[-1].text      # выдуманные цифры не показываем — вопрос ассистенту
