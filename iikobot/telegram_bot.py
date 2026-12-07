"""Telegram-бот. Запуск: python -m iikobot.telegram_bot"""
from __future__ import annotations

import asyncio
import io
import logging
import os
import secrets
from collections import OrderedDict
from datetime import datetime, timedelta  # noqa: F401
from typing import Any
from zoneinfo import ZoneInfo

from aiogram import Bot, Dispatcher, F
from aiogram.enums import ChatAction
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (BotCommand, BotCommandScopeChat, BufferedInputFile, CallbackQuery, InlineKeyboardButton,
                           InlineKeyboardMarkup, MenuButtonWebApp, Message, WebAppInfo)

from .assistant import Answer, Conversation
from .config import Settings
from .inbox import Inbox
from .services import Services
from .speech import SpeechError

log = logging.getLogger("iikobot")

HELP = (
    "Привет! Я считаю цифры вашего ресторана по данным кассы — ничего не выдумываю.\n"
    "Пишите или говорите голосом, можно несколько вопросов сразу.\n\n"
    "Например:\n"
    "• Сколько сделали вчера?\n"
    "• Почему упала выручка?\n"
    "• Как продаётся рибай за неделю?\n"
    "• Сравни ноябрь с октябрём\n\n"
    "Сложнее тоже можно: советы, графики, выгрузка в таблицу.\n\n"
    "/day /week /month — готовые отчёты · /app — дашборды · /new — новый разговор"
)
HELP_ADMIN = "\n\nДля администратора: /usage — расходы на ИИ · /misunderstood — что бот понял не так"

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
    def __init__(self, s: Settings, services: Services | None = None):
        self.s = s
        self.svc = services or Services(s)
        self.iiko, self.sheets, self.writes = self.svc.iiko, self.svc.sheets, self.svc.writes
        self.assistant, self.stt = self.svc.assistant, self.svc.stt
        self.conversations: dict[int, Conversation] = self.svc.conversations
        self.bot = Bot(s.telegram_token)
        self.dp = Dispatcher()
        self.web = None          # веб-приложение (iikobot.web.server.WebApp), если запущено
        self.username = ""
        # «Откуда данные» по каждому ответу: id кнопки → текст справки (последние 2000 ответов)
        self._sources: OrderedDict[str, str] = OrderedDict()
        # сообщения и голосовые подряд склеиваются в один вопрос; пришедшие во время ответа — ждут очереди
        self.inbox = Inbox(lambda chat, text: self.propose(chat, text))
        # перед выполнением бот показывает, как понял вопрос, и ждёт «✅ Да» (CONFIRM_REQUESTS=false — сразу)
        self.confirm = os.getenv("CONFIRM_REQUESTS", "true").lower() not in ("0", "false", "no")
        self._pending: dict[int, str] = {}   # чат → план, который ждёт кнопку
        self._adding: dict[int, str] = {}    # чат → план, к которому дописывают («➕ Добавить»)
        self._register()

    def web_url(self) -> str:
        return os.getenv("WEB_PUBLIC_URL", "").rstrip("/")

    def app_button(self) -> InlineKeyboardMarkup | None:
        url = self.web_url()
        if not url.startswith("https://"):
            return None
        return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="📊 Открыть приложение",
                                                                           web_app=WebAppInfo(url=url))]])

    def admins(self) -> set[int]:
        """ADMIN_USERS; пусто — все разрешённые пользователи."""
        ids = {int(x) for x in os.getenv("ADMIN_USERS", "").replace(" ", "").split(",") if x}
        return ids or set(self.s.telegram_allowed_users)

    def help_keyboard(self) -> InlineKeyboardMarkup:
        b = [InlineKeyboardButton(text=t, callback_data=f"ask:{k}") for k, t in self.svc.PRESETS.items()]
        rows = [b[i:i + 2] for i in range(0, len(b), 2)]
        url = self.web_url()
        if url.startswith("https://"):
            rows.append([InlineKeyboardButton(text="📱 Открыть приложение", web_app=WebAppInfo(url=url))])
        return InlineKeyboardMarkup(inline_keyboard=rows)

    def allowed(self, m: Message) -> bool:
        return bool(m.from_user and m.from_user.id in self.s.telegram_allowed_users)

    # ------------------------------------------------------------ ответ
    async def answer(self, chat_id: int, question: str, reply_to: Message | None = None,
                     report: str | None = None, preset: str | None = None) -> None:
        """Вопрос → ответ. report=day/week/month — готовый отчёт руководителю без вопроса ИИ."""
        lock = self.svc.lock(chat_id)
        if lock.locked() and reply_to:
            await reply_to.answer("Ещё отвечаю на предыдущий вопрос — отвечу и на этот следом.")
        async with lock:
            async def typing() -> None:
                while True:
                    await self.bot.send_chat_action(chat_id, ChatAction.TYPING)
                    await asyncio.sleep(4)

            t = asyncio.create_task(typing())
            try:
                if preset:
                    ans = await self.svc.preset(chat_id, preset)
                elif report:
                    ans = await self.svc.report(chat_id, report)
                else:
                    ans = await self.svc.ask(chat_id, question)
            finally:
                t.cancel()
            await self.send(chat_id, ans)

    # ------------------------------------------------------------ подтверждение «Сделать?»
    @staticmethod
    def plan_buttons(plan_id: str) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="✅ Да", callback_data=f"plan:{plan_id}:yes"),
             InlineKeyboardButton(text="➕ Добавить", callback_data=f"plan:{plan_id}:add")],
            [InlineKeyboardButton(text="❌ Отмена", callback_data=f"plan:{plan_id}:no")]])

    async def _close_buttons(self, chat_id: int, plan_id: Any, note: str = "") -> None:
        """Убрать кнопки у старого «Сделать?» (и дописать, чем кончилось). plan_id — id или сам план."""
        plan = plan_id if hasattr(plan_id, "message_id") else self.svc.plans.get(plan_id or "")
        if plan is None or plan.message_id is None:
            return
        try:
            if note:
                await self.bot.edit_message_text(self.svc.describe(plan).removesuffix("Сделать?").rstrip() + "\n\n" + note,
                                                 chat_id=chat_id, message_id=plan.message_id)
            else:
                await self.bot.edit_message_reply_markup(chat_id=chat_id, message_id=plan.message_id, reply_markup=None)
        except Exception as e:
            log.info("кнопки не убраны: %s", e)

    async def propose(self, chat_id: int, question: str) -> None:
        """Вопрос → «Понял так: … Сделать?» с кнопками. Если подтверждение выключено — сразу ответ."""
        await self.bot.send_chat_action(chat_id, ChatAction.TYPING)
        adding = self.svc.plans.get(self._adding.pop(chat_id, ""))
        if adding is not None:
            await self._close_buttons(chat_id, adding)
            plan = await self.svc.extend(adding, question)
        else:
            old = self._pending.pop(chat_id, None)
            if old:                                      # новый вопрос вместо неподтверждённого
                await self._close_buttons(chat_id, old, "↪️ Заменено новым вопросом")
                old_plan = self.svc.plans.get(old)
                if old_plan is not None:
                    self.svc.replaced(old_plan, question)
            plan = await self.svc.prepare(chat_id, question)
        if not self.confirm:
            await self.run_plan(chat_id, plan)
            return
        if not plan.routes and not plan.smart_q:         # делать нечего (например, лимит исчерпан)
            await self.run_plan(chat_id, plan)
            return
        msg = await self.bot.send_message(chat_id, self.svc.describe(plan), reply_markup=self.plan_buttons(plan.id))
        plan.message_id = msg.message_id
        self._pending[chat_id] = plan.id

    def plan_alert(self, chat: int, plan_id: str) -> str:
        plan = self.svc.plans.get(plan_id)
        if plan is None or plan.key != chat:
            return "Этот вопрос уже выполнен, отменён или устарел. Спросите ещё раз."
        return ""

    async def plan_choice(self, chat: int, plan_id: str, choice: str) -> None:
        """Кнопка под «Сделать?»: yes — выполнить, add — дописать вопрос, no — отменить."""
        plan = self.svc.plans.get(plan_id)
        if plan is None or plan.key != chat:
            return
        if choice == "add":
            self._adding[chat] = plan_id
            await self.bot.send_message(chat, "Что добавить? Напишите или скажите голосом — я соберу всё в один ответ.")
            return
        self.svc.plans.pop(plan_id, None)        # сразу — чтобы двойное нажатие не выполнило дважды
        self._pending.pop(chat, None)
        if self._adding.get(chat) == plan_id:
            self._adding.pop(chat, None)
        if choice == "no":
            self.svc.cancel(plan)
            await self._close_buttons(chat, plan, "❌ Отменено")
            return
        await self._close_buttons(chat, plan, "✅ Делаю…")
        await self.run_plan(chat, plan)

    async def run_plan(self, chat_id: int, plan: Any) -> None:
        async with self.svc.lock(chat_id):
            async def typing() -> None:
                while True:
                    await self.bot.send_chat_action(chat_id, ChatAction.TYPING)
                    await asyncio.sleep(4)

            t = asyncio.create_task(typing())
            try:
                answers = await self.svc.execute(plan)
            finally:
                t.cancel()
            for ans in answers:
                await self.send(chat_id, ans)

    async def send(self, chat_id: int, ans: Answer) -> None:
        for a in ans.attachments:
            await self.bot.send_photo(chat_id, BufferedInputFile(a.data, "chart.png"), caption=a.caption or None)
        extra = list(ans.links)
        if self.s.demo:
            extra.append("🧪 демо-данные")
        text = ans.text + ("\n\n" + "\n".join(extra) if extra else "")
        kb = None
        if ans.has_sources():
            sid = secrets.token_hex(6)
            self._sources[sid] = ans.sources_detail(self.s.demo)
            while len(self._sources) > 2000:
                self._sources.popitem(last=False)
            label = "⚠️ Откуда данные (есть ошибки)" if ans.data_errors() else "📊 Откуда данные"
            kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=label, callback_data=f"src:{sid}")]])
        parts = split_message(text)
        for i, part in enumerate(parts):
            await self.bot.send_message(chat_id, part, disable_web_page_preview=True,
                                        reply_markup=kb if i == len(parts) - 1 else None)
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

        @dp.message(CommandStart(deep_link=True))
        async def on_start_link(m: Message, command: CommandObject) -> None:
            arg = command.args or ""
            if arg.startswith("web_") and self.web is not None:
                if not self.allowed(m):
                    self.web.deny_login(arg[4:])
                    await m.answer(f"Нет доступа к приложению. Ваш Telegram id: {m.from_user.id} — "
                                   "передайте его администратору бота.")
                    return
                u = m.from_user
                ok = self.web.approve_login(arg[4:], u.id, u.full_name or u.username or str(u.id))
                await m.answer("✅ Вход подтверждён — вернитесь в приложение." if ok
                               else "Ссылка для входа устарела. Нажмите «Войти через Telegram» в приложении ещё раз.")
                return
            await on_help(m)

        @dp.message(Command("start", "help"))
        async def on_help(m: Message) -> None:
            if not self.allowed(m):
                await m.answer(f"Нет доступа. Ваш Telegram id: {m.from_user.id if m.from_user else '?'} — "
                               "передайте его администратору бота.")
                return
            is_admin = bool(m.from_user and m.from_user.id in self.admins())
            await m.answer(HELP + (HELP_ADMIN if is_admin else ""), reply_markup=self.help_keyboard())

        @dp.message(Command("app"))
        async def on_app(m: Message) -> None:
            if not self.allowed(m):
                return
            kb = self.app_button()
            if kb:
                await m.answer("Дашборды, отчёты и ассистент — в приложении:", reply_markup=kb)
            elif self.web is not None:
                await m.answer("Приложение запущено, но для Telegram нужен адрес https:// — задайте WEB_PUBLIC_URL "
                               f"(см. README). Локально оно открывается в браузере: http://localhost:{self.web.port}")
            else:
                await m.answer("Веб-приложение не запущено (WEB_ENABLED=false).")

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
            await self.answer(m.chat.id, QUICK[cmd], reply_to=m, report=cmd)

        @dp.message(Command("usage"))
        async def on_usage(m: Message) -> None:
            if not self.allowed(m):
                return
            if not m.from_user or m.from_user.id not in self.admins():
                await m.answer("Расходы видит только администратор (ADMIN_USERS).")
                return
            await m.answer("💸 Расходы на ИИ\n\n" + self.svc.usage.summary() + "\n\n" + self.svc.history_status())

        @dp.message(Command("misunderstood"))
        async def on_misunderstood(m: Message) -> None:
            if not self.allowed(m):
                return
            if not m.from_user or m.from_user.id not in self.admins():
                await m.answer("Журнал видит только администратор (ADMIN_USERS).")
                return
            for part in split_message(self.svc.feedback.summary()):
                await m.answer(part)
            path = self.svc.feedback.path
            if path.exists() and path.stat().st_size:
                await self.send_document(m.chat.id, path.read_bytes(), "router_feedback.jsonl",
                                         "Полный журнал — пришлите его разработчику, чтобы дописать справочник.")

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
            slot = self.inbox.reserve(m.chat.id)        # место в очереди — чтобы не перепутать порядок
            await self.bot.send_chat_action(m.chat.id, ChatAction.TYPING)
            text = None
            try:
                buf = io.BytesIO()
                await self.bot.download(media, destination=buf)
                name = getattr(media, "file_name", None) or ("video.mp4" if m.video_note else "voice.ogg")
                text = await self.stt.transcribe(buf.getvalue(), name)
            except SpeechError as e:
                await m.answer(f"Не разобрал голосовое: {e}. Попробуйте ещё раз или напишите текстом.")
            except Exception as e:
                log.exception("распознавание")
                await m.answer(f"Ошибка распознавания: {type(e).__name__}: {e}")
            finally:
                slot.set_result(f"(голосовое сообщение, расшифровка) {text}" if text else None)
            if text:
                await m.answer(f"🎤 «{text}»")

        @dp.callback_query(F.data.startswith("ask:"))
        async def on_ask(c: CallbackQuery) -> None:
            name = (c.data or "")[4:]
            if c.from_user.id not in self.s.telegram_allowed_users or not c.message or name not in self.svc.PRESETS:
                await c.answer("Нет доступа", show_alert=True)
                return
            await c.answer()
            await self.answer(c.message.chat.id, "", preset=name)

        @dp.callback_query(F.data.startswith("plan:"))
        async def on_plan(c: CallbackQuery) -> None:
            if c.from_user.id not in self.s.telegram_allowed_users or not c.message:
                await c.answer("Нет доступа", show_alert=True)
                return
            _, plan_id, choice = (c.data or "").split(":", 2)
            alert = self.plan_alert(c.message.chat.id, plan_id)
            await c.answer(alert or None, show_alert=bool(alert))
            if alert:
                try:
                    await c.message.edit_reply_markup(reply_markup=None)
                except Exception:
                    pass
                return
            await self.plan_choice(c.message.chat.id, plan_id, choice)

        @dp.callback_query(F.data.startswith("src:"))
        async def on_sources(c: CallbackQuery) -> None:
            if c.from_user.id not in self.s.telegram_allowed_users:
                await c.answer("Нет доступа", show_alert=True)
                return
            detail = self._sources.get((c.data or "")[4:])
            if detail is None:
                await c.answer("Сведения об этом ответе уже не хранятся (бот перезапускался). Задайте вопрос ещё раз.",
                               show_alert=True)
                return
            await c.answer()
            if c.message:
                for part in split_message(detail):
                    await c.message.reply(part, disable_web_page_preview=True)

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
            conv = self.svc.conversation(c.message.chat.id)
            res = await self.svc.execute_action(uid, a, choice == "yes", conv)
            icon = "❌" if choice != "yes" else ("✅" if res.ok else "⚠️")
            await self.bot.send_message(c.message.chat.id, f"{icon} {res.message}"[:4000])

        @dp.message(F.text)
        async def on_text(m: Message) -> None:
            if not self.allowed(m):
                await m.answer("Нет доступа.")
                return
            self.inbox.add(m.chat.id, m.text or "")

    # ------------------------------------------------------------ ежедневный отчёт
    async def daily_report_loop(self) -> None:
        at = os.getenv("DAILY_REPORT_TIME", "").strip()   # например 09:30
        if not at:
            return
        tz = ZoneInfo(os.getenv("REPORT_TZ", "Europe/Moscow"))
        hh, mm = map(int, at.split(":"))
        chats = [int(x) for x in os.getenv("DAILY_REPORT_CHATS", "").replace(" ", "").split(",") if x] \
            or sorted(self.s.telegram_allowed_users)
        custom = os.getenv("DAILY_REPORT_PROMPT", "").strip()   # свой текст — тогда отвечает полный ассистент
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
                    if custom:
                        await self.answer(chat, custom)
                    else:
                        await self.answer(chat, "", report="day")
                except Exception:
                    log.exception("ежедневный отчёт для %s", chat)

    async def run(self) -> None:
        me = await self.bot.get_me()
        self.username = me.username or ""
        web_runner = None
        if os.getenv("WEB_ENABLED", "true").lower() not in ("0", "false", "no"):
            from .web.server import WebApp
            self.web = WebApp(self.s, self.svc, bot=self)
            web_runner = await self.web.start()
        if self.web_url().startswith("https://"):
            try:
                await self.bot.set_chat_menu_button(menu_button=MenuButtonWebApp(
                    text="Приложение", web_app=WebAppInfo(url=self.web_url())))
            except Exception:
                log.exception("не удалось поставить кнопку меню")
        common = [
            BotCommand(command="day", description="Отчёт за вчера"),
            BotCommand(command="week", description="Отчёт за прошлую неделю"),
            BotCommand(command="month", description="Отчёт за текущий месяц"),
            BotCommand(command="app", description="Дашборды и отчёты"),
            BotCommand(command="new", description="Новый разговор"),
            BotCommand(command="help", description="Что я умею"),
        ]
        await self.bot.set_my_commands(common)
        admin_cmds = common + [
            BotCommand(command="usage", description="Расходы на ИИ"),
            BotCommand(command="misunderstood", description="Что бот понял не так"),
            BotCommand(command="departments", description="Подразделения в кассе"),
        ]
        for uid in self.admins():       # команды администратора видны только ему
            try:
                await self.bot.set_my_commands(admin_cmds, scope=BotCommandScopeChat(chat_id=uid))
            except Exception as e:      # ещё не нажал Start у этого бота
                log.info("команды администратора для %s не поставлены: %s", uid, e)
        self.svc.start_background()
        daily = asyncio.create_task(self.daily_report_loop())
        try:
            await self.dp.start_polling(self.bot)
        finally:
            daily.cancel()
            if web_runner is not None:
                await web_runner.cleanup()
            await self.svc.close()

    async def send_document(self, chat_id: int, data: bytes, filename: str, caption: str = "") -> None:
        await self.bot.send_document(chat_id, BufferedInputFile(data, filename), caption=caption[:1000] or None)


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    # httpx пишет каждый адрес запроса, а в адресе входа в iiko — хэш пароля и ключ сессии: не в лог
    logging.getLogger("httpx").setLevel(logging.WARNING)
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
