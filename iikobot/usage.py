"""Учёт расходов на ИИ: сколько стоит каждый ответ и каждый пользователь, дневной лимит сложных вопросов.

Цены — с сайта Anthropic за 1 млн токенов, в долларах. Это оценка: точная сумма — в console.anthropic.com → Usage.
"""
from __future__ import annotations

import json
import logging
import os
import time
from collections import defaultdict
from datetime import date, datetime
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

# вход, выход, чтение из кэша, запись в кэш
PRICES: dict[str, tuple[float, float, float, float]] = {
    "claude-fable-5-2": (8.0, 40.0, 0.20, 10.0),
    "claude-opus-5-5": (4.0, 20.0, 0.20, 5.0),
    "claude-opus-5": (5.0, 25.0, 0.50, 6.25),
    "claude-sonnet-5-5": (2.0, 10.0, 0.10, 2.5),
    "claude-sonnet-5": (2.0, 10.0, 0.20, 2.5),
    "claude-haiku-5-5": (0.10, 0.50, 0.01, 0.125),
}


def price_of(model: str) -> tuple[float, float, float, float]:
    for name, p in PRICES.items():
        if model.startswith(name):
            return p
    return PRICES["claude-opus-5-5"]   # неизвестная модель — считаем по дорогой, чтобы не занижать


def cost_usd(model: str, usage: Any) -> float:
    """Стоимость одного обращения к Claude по полю usage ответа."""
    if usage is None:
        return 0.0
    g = (usage.get if isinstance(usage, dict) else lambda k, d=0: getattr(usage, k, d))
    inp, out, read, write = price_of(model)
    return ((g("input_tokens", 0) or 0) * inp + (g("output_tokens", 0) or 0) * out
            + (g("cache_read_input_tokens", 0) or 0) * read
            + (g("cache_creation_input_tokens", 0) or 0) * write) / 1_000_000


class UsageLog:
    """Пишет каждую трату в logs/usage.jsonl и считает дневные лимиты в памяти."""

    def __init__(self, path: str | Path = "logs/usage.jsonl"):
        self.path = Path(path)
        self.daily_limit = int(os.getenv("AI_DAILY_LIMIT", "0") or 0)   # 0 — без лимита
        self._day = date.today()
        self._smart: dict[str, int] = defaultdict(int)   # сложных вопросов за сегодня по пользователям

    def _roll(self) -> None:
        if date.today() != self._day:
            self._day, self._smart = date.today(), defaultdict(int)

    def smart_left(self, user: str) -> int | None:
        """Сколько сложных (дорогих) вопросов осталось сегодня; None — без лимита."""
        self._roll()
        if self.daily_limit <= 0:
            return None
        return max(0, self.daily_limit - self._smart[user])

    def record(self, user: str, kind: str, cost: float, model: str = "", question: str = "") -> None:
        """kind: quick — готовый отчёт, smart — полный ИИ-ассистент."""
        self._roll()
        if kind == "smart":
            self._smart[user] += 1
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as f:
                f.write(json.dumps({"ts": int(time.time()), "user": user, "kind": kind, "cost": round(cost, 6),
                                    "model": model, "q": question[:120]}, ensure_ascii=False) + "\n")
        except OSError as e:
            log.warning("не записать usage: %s", e)

    def summary(self, days: int = 30) -> str:
        """Сводка расходов для владельца: сегодня и за последние N дней."""
        since = time.time() - days * 86400
        today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        tot = {"today": defaultdict(float), "period": defaultdict(float)}
        cnt = {"today": defaultdict(int), "period": defaultdict(int)}
        users: dict[str, float] = defaultdict(float)
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines() if self.path.exists() else []
        except OSError:
            lines = []
        for line in lines:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if r["ts"] < since:
                continue
            for bucket in (["period", "today"] if r["ts"] >= today else ["period"]):
                tot[bucket][r["kind"]] += r["cost"]
                cnt[bucket][r["kind"]] += 1
            users[str(r["user"])] += r["cost"]

        def block(b: str, title: str) -> str:
            q, s = cnt[b]["quick"], cnt[b]["smart"]
            money = tot[b]["quick"] + tot[b]["smart"]
            avg = money / (q + s) if q + s else 0
            return (f"{title}: ${money:.2f} за {q + s} ответов (≈${avg:.3f} за ответ)\n"
                    f"   готовые отчёты: {q} — ${tot[b]['quick']:.2f}\n"
                    f"   сложные вопросы (ИИ): {s} — ${tot[b]['smart']:.2f}")

        top = sorted(users.items(), key=lambda x: -x[1])[:10]
        out = [block("today", "Сегодня"), block("period", f"За {days} дней")]
        if top:
            out.append("Больше всего тратят:\n" + "\n".join(f"   {u}: ${c:.2f}" for u, c in top))
        limit = f"{self.daily_limit} в день на человека" if self.daily_limit > 0 else "без лимита"
        out.append(f"Лимит сложных вопросов: {limit} (AI_DAILY_LIMIT). Суммы — оценка по ценам Anthropic.")
        return "\n\n".join(out)
