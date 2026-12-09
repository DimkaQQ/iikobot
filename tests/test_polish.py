"""Тексты для людей: ошибки, заголовки в Excel, склонения."""
from datetime import date, datetime

from iikobot.outputs import human_header, human_value, table_to_values
from iikobot.quick import _checks, money
from iikobot.services import friendly_error
from iikobot.telegram_bot import tz_name


class AuthenticationError(Exception):
    pass


class RateLimitError(Exception):
    pass


def test_friendly_error_hides_tech_details():
    t = friendly_error(AuthenticationError("401 invalid x-api-key"))
    assert "администратор" in t and ".env" not in t
    assert "через минуту" in friendly_error(RateLimitError("429"))
    text = friendly_error(KeyError("boom"))
    assert "KeyError" not in text and "boom" not in text


def test_human_headers_and_values():
    assert human_header("day") == "Дата" and human_header("фудкост_%") == "Фудкост, %"
    assert human_header("средний_чек") == "Средний чек"
    assert human_value("DELETED_WITHOUT_WRITEOFF") == "без списания"
    assert human_value("2026-11-30T10:05:00") == "30.11.2026 10:05"
    assert human_value("2026-11-30", as_date=True) == date(2026, 11, 30)
    assert human_value("2026-11-30T10:05:00+05:00", as_date=True) == datetime(2026, 11, 30, 10, 5)
    assert human_value("Стейк") == "Стейк" and human_value(5) == 5
    assert table_to_values([{"day": "2026-11-30"}], human=True) == [["Дата"], ["30.11.2026"]]


def test_plural_checks_and_minus():
    assert _checks(1) == "1 чек" and _checks(73) == "73 чека" and _checks(699) == "699 чеков"
    assert _checks(1240) == "1 240 чеков" and _checks(11) == "11 чеков"
    assert money(-4274, "₸") == "−4 274 ₸"


def test_tz_name():
    assert tz_name("Asia/Almaty") == "по Алматы" and tz_name("Europe/Moscow") == "по Москве"


async def test_ask_assistant_skips_router(monkeypatch, tmp_path):
    from iikobot.config import Settings
    from iikobot.services import Services
    from tests.test_quick import ORG, Fake
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    monkeypatch.setenv("DB_ENABLED", "false")
    monkeypatch.chdir(tmp_path)
    sv = Services(Settings("", "", "", True, "claude-opus-5-5", "", {1}, ORG, demo=True))
    fake = Fake(agent=["Неделя ровная, главное — горячее."])
    sv.quick.client = sv.assistant.client = fake
    try:
        ans = await sv.ask_assistant(1, "Подготовь текст для руководителя. Разделы: Группы блюд")
    finally:
        await sv.close()
    assert ans.text.startswith("Неделя ровная") and ans.kind == "smart"
    assert all(c.get("agent") for c in fake.calls)       # маршрутизатор не спрашивали


async def test_report_text_one_call_and_number_check(monkeypatch, tmp_path):
    from iikobot.config import Settings
    from iikobot.services import Services
    from tests.test_quick import ORG, Fake
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    monkeypatch.setenv("DB_ENABLED", "false")
    monkeypatch.chdir(tmp_path)
    sv = Services(Settings("", "", "", True, "claude-opus-5-5", "", {1}, ORG, demo=True))
    secs = [("Итоги", {"итого": {"выручка_со_скидкой": 9983865, "чеков": 702}, "__full__": {"x": [1]}})]
    good = Fake(comments=["Выручка 9,98 млн ₽ при 702 чеках."])
    sv.assistant.client = good
    ans = await sv.report_text("Отчёт", secs)
    assert len(good.calls) == 1 and "702" in ans.text and "⚠️" not in ans.text and "₽" not in ans.text
    assert "__full__" not in good.calls[0]["messages"][0]["content"]
    bad = Fake(comments=["Выручка выросла на 123 456.", "Выручка 9 983 865 ₸."])
    sv.assistant.client = bad
    ans = await sv.report_text("Отчёт", secs)
    assert len(bad.calls) == 2 and ans.text == "Выручка 9 983 865 ₸."
    await sv.close()
