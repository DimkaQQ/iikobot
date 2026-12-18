"""Проверка всех подключений: python -m iikobot.check   (с --stt — ещё и загрузка модели распознавания речи)"""
from __future__ import annotations

import asyncio
import json
import os
import sys
from datetime import date, timedelta
from pathlib import Path

from .config import Settings, make_iiko_client

OK, BAD, WARN = "✅", "❌", "⚠️"
results: list[tuple[str, str, str]] = []


def report(status: str, what: str, detail: str = "") -> None:
    results.append((status, what, detail))
    print(f"{status} {what}" + (f"\n     {detail}" if detail else ""), flush=True)


async def check_iiko(s: Settings) -> None:
    if not s.demo and not (s.iiko_url and s.iiko_login):
        report(BAD, "iiko: не заполнены IIKO_URL / IIKO_LOGIN / IIKO_PASSWORD в .env",
               "Или включите IIKO_DEMO=true, чтобы проверить бота на демо-данных")
        return
    iiko = make_iiko_client(s)
    where = "демо-сервер (выдуманные данные)" if s.demo else ("Poster" if s.iiko_url.startswith("poster://") else s.iiko_url)
    try:
        deps = await iiko.departments()
        report(OK, f"iiko: вход выполнен — {where}")
        names = [d.get("name") for d in deps if d.get("type") == "DEPARTMENT"]
        report(OK, "iiko: подразделения: " + ", ".join(map(str, names)))
        wanted = set(s.org.allowed_departments) | set(s.org.chain_departments) | ({s.org.restaurant} - {""})
        missing = sorted(wanted - set(names))
        if missing:
            report(BAD, "org.toml: таких подразделений нет в iiko: " + ", ".join(missing),
                   "Впишите названия точно как в списке выше")
        elif wanted:
            report(OK, "org.toml: названия ресторанов совпадают с iiko")
        cols = await iiko.olap_columns("SALES")
        need = ["DishDiscountSumInt", "DishSumInt", "DishAmountInt", "UniqOrderId.OrdersCount", "GuestNum",
                "OrderWaiter.Name", "DishName", "DishGroup", "Department"]
        alias = {"UniqOrderId.OrdersCount": "UniqOrderId", "OrderWaiter.Name": "WaiterName"}
        lack = [f for f in need if f not in cols and alias.get(f) not in cols]
        if lack:
            report(WARN, "iiko: в OLAP-отчёте нет полей: " + ", ".join(lack), "Часть показателей будет недоступна")
        else:
            report(OK, f"iiko: OLAP-отчёт по продажам доступен ({len(cols)} полей)")
        y = date.today() - timedelta(days=1)
        dep_filter = {"Department": {"filterType": "IncludeValues", "values": [s.org.restaurant]}} \
            if s.org.restaurant in names else None
        rows = await iiko.olap("SALES", ["Department"], ["DishDiscountSumInt"], y, y, dep_filter)
        total = sum(float(r.get("DishDiscountSumInt") or 0) for r in rows)
        report(OK, f"iiko: продажи за вчера ({y}) получены: {total:,.0f}".replace(",", " "))
        from .poster import is_poster
        if is_poster(s.iiko_url):
            await check_poster(s)
        else:
            await check_rights(iiko, deps, y)
    except Exception as e:
        hint = ""
        text = str(e)
        if "401" in text or "Авторизация" in text:
            hint = "Проверьте логин/пароль; у пользователя iiko должны быть права на API"
        elif "Connect" in type(e).__name__ or "connect" in text.lower():
            hint = "Сервер iiko недоступен с этого компьютера: проверьте адрес, порт и интернет/VPN"
        elif "SSL" in text or "certificate" in text.lower():
            hint = "Проблема сертификата: попробуйте IIKO_VERIFY_SSL=false"
        elif "лиценз" in text.lower() or "licen" in text.lower():
            hint = "Нет свободной лицензии API: закройте другие подключения к API или обратитесь в iiko"
        report(BAD, f"iiko: ошибка — {type(e).__name__}: {text[:300]}", hint)
    finally:
        await iiko.close()


