"""Быстрые ответы: цифры берёт код из iiko, ИИ только понимает вопрос и пишет короткий комментарий.

Как работает вопрос:
1. Дешёвая модель (Haiku) определяет, какой это отчёт и за какой период — ~0,03 цента.
2. Код запрашивает iiko теми же функциями, что и полный ассистент, и подставляет цифры в готовый шаблон.
3. Дешёвая модель пишет 1–3 предложения комментария. Числа в комментарии сверяются с данными:
   если модель написала число, которого нет в отчёте, комментарий выбрасывается.
4. Если вопрос не подходит ни под один отчёт («почему…», советы, графики, выгрузки), он уходит
   полному ассистенту — дороже, но умнее.

Одинаковые отчёты за одинаковый период кэшируются: 1 минуту, если в периоде есть сегодня
(цифры в iiko меняются), и 10 минут для прошедших дней.
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

from .config import OrgConfig
from .tools import Attachment, ResultStore, ToolContext, ToolRun, call_tool, resolve_departments
from .usage import cost_usd

log = logging.getLogger(__name__)

WEEKDAYS = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]
WD_SHORT = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]
MONTHS = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября",
          "ноября", "декабря"]

INTENTS = {
    "report": "общий отчёт / сводка / итоги для руководителя за период: выручка, рестораны, топ блюд, официанты, "
              "что требует внимания",
    "summary": "сколько заработали, выручка, чеки, средний чек, гости, фудкост за период — только итоговые цифры",
    "dishes": "продажи блюд: топ, что лучше/хуже продаётся",
    "groups": "продажи по группам блюд / категориям меню",
    "waiters": "официанты: кто сколько продал, средний чек, допродажи",
    "hours": "продажи по часам, загрузка зала, пиковые часы",
    "cash": "кассовые смены: наличные, карты, расхождения в кассе, непринятые смены",
    "stock": "остатки на складах, что заканчивается, минусовые остатки",
    "deleted": "удаления и отказы блюд из заказов",
    "on_shift": "кто сейчас на смене / кто вышел на работу",
    "other": "всё остальное",
}

ROUTER_SYSTEM = """Ты — маршрутизатор вопросов управляющего ресторана к готовым отчётам iiko. На вопрос не отвечай — только классифицируй.

Отчёты (intent):
{intents}

Выбирай other, если вопрос: «почему», «что делать», советы; сравнение двух произвольных периодов или ресторанов между собой; про конкретное блюдо, сотрудника или товар; просьба о графике, таблице, выгрузке; изменение чего-то в iiko; не про данные ресторана; уточнение к прошлому ответу, которое не сводится к одному отчёту. Если сомневаешься — other.

Период — date_from и date_to, ГГГГ-ММ-ДД, обе даты включительно, не позже сегодняшней. Сегодня {today}, {weekday}.
«сегодня», «вчера»; «за неделю» без уточнения — 7 дней по вчера; «эта неделя» — с понедельника по сегодня; «прошлая неделя» — понедельник–воскресенье прошлой недели; «этот месяц» — с 1-го по сегодня; «прошлый месяц» — весь прошлый месяц. Если период не назван — сегодня.

