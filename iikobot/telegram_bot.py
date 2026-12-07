"""Telegram-бот. Запуск: python -m iikobot.telegram_bot"""
from __future__ import annotations

import asyncio
import io
import logging
import os
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from aiogram import Bot, Dispatcher, F
from aiogram.enums import ChatAction
from aiogram.filters import Command
from aiogram.types import (BotCommand, BufferedInputFile, CallbackQuery, InlineKeyboardButton,
                           InlineKeyboardMarkup, Message)

from .assistant import Answer, Assistant, Conversation
from .config import Settings, make_iiko_client
from .iiko_api import WriteGuard, audit
from .iiko_client import IikoClient
from .outputs import SheetsExporter
from .speech import SpeechError, Transcriber

log = logging.getLogger("iikobot")

HELP = (
    "Я отвечаю только по данным из iiko. Можно писать или говорить голосом. Примеры:\n"
    "• Сколько сделали вчера?\n"
    "• Отчёт для руководителя за прошлую неделю, и в табличку\n"
    "• Покажи выручку по дням за месяц\n"
    "• Топ-10 блюд за месяц и что не продаётся\n"
    "• Кто из официантов лучше допродаёт десерты и напитки?\n"
    "• Что упало по сравнению с прошлой неделей?\n"
    "• Удаления за неделю по официантам\n"
    "• ABC-анализ меню за месяц в Google Таблицу\n"
    "• Остатки лосося / отрицательные остатки на складах\n\n"
    "Быстрые отчёты: /day — за вчера, /week — прошлая неделя, /month — этот месяц\n"
    "/new — новый разговор, /departments — подразделения из iiko"
)

QUICK = {
    "day": "Отчёт для руководителя сети за вчера.",
    "week": "Отчёт для руководителя сети за прошлую неделю (пн–вс) с графиком выручки по дням.",
    "month": "Отчёт для руководителя сети за текущий месяц (с 1-го числа по вчера) в сравнении с тем же "
             "периодом прошлого месяца, с графиком выручки по дням.",
}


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


