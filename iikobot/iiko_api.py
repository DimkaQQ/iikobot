"""Все методы iikoServer API из официальной документации (ru.iiko.help → API Documentation → iikoServer API).

Каталог iiko_api_catalog.json собран из документации: метод, путь, назначение, параметры, ссылка на статью.
Модель может вызвать любой метод из каталога — и только из каталога (выдуманный путь не пройдёт).

Методы, меняющие данные в iiko (write=true), выполняются только если:
  • IIKO_ALLOW_WRITE=true в .env, и
  • пользователь подтвердил конкретное действие кнопкой в Telegram.
"""
from __future__ import annotations

import html
import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx

log = logging.getLogger(__name__)

CATALOG: list[dict[str, Any]] = json.loads(
    (Path(__file__).with_name("iiko_api_catalog.json")).read_text(encoding="utf-8"))
BY_ID: dict[str, dict[str, Any]] = {e["id"]: e for e in CATALOG}

DOCS_HELPER = "https://ru.iiko.help/helper/articles/api-documentations/{aid}/"


SYNONYMS = {
    "явк": "attendance", "явок": "attendance", "табел": "attendance", "смен": "schedule cashshifts",
    "касс": "cashshifts", "сотрудн": "employees", "персонал": "employees", "должност": "roles",
    "оклад": "salary", "зарплат": "salary payrolls", "ведомост": "payrolls", "бригад": "waiterTeams",
    "списан": "writeoff", "накладн": "invoice", "приход": "incomingInvoice", "расход": "outgoingInvoice",
    "возврат": "returnedInvoice", "перемещ": "internalTransfer", "инвентар": "inventory",
    "прайс": "pricelist", "поставщ": "suppliers", "остат": "balance", "склад": "stores storeOperations",
    "техкарт": "assemblyCharts", "технолог": "assemblyCharts", "рецепт": "assemblyCharts",
    "приказ": "menuChange", "цен": "price priceCategories", "номенклат": "products", "блюд": "products",
    "товар": "products", "групп": "group", "категор": "category", "изъят": "payOut", "внесен": "payInOut",
    "событ": "events", "удален": "events", "доставк": "delivery", "курьер": "couriers", "выручк": "sales",
    "olap": "olap", "отчет": "reports", "отчёт": "reports", "подразделен": "departments", "ресторан": "departments",
    "терминал": "terminals", "лиценз": "licence", "счет": "accounts", "счёт": "accounts", "меню": "quickLabels menuChange",
    "шкал": "productScales", "размер": "productScales", "картин": "images", "изображен": "images",
    "расписан": "schedule periodSchedules", "доступност": "availability", "егаис": "egais", "edi": "edi",
}


def search(query: str, include_write: bool = True, limit: int = 25) -> list[dict[str, Any]]:
    words = [w for w in re.split(r"[^\wё]+", query.lower()) if len(w) > 2]
    terms: list[tuple[str, int]] = []
    for w in words:
        terms.append((w[:max(3, len(w) - 2)], 3))
        for k, v in SYNONYMS.items():
            if w.startswith(k) or k.startswith(w[:max(3, len(w) - 2)]):
                terms += [(x.lower(), 4) for x in v.split()]
    scored = []
    for e in CATALOG:
        if e["write"] and not include_write:
            continue
        title, path = e["title"].lower(), e["path"].lower()
        params = " ".join(e["params"]).lower()
        score = sum(wgt * (2 * title.count(t) + 2 * path.count(t) + params.count(t)) for t, wgt in terms) if terms else 1
        if score:
            scored.append((score - (3 if e["write"] else 0), e))
    scored.sort(key=lambda x: -x[0])
    return [short(e) for _, e in scored[:limit]]


def short(e: dict[str, Any]) -> dict[str, Any]:
    out = {"endpoint_id": e["id"], "method": e["method"], "path": e["path"], "что_делает": e["title"],
           "меняет_данные": e["write"]}
    if e.get("since"):
        out["версия_iiko_от"] = e["since"]
    if e["params"]:
        out["параметры"] = e["params"]
    if e.get("query_hint"):
        out["пример_query"] = e["query_hint"]
    if e.get("body"):
        out["есть_тело_запроса"] = True
    return out


def path_placeholders(path: str) -> list[str]:
    return re.findall(r"\{([^}]+)\}", path)


def build_path(e: dict[str, Any], path_params: dict[str, Any]) -> str:
    path = e["path"]
    for name in path_placeholders(path):
        if name not in path_params or str(path_params[name]).strip() == "":
            raise ValueError(f"Нужен параметр пути {name} (путь {e['path']})")
        val = str(path_params[name])
        # только id/коды: иначе «?», «#», «%2F» или «..» дописали бы свой путь или параметры к запросу
        if ".." in val or not re.fullmatch(r"[\w.:\-]{1,100}", val):
            raise ValueError(f"Недопустимое значение {name}")
        path = path.replace("{" + name + "}", val)
    return path


