"""Общие для Telegram-бота и веб-приложения части: один клиент iiko, ассистент, распознавание речи,
разговоры и подтверждение изменений в iiko. Бот и веб работают на одних и тех же данных и правилах."""
from __future__ import annotations

import asyncio
import io
import logging
import os
import secrets
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

from .assistant import Answer, Assistant, Conversation
from .config import Settings, make_iiko_client
from .iiko_api import PendingAction, WriteGuard, audit
from .outputs import SheetsExporter, find_table, result_tables
from .quick import Clarify, QuickAnswers, Route
from .speech import Transcriber
from .feedback import FeedbackLog
from .usage import UsageLog

log = logging.getLogger("iikobot")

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


@dataclass
class ActionResult:
    ok: bool
    message: str


class Services:
    def __init__(self, s: Settings):
        self.s = s
        self.iiko = make_iiko_client(s)
        self.sheets = SheetsExporter()
        self.writes = WriteGuard()
        self.assistant = Assistant(self.iiko, s.org, model=s.claude_model, sheets=self.sheets,
                                   write_guard=self.writes)
        self.stt = Transcriber()
        self.quick = QuickAnswers(self.assistant.client, self.iiko, s.org)
        self.usage = UsageLog()
        self.feedback = FeedbackLog()
        # одинаковые запросы к iiko в течение минуты берутся из памяти (0 — выключить)
        self.iiko.cache_live_seconds = int(os.getenv("IIKO_CACHE_SECONDS", "60") or 0)
        self.history, self.history_sync = self._history()
        self._tasks: list[asyncio.Task] = []
        self.plans: dict[str, Plan] = {}
        self.conversations: dict[Any, Conversation] = {}
        self.locks: dict[Any, asyncio.Lock] = {}

    def _history(self):
        """Своя база истории продаж (DB_ENABLED, по умолчанию включена): прошлые дни — из неё, а не из iiko."""
        if os.getenv("DB_ENABLED", "true").lower() in ("0", "false", "no"):
            return None, None
        from .store import HistoryStore, HistorySync
        try:
            store = HistoryStore(os.getenv("DB_PATH", "data/iikobot.db"))
        except Exception as e:
            log.warning("база истории не открылась, всё будет из iiko: %s", e)
            return None, None
        org = self.s.org
        deps = org.allowed_departments or sorted(set(org.chain_departments + ([org.restaurant] if org.restaurant else []))) \
            or None
        self.iiko.local = store
        return store, HistorySync(self.iiko, store, deps)

    def start_background(self) -> None:
        """Фоновые задачи: загрузка истории в базу и её ночное обновление."""
        if self._tasks:
            return
        if self.history_sync is not None:
            self._tasks.append(asyncio.create_task(self.history_sync.run_forever()))
        self._tasks.append(asyncio.create_task(self._vocabulary_loop()))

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

    def conversation(self, key: Any) -> Conversation:
        return self.conversations.setdefault(key, Conversation())

    def lock(self, key: Any) -> asyncio.Lock:
        return self.locks.setdefault(key, asyncio.Lock())

    @staticmethod
    def _user(key: Any, user: Any) -> str:
        if user is None:   # web:<id>[:thread] → <id>; в Telegram ключ = id чата
            user = str(key).split(":")[1] if str(key).startswith("web:") else key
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
        plan = Plan(secrets.token_hex(5), key, self._user(key, user), question, routes or [],
                    "" if routes else question, cost)
        self._check_limit(plan)
        self._keep(plan)
        return plan

    async def extend(self, plan: Plan, question: str) -> Plan:
        """«➕ Добавить»: дописать к плану ещё вопрос. Готовые отчёты складываются, остальное — ассистенту."""
        routes, cost = (None, 0.0) if plan.smart_q else await self._route(question, plan.routes or None)
        if isinstance(routes, Clarify):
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
                ans = Answer(f"Не получилось ответить: {type(e).__name__}: {e}", [])
            conv.last_route = None
            ans.cost += extra
            self.usage.record(plan.user, "smart", ans.cost, self.assistant.model, plan.smart_q)
            out.append(ans)
        elif not plan.routes:
            if not plan.clarify:             # за уточнение уже записано в prepare
                self.usage.record(plan.user, "quick", extra, self.quick.model, plan.question)
            out.append(Answer(plan.notice or LIMIT_TEXT, [], kind="quick", cost=0.0 if plan.clarify else extra))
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

    async def _quick_answer(self, conv: Conversation, route: Route | list[Route], user: str, question: str,
                            extra_cost: float = 0.0) -> Answer:
        routes = [route] if isinstance(route, Route) else list(route)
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
        org = self.s.org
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
    for sec_title, data in sections:
        summary.append([sec_title, data.get("период", ""), data.get("source", "")])
        tables = [(n, rows) for n, rows in result_tables(data) if n != "параметры" and rows]
        # «плоские» показатели (итого и т.п.) — на лист «Сводка», списки — на свои листы
        for name, rows in tables:
            if set(rows[0]) == {"показатель", "значение"}:
                for r in rows:
                    summary.append(["", f"{name.replace('_', ' ')}: {r['показатель'].replace('_', ' ')}", r["значение"]])
                continue
            sheet_name = f"{sec_title[:20]} {name.replace('_', ' ')}"[:31]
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
            ws.append([c.replace("_", " ") for c in cols])
            for cell in ws[1]:
                cell.font, cell.fill = bold, head_fill
                cell.alignment = Alignment(wrap_text=True, vertical="top")
            for r in rows:
                ws.append([r.get(c) for c in cols])
            ws.freeze_panes = "A2"
            for i, c in enumerate(cols, 1):
                width = max(len(str(c)), *(len(str(r.get(c) or "")) for r in rows[:200]))
                ws.column_dimensions[get_column_letter(i)].width = min(max(10, width + 2), 45)
        summary.append([])
    summary.column_dimensions["A"].width = 28
    summary.column_dimensions["B"].width = 48
    summary.column_dimensions["C"].width = 40
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def sheets_blocks(sections: list[tuple[str, dict[str, Any]]]) -> list[tuple[str, list[tuple[str, list[dict]]]]]:
    blocks = []
    for title, data in sections:
        tables = [(n, rows) for n, rows in result_tables(data) if rows]
        blocks.append((f"{title} ({data.get('период', '')})".replace(" ()", ""), tables))
    return blocks


__all__ = ["Services", "ActionResult", "build_xlsx", "sheets_blocks", "find_table"]
