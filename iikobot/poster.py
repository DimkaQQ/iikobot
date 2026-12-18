"""Poster (joinposter.com) — касса, популярная в Казахстане. Подключение через её открытый Web API.

Мост отвечает так же, как сервер iiko (те же адреса, XML и OLAP-отчёт SALES), а данные берёт из Poster.
Поэтому сводка, аналитика, официанты, ABC меню, отчёты и ассистент работают без отдельного кода под Poster:
IikoClient подключается к мосту вместо сервера iiko, как к демо-серверу.

Документация: https://dev.joinposter.com/docs/v3 (запрос — GET https://joinposter.com/api/{метод}?token=...).
Токен владелец ресторана берёт в Poster: «Доступ» → «Интеграции» → «Личная интеграция».

Что берём:
  access.getSpots       — заведения (в iiko это подразделения);
  access.getEmployees   — сотрудники (официанты — user_type 0);
  menu.getProducts      — товары и тех. карты: название, категория, цех, себестоимость (в копейках);
  dash.getTransactions  — закрытые чеки за день с товарами: официант, гости, время, суммы в копейках.
Суммы чека берём из полей чека (в документации — копейки) и делим по позициям пропорционально их стоимости:
у позиций единицы в документации и в примерах расходятся, а так итог по дню всегда сходится с чеками.
Себестоимость позиции — по текущей себестоимости товара из меню (Poster не отдаёт её в чеке однозначно).

Чего в Poster нет в виде, нужном боту: кассовые смены iiko, явка, остатки складов iiko и удалённые позиции.
Такие запросы мост вежливо отклоняет (как демо): бот говорит, что для Poster этого отчёта нет.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from datetime import date, datetime, timedelta
from typing import Any
from xml.sax.saxutils import escape
from zoneinfo import ZoneInfo

import httpx

from .demo import DemoIiko, olap_sales

log = logging.getLogger(__name__)

POSTER_API = "https://joinposter.com/api"
BRIDGE_URL = "https://poster.bridge"   # адрес-заглушка: запросы до сети не доходят, их обрабатывает мост
SCHEME = "poster://"                   # так компания с Poster хранится в поле адреса iiko
SERVICE_MODES = {1: "Обычный заказ", 2: "Навынос", 3: "Доставка"}
NO_PAY_REASONS = {1: "Без оплаты: гость ушёл", 2: "Без оплаты: за счёт заведения", 3: "Без оплаты: ошибка официанта"}
PAY_NAMES = [("payed_cash", "Наличные"), ("payed_card", "Банковские карты"), ("payed_third_party", "Третья сторона"),
             ("payed_bonus", "Бонусы"), ("payed_cert", "Сертификат")]
WEEKDAYS = ["Понедельник", "Вторник", "Среда", "Четверг", "Пятница", "Суббота", "Воскресенье"]


class PosterError(Exception):
    pass


def is_poster(url: str) -> bool:
    return str(url or "").startswith(SCHEME)


def _num(v: Any) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def _xml(tag: str, items: list[dict[str, Any]], item_tag: str) -> str:
    body = "".join("<%s>%s</%s>" % (item_tag, "".join(f"<{k}>{escape(str(v))}</{k}>" for k, v in it.items()), item_tag)
                   for it in items)
    return f"<{tag}>{body}</{tag}>"


class PosterBridge(httpx.AsyncBaseTransport):
    """Транспорт httpx: принимает запросы клиента iiko и отвечает данными из Poster."""

    default_transport: httpx.AsyncBaseTransport | None = None   # для тестов: поддельный Poster
    PAST_TTL = 6 * 3600      # закрытые прошлые дни почти не меняются
    LIVE_TTL = 60            # сегодняшний день — свежий раз в минуту

    def __init__(self, token: str, tz: str | None = None, transport: httpx.AsyncBaseTransport | None = None,
                 today: date | None = None):
        if not token or ":" not in token:
            raise PosterError("Нужен токен Poster вида 123456:abcdef… (Доступ → Интеграции → Личная интеграция)")
        self.token = token
        self.tz = ZoneInfo(tz or os.getenv("REPORT_TZ", "Europe/Moscow"))
        self._http = httpx.AsyncClient(base_url=POSTER_API, timeout=httpx.Timeout(60.0, connect=15.0),
                                       transport=transport or self.default_transport)
        self._today = today
        self._ref: dict[str, tuple[float, Any]] = {}            # справочники: (до какого времени, данные)
        self._days: dict[date, tuple[float, list[dict]]] = {}   # позиции чеков по дням
        self._lock = asyncio.Lock()
        self._sem = asyncio.Semaphore(4)                         # не больше 4 запросов к Poster одновременно
        self.calls: list[str] = []                               # для тестов: какие методы вызывались

    @property
    def today(self) -> date:
        return self._today or datetime.now(self.tz).date()

    async def aclose(self) -> None:
        await self._http.aclose()

    # ------------------------------------------------------------ Poster API
    async def api(self, method: str, **params: Any) -> Any:
        self.calls.append(method)
        q = {"token": self.token, "format": "json", **{k: v for k, v in params.items() if v is not None}}
        async with self._sem:
            for attempt in range(3):
                try:
                    r = await self._http.get("/" + method, params=q)
                except httpx.HTTPError as e:
                    if attempt == 2:
                        raise PosterError(f"Poster не отвечает ({type(e).__name__})")
                    await asyncio.sleep(1.5 * (attempt + 1))
                    continue
                if r.status_code == 429 or r.status_code >= 500:
                    if attempt == 2:
                        raise PosterError(f"Poster ответил HTTP {r.status_code}")
                    await asyncio.sleep(2 * (attempt + 1))
                    continue
                break
        try:
            data = r.json()
        except ValueError:
            raise PosterError(f"Poster ответил не JSON (HTTP {r.status_code})")
        if isinstance(data, dict) and data.get("error"):
            err = data["error"]
            code = err.get("code") if isinstance(err, dict) else err
            msg = err.get("message", "") if isinstance(err, dict) else str(err)
            if code in (10, 11, 12):
                raise PosterAuthError("Poster не принял токен: проверьте его в «Доступ» → «Интеграции»")
            if code == 20:
                raise PosterAuthError("У токена Poster нет доступа к статистике: нужна «Личная интеграция» владельца")
            raise PosterError(f"Poster: ошибка {code} {msg}".strip())
        return data.get("response") if isinstance(data, dict) else data

    async def _cached(self, key: str, loader, ttl: float = 900) -> Any:
        hit = self._ref.get(key)
        if hit and hit[0] > time.monotonic():
            return hit[1]
        val = await loader()
        self._ref[key] = (time.monotonic() + ttl, val)
        return val

    async def spots(self) -> dict[str, str]:
        async def load():
            rows = await self.api("access.getSpots") or []
            return {str(s.get("spot_id")): str(s.get("spot_name") or s.get("name") or f"Заведение {s.get('spot_id')}")
                    for s in rows}
        return await self._cached("spots", load)

    async def spot_storages(self) -> list[tuple[str, str, str]]:
        async def load():
            out = []
            for s in await self.api("access.getSpots") or []:
                for st in s.get("storages") or []:
                    out.append((str(st.get("storage_id")), str(st.get("storage_name") or ""), str(s.get("spot_id"))))
            return out
        return await self._cached("storages", load)

    async def employees(self) -> list[dict[str, Any]]:
        return await self._cached("employees", lambda: self.api("access.getEmployees"))

    async def workshops(self) -> dict[str, str]:
        async def load():
            try:
                rows = await self.api("menu.getWorkshops") or []
            except PosterError:
                return {}
            return {str(w.get("workshop_id")): str(w.get("workshop_name") or "") for w in rows if isinstance(w, dict)}
        return await self._cached("workshops", load, ttl=3600)

    async def menu(self) -> dict[str, dict[str, Any]]:
        """product_id -> {name, group, workshop, cost (₸ за единицу), price, type}."""
        async def load():
            shops = await self.workshops()
            out = {}
            for p in await self.api("menu.getProducts") or []:
                spots = p.get("spots") or []
                price = _num(spots[0].get("price")) / 100 if spots and isinstance(spots[0], dict) else 0.0
                out[str(p.get("product_id"))] = {
                    "name": str(p.get("product_name") or f"Товар {p.get('product_id')}"),
                    "group": str(p.get("category_name") or "Без категории"),
                    "workshop": shops.get(str(p.get("workshop")), ""),
                    "cost": _num(p.get("cost")) / 100,
                    "price": price,
                    "type": str(p.get("type") or ""),
                }
            return out
        return await self._cached("menu", load)

    # ------------------------------------------------------------ чеки -> позиции в полях iiko
    async def day_rows(self, d: date) -> list[dict]:
        if d > self.today:
            return []
        hit = self._days.get(d)
        if hit and hit[0] > time.monotonic():
            return hit[1]
        spots, menu = await self.spots(), await self.menu()
        receipts: dict[str, dict] = {}
        ymd, next_tr = d.strftime("%Y%m%d"), None
        for _ in range(200):     # Poster может отдавать чеки частями: продолжаем после последнего полученного
            batch = await self.api("dash.getTransactions", dateFrom=ymd, dateTo=ymd, status=2, include_products="true",
                                   timezone="client", next_tr=next_tr) or []
            new = [t for t in batch if str(t.get("transaction_id")) not in receipts]
            for t in new:
                receipts[str(t.get("transaction_id"))] = t
            if len(batch) < 100 or not new:
                break
            next_tr = max(int(_num(t.get("transaction_id"))) for t in batch)
        rows = []
        for t in receipts.values():
            rows.extend(self._receipt_rows(t, d, spots, menu))
        ttl = self.LIVE_TTL if d >= self.today else self.PAST_TTL
        self._days[d] = (time.monotonic() + ttl, rows)
        if len(self._days) > 400:
            now = time.monotonic()
            self._days = {k: v for k, v in self._days.items() if v[0] > now}
        return rows

    def _receipt_rows(self, t: dict, d: date, spots: dict[str, str], menu: dict[str, dict]) -> list[dict]:
        oid = str(t.get("transaction_id"))
        gross = _num(t.get("sum")) / 100
        pays = [(nm, _num(t.get(k)) / 100) for k, nm in PAY_NAMES]
        paid = sum(v for _, v in pays) - _num(t.get("tip_sum")) / 100
        if int(_num(t.get("pay_type"))) == 0:          # закрыт без оплаты
            paid = 0.0
            pays = [(NO_PAY_REASONS.get(int(_num(t.get("reason"))), "Без оплаты"), 1.0)]
        net = max(0.0, paid)
        gross = max(gross, net)
        pays = [(nm, v) for nm, v in pays if v > 0] or [("Без оплаты", 1.0)]
        pay_total = sum(v for _, v in pays)
        opened = datetime.fromtimestamp(_num(t.get("date_start")) / 1000, self.tz) if _num(t.get("date_start")) else None
        hour = f"{opened.hour:02d}" if opened else "00"
        disc = _num(t.get("discount"))
        waiter = str(t.get("name") or "Без официанта")
        base = {
            "Department": spots.get(str(t.get("spot_id")), f"Заведение {t.get('spot_id')}"),
            "OrderWaiter.Name": waiter, "OrderWaiter.Id": f"poster-{t.get('user_id')}",
            "UniqOrderId.Id": oid, "DishType": "DISH", "Cashier": waiter, "HourOpen": hour,
            "DayOfWeekOpen": f"{d.isoweekday()}. {WEEKDAYS[d.weekday()]}", "OpenDate.Typed": d.isoformat(),
            "OrderType": SERVICE_MODES.get(int(_num(t.get("service_mode")) or 1), "Обычный заказ"),
            "OrderDiscount.Type": f"Скидка {disc:g}%" if disc > 0 else "(без скидки)",
            "DeletedWithWriteoff": "NOT_DELETED", "OrderDeleted": "NOT_DELETED",
            "_order": oid, "_guests": max(1, int(_num(t.get("guests_count")))),
        }
        products = [p for p in (t.get("products") or []) if isinstance(p, dict)]
        lines = []
        for p in products:
            m = menu.get(str(p.get("product_id"))) or {}
            qty = _num(p.get("num")) or 1.0
            weight = _num(p.get("product_price")) * qty or _num(p.get("product_sum")) or _num(p.get("payed_sum"))
            if not weight:
                weight = (m.get("price") or 0) * qty
            lines.append((m, p, qty, weight))
        if not lines:           # чек без товаров в ответе: одна строка на весь чек
            lines = [({"name": "Без позиций", "group": "Без категории", "workshop": "", "cost": 0}, {}, 1.0, 1.0)]
        wsum = sum(w for *_, w in lines) or 0.0
        out = []
        for m, p, qty, w in lines:
            share = (w / wsum) if wsum else 1 / len(lines)
            line_gross, line_net = gross * share, net * share
            cost = (m.get("cost") or 0) * qty
            name = m.get("name") or str(p.get("product_name") or f"Товар {p.get('product_id')}")
            for pay, amount in pays:
                k = amount / pay_total if pay_total else 1.0
                out.append({**base, "DishName": name, "DishGroup": m.get("group") or "Без категории",
                            "DishCategory": m.get("workshop") or "", "PayTypes": pay,
                            "DishSumInt": round(line_gross * k, 2), "DishDiscountSumInt": round(line_net * k, 2),
                            "DiscountSum": round((line_gross - line_net) * k, 2), "DishAmountInt": round(qty * k, 4),
                            "ProductCostBase.ProductCost": round(cost * k, 2)})
        return out

    async def rows_between(self, d1: date, d2: date) -> list[dict]:
        days, d = [], d1
        while d <= d2:
            days.append(d)
            d += timedelta(days=1)
        if len(days) > 370:
            raise ValueError("Слишком длинный период для Poster: не больше года за один запрос")
        parts = await asyncio.gather(*(self.day_rows(x) for x in days))
        return [r for part in parts for r in part]

    # ------------------------------------------------------------ ответы в формате iiko
    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        try:
            return await self._handle(request)
        except PosterAuthError as e:
            return httpx.Response(401, text=str(e), request=request)
        except ValueError as e:
            return httpx.Response(400, text=str(e), request=request)
        except PosterError as e:
            return httpx.Response(502, text=str(e), request=request)

    async def _handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/resto/api")
        xml = {"content-type": "application/xml; charset=utf-8"}

        def ok(**kw):
            return httpx.Response(200, request=request, **kw)

        if path == "/auth":
            await self.spots()                    # проверяем токен; заодно справочник заведений
            return ok(text="poster")
        if path == "/logout":
            return ok(text="")
        if path == "/corporation/departments":
            spots = await self.spots()
            items = [{"id": f"spot-{i}", "code": i, "name": n, "type": "DEPARTMENT"} for i, n in spots.items()]
            return ok(headers=xml, text=_xml("corporateItemDtoes", items, "corporateItemDto"))
        if path == "/corporation/stores":
            items = [{"id": f"storage-{i}", "parentId": f"spot-{sp}", "name": n, "type": "STORE"}
                     for i, n, sp in await self.spot_storages()]
            return ok(headers=xml, text=_xml("corporateItemDtoes", items, "corporateItemDto"))
        if path == "/employees":
            items = [{"id": f"poster-{e.get('user_id')}", "code": e.get("user_id"), "name": e.get("name") or "",
                      "mainRoleCode": "WTR" if int(_num(e.get("user_type"))) == 0 else "MNG",
                      "deleted": "false", "employee": "true"} for e in await self.employees() or []]
            return ok(headers=xml, text=_xml("employees", items, "employee"))
        if path == "/employees/roles":
            items = [{"id": "r-wtr", "code": "WTR", "name": "Официант"}, {"id": "r-mng", "code": "MNG", "name": "Администрация"}]
            return ok(headers=xml, text=_xml("roles", items, "role"))
        if path == "/v2/entities/products/group/list":
            groups = sorted({m["group"] for m in (await self.menu()).values()})
            return ok(json=[{"id": f"grp-{g}", "name": g, "deleted": False} for g in groups])
        if path == "/v2/entities/products/list":
            return ok(json=[{"id": f"prod-{i}", "name": m["name"], "num": i, "code": i, "type": "DISH",
                             "parent": f"grp-{m['group']}", "mainUnit": "порц", "defaultSalePrice": m["price"],
                             "deleted": False} for i, m in (await self.menu()).items()])
        if path == "/v2/reports/olap/columns":
            return ok(json=DemoIiko.columns() if request.url.params.get("reportType") == "SALES" else {})
        if path == "/v2/reports/olap" and request.method == "POST":
            try:
                body = json.loads(request.content or b"{}")
            except json.JSONDecodeError:
                return httpx.Response(400, text="Request body is not valid JSON", request=request)
            dr = (body.get("filters") or {}).get("OpenDate.Typed") or {}
            from .demo import parse_olap_date
            rows: list[dict] = []
            if dr.get("filterType") == "DateRange":    # заранее грузим дни периода (с теми же границами, что у iiko)
                d1, d2 = parse_olap_date(dr.get("from"), "OpenDate.Typed"), parse_olap_date(dr.get("to"), "OpenDate.Typed")
                if not dr.get("includeLow", True):
                    d1 += timedelta(days=1)
                if not dr.get("includeHigh", False):
                    d2 -= timedelta(days=1)
                rows = await self.rows_between(d1, min(d2, self.today))
            data = olap_sales(body, DemoIiko.columns(), lambda a, b: [r for r in rows if a.isoformat() <= r["OpenDate.Typed"] <= b.isoformat()],
                              "В Poster")
            return ok(json={"data": data, "summary": []})
        return httpx.Response(404, request=request,
                              text=f"Для Poster этого отчёта нет ({request.method} {path}): мост отдаёт продажи, "
                                   "меню, сотрудников и заведения")


class PosterAuthError(PosterError):
    pass


def poster_client(token: str):
    """Клиент «как к iiko», который на деле читает Poster."""
    from .iiko_client import IikoClient
    return IikoClient(BRIDGE_URL, "poster", "poster", transport=PosterBridge(token))


async def probe_poster(token: str) -> dict[str, Any]:
    """Проверить токен и вернуть заведения — как probe_iiko."""
    token = str(token or "").strip()
    try:
        bridge = PosterBridge(token)
    except PosterError as e:
        raise ValueError(str(e))
    try:
        spots = await asyncio.wait_for(bridge.spots(), timeout=40)
        await asyncio.wait_for(bridge.api("dash.getSpotsSales"), timeout=40)   # есть ли доступ к статистике
    except asyncio.TimeoutError:
        raise ValueError("Poster не ответил за 40 секунд, попробуйте ещё раз")
    except PosterError as e:
        raise ValueError(str(e))
    finally:
        await bridge.aclose()
    names = sorted(set(spots.values()), key=str.casefold)
    if not names:
        raise ValueError("Токен подошёл, но в Poster нет ни одного заведения")
    return {"departments": names}


# ---------------------------------------------------------------- сверка с собственной статистикой Poster
async def reconcile(bridge: PosterBridge, d1: date, d2: date) -> list[dict[str, Any]]:
    """По дням: выручка, как её считает бот, против оплат из отчёта Poster (dash.getPaymentsReport).

    Отчёт Poster по оплатам отдаёт дни только для периода до 65 дней, поэтому берём кусками по 60.
    Расхождение больше 1% — повод сравнить чеки дня вручную (например, чаевые или возвраты).
    """
    theirs: dict[str, float] = {}
    start = d1
    while start <= d2:
        end = min(d2, start + timedelta(days=59))
        rep = await bridge.api("dash.getPaymentsReport", date_from=start.strftime("%Y%m%d"), date_to=end.strftime("%Y%m%d"))
        for day in (rep or {}).get("days") or []:
            if len(str(day.get("date", ""))) == 10:
                theirs[str(day["date"])] = _num(day.get("payed_sum_sum")) / 100
        start = end + timedelta(days=1)
    out, d = [], d1
    while d <= d2:
        rows = await bridge.day_rows(d)
        ours = round(sum(r["DishDiscountSumInt"] for r in rows), 2)
        orders = len({r["_order"] for r in rows})
        poster = round(theirs.get(d.isoformat(), 0.0), 2)
        diff = round(ours - poster, 2)
        pct = round(diff / poster * 100, 2) if poster else (0.0 if not ours else 100.0)
        out.append({"дата": d.isoformat(), "чеков": orders, "выручка_бота": ours, "оплаты_poster": poster,
                    "разница": diff, "разница_%": pct, "ok": abs(pct) <= 1.0})
        d += timedelta(days=1)
    return out


def _token_from_args(argv: list[str]) -> str:
    """POSTER_TOKEN из .env, а в режиме сервиса — по --tenant <id> из зашифрованного реестра компаний."""
    from pathlib import Path
    from dotenv import load_dotenv
    load_dotenv(os.getenv("ENV_FILE", Path.cwd() / ".env"))
    if "--tenant" in argv:
        tid = argv[argv.index("--tenant") + 1]
        from .saas import TenantRegistry, Vault
        root = Path(os.getenv("SAAS_DATA", "data"))
        ts = [x for x in TenantRegistry(root / "saas" / "tenants.json").all() if is_poster(x.iiko_url)]
        t = next((x for x in ts if x.id == tid), None) or next((x for x in ts if x.name.casefold() == tid.casefold()), None)
        if t is None or not is_poster(t.iiko_url):
            raise SystemExit(f"Компания «{tid}» с Poster не найдена: укажите её название, как в «Клиенты сервиса»")
        return Vault(root / "saas" / "secret.key").decrypt(t.iiko_password)
    token = os.getenv("POSTER_TOKEN", "").strip()
    if not token:
        raise SystemExit("Задайте POSTER_TOKEN в .env или укажите --tenant «Название компании»")
    return token


async def _main(argv: list[str]) -> int:
    days = int(argv[argv.index("--days") + 1]) if "--days" in argv else 7
    bridge = PosterBridge(_token_from_args(argv))
    try:
        y = bridge.today - timedelta(days=1)
        spots = await bridge.spots()
        print("Заведения Poster:", ", ".join(spots.values()))
        rows = await reconcile(bridge, y - timedelta(days=days - 1), y)
    finally:
        await bridge.aclose()
    print(f"\n{'дата':<12}{'чеков':>7}{'бот':>16}{'Poster':>16}{'разница':>12}")
    for r in rows:
        mark = "✅" if r["ok"] else "⚠️"
        print(f"{r['дата']:<12}{r['чеков']:>7}{r['выручка_бота']:>16,.0f}{r['оплаты_poster']:>16,.0f}{r['разница_%']:>11.2f}% {mark}"
              .replace(",", " "))
    bad = [r for r in rows if not r["ok"]]
    print("\nВсё сходится с отчётом Poster «Оплаты»." if not bad else
          f"\nРасхождение больше 1% в {len(bad)} дн.: сравните эти дни в Poster (Статистика → Оплаты и Чеки).")
    return 1 if bad else 0


if __name__ == "__main__":   # python -m iikobot.poster [--days 14] [--tenant <название или id>]
    import sys
    raise SystemExit(asyncio.run(_main(sys.argv[1:])))
