"""Общие для Telegram-бота и веб-приложения части: один клиент iiko, ассистент, распознавание речи,
разговоры и подтверждение изменений в iiko. Бот и веб работают на одних и тех же данных и правилах."""
from __future__ import annotations

import asyncio
import io
import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from .assistant import Answer, Assistant, Conversation
from .config import Settings, make_iiko_client
from .iiko_api import PendingAction, WriteGuard, audit
from .outputs import SheetsExporter, find_table, result_tables
from .speech import Transcriber

log = logging.getLogger("iikobot")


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
        self.conversations: dict[Any, Conversation] = {}
        self.locks: dict[Any, asyncio.Lock] = {}

    def conversation(self, key: Any) -> Conversation:
        return self.conversations.setdefault(key, Conversation())

    def lock(self, key: Any) -> asyncio.Lock:
        return self.locks.setdefault(key, asyncio.Lock())

    async def ask(self, key: Any, question: str) -> Answer:
        conv = self.conversation(key)
        try:
            return await self.assistant.ask(conv, question)
        except Exception as e:
            log.exception("ошибка при ответе")
            conv.reset()
            return Answer(f"Не получилось ответить: {type(e).__name__}: {e}", [])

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
        await self.iiko.close()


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
