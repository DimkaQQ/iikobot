"""Выгрузка в Google Таблицы и графики.

Важно: и таблицы, и графики строятся из СОХРАНЁННЫХ результатов запросов к iiko (по result_id),
а не из текста, который пишет модель. Так цифры в таблице гарантированно совпадают с iiko.
"""
from __future__ import annotations

import asyncio
import io
import json
import os
from datetime import date, datetime
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------- таблицы из результата


def _is_scalar(v: Any) -> bool:
    return v is None or isinstance(v, (str, int, float, bool))


def _flat(d: dict[str, Any], prefix: str = "") -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in d.items():
        key = f"{prefix}{k}"
        if isinstance(v, dict):
            out.update(_flat(v, key + "."))
        elif isinstance(v, list):
            out[key] = ", ".join(map(str, v))
        else:
            out[key] = v
    return out


def result_tables(data: dict[str, Any]) -> list[tuple[str, list[dict[str, Any]]]]:
    """Разбирает ответ инструмента на именованные таблицы (список строк-словарей)."""
    tables: list[tuple[str, list[dict[str, Any]]]] = []
    params: list[dict[str, Any]] = []
    for k, v in data.items():
        if k == "result_id" or k.startswith("_"):     # служебное (_pivot — разметка для экрана)
            continue
        if isinstance(v, list) and v and all(isinstance(x, dict) for x in v):
            tables.append((k, [_flat(x) for x in v]))
        elif isinstance(v, dict) and v:
            flat = _flat(v)
            tables.append((k, [{"показатель": fk, "значение": fv} for fk, fv in flat.items()]))
        elif isinstance(v, list):
            params.append({"параметр": k, "значение": ", ".join(map(str, v))})
        else:
            params.append({"параметр": k, "значение": v})
    if params:
        tables.insert(0, ("параметры", params))
    return tables


def find_table(data: dict[str, Any], name: str | None) -> tuple[str, list[dict[str, Any]]]:
    tables = [(n, rows) for n, rows in result_tables(data) if n != "параметры"]
    if not tables:
        raise ValueError("В этом результате нет таблиц")
    if name:
        for n, rows in tables:
            if n == name:
                return n, rows
        raise ValueError(f"Нет таблицы «{name}». Есть: {', '.join(n for n, _ in tables)}")
    lists = [t for t in tables if set(t[1][0]) != {"показатель", "значение"}]
    return max(lists or tables, key=lambda t: len(t[1]))  # самая большая таблица-список — обычно основная


# заголовки и значения для людей (Excel, Google Таблицы); сами ключи результата не меняем —
# по ним строятся графики и считает ассистент
_HEADERS = {
    "day": "Дата", "hour": "Час", "dish": "Блюдо", "dish_group": "Группа блюд", "waiter": "Официант",
    "pay_type": "Тип оплаты", "department": "Ресторан", "подразделение": "Ресторан",
    "выручка_со_скидкой": "Выручка", "блюд_шт": "Блюд, шт", "шт": "Шт",
}
_VALUES = {
    "DELETED_WITH_WRITEOFF": "со списанием", "DELETED_WITHOUT_WRITEOFF": "без списания",
    "OPEN": "открыта", "CLOSED": "закрыта", "ACCEPTED": "принята", "UNACCEPTED": "не принята",
    "HASWARNINGS": "с предупреждениями",
}


def human_header(key: str) -> str:
    if key in _HEADERS:
        return _HEADERS[key]
    if "." in key:  # «итого.выручка_со_скидкой» → «Итого: выручка»
        head, _, tail = key.rpartition(".")
        return f"{human_header(head)}: {human_header(tail).lower()}"
    if key.startswith("доля_") and key.endswith("_%"):
        return "Доля " + human_header(key[5:-2]).lower() + ", %"
    text = key.replace("_%", ", %").replace("_", " ")
    return text[:1].upper() + text[1:]