async def check_poster(s: Settings) -> None:
    """Poster: вчерашняя выручка бота против отчёта Poster «Оплаты»."""
    from .poster import PosterBridge, reconcile
    bridge = PosterBridge(s.iiko_password)
    try:
        y = bridge.today - timedelta(days=1)
        r = (await reconcile(bridge, y, y))[0]
        text = f"бот {r['выручка_бота']:,.0f}, Poster {r['оплаты_poster']:,.0f}, разница {r['разница_%']}%".replace(",", " ")
        report(OK if r["ok"] else WARN, f"Poster: сверка за {y}: {text}",
               "" if r["ok"] else "Подробно за неделю: python -m iikobot.poster --days 7")
    finally:
        await bridge.aclose()


async def check_rights(iiko, deps: list, y: date) -> None:
    """У пользователя iiko «только на чтение» часто нет прав на часть разделов — проверяем каждый заранее."""
    dep = next((d for d in deps if d.get("type") == "DEPARTMENT"), None)
    probes = [
        ("сотрудники", lambda: iiko.employees()),
        ("номенклатура (названия товаров на складе)", lambda: iiko.products()),
        ("склады и остатки", lambda: iiko.store_balances(f"{y}T23:00:00")),
        ("кассовые смены", lambda: iiko.call("GET", "/v2/cashshifts/list",
                                             [("openDateFrom", y.isoformat()), ("openDateTo", y.isoformat()),
                                              ("status", "ANY")])),
    ]
    if dep:
        probes.append(("явки сотрудников", lambda: iiko.call(
            "GET", f"/employees/attendance/department/{dep['id']}",
            [("from", y.isoformat()), ("to", y.isoformat())])))
    for name, probe in probes:
        try:
            await probe()
            report(OK, f"iiko: доступ к разделу «{name}» есть")
        except Exception as e:
            report(WARN, f"iiko: нет доступа к разделу «{name}» — {str(e)[:200]}",
                   "Выдайте пользователю iiko право на этот раздел, иначе соответствующий отчёт не будет работать")


async def check_claude(s: Settings) -> None:
    import anthropic
    if not os.getenv("ANTHROPIC_API_KEY"):
        report(BAD, "Claude: не заполнен ANTHROPIC_API_KEY", "Создайте ключ на console.anthropic.com → API Keys")
        return
    try:
        client = anthropic.AsyncAnthropic()
        # модель сначала думает: даём запас токенов и минимальную глубину, чтобы остался текст ответа
        r = await client.messages.create(model=s.claude_model, max_tokens=2048,
                                         output_config={"effort": "low"},
                                         messages=[{"role": "user", "content": "Ответь одним словом: работает?"}])
        text = "".join(b.text for b in r.content if b.type == "text").strip()
        report(OK, f"Claude ({s.claude_model}): отвечает — «{text[:40]}»" if text
               else f"Claude ({s.claude_model}): ключ и модель работают")
    except anthropic.AuthenticationError:
        report(BAD, "Claude: неверный ключ ANTHROPIC_API_KEY", "Создайте ключ на console.anthropic.com → API Keys")
    except anthropic.PermissionDeniedError as e:
        report(BAD, f"Claude: нет доступа — {e.message[:200]}", "Проверьте баланс/лимиты на console.anthropic.com")
    except anthropic.NotFoundError:
        report(BAD, f"Claude: модель {s.claude_model} недоступна для вашего ключа", "Поменяйте CLAUDE_MODEL")
    except anthropic.APIConnectionError:
        report(BAD, "Claude: нет соединения с api.anthropic.com", "Проверьте интернет/прокси")
    except anthropic.APIStatusError as e:
        report(BAD, f"Claude: ошибка {e.status_code} — {e.message[:200]}")
    except Exception as e:
        report(BAD, f"Claude: {type(e).__name__}: {e}",
               "Если ключа нет — заполните ANTHROPIC_API_KEY в .env")


