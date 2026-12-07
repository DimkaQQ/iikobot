"""Склейка сообщений: несколько сообщений и голосовых подряд — один вопрос.

Люди пишут по-разному: «выручка», через секунду «за вчера», потом голосовое «и сравни с прошлой неделей».
Inbox ждёт паузу MESSAGE_MERGE_SECONDS (по умолчанию 1,5 с) после последнего сообщения и отдаёт всё
одним вопросом. Сообщения, пришедшие, пока бот отвечает, не теряются: они ждут и уходят следующим вопросом.
Порядок сохраняется, даже если голосовое расшифровывается дольше, чем приходит следующий текст.
"""
from __future__ import annotations

import asyncio
import logging
import os
from typing import Any, Awaitable, Callable

log = logging.getLogger(__name__)
MAX_WAIT = 180.0     # дольше не ждём зависшую расшифровку голосового


def join_messages(texts: list[str]) -> str:
    texts = [t.strip() for t in texts if t and t.strip()]
    if len(texts) <= 1:
        return texts[0] if texts else ""
    return ("Пользователь отправил несколько сообщений подряд — это один вопрос, ответь на всё вместе:\n"
            + "\n".join(f"{i}) {t}" for i, t in enumerate(texts, 1)))


class Inbox:
    def __init__(self, handler: Callable[[Any, str], Awaitable[None]], wait: float | None = None):
        self.handler = handler     # handler(chat, объединённый текст)
        self.wait = float(os.getenv("MESSAGE_MERGE_SECONDS", "1.5")) if wait is None else wait
        self._items: dict[Any, list[asyncio.Future]] = {}
        self._seq: dict[Any, int] = {}
        self._workers: dict[Any, asyncio.Task] = {}

    def busy(self, chat: Any) -> bool:
        return chat in self._workers

    def add(self, chat: Any, text: str) -> None:
        """Готовый текст."""
        f = self.reserve(chat)
        f.set_result(text)

    def reserve(self, chat: Any) -> asyncio.Future:
        """Место в очереди под сообщение, текст которого будет позже (голосовое расшифровывается).
        Результат — текст или None (не разобрали)."""
        f = asyncio.get_running_loop().create_future()
        self._items.setdefault(chat, []).append(f)
        self._seq[chat] = self._seq.get(chat, 0) + 1
        if chat not in self._workers:
            self._workers[chat] = asyncio.create_task(self._work(chat))
        return f

    async def _work(self, chat: Any) -> None:
        try:
            while self._items.get(chat):
                waited = 0.0
                while True:                       # ждём паузу после последнего сообщения
                    n = self._seq[chat]
                    await asyncio.sleep(self.wait)
                    waited += self.wait
                    if self._seq[chat] == n and (all(f.done() for f in self._items[chat]) or waited > MAX_WAIT):
                        break
                items, self._items[chat] = self._items[chat], []
                texts = [f.result() for f in items if f.done() and not f.cancelled() and f.exception() is None]
                question = join_messages([t for t in texts if t])
                if question:
                    try:
                        await self.handler(chat, question)
                    except Exception:
                        log.exception("ответ на сообщения чата %s", chat)
        finally:
            self._workers.pop(chat, None)
            self._items.pop(chat, None)