def human_value(v: Any, as_date: bool = False) -> Any:
    """Коды iiko — словами, ISO-даты — по-русски. as_date: дату отдать объектом (для Excel)."""
    if not isinstance(v, str):
        return v
    if v in _VALUES:
        return _VALUES[v]
    if len(v) >= 16 and v[4:5] == "-" and v[10:11] == "T":
        try:
            dt = datetime.fromisoformat(v)
        except ValueError:
            return v
        return dt.replace(tzinfo=None) if as_date else dt.strftime("%d.%m.%Y %H:%M")
    if len(v) == 10 and v[4:5] == "-" and v[7:8] == "-":
        try:
            dt = datetime.strptime(v, "%Y-%m-%d")
        except ValueError:
            return v
        return dt.date() if as_date else dt.strftime("%d.%m.%Y")
    return v


def table_to_values(rows: list[dict[str, Any]], human: bool = False) -> list[list[Any]]:
    cols: list[str] = []
    for r in rows:
        for c in r:
            if c not in cols:
                cols.append(c)
    head = [human_header(c) for c in cols] if human else cols
    val = human_value if human else (lambda v: v)
    return [head] + [["" if r.get(c) is None else val(r.get(c)) for c in cols] for r in rows]


# ---------------------------------------------------------------- Google Sheets

class SheetsNotConfigured(RuntimeError):
    pass


def sheets_log(event: dict[str, Any]) -> None:
    """Журнал всех записей в Google Таблицы: logs/sheets_writes.log (JSON по строке)."""
    Path("logs").mkdir(exist_ok=True)
    with open("logs/sheets_writes.log", "a", encoding="utf-8") as f:
        f.write(json.dumps({"time": datetime.now().isoformat(timespec="seconds"), **event},
                           ensure_ascii=False, default=str) + "\n")


MONTHS_NOM = ["Январь", "Февраль", "Март", "Апрель", "Май", "Июнь", "Июль", "Август", "Сентябрь", "Октябрь",
              "Ноябрь", "Декабрь"]
DATE_FORMATS = ["%d.%m.%Y", "%d.%m.%y", "%Y-%m-%d", "%d/%m/%Y", "%m/%d/%Y", "%d.%m"]


def _col_index(letters: str) -> int:
    n = 0
    for ch in letters.strip().upper():
        n = n * 26 + ord(ch) - 64
    return n


def _same_day(cell: Any, day: date, formats: list[str]) -> bool:
    s = str(cell or "").strip()
    if not s:
        return False
    for f in formats:
        try:
            d = datetime.strptime(s, f).date()
        except ValueError:
            continue
        if f == "%d.%m":
            return (d.day, d.month) == (day.day, day.month)
        return d == day
    return s.isdigit() and int(s) == day.day          # в строке/колонке просто число месяца


def pulse_sheet_name(cfg: dict[str, Any], dep: str, day: date) -> str | None:
    """Имя листа для ресторана ("" — итого по всем): [pulse.sheets] или шаблон sheet = "{restaurant} {month}"."""
    sheets = cfg.get("sheets") or {}
    if dep in sheets:
        name = str(sheets[dep])
    elif not dep:
        name = str(cfg.get("total_sheet") or "")
    else:
        name = str(cfg.get("sheet") or "")
    if not name:
        return None
    return name.format(restaurant=dep, month=MONTHS_NOM[day.month - 1], month_num=f"{day.month:02d}", year=day.year)


