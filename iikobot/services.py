"""Общие для Telegram-бота и веб-приложения части: один клиент iiko, ассистент, распознавание речи,
разговоры и подтверждение изменений в iiko. Бот и веб работают на одних и тех же данных и правилах."""
from __future__ import annotations

import asyncio
import io
import json
import re
import logging
import os
import secrets
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Awaitable, Callable
from zoneinfo import ZoneInfo

from .access import AccessBook, active_org, org_for, use_org
from .assistant import Answer, Assistant, Conversation
from .config import OrgConfig, Settings, make_iiko_client
from .iiko_api import PendingAction, WriteGuard, audit
from .outputs import SheetsExporter, find_table, human_header, human_value, result_tables
from .quick import Chat, Clarify, QuickAnswers, Route, _facts_numbers, _numbers_written, fix_currency
from .reports import PARTS, ReportBook, due, period_dates, pivot_text, run_pivot
from .tools import FULL_KEY, Attachment, ResultStore, ToolContext, call_tool
from .speech import Transcriber
from .feedback import FeedbackLog
from .usage import UsageLog, cost_usd

log = logging.getLogger("iikobot")

REPORT_TEXT_SYSTEM = """Ты — аналитик сети ресторанов. По данным уже собранного отчёта из iiko напиши текст для руководителя сети — его перешлют в мессенджер.
Формат (обычный текст, без markdown, без *, #, таблиц):
1) Одна строка-итог: главное за период.
2) «Главное:» — 3–5 пунктов «• »: что выросло или упало и насколько, за счёт чего (чеки, средний чек, группы, блюда, официанты, часы) — если это видно в данных.
3) «Требует внимания:» — 1–3 пункта «• » (касса, удаления, склад, фудкост, слабые позиции), только если есть в данных.
Правила: только цифры, которые есть в данных, — переписывай их, а не считай новые; округляй как в данных («9,98 млн ₸» можно); деньги — в валюте из строки «Валюта»; имена и названия — как в данных; не выдумывай причин, которых не видно в цифрах; по-русски, деловым языком, коротко (до 1200 знаков)."""


def _compact(v: Any, rows: int = 12, depth: int = 0) -> Any:
    """Результат отчёта — коротко для модели: без служебных ключей, длинные таблицы — первые строки."""
    if isinstance(v, dict):
        return {k: _compact(x, rows, depth + 1) for k, x in v.items()
                if k not in (FULL_KEY, "source", "result_id", "параметры", "id", "примечание") and not k.endswith("Codes")}
    if isinstance(v, list):
        return [_compact(x, rows, depth + 1) for x in v[:rows]] + ([f"… ещё {len(v) - rows}"] if len(v) > rows else [])
    return v


def unknown_numbers(text: str, data: Any) -> list[str]:
    """Числа из текста, которых нет в данных (с учётом округления) — признак, что модель посчитала или выдумала."""
    known, out = _facts_numbers(data), []
    for n, tol in _numbers_written(text):
        if n < 10 and float(n).is_integer():
            continue
        if not any(abs(n - k) <= max(0.051, tol, abs(k) * 0.005) for k in known):
            out.append(f"{n:g}")
    return out


def friendly_error(e: BaseException) -> str:
    """Ошибку — человеческими словами; подробности остаются в логе сервера."""
    name, text = type(e).__name__, str(e)
    if name == "AuthenticationError" or "invalid x-api-key" in text:
        return "Ассистент сейчас не подключён (ключ Claude не принят). Сообщите администратору — подробности в журнале сервера."
    if name == "PermissionDeniedError":
        return "Ассистент сейчас не подключён (нет доступа к модели). Сообщите администратору — подробности в журнале сервера."
    if name == "RateLimitError":
        return "Claude сейчас ограничил число запросов. Попробуйте через минуту."
    if name in ("OverloadedError", "InternalServerError") or "overloaded" in text.lower():
        return "Claude сейчас перегружен. Попробуйте через минуту — готовые отчёты работают и без него."
    if name in ("APIConnectionError", "APITimeoutError") or "timeout" in name.lower():
        return "Нет связи с Claude. Попробуйте ещё раз чуть позже."
    if name == "BadRequestError" and "credit" in text.lower():
        return "Ассистент временно недоступен: закончился баланс Claude. Сообщите администратору."
    return "Ассистент временно недоступен. Попробуйте позже; если повторится — сообщите директору (ошибка записана в лог)."


LIMIT_TEXT = ("На сегодня лимит сложных вопросов исчерпан. Готовые отчёты работают без ограничений: "
              "выручка, блюда, официанты, оплаты, скидки, касса, склад, удаления, «почему упала выручка» — "
              "спросите, например, «выручка за вчера» или «кто на смене».")


@dataclass
class Plan:
    """Как бот понял вопрос — показывается пользователю до выполнения («Сделать?» Да / Добавить / Отмена)."""
    id: str
    key: Any
    user: str
    question: str
    routes: list[Route] = field(default_factory=list)   # готовые отчёты (дёшево)
    smart_q: str = ""                                     # что уйдёт полному ИИ-ассистенту (дороже)
    cost: float = 0.0                                     # уже потрачено на понимание вопроса
    notice: str = ""                                      # вместо выполнения — сообщение (например, лимит)
    created: float = field(default_factory=time.monotonic)
    message_id: int | None = None                         # сообщение с кнопками (Telegram)
    clarify: bool = False                                 # бот задал уточняющий вопрос (notice), ждёт ответа
    chat: bool = False                                    # просто разговор: notice — готовый ответ


