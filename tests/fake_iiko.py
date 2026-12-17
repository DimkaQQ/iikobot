"""Поддельный сервер iiko для тестов (httpx.MockTransport)."""
import hashlib
import json

import httpx

DEPARTMENTS_XML = """<corporateItemDtos>
<corporateItemDto><id>d1</id><parentId>j1</parentId><code>1</code><name>Ресторан А</name><type>DEPARTMENT</type></corporateItemDto>
<corporateItemDto><id>d2</id><parentId>j1</parentId><code>2</code><name>Ресторан Б</name><type>DEPARTMENT</type></corporateItemDto>
<corporateItemDto><id>d3</id><parentId>j2</parentId><code>3</code><name>Чужой ресторан</name><type>DEPARTMENT</type></corporateItemDto>
</corporateItemDtos>"""

EMPLOYEES_XML = """<employees>
<employee><id>e1</id><code>101</code><name>Иванова Анна</name><mainRoleCode>WTR</mainRoleCode><departmentCodes>1</departmentCodes><deleted>false</deleted><pinCode>1234</pinCode></employee>
<employee><id>e2</id><code>102</code><name>Петров Олег</name><mainRoleCode>CK</mainRoleCode><departmentCodes>2</departmentCodes><deleted>false</deleted></employee>
<employee><id>e3</id><code>103</code><name>Сидоров Иван</name><mainRoleCode>WTR</mainRoleCode><departmentCodes>3</departmentCodes><deleted>false</deleted></employee>
<employee><id>e4</id><code>104</code><name>Уволенный</name><mainRoleCode>WTR</mainRoleCode><departmentCodes>1</departmentCodes><deleted>true</deleted></employee>
</employees>"""

ROLES_XML = """<roles><role><id>r1</id><code>WTR</code><name>Официант</name></role><role><id>r2</id><code>CK</code><name>Повар</name></role></roles>"""

COLUMNS = {f: {"name": f, "type": "AMOUNT", "aggregationAllowed": True, "groupingAllowed": False, "filteringAllowed": True}
           for f in ["DishDiscountSumInt", "DishSumInt", "DiscountSum", "DishAmountInt", "UniqOrderId.OrdersCount", "GuestNum"]}
COLUMNS.update({f: {"name": f, "type": "STRING", "aggregationAllowed": False, "groupingAllowed": True, "filteringAllowed": True}
                for f in ["Department", "DishName", "DishGroup", "DishCategory", "OrderWaiter.Name", "Cashier", "HourOpen",
                          "DayOfWeekOpen", "OpenDate.Typed", "PayTypes", "OrderType", "OrderDeleted", "DeletedWithWriteoff"]})

PASSWORD = "secret"


ATTENDANCE_XML = """<?xml version="1.0" encoding="UTF-8"?><attendances>
<attendance><id>a1</id><employeeId>e1</employeeId><roleId>r1</roleId><dateFrom>2026-12-01T10:00:00+03:00</dateFrom>
<dateTo>2026-12-01T18:30:00+03:00</dateTo><attendanceType>W</attendanceType><departmentId>d1</departmentId><departmentName>Ресторан А</departmentName>
<paymentDetails><regularPayedMinutes>510</regularPayedMinutes><regularPaymentSum>2550</regularPaymentSum><overtimePayedMinutes>0</overtimePayedMinutes><overtimePayedSum>0</overtimePayedSum><otherPaymentsSum>0</otherPaymentsSum></paymentDetails></attendance>
<attendance><id>a2</id><employeeId>e1</employeeId><roleId>r1</roleId><dateFrom>2026-12-02T10:00:00+03:00</dateFrom>
<attendanceType>W</attendanceType><departmentId>d1</departmentId><departmentName>Ресторан А</departmentName></attendance>
</attendances>"""

CASHSHIFTS = [
    {"id": "s1", "sessionNumber": 583, "cashRegNumber": 1, "openDate": "2026-12-01T09:56:32", "closeDate": "2026-12-01T22:28:18",
     "responsibleUser": "e1", "managerId": "e2", "payOrders": 21351, "salesCash": 9787, "salesCredit": 0, "salesCard": 11564,
     "sumWriteoffOrders": 0, "payIn": 2000, "payOut": 0, "cashDiff": 0, "sessionStatus": "ACCEPTED"},
    {"id": "s2", "sessionNumber": 584, "cashRegNumber": 1, "openDate": "2026-12-02T09:50:00", "closeDate": "2026-12-02T23:00:00",
     "responsibleUser": "e1", "managerId": "e2", "payOrders": 30000, "salesCash": 10000, "salesCredit": 0, "salesCard": 20000,
     "sumWriteoffOrders": 500, "payIn": 0, "payOut": 1000, "cashDiff": -150, "sessionStatus": "UNACCEPTED"},
    # как в настоящей сети: смену не приняли и наличные не пересчитали — остаток 0, «расхождение» = минус вся наличность
    {"id": "s3", "sessionNumber": 585, "cashRegNumber": 1, "openDate": "2026-12-02T10:00:00", "closeDate": "2026-12-02T22:00:00",
     "responsibleUserId": "e1", "managerId": "e2", "payOrders": 5000, "salesCash": 4000, "salesCredit": 0, "salesCard": 1000,
     "sumWriteoffOrders": 0, "sessionStartCash": 0, "payIn": 0, "payOut": 1000, "cashRemain": 0, "cashDiff": -3000,
     "sessionStatus": "UNACCEPTED"},
]