class SheetsExporter:
    """Пишет отчёты в Google Таблицы через сервисный аккаунт.

    GOOGLE_SERVICE_ACCOUNT_FILE — JSON-ключ сервисного аккаунта.
    Вариант 1 (проще): GOOGLE_SHEETS_SPREADSHEET_ID — одна книга, куда каждый отчёт добавляется новым листом
                        (книгу создаёте вы и даёте доступ «Редактор» e-mail сервисного аккаунта).
    Вариант 2: GOOGLE_DRIVE_FOLDER_ID — на каждый отчёт создаётся новая таблица в этой папке
               (папка должна быть на общем диске), GOOGLE_SHARE_WITH — кому дать доступ.
    """

    def __init__(self) -> None:
        self.key_file = os.getenv("GOOGLE_SERVICE_ACCOUNT_FILE", "")
        self.spreadsheet_id = os.getenv("GOOGLE_SHEETS_SPREADSHEET_ID", "")
        self.folder_id = os.getenv("GOOGLE_DRIVE_FOLDER_ID", "")
        self.share_with = [e.strip() for e in os.getenv("GOOGLE_SHARE_WITH", "").split(",") if e.strip()]
        self._gc = None

    @property
    def configured(self) -> bool:
        return bool(self.key_file and (self.spreadsheet_id or self.folder_id))

    def _client(self):
        if not self.configured:
            raise SheetsNotConfigured(
                "Google Таблицы не настроены (нужны GOOGLE_SERVICE_ACCOUNT_FILE и "
                "GOOGLE_SHEETS_SPREADSHEET_ID или GOOGLE_DRIVE_FOLDER_ID)")
        if self._gc is None:
            import gspread
            self._gc = gspread.service_account(filename=self.key_file)
        return self._gc

    async def export(self, title: str, blocks: list[tuple[str, list[tuple[str, list[dict]]]]]) -> str:
        """blocks: [(заголовок блока, [(имя таблицы, строки), ...]), ...]. Возвращает ссылку."""
        return await asyncio.to_thread(self._export_sync, title, blocks)

    def _export_sync(self, title: str, blocks) -> str:
        gc = self._client()
        stamp = datetime.now().strftime("%d.%m %H:%M")
        values: list[list[Any]] = []
        bold_rows: list[int] = []
        bold_rows.append(len(values))
        values.append([title])
        values.append([f"Выгружено из iiko {datetime.now():%d.%m.%Y %H:%M}"])
        for block_title, tables in blocks:
            values.append([])
            bold_rows.append(len(values))
            values.append([block_title])
            for name, rows in tables:
                if not rows:
                    continue
                values.append([])
                values.append([name.replace("_", " ")])
                tv = table_to_values(rows, human=True)
                bold_rows.append(len(values))
                values.extend(tv)
        width = max(len(r) for r in values)
        values = [r + [""] * (width - len(r)) for r in values]

        if self.spreadsheet_id:
            sh = gc.open_by_key(self.spreadsheet_id)
            ws = sh.add_worksheet(title=f"{title[:80]} {stamp}", rows=len(values) + 10, cols=max(width, 5))
        else:
            sh = gc.create(f"{title} {stamp}", folder_id=self.folder_id)
            for email in self.share_with:
                sh.share(email, perm_type="user", role="writer", notify=False)
            ws = sh.sheet1
            ws.update_title(title[:90])
            ws.resize(rows=len(values) + 10, cols=max(width, 5))
        ws.update(values=values, range_name="A1", value_input_option="RAW")
        ws.format("A1", {"textFormat": {"bold": True, "fontSize": 13}})
        for r in bold_rows[1:]:
            ws.format(f"A{r + 1}:{_col(width)}{r + 1}",
                      {"textFormat": {"bold": True}, "backgroundColor": {"red": 0.93, "green": 0.95, "blue": 0.98}})
        try:
            ws.columns_auto_resize(0, width)
        except Exception:
            pass
        sheets_log({"type": "export", "spreadsheet": sh.id, "sheet": ws.title, "rows": len(values), "cols": width})
        return f"{sh.url}#gid={ws.id}"

    # ---------------------------------------------------------- автозаполнение «Пульса»
    async def fill_pulse(self, cfg: dict[str, Any], day: date, values: dict[str, dict[str, Any]],
                         dry_run: bool = False) -> dict[str, Any]:
        return await asyncio.to_thread(self._fill_pulse_sync, cfg, day, values, dry_run)

    def _fill_pulse_sync(self, cfg: dict[str, Any], day: date, values: dict[str, dict[str, Any]],
                         dry_run: bool) -> dict[str, Any]:
        """Пишет значения в существующую таблицу, не трогая оформление: только значения в ячейки по карте.
        Ячейки с формулами НЕ перезаписываются. Каждое изменение (было → стало) — в журнал."""
        sid = str(cfg.get("spreadsheet_id") or "")
        if not (self.key_file and sid):
            raise SheetsNotConfigured("«Пульс» не настроен: нужны GOOGLE_SERVICE_ACCOUNT_FILE и [pulse] spreadsheet_id")
        if self._gc is None:
            import gspread
            self._gc = gspread.service_account(filename=self.key_file)
        sh = self._gc.open_by_key(sid)
        layout = str(cfg.get("layout") or "rows")          # rows: даты в колонке; columns: даты в строке
        fmts = [str(cfg["date_format"])] if cfg.get("date_format") else DATE_FORMATS
        mapping = {str(k): str(v) for k, v in (cfg.get("columns" if layout == "rows" else "rows") or {}).items()}
        if not mapping:
            raise SheetsNotConfigured("В [pulse] нет карты: [pulse.columns] (колонка = показатель) "
                                      "или [pulse.rows] (строка = показатель)")
        report: dict[str, Any] = {"день": day.isoformat(), "записано": [], "пропущено": [], "листы": []}
        for dep, vals in values.items():
            name = pulse_sheet_name(cfg, dep, day)
            if not name:
                continue
            ws = sh.worksheet(name)
            if layout == "rows":
                dcol = _col_index(str(cfg.get("date_column") or "A"))
                pos = next((i for i, v in enumerate(ws.col_values(dcol), 1) if _same_day(v, day, fmts)), None)
            else:
                drow = int(cfg.get("date_row") or 1)
                pos = next((i for i, v in enumerate(ws.row_values(drow), 1) if _same_day(v, day, fmts)), None)
            if pos is None:
                report["пропущено"].append({"лист": name, "причина": f"нет строки/колонки с датой {day:%d.%m.%Y}"})
                continue
            cells = []
            for key, metric in mapping.items():
                a1 = f"{key.upper()}{pos}" if layout == "rows" else f"{_col(pos)}{int(key)}"
                if metric not in vals or vals[metric] is None:
                    report["пропущено"].append({"лист": name, "ячейка": a1, "показатель": metric, "причина": "нет данных"})
                    continue
                cells.append((a1, metric, vals[metric]))
            if not cells:
                continue
            old = ws.batch_get([a1 for a1, _, _ in cells], value_render_option="FORMULA")
            updates = []
            for (a1, metric, new), cur in zip(cells, old):
                was = cur[0][0] if cur and cur[0] else ""
                if isinstance(was, str) and was.startswith("="):
                    report["пропущено"].append({"лист": name, "ячейка": a1, "показатель": metric, "причина": "формула"})
                    continue
                new = round(float(new), 2) if isinstance(new, (int, float)) else new
                try:
                    same = float(str(was).replace(" ", "").replace(",", ".")) == float(new)
                except (TypeError, ValueError):
                    same = str(was) == str(new)
                if same:
                    continue
                updates.append({"range": a1, "values": [[new]]})
                rec = {"лист": name, "ячейка": a1, "показатель": metric, "было": was, "стало": new}
                report["записано"].append(rec)
                if not dry_run:
                    sheets_log({"type": "pulse", "spreadsheet": sid, "day": day.isoformat(), **rec})
            if updates and not dry_run:
                ws.batch_update(updates, value_input_option="RAW")      # только значения: формат ячеек не меняется
            report["листы"].append(name)
        return report