@dataclass
class ActionResult:
    ok: bool
    message: str


class Services:
    def __init__(self, s: Settings, data_dir: Path | None = None, tenant: Any = None, hub: Any = None):
        """data_dir/tenant/hub — режим сервиса (SaaS): у компании своя папка с данными, люди только из её
        списка доступа, лимиты ИИ — по тарифу. Без них — обычный режим (.env + org.toml)."""
        self.s = s
        self.tenant_id = getattr(tenant, "id", None)
        self.hub = hub
        self.saas = tenant is not None
        base = Path(data_dir) if data_dir is not None else Path(os.getenv("DB_PATH", "data/iikobot.db")).parent
        self.data_dir = base
        self.iiko = make_iiko_client(s)
        self.sheets = SheetsExporter()
        self.writes = WriteGuard()
        self.assistant = Assistant(self.iiko, s.org, model=s.claude_model, sheets=self.sheets,
                                   write_guard=self.writes)
        if hub is not None:
            from .speech import TenantSpeech
            self.stt = TenantSpeech(hub.stt)
        else:
            self.stt = Transcriber()
        self.quick = QuickAnswers(self.assistant.client, self.iiko, s.org)
        if self.saas:
            from .saas import plans
            p = plans().get(getattr(tenant, "plan", ""), {})
            limit = int(p.get("ai_per_day", 0)) if p.get("assistant", True) else 0
            self.usage = UsageLog(base / "usage.jsonl", daily_limit=limit if limit > 0 else -1)
            self.feedback = FeedbackLog(base / "router_feedback.jsonl")
        else:
            self.usage = UsageLog()
            self.feedback = FeedbackLog()
        self.quick.over_budget = self.usage.over_budget
        # одинаковые запросы к iiko в течение минуты берутся из памяти (0 — выключить)
        self.iiko.cache_live_seconds = int(os.getenv("IIKO_CACHE_SECONDS", "60") or 0)
        self.history, self.history_sync = self._history()
        self._tasks: list[asyncio.Task] = []
        self._pulse_day: date | None = None
        self.plans: dict[str, Plan] = {}
        self.conversations: dict[Any, Conversation] = {}
        self.locks: dict[Any, asyncio.Lock] = {}
        # шаблоны конструктора и рассылки (data/reports.json рядом с базой истории)
        self.book = ReportBook((None if self.saas else os.getenv("REPORTS_PATH")) or base / "reports.json")
        self.quick.book = self.book
        # роли: директор и управляющие (data/access.json)
        self.access = AccessBook((None if self.saas else os.getenv("ACCESS_PATH")) or base / "access.json")
        # куда отправлять рассылку: ставит Telegram-бот — sender(чат, ответы, заголовок)
        self.sender: Callable[[int, list[Answer], str], Awaitable[None]] | None = None
        self.tz = ZoneInfo(os.getenv("REPORT_TZ", "Europe/Moscow"))

    def admins(self) -> set[int]:
        """Директора: из списка доступа, а также ADMIN_USERS (пусто — все из TELEGRAM_ALLOWED_USERS, кого нет в списке)."""
        if self.saas:                       # в сервисе директора — только из списка доступа компании
            return set(self.access.directors())
        ids = {int(x) for x in os.getenv("ADMIN_USERS", "").replace(" ", "").split(",") if x}
        env = ids or set(self.s.telegram_allowed_users)
        return ({u for u in env if self.access.get(u) is None and not self.access.is_blocked(u)}
                | set(self.access.directors()))

    def is_admin(self, user: int) -> bool:
        return user in self.admins()

    # ---------------------------------------------------------------- роли
    @property
    def org(self) -> OrgConfig:
        """Организация того, кто сейчас спрашивает (выставляется в начале запроса: use_org)."""
        return active_org(self.s.org)

    def allowed(self, user: int | None) -> bool:
        if user is None or self.access.is_blocked(user):
            return False
        if self.saas:
            return self.access.get(user) is not None
        return user in self.s.telegram_allowed_users or self.access.get(user) is not None

    def all_departments(self) -> list[str]:
        org = self.s.org
        return list(org.allowed_departments or org.chain_departments or ([org.restaurant] if org.restaurant else []))

    def role(self, user: int) -> str:
        m = self.access.get(user)
        if m is not None:
            return m.role
        return "director" if user in self.admins() else "staff"     # staff — как раньше: всё видит, не админ

    def org_for(self, user: int | None) -> OrgConfig:
        if user is None:
            return self.s.org
        m = self.access.get(user)
        if m is not None:
            return org_for(self.s.org, m.role, m.restaurants)
        return org_for(self.s.org, "director") if user in self.admins() else self.s.org

    @staticmethod
    def security(event: str) -> None:
        """Журнал безопасности logs/security.log: входы, отказы, превышения лимитов, изменения доступа."""
        sec = logging.getLogger("iikobot.security")
        if not sec.handlers:
            from logging.handlers import RotatingFileHandler
            try:
                path = Path(os.getenv("SECURITY_LOG", "logs/security.log"))
                path.parent.mkdir(parents=True, exist_ok=True)
                h = RotatingFileHandler(path, maxBytes=2_000_000, backupCount=5, encoding="utf-8")
                h.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
                sec.addHandler(h)
            except OSError as e:
                log.warning("журнал безопасности не открыть: %s", e)
            sec.setLevel(logging.INFO)
        sec.info(event)

    def can_write(self, user: int) -> bool:
        """Подтверждать изменения в iiko: только тот, кому это разрешено, и не управляющий (у него — один ресторан)."""
        return (self.allowed(user) and self.role(user) != "manager"
                and self.writes.can_confirm(user, self.s.telegram_allowed_users))

    def act_as(self, user: int | None) -> None:
        """Дальше в этом запросе/сообщении всё считается с правами этого человека."""
        use_org(self.org_for(user))

    def _history(self):
        """Своя база истории продаж (DB_ENABLED, по умолчанию включена): прошлые дни — из неё, а не из iiko."""
        if os.getenv("DB_ENABLED", "true").lower() in ("0", "false", "no"):
            return None, None
        from .store import HistoryStore, HistorySync
        try:
            store = HistoryStore(self.data_dir / "iikobot.db" if self.saas else os.getenv("DB_PATH", "data/iikobot.db"))
        except Exception as e:
            log.warning("база истории не открылась, всё будет из iiko: %s", e)
            return None, None
        # демо и настоящий iiko (или другой сервер) — разные данные: база не должна их смешивать
        store.check_source("demo" if self.s.demo else f"{self.s.iiko_url}|{self.s.iiko_login}")
        org = self.s.org
        deps = org.allowed_departments or sorted(set(org.chain_departments + ([org.restaurant] if org.restaurant else []))) \
            or None
        self.iiko.local = store
        return store, HistorySync(self.iiko, store, deps)

    def tenant(self) -> Any:
        """Компания (в режиме сервиса) — актуальная запись из реестра."""
        return self.hub.tenant(self.tenant_id) if self.hub is not None and self.tenant_id else None

    def subscription_active(self) -> bool:
        t = self.tenant()
        return True if t is None else t.active()

    def background_running(self) -> bool:
        return any(not t.done() for t in self._tasks)

    def stop_background(self) -> None:
        for t in self._tasks:
            t.cancel()
        self._tasks = []

    def start_background(self) -> None:
        """Фоновые задачи: загрузка истории в базу и её ночное обновление."""
        if self.background_running():
            return
        self._tasks = []
        if self.history_sync is not None:
            self._tasks.append(asyncio.create_task(self.history_sync.run_forever()))
        self._tasks.append(asyncio.create_task(self._vocabulary_loop()))
        self._tasks.append(asyncio.create_task(self._mailing_loop()))

    async def _vocabulary_loop(self) -> None:
        """Названия блюд и сотрудников — маршрутизатору и распознаванию речи; обновляются каждые 6 часов."""
        while True:
            try:
                names = await self.quick.vocabulary(force=True)
                self.stt.set_vocabulary(names)
            except Exception as e:
                log.info("словарь названий: %s", e)
            await asyncio.sleep(6 * 3600)

    def history_status(self) -> str:
        if self.history is None:
            return "База истории выключена (DB_ENABLED=false) — все данные берутся из iiko."
        st = self.history.status()
        if not any(v["дней"] for v in st.values()):
            return "База истории: ещё загружается из iiko."
        names = {"orders": "заказы", "items": "блюда", "groups": "группы блюд", "categories": "категории блюд",
                 "deleted": "удаления"}
        lines = [f"   {names.get(n, n)}: {v['дней']} дн. ({v['с']} — {v['по']}), {v['строк']} строк"
                 for n, v in st.items()]
        return "База истории (прошлые дни отвечаются из неё, без запросов в iiko):\n" + "\n".join(lines)

    MAX_CONVERSATIONS = 300     # разговоры держат всю переписку с Claude — старые вытесняются

    def conversation(self, key: Any) -> Conversation:
        conv = self.conversations.pop(key, None) or Conversation()
        self.conversations[key] = conv                       # в конец: недавно использованный
        while len(self.conversations) > self.MAX_CONVERSATIONS:
            old = next(iter(self.conversations))
            lk = self.locks.get(old)
            if lk is not None and lk.locked():
                break                                         # этот разговор сейчас в работе
            self.conversations.pop(old, None)
            self.locks.pop(old, None)
        return conv

    def lock(self, key: Any) -> asyncio.Lock:
        return self.locks.setdefault(key, asyncio.Lock())

    @staticmethod
    def _user(key: Any, user: Any) -> str:
        if user is None:   # web:<id>[:thread] → <id>; в Telegram ключ = id чата
            # web:<id>[~демо-сессия][:thread] → <id>: лимит у всех демо-посетителей общий
            user = str(key).split(":")[1].split("~")[0] if str(key).startswith("web:") else key
        return str(user)

    async def _route(self, question: str, prev: Any) -> tuple[Any, float]:
        if not self.quick.enabled:
            return None, 0.0
        try:
            return await self.quick.route(question, prev, date.today())
        except Exception as e:
            log.warning("маршрутизатор не ответил, вопрос уйдёт ассистенту: %s", e)
            return None, 0.0

    async def prepare(self, key: Any, question: str, user: Any = None) -> Plan:
        """Понять вопрос (дёшево), но ещё ничего не считать: готовые отчёты или вопрос ИИ-ассистенту."""
        conv = self.conversation(key)
        if conv.clarify_for:                 # это ответ на уточняющий вопрос бота — разбираем вместе с исходным
            self.feedback.record("clarify", self._user(key, user), conv.clarify_for, [conv.clarify_q], question)
            question = f"{conv.clarify_for}\nУточнение пользователя: {question}"
            conv.clarify_for = conv.clarify_q = ""
        routes, cost = await self._route(question, conv.last_route)
        if isinstance(routes, Clarify):
            conv.clarify_for, conv.clarify_q = question, "переспросил: " + routes.question
            plan = Plan(secrets.token_hex(5), key, self._user(key, user), question, [], "", cost,
                        notice="🤔 " + routes.question, clarify=True)
            self.usage.record(plan.user, "quick", cost, self.quick.model, question)
            return plan
        if isinstance(routes, Chat):         # привет / спасибо — отвечаем сразу, без «Сделать?»
            return Plan(secrets.token_hex(5), key, self._user(key, user), question, [], "", cost,
                        notice=routes.reply, chat=True)
        plan = Plan(secrets.token_hex(5), key, self._user(key, user), question, routes or [],
                    "" if routes else question, cost)
        self._check_limit(plan)
        self._keep(plan)
        return plan

    async def extend(self, plan: Plan, question: str) -> Plan:
        """«➕ Добавить»: дописать к плану ещё вопрос. Готовые отчёты складываются, остальное — ассистенту."""
        routes, cost = (None, 0.0) if plan.smart_q else await self._route(question, plan.routes or None)
        if isinstance(routes, (Clarify, Chat)):
            routes = None
        new = Plan(secrets.token_hex(5), plan.key, plan.user, f"{plan.question}\n{question}",
                   list(plan.routes), plan.smart_q, plan.cost + cost)
        if routes:
            keys = {r.key() for r in new.routes}
            new.routes += [r for r in routes if r.key() not in keys][:max(0, 6 - len(new.routes))]
        else:
            new.smart_q = f"{plan.smart_q}\nЕщё: {question}" if plan.smart_q else question
        self._check_limit(new)
        self.plans.pop(plan.id, None)
        self._keep(new)
        return new

    def _check_limit(self, plan: Plan) -> None:
        if plan.smart_q and self.usage.smart_left(plan.user) == 0:
            plan.smart_q = ""             # готовые отчёты сделаем, а сложную часть — нет
            plan.notice = LIMIT_TEXT

    def _keep(self, plan: Plan) -> None:
        now = time.monotonic()
        self.plans = {k: v for k, v in self.plans.items() if now - v.created < 3600}
        self.plans[plan.id] = plan

    def describe(self, plan: Plan) -> str:
        """Текст «как я понял» для подтверждения."""
        lines = [self.quick.describe(r, date.today()) for r in plan.routes]
        if plan.smart_q:
            q = plan.smart_q if len(plan.smart_q) <= 300 else plan.smart_q[:300] + "…"
            lines.append(f"🤖 Вопрос ИИ-ассистенту: «{q}» — сложный вопрос, ответ до минуты")
        text = "Понял так:\n" + "\n".join(f"• {x}" for x in lines)
        if plan.notice and plan.routes:
            text += "\n\n⚠️ Сложную часть сделать не получится: лимит сложных вопросов на сегодня исчерпан."
        return text + "\n\nСделать?"

    def understood(self, plan: Plan) -> list[str]:
        out = [self.quick.describe(r, date.today()) for r in plan.routes]
        return out + ([f"ИИ-ассистенту: {plan.smart_q[:200]}"] if plan.smart_q else [])

    def replaced(self, plan: Plan, new_question: str) -> None:
        """Человек не подтвердил, а написал заново — вероятно, бот понял не так."""
        self.plans.pop(plan.id, None)
        self.feedback.record("replaced", plan.user, plan.question, self.understood(plan), new_question)
        self.usage.record(plan.user, "quick", plan.cost, self.quick.model, "(заменено) " + plan.question)

    def cancel(self, plan: Plan) -> None:
        self.feedback.record("cancel", plan.user, plan.question, self.understood(plan))
        self.plans.pop(plan.id, None)
        self.usage.record(plan.user, "quick", plan.cost, self.quick.model, "(отменено) " + plan.question)

    async def execute(self, plan: Plan) -> list[Answer]:
        """Выполнить план: сначала готовые отчёты, потом (если есть) вопрос ассистенту."""
        self.plans.pop(plan.id, None)
        conv, out, extra = self.conversation(plan.key), [], plan.cost
        if plan.routes:
            out.append(await self._quick_answer(conv, plan.routes, plan.user, plan.question, extra))
            extra = 0.0
        if plan.smart_q:
            try:
                ans = await self.assistant.ask(conv, plan.smart_q)
            except Exception as e:
                log.exception("ошибка при ответе")
                conv.reset()
                ans = Answer(f"Не получилось ответить. {friendly_error(e)}", [])
            conv.last_route = None
            ans.cost += extra
            self.usage.record(plan.user, "smart", ans.cost, self.assistant.model, plan.smart_q)
            out.append(ans)
        elif not plan.routes:
            if not plan.clarify:             # за уточнение уже записано в prepare
                self.usage.record(plan.user, "quick", extra, self.quick.model, plan.question)
            out.append(Answer(plan.notice or LIMIT_TEXT, [], kind="chat" if plan.chat else "quick",
                              cost=0.0 if plan.clarify else extra))
        return out

    async def ask(self, key: Any, question: str, user: Any = None) -> Answer:
        """Вопрос без подтверждения (веб-чат, утренний отчёт). Сначала — готовый отчёт (дёшево), если вопрос
        под него подходит; иначе — полный ИИ-ассистент (дороже, с дневным лимитом AI_DAILY_LIMIT)."""
        answers = await self.execute(await self.prepare(key, question, user))
        if len(answers) == 1:
            return answers[0]
        a = answers[0]
        for b in answers[1:]:
            a.text += "\n\n— — —\n\n" + b.text
            a.runs += b.runs
            a.attachments += b.attachments
            a.cost += b.cost
        return a

    async def report_text(self, title: str, sections: list[tuple[str, dict]], user: Any = None) -> Answer:
        """«Текст для руководителя» по уже собранному отчёту: один запрос к модели с готовыми цифрами
        (секунды, а не полминуты, как у ассистента, который заново запрашивает iiko)."""
        who = str(user if user is not None else "web")
        if self.usage.smart_left(who) == 0:
            raise ValueError("На сегодня лимит запросов к ИИ исчерпан. Таблицы, Excel и PDF работают без ограничений.")
        model = os.getenv("REPORT_TEXT_MODEL", "claude-sonnet-5-5")
        data = {t: _compact(d) for t, d in sections}
        prompt = (f"Отчёт: {title}\nВалюта: {self.s.org.currency}\n\n"
                  + json.dumps(data, ensure_ascii=False, default=str)[:60000])
        extra = {"thinking": {"type": "disabled"}} if model.startswith("claude-haiku") else {}
        messages = [{"role": "user", "content": prompt}]
        cost, text = 0.0, ""
        for attempt in range(2):
            resp = await self.assistant.client.messages.create(
                model=model, max_tokens=1500, system=REPORT_TEXT_SYSTEM, messages=messages,
                output_config={"effort": "low"}, **extra)
            cost += cost_usd(getattr(resp, "model", model) or model, getattr(resp, "usage", None))
            text = " ".join(b.text for b in resp.content if getattr(b, "type", "") == "text").strip()
            text = re.sub(r"[*#`]", "", text)
            bad = unknown_numbers(text, [data, title])
            if not bad or attempt:
                break
            # одна попытка исправить: модель посчитала свои числа — просим оставить только данные
            messages += [{"role": "assistant", "content": text},
                         {"role": "user", "content": "Этих чисел нет в данных: " + ", ".join(bad[:10])
                          + ". Перепиши текст, используя только числа из данных (их можно округлять)."}]
        if unknown_numbers(text, [data, title]):
            log.warning("в тексте для руководителя числа не из отчёта: %s", text)
            text += "\n\n⚠️ Часть цифр посчитана ИИ — сверьте с таблицами отчёта."
        self.usage.record(who, "smart", cost, model, "текст для руководителя: " + title)
        return Answer(fix_currency(text, self.s.org.currency), [], kind="quick", cost=cost)

    async def ask_assistant(self, key: Any, question: str, user: Any = None) -> Answer:
        """Сразу полному ассистенту, без маршрутизатора: например, «напиши текст для руководителя» по уже
        собранному отчёту — иначе маршрутизатор увидит названия разделов и соберёт ещё один готовый отчёт."""
        plan = Plan(secrets.token_hex(5), key, self._user(key, user), question, [], question, 0.0)
        self._check_limit(plan)
        return (await self.execute(plan))[0]

    async def _quick_answer(self, conv: Conversation, route: Route | list[Route], user: str, question: str,
                            extra_cost: float = 0.0) -> Answer:
        routes = [route] if isinstance(route, Route) else list(route)
        if re.search(r"больше|меньше|сравн|разниц|\bvs\b|против", question or "", re.I):
            for rt in routes:
                rt.vs = True
        try:
            res = await self.quick.answer(routes)
        except Exception as e:
            log.exception("готовый отчёт не собран")
            self.usage.record(user, "quick", extra_cost, self.quick.model, question)
            return Answer(f"iiko не отдал данные: {e}", [], kind="quick", cost=extra_cost)
        conv.last_route = routes
        # ассистент должен знать, что пользователь уже видел — для вопросов «а почему?»
        conv.notes[:] = [n for n in conv.notes if not n.startswith("пользователю показан готовый отчёт")][-2:]
        conv.notes.append("пользователю показан готовый отчёт (цифры из iiko):\n" + res.text[:1500])
        ans = Answer(res.text, res.runs, res.attachments, kind="quick", cost=res.cost + extra_cost)
        self.usage.record(user, "quick", ans.cost, self.quick.model, question)
        return ans

    async def report(self, key: Any, period: str, user: Any = None, today: date | None = None) -> Answer:
        """Готовый отчёт руководителю: day — вчера, week — прошлая неделя пн–вс, month — с 1-го по вчера."""
        today = today or date.today()
        y = today - timedelta(days=1)
        if period == "week":
            d2 = today - timedelta(days=today.weekday() + 1)
            d1 = d2 - timedelta(days=6)
        elif period == "month":
            d1, d2 = y.replace(day=1), y
        else:
            d1 = d2 = y
        return await self._quick_answer(self.conversation(key), Route("report", d1, d2, self.default_deps()),
                                        str(user if user is not None else key), f"/{period}")

    def default_deps(self) -> list[str]:
        """Для готовых отчётов без вопроса: вся сеть, если в ней больше одного ресторана, иначе свой."""
        org = self.org
        return list(org.chain_departments) if len(org.chain_departments) > 1 else (
            [org.restaurant] if org.restaurant else list(org.allowed_departments))

    # кнопки под приветствием: готовый отчёт сразу, без маршрутизатора и без «Сделать?»
    PRESETS = {
        "revenue": "💰 Выручка вчера",
        "week": "📊 Отчёт за неделю",
        "dishes": "🍽 Топ блюд",
        "why": "📉 Почему упала выручка",
        "shift": "🧑‍🍳 Кто на смене",
    }

    async def preset(self, key: Any, name: str, user: Any = None, today: date | None = None) -> Answer:
        today = today or date.today()
        y = today - timedelta(days=1)
        if name == "week":
            return await self.report(key, "week", user, today)
        intent, d1, d2 = {
            "revenue": ("summary", y, y),
            "dishes": ("dishes", y - timedelta(days=6), y),
            "why": ("why", y, y),
            "shift": ("on_shift", today, today),
        }[name]
        return await self._quick_answer(self.conversation(key), Route(intent, d1, d2, self.default_deps()),
                                        str(user if user is not None else key), self.PRESETS[name])

    # ---------------------------------------------------------------- конструктор и рассылка
    async def template_answer(self, tpl: dict, d1: date | None = None, d2: date | None = None,
                              departments: list[str] | None = None, store: ResultStore | None = None,
                              excel: bool = True, today: date | None = None) -> tuple[dict, Answer]:
        """Отчёт по шаблону конструктора: результат (для экрана и выгрузок) и ответ для Telegram (+ Excel).
        Без ИИ: всё считает код."""
        today = today or date.today()
        if d1 is None or d2 is None:
            d1, d2 = period_dates(tpl.get("period", "yesterday"), today)
        ctx = ToolContext(iiko=self.iiko, org=self.org, store=store or ResultStore())
        if not departments and not (tpl.get("filters") or {}).get("departments"):
            departments = self.default_deps()
        res = await run_pivot(ctx, tpl, d1, d2, departments)
        res["result_id"] = ctx.store.add(dict(res))
        deps = res["подразделения"] if isinstance(res["подразделения"], list) else []
        text = pivot_text(res, self.org.currency, self.quick._scope(deps), today)
        atts = []
        if excel:
            title = f"{tpl.get('name', 'Отчёт')} {d1:%d.%m}–{d2:%d.%m.%Y}"
            data = await asyncio.to_thread(build_xlsx, title, [(tpl.get("name", "Отчёт"), res)], self.s.demo)
            safe = "".join(ch if ch.isalnum() or ch in " -_." else "_" for ch in title).strip()
            atts.append(Attachment("document", data, title, f"{safe}.xlsx"))
        return res, Answer(text, ctx.runs, atts, kind="quick")

    async def mailing_answers(self, sub: dict, today: date | None = None) -> list[Answer]:
        """Что прислать по рассылке: выбранные части готового отчёта одним сообщением и шаблоны — отдельными."""
        today = today or date.today()
        d1, d2 = period_dates(sub.get("period", "yesterday"), today)
        deps = list(sub.get("departments") or []) or self.default_deps()
        out: list[Answer] = []
        intents = [p for p in sub.get("parts", []) if p in PARTS]
        if intents:
            routes = [Route(i, today, today, deps) if i in ("stock", "on_shift") else Route(i, d1, d2, deps)
                      for i in intents]
            try:
                res = await self.quick.answer(routes, today)
                out.append(Answer(res.text, res.runs, res.attachments, kind="quick", cost=res.cost))
                self.usage.record(str(sub.get("owner")), "quick", res.cost, self.quick.model, "рассылка: " + sub["name"])
            except Exception as e:
                log.exception("рассылка %s", sub.get("id"))
                out.append(Answer(f"Не получилось собрать отчёт: {e}", [], kind="quick"))
        for p in sub.get("parts", []):
            if not p.startswith("tpl:"):
                continue
            try:
                tpl = self.book.template(p[4:])
                own = (tpl.get("filters") or {}).get("departments")
                res, ans = await self.template_answer(tpl, d1, d2, None if own else deps,
                                                      excel=bool(sub.get("excel")), today=today)
                if sub.get("sheets") and self.sheets.configured:
                    url = await self.sheets.export(f"{tpl['name']} {d1:%d.%m}–{d2:%d.%m.%Y}"
                                                   + (" (ДЕМО)" if self.s.demo else ""),
                                                   sheets_blocks([(tpl["name"], res)]))
                    ans.links.append(f"📄 Google Таблица: {url}")
                out.append(ans)
            except Exception as e:
                log.exception("рассылка %s, шаблон %s", sub.get("id"), p)
                out.append(Answer(f"Шаблон не собран: {e}", [], kind="quick"))
        return out

    async def send_mailing(self, sub: dict, today: date | None = None) -> None:
        if self.sender is None:
            raise RuntimeError("Рассылка работает через Telegram-бота — он не запущен")
        try:
            answers = await self.mailing_answers(sub, today)
        except Exception as e:
            log.exception("рассылка %s", sub.get("id"))
            answers = [Answer(f"Не получилось собрать рассылку: {e}", [], kind="quick")]
        await self.sender(int(sub["chat"]), answers, f"📬 {sub['name']}")

    async def _mailing_loop(self) -> None:
        """Раз в 20 секунд: какие рассылки пора прислать (по REPORT_TZ). Пропущенную из-за перезапуска
        пришлёт, если с её времени прошло не больше 3 часов. Одна рассылка — не больше раза в день."""
        while True:
            await asyncio.sleep(20)
            if self.sender is None:
                continue
            now = datetime.now(self.tz)
            for sub in self.book.subscriptions():
                key = due(sub, now)
                if key:
                    self.book.mark_sent(sub["id"], key)      # отмечаем до отправки — без дублей
                    log.info("рассылка «%s» для %s", sub["name"], sub["chat"])
                    self._tasks.append(asyncio.create_task(self._mailing_as_owner(sub, now.date())))
            pulse_at = str(self.s.org.pulse.get("time") or "") if self.s.org.pulse else ""
            if pulse_at and now.strftime("%H:%M") >= pulse_at and self._pulse_day != now.date():
                self._pulse_day = now.date()
                self._tasks.append(asyncio.create_task(self.run_pulse(now.date() - timedelta(days=1))))
            self._tasks = [t for t in self._tasks if not t.done()]

    async def run_pulse(self, day: date) -> dict | None:
        """Ежедневное автозаполнение «Пульса» за вчера (время — [pulse] time в org.toml). Ошибка — в лог."""
        if self.hub is not None:
            self.hub.use(self.tenant_id)
        self.act_as(None)
        ctx = ToolContext(iiko=self.iiko, org=self.s.org, sheets=self.sheets)
        try:
            res = await call_tool(ctx, "fill_pulse", {"date": day.isoformat()})
            log.info("«Пульс» за %s: %s", day, {k: res.get(k) for k in ("листы", "записано", "пропущено", "error")})
            return res
        except Exception:
            log.exception("«Пульс» за %s", day)
            return None

    async def _mailing_as_owner(self, sub: dict, today: date) -> None:
        """Рассылка считается с правами того, кто её создал: управляющему — только его рестораны."""
        if self.hub is not None:           # режим сервиса: отправка и данные — этой компании
            self.hub.use(self.tenant_id)
            if not self.subscription_active():
                return
        owner = sub.get("owner")
        if owner is not None and not self.allowed(int(owner)):
            log.info("рассылка «%s» пропущена: у %s больше нет доступа", sub["name"], owner)
            return
        self.act_as(int(owner) if owner is not None else None)
        await self.send_mailing(sub, today)

    async def execute_action(self, user_id: int, a: PendingAction, confirm: bool, conv: Conversation) -> ActionResult:
        """Выполняет (или отменяет) подготовленное изменение в iiko. Пишет журнал и заметку в разговор."""
        if not confirm:
            audit(user_id, a, "cancelled")
            conv.notes.append(f"пользователь ОТМЕНИЛ действие {a.action_id}: {a.description}")
            return ActionResult(True, f"{a.action_id} отменено, в iiko ничего не менялось.")
        try:
            status, _, data = await self.iiko.call(a.method, a.path, a.query, a.body, a.body_format)
        except Exception as e:
            audit(user_id, a, "error", str(e))
            conv.notes.append(f"действие {a.action_id} НЕ выполнено, ошибка iiko: {e}")
            return ActionResult(False, f"{a.action_id} не выполнено: {e}")
        detail = str(data)[:1500]
        audit(user_id, a, f"done {status}", detail)
        conv.notes.append(f"действие {a.action_id} ВЫПОЛНЕНО (HTTP {status}): {a.description}. Ответ iiko: {detail[:800]}")
        return ActionResult(True, f"{a.action_id} выполнено в iiko (HTTP {status}). Ответ iiko: {detail[:3000]}")

    async def close(self) -> None:
        for t in self._tasks:
            t.cancel()
        await self.iiko.close()
        if self.history is not None:
            self.history.close()


