"""Цикл «вопрос → Claude выбирает отчёты iiko → код их выполняет → Claude отвечает по результатам»."""
from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field
from datetime import date
from typing import Any

import anthropic

from .config import OrgConfig
from .iiko_client import IikoClient
from .prompts import SYSTEM_PROMPT
from .tools import DATA_TOOLS, TOOLS, Attachment, ResultStore, ToolContext, ToolRun, run_tool

log = logging.getLogger(__name__)

WEEKDAYS = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]
MAX_STEPS = 15          # максимум обращений к Claude на один вопрос
MAX_HISTORY_TURNS = 8   # после стольких вопросов разговор начинается заново (экономия токенов)
BETAS = ["server-side-fallback-2026-07-01"]
# Модели, у которых есть серверная подстраховка при отказе (fallbacks="default"); у Haiku её нет.
FALLBACK_MODELS = ("claude-opus-5-5", "claude-sonnet-5-5", "claude-opus-5", "claude-fable-5")
EFFORTS = ("low", "medium", "high", "xhigh", "max")


@dataclass
class Answer:
    text: str
    runs: list[ToolRun]
    attachments: list[Attachment] = field(default_factory=list)
    links: list[str] = field(default_factory=list)
    actions: list[Any] = field(default_factory=list)   # iiko_api.PendingAction — ждут кнопки «Выполнить»

    def sources_footer(self) -> str:
        """Перечень реально выполненных запросов к iiko — формируется кодом, не моделью."""
        ok = [r for r in self.runs if r.ok and r.name in DATA_TOOLS]
        failed = [r for r in self.runs if not r.ok]
        lines = list(self.links)
        if ok:
            lines.append("📊 Данные из iiko: " + "; ".join(dict.fromkeys(r.summary for r in ok)))
        if failed:
            lines.append("⚠️ Ошибки запросов: " + "; ".join(f"{r.name}: {r.summary[:150]}" for r in failed))
        return "\n".join(lines)


@dataclass
class Conversation:
    messages: list[dict[str, Any]] = field(default_factory=list)
    turns: int = 0
    data_fetched: bool = False
    store: ResultStore = field(default_factory=ResultStore)
    notes: list[str] = field(default_factory=list)  # что произошло между вопросами (подтверждённые действия)

    def reset(self) -> None:
        self.messages.clear()
        self.turns = 0
        self.data_fetched = False


class Assistant:
    def __init__(self, iiko: IikoClient, org: OrgConfig, model: str = "claude-opus-5-5",
                 client: anthropic.AsyncAnthropic | None = None, sheets: Any = None, write_guard: Any = None):
        self.iiko = iiko
        self.sheets = sheets
        self.write_guard = write_guard
        self.org = org
        self.model = model
        self.effort = os.getenv("CLAUDE_EFFORT", "high").strip().lower()
        if self.effort not in EFFORTS:
            self.effort = "high"
        self.client = client or anthropic.AsyncAnthropic()
        self.system = SYSTEM_PROMPT.format(org=org.describe())

    async def ask(self, conv: Conversation, question: str, today: date | None = None) -> Answer:
        if conv.turns >= MAX_HISTORY_TURNS:
            conv.reset()
        today = today or date.today()
        conv.messages.append({
            "role": "user",
            "content": (f"[Сегодня {today.isoformat()}, {WEEKDAYS[today.weekday()]}. Google Таблицы: "
                        f"{'подключены' if self.sheets is not None and self.sheets.configured else 'не подключены'}. "
                        + (f"Запись в iiko: {'включена (с подтверждением)' if self.write_guard is not None and self.write_guard.enabled else 'выключена'}]\n")
                        + "".join(f"[Событие: {n}]\n" for n in conv.notes)
                        + question),
        })
        conv.turns += 1
        conv.notes.clear()
        ctx = ToolContext(iiko=self.iiko, org=self.org, store=conv.store, sheets=self.sheets,
                          write_guard=self.write_guard)

        extra: dict[str, Any] = {}
        if self.model.startswith(FALLBACK_MODELS):
            extra = {"betas": BETAS, "fallbacks": "default"}
        for _ in range(MAX_STEPS):
            resp = await self.client.beta.messages.create(
                model=self.model,
                max_tokens=16000,
                system=self.system,
                tools=TOOLS,
                messages=conv.messages,
                thinking={"type": "adaptive"},
                output_config={"effort": self.effort},
                cache_control={"type": "ephemeral"},
                **extra,
            )
            # История только дополняется (без правок) — так требует сохранённое мышление модели.
            conv.messages.append({"role": "assistant", "content": resp.content})

            if resp.stop_reason == "refusal":
                conv.reset()
                return Answer("Модель отказалась отвечать на этот запрос. Переформулируйте вопрос.", ctx.runs,
                              ctx.attachments, ctx.links, ctx.new_actions)
            if resp.stop_reason == "pause_turn":
                continue
            tool_uses = [b for b in resp.content if b.type == "tool_use"]
            if resp.stop_reason != "tool_use" or not tool_uses:
                text = "\n".join(b.text for b in resp.content if b.type == "text").strip()
                if resp.stop_reason == "max_tokens":
                    text += "\n\n(ответ обрезан по длине)"
                conv.data_fetched |= any(r.ok and r.name in DATA_TOOLS for r in ctx.runs)
                return Answer(self._guard(text, ctx, conv), ctx.runs, ctx.attachments, ctx.links, ctx.new_actions)

            results = []
            for tu in tool_uses:
                log.info("tool %s %s", tu.name, tu.input)
                content, is_error = await run_tool(ctx, tu.name, tu.input if isinstance(tu.input, dict) else {})
                results.append({"type": "tool_result", "tool_use_id": tu.id,
                                "content": content, "is_error": is_error})
            conv.messages.append({"role": "user", "content": results})

        conv.reset()
        return Answer("Не удалось получить ответ за разумное число шагов. Уточните вопрос "
                      "(период, ресторан, показатель).", ctx.runs, ctx.attachments, ctx.links, ctx.new_actions)

    @staticmethod
    def _guard(text: str, ctx: ToolContext, conv: Conversation) -> str:
        """Последняя страховка: цифры в ответе без единого успешного запроса к iiko — помечаем."""
        has_data = conv.data_fetched or any(r.ok and r.name in DATA_TOOLS for r in ctx.runs)
        if not has_data and re.search(r"\d{3,}|\d+[.,]\d+", text):
            text += ("\n\n⚠️ Внимание: для этого ответа данные из iiko не запрашивались — "
                     "цифры выше не подтверждены системой.")
        return text