def _col(n: int) -> str:
    s = ""
    while n:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s or "A"


# ---------------------------------------------------------------- графики

BLUE, ORANGE = "#257de0", "#f47230"     # серия 1 и 2 (проверенная палитра)
INK, INK2, GRID = "#191919", "#666666", "#e6e6e6"


def _to_float(v: Any) -> float | None:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _pretty(v: Any) -> str:
    """2026-11-01 / 2026-11-01T00:00:00 -> 01.11"""
    s = str(v if v is not None else "—")
    if len(s) >= 10 and s[4] == "-" and s[7] == "-" and s[:4].isdigit():
        return f"{s[8:10]}.{s[5:7]}"
    return s


def render_chart(rows: list[dict[str, Any]], label_field: str, value_fields: list[str], title: str,
                 kind: str = "auto", top: int = 15, series_names: list[str] | None = None) -> bytes:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    if not rows:
        raise ValueError("Нет данных для графика")
    for f in [label_field, *value_fields]:
        if f not in rows[0]:
            raise ValueError(f"Нет поля «{f}». Есть: {', '.join(rows[0])}")
    if not 1 <= len(value_fields) <= 2:
        raise ValueError("Нужно 1 или 2 показателя (две серии — только одного масштаба, например текущий и прошлый период)")
    time_like = any(w in label_field.lower() for w in ("day", "hour", "weekday", "дат", "час", "ден", "период"))
    if kind == "auto":
        kind = "line" if time_like and len(rows) > 2 else "bar"
    data = rows if time_like else rows[:top]
    labels = [_pretty(r.get(label_field)) for r in data]
    series = [[_to_float(r.get(f)) or 0.0 for r in data] for f in value_fields]
    names = series_names or value_fields
    colors = [BLUE, ORANGE]

    plt.rcParams.update({"font.family": "DejaVu Sans", "font.size": 10})
    fig_h = max(3.2, 0.36 * len(labels) + 1.4) if kind == "bar" else 4.2
    fig, ax = plt.subplots(figsize=(8, fig_h), dpi=150)
    fig.patch.set_facecolor("white")
    if kind == "bar":
        n = len(value_fields)
        h = 0.7 / n
        ys = list(range(len(labels)))[::-1]
        for i, (vals, name) in enumerate(zip(series, names)):
            pos = [y + (n - 1 - 2 * i) * h / 2 for y in ys]
            bars = ax.barh(pos, vals, height=h * 0.9, color=colors[i], label=name)
            if n == 1:  # подписи значений у столбиков (одна серия — подписей немного)
                for b, v in zip(bars, vals):
                    ax.text(b.get_width(), b.get_y() + b.get_height() / 2, f" {v:,.0f}".replace(",", " "),
                            va="center", fontsize=8, color=INK2)
        ax.set_yticks(ys, [l[:38] for l in labels])
        ax.xaxis.grid(True, color=GRID, linewidth=0.8)
        ax.set_axisbelow(True)
    else:
        for i, (vals, name) in enumerate(zip(series, names)):
            ax.plot(labels, vals, color=colors[i], linewidth=2, marker="o", markersize=4, label=name)
        ax.yaxis.grid(True, color=GRID, linewidth=0.8)
        if len(labels) > 12:
            ax.set_xticks(labels[:: max(1, len(labels) // 12)])
        plt.setp(ax.get_xticklabels(), rotation=45, ha="right")
    ax.xaxis.set_major_formatter(matplotlib.ticker.FuncFormatter(lambda v, _: f"{v:,.0f}".replace(",", " "))) \
        if kind == "bar" else ax.yaxis.set_major_formatter(
        matplotlib.ticker.FuncFormatter(lambda v, _: f"{v:,.0f}".replace(",", " ")))
    for s in ("top", "right"):
        ax.spines[s].set_visible(False)
    for s in ("left", "bottom"):
        ax.spines[s].set_color(GRID)
    ax.tick_params(colors=INK2, labelsize=8)
    ax.set_title(title, loc="left", color=INK, fontsize=12, pad=10)
    if len(value_fields) > 1:
        ax.legend(frameon=False, fontsize=9, labelcolor=INK2, loc="best")
    fig.tight_layout()
    buf = io.BytesIO()
    fig.savefig(buf, format="png")
    plt.close(fig)
    return buf.getvalue()