class IikoBot:
    def __init__(self, s: Settings):
        self.s = s
        self.iiko = make_iiko_client(s)
        self.sheets = SheetsExporter()
        self.writes = WriteGuard()
        self.assistant = Assistant(self.iiko, s.org, model=s.claude_model, sheets=self.sheets,
                                   write_guard=self.writes)
        self.stt = Transcriber()
        self.conversations: dict[int, Conversation] = {}
        self.locks: dict[int, asyncio.Lock] = {}
        self.bot = Bot(s.telegram_token)
        self.dp = Dispatcher()
        self._register()

    def allowed(self, m: Message) -> bool:
        return bool(m.from_user and m.from_user.id in self.s.telegram_allowed_users)

    # ------------------------------------------------------------ ответ
    async def answer(self, chat_id: int, question: str, reply_to: Message | None = None) -> None:
        lock = self.locks.setdefault(chat_id, asyncio.Lock())
        if lock.locked() and reply_to:
            await reply_to.answer("Ещё отвечаю на предыдущий вопрос, подождите.")
            return
        async with lock:
            conv = self.conversations.setdefault(chat_id, Conversation())

            async def typing() -> None:
                while True:
                    await self.bot.send_chat_action(chat_id, ChatAction.TYPING)
                    await asyncio.sleep(4)

            t = asyncio.create_task(typing())
            try:
                ans = await self.assistant.ask(conv, question)
            except Exception as e:
                log.exception("ошибка при ответе")
                conv.reset()
                ans = Answer(f"Не получилось ответить: {type(e).__name__}: {e}", [])
            finally:
                t.cancel()
            await self.send(chat_id, ans)

    async def send(self, chat_id: int, ans: Answer) -> None:
        for a in ans.attachments:
            await self.bot.send_photo(chat_id, BufferedInputFile(a.data, "chart.png"), caption=a.caption or None)
        footer = ans.sources_footer()
        if self.s.demo:
            footer = "🧪 ДЕМО-ДАННЫЕ — не из вашего iiko\n" + footer
        text = ans.text + ("\n\n" + footer if footer else "")
        for part in split_message(text):
            await self.bot.send_message(chat_id, part, disable_web_page_preview=True)
        for a in ans.actions:
            a.chat_id = chat_id
            kb = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="✅ Выполнить", callback_data=f"act:{a.action_id}:yes"),
                InlineKeyboardButton(text="❌ Отмена", callback_data=f"act:{a.action_id}:no"),
            ]])
            await self.bot.send_message(chat_id, a.summary()[:4000] + "\n\nПодтверждение действует 15 минут.",
                                        reply_markup=kb, disable_web_page_preview=True)

    # ------------------------------------------------------------ обработчики
    def _register(self) -> None:
        dp = self.dp

        @dp.message(Command("start", "help"))
        async def on_help(m: Message) -> None:
            if not self.allowed(m):
                await m.answer(f"Нет доступа. Ваш Telegram id: {m.from_user.id if m.from_user else '?'} — "
                               "передайте его администратору бота.")
                return
            await m.answer(HELP)

        @dp.message(Command("new"))
        async def on_new(m: Message) -> None:
            if self.allowed(m):
                self.conversations.pop(m.chat.id, None)
                await m.answer("Начинаем новый разговор.")

        @dp.message(Command("day", "week", "month"))
        async def on_quick(m: Message) -> None:
            if not self.allowed(m):
                return
            cmd = (m.text or "").split()[0].lstrip("/").split("@")[0]
            self.conversations.pop(m.chat.id, None)  # быстрый отчёт — с чистого листа
            await self.answer(m.chat.id, QUICK[cmd], reply_to=m)

        @dp.message(Command("departments"))
        async def on_departments(m: Message) -> None:
            if not self.allowed(m):
                return
            try:
                deps = await self.iiko.departments()
            except Exception as e:
                await m.answer(f"Ошибка iiko: {e}")
                return
            lines = [f"• {d.get('name')} — {d.get('type')}" for d in deps if d.get("name")]
            for part in split_message("Подразделения в iiko:\n" + "\n".join(lines)):
                await m.answer(part)

        @dp.message(F.voice | F.audio | F.video_note)
        async def on_voice(m: Message) -> None:
            if not self.allowed(m):
                await m.answer("Нет доступа.")
                return
            media = m.voice or m.audio or m.video_note
            if media.duration and media.duration > 300:
                await m.answer("Голосовое длиннее 5 минут — сократите, пожалуйста.")
                return
            await self.bot.send_chat_action(m.chat.id, ChatAction.TYPING)
            try:
                buf = io.BytesIO()
                await self.bot.download(media, destination=buf)
                name = getattr(media, "file_name", None) or ("video.mp4" if m.video_note else "voice.ogg")
                text = await self.stt.transcribe(buf.getvalue(), name)
            except SpeechError as e:
                await m.answer(f"Не разобрал голосовое: {e}. Попробуйте ещё раз или напишите текстом.")
                return
            except Exception as e:
                log.exception("распознавание")
                await m.answer(f"Ошибка распознавания: {type(e).__name__}: {e}")
                return
            await m.answer(f"🎤 «{text}»")
            await self.answer(m.chat.id, f"(голосовое сообщение, расшифровка) {text}", reply_to=m)

        @dp.callback_query(F.data.startswith("act:"))
        async def on_action(c: CallbackQuery) -> None:
            _, action_id, choice = (c.data or "").split(":", 2)
            uid = c.from_user.id
            if not self.writes.can_confirm(uid, self.s.telegram_allowed_users):
                await c.answer("Нет прав подтверждать изменения в iiko", show_alert=True)
                return
            a = self.writes.pending.get(action_id)
            if a is None or getattr(a, "chat_id", None) != (c.message.chat.id if c.message else None):
                self.writes.pending.pop(action_id, None)
                await c.answer("Действие не найдено или устарело", show_alert=True)
                return
            a = self.writes.pop(action_id)
            if a is None:
                await c.answer("Подтверждение истекло (15 минут). Попросите заново.", show_alert=True)
                return
            await c.answer()
            if c.message:
                await c.message.edit_reply_markup(reply_markup=None)
            conv = self.conversations.setdefault(c.message.chat.id, Conversation())
            if choice != "yes":
                audit(uid, a, "cancelled")
                conv.notes.append(f"пользователь ОТМЕНИЛ действие {a.action_id}: {a.description}")
                await self.bot.send_message(c.message.chat.id, f"❌ {a.action_id} отменено, в iiko ничего не менялось.")
                return
            try:
                status, _, data = await self.iiko.call(a.method, a.path, a.query, a.body, a.body_format)
                detail = str(data)[:1500]
                audit(uid, a, f"done {status}", detail)
                conv.notes.append(f"действие {a.action_id} ВЫПОЛНЕНО (HTTP {status}): {a.description}. Ответ iiko: {detail[:800]}")
                await self.bot.send_message(c.message.chat.id, f"✅ {a.action_id} выполнено в iiko (HTTP {status}).\n"
                                                               f"Ответ iiko: {detail[:3000]}")
            except Exception as e:
                audit(uid, a, "error", str(e))
                conv.notes.append(f"действие {a.action_id} НЕ выполнено, ошибка iiko: {e}")
                await self.bot.send_message(c.message.chat.id, f"⚠️ {a.action_id} не выполнено: {e}")

        @dp.message(F.text)
        async def on_text(m: Message) -> None:
            if not self.allowed(m):
                await m.answer("Нет доступа.")
                return
            await self.answer(m.chat.id, m.text or "", reply_to=m)

    # ------------------------------------------------------------ ежедневный отчёт
    async def daily_report_loop(self) -> None:
        at = os.getenv("DAILY_REPORT_TIME", "").strip()   # например 09:30
        if not at:
            return
        tz = ZoneInfo(os.getenv("REPORT_TZ", "Europe/Moscow"))
        hh, mm = map(int, at.split(":"))
        chats = [int(x) for x in os.getenv("DAILY_REPORT_CHATS", "").replace(" ", "").split(",") if x] \
            or sorted(self.s.telegram_allowed_users)
        question = os.getenv("DAILY_REPORT_PROMPT", QUICK["day"])
        log.info("Ежедневный отчёт в %s (%s) для %s", at, tz, chats)
        while True:
            now = datetime.now(tz)
            nxt = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
            if nxt <= now:
                nxt += timedelta(days=1)
            await asyncio.sleep((nxt - now).total_seconds())
            for chat in chats:
                try:
                    self.conversations.pop(chat, None)
                    await self.bot.send_message(chat, "☀️ Утренний отчёт")
                    await self.answer(chat, question)
                except Exception:
                    log.exception("ежедневный отчёт для %s", chat)

    async def run(self) -> None:
        await self.bot.set_my_commands([
            BotCommand(command="day", description="Отчёт за вчера"),
            BotCommand(command="week", description="Отчёт за прошлую неделю"),
            BotCommand(command="month", description="Отчёт за текущий месяц"),
            BotCommand(command="new", description="Новый разговор"),
            BotCommand(command="departments", description="Подразделения в iiko"),
            BotCommand(command="help", description="Что я умею"),
        ])
        daily = asyncio.create_task(self.daily_report_loop())
        try:
            await self.dp.start_polling(self.bot)
        finally:
            daily.cancel()
            await self.iiko.close()


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    s = Settings.from_env()
    if not s.telegram_token:
        raise SystemExit("Не задан TELEGRAM_BOT_TOKEN")
    if s.demo:
        log.warning("ДЕМО-РЕЖИМ: бот работает на выдуманных данных, не на вашем iiko")
    if not s.telegram_allowed_users:
        log.warning("TELEGRAM_ALLOWED_USERS пуст — бот никому не будет отвечать")
    await IikoBot(s).run()


if __name__ == "__main__":
    asyncio.run(main())