# ---------------------------------------------------------------- Excel из сохранённых результатов iiko

_NOT_ADDITIVE = re.compile(r"%|средн|_на_|на_|доля|место|балл|рейтинг|изменени|накопит|цена|остат|за_день|ставк|час|номер|id$|hour|day|year|month|weekday",
                           re.IGNORECASE)


def _additive(col: str) -> bool:
    """Колонку можно складывать в «Итого»: суммы, штуки, чеки — да; проценты, средние, доли, места — нет."""
    return not _NOT_ADDITIVE.search(col)


def build_xlsx(title: str, sections: list[tuple[str, dict[str, Any]]], demo: bool = False) -> bytes:
    """sections: [(название раздела, сохранённый результат инструмента)]. Каждая таблица — как в iiko."""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    wb = Workbook()
    head_fill = PatternFill("solid", fgColor="EEF2F6")
    bold = Font(bold=True)
    summary = wb.active
    summary.title = "Сводка"
    summary.append([title])
    summary["A1"].font = Font(bold=True, size=14)
    summary.append([f"Выгружено из iiko {datetime.now():%d.%m.%Y %H:%M}" + (" — ДЕМО-ДАННЫЕ" if demo else "")])
    summary.append([])
    used: set[str] = {"Сводка"}
    totals: list[tuple[Any, int, list[int]]] = []
    for sec_title, data in sections:
        period = " — ".join(str(human_value(x.strip())) for x in str(data.get("период", "")).split("—"))
        summary.append([sec_title, period])
        tables = [(n, rows) for n, rows in result_tables(data) if n != "параметры" and rows]
        first_list = True
        # «плоские» показатели (итого и т.п.) — на лист «Сводка», списки — на свои листы
        for name, rows in tables:
            if set(rows[0]) == {"показатель", "значение"}:
                for r in rows:
                    summary.append(["", f"{human_header(name)}: {human_header(r['показатель']).lower()}", human_value(r["значение"])])
                continue
            # первая таблица раздела — лист с названием раздела, остальные — «Раздел — таблица»
            sheet_name = (sec_title if first_list else f"{sec_title[:14]} — {human_header(name)}")[:31]
            sheet_name = re.sub(r"[\[\]:*?/\\]", " ", sheet_name).strip()
            first_list = False
            base, n = sheet_name, 2
            while sheet_name in used:
                sheet_name = f"{base[:28]} {n}"
                n += 1
            used.add(sheet_name)
            ws = wb.create_sheet(sheet_name)
            cols: list[str] = []
            for r in rows:
                for c in r:
                    if c not in cols:
                        cols.append(c)
            ws.append([human_header(c) for c in cols])
            for cell in ws[1]:
                cell.font, cell.fill = bold, head_fill
                cell.alignment = Alignment(wrap_text=True, vertical="top")
            for r in rows:
                ws.append([human_value(r.get(c), as_date=True) for c in cols])
            for col in ws.iter_cols(min_row=2):
                for cell in col:
                    if isinstance(cell.value, datetime):
                        cell.number_format = "DD.MM.YYYY HH:MM"
                    elif isinstance(cell.value, date):
                        cell.number_format = "DD.MM.YYYY"
                    elif isinstance(cell.value, (int, float)) and not isinstance(cell.value, bool):
                        cell.number_format = "#,##0" if float(cell.value).is_integer() else "#,##0.0#"
            ws.freeze_panes = "A2"
            last = len(rows) + 1
            if len(cols) > 0 and rows:
                ws.auto_filter.ref = f"A1:{get_column_letter(len(cols))}{last}"     # фильтры и сортировка
            sums = [i for i, c in enumerate(cols, 1) if _additive(c) and len(rows) > 1
                    and all(isinstance(r.get(c), (int, float)) and not isinstance(r.get(c), bool)
                            for r in rows if r.get(c) is not None)
                    and any(r.get(c) is not None for r in rows)]
            if sums:
                totals.append((ws, last, sums))
            for i, c in enumerate(cols, 1):
                width = max(len(human_header(c)), *(len(str(r.get(c) or "")) for r in rows[:200]))
                ws.column_dimensions[get_column_letter(i)].width = min(max(10, width + 2), 45)
        summary.append([])
    summary.column_dimensions["A"].width = 28
    summary.column_dimensions["B"].width = 48
    summary.column_dimensions["C"].width = 20
    # данные из iiko (названия блюд, имена) — только текст: «=…» не должно стать формулой Excel
    for ws in wb.worksheets:
        for row in ws.iter_rows():
            for cell in row:
                if cell.data_type == "f":
                    cell.data_type = "s"
    # строка «Итого» — наши формулы СУММ (после защиты: данные iiko формулами не становятся, итоги — да);
    # под фильтром Excel сумма считает и скрытые строки — это сумма всей таблицы
    for ws, last, sums in totals:
        row = last + 2
        ws.cell(row=row, column=1, value="Итого").font = bold
        for i in sums:
            col = get_column_letter(i)
            c = ws.cell(row=row, column=i, value=f"=SUM({col}2:{col}{last})")
            c.font, c.number_format = bold, "#,##0"
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def sheets_blocks(sections: list[tuple[str, dict[str, Any]]]) -> list[tuple[str, list[tuple[str, list[dict]]]]]:
    blocks = []
    for title, data in sections:
        tables = [(n, rows) for n, rows in result_tables(data) if rows]
        blocks.append((f"{title} ({data.get('период', '')})".replace(" ()", ""), tables))
    return blocks


__all__ = ["Services", "ActionResult", "build_xlsx", "sheets_blocks", "find_table", "friendly_error"]