Рестораны — scope: my (мой ресторан: {restaurant}), chain (вся сеть: {chain}), list (перечисли названия в restaurants, только из: {deps}). Если не названо — my. Для my и chain restaurants — пустой список.
{prev}"""

ROUTER_SCHEMA = {
    "type": "object",
    "properties": {
        "intent": {"type": "string", "enum": list(INTENTS)},
        "date_from": {"type": "string"},
        "date_to": {"type": "string"},
        "scope": {"type": "string", "enum": ["my", "chain", "list"]},
        "restaurants": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["intent", "date_from", "date_to", "scope", "restaurants"],
    "additionalProperties": False,
}

COMMENT_SYSTEM = """Ты — аналитик ресторана. Тебе дают цифры отчёта из iiko. Напиши 1–3 коротких предложения для управляющего: главное в этих цифрах и что стоит проверить.
Правила: опирайся только на данные ниже, ничего не придумывай; не пересказывай все цифры — максимум 2 числа и только те, что есть в данных; без приветствий, заголовков и markdown; по-русски."""


@dataclass
class Route:
    intent: str
    d1: date
    d2: date
    deps: list[str]


@dataclass
class QuickResult:
    text: str
    runs: list[ToolRun]
    attachments: list[Attachment] = field(default_factory=list)
    cost: float = 0.0
    route: Route | None = None


# ------------------------------------------------------------------ форматирование
def money(v: Any, cur: str) -> str:
    if v is None:
        return "—"
    return f"{round(float(v)):,}".replace(",", " ") + f" {cur}"


def num(v: Any) -> str:
    return "—" if v is None else f"{round(float(v)):,}".replace(",", " ")


def pct(v: Any, digits: int = 1) -> str:
    return "—" if v is None else f"{float(v):.{digits}f}".replace(".", ",") + "%"


def change(cur: Any, prev: Any, points: bool = False) -> str:
    """▲ 12,7% / ▼ 3,1 п.п. — изменение к периоду сравнения."""
    if cur is None or prev is None:
        return ""
    if points:
        d = float(cur) - float(prev)
        if abs(d) < 0.05:
            return "  = без изменений"
        return f"  {'▲' if d > 0 else '▼'} {abs(d):.1f}".replace(".", ",") + " п.п."
    if not prev:
        return ""
    d = (float(cur) - float(prev)) / abs(float(prev)) * 100
    if abs(d) < 0.05:
        return "  = без изменений"
    return f"  {'▲' if d > 0 else '▼'} {abs(d):.1f}%".replace(".", ",")


def plural(n: int, one: str, few: str, many: str) -> str:
    """plural(2, "смена", "смены", "смен") -> «2 смены»."""
    n = int(n)
    k = n % 100
    w = many if 11 <= k <= 14 else one if k % 10 == 1 else few if 2 <= k % 10 <= 4 else many
    return f"{n} {w}"


def day_name(d: date) -> str:
    return f"{WD_SHORT[d.weekday()]}, {d.day} {MONTHS[d.month - 1]}"


def period_name(d1: date, d2: date, today: date) -> str:
    if d1 == d2:
        prefix = "сегодня, " if d1 == today else ("вчера, " if d1 == today - timedelta(days=1) else "")
        return prefix + day_name(d1)
    if d1.year == d2.year:
        a = f"{d1.day} {MONTHS[d1.month - 1]}" if d1.month != d2.month else str(d1.day)
        return f"{a} – {d2.day} {MONTHS[d2.month - 1]}"
    return f"{d1:%d.%m.%Y} – {d2:%d.%m.%Y}"


def compare_range(d1: date, d2: date) -> tuple[date, date]:
    """С чем сравнивать: день — с тем же днём недели неделей раньше; месяц с 1-го — с теми же числами
    прошлого месяца; неделя с понедельника — с теми же днями прошлой недели; иначе — такой же период до."""
    length = (d2 - d1).days + 1
    if length == 1:
        return d1 - timedelta(days=7), d2 - timedelta(days=7)
    if d1.day == 1 and d1.month == d2.month:
        pm_end = d1 - timedelta(days=1)
        p1 = pm_end.replace(day=1)
        return p1, min(pm_end, p1.replace(day=min(d2.day, pm_end.day)))
    if d1.weekday() == 0 and length <= 7:
        return d1 - timedelta(days=7), d2 - timedelta(days=7)
    return d1 - timedelta(days=length), d1 - timedelta(days=1)


def _numbers_in(text: str) -> list[float]:
    out = []
    for m in re.finditer(r"\d[\d\s  ]*(?:[.,]\d+)?", text):
        s = re.sub(r"[\s  ]", "", m.group()).replace(",", ".")
        try:
            out.append(float(s))
        except ValueError:
            pass
    return out


def _facts_numbers(facts: Any) -> set[float]:
    vals: set[float] = set()

    def walk(v: Any) -> None:
        if isinstance(v, dict):
            for x in v.values():
                walk(x)
        elif isinstance(v, list):
            for x in v:
                walk(x)
        elif isinstance(v, (int, float)) and not isinstance(v, bool):
            a = abs(float(v))
            vals.update({a, round(a), round(a, 1), round(a, 2)})
        elif isinstance(v, str):
            for n in _numbers_in(v):
                vals.update({n, round(n), round(n, 1)})
    walk(facts)
    return vals


def comment_is_grounded(comment: str, facts: Any) -> bool:
    """Каждое число в комментарии должно быть в данных отчёта (с точностью до округления)."""
    known = _facts_numbers(facts)
    for n in _numbers_in(comment):
        if n < 10 and float(n).is_integer():   # «2 смены», «3 блюда» — мелкие счётные слова
            continue
        if not any(abs(n - k) <= max(0.051, abs(k) * 0.005) for k in known):
            return False
    return True


# ------------------------------------------------------------------ движок
class QuickAnswers:
    def __init__(self, client: Any, iiko: Any, org: OrgConfig, model: str | None = None):
        self.client = client
        self.iiko = iiko
        self.org = org
        self.model = model or os.getenv("CLAUDE_FAST_MODEL", "claude-haiku-5-5")
        self.enabled = os.getenv("QUICK_ANSWERS", "true").lower() not in ("0", "false", "no")
        self.comments = os.getenv("QUICK_COMMENTS", "true").lower() not in ("0", "false", "no")
        self._cache: dict[tuple, tuple[float, QuickResult, Any]] = {}

    def _thinking(self) -> dict:
        """Haiku можно без размышлений (дешевле). Opus 5.5 и Sonnet 5.5 так не умеют — им только низкая глубина."""
        return {"thinking": {"type": "disabled"}} if self.model.startswith("claude-haiku") else {}

    # ---------- понимание вопроса
    async def route(self, question: str, prev: Route | None, today: date) -> tuple[Route | None, float]:
        q = re.sub(r"^\(голосовое сообщение, расшифровка\)\s*", "", question).strip()
        prev_txt = ""
        if prev:
            prev_txt = (f"Только что показан отчёт {prev.intent} за {prev.d1}—{prev.d2}, рестораны: "
                        f"{', '.join(prev.deps)}.")
        system = ROUTER_SYSTEM.format(
            intents="\n".join(f"- {k}: {v}" for k, v in INTENTS.items()), today=today.isoformat(),
            weekday=WEEKDAYS[today.weekday()], restaurant=self.org.restaurant or "—",
            chain=", ".join(self.org.chain_departments) or "—",
            deps=", ".join(self.org.allowed_departments or self.org.chain_departments) or "—", prev=prev_txt)
        resp = await self.client.messages.create(
            model=self.model, max_tokens=300, system=system,
            messages=[{"role": "user", "content": q[:1000]}],
            **self._thinking(),
            output_config={"effort": "low", "format": {"type": "json_schema", "schema": ROUTER_SCHEMA}},
        )
        cost = cost_usd(getattr(resp, "model", self.model) or self.model, getattr(resp, "usage", None))
        text = next((b.text for b in resp.content if getattr(b, "type", "") == "text"), "")
        try:
            r = json.loads(text)
            d1, d2 = date.fromisoformat(r["date_from"]), date.fromisoformat(r["date_to"])
        except (ValueError, KeyError, TypeError):
            return None, cost
        if r.get("intent") not in INTENTS or r["intent"] == "other":
            return None, cost
        if d1 > d2 or d2 > today or (d2 - d1).days > 366:
            return None, cost
        if r["intent"] in ("stock", "on_shift"):
            d1 = d2 = today
        if r["scope"] == "chain":
            deps = list(self.org.chain_departments)
        elif r["scope"] == "list":
            deps = [x for x in r.get("restaurants") or [] if x]
        else:
            deps = [self.org.restaurant] if self.org.restaurant else []
        try:
            deps = resolve_departments(ToolContext(iiko=None, org=self.org), deps)
        except Exception:
            return None, cost       # нет доступа к названному ресторану — пусть ответит ассистент
        return Route(r["intent"], d1, d2, deps), cost

    # ---------- готовый ответ
    async def answer(self, route: Route, today: date | None = None, comment: bool = True) -> QuickResult:
        today = today or date.today()
        live = route.d2 >= today or route.intent in ("stock", "on_shift")
        key = (route.intent, route.d1, route.d2, tuple(route.deps), comment)
        hit = self._cache.get(key)
        if hit and hit[0] > time.monotonic():
            res = hit[1]
            return QuickResult(res.text, list(res.runs), list(res.attachments), 0.0, route)
        ctx = ToolContext(iiko=self.iiko, org=self.org, store=ResultStore())
        builder = getattr(self, f"_{route.intent}")
        title, body, facts = await builder(ctx, route, today)
        cost = 0.0
        text = f"{title}\n\n{body}".strip()
        if comment and self.comments and facts:
            c, cost = await self._comment(title, facts)
            if c:
                text += f"\n\n💬 {c}"
        if live:
            text += f"\n\nДанные на {datetime.now():%H:%M}."
        res = QuickResult(text, ctx.runs, ctx.attachments, cost, route)
        self._cache[key] = (time.monotonic() + (60 if live else 600), res, None)
        if len(self._cache) > 500:
            now = time.monotonic()
            self._cache = {k: v for k, v in self._cache.items() if v[0] > now}
        return res

    async def _comment(self, title: str, facts: dict) -> tuple[str, float]:
        try:
            resp = await self.client.messages.create(
                model=self.model, max_tokens=400, system=COMMENT_SYSTEM,
                messages=[{"role": "user", "content": f"{title}\n{json.dumps(facts, ensure_ascii=False)}"}],
                **self._thinking(), output_config={"effort": "low"},
            )
        except Exception as e:
            log.warning("комментарий не получен: %s", e)
            return "", 0.0
        cost = cost_usd(getattr(resp, "model", self.model) or self.model, getattr(resp, "usage", None))
        text = " ".join(b.text for b in resp.content if getattr(b, "type", "") == "text").strip()
        text = re.sub(r"[*_#`]", "", text)
        if not text or getattr(resp, "stop_reason", "") == "refusal":
            return "", cost
        if not comment_is_grounded(text, facts):
            log.warning("комментарий отброшен: число не из отчёта: %s", text)
            return "", cost
        return text, cost

    # ---------- общие куски
    def _cur(self) -> str:
        return self.org.currency

    def _scope(self, deps: list[str]) -> str:
        if deps and set(deps) == set(self.org.chain_departments) and len(deps) > 1:
            return self.org.chain_name or "Вся сеть"
        return ", ".join(deps) if deps else "Все рестораны"

    def _head(self, icon: str, what: str, r: Route, today: date) -> str:
        return f"{icon} {what} · {self._scope(r.deps)}\n{period_name(r.d1, r.d2, today)}"

    def _args(self, r: Route, d1: date | None = None, d2: date | None = None, **kw: Any) -> dict:
        return {"date_from": (d1 or r.d1).isoformat(), "date_to": (d2 or r.d2).isoformat(),
                "departments": list(r.deps), **kw}

    async def _totals(self, ctx: ToolContext, r: Route, today: date) -> tuple[str, dict]:
        cur = self._cur()
        now = await call_tool(ctx, "sales_summary", self._args(r, compare_previous=False))
        t = now["итого"]
        lines = [f"Выручка: {money(t.get('выручка_со_скидкой'), cur)}"]
        facts: dict[str, Any] = {"выручка": t.get("выручка_со_скидкой"), "чеков": t.get("чеков"),
                                 "средний_чек": t.get("средний_чек"), "гостей": t.get("гостей"),
                                 "фудкост_%": t.get("фудкост_%"), "скидки": t.get("скидки")}
        p = None
        if not (r.d1 == r.d2 == today):        # сегодняшний день ещё идёт — с полным днём не сравниваем
            c1, c2 = compare_range(r.d1, r.d2)
            prev = await call_tool(ctx, "sales_summary", self._args(r, c1, c2, compare_previous=False))
            p = prev["итого"]
            facts["сравнение_с"] = period_name(c1, c2, today)
            facts["прошлый_период"] = {k: p.get(v) for k, v in (("выручка", "выручка_со_скидкой"), ("чеков", "чеков"),
                                                                ("средний_чек", "средний_чек"), ("гостей", "гостей"),
                                                                ("фудкост_%", "фудкост_%"))}
            if p.get("выручка_со_скидкой"):
                facts["изменение_выручки_%"] = round((t["выручка_со_скидкой"] - p["выручка_со_скидкой"])
                                                     / p["выручка_со_скидкой"] * 100, 1)
        g = (lambda k: p.get(k)) if p else (lambda k: None)
        lines[0] += change(t.get("выручка_со_скидкой"), g("выручка_со_скидкой"))
        lines += [f"Чеков: {num(t.get('чеков'))}{change(t.get('чеков'), g('чеков'))}",
                  f"Средний чек: {money(t.get('средний_чек'), cur)}{change(t.get('средний_чек'), g('средний_чек'))}"]
        if t.get("гостей") is not None:
            lines.append(f"Гостей: {num(t.get('гостей'))}{change(t.get('гостей'), g('гостей'))}")
        if t.get("фудкост_%") is not None:
            lines.append(f"Фудкост: {pct(t.get('фудкост_%'))}{change(t.get('фудкост_%'), g('фудкост_%'), points=True)}")
        if t.get("скидки"):
            lines.append(f"Скидки: {money(t.get('скидки'), cur)}")
        if p is not None:
            c1, c2 = compare_range(r.d1, r.d2)
            note = " (сегодня — неполный день)" if r.d2 >= today else ""
            lines.append(f"\nСравнение: с {period_name(c1, c2, today)}{note}")
        if len(now.get("по_подразделениям") or []) > 1:
            lines.append("\nПо ресторанам:")
            for row in sorted(now["по_подразделениям"], key=lambda x: -(x.get("выручка_со_скидкой") or 0)):
                lines.append(f"• {row['подразделение']} — {money(row.get('выручка_со_скидкой'), cur)}, "
                             f"{num(row.get('чеков'))} чеков, ср. чек {money(row.get('средний_чек'), cur)}")
            facts["по_ресторанам"] = {row["подразделение"]: row.get("выручка_со_скидкой") for row in now["по_подразделениям"]}
        return "\n".join(lines), facts

    async def _top_dishes(self, ctx: ToolContext, r: Route, n: int) -> tuple[str, list]:
        d = await call_tool(ctx, "sales_breakdown", self._args(r, group_by="dish", sort_by="revenue"))
        rows = (d.get("строки") or [])[:n]
        cur = self._cur()
        lines = [f"{i}. {x['dish']} — {money(x.get('выручка_со_скидкой'), cur)} · {num(x.get('блюд_шт'))} шт"
                 for i, x in enumerate(rows, 1)]
        return "\n".join(lines), [{"блюдо": x["dish"], "выручка": x.get("выручка_со_скидкой"),
                                   "шт": x.get("блюд_шт")} for x in rows]

    async def _waiters_block(self, ctx: ToolContext, r: Route, n: int) -> tuple[str, list]:
        d = await call_tool(ctx, "waiter_performance", self._args(r))
        rows = sorted(d.get("официанты") or [], key=lambda x: -(x.get("выручка_со_скидкой") or 0))[:n]
        cur = self._cur()
        lines = []
        for i, x in enumerate(rows, 1):
            up = x.get("допродажи_доля_выручки_%")
            lines.append(f"{i}. {x['официант']} — {money(x.get('выручка_со_скидкой'), cur)}, {num(x.get('чеков'))} чеков, "
                         f"ср. чек {money(x.get('средний_чек'), cur)}" + (f", допродажи {pct(up)}" if up is not None else ""))
        return "\n".join(lines), [{"официант": x["официант"], "выручка": x.get("выручка_со_скидкой"),
                                   "средний_чек": x.get("средний_чек"),
                                   "допродажи_%": x.get("допродажи_доля_выручки_%")} for x in rows]

    async def _attention(self, ctx: ToolContext, r: Route) -> tuple[list[str], dict]:
        cur, out, facts = self._cur(), [], {}
        try:
            cash = await call_tool(ctx, "cash_shifts", self._args(r))
            bad = cash.get("смены_с_расхождением") or []
            if bad:
                s = sum(x.get("расхождение") or 0 for x in bad)
                out.append(f"• Расхождения в кассе: {plural(len(bad), 'смена', 'смены', 'смен')}, итого {money(s, cur)}")
                facts["расхождения_смен"], facts["расхождения_сумма"] = len(bad), round(s, 2)
            unacc = [x for x in cash.get("смены") or [] if x.get("статус") == "UNACCEPTED"]
            if unacc:
                out.append(f"• Не приняты кассовые смены: {len(unacc)}")
                facts["непринятых_смен"] = len(unacc)
        except Exception as e:
            log.info("касса недоступна: %s", e)
        try:
            dl = await call_tool(ctx, "deleted_items", self._args(r))
            if dl.get("итого_сумма"):
                out.append(f"• Удаления после заказа: {money(dl['итого_сумма'], cur)} ({num(dl.get('итого_шт'))} поз.)")
                facts["удалено_на_сумму"] = dl["итого_сумма"]
        except Exception as e:
            log.info("удаления недоступны: %s", e)
        try:
            st = await call_tool(ctx, "store_balances", {"departments": list(r.deps), "only_negative": True})
            neg = st.get("остатки") or []
            if neg:
                out.append(f"• Минус на складе сейчас: {plural(len(neg), 'позиция', 'позиции', 'позиций')} — "
                           + ", ".join(x.get("товар", "") for x in neg[:3]) + ("…" if len(neg) > 3 else ""))
                facts["минусовых_остатков"] = len(neg)
        except Exception as e:
            log.info("остатки недоступны: %s", e)
        return out, facts

    # ---------- отчёты
    async def _report(self, ctx: ToolContext, r: Route, today: date):
        totals, facts = await self._totals(ctx, r, today)
        dishes, fd = await self._top_dishes(ctx, r, 5)
        waiters, fw = await self._waiters_block(ctx, r, 5)
        att, fa = await self._attention(ctx, r)
        parts = [totals, "🍽 Топ-5 блюд:\n" + (dishes or "нет продаж"), "👤 Официанты:\n" + (waiters or "нет данных")]
        parts.append("⚠️ Требует внимания:\n" + "\n".join(att) if att else "✅ Касса, удаления и склад — без замечаний")
        if (r.d2 - r.d1).days >= 2:
            await self._day_chart(ctx, r)
        facts.update({"топ_блюда": fd, "официанты": fw, **fa})
        return self._head("📊", "Отчёт", r, today), "\n\n".join(parts), facts

    async def _day_chart(self, ctx: ToolContext, r: Route) -> None:
        from .outputs import render_chart
        try:
            d = await call_tool(ctx, "sales_breakdown", self._args(r, group_by="day", sort_by="revenue"))
            rows = sorted(d.get("строки") or [], key=lambda x: str(x.get("day")))
            png = render_chart(rows, "day", ["выручка_со_скидкой"], title=f"Выручка по дням, {self._cur()}", kind="bar")
            ctx.attachments.append(Attachment("photo", png, f"Выручка по дням · {self._scope(r.deps)}"))
        except Exception as e:
            log.info("график не построен: %s", e)

    async def _summary(self, ctx: ToolContext, r: Route, today: date):
        totals, facts = await self._totals(ctx, r, today)
        return self._head("💰", "Выручка", r, today), totals, facts

    async def _dishes(self, ctx: ToolContext, r: Route, today: date):
        text, rows = await self._top_dishes(ctx, r, 10)
        return self._head("🍽", "Топ блюд", r, today), text or "Продаж нет.", {"топ_блюда": rows}

    async def _groups(self, ctx: ToolContext, r: Route, today: date):
        d = await call_tool(ctx, "sales_breakdown", self._args(r, group_by="dish_group", sort_by="revenue"))
        rows = d.get("строки") or []
        cur = self._cur()
        text = "\n".join(f"• {x['dish_group']} — {money(x.get('выручка_со_скидкой'), cur)} ({pct(x.get('доля_выручки_%'))})"
                         for x in rows)
        return (self._head("📂", "Группы блюд", r, today), text or "Продаж нет.",
                {"группы": {x["dish_group"]: x.get("доля_выручки_%") for x in rows}})

    async def _waiters(self, ctx: ToolContext, r: Route, today: date):
        text, rows = await self._waiters_block(ctx, r, 15)
        return self._head("👤", "Официанты", r, today), text or "Нет данных.", {"официанты": rows}

    async def _hours(self, ctx: ToolContext, r: Route, today: date):
        d = await call_tool(ctx, "sales_breakdown", self._args(r, group_by="hour", sort_by="revenue"))
        rows = sorted(d.get("строки") or [], key=lambda x: int(x.get("hour") or 0))
        if not rows:
            return self._head("🕐", "По часам", r, today), "Продаж нет.", {}
        cur, top = self._cur(), max(rows, key=lambda x: x.get("выручка_со_скидкой") or 0)
        mx = top.get("выручка_со_скидкой") or 1
        lines = [f"{int(x['hour']):02d}:00  {'▇' * max(1, round((x.get('выручка_со_скидкой') or 0) / mx * 12))} "
                 f"{money(x.get('выручка_со_скидкой'), cur)}" for x in rows]
        lines.append(f"\nПик: {int(top['hour']):02d}:00 — {money(mx, cur)}")
        return (self._head("🕐", "Выручка по часам", r, today), "\n".join(lines),
                {"пик_час": int(top["hour"]), "пик_выручка": mx})

    async def _cash(self, ctx: ToolContext, r: Route, today: date):
        d = await call_tool(ctx, "cash_shifts", self._args(r))
        t, cur = d.get("итого") or {}, self._cur()
        lines = [f"Смен: {num(t.get('смен'))}", f"Наличные: {money(t.get('наличные'), cur)}",
                 f"Карты: {money(t.get('карты'), cur)}", f"Расхождение итого: {money(t.get('расхождение'), cur)}"]
        bad = d.get("смены_с_расхождением") or []
        if bad:
            lines.append("\nСмены с расхождением:")
            lines += [f"• №{x.get('смена_№')} от {str(x.get('открыта', ''))[:10]} — {money(x.get('расхождение'), cur)}, "
                      f"кассир {x.get('кассир') or '—'}" for x in bad[:10]]
        unacc = [x for x in d.get("смены") or [] if x.get("статус") == "UNACCEPTED"]
        if unacc:
            lines.append(f"\nНе приняты: {plural(len(unacc), 'смена', 'смены', 'смен')}")
        return (self._head("💵", "Касса", r, today), "\n".join(lines),
                {"итого": t, "смен_с_расхождением": len(bad), "непринятых": len(unacc)})

    async def _stock(self, ctx: ToolContext, r: Route, today: date):
        d = await call_tool(ctx, "store_balances", {"departments": list(r.deps), "only_negative": True})
        neg, cur = d.get("остатки") or [], self._cur()
        if not neg:
            body = "Минусовых остатков нет."
        else:
            body = "Минусовые остатки:\n" + "\n".join(
                f"• {x.get('товар')} ({x.get('склад')}): {x.get('остаток')}" for x in neg[:20])
        return (self._head("📦", "Склад", r, today), body + "\n\nПолные остатки — в приложении, раздел «Склад».",
                {"минусовых": len(neg)})

    async def _deleted(self, ctx: ToolContext, r: Route, today: date):
        d = await call_tool(ctx, "deleted_items", self._args(r))
        cur, rows = self._cur(), d.get("строки") or []
        kind = {"DELETED_WITH_WRITEOFF": "со списанием", "DELETED_WITHOUT_WRITEOFF": "без списания"}
        body = f"Удалено на {money(d.get('итого_сумма'), cur)}, {num(d.get('итого_шт'))} поз."
        if rows:
            body += "\n\nКто удалял:\n" + "\n".join(
                f"• {x.get('waiter') or '—'} — {money(x.get('сумма'), cur)}, {num(x.get('шт'))} шт "
                f"({kind.get(x.get('тип_удаления'), x.get('тип_удаления'))})" for x in rows[:10])
        return self._head("🗑", "Удаления", r, today), body, {"итого": d.get("итого_сумма"), "шт": d.get("итого_шт")}

    async def _on_shift(self, ctx: ToolContext, r: Route, today: date):
        d = await call_tool(ctx, "employee_attendance", self._args(r))
        rows = [x for x in d.get("явки") or [] if "на смене" in str(x.get("конец", ""))]
        body = ("\n".join(f"• {x.get('сотрудник')} — {x.get('должность') or ''}, с {str(x.get('начало', ''))[11:16]}"
                          for x in rows) if rows else "Сейчас открытых смен нет.")
        return self._head("🧑‍🍳", f"На смене: {len(rows)}", r, today), body, {}
