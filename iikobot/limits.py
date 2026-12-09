"""Ограничение частоты запросов (веб и бот): защита от перебора, перегрузки и перерасхода на ИИ."""
from __future__ import annotations

import time


class RateLimit:
    """Скользящее окно: не больше n запросов за window секунд на ключ (человек или IP)."""

    def __init__(self, n: int, window: float = 60.0):
        self.n, self.window = n, window
        self.hits: dict[str, list[float]] = {}

    def hit(self, key: str) -> bool:
        now = time.monotonic()
        if len(self.hits) > 20000:          # не даём словарю расти бесконечно
            self.hits = {k: v for k, v in self.hits.items() if v and now - v[-1] < self.window}
        q = [t for t in self.hits.get(key, []) if now - t < self.window]
        if len(q) >= self.n:
            self.hits[key] = q
            return False
        q.append(now)
        self.hits[key] = q
        return True