_docs_cache: dict[str, tuple[float, str]] = {}


async def fetch_docs(endpoint: dict[str, Any], max_chars: int = 14000) -> str:
    """Живой текст статьи документации iiko для метода (с кэшем на сутки), с фокусом на нужном методе."""
    aid = endpoint["doc"].rsplit("/", 1)[-1]
    now = time.time()
    if aid in _docs_cache and now - _docs_cache[aid][0] < 86400:
        text = _docs_cache[aid][1]
    else:
        body = {"curUrl": f"https://ru.iiko.help/articles/#!api-documentations/{aid}",
                "articleChangedFromTabName": None, "articleChangedRefEntityId": None}
        async with httpx.AsyncClient(timeout=30) as http:
            r = await http.post(DOCS_HELPER.format(aid=aid), json=body,
                                headers={"X-Requested-With": "XMLHttpRequest"})
        r.raise_for_status()
        h = json.loads(r.content.decode("utf-8-sig")).get("viewFrameHtml") or ""
        h = re.sub(r"<script.*?</script>|<style.*?</style>", "", h, flags=re.S)
        h = re.sub(r"<(br|/p|/div|/tr|/h\d|/li|/pre)[^>]*>", "\n", h)
        h = re.sub(r"</t[dh]>", " | ", h)
        text = html.unescape(re.sub(r"<[^>]+>", "", h))
        text = re.sub(r"\n\s*\n+", "\n\n", re.sub(r"[ \t]+", " ", text)).strip()
        _docs_cache[aid] = (now, text)
    # Ищем место, где описан именно этот метод.
    tail = endpoint["path"].rstrip("/").split("/")[-1].strip("{}")
    pos = -1
    for needle in (endpoint["path"].split("{")[0].rstrip("/"), tail):
        pos = text.find(needle) if needle else -1
        if pos >= 0:
            break
    start = max(0, pos - 1500) if pos >= 0 else 0
    chunk = text[start:start + max_chars]
    return chunk + ("\n…[дальше — в полной статье]" if len(text) > start + max_chars else "")


# ---------------------------------------------------------------- подтверждение записи

@dataclass
class PendingAction:
    action_id: str
    endpoint_id: str
    method: str
    path: str
    query: list[tuple[str, str]]
    body: Any
    body_format: str
    description: str
    created: float = field(default_factory=time.time)
    chat_id: int | None = None

    def summary(self) -> str:
        e = BY_ID.get(self.endpoint_id, {})
        body = json.dumps(self.body, ensure_ascii=False)[:700] if not isinstance(self.body, str) else self.body[:700]
        q = "&".join(f"{k}={v}" for k, v in self.query)
        return (f"⚠️ Изменение данных в iiko ({self.action_id})\n"
                f"{self.description}\n\n"
                f"Метод: {e.get('title', '')}\n{self.method} {self.path}{'?' + q if q else ''}"
                + (f"\nДанные: {body}" if self.body is not None else ""))


class WriteGuard:
    TTL = 15 * 60

    def __init__(self) -> None:
        self.enabled = os.getenv("IIKO_ALLOW_WRITE", "false").lower() in ("1", "true", "yes")
        self.writers = {int(x) for x in os.getenv("IIKO_WRITE_USERS", "").replace(" ", "").split(",") if x}
        self.pending: dict[str, PendingAction] = {}
        self._n = 0

    def can_confirm(self, user_id: int, allowed_users: set[int]) -> bool:
        return user_id in (self.writers or allowed_users)

    def add(self, **kw: Any) -> PendingAction:
        self._n += 1
        a = PendingAction(action_id=f"A{self._n}", **kw)
        self.pending[a.action_id] = a
        return a

    def pop(self, action_id: str) -> PendingAction | None:
        a = self.pending.pop(action_id, None)
        if a and time.time() - a.created > self.TTL:
            return None
        return a


def audit(user_id: int | None, action: PendingAction, status: str, detail: str = "") -> None:
    Path("logs").mkdir(exist_ok=True)
    with open("logs/iiko_writes.log", "a", encoding="utf-8") as f:
        f.write(json.dumps({"time": datetime.now().isoformat(timespec="seconds"), "user": user_id,
                            "action": action.action_id, "method": action.method, "path": action.path,
                            "query": action.query, "body": action.body, "description": action.description,
                            "status": status, "detail": detail[:500]}, ensure_ascii=False, default=str) + "\n")
