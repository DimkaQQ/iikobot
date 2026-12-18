"""Демо-режим: встроенный «сервер iiko» с выдуманными, но правдоподобными данными.

Бот подключается к нему ПО НАСТОЯЩЕМУ HTTP, тем же клиентом и тем же кодом, что и к вашему iiko:
отличается только адрес сервера. Сервер ведёт себя строго, как iiko: без токена отвечает 401,
проверяет поля и фильтры OLAP-запросов, отдаёт XML там, где его отдаёт iiko, и считает лицензии
(подключения). Так ошибки логики видны уже на демо, а не после подключения к реальному серверу.

Запуск отдельно: python -m iikobot.demo  (адрес для IIKO_URL будет напечатан)
"""
from __future__ import annotations

import hashlib
import json
import logging
import random
import threading
import time
from datetime import date, datetime, timedelta
from functools import lru_cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx

log = logging.getLogger(__name__)
DEMO_LOGIN = "demo"
DEMO_PASSWORD = "demo"
OTHER_DEP = "Другой ресторан группы"

MENU = [  # блюдо, группа, категория, цена, себестоимость, популярность
    ("Борщ с говядиной", "Супы", "Кухня", 490, 120, 9), ("Том ям", "Супы", "Кухня", 690, 210, 6),
    ("Цезарь с курицей", "Салаты", "Кухня", 620, 170, 10), ("Греческий салат", "Салаты", "Кухня", 520, 140, 5),
    ("Оливье", "Салаты", "Кухня", 450, 100, 4), ("Стейк рибай", "Горячее", "Кухня", 2400, 1050, 5),
    ("Паста карбонара", "Горячее", "Кухня", 690, 160, 9), ("Котлета по-киевски", "Горячее", "Кухня", 780, 230, 5),
    ("Лосось на гриле", "Горячее", "Кухня", 1450, 640, 4), ("Бургер классический", "Горячее", "Кухня", 750, 260, 8),
    ("Пельмени домашние", "Горячее", "Кухня", 560, 150, 6), ("Тартар из говядины", "Закуски", "Кухня", 890, 320, 2),
    ("Сырная тарелка", "Закуски", "Кухня", 990, 420, 3), ("Тирамису", "Десерты", "Кухня", 450, 110, 5),
    ("Чизкейк", "Десерты", "Кухня", 420, 105, 6), ("Медовик", "Десерты", "Кухня", 390, 90, 3),
    ("Морс клюквенный", "Напитки", "Бар", 250, 40, 9), ("Лимонад домашний", "Напитки", "Бар", 350, 60, 7),
    ("Капучино", "Напитки", "Бар", 280, 45, 9), ("Чай чайник", "Напитки", "Бар", 390, 35, 6),
    ("Пиво разливное 0,5", "Алкоголь", "Бар", 420, 130, 6), ("Вино бокал", "Алкоголь", "Бар", 550, 170, 5),
    ("Апероль шприц", "Алкоголь", "Бар", 690, 190, 3),
]
WAITERS = {
    "Ресторан А": ["Иванова Анна", "Петров Олег", "Смирнова Мария", "Ким Денис"],
    "Ресторан Б": ["Соколова Елена", "Волков Артём", "Новикова Дарья"],
    OTHER_DEP: ["Чужой Официант", "Посторонний Иван"],
}
OTHER_STAFF = [("Кузнецов Игорь", "CK", "Повар"), ("Попова Ольга", "CK", "Повар"), ("Лебедев Сергей", "BAR", "Бармен"),
               ("Морозова Анна", "MNG", "Управляющий"), ("Орлова Ирина", "CSH", "Кассир")]
PAYTYPES = [("Банковские карты", 0.72), ("Наличные", 0.2), ("Kaspi QR", 0.08)]


