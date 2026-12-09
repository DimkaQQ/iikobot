"""Своя база истории продаж (SQLite): прошлые дни отвечаются из неё, а не из iiko.

Как устроено:
- Бот один раз загружает из iiko продажи за HISTORY_DAYS дней, а каждую ночь перезагружает последние дни
  (в iiko их иногда правят задним числом).
- Хранятся те же OLAP-строки, что отдаёт iiko, в нескольких разрезах: заказы, блюда, группы и категории блюд, удаления.
  Любой отчёт, который можно собрать сложением этих строк, берётся из базы — с теми же полями и фильтрами,
  что и в iiko. Что нельзя собрать (другие поля, фильтры) — как раньше, напрямую из iiko.
- День считается окончательным, если его загрузили не раньше чем через 2 дня после него. Вчера и сегодня
  всегда берутся из iiko: там цифры ещё меняются.
- Длинный период делится: окончательные дни — из базы, остальное — из iiko, строки складываются.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
import threading
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

DATE = "OpenDate.Typed"
NOT_DELETED = {"filterType": "IncludeValues", "values": ["NOT_DELETED"]}
DELETED_FILTERS = {
    "DeletedWithWriteoff": {"filterType": "IncludeValues", "values": ["DELETED_WITH_WRITEOFF", "DELETED_WITHOUT_WRITEOFF"]},
    "OrderDeleted": {"filterType": "IncludeValues", "values": ["NOT_DELETED", "DELETED"]},
}

# Разрезы, которые хранятся. dims — поля группировки, aggs — суммируемые показатели.
# Чеки складываются по строкам, только если в группировке есть поле, по которому заказ не делится:
# заказ с двумя десертами — один чек в группе «Десерты», но по чеку на каждое блюдо. Поэтому для групп
# и категорий блюд — свои таблицы (counts_need: без этого поля в группировке чеки из таблицы не берутся).
# Гости — только из orders, где строка = заказ целиком.
COUNTS = ("UniqOrderId.OrdersCount", "GuestNum")
TABLES: dict[str, dict[str, Any]] = {
    "orders": {
        "dims": ["Department", DATE, "OrderWaiter.Name", "HourOpen", "OrderType"],
        "aggs": ["UniqOrderId.OrdersCount", "GuestNum", "DishDiscountSumInt", "DishSumInt", "DiscountSum",
                 "DishAmountInt", "ProductCostBase.ProductCost"],
        "filters": {},
    },
    "items": {
        "dims": ["Department", DATE, "DishName", "DishGroup", "OrderWaiter.Name", "HourOpen"],
        "aggs": ["UniqOrderId.OrdersCount", "DishDiscountSumInt", "DishSumInt", "DiscountSum", "DishAmountInt",
                 "ProductCostBase.ProductCost"],
        "filters": {},
        "counts_need": ["DishName"],
    },
    "groups": {
        "dims": ["Department", DATE, "DishGroup", "OrderWaiter.Name", "HourOpen"],
        "aggs": ["UniqOrderId.OrdersCount", "DishDiscountSumInt", "DishSumInt", "DiscountSum", "DishAmountInt",
                 "ProductCostBase.ProductCost"],
        "filters": {},
        "counts_need": ["DishGroup"],
    },
    "categories": {
        "dims": ["Department", DATE, "DishCategory", "OrderWaiter.Name", "HourOpen"],
        "aggs": ["UniqOrderId.OrdersCount", "DishDiscountSumInt", "DishSumInt", "DiscountSum", "DishAmountInt",
                 "ProductCostBase.ProductCost"],
        "filters": {},
        "counts_need": ["DishCategory"],
    },
    "deleted": {
        "dims": ["Department", DATE, "OrderWaiter.Name", "DishName", "DeletedWithWriteoff"],
        "aggs": ["DishSumInt", "DishAmountInt"],
        "filters": DELETED_FILTERS,
    },
}
FINAL_AFTER_DAYS = 2


def _q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _same_filter(a: Any, b: Any) -> bool:
    return (isinstance(a, dict) and isinstance(b, dict) and a.get("filterType") == b.get("filterType")
            and sorted(map(str, a.get("values") or [])) == sorted(map(str, b.get("values") or [])))


class HistoryStore:
    def __init__(self, path: str | Path = "data/iikobot.db"):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(self.path, check_same_thread=False)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._lock = threading.Lock()
        with self._lock, self._db:
            self._db.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")
            self._db.execute("CREATE TABLE IF NOT EXISTS synced (tbl TEXT, day TEXT, synced_on TEXT, "
                             "PRIMARY KEY (tbl, day))")
            for name, t in TABLES.items():
                want = ["_day"] + t["dims"] + t["aggs"]
                have = [r[1] for r in self._db.execute(f"PRAGMA table_info({_q('t_' + name)})")]
                if have and have != want:       # разрез изменился в новой версии — загрузим заново
                    self._db.execute(f"DROP TABLE {_q('t_' + name)}")
                    self._db.execute("DELETE FROM synced WHERE tbl=?", (name,))
                    self._db.execute("DELETE FROM meta WHERE key=?", (f"table:{name}",))
                cols = ", ".join([f"{_q(d)} TEXT" for d in t["dims"]] + [f"{_q(a)} REAL" for a in t["aggs"]])
                self._db.execute(f"CREATE TABLE IF NOT EXISTS {_q('t_' + name)} (_day TEXT, {cols})")
                self._db.execute(f"CREATE INDEX IF NOT EXISTS {_q('i_' + name)} ON {_q('t_' + name)} (_day)")

    # ---------- служебное
    def meta(self, key: str, default: Any = None) -> Any:
        row = self._db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def set_meta(self, key: str, value: Any) -> None:
        with self._lock, self._db:
            self._db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, json.dumps(value, ensure_ascii=False)))

    def close(self) -> None:
        self._db.close()

    def has_data(self) -> bool:
        return self._db.execute("SELECT 1 FROM synced LIMIT 1").fetchone() is not None

    def reset(self) -> None:
        """Стереть всю историю — например, после перехода с демо на настоящий iiko."""
        with self._lock, self._db:
            for name in TABLES:
                self._db.execute(f"DELETE FROM {_q('t_' + name)}")
                self._db.execute("DELETE FROM meta WHERE key=?", (f"table:{name}",))
            self._db.execute("DELETE FROM synced")

    def check_source(self, source: str) -> bool:
        """База помнит, из какого iiko загружена. Источник другой (или неизвестен, а данные есть) — история
        стирается и загрузится заново: иначе прошлые дни отвечались бы чужими (например, демо) цифрами.
        True — если пришлось стереть."""
        old = self.meta("source")
        wiped = old != source and (old is not None or self.has_data())
        if wiped:
            log.warning("база истории была из «%s», теперь iiko «%s» — стираю и загружаю заново", old or "?", source)
            self.reset()
        if old != source:
            self.set_meta("source", source)
        return wiped

    # ---------- какие запросы можно ответить из базы
    def plan(self, report_type: str, group_by: list[str], aggs: list[str],
             filters: dict[str, Any] | None) -> tuple[str, dict[str, Any]] | None:
        """Таблица, из которой можно собрать этот OLAP-запрос, и оставшиеся фильтры; иначе None."""
        if report_type != "SALES":
            return None
        filters = dict(filters or {})
        deleted = "DeletedWithWriteoff" in filters or "OrderDeleted" in filters
        for name, t in TABLES.items():
            info = self.meta(f"table:{name}")
            if not info:
                continue
            if deleted != bool(t["filters"]):
                continue
            rest = dict(filters)
            if deleted:
                if not all(_same_filter(rest.pop(k, None), v) for k, v in t["filters"].items()):
                    continue
            dims, have = set(info["dims"]), set(info["aggs"])
            if not set(group_by) <= dims or not set(aggs) <= have:
                continue
            if set(aggs) & set(COUNTS) and not set(t.get("counts_need", [])) <= set(group_by):
                continue
            ok = True
            for f, flt in rest.items():
                if f not in dims or not isinstance(flt, dict) or flt.get("filterType") not in ("IncludeValues", "ExcludeValues"):
                    ok = False
                    break
            if not ok:
                continue
            # подразделения: из базы — только если загружали именно их (или все)
            synced = info.get("departments")
            if synced != "*":
                want = rest.get("Department")
                if not want or want.get("filterType") != "IncludeValues" or \
                        not set(map(str, want.get("values") or [])) <= set(synced or []):
                    continue
            return name, rest
        return None

    def final_until(self, table: str, d1: date, d2: date, today: date | None = None) -> date | None:
        """Последний день X, такой что все дни d1..X загружены окончательно; None — если d1 ещё не готов."""
        today = today or date.today()
        last_final = today - timedelta(days=FINAL_AFTER_DAYS)
        end = min(d2, last_final)
        if end < d1:
            return None
        rows = self._db.execute("SELECT day, synced_on FROM synced WHERE tbl=? AND day BETWEEN ? AND ?",
                                (table, d1.isoformat(), end.isoformat())).fetchall()
        final = {d for d, on in rows if (date.fromisoformat(on) - date.fromisoformat(d)).days >= FINAL_AFTER_DAYS}
        cut, cur = None, d1
        while cur <= end and cur.isoformat() in final:
            cut, cur = cur, cur + timedelta(days=1)
        return cut

    def query(self, table: str, group_by: list[str], aggs: list[str], filters: dict[str, Any],
              d1: date, d2: date) -> list[dict[str, Any]]:
        where, params = ["_day BETWEEN ? AND ?"], [d1.isoformat(), d2.isoformat()]
        for f, flt in filters.items():
            vals = [str(v) for v in flt.get("values") or []]
            if not vals:
                where.append("0" if flt["filterType"] == "IncludeValues" else "1")
                continue
            op = "IN" if flt["filterType"] == "IncludeValues" else "NOT IN"
            where.append(f"COALESCE({_q(f)}, 'None') {op} ({', '.join('?' * len(vals))})")
            params += vals
        sel = [_q(g) for g in group_by] + [f"SUM({_q(a)})" for a in aggs]
        sql = f"SELECT {', '.join(sel)} FROM {_q('t_' + table)} WHERE {' AND '.join(where)}"
        if group_by:
            sql += " GROUP BY " + ", ".join(_q(g) for g in group_by)
        out = []
        for r in self._db.execute(sql, params).fetchall():
            row = dict(zip(group_by, r[:len(group_by)]))
            for a, v in zip(aggs, r[len(group_by):]):
                v = v or 0
                row[a] = int(v) if a in ("UniqOrderId.OrdersCount", "GuestNum") else round(v, 4)
            out.append(row)
        if not group_by and out and all(out[0][a] == 0 for a in aggs) and not self._has_rows(table, d1, d2):
            return []       # как iiko: за период без продаж строк нет
        return out

    def _has_rows(self, table: str, d1: date, d2: date) -> bool:
        return bool(self._db.execute(f"SELECT 1 FROM {_q('t_' + table)} WHERE _day BETWEEN ? AND ? LIMIT 1",
                                     (d1.isoformat(), d2.isoformat())).fetchone())

    # ---------- запись
    def replace_days(self, table: str, d1: date, d2: date, rows: list[dict[str, Any]], info: dict) -> None:
        t = TABLES[table]
        today = date.today().isoformat()
        with self._lock, self._db:
            self._db.execute(f"DELETE FROM {_q('t_' + table)} WHERE _day BETWEEN ? AND ?", (d1.isoformat(), d2.isoformat()))
            cols = ["_day"] + t["dims"] + t["aggs"]
            sql = f"INSERT INTO {_q('t_' + table)} ({', '.join(_q(c) for c in cols)}) VALUES ({', '.join('?' * len(cols))})"
            batch = []
            for r in rows:
                day = str(r.get(DATE) or "")[:10]
                batch.append([day] + [None if r.get(d) is None else str(r.get(d)) for d in t["dims"]]
                             + [r.get(a) for a in t["aggs"]])
            self._db.executemany(sql, batch)
            cur = d1
            while cur <= d2:
                self._db.execute("INSERT OR REPLACE INTO synced VALUES (?, ?, ?)", (table, cur.isoformat(), today))
                cur += timedelta(days=1)
            self._db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)",
                             (f"table:{table}", json.dumps(info, ensure_ascii=False)))

    def status(self) -> dict[str, Any]:
        out = {}
        for name in TABLES:
            r = self._db.execute("SELECT MIN(day), MAX(day), COUNT(*) FROM synced WHERE tbl=?", (name,)).fetchone()
            n = self._db.execute(f"SELECT COUNT(*) FROM {_q('t_' + name)}").fetchone()[0]
            out[name] = {"с": r[0], "по": r[1], "дней": r[2], "строк": n}
        return out


class HistorySync:
    """Загружает историю из iiko в базу: один раз за HISTORY_DAYS дней, потом каждую ночь — последние дни."""

    def __init__(self, iiko: Any, store: HistoryStore, departments: list[str] | None):
        self.iiko = iiko
        self.store = store
        self.departments = sorted(set(departments or [])) or None
        self.days = int(os.getenv("HISTORY_DAYS", "400") or 400)
        self.pause = float(os.getenv("HISTORY_PAUSE_SECONDS", "1") or 0)
        # последние N дней перезагружаются каждую ночь: накладные и исправления задним числом
        # меняют себестоимость и заказы в iiko — база должна это подхватить
        self.refresh = max(FINAL_AFTER_DAYS, int(os.getenv("HISTORY_REFRESH_DAYS", "45") or 45))
        self.running = False

    async def sync_range(self, table: str, d1: date, d2: date) -> int:
        t = TABLES[table]
        cols = await self.iiko.olap_columns("SALES")
        alias = getattr(self.iiko, "_alias", lambda f, c: f)
        dims = [d for d in t["dims"] if alias(d, cols) in cols and cols[alias(d, cols)].get("groupingAllowed")]
        aggs = [a for a in t["aggs"] if alias(a, cols) in cols and cols[alias(a, cols)].get("aggregationAllowed")]
        if DATE not in dims or not aggs:
            raise RuntimeError(f"в iiko нет полей для таблицы {table}")
        filters = dict(t["filters"])
        if self.departments:
            filters["Department"] = {"filterType": "IncludeValues", "values": self.departments}
        rows = await self.iiko.olap_remote("SALES", dims, aggs, d1, d2, filters)
        info = {"dims": dims, "aggs": aggs, "departments": self.departments or "*", "updated": int(time.time())}
        self.store.replace_days(table, d1, d2, rows, info)
        return len(rows)

    async def run_once(self, today: date | None = None) -> dict[str, int]:
        """Загружает недостающие и неокончательные дни (от новых к старым), по месяцу за запрос."""
        from .iiko_client import month_chunks
        today = today or date.today()
        start, end = today - timedelta(days=self.days), today - timedelta(days=1)
        loaded: dict[str, int] = {}
        for table in TABLES:
            chunks = list(reversed(month_chunks(start, end)))
            for a, b in chunks:
                if b < today - timedelta(days=self.refresh) and self.store.final_until(table, a, b, today) == min(b, today - timedelta(days=FINAL_AFTER_DAYS)) \
                        and b <= today - timedelta(days=FINAL_AFTER_DAYS):
                    continue   # весь кусок уже окончательный
                try:
                    loaded[table] = loaded.get(table, 0) + await self.sync_range(table, a, b)
                except Exception as e:
                    log.warning("история %s %s—%s не загружена: %s", table, a, b, e)
                    break
                if self.pause:
                    await asyncio.sleep(self.pause)
        return loaded

    async def run_forever(self) -> None:
        """Сразу догружает историю, потом каждую ночь в HISTORY_SYNC_TIME (по умолчанию 05:00)."""
        self.running = True
        hh, mm = map(int, os.getenv("HISTORY_SYNC_TIME", "05:00").split(":"))
        while True:
            try:
                loaded = await self.run_once()
                log.info("история продаж обновлена: %s; в базе: %s", loaded, self.store.status())
            except Exception:
                log.exception("загрузка истории")
            now = datetime.now()
            nxt = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
            if nxt <= now:
                nxt += timedelta(days=1)
            await asyncio.sleep((nxt - now).total_seconds())


def merge_rows(parts: list[list[dict[str, Any]]], group_by: list[str], aggs: list[str]) -> list[dict[str, Any]]:
    """Складывает строки OLAP с одинаковой группировкой (так же, как куски по месяцам)."""
    merged: dict[tuple, dict[str, Any]] = {}
    for rows in parts:
        for r in rows:
            k = tuple(str(r.get(f)) for f in group_by)
            if k not in merged:
                merged[k] = dict(r)
            else:
                for a in aggs:
                    merged[k][a] = (merged[k].get(a) or 0) + (r.get(a) or 0)
    return list(merged.values())
