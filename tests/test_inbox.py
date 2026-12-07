"""Несколько сообщений подряд — один вопрос; сообщения во время ответа не теряются; порядок сохраняется."""
import asyncio

from iikobot.inbox import Inbox, join_messages


async def test_messages_in_a_row_become_one_question():
    got = []

    async def handler(chat, text):
        got.append((chat, text))

    box = Inbox(handler, wait=0.05)
    box.add(1, "выручка")
    await asyncio.sleep(0.02)
    box.add(1, "за вчера")
    box.add(2, "кто на смене")
    await asyncio.sleep(0.2)
    assert (2, "кто на смене") in got
    q = [t for c, t in got if c == 1]
    assert len(q) == 1 and "1) выручка" in q[0] and "2) за вчера" in q[0]


async def test_voice_keeps_order_and_messages_during_answer_wait():
    got = []
    slow = asyncio.Event()

    async def handler(chat, text):
        got.append(text)
        if len(got) == 1:
            await slow.wait()          # первый ответ долгий

    box = Inbox(handler, wait=0.05)
    voice = box.reserve(1)             # голосовое пришло первым, расшифровка ещё идёт
    box.add(1, "и по официантам")
    await asyncio.sleep(0.15)
    assert got == []                   # ждём расшифровку
    voice.set_result("(голосовое) выручка за неделю")
    await asyncio.sleep(0.15)
    assert got[0].index("выручка за неделю") < got[0].index("по официантам")
    box.add(1, "а за месяц?")          # пришло, пока бот отвечает
    await asyncio.sleep(0.15)
    assert len(got) == 1 and box.busy(1)
    slow.set()
    await asyncio.sleep(0.15)
    assert got[1] == "а за месяц?" and not box.busy(1)


async def test_failed_voice_is_skipped():
    got = []

    async def handler(chat, text):
        got.append(text)

    box = Inbox(handler, wait=0.03)
    box.reserve(1).set_result(None)
    await asyncio.sleep(0.1)
    assert got == []
    assert join_messages([" один "]) == "один"
