"""Клиент iiko Server API (iikoRMS / iikoChain) — тот же сервер, к которому подключается iikoOffice.

Только чтение. Используются стандартные методы /resto/api:
  auth / logout, corporation/departments, corporation/stores, employees, employees/roles,
  v2/entities/products/list, v2/entities/products/group/list,
  v2/reports/olap/columns, v2/reports/olap, v2/reports/balance/stores.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import xml.etree.ElementTree as ET
from datetime import date
from typing import Any

import httpx

log = logging.getLogger(__name__)


class IikoError(RuntimeError):
    pass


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
        self._olap_columns: dict[str, dict[str, Any]] = {}

    # ---------- авторизация ----------
    async def _auth(self) -> str:
        async with self._lock:
            if self._token:
                return self._token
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

    async def _request(self, method: str, path: str, *, params: dict | None = None,
                       json: Any = None) -> httpx.Response:
        for attempt in range(2):
            token = await self._auth()
            r = await self._http.request(method, path, params={**(params or {}), "key": token}, json=json)
            if r.status_code in (401, 403) and attempt == 0:
                self._token = None  # токен протух — авторизуемся заново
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
            r = await self._request("GET", "/v2/reports/olap/columns", params={"reportType": report_type})
            self._olap_columns[report_type] = r.json()
        return self._olap_columns[report_type]

    async def olap(self, report_type: str, group_by: list[str], aggregates: list[str],
                   date_from: date, date_to: date, filters: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        """OLAP-отчёт v2. Период включает обе даты."""
        cols = await self.olap_columns(report_type)
        for f in group_by:
            if f not in cols or not cols[f].get("groupingAllowed", False):
                raise IikoError(f"Поле «{f}» нельзя использовать для группировки в отчёте {report_type}")
        for f in aggregates:
            if f not in cols or not cols[f].get("aggregationAllowed", False):
                raise IikoError(f"Поле «{f}» нельзя агрегировать в отчёте {report_type}")
        date_field = "OpenDate.Typed" if report_type == "SALES" else "DateTime.Typed"
        body_filters: dict[str, Any] = {
            date_field: {
                "filterType": "DateRange",
                "periodType": "CUSTOM",
                "from": f"{date_from.isoformat()}T00:00:00.000",
                "to": f"{date_to.isoformat()}T00:00:00.000",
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

    async def store_balances(self, timestamp: str) -> list[dict[str, Any]]:
        """Остатки на складах на момент времени (yyyy-MM-ddTHH:mm:ss)."""
        r = await self._request("GET", "/v2/reports/balance/stores", params={"timestamp": timestamp})
        return r.json()