GOODS = [  # сырьё на складах: название, ед., цена за ед., склад (Кухня/Бар), обычный запас
    ("Говядина вырезка", "кг", 1650, "Кухня", 9), ("Лосось охлаждённый", "кг", 1900, "Кухня", 6),
    ("Куриное филе", "кг", 420, "Кухня", 14), ("Сливки 33%", "л", 380, "Кухня", 12),
    ("Пармезан", "кг", 2300, "Кухня", 3), ("Мука пшеничная", "кг", 55, "Кухня", 25),
    ("Картофель", "кг", 38, "Кухня", 40), ("Свёкла", "кг", 35, "Кухня", 15),
    ("Томаты", "кг", 260, "Кухня", 10), ("Сыр маскарпоне", "кг", 980, "Кухня", 4),
    ("Кофе зерно", "кг", 2100, "Бар", 5), ("Молоко 3,2%", "л", 85, "Бар", 30),
    ("Клюква с/м", "кг", 450, "Бар", 6), ("Пиво кег 30 л", "шт", 5400, "Бар", 4),
    ("Вино белое 0,75", "шт", 690, "Бар", 24), ("Апероль 0,7", "шт", 1850, "Бар", 3),
]

# Цены в демо — в тенге (ориентир: ресторан среднего класса в Алматы / Астане).
PRICE_K = 5
MENU = [(n, g, c, price * PRICE_K, cost * PRICE_K, w) for n, g, c, price, cost, w in MENU]
GOODS = [(n, u, price * PRICE_K, where, norm) for n, u, price, where, norm in GOODS]


