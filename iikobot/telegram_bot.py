"""Telegram-бот. Запуск: python -m iikobot.telegram_bot"""
from __future__ import annotations

import asyncio
import logging

from aiogram import Bot, Dispatcher, F
from aiogram.enums import ChatAction
from aiogram.filters import Command
from aiogram.types import Message

from .assistant import Assistant, Conversation
from .config import Settings
from .iiko_client import IikoClient

log = logging.getLogger("iikobot")

HELP = (
    "Я отвечаю только по данным из iiko. Примеры:\n"
    "• Какая выручка была вчера и сколько чеков?\n"
    "• Отчёт для руководителя сети за прошлую неделю\n"
    "• Топ-10 блюд за месяц и 10 худших\n"
    "• Кто из официантов лучше всех допродаёт десерты и напитки за неделю?\n"
    "• Продажи по часам в субботу\n"
    "• Какие скидки давали вчера и на какую сумму?\n"
    "• Список поваров / кто работает в ресторане Б\n"
    "• Остаток лосося на складе\n"
    "• Где отрицательные остатки на складах?\n\n"
    "/new — начать новый разговор, /departments — подразделения из iiko"
)


def split_message(text: str, limit: int = 4000) -> list[str]:
    parts, buf = [], ""
    for line in text.splitlines(keepends=True):
        while len(line) > limit:
            parts.append(line[:limit])
            line = line[limit:]
        if len(buf) + len(line) > limit:
            parts.append(buf)
            buf = ""
        buf += line
    if buf.strip():
        parts.append(buf)
    return parts or ["(пустой ответ)"]


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    s = Settings.from_env()
    if not s.telegram_token:
        raise SystemExit("Не задан TELEGRAM_BOT_TOKEN")
    if not s.telegram_allowed_users:
        log.warning("TELEGRAM_ALLOWED_USERS пуст — бот никому не будет отвечать")

    iiko = IikoClient(s.iiko_url, s.iiko_login, s.iiko_password, s.iiko_verify_ssl)
    assistant = Assistant(iiko, s.org, model=s.claude_model)
    conversations: dict[int, Conversation] = {}
    locks: dict[int, asyncio.Lock] = {}

    bot = Bot(s.telegram_token)
    dp = Dispatcher()

    def allowed(m: Message) -> bool:
        return bool(m.from_user and m.from_user.id in s.telegram_allowed_users)

    @dp.message(Command("start", "help"))
    async def on_help(m: Message) -> None:
        if not allowed(m):
            await m.answer(f"Нет доступа. Ваш Telegram id: {m.from_user.id if m.from_user else '?'} — "
                           "передайте его администратору бота.")
            return
        await m.answer(HELP)

    @dp.message(Command("new"))
    async def on_new(m: Message) -> None:
        if allowed(m):
            conversations.pop(m.chat.id, None)
            await m.answer("Начинаем новый разговор.")

    @dp.message(Command("departments"))
    async def on_departments(m: Message) -> None:
        if not allowed(m):
            return
        try:
            deps = await iiko.departments()
        except Exception as e:
            await m.answer(f"Ошибка iiko: {e}")
            return
        lines = [f"• {d.get('name')} — {d.get('type')}" for d in deps if d.get("name")]
        for part in split_message("Подразделения в iiko:\n" + "\n".join(lines)):
            await m.answer(part)

    @dp.message(F.text)
    async def on_question(m: Message) -> None:
        if not allowed(m):
            await m.answer("Нет доступа.")
            return
        lock = locks.setdefault(m.chat.id, asyncio.Lock())
        if lock.locked():
            await m.answer("Ещё отвечаю на предыдущий вопрос, подождите.")
            return
        async with lock:
            conv = conversations.setdefault(m.chat.id, Conversation())

            async def typing() -> None:
                while True:
                    await bot.send_chat_action(m.chat.id, ChatAction.TYPING)
                    await asyncio.sleep(4)

            t = asyncio.create_task(typing())
            try:
                answer = await assistant.ask(conv, m.text or "")
                text = answer.text + ("\n\n" + answer.sources_footer() if answer.sources_footer() else "")
            except Exception as e:
                log.exception("ошибка при ответе")
                conv.reset()
                text = f"Не получилось ответить: {type(e).__name__}: {e}"
            finally:
                t.cancel()
            for part in split_message(text):
                await m.answer(part)

    try:
        await dp.start_polling(bot)
    finally:
        await iiko.close()


if __name__ == "__main__":
    asyncio.run(main())
