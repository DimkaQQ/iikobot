"""Журнал вопросов, которые бот, скорее всего, понял неправильно — чтобы дописать их в справочник и проверку.

Пишется в logs/router_feedback.jsonl, когда человек:
- cancel   — нажал «❌ Отмена» под «Понял так»;
- replaced — не нажал кнопку, а сразу написал вопрос заново;
- clarify  — бот не понял и переспросил (записывается вместе с ответом человека).
Посмотреть: /misunderstood в Telegram (администратор) или python -m iikobot.feedback.
"""
from __future__ import annotations

import json
import logging
import time
from datetime import datetime
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

KINDS = {"cancel": "❌ отменил", "replaced": "↪️ переписал", "clarify": "🤔 бот переспросил"}


class FeedbackLog:
    def __init__(self, path: str | Path = "logs/router_feedback.jsonl"):
        self.path = Path(path)

    def record(self, kind: str, user: Any, question: str, understood: list[str], then: str = "") -> None:
        row = {"ts": int(time.time()), "kind": kind, "user": str(user), "question": question[:1000],
               "understood": understood, "then": then[:1000]}
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
        except OSError as e:
            log.warning("журнал непонятых вопросов не записан: %s", e)

    def rows(self, days: int = 30) -> list[dict]:
        since = time.time() - days * 86400
        out = []
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines() if self.path.exists() else []
        except OSError:
            return []
        for line in lines:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if r.get("ts", 0) >= since:
                out.append(r)
        return out

    def summary(self, days: int = 30, limit: int = 30) -> str:
        rows = self.rows(days)
        if not rows:
            return f"За {days} дней непонятых вопросов нет."
        counts = {k: sum(1 for r in rows if r["kind"] == k) for k in KINDS}
        head = (f"Вопросы, которые бот, возможно, понял не так — за {days} дней: {len(rows)}\n"
                + ", ".join(f"{KINDS[k]}: {n}" for k, n in counts.items() if n))
        items = []
        for r in rows[-limit:]:
            when = datetime.fromtimestamp(r["ts"]).strftime("%d.%m %H:%M")
            s = f"{when} {KINDS.get(r['kind'], r['kind'])}\n«{r['question']}»"
            if r.get("understood"):
                s += "\nпонял: " + "; ".join(r["understood"])
            if r.get("then"):
                s += f"\nпотом: «{r['then']}»"
            items.append(s)
        return head + "\n\n" + "\n\n".join(items)


if __name__ == "__main__":
    import sys
    print(FeedbackLog().summary(days=int(sys.argv[1]) if len(sys.argv) > 1 else 30, limit=1000))
