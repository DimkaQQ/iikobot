"""Telegram-бот. Запуск: python -m iikobot.telegram_bot"""
from __future__ import annotations

import asyncio
import io
import logging
import os
import secrets
from collections import OrderedDict
from datetime import datetime, timedelta  # noqa: F401
from typing import Any, Awaitable, Callable
from zoneinfo import ZoneInfo

from aiogram import Bot, Dispatcher, F
from aiogram.enums import ChatAction
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (BotCommand, BotCommandScopeChat, BufferedInputFile, CallbackQuery, InlineKeyboardButton,
                           InlineKeyboardMarkup, MenuButtonWebApp, Message, WebAppInfo)

from .access import ROLES
from .assistant import Answer, Conversation
from .config import Settings
from .inbox import Inbox
from .limits import RateLimit
from .reports import (PARTS, PERIODS, WD_SHORT, WHEN, describe_schedule, describe_spec,
                      next_run, parse_time, period_dates, when_text)
from .services import Services, friendly_error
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
    "/day /week /month — готовые отчёты · /reports — мои шаблоны · /mailing — рассылка по расписанию · "
    "/app — дашборды · /new — новый разговор"
)
TIMES = ["07:00", "08:00", "09:00", "09:30", "10:00", "11:00", "12:00", "18:00", "20:00", "22:00", "23:00", "23:30"]
HELP_ADMIN = ("\n\nДля директора: /usage — расходы на ИИ · /misunderstood — что бот понял не так · "
              "управляющие и доступ — в приложении: «Ещё» → «Доступ»")

QUICK = {
    "day": "Отчёт для руководителя сети за вчера.",
    "week": "Отчёт для руководителя сети за прошлую неделю (пн–вс) с графиком выручки по дням.",
    "month": "Отчёт для руководителя сети за текущий месяц (с 1-го числа по вчера) в сравнении с тем же "
             "периодом прошлого месяца, с графиком выручки по дням.",
}


TZ_NAMES = {"Asia/Almaty": "по Алматы", "Asia/Qostanay": "по Костанаю", "Asia/Aqtobe": "по Актобе",
            "Asia/Aqtau": "по Актау", "Asia/Oral": "по Уральску", "Asia/Qyzylorda": "по Кызылорде",
            "Europe/Moscow": "по Москве", "Asia/Tashkent": "по Ташкенту", "Asia/Bishkek": "по Бишкеку", "UTC": "по UTC"}


