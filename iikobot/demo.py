"""Демо-режим: встроенный «iiko» с выдуманными, но правдоподобными данными двух ресторанов.

Нужен, чтобы проверить бота в Telegram без доступа к настоящему iiko. Включается IIKO_DEMO=true.
Все ответы бота в этом режиме помечаются «ДЕМО-ДАННЫЕ».
"""
from __future__ import annotations

import json
import random
from datetime import date, datetime, timedelta
from functools import lru_cache

import httpx

DEMO_PASSWORD = "demo"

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
}
OTHER_STAFF = [("Кузнецов Игорь", "CK", "Повар"), ("Попова Ольга", "CK", "Повар"), ("Лебедев Сергей", "BAR", "Бармен"),
               ("Морозова Анна", "MNG", "Управляющий"), ("Орлова Ирина", "CSH", "Кассир")]
PAYTYPES = [("Банковские карты", 0.72), ("Наличные", 0.2), ("СБП", 0.08)]


def _norm(name: str) -> str:
    return name


class DemoIiko:
    def __init__(self, departments: list[str] | None = None, today: date | None = None):
        deps = list(dict.fromkeys(departments or ["Ресторан А", "Ресторан Б"]))[:2]
        while len(deps) < 2:
            deps.append("Ресторан Б" if deps[0] != "Ресторан Б" else "Ресторан А")
        self.deps = deps
        self.waiters = {deps[0]: WAITERS["Ресторан А"], deps[1]: WAITERS["Ресторан Б"]}
        self.today = today or date.today()
        self.dep_ids = {deps[0]: "dep-1", deps[1]: "dep-2", "Другой ресторан группы": "dep-3"}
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

    # ------------------------------------------------------------ данные продаж
    @lru_cache(maxsize=800)
    def _day(self, dep: str, d: date) -> tuple:
        if d > self.today:
            return ()
        rnd = random.Random(f"{dep}|{d.isoformat()}")
        base = 95 if dep == self.deps[0] else 70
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
                    "OrderWaiter.Name": waiter, "Cashier": "Орлова Ирина", "HourOpen": f"{hour:02d}",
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

    def _olap(self, body: dict) -> list[dict]:
        f = body.get("filters", {})
        dr = f.get("OpenDate.Typed") or {}
        d1 = date.fromisoformat(str(dr.get("from", self.today.isoformat()))[:10])
        d2 = date.fromisoformat(str(dr.get("to", self.today.isoformat()))[:10])
        deps = f.get("Department", {}).get("values") or self.deps
        rows = []
        d = d1
        while d <= d2:
            for dep in deps:
                if dep in self.deps:
                    rows.extend(self._day(dep, d))
            d += timedelta(days=1)
        for field, flt in f.items():
            if flt.get("filterType") in ("IncludeValues", "ExcludeValues") and field != "Department":
                vals = set(flt.get("values", []))
                inc = flt["filterType"] == "IncludeValues"
                rows = [r for r in rows if (r.get(field) in vals) == inc]
        groups: dict[tuple, dict] = {}
        gb, aggs = body.get("groupByRowFields", []), body.get("aggregateFields", [])
        for r in rows:
            key = tuple(r.get(g) for g in gb)
            acc = groups.setdefault(key, {"_orders": {}, **{a: 0 for a in aggs}})
            acc["_orders"][r["_order"]] = r["_guests"]
            for a in aggs:
                if a in ("UniqOrderId.OrdersCount", "GuestNum"):
                    continue
                acc[a] = round(acc[a] + r.get(a, 0), 2)
        out = []
        for key, acc in groups.items():
            row = dict(zip(gb, key))
            for a in aggs:
                if a == "UniqOrderId.OrdersCount":
                    row[a] = len(acc["_orders"])
                elif a == "GuestNum":
                    row[a] = sum(acc["_orders"].values())
                else:
                    row[a] = acc[a]
            out.append(row)
        return out

    # ------------------------------------------------------------ HTTP
    def handler(self, request: httpx.Request) -> httpx.Response:
        import hashlib
        path = request.url.path.removeprefix("/resto/api")
        q = request.url.params
        if path == "/auth":
            if q.get("pass") != hashlib.sha1(DEMO_PASSWORD.encode()).hexdigest():
                return httpx.Response(401, text="Неверный логин или пароль (демо: любой логин, пароль demo)")
            return httpx.Response(200, text="demo-token")
        if path == "/logout":
            return httpx.Response(200)
        xml = {"content-type": "application/xml"}
        if path == "/corporation/departments":
            items = "".join(
                f"<corporateItemDto><id>{i}</id><parentId>jur-1</parentId><code>{n + 1}</code><name>{d}</name>"
                f"<type>DEPARTMENT</type></corporateItemDto>"
                for n, (d, i) in enumerate(self.dep_ids.items()))
            items += "<corporateItemDto><id>jur-1</id><code>0</code><name>ООО Ресторанная группа</name><type>JURPERSON</type></corporateItemDto>"
            return httpx.Response(200, headers=xml, text=f"<corporateItemDtos>{items}</corporateItemDtos>")
        if path == "/corporation/stores":
            items = "".join(f"<corporateItemDto><id>store-{n}</id><name>{d}: {s}</name><type>STORE</type></corporateItemDto>"
                            for n, (d, s) in enumerate([(self.deps[0], "Кухня"), (self.deps[0], "Бар"),
                                                        (self.deps[1], "Кухня"), (self.deps[1], "Бар")]))
            return httpx.Response(200, headers=xml, text=f"<corporateItemDtos>{items}</corporateItemDtos>")
        if path == "/employees":
            codes = {self.deps[0]: "1", self.deps[1]: "2"}
            items = "".join(f"<employee><id>{e['id']}</id><code>{e['code']}</code><name>{e['name']}</name>"
                            f"<mainRoleCode>{e['mainRoleCode']}</mainRoleCode><departmentCodes>{codes[e['dep']]}"
                            f"</departmentCodes><deleted>false</deleted><employee>true</employee></employee>"
                            for e in self.employees)
            return httpx.Response(200, headers=xml, text=f"<employees>{items}</employees>")
        if path == "/employees/roles":
            roles = [("r-wtr", "WTR", "Официант"), ("r-ck", "CK", "Повар"), ("r-bar", "BAR", "Бармен"),
                     ("r-mng", "MNG", "Управляющий"), ("r-csh", "CSH", "Кассир")]
            items = "".join(f"<role><id>{i}</id><code>{c}</code><name>{n}</name></role>" for i, c, n in roles)
            return httpx.Response(200, headers=xml, text=f"<roles>{items}</roles>")
        if path == "/v2/entities/products/group/list":
            groups = sorted({m[1] for m in MENU})
            return httpx.Response(200, json=[{"id": f"grp-{g}", "name": g} for g in groups])
        if path == "/v2/entities/products/list":
            prods = [{"id": f"prod-{i}", "name": m[0], "num": f"{1000 + i}", "code": str(i + 1), "type": "DISH",
                      "parent": f"grp-{m[1]}", "mainUnit": "порц", "defaultSalePrice": m[3], "deleted": False}
                     for i, m in enumerate(MENU)]
            prods += [{"id": "goods-1", "name": "Лосось охлаждённый", "num": "G1", "type": "GOODS", "parent": None,
                       "mainUnit": "кг", "deleted": False},
                      {"id": "goods-2", "name": "Говядина вырезка", "num": "G2", "type": "GOODS", "parent": None,
                       "mainUnit": "кг", "deleted": False},
                      {"id": "goods-3", "name": "Сливки 33%", "num": "G3", "type": "GOODS", "parent": None,
                       "mainUnit": "л", "deleted": False}]
            return httpx.Response(200, json=prods)
        if path == "/v2/reports/olap/columns":
            cols = {}
            for f in ["Department", "DishName", "DishGroup", "DishCategory", "OrderWaiter.Name", "Cashier", "HourOpen",
                      "DayOfWeekOpen", "OpenDate.Typed", "PayTypes", "OrderType", "OrderDiscount.Type",
                      "DeletedWithWriteoff", "OrderDeleted"]:
                cols[f] = {"name": f, "type": "STRING", "aggregationAllowed": False, "groupingAllowed": True,
                           "filteringAllowed": True, "tags": []}
            for f, nm in [("DishSumInt", "Сумма без скидки"), ("DishDiscountSumInt", "Сумма со скидкой"),
                          ("DiscountSum", "Сумма скидки"), ("DishAmountInt", "Количество блюд"),
                          ("UniqOrderId.OrdersCount", "Заказов"), ("GuestNum", "Количество гостей"),
                          ("ProductCostBase.ProductCost", "Себестоимость")]:
                cols[f] = {"name": nm, "type": "AMOUNT", "aggregationAllowed": True, "groupingAllowed": False,
                           "filteringAllowed": True, "tags": []}
            if q.get("reportType") != "SALES":
                return httpx.Response(200, json={})
            return httpx.Response(200, json=cols)
        if path == "/v2/reports/olap":
            body = json.loads(request.content)
            if body.get("reportType") != "SALES":
                return httpx.Response(400, text="В демо-режиме есть только отчёт по продажам (SALES)")
            return httpx.Response(200, json={"data": self._olap(body)})
        if path == "/v2/reports/balance/stores":
            rnd = random.Random(q.get("timestamp", "")[:10])
            data = [{"store": f"store-{s}", "product": p, "amount": round(rnd.uniform(-1.5, 12), 2),
                     "sum": round(rnd.uniform(-900, 9000), 2)}
                    for s in (0, 2) for p in ("goods-1", "goods-2", "goods-3")]
            return httpx.Response(200, json=data)
        if path.startswith("/employees/attendance/department/"):
            dep_id = path.rsplit("/", 1)[-1]
            dep = next((d for d, i in self.dep_ids.items() if i == dep_id), None)
            d1, d2 = date.fromisoformat(q.get("from")), date.fromisoformat(q.get("to"))
            items = []
            for e in (x for x in self.employees if x["dep"] == dep):
                d = d1
                while d <= min(d2, self.today):
                    rnd = random.Random(f"{e['id']}{d}")
                    if rnd.random() < 0.7:
                        start = datetime(d.year, d.month, d.day, rnd.choice([9, 10, 11, 12]), rnd.choice([0, 5, 30]))
                        end = start + timedelta(hours=rnd.uniform(7, 12)) if d < self.today else None
                        mins = int((end - start).total_seconds() // 60) if end else 0
                        items.append(
                            f"<attendance><id>att-{e['id']}-{d}</id><employeeId>{e['id']}</employeeId><roleId>r-"
                            f"{e['mainRoleCode'].lower()}</roleId><dateFrom>{start.isoformat()}+03:00</dateFrom>"
                            + (f"<dateTo>{end.isoformat(timespec='seconds')}+03:00</dateTo>" if end else "")
                            + f"<attendanceType>W</attendanceType><departmentId>{dep_id}</departmentId>"
                              f"<departmentName>{dep}</departmentName><paymentDetails><regularPayedMinutes>{mins}"
                              f"</regularPayedMinutes><regularPaymentSum>{round(mins / 60 * 300, 2)}</regularPaymentSum>"
                              "<overtimePayedMinutes>0</overtimePayedMinutes><overtimePayedSum>0</overtimePayedSum>"
                              "<otherPaymentsSum>0</otherPaymentsSum></paymentDetails></attendance>")
                    d += timedelta(days=1)
            return httpx.Response(200, headers=xml, text=f"<attendances>{''.join(items)}</attendances>")
        if path == "/v2/cashshifts/list":
            d1, d2 = date.fromisoformat(q.get("openDateFrom")), date.fromisoformat(q.get("openDateTo"))
            ids = q.get_list("departmentId") or list(self.dep_ids.values())[:2]
            out, n = [], 500
            for dep, dep_id in self.dep_ids.items():
                if dep_id not in ids or dep not in self.deps:
                    continue
                d = d1
                while d <= min(d2, self.today):
                    rows = self._day(dep, d)
                    total = sum(r["DishDiscountSumInt"] for r in rows)
                    cash = round(sum(r["DishDiscountSumInt"] for r in rows if r["PayTypes"] == "Наличные"), 2)
                    rnd = random.Random(f"shift{dep}{d}")
                    diff = 0 if rnd.random() < 0.85 else round(rnd.choice([-1, 1]) * rnd.uniform(50, 800), 2)
                    n += 1
                    out.append({"id": f"shift-{dep_id}-{d}", "sessionNumber": n, "cashRegNumber": 1 if dep_id == "dep-1" else 2,
                                "openDate": f"{d}T10:00:00", "closeDate": None if d == self.today else f"{d}T23:40:00",
                                "responsibleUser": "emp-12", "managerId": "emp-11", "payOrders": round(total, 2),
                                "salesCash": cash, "salesCard": round(total - cash, 2), "salesCredit": 0,
                                "sumWriteoffOrders": 0, "payIn": 5000, "payOut": round(cash * 0.5, 2), "cashDiff": diff,
                                "sessionStatus": "OPEN" if d == self.today else ("ACCEPTED" if d < self.today - timedelta(days=2) else "UNACCEPTED")})
                    d += timedelta(days=1)
            return httpx.Response(200, json=out)
        return httpx.Response(404, text=f"В демо-режиме метод {request.method} {path} не реализован — "
                                         "он работает только с настоящим сервером iiko")
