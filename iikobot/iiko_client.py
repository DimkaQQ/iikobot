"""Клиент iiko Server API (iikoRMS / iikoChain) — тот же сервер, к которому подключается iikoOffice.

Только чтение. Используются стандартные методы /resto/api:
  auth / logout, corporation/departments, corporation/stores, employees, employees/roles,
  v2/entities/products/list, v2/entities/products/group/list,
  v2/reports/olap/columns, v2/reports/olap, v2/reports/balance/stores.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
import xml.etree.ElementTree as ET
from datetime import date, timedelta
from typing import Any

import httpx

log = logging.getLogger(__name__)


class IikoError(RuntimeError):
    pass


OLAP_ALIASES = {  # поле -> старое/альтернативное имя на некоторых версиях iiko
    "UniqOrderId.OrdersCount": "UniqOrderId",
    "OrderWaiter.Name": "WaiterName",
    "OpenDate.Typed": "OpenDate",
}


def month_chunks(d1: date, d2: date) -> list[tuple[date, date]]:
    """Разбивает период на куски по календарным месяцам."""
    out = []
    cur = d1
    while cur <= d2:
        nxt_month = date(cur.year + (cur.month == 12), cur.month % 12 + 1, 1)
        end = min(d2, nxt_month - timedelta(days=1))
        out.append((cur, end))
        cur = end + timedelta(days=1)
    return out


def xml_to_obj(el: ET.Element) -> Any:
    children = list(el)
    if not children:
        return (el.text or "").strip()
    out: dict[str, Any] = {}
    for ch in children:
        v = xml_to_obj(ch)
        if ch.tag in out:
            if not isinstance(out[ch.tag], list):
                out[ch.tag] = [out[ch.tag]]
            out[ch.tag].append(v)
        else:
            out[ch.tag] = v
    return out


def parse_body(raw: bytes, content_type: str) -> Any:
    if not raw:
        return None
    ct = content_type.lower()
    if "json" in ct:
        import json as _json
        return _json.loads(raw)
    if "xml" in ct or raw.lstrip()[:1] == b"<":
        try:
            root = ET.fromstring(raw)
            return {root.tag: xml_to_obj(root)}
        except ET.ParseError:
            pass
    if ct.startswith(("image/", "application/octet-stream")):
        return {"binary": True, "bytes": len(raw), "content_type": content_type}
    text = raw.decode("utf-8", errors="replace")
    try:
        import json as _json
        return _json.loads(text)
    except ValueError:
        return text


def xml_to_records(text: str) -> list[dict[str, Any]]:
    """Список дочерних элементов корня XML -> список словарей (вложенные элементы — тоже словари/списки)."""
    root = ET.fromstring(text)

    def conv(el: ET.Element) -> Any:
        children = list(el)
        if not children:
            return (el.text or "").strip()
        out: dict[str, Any] = {}
        for ch in children:
            v = conv(ch)
            if ch.tag in out:
                if not isinstance(out[ch.tag], list):
                    out[ch.tag] = [out[ch.tag]]
                out[ch.tag].append(v)
            else:
                out[ch.tag] = v
        return out

    return [conv(ch) if list(ch) else {ch.tag: (ch.text or "").strip()} for ch in root]


class IikoClient:
    def __init__(self, base_url: str, login: str, password: str, verify_ssl: bool = True,
                 transport: httpx.AsyncBaseTransport | None = None):
        if not base_url:
            raise IikoError("Не задан IIKO_URL")
        self._login = login
        self._pass_hash = hashlib.sha1(password.encode("utf-8")).hexdigest()
        self._http = httpx.AsyncClient(
            base_url=base_url.rstrip("/") + "/resto/api",
            verify=verify_ssl,
            timeout=httpx.Timeout(120.0, connect=15.0),
            transport=transport,
        )
        self._token: str | None = None
        self._lock = asyncio.Lock()
        # Документация iiko: «Запросы должны выполняться последовательно друг за другом».
        self._req_lock = asyncio.Lock()
        self._olap_columns: dict[str, dict[str, Any]] = {}
        # Кэш OLAP: одинаковый отчёт за одинаковый период не запрашивается у iiko повторно.
        # Включается снаружи (Services): секунды жизни для периодов с сегодняшним днём; прошедшие дни — 10 минут.
        self.cache_live_seconds = 0
        self.cache_past_seconds = 600
        self._olap_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}
        # Своя база истории (store.HistoryStore): окончательные прошлые дни берутся из неё, а не из iiko.
        self.local: Any = None

    # ---------- авторизация ----------
    async def _auth(self) -> str:
        async with self._lock:
            if self._token:
                return self._token
            async with self._req_lock:
                r = await self._http.get("/auth", params={"login": self._login, "pass": self._pass_hash})
            if r.status_code != 200:
                raise IikoError(f"Авторизация в iiko не удалась (HTTP {r.status_code}): {r.text[:300]}")
            self._token = r.text.strip()
            return self._token

    async def close(self) -> None:
        # Токен занимает лицензию iiko — освобождаем её.
        if self._token:
            try:
                await self._http.get("/logout", params={"key": self._token})
            except httpx.HTTPError:
                pass
            self._token = None
        await self._http.aclose()

    async def _request(self, method: str, path: str, *, params: dict | list | None = None,
                       json: Any = None, content: bytes | str | None = None,
                       headers: dict[str, str] | None = None) -> httpx.Response:
        for attempt in range(2):
            token = await self._auth()
            q = list(params.items()) if isinstance(params, dict) else list(params or [])
            async with self._req_lock:
                r = await self._http.request(method, path, params=q + [("key", token)], json=json,
                                             content=content, headers=headers)
            if r.status_code in (401, 403) and attempt == 0:
                if self._token == token:   # протух именно этот токен (другой запрос мог уже перелогиниться)
                    self._token = None
                    try:                   # освобождаем лицензию, если iiko ещё считает его живым
                        await self._http.get("/logout", params={"key": token})
                    except httpx.HTTPError:
                        pass
                continue
            if r.status_code >= 400:
                raise IikoError(f"iiko вернул HTTP {r.status_code} на {path}: {r.text[:500]}")
            return r
        raise IikoError("Не удалось авторизоваться в iiko")

    # ---------- справочники ----------
    async def departments(self) -> list[dict[str, Any]]:
        r = await self._request("GET", "/corporation/departments")
        return xml_to_records(r.text)

    async def stores(self) -> list[dict[str, Any]]:
        r = await self._request("GET", "/corporation/stores")
        return xml_to_records(r.text)

    async def employees(self) -> list[dict[str, Any]]:
        r = await self._request("GET", "/employees")
        return xml_to_records(r.text)

    async def roles(self) -> list[dict[str, Any]]:
        r = await self._request("GET", "/employees/roles")
        return xml_to_records(r.text)

    async def products(self) -> list[dict[str, Any]]:
        r = await self._request("GET", "/v2/entities/products/list", params={"includeDeleted": "false"})
        return r.json()

    async def product_groups(self) -> list[dict[str, Any]]:
        r = await self._request("GET", "/v2/entities/products/group/list", params={"includeDeleted": "false"})
        return r.json()

    # ---------- отчёты ----------
    async def olap_columns(self, report_type: str) -> dict[str, dict[str, Any]]:
        if report_type not in self._olap_columns:
            try:
                r = await self._request("GET", "/v2/reports/olap/columns", params={"reportType": report_type})
                self._olap_columns[report_type] = r.json()
                if self.local is not None:
                    self.local.set_meta(f"columns:{report_type}", self._olap_columns[report_type])
            except (IikoError, httpx.HTTPError):
                saved = self.local.meta(f"columns:{report_type}") if self.local is not None else None
                if not saved:
                    raise
                log.warning("iiko недоступен — список полей %s взят из базы", report_type)
                return saved
        return self._olap_columns[report_type]

    async def olap(self, report_type: str, group_by: list[str], aggregates: list[str],
                   date_from: date, date_to: date, filters: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        """OLAP-отчёт v2. Период включает обе даты.

        Окончательные прошлые дни — из своей базы (если она подключена и запрос в ней собирается),
        остальное — из iiko кусками не длиннее месяца; строки с одинаковой группировкой складываются.
        """
        if self.local is not None:
            plan = self.local.plan(report_type, group_by, aggregates, filters)
            if plan:
                table, rest = plan
                cut = self.local.final_until(table, date_from, date_to)
                if cut is not None:
                    from .store import merge_rows
                    rows = self.local.query(table, group_by, aggregates, rest, date_from, cut)
                    if cut < date_to:
                        more = await self.olap_remote(report_type, group_by, aggregates,
                                                      cut + timedelta(days=1), date_to, filters, cached=True)
                        rows = merge_rows([rows, more], group_by, aggregates)
                    return rows
        return await self.olap_remote(report_type, group_by, aggregates, date_from, date_to, filters, cached=True)

    async def olap_remote(self, report_type: str, group_by: list[str], aggregates: list[str],
                          date_from: date, date_to: date, filters: dict[str, Any] | None = None,
                          cached: bool = False) -> list[dict[str, Any]]:
        """OLAP напрямую из iiko (без своей базы); cached — можно взять из короткого кэша в памяти."""
        if not cached:
            return await self._olap_uncached(report_type, group_by, aggregates, date_from, date_to, filters)
        key = ""
        if self.cache_live_seconds > 0:
            key = json.dumps([report_type, group_by, aggregates, str(date_from), str(date_to), filters],
                             sort_keys=True, ensure_ascii=False, default=str)
            hit = self._olap_cache.get(key)
            if hit and hit[0] > time.monotonic():
                return [dict(r) for r in hit[1]]
        rows = await self._olap_uncached(report_type, group_by, aggregates, date_from, date_to, filters)
        if key:
            ttl = self.cache_live_seconds if date_to >= date.today() else self.cache_past_seconds
            self._olap_cache[key] = (time.monotonic() + ttl, rows)
            if len(self._olap_cache) > 1000:
                now = time.monotonic()
                self._olap_cache = {k: v for k, v in self._olap_cache.items() if v[0] > now}
        return [dict(r) for r in rows]

    async def _olap_uncached(self, report_type: str, group_by: list[str], aggregates: list[str],
                             date_from: date, date_to: date, filters: dict[str, Any] | None) -> list[dict[str, Any]]:
        cols = await self.olap_columns(report_type)
        group_by = [self._alias(f, cols) for f in group_by]
        aggregates = [self._alias(f, cols) for f in aggregates]
        for f in group_by:
            if f not in cols or not cols[f].get("groupingAllowed", False):
                raise IikoError(f"Поле «{f}» нельзя использовать для группировки в отчёте {report_type}")
        for f in aggregates:
            if f not in cols or not cols[f].get("aggregationAllowed", False):
                raise IikoError(f"Поле «{f}» нельзя агрегировать в отчёте {report_type}")
        if len(group_by) + len(aggregates) > 12:
            raise IikoError("Слишком много полей в одном OLAP-отчёте (iiko рекомендует до 7) — разбейте запрос")
        merged: dict[tuple, dict[str, Any]] = {}
        order: list[tuple] = []
        for a, b in month_chunks(date_from, date_to):
            for row in await self._olap_once(report_type, cols, group_by, aggregates, a, b, filters):
                key = tuple(row.get(f) for f in group_by)
                if key not in merged:
                    merged[key] = dict(row)
                    order.append(key)
                else:
                    for f in aggregates:
                        merged[key][f] = (merged[key].get(f) or 0) + (row.get(f) or 0)
        rows = [merged[k] for k in order]
        rev = {v: k for k, v in OLAP_ALIASES.items()}
        return [{rev.get(k, k) if k in rev and rev[k] not in r else k: v for k, v in r.items()} for r in rows]

    @staticmethod
    def _alias(field: str, cols: dict[str, Any]) -> str:
        if field in cols:
            return field
        alt = OLAP_ALIASES.get(field)
        return alt if alt and alt in cols else field

    async def _olap_once(self, report_type, cols, group_by, aggregates, date_from, date_to, filters):
        date_field = "OpenDate.Typed" if report_type == "SALES" else "DateTime.Typed"
        if date_field not in cols:
            date_field = {"SALES": "OpenDate", "TRANSACTIONS": "DateTime"}.get(report_type, date_field)
        body_filters: dict[str, Any] = {
            date_field: {
                "filterType": "DateRange",
                "periodType": "CUSTOM",
                "from": date_from.isoformat(),
                "to": date_to.isoformat(),
                "includeLow": True,
                "includeHigh": True,
            }
        }
        if report_type == "SALES":
            # Без удалённых заказов и блюд — как в стандартных отчётах о продажах.
            for f in ("OrderDeleted", "DeletedWithWriteoff"):
                if f in cols:
                    body_filters[f] = {"filterType": "IncludeValues", "values": ["NOT_DELETED"]}
        body_filters.update(filters or {})
        body = {
            "reportType": report_type,
            "buildSummary": "false",
            "groupByRowFields": group_by,
            "groupByColFields": [],
            "aggregateFields": aggregates,
            "filters": body_filters,
        }
        log.info("OLAP %s", body)
        r = await self._request("POST", "/v2/reports/olap", json=body)
        return r.json().get("data", [])

    # ---------- произвольный документированный метод ----------
    async def call(self, method: str, path: str, query: list[tuple[str, str]] | None = None,
                   body: Any = None, body_format: str = "json") -> tuple[int, str, Any]:
        """Вызов метода iikoServer API. Возвращает (HTTP-статус, content-type, разобранный ответ)."""
        headers: dict[str, str] = {}
        json_body = content = None
        if body is not None:
            if body_format == "json":
                json_body = body
            elif body_format == "xml":
                content, headers["Content-Type"] = str(body), "application/xml; charset=utf-8"
            elif body_format == "form":
                from urllib.parse import urlencode
                content = urlencode(body if isinstance(body, dict) else dict(body))
                headers["Content-Type"] = "application/x-www-form-urlencoded; charset=utf-8"
            else:
                raise IikoError(f"Неизвестный формат тела {body_format}")
        r = await self._request(method, path, params=query or [], json=json_body, content=content, headers=headers)
        ctype = r.headers.get("content-type", "")
        return r.status_code, ctype, parse_body(r.content, ctype)

    async def store_balances(self, timestamp: str) -> list[dict[str, Any]]:
        """Остатки на складах на момент времени (yyyy-MM-ddTHH:mm:ss)."""
        r = await self._request("GET", "/v2/reports/balance/stores", params={"timestamp": timestamp})
        return r.json()