def parse_olap_date(v, field: str) -> date:
    s = str(v or "")
    for fmt in ("%Y-%m-%d", "%Y-%m-%dT%H:%M:%S.%f", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            pass
    raise ValueError(f"Cannot parse date '{s}' in filter {field}: expected yyyy-MM-dd or yyyy-MM-ddTHH:mm:ss.SSS")


def olap_sales(body: dict, cols: dict, rows_for, who: str = "Здесь") -> list[dict]:
    """OLAP-отчёт SALES над строками-позициями чеков, строго как iiko (тот же разбор запроса и ошибки).

    rows_for(d1, d2) — позиции за дни включительно; у каждой: поля отчёта, «_order» (id чека) и «_guests».
    Общий для демо и для мостов к другим кассам (Poster).
    """
    if body.get("reportType") != "SALES":
        raise ValueError(f"{who} есть только отчёт SALES, запрошен {body.get('reportType')!r}")
    gb, aggs = body.get("groupByRowFields") or [], body.get("aggregateFields") or []
    if not isinstance(gb, list) or not isinstance(aggs, list):
        raise ValueError("groupByRowFields и aggregateFields должны быть списками")
    for g in gb + (body.get("groupByColFields") or []):
        if g not in cols:
            raise ValueError(f"Unknown OLAP field: {g}")
        if not cols[g]["groupingAllowed"]:
            raise ValueError(f"Field {g} is not allowed for grouping")
    for a in aggs:
        if a not in cols:
            raise ValueError(f"Unknown OLAP field: {a}")
        if not cols[a]["aggregationAllowed"]:
            raise ValueError(f"Field {a} is not allowed for aggregation")
    f = body.get("filters") or {}
    for field, flt in f.items():
        if field not in cols:
            raise ValueError(f"Unknown OLAP filter field: {field}")
        if flt.get("filterType") not in ("IncludeValues", "ExcludeValues", "DateRange", "Range"):
            raise ValueError(f"Unknown filterType {flt.get('filterType')!r} for {field}")
    dr = f.get("OpenDate.Typed")
    if not dr or dr.get("filterType") != "DateRange":
        raise ValueError("Отчёт по продажам требует фильтр DateRange по OpenDate.Typed")
    if dr.get("periodType", "CUSTOM") != "CUSTOM":
        raise ValueError(f"{who} поддерживается только periodType CUSTOM")
    d1, d2 = parse_olap_date(dr.get("from"), "OpenDate.Typed"), parse_olap_date(dr.get("to"), "OpenDate.Typed")
    if not dr.get("includeLow", True):
        d1 += timedelta(days=1)
    if not dr.get("includeHigh", False):  # как в iiko: по умолчанию верхняя граница не включается
        d2 -= timedelta(days=1)
    rows = rows_for(d1, d2) if d1 <= d2 else []
    for field, flt in f.items():
        if flt.get("filterType") in ("IncludeValues", "ExcludeValues"):
            vals = set(map(str, flt.get("values", [])))
            inc = flt["filterType"] == "IncludeValues"
            rows = [r for r in rows if (str(r.get(field)) in vals) == inc]
    groups: dict[tuple, dict] = {}
    for r in rows:
        key = tuple(r.get(g) for g in gb)
        acc = groups.setdefault(key, {"_orders": {}, **{a: 0 for a in aggs}})
        acc["_orders"][r["_order"]] = r["_guests"]
        for a in aggs:
            if a not in ("UniqOrderId.OrdersCount", "GuestNum"):
                acc[a] = round(acc[a] + r.get(a, 0), 2)
    out = []
    for key, acc in groups.items():
        row = dict(zip(gb, key))
        for a in aggs:
            row[a] = (len(acc["_orders"]) if a == "UniqOrderId.OrdersCount"
                      else sum(acc["_orders"].values()) if a == "GuestNum" else acc[a])
        out.append(row)
    return out


class DemoIiko:
    """Логика «сервера iiko». handler(httpx.Request) -> httpx.Response; поверх него работает DemoServer."""

    MAX_SESSIONS = 5  # как лицензии API: каждое подключение занимает одну, /logout освобождает

    def __init__(self, departments: list[str] | None = None, today: date | None = None):
        deps = [d for d in dict.fromkeys(departments or ["Ресторан А", "Ресторан Б"]) if d != OTHER_DEP][:2]
        while len(deps) < 2:
            deps.append("Ресторан Б" if "Ресторан Б" not in deps else "Ресторан А")
        self.deps = deps
        self.all_deps = deps + [OTHER_DEP]  # третий ресторан группы — НЕ наша сеть, но в iiko он есть
        self.waiters = {deps[0]: WAITERS["Ресторан А"], deps[1]: WAITERS["Ресторан Б"], OTHER_DEP: WAITERS[OTHER_DEP]}
        self._today = today
        self.dep_ids = {deps[0]: "dep-1", deps[1]: "dep-2", OTHER_DEP: "dep-3"}
        self.stores = []  # (id, name, dep)
        for dep in self.all_deps:
            for kind in ("Кухня", "Бар"):
                self.stores.append((f"store-{self.dep_ids[dep]}-{'k' if kind == 'Кухня' else 'b'}", f"{dep}: {kind}", dep))
        self.employees = []
        n = 1
        for dep, ws in self.waiters.items():
            for w in ws:
                self.employees.append({"id": f"emp-{n}", "code": str(100 + n), "name": w, "mainRoleCode": "WTR",
                                       "dep": dep})
                n += 1
        for i, (nm, role, _) in enumerate(OTHER_STAFF):
            self.employees.append({"id": f"emp-{n}", "code": str(100 + n), "name": nm, "mainRoleCode": role,
                                   "dep": deps[i % 2]})
            n += 1
        self.emp_by_name = {e["name"]: e for e in self.employees}
        self.tokens: dict[str, float] = {}
        self.lock = threading.Lock()
        self.requests: list[tuple[str, str]] = []  # (метод, путь) — для тестов
        self.olap_bodies: list[dict] = []
        self.active = 0
        self.max_parallel = 0

    @property
    def today(self) -> date:
        return self._today or date.today()

    def _now(self) -> datetime:
        n = datetime.now()
        return n if not self._today else datetime.combine(self._today, n.time())

    # ------------------------------------------------------------ данные продаж
    @lru_cache(maxsize=800)
    def _day(self, dep: str, d: date) -> tuple:
        if d > self.today:
            return ()
        rnd = random.Random(f"{dep}|{d.isoformat()}")
        base = {self.deps[0]: 95, self.deps[1]: 70}.get(dep, 120)
        weekday_k = [0.8, 0.85, 0.9, 1.0, 1.35, 1.5, 1.2][d.weekday()]
        n_orders = int(base * weekday_k * rnd.uniform(0.85, 1.15)) if d < self.today else int(base * 0.4)
        rows = []
        weights = [m[5] for m in MENU]
        for o in range(n_orders):
            oid = f"{dep}-{d.isoformat()}-{o}"
            hour = rnd.choices(range(11, 24), weights=[3, 6, 8, 6, 3, 3, 4, 7, 9, 9, 7, 4, 2])[0]
            waiter = rnd.choice(self.waiters[dep])
            guests = rnd.choices([1, 2, 3, 4, 5, 6], weights=[25, 40, 15, 12, 5, 3])[0]
            pay = rnd.choices([p[0] for p in PAYTYPES], weights=[p[1] for p in PAYTYPES])[0]
            otype = rnd.choices(["Обычный заказ", "Доставка самовывоз"], weights=[90, 10])[0]
            disc = rnd.random() < 0.12
            # «сильные» официанты чаще продают десерты/напитки/алкоголь
            upsell_k = 1.6 if waiter in (self.waiters[dep][0], self.waiters[dep][-1]) else 0.8
            n_items = max(1, int(guests * rnd.uniform(1.3, 2.6)))
            for _ in range(n_items):
                w2 = [w * (upsell_k if MENU[i][1] in ("Десерты", "Напитки", "Алкоголь") else 1) for i, w in enumerate(weights)]
                dish, grp, cat, price, cost, _ = rnd.choices(MENU, weights=w2)[0]
                qty = 1 if rnd.random() < 0.85 else 2
                gross = price * qty
                deleted = "NOT_DELETED"
                if rnd.random() < 0.006:
                    deleted = rnd.choice(["DELETED_WITH_WRITEOFF", "DELETED_WITHOUT_WRITEOFF"])
                rows.append({
                    "Department": dep, "DishName": dish, "DishGroup": grp, "DishCategory": cat,
                    "OrderWaiter.Name": waiter, "OrderWaiter.Id": (self.emp_by_name.get(waiter) or {}).get("id", waiter),
                    "UniqOrderId.Id": oid, "DishType": "DISH", "Cashier": "Орлова Ирина" if dep in self.deps else "Чужой Кассир", "HourOpen": f"{hour:02d}",
                    "DayOfWeekOpen": f"{d.isoweekday()}. " + ["Понедельник", "Вторник", "Среда", "Четверг", "Пятница",
                                                               "Суббота", "Воскресенье"][d.weekday()],
                    "OpenDate.Typed": d.isoformat(), "PayTypes": pay, "OrderType": otype,
                    "OrderDiscount.Type": "Скидка 10% постоянным" if disc else "(без скидки)",
                    "DeletedWithWriteoff": deleted, "OrderDeleted": "NOT_DELETED",
                    "_order": oid, "_guests": guests,
                    "DishSumInt": gross, "DishDiscountSumInt": round(gross * (0.9 if disc else 1), 2),
                    "DiscountSum": round(gross * 0.1, 2) if disc else 0, "DishAmountInt": qty,
                    "ProductCostBase.ProductCost": cost * qty,
                })
        return tuple(rows)

    # ------------------------------------------------------------ OLAP (строго, как iiko)
    STRING_FIELDS = ["Department", "DishName", "DishGroup", "DishCategory", "OrderWaiter.Name", "OrderWaiter.Id",
                     "UniqOrderId.Id", "DishType", "Cashier", "HourOpen",
                     "DayOfWeekOpen", "OpenDate.Typed", "PayTypes", "OrderType", "OrderDiscount.Type",
                     "DeletedWithWriteoff", "OrderDeleted"]
    AMOUNT_FIELDS = [("DishSumInt", "Сумма без скидки"), ("DishDiscountSumInt", "Сумма со скидкой"),
                     ("DiscountSum", "Сумма скидки"), ("DishAmountInt", "Количество блюд"),
                     ("UniqOrderId.OrdersCount", "Заказов"), ("GuestNum", "Количество гостей"),
                     ("ProductCostBase.ProductCost", "Себестоимость")]

    @classmethod
    def columns(cls) -> dict:
        cols = {f: {"name": f, "type": "DATE" if f == "OpenDate.Typed" else "STRING", "aggregationAllowed": False,
                    "groupingAllowed": True, "filteringAllowed": True, "tags": []} for f in cls.STRING_FIELDS}
        for f, nm in cls.AMOUNT_FIELDS:
            cols[f] = {"name": nm, "type": "AMOUNT", "aggregationAllowed": True, "groupingAllowed": False,
                       "filteringAllowed": True, "tags": []}
        return cols

    def _olap(self, body: dict) -> list[dict]:
        """Проверяет запрос так же, как iiko, и считает отчёт. ValueError -> HTTP 400."""
        def rows(d1: date, d2: date) -> list[dict]:
            out, d = [], d1
            while d <= d2:
                for dep in self.all_deps:  # iiko отдаёт ВСЕ подразделения, если не задан фильтр
                    out.extend(self._day(dep, d))
                d += timedelta(days=1)
            return out
        return olap_sales(body, self.columns(), rows, "В демо")

    # ------------------------------------------------------------ HTTP
    def handler(self, request: httpx.Request) -> httpx.Response:
        with self.lock:
            self.active += 1
            self.max_parallel = max(self.max_parallel, self.active)
        try:
            return self._handle(request)
        except ValueError as e:
            return httpx.Response(400, text=str(e))
        except Exception as e:  # noqa: BLE001 — как настоящий сервер: 500 с текстом
            log.exception("demo iiko")
            return httpx.Response(500, text=f"Internal error: {type(e).__name__}: {e}")
        finally:
            with self.lock:
                self.active -= 1

    def _check_token(self, q) -> httpx.Response | None:
        key = q.get("key")
        with self.lock:
            last = self.tokens.get(key or "")
            if last is None or time.time() - last > 3600:  # токен iiko живёт ~час без запросов
                self.tokens.pop(key or "", None)
                return httpx.Response(401, text="Token is expired or invalid")
            self.tokens[key] = time.time()
        return None

    def _handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if not path.startswith("/resto/api/"):
            return httpx.Response(404, text="Not found")
        path = path.removeprefix("/resto/api")
        q = request.url.params
        self.requests.append((request.method, path))
        if path == "/auth":
            if q.get("pass") != hashlib.sha1(DEMO_PASSWORD.encode()).hexdigest() or not q.get("login"):
                return httpx.Response(401, text="Wrong login or password (демо: логин demo, пароль demo)")
            with self.lock:
                if len(self.tokens) >= self.MAX_SESSIONS:
                    return httpx.Response(403, text="License limit exceeded: нет свободной лицензии API "
                                                    "(закройте другие подключения)")
                tok = hashlib.sha1(f"{time.time()}{random.random()}".encode()).hexdigest()[:32]
                self.tokens[tok] = time.time()
            return httpx.Response(200, text=tok)
        if path == "/logout":
            with self.lock:
                self.tokens.pop(q.get("key", ""), None)
            return httpx.Response(200, text="")
        if (bad := self._check_token(q)) is not None:
            return bad
        xml = {"content-type": "application/xml; charset=utf-8"}
        if request.method == "GET" and path == "/corporation/departments":
            items = "".join(
                f"<corporateItemDto><id>{i}</id><parentId>jur-1</parentId><code>{n + 1}</code><name>{d}</name>"
                f"<type>DEPARTMENT</type></corporateItemDto>"
                for n, (d, i) in enumerate(self.dep_ids.items()))
            items += ("<corporateItemDto><id>jur-1</id><code>0</code><name>ООО Ресторанная группа</name>"
                      "<type>JURPERSON</type></corporateItemDto>")
            return httpx.Response(200, headers=xml, text=f"<corporateItemDtoes>{items}</corporateItemDtoes>")
        if request.method == "GET" and path == "/corporation/stores":
            items = "".join(f"<corporateItemDto><id>{i}</id><parentId>{self.dep_ids[d]}</parentId><name>{nm}</name>"
                            f"<type>STORE</type></corporateItemDto>" for i, nm, d in self.stores)
            return httpx.Response(200, headers=xml, text=f"<corporateItemDtoes>{items}</corporateItemDtoes>")
        if request.method == "GET" and path == "/employees":
            codes = {d: str(n + 1) for n, d in enumerate(self.dep_ids)}
            items = "".join(f"<employee><id>{e['id']}</id><code>{e['code']}</code><name>{e['name']}</name>"
                            f"<mainRoleCode>{e['mainRoleCode']}</mainRoleCode><departmentCodes>{codes[e['dep']]}"
                            f"</departmentCodes><deleted>false</deleted><employee>true</employee></employee>"
                            for e in self.employees)
            return httpx.Response(200, headers=xml, text=f"<employees>{items}</employees>")
        if request.method == "GET" and path == "/employees/roles":
            roles = [("r-wtr", "WTR", "Официант"), ("r-ck", "CK", "Повар"), ("r-bar", "BAR", "Бармен"),
                     ("r-mng", "MNG", "Управляющий"), ("r-csh", "CSH", "Кассир")]
            items = "".join(f"<role><id>{i}</id><code>{c}</code><name>{n}</name></role>" for i, c, n in roles)
            return httpx.Response(200, headers=xml, text=f"<roles>{items}</roles>")
        if request.method == "GET" and path == "/v2/entities/products/group/list":
            groups = sorted({m[1] for m in MENU})
            return httpx.Response(200, json=[{"id": f"grp-{g}", "name": g, "deleted": False} for g in groups])
        if request.method == "GET" and path == "/v2/entities/products/list":
            prods = [{"id": f"prod-{i}", "name": m[0], "num": f"{1000 + i}", "code": str(i + 1), "type": "DISH",
                      "parent": f"grp-{m[1]}", "mainUnit": "порц", "defaultSalePrice": m[3], "deleted": False}
                     for i, m in enumerate(MENU)]
            prods += [{"id": f"goods-{i}", "name": g[0], "num": f"G{i}", "code": f"G{i}", "type": "GOODS",
                       "parent": None, "mainUnit": g[1], "deleted": False} for i, g in enumerate(GOODS)]
            return httpx.Response(200, json=prods)
        if request.method == "GET" and path == "/v2/reports/olap/columns":
            if q.get("reportType") not in ("SALES", "TRANSACTIONS", "DELIVERIES"):
                return httpx.Response(400, text=f"Unknown reportType {q.get('reportType')!r}")
            return httpx.Response(200, json=self.columns() if q.get("reportType") == "SALES" else {})
        if request.method == "POST" and path == "/v2/reports/olap":
            try:
                body = json.loads(request.content or b"{}")
            except json.JSONDecodeError:
                return httpx.Response(400, text="Request body is not valid JSON")
            self.olap_bodies.append(body)
            data = self._olap(body)
            return httpx.Response(200, json={"data": data, "summary": []})
        if request.method == "GET" and path == "/v2/reports/balance/stores":
            ts = q.get("timestamp") or ""
            try:
                at = datetime.strptime(ts[:19], "%Y-%m-%dT%H:%M:%S")
            except ValueError:
                return httpx.Response(400, text="timestamp: expected yyyy-MM-ddTHH:mm:ss")
            data = []
            for sid, _, dep in self.stores:
                kind = "Бар" if sid.endswith("-b") else "Кухня"
                for i, (nm, unit, price, where, norm) in enumerate(GOODS):
                    if where != kind:
                        continue
                    rnd = random.Random(f"{sid}|{nm}|{at.date()}")
                    amount = round(norm * rnd.uniform(0.1, 1.4), 3)
                    if rnd.random() < 0.06:  # бывает минус — не провели приход
                        amount = -round(rnd.uniform(0.2, 2), 3)
                    data.append({"store": sid, "product": f"goods-{i}", "amount": amount,
                                 "sum": round(amount * price, 2)})
            return httpx.Response(200, json=data)
        if request.method == "GET" and path.startswith("/employees/attendance/department/"):
            return self._attendance(path.rsplit("/", 1)[-1], q, xml)
        if request.method == "GET" and path == "/v2/cashshifts/list":
            return self._cashshifts(q)
        return httpx.Response(404, text=f"В демо-режиме метод {request.method} {path} не реализован — "
                                         "он работает только с настоящим сервером iiko")

    def _attendance(self, dep_id: str, q, xml) -> httpx.Response:
        dep = next((d for d, i in self.dep_ids.items() if i == dep_id), None)
        if dep is None:
            return httpx.Response(404, text=f"Department {dep_id} not found")
        try:
            d1, d2 = date.fromisoformat(q.get("from", "")), date.fromisoformat(q.get("to", ""))
        except ValueError:
            return httpx.Response(400, text="from/to: expected yyyy-MM-dd")
        items = []
        now = self._now()
        for e in (x for x in self.employees if x["dep"] == dep):
            d = d1
            while d <= min(d2, self.today):
                rnd = random.Random(f"{e['id']}{d}")
                if rnd.random() < 0.7:
                    start = datetime(d.year, d.month, d.day, rnd.choice([9, 10, 11, 12]), rnd.choice([0, 5, 30]))
                    end = start + timedelta(hours=rnd.uniform(7, 12))
                    if d == self.today and end > now:
                        end = None  # сейчас на смене
                    if start > now:
                        d += timedelta(days=1)
                        continue
                    mins = int((end - start).total_seconds() // 60) if end else 0
                    items.append(
                        f"<attendance><id>att-{e['id']}-{d}</id><employeeId>{e['id']}</employeeId><roleId>r-"
                        f"{e['mainRoleCode'].lower()}</roleId><dateFrom>{start.isoformat()}+03:00</dateFrom>"
                        + (f"<dateTo>{end.isoformat(timespec='seconds')}+03:00</dateTo>" if end else "")
                        + f"<attendanceType>W</attendanceType><departmentId>{dep_id}</departmentId>"
                          f"<departmentName>{dep}</departmentName>"
                        + ("<paymentDetails>" if q.get("withPaymentDetails") == "true" else "<!--")
                        + f"<regularPayedMinutes>{mins}</regularPayedMinutes><regularPaymentSum>"
                          f"{round(mins / 60 * 1500, 2)}</regularPaymentSum><overtimePayedMinutes>0</overtimePayedMinutes>"
                          "<overtimePayedSum>0</overtimePayedSum><otherPaymentsSum>0</otherPaymentsSum>"
                        + ("</paymentDetails>" if q.get("withPaymentDetails") == "true" else "-->")
                        + "</attendance>")
                d += timedelta(days=1)
        return httpx.Response(200, headers=xml, text=f"<attendances>{''.join(items)}</attendances>")

    def _cashshifts(self, q) -> httpx.Response:
        try:
            d1, d2 = date.fromisoformat(q.get("openDateFrom", "")), date.fromisoformat(q.get("openDateTo", ""))
        except ValueError:
            return httpx.Response(400, text="openDateFrom/openDateTo обязательны: yyyy-MM-dd")
        ids = q.get_list("departmentId") or list(self.dep_ids.values())
        out, n = [], 500
        for dep, dep_id in self.dep_ids.items():
            if dep_id not in ids:
                continue
            emp_cash = self.emp_by_name.get("Орлова Ирина", {}).get("id")
            emp_mng = self.emp_by_name.get("Морозова Анна", {}).get("id")
            d = d1
            while d <= min(d2, self.today):
                rows = self._day(dep, d)
                total = sum(r["DishDiscountSumInt"] for r in rows)
                cash = round(sum(r["DishDiscountSumInt"] for r in rows if r["PayTypes"] == "Наличные"), 2)
                rnd = random.Random(f"shift{dep}{d}")
                diff = 0 if rnd.random() < 0.85 else round(rnd.choice([-1, 1]) * rnd.uniform(250, 4000), 2)
                n += 1
                out.append({"id": f"shift-{dep_id}-{d}", "sessionNumber": n, "cashRegNumber": int(dep_id[-1]),
                            "openDate": f"{d}T10:00:00", "closeDate": None if d == self.today else f"{d}T23:40:00",
                            "responsibleUserId": emp_cash, "managerId": emp_mng, "payOrders": round(total, 2),
                            "sessionStartCash": 0, "salesCash": cash, "salesCard": round(total - cash, 2),
                            "salesCredit": 0, "sumWriteoffOrders": 0, "payIn": 25000, "payOut": round(cash * 0.5, 2),
                            # как в настоящем iiko: остаток = ожидаемый + расхождение
                            "cashRemain": round(25000 + cash - round(cash * 0.5, 2) + diff, 2), "cashDiff": diff,
                            "sessionStatus": "OPEN" if d == self.today else
                            ("ACCEPTED" if d < self.today - timedelta(days=2) else "UNACCEPTED")})
                d += timedelta(days=1)
        return httpx.Response(200, json=out)


# ---------------------------------------------------------------- настоящий HTTP-сервер
class DemoServer:
    """Поднимает DemoIiko на настоящем HTTP-порту (по умолчанию 127.0.0.1, свободный порт)."""

    def __init__(self, demo: DemoIiko, host: str = "127.0.0.1", port: int = 0):
        self.demo = demo
        outer = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def _serve(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(n) if n else b""
                url = f"http://{self.headers.get('Host', 'localhost')}{self.path}"
                req = httpx.Request(self.command, url, headers=dict(self.headers.items()), content=body)
                resp = outer.demo.handler(req)
                data = resp.content
                self.send_response(resp.status_code)
                self.send_header("Content-Type", resp.headers.get("content-type", "text/plain; charset=utf-8"))
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = do_PUT = do_DELETE = _serve

            def log_message(self, *a):  # тихо
                pass

        self.httpd = ThreadingHTTPServer((host, port), H)
        self.httpd.daemon_threads = True
        self.url = f"http://{host}:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True, name="demo-iiko").start()

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


_servers: dict[tuple, DemoServer] = {}


def demo_server(departments: list[str] | None = None) -> DemoServer:
    """Один демо-сервер на процесс (бот и веб-приложение ходят в один и тот же «iiko»)."""
    key = tuple(departments or ())
    if key not in _servers:
        _servers[key] = DemoServer(DemoIiko(departments))
    return _servers[key]


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="Демо-сервер iiko с выдуманными данными")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8090)
    ap.add_argument("--departments", default="Ресторан А,Ресторан Б")
    a = ap.parse_args()
    srv = DemoServer(DemoIiko([d.strip() for d in a.departments.split(",") if d.strip()]), a.host, a.port)
    print(f"Демо-сервер iiko: {srv.url}\nВ .env: IIKO_DEMO=false, IIKO_URL={srv.url}, IIKO_LOGIN=demo, IIKO_PASSWORD=demo")
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        srv.stop()