async def check_telegram(s: Settings) -> None:
    if not s.telegram_token:
        report(BAD, "Telegram: не заполнен TELEGRAM_BOT_TOKEN", "Создайте бота у @BotFather → /newbot")
        return
    from aiogram import Bot
    bot = Bot(s.telegram_token)
    try:
        me = await bot.get_me()
        report(OK, f"Telegram: бот @{me.username} найден")
        if s.telegram_allowed_users:
            report(OK, f"Telegram: разрешённые пользователи: {', '.join(map(str, sorted(s.telegram_allowed_users)))}")
        else:
            report(WARN, "Telegram: TELEGRAM_ALLOWED_USERS пуст — бот никому не ответит",
                   "Запустите бота, напишите ему /start — он пришлёт ваш id, впишите его и перезапустите")
    except Exception as e:
        net = "Network" in type(e).__name__
        report(BAD, f"Telegram: {type(e).__name__}: {str(e)[:200]}",
               "Нет связи с api.telegram.org: проверьте интернет/VPN/прокси" if net else "Проверьте токен от @BotFather")
    finally:
        await bot.session.close()


async def check_sheets() -> None:
    from .outputs import SheetsExporter
    sh = SheetsExporter()
    if not sh.configured:
        report(WARN, "Google Таблицы: не настроены (необязательно)", "Инструкция — README, раздел «Google Таблицы»")
        return
    if not Path(sh.key_file).exists():
        report(BAD, f"Google Таблицы: нет файла ключа {sh.key_file}")
        return
    email = json.loads(Path(sh.key_file).read_text()).get("client_email", "?")
    try:
        gc = await asyncio.to_thread(sh._client)
        if sh.spreadsheet_id:
            book = await asyncio.to_thread(gc.open_by_key, sh.spreadsheet_id)
            report(OK, f"Google Таблицы: доступ к «{book.title}» есть")
        else:
            report(OK, "Google Таблицы: ключ сервисного аккаунта загружен (режим «папка»)")
    except Exception as e:
        report(BAD, f"Google Таблицы: {type(e).__name__}: {str(e)[:200]}",
               f"Дайте доступ «Редактор» к таблице для {email} и включите Google Sheets API и Drive API")


async def check_stt(full: bool) -> None:
    backend = os.getenv("STT_BACKEND", "local")
    if backend != "local":
        report(OK if os.getenv("STT_API_URL") else BAD, f"Голос: внешний сервис {os.getenv('STT_API_URL', '(не задан STT_API_URL)')}")
        return
    try:
        import faster_whisper  # noqa: F401
    except ImportError:
        report(BAD, "Голос: не установлен faster-whisper", "pip install -r requirements.txt")
        return
    if not full:
        report(OK, "Голос: faster-whisper установлен (модель скачается при первом голосовом; проверить сейчас: --stt)")
        return
    from .speech import SpeechError, Transcriber
    import io
    import wave
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1), w.setsampwidth(2), w.setframerate(16000), w.writeframes(b"\x00\x00" * 16000)
    try:
        await Transcriber().transcribe(buf.getvalue(), "x.wav")
    except SpeechError:
        pass  # тишина — ожидаемо «не разобрал»
    except Exception as e:
        report(BAD, f"Голос: {type(e).__name__}: {e}")
        return
    report(OK, f"Голос: модель {os.getenv('STT_MODEL', 'small')} загружена и работает")


async def main() -> None:
    if not Path(".env").exists():
        print(f"{BAD} Нет файла .env — скопируйте .env.example в .env и заполните")
        sys.exit(1)
    s = Settings.from_env()
    print("Проверяю подключения…\n")
    if not Path(os.getenv("ORG_CONFIG", "org.toml")).exists():
        report(WARN, "Нет org.toml — скопируйте org.example.toml в org.toml и впишите свои рестораны")
    await check_iiko(s)
    await check_claude(s)
    await check_telegram(s)
    await check_sheets()
    await check_stt("--stt" in sys.argv)
    bad = [r for r in results if r[0] == BAD]
    print("\n" + ("Всё готово — запускайте: python -m iikobot.telegram_bot" if not bad
                  else f"Нужно исправить: {len(bad)}"))
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    asyncio.run(main())