def tz_name(key: str) -> str:
    return TZ_NAMES.get(key, f"часовой пояс {key}")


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
    def __init__(self, s: Settings, services: Services | None = None, hub: Any = None):
        self.s = s
        self.hub = hub          # режим сервиса (SaaS): у каждого человека — своя компания
        self.svc = hub.proxy if hub is not None else (services or Services(s))
        self.bot = Bot(s.telegram_token)
        self.dp = Dispatcher()
        self.flood = RateLimit(int(os.getenv("BOT_PER_MIN", "30")))
        self.web = None          # веб-приложение (iikobot.web.server.WebApp), если запущено
        self.username = ""
        # «Откуда данные» по каждому ответу: id кнопки → текст справки (последние 2000 ответов)
        self._sources: OrderedDict[str, str] = OrderedDict()
        # сообщения и голосовые подряд склеиваются в один вопрос; пришедшие во время ответа — ждут очереди
        self.inbox = Inbox(lambda chat, text: self.propose_as(chat, text))
        # перед выполнением бот показывает, как понял вопрос, и ждёт «✅ Да» (CONFIRM_REQUESTS=false — сразу)
        self.confirm = os.getenv("CONFIRM_REQUESTS", "true").lower() not in ("0", "false", "no")
        self._pending: dict[int, str] = {}   # чат → план, который ждёт кнопку
        self._adding: dict[int, str] = {}    # чат → план, к которому дописывают («➕ Добавить»)
        self._await_time: dict[int, str] = {}   # чат → рассылка, для которой ждём время текстом
        self.svc.sender = self.deliver
        self._register()

    # то, что принадлежит компании: в режиме сервиса — компании того, кто сейчас пишет
    iiko = property(lambda self: self.svc.iiko)
    sheets = property(lambda self: self.svc.sheets)
    writes = property(lambda self: self.svc.writes)
    assistant = property(lambda self: self.svc.assistant)
    stt = property(lambda self: self.svc.stt)
    conversations = property(lambda self: self.svc.conversations)

    @property
    def demo(self) -> bool:
        return bool(self.svc.s.demo)

    def user_allowed(self, uid: int | None) -> bool:
        """Есть ли доступ: в режиме сервиса — человек в списке компании и подписка действует."""
        if uid is None:
            return False
        if self.hub is not None:
            t = self.hub.tenant(self.hub.current_id())
            return t is not None and t.active() and self.svc.allowed(uid)
        return self.svc.allowed(uid)

    def saas_hint(self, uid: int) -> str:
        """Что сказать человеку без доступа в режиме сервиса."""
        t = self.hub.tenant(self.hub.current_id()) if self.hub is not None else None
        if t is not None and not t.active():
            contact = os.getenv("SAAS_SUPPORT", "").strip()
            what = "Пробный период закончился" if t.status == "trial" else "Подписка не активна"
            return f"⏳ {what} у «{t.name}». Чтобы продлить" + (f", напишите: {contact}" if contact else ", свяжитесь с нами") + "."
        return ("👋 Это бот отчётов из iiko: выручка, продажи, официанты, касса, склад, ежедневный отчёт и прогноз "
                "плана — в Telegram и в приложении.\n\nЧтобы подключить свой ресторан, откройте приложение и "
                f"пройдите регистрацию — это 2 минуты, {self._trial_days()} дней бесплатно.\n\nЕсли вас пригласил "
                f"директор — откройте его ссылку-приглашение. Ваш Telegram id: {uid}.")

    @staticmethod
    def _trial_days() -> int:
        from .saas import trial_days
        return trial_days()

    def web_url(self) -> str:
        """Адрес приложения (на «/» — сайт для клиентов, приложение — на /app)."""
        base = os.getenv("WEB_PUBLIC_URL", "").rstrip("/")
        return base + "/app" if base else ""

    def app_button(self) -> InlineKeyboardMarkup | None:
        url = self.web_url()
        if not url.startswith("https://"):
            return None
        return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="📊 Открыть приложение",
                                                                           web_app=WebAppInfo(url=url))]])

    def admins(self) -> set[int]:
        """ADMIN_USERS; пусто — все разрешённые пользователи."""
        return self.svc.admins()

    def help_keyboard(self) -> InlineKeyboardMarkup:
        b = [InlineKeyboardButton(text=t, callback_data=f"ask:{k}") for k, t in self.svc.PRESETS.items()]
        rows = [b[i:i + 2] for i in range(0, len(b), 2)]
        url = self.web_url()
        if url.startswith("https://"):
            rows.append([InlineKeyboardButton(text="📱 Открыть приложение", web_app=WebAppInfo(url=url))])
        return InlineKeyboardMarkup(inline_keyboard=rows)

    def allowed(self, m: Message) -> bool:
        return bool(m.from_user and self.user_allowed(m.from_user.id))

    # ------------------------------------------------------------ ответ
    async def answer(self, chat_id: int, question: str, reply_to: Message | None = None,
                     report: str | None = None, preset: str | None = None,
                     job: Callable[[], Awaitable[Answer | list[Answer]]] | None = None) -> None:
        """Вопрос → ответ. report=day/week/month — готовый отчёт руководителю без вопроса ИИ;
        job — любой готовый отчёт (шаблон, рассылка «прислать сейчас»)."""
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
                if job:
                    try:
                        ans = await job()
                    except (ValueError, PermissionError) as e:     # нет доступа, неверный период
                        ans = Answer(f"Не получилось собрать отчёт: {e}", [])
                    except Exception as e:                         # iiko недоступен и т. п.
                        log.exception("готовый отчёт не собран")
                        ans = Answer(f"Не получилось собрать отчёт. {friendly_error(e)}", [])
                elif preset:
                    ans = await self.svc.preset(chat_id, preset)
                elif report:
                    ans = await self.svc.report(chat_id, report)
                else:
                    ans = await self.svc.ask(chat_id, question)
            finally:
                t.cancel()
            for a in (ans if isinstance(ans, list) else [ans]):
                await self.send(chat_id, a)

    async def deliver(self, chat_id: int, answers: list[Answer], title: str = "") -> None:
        """Рассылка: заголовок и ответы."""
        if title:
            await self.bot.send_message(chat_id, title)
        for a in answers:
            await self.send(chat_id, a)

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
            if a.kind == "photo":
                await self.bot.send_photo(chat_id, BufferedInputFile(a.data, "chart.png"), caption=a.caption or None)
        extra = list(ans.links)
        if self.demo and ans.kind != "chat":
            extra.append("🧪 демо-данные")
        text = ans.text + ("\n\n" + "\n".join(extra) if extra else "")
        kb = None
        if ans.has_sources():
            sid = secrets.token_hex(6)
            self._sources[sid] = ans.sources_detail(self.demo)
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
        for a in ans.attachments:
            if a.kind == "document":
                await self.send_document(chat_id, a.data, a.filename or "report.xlsx",
                                         "📎 " + a.caption + (" · ДЕМО-ДАННЫЕ" if self.demo else ""))

    # ------------------------------------------------------------ шаблоны конструктора
    def _builder_button(self) -> list[InlineKeyboardButton]:
        url = self.web_url()
        if not url.startswith("https://"):
            return []
        return [InlineKeyboardButton(text="🛠 Конструктор отчётов", web_app=WebAppInfo(url=url + "#/reports?tab=builder"))]

    def templates_menu(self, uid: int) -> tuple[str, InlineKeyboardMarkup]:
        ts = self.svc.book.templates(uid)
        ts.sort(key=lambda t: (t.get("owner") != uid, bool(t.get("builtin")), t["name"]))
        b = [InlineKeyboardButton(text=("👤 " if t.get("owner") == uid else "") + t["name"][:40], callback_data=f"rt:{t['id']}")
             for t in ts]
        rows = [b[i:i + 2] for i in range(0, len(b), 2)]
        if self._builder_button():
            rows.append(self._builder_button())
        text = ("📋 Шаблоны отчётов\n\nВыберите шаблон — пришлю таблицу и Excel. 👤 — ваши, остальные общие.\n"
                "Собрать свой (строки, показатели, фильтры) — в приложении: «Отчёты» → «Конструктор».\n"
                "Можно и словами: «пришли отчёт Официанты за прошлую неделю».")
        return text, InlineKeyboardMarkup(inline_keyboard=rows)

    def template_periods(self, tpl: dict) -> tuple[str, InlineKeyboardMarkup]:
        own = PERIODS[tpl.get("period", "yesterday")].lower()
        rows = [[InlineKeyboardButton(text=f"▶️ Как в шаблоне: {own}", callback_data=f"rp:{tpl['id']}:-")]]
        b = [InlineKeyboardButton(text=t, callback_data=f"rp:{tpl['id']}:{k}") for k, t in PERIODS.items()]
        rows += [b[i:i + 2] for i in range(0, len(b), 2)]
        rows.append([InlineKeyboardButton(text="« Все шаблоны", callback_data="rb")])
        return f"📋 {tpl['name']}\n{describe_spec(tpl)}\n\nЗа какой период?", InlineKeyboardMarkup(inline_keyboard=rows)

    # ------------------------------------------------------------ рассылка
    def _now(self) -> datetime:
        return datetime.now(self.svc.tz)

    def _parts_text(self, sub: dict) -> list[str]:
        ts = self.svc.book.all_templates()
        out = []
        for p in sub.get("parts", []):
            if p in PARTS:
                out.append(PARTS[p])
            elif p.startswith("tpl:") and p[4:] in ts:
                out.append("📋 " + ts[p[4:]]["name"])
        return out

    def mailing_menu(self, uid: int) -> tuple[str, InlineKeyboardMarkup]:
        subs = self.svc.book.subscriptions(uid)
        now = self._now()
        if not subs:
            text = ("📬 Рассылка отчётов\n\nПока рассылок нет. Нажмите «➕ Новая рассылка» — и выберите, что присылать "
                    "(выручку, кассовые смены, кто на смене, полный отчёт, свои шаблоны), в какие дни и во сколько.")
        else:
            lines = ["📬 Ваши рассылки\n"]
            for s in subs:
                lines.append(f"{'🟢' if s['enabled'] else '⏸'} {s['name']} — {describe_schedule(s)}")
                lines.append("   " + (", ".join(self._parts_text(s)) or "ничего не выбрано"))
                lines.append(f"   следующая: {when_text(next_run(s, now), now)}\n")
            lines.append(f"Время — {tz_name(self.svc.tz.key)}. Нажмите на рассылку, чтобы изменить.")
            text = "\n".join(lines)
        rows = [[InlineKeyboardButton(text=f"{'🟢' if s['enabled'] else '⏸'} {s['name']} · {s['time']}",
                                      callback_data=f"ms:{s['id']}")] for s in subs]
        rows.append([InlineKeyboardButton(text="➕ Новая рассылка", callback_data="mn")])
        return text, InlineKeyboardMarkup(inline_keyboard=rows)

    def mailing_card(self, sub: dict) -> tuple[str, InlineKeyboardMarkup]:
        now = self._now()
        parts = self._parts_text(sub)
        deps = ", ".join(sub.get("departments") or []) or self.svc.quick._scope(self.svc.default_deps())
        text = (f"📬 {sub['name']}\n\n"
                f"Статус: {'🟢 включена' if sub['enabled'] else '⏸ выключена'}\n"
                f"Когда: {describe_schedule(sub)}\n"
                f"Рестораны: {deps}\n"
                f"Что присылать:\n" + ("\n".join(f"• {p}" for p in parts) or "• ничего — выберите в «🧩 Что присылать»")
                + f"\nExcel к шаблонам: {'да' if sub.get('excel') else 'нет'}\n\n"
                f"Следующая: {when_text(next_run(sub, now), now)}")
        sid = sub["id"]
        kb = [
            [InlineKeyboardButton(text="⏸ Выключить" if sub["enabled"] else "▶️ Включить", callback_data=f"mt:{sid}")],
            [InlineKeyboardButton(text="🧩 Что присылать", callback_data=f"mc:{sid}"),
             InlineKeyboardButton(text="⏰ Когда", callback_data=f"mw:{sid}")],
            [InlineKeyboardButton(text="📅 За какой период", callback_data=f"mp:{sid}"),
             InlineKeyboardButton(text=f"📎 Excel: {'да' if sub.get('excel') else 'нет'}", callback_data=f"mx:{sid}")],
            [InlineKeyboardButton(text="📨 Прислать сейчас", callback_data=f"mr:{sid}"),
             InlineKeyboardButton(text="🗑 Удалить", callback_data=f"md:{sid}")],
            [InlineKeyboardButton(text="« Все рассылки", callback_data="ml")],
        ]
        return text, InlineKeyboardMarkup(inline_keyboard=kb)

    def mailing_parts(self, sub: dict, uid: int) -> tuple[str, InlineKeyboardMarkup]:
        sid, on = sub["id"], set(sub.get("parts", []))
        mark = lambda k: "✅ " if k in on else "▫️ "   # noqa: E731
        b = [InlineKeyboardButton(text=mark(k) + t, callback_data=f"mC:{sid}:{k}") for k, t in PARTS.items()]
        rows = [b[i:i + 2] for i in range(0, len(b), 2)]
        for t in self.svc.book.templates(uid):
            k = f"tpl:{t['id']}"
            rows.append([InlineKeyboardButton(text=mark(k) + "📋 " + t["name"][:40], callback_data=f"mC:{sid}:{k}")])
        rows.append([InlineKeyboardButton(text="✔️ Готово", callback_data=f"ms:{sid}")])
        return (f"🧩 Что присылать в «{sub['name']}»\n\nОтметьте нужное. Части отчёта придут одним сообщением, "
                "шаблоны (📋) — отдельными таблицами. «Полный отчёт» уже включает выручку, топ блюд, официантов, "
                "кассу, удаления и склад."), InlineKeyboardMarkup(inline_keyboard=rows)

    def mailing_when(self, sub: dict) -> tuple[str, InlineKeyboardMarkup]:
        sid = sub["id"]
        dot = lambda ok: "● " if ok else ""   # noqa: E731
        rows = [[InlineKeyboardButton(text=dot(sub["when"] == k) + WHEN[k], callback_data=f"mW:{sid}:{k}")
                 for k in ("daily", "weekdays", "monthly")]]
        rows.append([InlineKeyboardButton(text=dot(sub["when"] == "weekly" and sub.get("weekday") == i) + WD_SHORT[i],
                                          callback_data=f"mW:{sid}:w{i}") for i in range(7)])
        tb = [InlineKeyboardButton(text=dot(sub["time"] == t) + t, callback_data=f"mT:{sid}:{t.replace(':', '')}")
              for t in TIMES]
        rows += [tb[i:i + 4] for i in range(0, len(tb), 4)]
        rows.append([InlineKeyboardButton(text="✔️ Готово", callback_data=f"ms:{sid}")])
        return (f"⏰ Когда присылать «{sub['name']}»\n\nСейчас: {describe_schedule(sub)}.\n"
                "Дни: каждый день, по будням, 1-го числа или раз в неделю (пн…вс).\n"
                "Время: кнопкой или напишите своё в чат, например 8:45."), InlineKeyboardMarkup(inline_keyboard=rows)

    def mailing_period(self, sub: dict) -> tuple[str, InlineKeyboardMarkup]:
        sid = sub["id"]
        b = [InlineKeyboardButton(text=("● " if sub["period"] == k else "") + t, callback_data=f"mP:{sid}:{k}")
             for k, t in PERIODS.items()]
        rows = [b[i:i + 2] for i in range(0, len(b), 2)]
        rows.append([InlineKeyboardButton(text="✔️ Готово", callback_data=f"ms:{sid}")])
        return ("📅 За какой период считать\n\nОбычно: ежедневная рассылка — «вчера», еженедельная — «прошлая неделя», "
                "ежемесячная — «прошлый месяц». «Кто на смене» и «склад» всегда на момент отправки."), \
            InlineKeyboardMarkup(inline_keyboard=rows)

    async def _show(self, c: CallbackQuery, view: tuple[str, InlineKeyboardMarkup]) -> None:
        try:
            await c.message.edit_text(view[0], reply_markup=view[1], disable_web_page_preview=True)
        except Exception as e:          # «message is not modified» и т.п.
            if "not modified" not in str(e):
                await self.bot.send_message(c.message.chat.id, view[0], reply_markup=view[1])

    async def on_report_button(self, c: CallbackQuery) -> None:
        """Кнопки шаблонов (rt/rp/rb) и рассылки (m…)."""
        uid, chat = c.from_user.id, c.message.chat.id
        data = c.data or ""
        cmd, _, rest = data.partition(":")
        book = self.svc.book
        try:
            if cmd == "rb":
                await c.answer()
                await self._show(c, self.templates_menu(uid))
            elif cmd == "rt":
                await c.answer()
                await self._show(c, self.template_periods(book.template(rest, uid)))
            elif cmd == "rp":
                tid, _, per = rest.partition(":")
                tpl = book.template(tid, uid)
                await c.answer("Собираю…")
                d1 = d2 = None
                if per in PERIODS:
                    d1, d2 = period_dates(per, datetime.now(self.svc.tz).date())
                await self.answer(chat, "", job=lambda: self._template_job(tpl, d1, d2))
            elif cmd == "ml":
                await c.answer()
                await self._show(c, self.mailing_menu(uid))
            elif cmd == "mn":
                n = len(book.subscriptions(uid))
                sub = book.save_subscription(uid, {"name": "Утренний отчёт" if not n else f"Рассылка {n + 1}",
                                                   "when": "daily", "time": "09:30", "period": "yesterday",
                                                   "parts": ["report"]}, chat=chat)
                await c.answer("Создал: каждый день в 09:30 — полный отчёт за вчера. Измените, что нужно.",
                               show_alert=True)
                await self._show(c, self.mailing_card(sub))
            else:
                sid, _, arg = rest.partition(":")
                sub = book.subscription(sid, uid)
                save = lambda **kw: book.save_subscription(uid, kw, sid)   # noqa: E731
                if cmd == "ms":
                    self._await_time.pop(chat, None)
                    await c.answer()
                    await self._show(c, self.mailing_card(sub))
                elif cmd == "mt":
                    sub = save(enabled=not sub["enabled"])
                    await c.answer("Включена" if sub["enabled"] else "Выключена")
                    await self._show(c, self.mailing_card(sub))
                elif cmd == "mx":
                    sub = save(excel=not sub.get("excel"))
                    await c.answer()
                    await self._show(c, self.mailing_card(sub))
                elif cmd == "mc":
                    await c.answer()
                    await self._show(c, self.mailing_parts(sub, uid))
                elif cmd == "mC":
                    parts = list(sub.get("parts", []))
                    parts = [p for p in parts if p != arg] if arg in parts else parts + [arg]
                    if arg == "report":            # полный отчёт уже содержит итоги, блюда, официантов, кассу…
                        parts = [p for p in parts if p not in ("summary", "dishes", "waiters", "cash", "deleted", "stock")
                                 ] if "report" in parts else parts
                    sub = save(parts=parts)
                    await c.answer()
                    await self._show(c, self.mailing_parts(sub, uid))
                elif cmd == "mw":
                    self._await_time[chat] = sid
                    await c.answer()
                    await self._show(c, self.mailing_when(sub))
                elif cmd == "mW":
                    if arg.startswith("w"):
                        sub = save(when="weekly", weekday=int(arg[1:]),
                                   period="prev_week" if sub["period"] == "yesterday" else sub["period"])
                    else:
                        per = sub["period"]
                        if arg == "monthly" and per in ("yesterday", "prev_week"):
                            per = "prev_month"
                        elif arg in ("daily", "weekdays") and per in ("prev_week", "prev_month"):
                            per = "yesterday"
                        sub = save(when=arg, period=per)
                    await c.answer()
                    await self._show(c, self.mailing_when(sub))
                elif cmd == "mT":
                    sub = save(time=f"{arg[:2]}:{arg[2:]}")
                    await c.answer(f"Время: {sub['time']}")
                    await self._show(c, self.mailing_when(sub))
                elif cmd == "mp":
                    await c.answer()
                    await self._show(c, self.mailing_period(sub))
                elif cmd == "mP":
                    sub = save(period=arg)
                    await c.answer()
                    await self._show(c, self.mailing_period(sub))
                elif cmd == "mr":
                    if not sub.get("parts"):
                        await c.answer("Сначала выберите, что присылать", show_alert=True)
                        return
                    await c.answer("Собираю…")
                    await self.answer(chat, "", job=lambda: self._mailing_job(sub))
                elif cmd == "md":
                    await c.answer()
                    await self._show(c, (f"Удалить рассылку «{sub['name']}»?", InlineKeyboardMarkup(inline_keyboard=[[
                        InlineKeyboardButton(text="🗑 Да, удалить", callback_data=f"mD:{sid}"),
                        InlineKeyboardButton(text="Отмена", callback_data=f"ms:{sid}")]])))
                elif cmd == "mD":
                    book.delete_subscription(uid, sid)
                    await c.answer("Удалена")
                    await self._show(c, self.mailing_menu(uid))
                else:
                    await c.answer()
        except (ValueError, PermissionError) as e:     # ToolInputError — тоже ValueError
            await c.answer(str(e)[:190], show_alert=True)

    async def _template_job(self, tpl: dict, d1: Any, d2: Any) -> Answer:
        _, ans = await self.svc.template_answer(tpl, d1, d2, today=datetime.now(self.svc.tz).date())
        return ans

    async def _mailing_job(self, sub: dict) -> list[Answer]:
        return await self.svc.mailing_answers(sub, datetime.now(self.svc.tz).date())

    # ------------------------------------------------------------ обработчики
    def _register(self) -> None:
        dp = self.dp

        @dp.update.outer_middleware()
        async def as_user(handler, event, data):
            """Всё в этом сообщении/нажатии — с правами того, кто пишет: управляющему — его рестораны."""
            chat = data.get("event_chat")
            if chat is not None and chat.type != "private":
                return None     # в группах бот молчит: цифры ресторана видели бы все участники чата
            u = data.get("event_from_user")
            if u is not None and not self.flood.hit(str(u.id)):
                return None     # больше BOT_PER_MIN сообщений/нажатий в минуту — молча пропускаем
            if self.hub is not None:
                self.hub.enter(u.id if u is not None else None)
                if self.hub.current_id() is None:
                    from .access import use_org
                    use_org(None)
                    return await handler(event, data)
            self.svc.act_as(u.id if u is not None and self.user_allowed(u.id) else None)
            return await handler(event, data)

        @dp.message(CommandStart(deep_link=True))
        async def on_start_link(m: Message, command: CommandObject) -> None:
            arg = command.args or ""
            if arg.startswith("inv_"):                  # приглашение от директора
                u = m.from_user
                name = u.full_name or u.username or str(u.id)
                if self.hub is not None:      # приглашение — в какую-то из компаний сервиса
                    _, mem = self.hub.accept_invite(arg[4:], u.id, name)
                    self.hub.enter(u.id)
                else:
                    mem = self.svc.access.accept(arg[4:], u.id, name)
                if mem is None:
                    await m.answer("Приглашение устарело или уже использовано. Попросите директора прислать новое.")
                    return
                self.svc.act_as(u.id)
                self.svc.security(f"доступ: {u.id} принял приглашение, роль {mem.role} {mem.restaurants}")
                where = ", ".join(mem.restaurants) if mem.restaurants else "все рестораны"
                await m.answer(f"✅ Готово: вы — {ROLES.get(mem.role, mem.role).lower()} ({where}).")
                await on_help(m)
                return
            if arg.startswith("web_") and self.web is not None:
                if self.hub is None and not self.allowed(m):
                    self.web.deny_login(arg[4:])
                    await m.answer(f"Нет доступа к приложению. Ваш Telegram id: {m.from_user.id} — "
                                   "передайте его администратору бота.")
                    return
                info = self.web.login_info(arg[4:])
                if info is None:
                    await m.answer("Ссылка для входа устарела. Нажмите «Войти через Telegram» в приложении ещё раз.")
                    return
                # не подтверждаем молча: такую ссылку мог прислать злоумышленник, чтобы войти под вами
                kb = InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(text="✅ Да, это я", callback_data=f"wl:ok:{arg[4:]}"),
                    InlineKeyboardButton(text="✕ Нет", callback_data=f"wl:no:{arg[4:]}")]])
                await m.answer(f"Вход в приложение iikobot\n{info}\n\nЭто вы сейчас входите на своём устройстве? "
                               "Если ссылку вам прислали или вы ничего не открывали — нажмите «Нет».", reply_markup=kb)
                return
            await on_help(m)

        @dp.callback_query(F.data.startswith("wl:"))
        async def on_web_login(c: CallbackQuery) -> None:
            _, choice, code = (c.data or "").split(":", 2)
            u = c.from_user
            if self.web is None or (self.hub is None and not self.user_allowed(u.id)):
                await c.answer("Нет доступа", show_alert=True)
                return
            if choice == "ok":
                ok = self.web.approve_login(code, u.id, u.full_name or u.username or str(u.id))
                text = ("✅ Вход подтверждён — вернитесь в приложение." if ok
                        else "Ссылка для входа устарела. Нажмите «Войти через Telegram» в приложении ещё раз.")
            else:
                self.web.deny_login(code)
                self.svc.security(f"вход отклонён пользователем {u.id}")
                text = "Вход отменён. Если вы ничего не открывали — кто-то пытался войти под вами; ссылка больше не работает."
            await c.answer()
            if c.message:
                await c.message.edit_text(text)

        @dp.message(Command("start", "help"))
        async def on_help(m: Message) -> None:
            if self.hub is not None and not self.allowed(m):
                await m.answer(self.saas_hint(m.from_user.id if m.from_user else 0), reply_markup=self.app_button())
                return
            if not self.allowed(m):
                await m.answer(f"Нет доступа. Ваш Telegram id: {m.from_user.id if m.from_user else '?'} — "
                               "передайте его администратору бота.")
                return
            is_admin = bool(m.from_user and m.from_user.id in self.admins())
            org = self.svc.org
            who = (f"\n\n👤 {ROLES.get(self.svc.role(m.from_user.id), 'Сотрудник')}: "
                   + (", ".join(org.allowed_departments) if org.allowed_departments and org.restaurant
                      else "все рестораны")) if m.from_user else ""
            await m.answer(HELP + (HELP_ADMIN if is_admin else "") + who, reply_markup=self.help_keyboard())

        @dp.message(Command("app"))
        async def on_app(m: Message) -> None:
            if not self.allowed(m) and self.hub is None:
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

        @dp.message(Command("reports"))
        async def on_reports(m: Message) -> None:
            if not self.allowed(m):
                return
            text, kb = self.templates_menu(m.from_user.id)
            await m.answer(text, reply_markup=kb)

        @dp.message(Command("mailing"))
        async def on_mailing(m: Message) -> None:
            if not self.allowed(m):
                return
            text, kb = self.mailing_menu(m.from_user.id)
            await m.answer(text, reply_markup=kb)

        @dp.callback_query(F.data.regexp(r"^(r[tpb]|m[a-zA-Z])(:|$)"))
        async def on_report_cb(c: CallbackQuery) -> None:
            if not self.user_allowed(c.from_user.id) or not c.message:
                await c.answer("Нет доступа", show_alert=True)
                return
            await self.on_report_button(c)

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
            if not self.allowed(m) or self.svc.role(m.from_user.id) == "manager":
                return          # список всех подразделений сети — не для управляющего одного ресторана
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
                await m.answer(self.saas_hint(m.from_user.id) if self.hub is not None and m.from_user else "Нет доступа.",
                               reply_markup=self.app_button() if self.hub is not None else None)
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
                await m.answer("Не получилось распознать голосовое. Попробуйте ещё раз или напишите текстом.")
            finally:
                slot.set_result(f"(голосовое сообщение, расшифровка) {text}" if text else None)
            if text:
                await m.answer(f"🎤 «{text}»")

        @dp.callback_query(F.data.startswith("ask:"))
        async def on_ask(c: CallbackQuery) -> None:
            name = (c.data or "")[4:]
            if not self.user_allowed(c.from_user.id) or not c.message or name not in self.svc.PRESETS:
                await c.answer("Нет доступа", show_alert=True)
                return
            await c.answer()
            await self.answer(c.message.chat.id, "", preset=name)

        @dp.callback_query(F.data.startswith("plan:"))
        async def on_plan(c: CallbackQuery) -> None:
            if not self.user_allowed(c.from_user.id) or not c.message:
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
            if not self.user_allowed(c.from_user.id):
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
            if not self.svc.can_write(uid):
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
                await m.answer(self.saas_hint(m.from_user.id) if self.hub is not None and m.from_user else "Нет доступа.",
                               reply_markup=self.app_button() if self.hub is not None else None)
                return
            sid = self._await_time.get(m.chat.id)
            if sid and len(m.text or "") <= 12:            # своё время для рассылки: «8:45»
                t = parse_time(m.text)
                if t:
                    self._await_time.pop(m.chat.id, None)
                    try:
                        sub = self.svc.book.save_subscription(m.from_user.id, {"time": t}, sid)
                    except (ValueError, PermissionError) as e:
                        await m.answer(str(e))
                        return
                    text, kb = self.mailing_card(sub)
                    await m.answer(f"⏰ Время: {t}\n\n" + text, reply_markup=kb)
                    return
            self._await_time.pop(m.chat.id, None)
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
        if not custom:
            # обычный утренний отчёт теперь — рассылка, которую каждый меняет кнопками (/mailing)
            if self.svc.book.migrate_daily(at, chats, datetime.now(self.svc.tz)):
                log.info("DAILY_REPORT_TIME перенесён в рассылки (/mailing) для %s", chats)
            return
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

    async def propose_as(self, chat_id: int, question: str) -> None:
        """Склеенные сообщения: заново выбрать компанию и права (обработка идёт в отдельной задаче)."""
        if self.hub is not None:
            self.hub.enter(chat_id)
            if not self.user_allowed(chat_id):
                return
        if self.user_allowed(chat_id):
            self.svc.act_as(chat_id)
        await self.propose(chat_id, question)

    async def run(self) -> None:
        me = await self.bot.get_me()
        self.username = me.username or ""
        web_runner = None
        if os.getenv("WEB_ENABLED", "true").lower() not in ("0", "false", "no"):
            from .web.server import WebApp
            self.web = WebApp(self.s, self.svc, bot=self, hub=self.hub)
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
            BotCommand(command="reports", description="Шаблоны отчётов"),
            BotCommand(command="mailing", description="Рассылка по расписанию"),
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
        admins = self.hub.all_directors() if self.hub is not None else self.admins()
        for uid in admins:       # команды администратора видны только ему
            try:
                await self.bot.set_my_commands(admin_cmds, scope=BotCommandScopeChat(chat_id=uid))
            except Exception as e:      # ещё не нажал Start у этого бота
                log.info("команды администратора для %s не поставлены: %s", uid, e)
        if self.hub is not None:
            self.hub.start_background()
            daily = asyncio.create_task(asyncio.sleep(0))
        else:
            self.svc.start_background()
            daily = asyncio.create_task(self.daily_report_loop())
        try:
            await self.dp.start_polling(self.bot)
        finally:
            daily.cancel()
            if web_runner is not None:
                await web_runner.cleanup()
            await (self.hub.close() if self.hub is not None else self.svc.close())

    async def send_text(self, chat_id: int, text: str) -> None:
        """Простое сообщение без разметки (заявки с сайта: текст пишут посетители)."""
        await self.bot.send_message(chat_id, text[:4000], parse_mode=None, disable_web_page_preview=True)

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
    from .saas import Hub, saas_enabled
    if saas_enabled():
        hub = Hub(s)
        admins = {int(x) for x in os.getenv("ADMIN_USERS", "").replace(" ", "").split(",") if x.strip()}
        hub.import_legacy(admins or hub.admins)
        log.info("Режим сервиса: компаний %d, владельцы сервиса: %s", len(hub.registry.all()), sorted(hub.admins))
        if not hub.admins:
            log.warning("SAAS_ADMINS пуст — панель владельца сервиса никому не доступна")
        await IikoBot(s, hub=hub).run()
        return
    if not s.telegram_allowed_users:
        log.warning("TELEGRAM_ALLOWED_USERS пуст — бот ответит только тем, кого добавили в «Доступ»")
    await IikoBot(s).run()


if __name__ == "__main__":
    asyncio.run(main())
