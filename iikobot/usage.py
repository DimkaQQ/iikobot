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

    def __init__(self, path: str | Path = "logs/usage.jsonl", daily_limit: int | None = None):
        self.path = Path(path)
        # сложных вопросов в день на человека (по умолчанию 40; 0 — без лимита; меньше 0 — ассистент выключен:
        # так в режиме сервиса работает тариф без ИИ)
        self.daily_limit = int(os.getenv("AI_DAILY_LIMIT", "40") or 0) if daily_limit is None else daily_limit
        # общий потолок трат на ИИ в день, $ (по умолчанию 25; 0 — без потолка): защита счёта от перерасхода
        self.daily_budget = float(os.getenv("AI_DAILY_BUDGET_USD", "25") or 0)
        self._day = date.today()
        self._smart: dict[str, int] = defaultdict(int)   # сложных вопросов за сегодня по пользователям
        self._spent = 0.0                                # потрачено сегодня всеми, $
        self._restore()

    def _restore(self) -> None:
        """После перезапуска лимиты не обнуляются: сегодняшние траты читаем из журнала."""
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines() if self.path.exists() else []
        except OSError:
            return
        start = datetime.combine(date.today(), datetime.min.time()).timestamp()
        for line in lines[-20000:]:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if r.get("ts", 0) >= start:
                self._spent += float(r.get("cost") or 0)
                if r.get("kind") == "smart":
                    self._smart[str(r.get("user"))] += 1

    def _roll(self) -> None:
        if date.today() != self._day:
            self._day, self._smart, self._spent = date.today(), defaultdict(int), 0.0

    def over_budget(self) -> bool:
        self._roll()
        return self.daily_budget > 0 and self._spent >= self.daily_budget

    def smart_left(self, user: str) -> int | None:
        """Сколько сложных (дорогих) вопросов осталось сегодня; None — без лимита."""
        self._roll()
        if self.over_budget() or self.daily_limit < 0:
            return 0
        if self.daily_limit == 0:
            return None
        return max(0, self.daily_limit - self._smart[user])

    def record(self, user: str, kind: str, cost: float, model: str = "", question: str = "") -> None:
        """kind: quick — готовый отчёт, smart — полный ИИ-ассистент."""
        self._roll()
        self._spent += cost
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
        limit = (f"{self.daily_limit} в день на человека" if self.daily_limit > 0
                 else "ассистент не входит в тариф" if self.daily_limit < 0 else "без лимита")
        budget = f"${self.daily_budget:.0f} в день на всех" if self.daily_budget > 0 else "без потолка"
        out.append(f"Лимит сложных вопросов: {limit} (AI_DAILY_LIMIT). Потолок трат: {budget} "
                   f"(AI_DAILY_BUDGET_USD). Суммы — оценка по ценам Anthropic.")
        return "\n\n".join(out)