class FakeIiko:
    def __init__(self):
        self.calls = []
        self.olap_requests = []
        self.auth_calls = 0
        self.expire_next = False

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/resto/api")
        q = request.url.params
        if path == "/auth":
            self.auth_calls += 1
            if q.get("pass") != hashlib.sha1(PASSWORD.encode()).hexdigest():
                return httpx.Response(401, text="bad")
            return httpx.Response(200, text=f"token{self.auth_calls}")
        if path == "/logout":
            return httpx.Response(200)
        if self.expire_next:
            self.expire_next = False
            return httpx.Response(401, text="expired")
        if not q.get("key", "").startswith("token"):
            return httpx.Response(401)
        if path == "/corporation/departments":
            return httpx.Response(200, text=DEPARTMENTS_XML)
        if path == "/employees":
            return httpx.Response(200, text=EMPLOYEES_XML)
        if path == "/employees/roles":
            return httpx.Response(200, text=ROLES_XML)
        if path.startswith("/employees/attendance/department/"):
            self.calls.append((path, list(q.multi_items())))
            return httpx.Response(200, headers={"content-type": "application/xml"}, text=ATTENDANCE_XML)
        if path == "/v2/cashshifts/list":
            self.calls.append((path, list(q.multi_items())))
            return httpx.Response(200, json=CASHSHIFTS)
        if path == "/v2/documents/writeoff":
            self.calls.append((path, list(q.multi_items())))
            return httpx.Response(200, json={"response": [{"id": "w1", "documentNumber": "17", "status": "PROCESSED"}]})
        if path == "/v2/reports/olap/columns":
            return httpx.Response(200, json=COLUMNS)
        if path == "/v2/reports/olap":
            body = json.loads(request.content)
            self.olap_requests.append(body)
            return httpx.Response(200, json={"data": self.olap_data(body)})
        return httpx.Response(404, text="not found")

    def olap_data(self, body):
        period = body["filters"]["OpenDate.Typed"]["from"][:10]
        k = 1.0 if period >= "2026-12-01" else 0.5   # «предыдущий период» вдвое меньше
        deps = body["filters"].get("Department", {}).get("values", ["Ресторан А", "Ресторан Б"])
        gb = body["groupByRowFields"]
        if gb == ["Department"]:
            return [{"Department": d, "DishDiscountSumInt": 100000 * k, "DishSumInt": 110000 * k,
                     "DiscountSum": 10000 * k, "DishAmountInt": 400 * k, "UniqOrderId.OrdersCount": 50 * k,
                     "GuestNum": 80 * k} for d in deps]
        if gb[0] == "OrderWaiter.Name" and "DishGroup" in body["filters"]:     # допродажи: строки по позициям
            return [{"OrderWaiter.Name": "Иванова Анна", "DishName": "Торт", "DishDiscountSumInt": 15000,
                     "DishAmountInt": 30}]
        if gb == ["OrderWaiter.Name"]:
            return [{"OrderWaiter.Name": "Иванова Анна", "DishDiscountSumInt": 60000, "DishAmountInt": 240,
                     "UniqOrderId.OrdersCount": 30, "GuestNum": 50, "DiscountSum": 1000},
                    {"OrderWaiter.Name": "Петров Олег", "DishDiscountSumInt": 40000, "DishAmountInt": 160,
                     "UniqOrderId.OrdersCount": 20, "GuestNum": 30, "DiscountSum": 0}]
        if gb == ["DishName", "DishGroup"]:
            return [{"DishName": n, "DishGroup": g, "DishDiscountSumInt": rv, "DishAmountInt": q}
                    for n, g, rv, q in [("Стейк", "Горячее", 70000, 35), ("Борщ", "Супы", 20000, 100),
                                        ("Морс", "Напитки", 6000, 120), ("Салат", "Салаты", 3000, 10),
                                        ("Тартар", "Горячее", 1000, 2)]]
        if gb == ["OrderWaiter.Name", "DeletedWithWriteoff"]:
            assert "DELETED_WITH_WRITEOFF" in body["filters"]["DeletedWithWriteoff"]["values"]
            return [{"OrderWaiter.Name": "Петров Олег", "DeletedWithWriteoff": "DELETED_WITHOUT_WRITEOFF",
                     "DishSumInt": 4500, "DishAmountInt": 3}]
        if gb == ["DishName"]:
            if k < 1:  # прошлый период: борщ продавался так же, был ещё «Окрошка»
                return [{"DishName": "Борщ", "DishDiscountSumInt": 30000, "DishAmountInt": 100, "UniqOrderId.OrdersCount": 90},
                        {"DishName": "Окрошка", "DishDiscountSumInt": 5000, "DishAmountInt": 20, "UniqOrderId.OrdersCount": 20}]
            return [{"DishName": "Борщ", "DishDiscountSumInt": 30000, "DishAmountInt": 100, "UniqOrderId.OrdersCount": 90},
                    {"DishName": "Стейк", "DishDiscountSumInt": 70000, "DishAmountInt": 35, "UniqOrderId.OrdersCount": 35}]
        return []

    def client(self, **kw):
        from iikobot.iiko_client import IikoClient
        return IikoClient("https://fake.iiko.it", "api", kw.get("password", PASSWORD),
                          transport=httpx.MockTransport(self.handler))
