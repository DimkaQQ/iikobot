"""Быстрые ответы: цифры берёт код из iiko, ИИ только понимает вопрос и пишет короткий комментарий.

Как работает вопрос:
1. Дешёвая модель (Haiku) определяет, какой это отчёт и за какой период — ~0,03 цента.
2. Код запрашивает iiko теми же функциями, что и полный ассистент, и подставляет цифры в готовый шаблон.
3. Дешёвая модель пишет 1–3 предложения комментария. Числа в комментарии сверяются с данными:
   если модель написала число, которого нет в отчёте, комментарий выбрасывается.
4. В одном сообщении можно спросить несколько вещей («выручка и топ блюд за вчера, и кто на смене») —
   каждая часть собирается своим отчётом, ответ один.
5. «Почему упала выручка?» тоже считает код: чеки или средний чек, какие группы, официанты, часы и блюда
   дали изменение. Дешёвая модель только формулирует вывод — и её числа тоже сверяются.
6. Если вопрос не подходит ни под один отчёт (советы, графики, выгрузки, изменения в iiko), он уходит
   полному ассистенту — дороже, но умнее.

Одинаковые отчёты за одинаковый период кэшируются: 1 минуту, если в периоде есть сегодня
(цифры в iiko меняются), и 10 минут для прошедших дней.
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

from .access import active_org
from .config import OrgConfig
from .tools import Attachment, ResultStore, ToolContext, ToolRun, call_tool, resolve_departments
from .usage import cost_usd

log = logging.getLogger(__name__)

WEEKDAYS = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]
WD_SHORT = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]
MONTHS = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября",
          "ноября", "декабря"]

# ------------------------------------------------------------------ справочник для маршрутизатора
# Что тянуть на какой вопрос. Из этого собирается подсказка дешёвой модели (и INTENTS ниже), поэтому
# новый отчёт добавляется сюда — с примерами фраз и с тем, с чем его не путать.
GUIDE: dict[str, dict[str, Any]] = {
    "report": {
        "что": "Общий отчёт руководителю: итоги (выручка, чеки, средний чек, гости, фудкост) со сравнением, "
               "рестораны, топ-5 блюд, официанты, что требует внимания (касса, удаления, минус на складе).",
        "фразы": ["отчёт за вчера", "сводка за неделю", "как прошёл день", "итоги месяца", "что нового", "доложи"],
        "не_путать": "Если спрашивают только сумму или одну цифру — это summary, не report.",
    },
    "summary": {
        "что": "Только итоговые цифры: выручка, чеки, средний чек, гости, фудкост, скидки, со сравнением; "
               "по сети — ещё по каждому ресторану.",
        "фразы": ["сколько заработали", "выручка за вчера", "какой средний чек", "сколько было гостей", "фудкост",
                  "сравни ноябрь с октябрём", "сравни рестораны", "кто из ресторанов больше сделал"],
        "не_путать": "«Почему упала/выросла» — why. Отчёт целиком — report.",
    },
    "dishes": {
        "что": "Топ-10 блюд по выручке: выручка и штуки, плюс лидер по штукам. Можно внутри одной группы меню.",
        "фразы": ["топ блюд", "что лучше продаётся", "хиты продаж", "самые популярные блюда",
                  "какой десерт лучше продаётся", "топ напитков", "какой суп берут чаще"],
        "не_путать": "Одно названное блюдо — dish. «Что убрать из меню», «что не продаётся» — abc. Группы целиком "
                     "(сколько на напитках, доля бара) — groups. Лучшие блюда ВНУТРИ группы («какой десерт», "
                     "«какое горячее») — dishes с item = название группы.",
    },
    "groups": {
        "что": "Продажи по группам меню (горячее, супы, напитки, десерты…) и доля каждой в выручке.",
        "фразы": ["по группам", "по категориям меню", "сколько на напитках", "доля бара", "кухня против бара"],
        "не_путать": "«Десерты», «напитки» — это группы, а не блюдо: groups, не dish.",
    },
    "waiters": {
        "что": "Все официанты: выручка, чеки, средний чек, допродажи.",
        "фразы": ["как работают официанты", "кто больше продал", "рейтинг официантов", "кто лучше допродаёт"],
        "не_путать": "Один названный по имени сотрудник — waiter.",
    },
    "hours": {
        "что": "Выручка по часам и пиковый час.",
        "фразы": ["по часам", "когда пик", "загрузка зала", "в какое время больше гостей"],
        "не_путать": "По дням недели — weekdays.",
    },
    "weekdays": {
        "что": "Средняя выручка, чеки и средний чек за один понедельник, вторник… и самый сильный/слабый день.",
        "фразы": ["по дням недели", "какой день самый слабый", "в какой день больше выручка", "выходные против будней"],
        "не_путать": "Выручка по датам (1, 2, 3 декабря…) — не этот отчёт, это other (график по дням).",
        "период": "если не назван — последние 28 дней по вчера",
    },
    "paytypes": {
        "что": "Оплаты по типам: наличные, карты, другие способы, доля каждого.",
        "фразы": ["сколько наличными", "оплаты картой", "по типам оплат", "сколько по каспи"],
        "не_путать": "Кассовые смены, расхождения, инкассация — cash.",
    },
    "cash": {
        "что": "Кассовые смены: наличные, карты, расхождения, непринятые смены.",
        "фразы": ["касса", "расхождения в кассе", "недостача", "смены кассы", "кассир"],
        "не_путать": "«Кто на смене» (сотрудники) — on_shift. Типы оплат — paytypes.",
    },
    "discounts": {
        "что": "Сколько скидок дали и каких видов, доля от суммы без скидки.",
        "фразы": ["скидки", "сколько дали скидок", "какие скидки", "акции"],
        "не_путать": "",
    },
    "abc": {
        "что": "ABC-анализ меню: блюда класса A (80% выручки) и C (кандидаты убрать), фудкост.",
        "фразы": ["ABC", "что убрать из меню", "что не продаётся", "какие блюда тянут выручку", "аутсайдеры меню"],
        "не_путать": "Просто топ — dishes.",
        "период": "если не назван — последние 30 дней по вчера",
    },
    "dish": {
        "что": "Одно названное блюдо: выручка, штуки, доля, фудкост, сравнение, кто его продаёт.",
        "фразы": ["как продаётся рибай", "сколько продали цезаря", "борщ за неделю"],
        "не_путать": "Название блюда — в item, как в вопросе. Группа меню — groups. Товар на складе — stock или other.",
    },
    "waiter": {
        "что": "Один названный сотрудник: выручка, чеки, средний чек, допродажи, сравнение, что он продаёт.",
        "фразы": ["как работает Анна", "сколько продал Олег", "покажи Иванову"],
        "не_путать": "Имя — в item, как в вопросе. Все официанты — waiters.",
    },
    "deleted": {
        "что": "Удаления блюд из заказов (со списанием и без): сумма, штуки, кто удалял.",
        "фразы": ["удаления", "отказы", "кто удалял блюда", "сторно"],
        "не_путать": "",
    },
    "stock": {
        "что": "Минусовые остатки на складах сейчас.",
        "фразы": ["минус на складе", "отрицательные остатки", "что ушло в минус"],
        "не_путать": "Остаток конкретного товара («сколько осталось лосося») — other.",
        "период": "всегда сейчас",
    },
    "on_shift": {
        "что": "Кто из сотрудников сейчас на смене и с какого времени.",
        "фразы": ["кто на смене", "кто сегодня работает", "кто вышел"],
        "не_путать": "Кассовые смены — cash.",
        "период": "всегда сейчас",
    },
    "why": {
        "что": "Почему изменилась выручка: вклад числа чеков и среднего чека, какие рестораны, группы, официанты, "
               "часы и блюда дали изменение.",
        "фразы": ["почему упала выручка", "почему вчера меньше", "из-за чего вырос средний чек", "что просело",
                  "почему меньше гостей"],
        "не_путать": "«Почему» не про выручку/чеки/гостей (почему большой фудкост, почему ушёл повар) — other.",
    },
    "forecast": {
        "что": "План/факт месяца и прогноз выручки на конец месяца (три сценария), сколько нужно в день до плана.",
        "фразы": ["выполним план?", "прогноз на месяц", "сколько до плана", "план факт", "какой прогноз выручки",
                  "сколько надо делать в день"],
        "не_путать": "Советы, как выполнить план — other.",
        "период": "месяц: date_from — 1-е число месяца, date_to — сегодня (для прошлого месяца — его последний день)",
    },
    "template": {
        "что": "Сохранённый шаблон отчёта из конструктора — по его названию из списка «шаблоны отчётов».",
        "фразы": ["пришли мой отчёт «Бар по часам»", "шаблон официанты за неделю", "отчёт выручка по дням за месяц"],
        "не_путать": "Только если в вопросе есть название шаблона из списка «шаблоны отчётов» (можно примерно, "
                     "как услышано). «Отчёт за вчера» без названия шаблона — report. Название шаблона — в item, "
                     "точно как в списке.",
        "период": "если не назван — вчера",
    },
}

# Чего готовые отчёты не умеют — такой вопрос целиком уходит полному ассистенту (intent other).
OTHER_CASES = [
    "советы, «что делать», «как поднять»",
    "графики, таблицы, выгрузка в Excel/Google Таблицы",
    "изменение чего-либо в iiko (цены, меню, стоп-лист)",
    "конкретный товар на складе, поставки, накладные, инвентаризация, себестоимость продукта",
    "конкретный заказ, гость, стол, зарплата и часы сотрудников",
    "выручка по датам (по дням) и любые разрезы, которых нет в списке",
    "доля или процент, которых нет готовыми ни в одном отчёте и которые надо считать из двух отчётов: какая часть "
    "выручки недели пришлась на выходные, на один день, на обед; сколько процентов месяца сделал один день",
    "вопросы не про данные ресторана, где нужен развёрнутый ответ: рецепты, законы, общие знания, тексты",
]

INTENTS = {k: v["что"] for k, v in GUIDE.items()} | {"other": "всё остальное — полный ИИ-ассистент"}

# Примеры разбора. «Сегодня» в примерах — среда 18 марта 2026, мой ресторан — «Ресторан А», в сети ещё «Ресторан Б».
EXAMPLES_TODAY = date(2026, 3, 18)
EXAMPLES: list[tuple[str, list[dict[str, Any]]]] = [
    ("сделай отчёт за вчера", [{"intent": "report", "date_from": "2026-03-17", "date_to": "2026-03-17"}]),
    ("сколько сделали сегодня по сети?", [{"intent": "summary", "date_from": "2026-03-18", "date_to": "2026-03-18",
                                          "scope": "chain"}]),
    ("выручка и топ блюд за прошлую неделю", [
        {"intent": "summary", "date_from": "2026-03-09", "date_to": "2026-03-15"},
        {"intent": "dishes", "date_from": "2026-03-09", "date_to": "2026-03-15"}]),
    ("почему вчера упала выручка", [{"intent": "why", "date_from": "2026-03-17", "date_to": "2026-03-17"}]),
    ("сравни февраль с январём", [{"intent": "summary", "date_from": "2026-02-01", "date_to": "2026-02-28",
                                   "compare_from": "2026-01-01", "compare_to": "2026-01-31"}]),
    ("как продаётся цезарь в этом месяце", [{"intent": "dish", "date_from": "2026-03-01", "date_to": "2026-03-18",
                                             "item": "цезарь"}]),
    ("сколько за неделю продала Анна", [{"intent": "waiter", "date_from": "2026-03-11", "date_to": "2026-03-17",
                                         "item": "Анна"}]),
    ("сколько продали десертов вчера", [{"intent": "groups", "date_from": "2026-03-17", "date_to": "2026-03-17"}]),
    ("какой десерт больше всего берут в штуках за неделю", [{"intent": "dishes", "date_from": "2026-03-11",
                                                             "date_to": "2026-03-17", "item": "Десерты"}]),
    ("какой день недели у нас самый слабый", [{"intent": "weekdays", "date_from": "2026-02-18", "date_to": "2026-03-17"}]),
    ("выполним план в этом месяце?", [{"intent": "forecast", "date_from": "2026-03-01", "date_to": "2026-03-18"}]),
    ("что убрать из меню", [{"intent": "abc", "date_from": "2026-02-16", "date_to": "2026-03-17"}]),
    ("кто на смене и есть ли минус на складе", [
        {"intent": "on_shift", "date_from": "2026-03-18", "date_to": "2026-03-18"},
        {"intent": "stock", "date_from": "2026-03-18", "date_to": "2026-03-18"}]),
    ("сколько вчера наличными и были ли расхождения в кассе", [
        {"intent": "paytypes", "date_from": "2026-03-17", "date_to": "2026-03-17"},
        {"intent": "cash", "date_from": "2026-03-17", "date_to": "2026-03-17"}]),
    ("выручка Ресторана Б за выходные", [{"intent": "summary", "date_from": "2026-03-14", "date_to": "2026-03-15",
                                          "scope": "list", "restaurants": ["Ресторан Б"]}]),
    ("выручка за вчера и нарисуй график по часам", [{"intent": "other", "date_from": "2026-03-18",
                                                     "date_to": "2026-03-18"}]),
    ("что сделать, чтобы поднять средний чек?", [{"intent": "other", "date_from": "2026-03-18", "date_to": "2026-03-18"}]),
    # голосовые: без знаков, с ошибками распознавания и разговорными словами
    ("э слушай а скока мы вчера сделали по деньгам ну и по чекам", [
        {"intent": "summary", "date_from": "2026-03-17", "date_to": "2026-03-17"}]),
    ("как там ребай продаётся последние три дня", [{"intent": "dish", "date_from": "2026-03-15",
                                                    "date_to": "2026-03-17", "item": "Стейк рибай"}]),
    ("а чё по кэшу вчера", [{"intent": "paytypes", "date_from": "2026-03-17", "date_to": "2026-03-17"}]),
    ("пришли шаблон бар по часам за прошлую неделю", [
        {"intent": "template", "date_from": "2026-03-09", "date_to": "2026-03-15", "item": "Бар по часам"}]),
    ("покажи аню за неделю и кто удалял блюда", [
        {"intent": "waiter", "date_from": "2026-03-11", "date_to": "2026-03-17", "item": "Иванова Анна"},
        {"intent": "deleted", "date_from": "2026-03-11", "date_to": "2026-03-17"}]),
]
# В примерах список названий такой (у вас — свой, он ниже в «СПИСОК НАЗВАНИЙ»)
EXAMPLES_NAMES = ("блюда: Стейк рибай, Цезарь с курицей, Борщ; сотрудники: Иванова Анна, Петров Олег; "
                  "шаблоны отчётов: Бар по часам, Официанты")


def _example_json(reqs: list[dict[str, Any]], clarify: str = "") -> str:
    full = [{"intent": r["intent"], "date_from": r["date_from"], "date_to": r["date_to"], "scope": r.get("scope", "my"),
             "restaurants": r.get("restaurants", []), "compare_from": r.get("compare_from", ""),
             "compare_to": r.get("compare_to", ""), "item": r.get("item", "")} for r in reqs]
    return json.dumps({"requests": full, "clarify": clarify}, ensure_ascii=False)


def router_guide() -> str:
    """Неизменная часть подсказки маршрутизатора (кэшируется): справочник отчётов, правила, примеры."""
    lines = ["Ты — маршрутизатор вопросов управляющего ресторана к готовым отчётам iiko. На вопрос не отвечай — "
             "только реши, какие отчёты собрать. Цифры потом достанет код.", "",
             "КАК РАЗБИРАТЬ ВОПРОС",
             "1. Раздели сообщение на отдельные вопросы (их может быть несколько, в том числе в нескольких сообщениях "
             "подряд или в расшифровке голосового). Оговорки, «эээ», повторы и вежливость не считаются.",
             "2. Для каждого вопроса найди ОДИН отчёт из справочника ниже: сначала по смыслу «что», потом по примерам фраз; "
             "проверь «не путать».",
             "3. Определи период, рестораны, сравнение и item по правилам.",
             "4. Если хотя бы один вопрос не подходит ни под один отчёт — верни ровно один элемент с intent other. "
             "Если сомневаешься между отчётом и other — other.",
             "5. Не больше 4 элементов, одинаковые не повторяй.", "",
             "ГОЛОСОВЫЕ И ОПЕЧАТКИ",
             "Текст часто — расшифровка голосового: без знаков препинания, с ошибками распознавания, словами-паразитами, "
             "разговорными формами («скока», «чё», «по деньгам», «касса» вместо «выручка»), числами словами "
             "(«за последние три дня»), транслитом («кэш» — наличные, «фудкост», «эбиси» — ABC). Понимай смысл, а не "
             "буквы. Названия блюд, имена и рестораны сверяй со СПИСКОМ НАЗВАНИЙ ниже и подбирай ближайшее по звучанию "
             "(«ребай» → «Стейк рибай», «цезарь» → «Цезарь с курицей», «аню» → «Иванова Анна»). В item пиши название "
             "ТОЧНО как в списке; если в списке похожего нет — как в вопросе.", "",
             "УТОЧНЕНИЕ",
             "clarify — короткий вопрос пользователю, только если без него нельзя выбрать отчёт: например, в списке две "
             "Анны, а фамилию не назвали, или непонятно, про что спрашивают вообще. Тогда requests — пустой список. "
             "Период, ресторан и сравнение не уточняй — бери по умолчанию: пользователь увидит, как ты понял, и поправит. "
             "Обычно clarify — пустая строка.", "",
             "РАЗГОВОР",
             "reply — только если в сообщении нет вопроса по данным: приветствие, благодарность, «как дела», «ты кто», "
             "«что умеешь», прощание, шутка, «ок», «понял». Тогда requests — пустой список, clarify — пустая строка, а в "
             "reply — короткий живой ответ на «вы» (1–2 предложения), как вежливый помощник управляющего. Можно "
             "подсказать, о чём спросить: «Сколько сделали вчера?», «Почему упала выручка?», «Кто лучший официант за "
             "неделю?». Никаких цифр и фактов о ресторане — данных у тебя нет. Если в сообщении есть хоть один вопрос по "
             "данным («привет, сколько сделали вчера?»), reply — пустая строка, разбирай вопрос как обычно.", "",
             "СПРАВОЧНИК ОТЧЁТОВ (intent — что он собирает; примеры фраз; не путать)"]
    for k, g in GUIDE.items():
        lines.append(f"- {k}: {g['что']}")
        lines.append(f"  фразы: {'; '.join(g['фразы'])}")
        if g.get("не_путать"):
            lines.append(f"  не путать: {g['не_путать']}")
        if g.get("период"):
            lines.append(f"  период: {g['период']}")
    lines += ["- other: всё, чего нет выше. Например:"] + [f"  • {x}" for x in OTHER_CASES]
    lines += ["", "ПЕРИОД",
              "date_from и date_to — ГГГГ-ММ-ДД, обе включительно, не позже сегодняшней даты.",
              "«сегодня»; «вчера»; «позавчера»; «за неделю» без уточнения — 7 дней по вчера; «эта неделя» — с понедельника "
              "по сегодня; «прошлая неделя» — понедельник–воскресенье прошлой недели; «выходные» — последние суббота и "
              "воскресенье; «этот месяц» — с 1-го по сегодня; «прошлый месяц» — весь прошлый месяц; месяц по названию — "
              "весь месяц (текущий — по сегодня).",
              "Если период не назван — сегодня, кроме отчётов, где в справочнике сказано иначе. В уточнении к прошлому "
              "отчёту («а за неделю?», «а по сети?», «а Б?») недостающее бери из прошлого отчёта и повтори его intent.",
              "", "СРАВНЕНИЕ",
              "compare_from/compare_to — только если пользователь сам назвал второй период («сравни февраль с январём», "
              "«вчера против прошлой пятницы»), для summary, report, why, dish, waiter. Иначе пустые строки — код сам "
              "сравнит с похожим периодом.",
              "", "РЕСТОРАНЫ",
              "scope: my — мой ресторан (по умолчанию); chain — вся сеть («по сети», «все рестораны», «сравни рестораны»); "
              "list — названные рестораны, их названия в restaurants точно как в списке доступных. Для my и chain "
              "restaurants — пустой список.",
              "", "ITEM",
              "Для dish — название блюда, для waiter — имя сотрудника, как в вопросе (можно в падеже: «Анну», «цезаря»), "
              "для template — название шаблона, для dishes — группа меню, если спрашивают о блюдах одной группы "
              "(«какой десерт» → «Десерты»), иначе пусто. Для остальных — пустая строка.",
              "", f"ПРИМЕРЫ (в примерах сегодня {EXAMPLES_TODAY.isoformat()}, среда; {EXAMPLES_NAMES})"]
    for q, reqs in EXAMPLES:
        lines.append(f"«{q}» → {_example_json(reqs)}")
    lines.append('Пример разговора: «привет» → {"requests": [], "clarify": "", "reply": "Здравствуйте! Спросите '
                 'что угодно по цифрам ресторана — например, «Сколько сделали вчера?»"}')
    lines.append('Пример уточнения: «как работает Анна» при двух Аннах в списке → '
                 '{"requests": [], "clarify": "Какая Анна: Иванова или Смирнова?"}')
    return "\n".join(lines)


ROUTER_CONTEXT = """СЕЙЧАС
Сегодня {today}, {weekday}.
Готовые периоды — бери даты отсюда, не считай сам: {calendar}.
Мой ресторан: {restaurant}. Вся сеть: {chain}. Доступные рестораны: {deps}.
{prev}"""

_REQUEST = {
    "type": "object",
    "properties": {
        "intent": {"type": "string", "enum": list(INTENTS)},
        "date_from": {"type": "string"},
        "date_to": {"type": "string"},
        "scope": {"type": "string", "enum": ["my", "chain", "list"]},
        "restaurants": {"type": "array", "items": {"type": "string"}},
        "compare_from": {"type": "string"},
        "compare_to": {"type": "string"},
        "item": {"type": "string"},
    },
    "required": ["intent", "date_from", "date_to", "scope", "restaurants", "compare_from", "compare_to", "item"],
    "additionalProperties": False,
}
ROUTER_SCHEMA = {
    "type": "object",
    "properties": {"requests": {"type": "array", "items": _REQUEST}, "clarify": {"type": "string"},
                   "reply": {"type": "string"}},
    "required": ["requests", "clarify", "reply"],
    "additionalProperties": False,
}
MAX_PARTS = 4
ROUTER_GUIDE = router_guide()

COMMENT_SYSTEM = """Ты — аналитик ресторана. Тебе дают цифры отчёта из iiko. Напиши 1–3 коротких предложения для управляющего: главное в этих цифрах и что стоит проверить.
Правила: опирайся только на данные ниже, ничего не придумывай; не пересказывай все цифры — максимум 2 числа и только те, что есть в данных; без приветствий, заголовков и markdown; по-русски. Деньги — только в валюте, указанной в данных (строка «Валюта»), никогда не подставляй другую.
Если в данных раздел «почему»: назови главную причину изменения (чеки или средний чек, и какая группа/официант/часы дали больше всего), опираясь только на посчитанные цифры."""


@dataclass
class Route:
    intent: str
    d1: date
    d2: date
    deps: list[str]
    cmp: tuple[date, date] | None = None     # с чем сравнивать, если пользователь назвал сам
    item: str = ""                           # блюдо или сотрудник
    vs: bool = False                         # в вопросе просили сравнить рестораны между собой

    def key(self) -> tuple:
        return (self.intent, self.d1, self.d2, tuple(self.deps), self.cmp, self.item.casefold(),
                self.vs and self.intent in ("summary", "report"))

    def describe(self) -> str:
        s = f"{self.intent} за {self.d1}—{self.d2}, рестораны: {', '.join(self.deps) or 'все'}"
        if self.cmp:
            s += f", сравнение с {self.cmp[0]}—{self.cmp[1]}"
        return s + (f", «{self.item}»" if self.item else "")


@dataclass
class Clarify:
    """Маршрутизатор не может выбрать отчёт без уточнения — вопрос пользователю."""
    question: str


@dataclass
class Chat:
    """Не вопрос по данным (привет, спасибо, что умеешь) — короткий ответ сразу, без отчётов и подтверждения."""
    reply: str


@dataclass
class QuickResult:
    text: str
    runs: list[ToolRun]
    attachments: list[Attachment] = field(default_factory=list)
    cost: float = 0.0
    routes: list[Route] = field(default_factory=list)


# ------------------------------------------------------------------ форматирование
def money(v: Any, cur: str) -> str:
    if v is None:
        return "—"
    return f"{round(float(v)):,}".replace(",", " ").replace("-", "−") + f" {cur}"


def num(v: Any) -> str:
    return "—" if v is None else f"{round(float(v)):,}".replace(",", " ")


def pct(v: Any, digits: int = 1) -> str:
    return "—" if v is None else f"{float(v):.{digits}f}".replace(".", ",") + "%"


def change(cur: Any, prev: Any, points: bool = False) -> str:
    """▲ 12,7% / ▼ 3,1 п.п. — изменение к периоду сравнения."""
    if cur is None or prev is None:
        return ""
    if points:
        d = float(cur) - float(prev)
        if abs(d) < 0.05:
            return "  = без изменений"
        return f"  {'▲' if d > 0 else '▼'} {abs(d):.1f}".replace(".", ",") + " п.п."
    if not prev:
        return ""
    d = (float(cur) - float(prev)) / abs(float(prev)) * 100
    if abs(d) < 0.05:
        return "  = без изменений"
    return f"  {'▲' if d > 0 else '▼'} {abs(d):.1f}%".replace(".", ",")


def plural(n: int, one: str, few: str, many: str) -> str:
    """plural(2, "смена", "смены", "смен") -> «2 смены»."""
    n = int(n)
    k = n % 100
    w = many if 11 <= k <= 14 else one if k % 10 == 1 else few if 2 <= k % 10 <= 4 else many
    return f"{n} {w}"


def _checks(v: Any) -> str:
    return "— чеков" if v is None else plural(round(float(v)), "чек", "чека", "чеков").replace(f"{round(float(v))}", num(v), 1)


def day_name(d: date) -> str:
    return f"{WD_SHORT[d.weekday()]}, {d.day} {MONTHS[d.month - 1]}"


def named_periods(today: date) -> dict[str, tuple[date, date]]:
    """Периоды из справочника маршрутизатора — точными датами, чтобы модель не считала дни недели сама."""
    y = today - timedelta(days=1)
    week = today - timedelta(days=today.weekday())
    prev_end = week - timedelta(days=1)
    month_end = today.replace(day=1) - timedelta(days=1)
    sun = today if today.weekday() == 6 else today - timedelta(days=today.weekday() + 1)
    sat = sun - timedelta(days=1)
    return {
        "вчера": (y, y),
        "«за неделю» без уточнения (7 дней по вчера)": (y - timedelta(days=6), y),
        "эта неделя": (week, today),
        "прошлая неделя": (prev_end - timedelta(days=6), prev_end),
        "позапрошлая неделя": (prev_end - timedelta(days=13), prev_end - timedelta(days=7)),
        "последние выходные": (sat, sun),
        "этот месяц": (today.replace(day=1), today),
        "прошлый месяц": (month_end.replace(day=1), month_end),
    }


def calendar_text(today: date) -> str:
    return "; ".join(f"{k} = {a.isoformat()}…{b.isoformat()}" for k, (a, b) in named_periods(today).items())


_NAMED = [(re.compile(r"(?<!поза)(?<!за)прошл\w*\s+недел", re.I), "прошлая неделя"),
          (re.compile(r"(?<!поза)(?<!за)прошл\w*\s+месяц", re.I), "прошлый месяц")]


def period_problem(question: str, routes: list[Any], today: date) -> str:
    """Вопрос называет «прошлую неделю»/«прошлый месяц», а ни один отчёт не попал в эти даты — модель
    посчитала период неверно (например, 7 дней вместо календарной недели). Это повод переспросить старшую модель."""
    periods = named_periods(today)
    for rx, name in _NAMED:
        if not rx.search(question):
            continue
        a, b = periods[name]
        spans = [(r.d1, r.d2) for r in routes] + [r.cmp for r in routes if getattr(r, "cmp", None)]
        if not any(a <= d1 and d2 <= b for d1, d2 in spans):
            return f"«{name}» — это {a.isoformat()}…{b.isoformat()}, а в разборе {spans[0][0]}…{spans[0][1]}"
    return ""


def period_name(d1: date, d2: date, today: date) -> str:
    if d1 == d2:
        prefix = "сегодня, " if d1 == today else ("вчера, " if d1 == today - timedelta(days=1) else "")
        return prefix + day_name(d1)
    if d1.year == d2.year:
        a = f"{d1.day} {MONTHS[d1.month - 1]}" if d1.month != d2.month else str(d1.day)
        return f"{a} – {d2.day} {MONTHS[d2.month - 1]}"
    return f"{d1:%d.%m.%Y} – {d2:%d.%m.%Y}"


def compare_range(d1: date, d2: date) -> tuple[date, date]:
    """С чем сравнивать: день — с тем же днём недели неделей раньше; месяц с 1-го — с теми же числами
    прошлого месяца; неделя с понедельника — с теми же днями прошлой недели; иначе — такой же период до."""
    length = (d2 - d1).days + 1
    if length == 1:
        return d1 - timedelta(days=7), d2 - timedelta(days=7)
    if d1.day == 1 and d1.month == d2.month:
        pm_end = d1 - timedelta(days=1)
        p1 = pm_end.replace(day=1)
        return p1, min(pm_end, p1.replace(day=min(d2.day, pm_end.day)))
    if d1.weekday() == 0 and length <= 7:
        return d1 - timedelta(days=7), d2 - timedelta(days=7)
    return d1 - timedelta(days=length), d1 - timedelta(days=1)


def _norm(t: str) -> str:
    return re.sub(r"[^\w ]+", " ", str(t).casefold().replace("ё", "е")).strip()


def name_matches(query: str, name: str) -> bool:
    """«Анну», «анна иванова», «рибай» — совпадение по началам слов (падежи русского языка)."""
    words = _norm(name).split()
    toks = [t for t in _norm(query).split() if len(t) >= 2]
    if not toks:
        return False
    stem = lambda x: x if len(x) <= 3 else x[:max(3, len(x) - 2)]   # «Анну» → «анн», «Иванову» → «иванов»
    return all(any(w.startswith(stem(t)) or (len(w) >= 3 and t.startswith(stem(w))) for w in words) for t in toks)


def _with_aliases(dep: str, aliases: dict[str, str]) -> str:
    """«PLV 1 - Bogenbai Batyr (его называют: Pasta Bogenbay)» — для маршрутизатора."""
    other = [a for a, d in aliases.items() if d == dep]
    return f"{dep} (его называют: {', '.join(other)})" if other else dep


def resolve_name(query: str, names: list[str]) -> tuple[str | None, list[str]]:
    """Ближайшее настоящее название: точное → по началам слов → похожее по звучанию (ошибки распознавания).
    Возвращает (единственное подходящее или None, все кандидаты)."""
    import difflib
    if not names or not query.strip():
        return None, []
    nq = _norm(query)
    exact = [n for n in names if _norm(n) == nq]
    if exact:
        return exact[0], exact
    cands = [n for n in names if name_matches(query, n)]
    if not cands:
        toks = [t for t in nq.split() if len(t) >= 3]

        def score(n: str) -> float:
            words = _norm(n).split()
            if not toks or not words:
                return 0.0
            return min(max(difflib.SequenceMatcher(None, t, w).ratio() for w in words) for t in toks)

        scored = sorted(((score(n), n) for n in names), reverse=True)
        best = scored[0][0] if scored else 0
        cands = [n for sc, n in scored if sc >= 0.75 and sc >= best - 0.05]
    return (cands[0] if len(cands) == 1 else None), cands


def find_rows(rows: list[dict], key: str, query: str) -> list[dict]:
    exact = [r for r in rows if _norm(r.get(key, "")) == _norm(query)]
    return exact or [r for r in rows if name_matches(query, r.get(key, ""))]


def _numbers_in(text: str) -> list[float]:
    out = []
    for m in re.finditer(r"\d[\d\s  ]*(?:[.,]\d+)?", text):
        s = re.sub(r"[\s  ]", "", m.group()).replace(",", ".")
        try:
            out.append(float(s))
        except ValueError:
            pass
    return out


def _facts_numbers(facts: Any) -> set[float]:
    vals: set[float] = set()

    def walk(v: Any) -> None:
        if isinstance(v, dict):
            for k, x in v.items():
                walk(k)          # в ключах бывают числа: «19:00», «2 смена»
                walk(x)
        elif isinstance(v, list):
            for x in v:
                walk(x)
        elif isinstance(v, (int, float)) and not isinstance(v, bool):
            a = abs(float(v))
            vals.update({a, round(a), round(a, 1), round(a, 2)})
        elif isinstance(v, str):
            for n in _numbers_in(v):
                vals.update({n, round(n), round(n, 1)})
    walk(facts)
    return vals


_OTHER_MONEY = re.compile(r"(\d|\b(?:млн|млрд|тыс)\.?)\s*(?:₽|руб(?:лей|ля|ль)?|₸|тенге|тг)(?=\s|$|[,;:)!?.])", re.I)


def fix_currency(text: str, cur: str) -> str:
    """Модель по привычке может написать «₽» или «руб.» — заменяем на валюту из настроек."""
    return _OTHER_MONEY.sub(lambda m: f"{m.group(1)} {cur}", text)


_NUM_UNIT = re.compile(r"\d[\d\s\u00a0\u202f]*(?:[.,]\d+)?(?:\s*(млн|миллион\w*|млрд|тыс\w*))?", re.I)


_APPROX = re.compile(r"(?:около|примерно|почти|порядка|приблизительно|≈|~)\s*$", re.I)


def _numbers_written(text: str) -> list[tuple[float, float]]:
    """Числа, как их пишет человек: (значение, допуск по записи). «2,57 млн» → (2 570 000, 5 000),
    «43%» → (43, 0,5), «около 13%» → (13, 1), «243 653» → (243 653, 0,5)."""
    out = []
    for m in _NUM_UNIT.finditer(text):
        body = m.group()[: m.start(1) - m.start()] if m.group(1) else m.group()
        s = re.sub(r"[\s\u00a0\u202f]", "", body).replace(",", ".")
        try:
            v = float(s)
        except ValueError:
            continue
        unit = (m.group(1) or "").lower()
        scale = 1e9 if unit.startswith("млрд") else 1e6 if unit.startswith(("млн", "миллион")) else \
            1e3 if unit.startswith("тыс") else 1.0
        decimals = len(s.split(".")[1]) if "." in s else 0
        k = 1.0 if _APPROX.search(text[max(0, m.start() - 15):m.start()]) else 0.5   # «около 13%» при 12,4%
        out.append((v * scale, k * 10 ** -decimals * scale + 1e-9))
    return out


def comment_is_grounded(comment: str, facts: Any) -> bool:
    """Каждое число в комментарии должно быть в данных отчёта (с точностью до того, как оно округлено)."""
    known = _facts_numbers(facts)
    for n, tol in _numbers_written(comment):
        if n < 10 and float(n).is_integer():   # «2 смены», «3 блюда» — мелкие счётные слова
            continue
        if not any(abs(n - k) <= max(0.051, tol, abs(k) * 0.005) for k in known):
            return False
    return True


# ------------------------------------------------------------------ движок
class QuickAnswers:
    @property
    def org(self) -> OrgConfig:
        return active_org(self.base_org)

    def __init__(self, client: Any, iiko: Any, org: OrgConfig, model: str | None = None):
        self.client = client
        self.iiko = iiko
        self.base_org = org
        self.model = model or os.getenv("CLAUDE_FAST_MODEL", "claude-haiku-5-5")
        self.enabled = os.getenv("QUICK_ANSWERS", "true").lower() not in ("0", "false", "no")
        self.comments = os.getenv("QUICK_COMMENTS", "false").lower() not in ("0", "false", "no")
        self._cache: dict[tuple, tuple[float, QuickResult, Any]] = {}
        # глубина размышлений маршрутизатора: с размышлением Haiku понимает сложные и голосовые вопросы заметно лучше
        self.router_effort = os.getenv("ROUTER_EFFORT", "medium")
        # если дешёвая модель ответила с ошибкой (непонятная дата, нет такого блюда/ресторана) — переспросить эту
        self.escalate_model = os.getenv("ROUTER_ESCALATE_MODEL", os.getenv("CLAUDE_MODEL", "claude-opus-5-5"))
        self.names: dict[str, list[str]] = {}
        self._names_at = 0.0
        self.book: Any = None            # reports.ReportBook — шаблоны конструктора (ставит Services)
        # дневной бюджет на ИИ исчерпан → без переспроса у дорогой модели и без комментариев (ставит Services)
        self.over_budget: Any = lambda: False

    # ---------- настоящие названия: блюда, группы, сотрудники (для понимания голосовых и опечаток)
    async def vocabulary(self, force: bool = False) -> dict[str, list[str]]:
        """Названия из продаж за 60 дней (из своей базы, если она есть), обновляются раз в 6 часов."""
        if not force and self.names and time.monotonic() - self._names_at < 6 * 3600:
            return self.names
        if self.iiko is None:
            return self.names
        today = date.today()
        org = self.base_org                 # названия — по всей сети, общие для всех ролей
        deps = list(org.allowed_departments or org.chain_departments
                    or ([org.restaurant] if org.restaurant else []))
        args = {"date_from": (today - timedelta(days=60)).isoformat(), "date_to": today.isoformat(),
                "sort_by": "revenue", "limit": 400, **({"departments": deps} if deps else {})}
        names: dict[str, list[str]] = {}
        ctx = ToolContext(iiko=self.iiko, org=org, store=ResultStore())
        for key, by in (("блюда", "dish"), ("группы", "dish_group"), ("сотрудники", "waiter")):
            try:
                d = await call_tool(ctx, "sales_breakdown", {**args, "group_by": by})
                names[key] = [str(x[by]) for x in d.get("строки") or [] if x.get(by)]
            except Exception as e:
                log.info("названия «%s» не получены: %s", key, e)
        if any(names.values()):
            self.names, self._names_at = names, time.monotonic()
        return self.names

    def template_names(self) -> list[str]:
        return self.book.template_names() if self.book is not None else []

    def _names_block(self) -> str:
        tpl = self.template_names()
        if not any(self.names.values()) and not tpl:
            return "СПИСОК НАЗВАНИЙ: пока не загружен."
        parts = ["СПИСОК НАЗВАНИЙ (как в iiko; сверяй с ним блюда, группы и имена из вопроса)"]
        for key, vals in self.names.items():
            if vals:
                parts.append(f"{key}: " + "; ".join(vals))
        if tpl:
            parts.append("шаблоны отчётов: " + "; ".join(tpl))
        return "\n".join(parts)

    def _thinking(self) -> dict:
        """Haiku можно без размышлений (дешевле). Opus 5.5 и Sonnet 5.5 так не умеют — им только низкая глубина."""
        return {"thinking": {"type": "disabled"}} if self.model.startswith("claude-haiku") else {}

    # ---------- понимание вопроса
    async def route(self, question: str, prev: Any, today: date) -> tuple[list[Route] | Clarify | None, float]:
        """Вопрос → список отчётов (1–4), Clarify (нужно уточнение), Chat (просто разговор) или None (полный ассистент).
        Если дешёвая модель ошиблась (дата, ресторан, название не сходятся), вопрос разбирает ROUTER_ESCALATE_MODEL."""
        q = re.sub(r"\(голосовое сообщение, расшифровка\)\s*", "", question).strip()
        prev_list = prev if isinstance(prev, list) else ([prev] if prev else [])
        prev_txt = ("Прошлый отчёт в этом разговоре: " + "; ".join(r.describe() for r in prev_list) + ".") if prev_list else ""
        try:
            await self.vocabulary()
        except Exception as e:
            log.info("словарь названий не обновлён: %s", e)
        context = ROUTER_CONTEXT.format(
            today=today.isoformat(), weekday=WEEKDAYS[today.weekday()], calendar=calendar_text(today),
            restaurant=self.org.restaurant or "—",
            chain=", ".join(self.org.chain_departments) or "—",
            deps=", ".join(_with_aliases(d, self.org.aliases)
                           for d in (self.org.allowed_departments or self.org.chain_departments)) or "—", prev=prev_txt)
        # справочник и названия меняются редко — кэшируются (чтение из кэша в 10 раз дешевле); дата — после них
        system = [{"type": "text", "text": ROUTER_GUIDE},
                  {"type": "text", "text": self._names_block(), "cache_control": {"type": "ephemeral"}},
                  {"type": "text", "text": context}]
        result, problem, cost = await self._ask_router(self.model, system, q, today)
        if problem and self.escalate_model and self.escalate_model != self.model and not self.over_budget():
            log.info("маршрутизатор %s: %s — переспрашиваю %s", self.model, problem, self.escalate_model)
            try:
                result2, problem2, cost2 = await self._ask_router(self.escalate_model, system, q, today)
                cost += cost2
                if not problem2:
                    result = result2
            except Exception as e:
                log.warning("старшая модель не ответила: %s", e)
        return result, cost

    async def _ask_router(self, model: str, system: list, q: str, today: date) -> tuple[Any, str, float]:
        """(результат, проблема, цена). Проблема — признак, что модель ошиблась и стоит переспросить старшую."""
        resp = await self.client.messages.create(
            model=model, max_tokens=4000, system=system,
            messages=[{"role": "user", "content": q[:4000]}],
            output_config={"effort": self.router_effort, "format": {"type": "json_schema", "schema": ROUTER_SCHEMA}},
        )
        cost = cost_usd(getattr(resp, "model", model) or model, getattr(resp, "usage", None))
        if getattr(resp, "stop_reason", "") in ("refusal", "max_tokens"):
            return None, f"stop_reason={resp.stop_reason}", cost
        text = next((b.text for b in resp.content if getattr(b, "type", "") == "text"), "")
        try:
            data = json.loads(text)
        except ValueError:
            return None, "ответ не JSON", cost
        if isinstance(data, dict) and str(data.get("clarify") or "").strip() and not data.get("requests"):
            return Clarify(str(data["clarify"]).strip()[:300]), "", cost
        reply = str(data.get("reply") or "").strip() if isinstance(data, dict) else ""
        if reply and not data.get("requests"):
            # цифры в болтовне — значит, модель что-то выдумала о ресторане: пусть отвечает ассистент по данным
            return (None, "", cost) if re.search(r"\d", reply) else (Chat(reply[:600]), "", cost)
        reqs = data.get("requests") if isinstance(data, dict) and "requests" in data else [data]
        if not isinstance(reqs, list) or not reqs:
            return None, "пустой ответ", cost
        if any(isinstance(r, dict) and r.get("intent") == "other" for r in reqs):
            return None, "", cost          # хоть одну часть не собрать готовым отчётом — отвечает ассистент
        routes: list[Route] = []
        problems = []
        for r in reqs[:MAX_PARTS]:
            route, problem = self._check(r, today)
            if route is None:
                return None, problem, cost
            if problem:
                problems.append(problem)      # отчёт собрать можно, но старшая модель может понять точнее
            if route.key() not in {x.key() for x in routes}:
                routes.append(route)
        if routes and (p := period_problem(q, routes, today)):
            problems.append(p)
        return routes, "; ".join(problems), cost

    def _check(self, r: Any, today: date) -> tuple[Route | None, str]:
        """Разбор одного отчёта с проверкой: даты, рестораны, и что блюдо/сотрудник есть в iiko."""
        route = self._one(r, today)
        if route is None:
            return None, f"не разобрать: {json.dumps(r, ensure_ascii=False)[:200]}"
        if route.intent == "dishes" and route.item:
            groups = self.names.get("группы") or []
            best, cands = resolve_name(route.item, groups) if groups else (route.item, [])
            if best:
                route.item = best
            elif not cands:
                return route, f"нет группы «{route.item}»"
        if route.intent in ("dish", "waiter", "template"):
            names = (self.template_names() if route.intent == "template"
                     else self.names.get("блюда" if route.intent == "dish" else "сотрудники") or [])
            if names:
                best, cands = resolve_name(route.item, names)
                if best:
                    route.item = best
                elif not cands:
                    return route, f"нет «{route.item}» среди названий"   # старшая модель может узнать по звучанию
        return route, ""

    def _one(self, r: Any, today: date) -> Route | None:
        try:
            intent = r["intent"]
            d1, d2 = date.fromisoformat(r["date_from"]), date.fromisoformat(r["date_to"])
            cf, ct = (r.get("compare_from") or "").strip(), (r.get("compare_to") or "").strip()
            cmp = (date.fromisoformat(cf), date.fromisoformat(ct)) if cf and ct else None
        except (ValueError, KeyError, TypeError, AttributeError):
            return None
        if intent not in INTENTS or intent == "other":
            return None
        if d1 > d2 or d2 > today or (d2 - d1).days > 366:
            return None
        if cmp and (cmp[0] > cmp[1] or cmp[1] > today or (cmp[1] - cmp[0]).days > 366):
            return None
        item = str(r.get("item") or "").strip()[:100]
        if intent in ("dish", "waiter", "template") and not item:
            return None
        if intent in ("stock", "on_shift"):
            d1 = d2 = today
        if r.get("scope") == "chain":
            deps = list(self.org.chain_departments)
        elif r.get("scope") == "list":
            deps = [x for x in r.get("restaurants") or [] if x]
        else:
            deps = [self.org.restaurant] if self.org.restaurant else []
        try:
            deps = resolve_departments(ToolContext(iiko=None, org=self.org), deps)
        except Exception:
            return None       # нет доступа к названному ресторану — пусть ответит ассистент
        return Route(intent, d1, d2, deps, cmp, item)

    # ---------- как понял (для подтверждения)
    TITLES = {
        "report": "📊 Отчёт для руководителя", "summary": "💰 Выручка, чеки, средний чек", "dishes": "🍽 Топ блюд",
        "groups": "📂 Продажи по группам блюд", "waiters": "👤 Официанты", "hours": "🕐 Выручка по часам",
        "cash": "💵 Кассовые смены", "stock": "📦 Минусовые остатки на складе", "deleted": "🗑 Удаления блюд",
        "on_shift": "🧑‍🍳 Кто сейчас на смене", "paytypes": "💳 Оплаты по типам", "weekdays": "📅 Выручка по дням недели",
        "discounts": "🏷 Скидки", "abc": "🔤 ABC-анализ меню", "dish": "🍽 Блюдо", "waiter": "👤 Сотрудник",
        "why": "📉 Почему изменилась выручка", "template": "📋 Шаблон", "forecast": "🎯 План и прогноз месяца",
    }

    def describe(self, r: Route, today: date) -> str:
        """«📊 Отчёт для руководителя · Ресторан А · вчера, вс, 6 декабря (сравнение с вс, 29 ноября)»."""
        title = self.TITLES.get(r.intent, r.intent) + (f" «{r.item}»" if r.item else "")
        when = "сейчас" if r.intent in ("stock", "on_shift") else period_name(r.d1, r.d2, today)
        text = f"{title} · {self._scope(r.deps)} · {when}"
        if r.intent in ("report", "summary", "why", "dish", "waiter") and (r.cmp or not r.d1 == r.d2 == today):
            c1, c2 = self._cmp(r)
            text += f" (сравнение с {period_name(c1, c2, today)})"
        return text

    # ---------- готовый ответ
    async def answer(self, routes: Route | list[Route], today: date | None = None, comment: bool = True) -> QuickResult:
        routes = [routes] if isinstance(routes, Route) else list(routes)
        today = today or date.today()
        live = any(r.d2 >= today or r.intent in ("stock", "on_shift") for r in routes)
        key = (tuple(r.key() for r in routes), comment)
        hit = None if any(r.intent == "template" for r in routes) else self._cache.get(key)   # шаблон могли изменить
        if hit and hit[0] > time.monotonic():
            res = hit[1]
            return QuickResult(res.text, list(res.runs), list(res.attachments), 0.0, routes)
        ctx = ToolContext(iiko=self.iiko, org=self.org, store=ResultStore())
        parts, all_facts = [], {}
        for r in routes:
            title, body, facts = await getattr(self, f"_{r.intent}")(ctx, r, today)
            parts.append(f"{title}\n\n{body}".strip())
            if facts:
                all_facts[title] = facts
        cost = 0.0
        text = "\n\n— — —\n\n".join(parts)
        if comment and self.comments and all_facts and not self.over_budget():
            facts = next(iter(all_facts.values())) if len(all_facts) == 1 else all_facts
            c, cost = await self._comment(" / ".join(all_facts), facts, shown=text)
            if c:
                text += f"\n\n💬 {c}"
        if live:
            text += f"\n\nДанные на {datetime.now():%H:%M}."
        res = QuickResult(text, ctx.runs, ctx.attachments, cost, routes)
        self._cache[key] = (time.monotonic() + (60 if live else 600), res, None)
        if len(self._cache) > 500:
            now = time.monotonic()
            self._cache = {k: v for k, v in self._cache.items() if v[0] > now}
        return res

    async def _comment(self, title: str, facts: dict, shown: str = "") -> tuple[str, float]:
        try:
            resp = await self.client.messages.create(
                model=self.model, max_tokens=400, system=COMMENT_SYSTEM,
                messages=[{"role": "user", "content": f"{title}\nВалюта: {self._cur()}\n"
                                                      f"{json.dumps(facts, ensure_ascii=False)}"}],
                **self._thinking(), output_config={"effort": "low"},
            )
        except Exception as e:
            log.warning("комментарий не получен: %s", e)
            return "", 0.0
        cost = cost_usd(getattr(resp, "model", self.model) or self.model, getattr(resp, "usage", None))
        text = " ".join(b.text for b in resp.content if getattr(b, "type", "") == "text").strip()
        text = re.sub(r"[*_#`]", "", text)
        if not text or getattr(resp, "stop_reason", "") == "refusal":
            return "", cost
        if not comment_is_grounded(text, [facts, shown]):      # число должно быть в данных или в самом отчёте
            log.warning("комментарий отброшен: число не из отчёта: %s", text)
            return "", cost
        return fix_currency(text, self._cur()), cost

    # ---------- общие куски
    def _cur(self) -> str:
        return self.org.currency

    def _scope(self, deps: list[str]) -> str:
        if deps and set(deps) == set(self.org.chain_departments) and len(deps) > 1:
            return self.org.chain_name or "Вся сеть"
        return ", ".join(deps) if deps else "Все рестораны"

    def _head(self, icon: str, what: str, r: Route, today: date) -> str:
        return f"{icon} {what} · {self._scope(r.deps)}\n{period_name(r.d1, r.d2, today)}"

    def _args(self, r: Route, d1: date | None = None, d2: date | None = None, **kw: Any) -> dict:
        return {"date_from": (d1 or r.d1).isoformat(), "date_to": (d2 or r.d2).isoformat(),
                "departments": list(r.deps), **kw}

    @staticmethod
    def _cmp(r: Route) -> tuple[date, date]:
        return r.cmp or compare_range(r.d1, r.d2)

    async def _rows(self, ctx: ToolContext, r: Route, by: str, d1: date | None = None, d2: date | None = None,
                    **kw: Any) -> list[dict]:
        """Все строки разреза (без обрезки до топа)."""
        d = await call_tool(ctx, "sales_breakdown", self._args(r, d1, d2, group_by=by, sort_by="revenue", limit=1000, **kw))
        return d.get("строки") or []

    async def _totals(self, ctx: ToolContext, r: Route, today: date) -> tuple[str, dict]:
        cur = self._cur()
        now = await call_tool(ctx, "sales_summary", self._args(r, compare_previous=False))
        t = now["итого"]
        lines = [f"Выручка: {money(t.get('выручка_со_скидкой'), cur)}"]
        facts: dict[str, Any] = {"выручка": t.get("выручка_со_скидкой"), "чеков": t.get("чеков"),
                                 "средний_чек": t.get("средний_чек"), "гостей": t.get("гостей"),
                                 "фудкост_%": t.get("фудкост_%"), "скидки": t.get("скидки"),
                                 "наценки": t.get("наценки")}
        p = None
        c1, c2 = self._cmp(r)
        if r.cmp or not (r.d1 == r.d2 == today):   # сегодняшний день ещё идёт — с полным днём не сравниваем
            prev = await call_tool(ctx, "sales_summary", self._args(r, c1, c2, compare_previous=False))
            p = prev["итого"]
            facts["сравнение_с"] = period_name(c1, c2, today)
            facts["прошлый_период"] = {k: p.get(v) for k, v in (("выручка", "выручка_со_скидкой"), ("чеков", "чеков"),
                                                                ("средний_чек", "средний_чек"), ("гостей", "гостей"),
                                                                ("фудкост_%", "фудкост_%"))}
            if p.get("выручка_со_скидкой"):
                facts["изменение_выручки_%"] = round((t["выручка_со_скидкой"] - p["выручка_со_скидкой"])
                                                     / p["выручка_со_скидкой"] * 100, 1)
        g = (lambda k: p.get(k)) if p else (lambda k: None)
        lines[0] += change(t.get("выручка_со_скидкой"), g("выручка_со_скидкой"))
        lines += [f"Чеков: {num(t.get('чеков'))}{change(t.get('чеков'), g('чеков'))}",
                  f"Средний чек: {money(t.get('средний_чек'), cur)}{change(t.get('средний_чек'), g('средний_чек'))}"]
        if t.get("гостей") is not None:
            lines.append(f"Гостей: {num(t.get('гостей'))}{change(t.get('гостей'), g('гостей'))}")
        if t.get("фудкост_%") is not None:
            lines.append(f"Фудкост: {pct(t.get('фудкост_%'))}{change(t.get('фудкост_%'), g('фудкост_%'), points=True)}")
        if t.get("скидки"):
            lines.append(f"Скидки: {money(t.get('скидки'), cur)}")
        if t.get("наценки"):
            lines.append(f"Наценки: {money(t.get('наценки'), cur)}")
        days = (min(r.d2, today) - r.d1).days + 1
        if days > 1 and t.get("выручка_со_скидкой"):
            avg = t["выручка_со_скидкой"] / days
            note = ", сегодня — неполный день" if r.d2 >= today else ""
            lines.append(f"В среднем за день: {money(avg, cur)} ({plural(days, 'день', 'дня', 'дней')}{note})")
            facts["в_среднем_за_день"] = round(avg, 2)
            facts["дней"] = days
        if p is not None:
            note = " (сегодня — неполный день)" if r.d2 >= today else ""
            was = f": {money(p.get('выручка_со_скидкой'), cur)}" if p.get("выручка_со_скидкой") else ""
            lines.append(f"\nПрошлый период ({period_name(c1, c2, today)}){was}{note}")
            if p.get("выручка_со_скидкой") and t.get("выручка_со_скидкой") is not None:
                facts["разница_выручки"] = round(t["выручка_со_скидкой"] - p["выручка_со_скидкой"], 2)
        deps_rows = sorted(now.get("по_подразделениям") or [], key=lambda x: -(x.get("выручка_со_скидкой") or 0))
        if len(deps_rows) > 1:
            total = sum(x.get("выручка_со_скидкой") or 0 for x in deps_rows)
            lines.append("\nПо ресторанам:")
            for row in deps_rows:
                share = f" ({pct((row.get('выручка_со_скидкой') or 0) / total * 100)})" if total else ""
                lines.append(f"• {row['подразделение']} — {money(row.get('выручка_со_скидкой'), cur)}{share}, "
                             f"{_checks(row.get('чеков'))}, ср. чек {money(row.get('средний_чек'), cur)}")
            facts["по_ресторанам"] = {row["подразделение"]: row.get("выручка_со_скидкой") for row in deps_rows}
            if total:
                facts["доли_ресторанов_%"] = {row["подразделение"]: round((row.get("выручка_со_скидкой") or 0) / total * 100, 1)
                                              for row in deps_rows}
            a, b = deps_rows[0], deps_rows[1]
            ra, rb = a.get("выручка_со_скидкой") or 0, b.get("выручка_со_скидкой") or 0
            if len(deps_rows) == 2 and rb > 0:
                if r.vs:                            # только если об этом спросили — иначе лишний текст
                    lines.append(f"{a['подразделение']} — на {pct((ra / rb - 1) * 100)} больше, чем {b['подразделение']} "
                                 f"(+{money(ra - rb, cur)})")
                facts["разница_ресторанов"] = {"больше": a["подразделение"], "на_%": round((ra / rb - 1) * 100, 1),
                                               "на_сумму": round(ra - rb, 2)}
        return "\n".join(lines), facts

    async def _top_dishes(self, ctx: ToolContext, r: Route, n: int) -> tuple[str, list]:
        d = await call_tool(ctx, "sales_breakdown", self._args(r, group_by="dish", sort_by="revenue"))
        rows = (d.get("строки") or [])[:n]
        cur = self._cur()
        lines = [f"{i}. {x['dish']} — {money(x.get('выручка_со_скидкой'), cur)} · {num(x.get('блюд_шт'))} шт"
                 for i, x in enumerate(rows, 1)]
        return "\n".join(lines), [{"блюдо": x["dish"], "выручка": x.get("выручка_со_скидкой"),
                                   "шт": x.get("блюд_шт")} for x in rows]

    async def _waiters_block(self, ctx: ToolContext, r: Route, n: int, full: bool = False) -> tuple[str, list]:
        """Рейтинг официантов: учитывает смены и чеки, а не только общую выручку."""
        d = await call_tool(ctx, "waiter_performance", self._args(r))
        allw = d.get("официанты") or []
        rated = sorted([x for x in allw if x.get("место")], key=lambda x: x["место"])
        rows = (rated or sorted(allw, key=lambda x: -(x.get("выручка_со_скидкой") or 0)))[:n]
        cur, lines = self._cur(), []
        for i, x in enumerate(rows, 1):
            parts = [f"{money(x.get('выручка_со_скидкой'), cur)}"]
            if x.get("смен"):
                parts.append(f"{plural(x['смен'], 'смена', 'смены', 'смен')} ({money(x.get('выручка_на_смену'), cur)}/смена)")
            parts.append(f"ср. чек {money(x.get('средний_чек'), cur)}")
            if x.get("доля_чеков_с_допродажами_%") is not None:
                parts.append(f"допы в {pct(x['доля_чеков_с_допродажами_%'])} чеков")
            elif x.get("допродажи_доля_выручки_%") is not None:
                parts.append(f"допродажи {pct(x['допродажи_доля_выручки_%'])}")
            if full and x.get("допродажи_шт") is not None:
                parts.append(f"допов {num(x.get('допродажи_шт'))} шт на {money(x.get('допродажи_выручка'), cur)}")
            score = f" — {plural(round(x['рейтинг_баллы']), 'балл', 'балла', 'баллов')}" if x.get("рейтинг_баллы") is not None else ""
            lines.append(f"{i}. {x['официант']}{score}\n   " + " · ".join(parts))
        if full:
            t = d.get("среднее_по_команде") or {}
            avg = [f"за смену {money(t.get('выручка_на_смену'), cur)}" if t.get("выручка_на_смену") else "",
                   f"ср. чек {money(t.get('средний_чек'), cur)}" if t.get("средний_чек") else "",
                   f"допы в {pct(t['доля_чеков_с_допродажами_%'])} чеков" if t.get("доля_чеков_с_допродажами_%") else ""]
            if any(avg):
                lines.append("\nСреднее по команде: " + " · ".join(a for a in avg if a))
            out = [x["официант"] for x in allw if not x.get("место")]
            if rated and out:
                lines.append(f"Вне рейтинга (меньше 20 чеков): {', '.join(out[:8])}" + (" и др." if len(out) > 8 else ""))
            if rated:
                lines.append("Баллы: каждый показатель к лучшему в команде — выручка за смену, средний чек, допродажи.")
        return "\n".join(lines), [{"официант": x["официант"], "место": x.get("место"), "баллы": x.get("рейтинг_баллы"),
                                   "выручка": x.get("выручка_со_скидкой"), "смен": x.get("смен"),
                                   "средний_чек": x.get("средний_чек"),
                                   "доля_чеков_с_допами_%": x.get("доля_чеков_с_допродажами_%")} for x in rows]

    async def _attention(self, ctx: ToolContext, r: Route) -> tuple[list[str], dict]:
        cur, out, facts = self._cur(), [], {}
        try:
            cash = await call_tool(ctx, "cash_shifts", self._args(r))
            ct = cash.get("итого") or {}
            nbad = ct.get("смен_с_расхождением") or len(cash.get("смены_с_расхождением") or [])
            if nbad:
                short, over = ct.get("недостача") or 0, ct.get("излишек") or 0
                parts = ([f"недостача {money(abs(short), cur)}"] if short else []) + ([f"излишек +{money(over, cur)}"] if over else [])
                out.append(f"• Расхождения в кассе: {plural(nbad, 'смена', 'смены', 'смен')}, {', '.join(parts)}")
                facts["расхождения_смен"], facts["недостача"], facts["излишек"] = nbad, round(abs(short), 2), round(over, 2)
            shifts = cash.get("смены") or []
            unacc = [x for x in shifts if x.get("статус") == "UNACCEPTED"] \
                if any(x.get("статус") == "ACCEPTED" for x in shifts) else []   # не принимают вообще — не сигнал
            if unacc:
                out.append(f"• Не приняты кассовые смены: {len(unacc)}")
            if ct.get("смен_без_пересчёта_наличных"):
                out.append(f"• Наличные не пересчитаны: {plural(ct['смен_без_пересчёта_наличных'], 'смена', 'смены', 'смен')}")
                facts["непринятых_смен"] = len(unacc)
        except Exception as e:
            log.info("касса недоступна: %s", e)
        try:
            dl = await call_tool(ctx, "deleted_items", self._args(r))
            if dl.get("итого_сумма"):
                out.append(f"• Удаления: {money(dl['итого_сумма'], cur)} "
                           f"({plural(int(dl.get('итого_шт') or 0), 'позиция', 'позиции', 'позиций')})")
                facts["удалено_на_сумму"] = dl["итого_сумма"]
        except Exception as e:
            log.info("удаления недоступны: %s", e)
        try:
            st = await call_tool(ctx, "store_balances", {"departments": list(r.deps), "only_negative": True})
            neg = st.get("остатки") or []
            if neg:
                out.append(f"• Минус на складе сейчас: {plural(len(neg), 'позиция', 'позиции', 'позиций')} — "
                           + ", ".join(x.get("товар", "") for x in neg[:3]) + ("…" if len(neg) > 3 else ""))
                facts["минусовых_остатков"] = len(neg)
        except Exception as e:
            log.info("остатки недоступны: %s", e)
        return out, facts

    # ---------- отчёты
    async def _report(self, ctx: ToolContext, r: Route, today: date):
        if r.d1 == r.d2 < today and not r.cmp:      # отчёт за закрытый день — ежедневный отчёт по ТЗ
            return await self._daily(ctx, r, today)
        totals, facts = await self._totals(ctx, r, today)
        dishes, fd = await self._top_dishes(ctx, r, 5)
        waiters, fw = await self._waiters_block(ctx, r, 5)
        att, fa = await self._attention(ctx, r)
        parts = [totals, "🍽 Топ-5 блюд:\n" + (dishes or "нет продаж"), "👤 Официанты:\n" + (waiters or "нет данных")]
        parts.append("⚠️ Требует внимания:\n" + "\n".join(att) if att else "✅ Касса, удаления и склад — без замечаний")
        if (r.d2 - r.d1).days >= 2:
            await self._day_chart(ctx, r)
        facts.update({"топ_блюда": fd, "официанты": fw, **fa})
        return self._head("📊", "Отчёт", r, today), "\n\n".join(parts), facts

    def _day_block(self, x: dict) -> list[str]:
        cur = self._cur()
        ch1, ch7 = x.get("прошлый_день") or {}, x.get("неделю_назад") or {}
        rev = x.get("выручка_со_скидкой")
        out = [f"Выручка: {money(rev, cur)}" + (f" · план дня {money(x['план_дня'], cur)} "
                                                f"({pct(x.get('выполнение_плана_дня_%'))})" if x.get("план_дня") else "")]
        if x.get("план_месяца"):
            ahead = x.get("к_плану_нарастающим") or 0
            out.append(f"С начала месяца: {money(x.get('с_начала_месяца'), cur)} из {money(x['план_месяца'], cur)} "
                       f"({pct(x.get('выполнение_плана_месяца_%'))}) · {'опережение' if ahead >= 0 else 'отставание'} "
                       f"{money(abs(ahead), cur)}")
        out.append(f"Чеков: {num(x.get('чеков'))} · ср. чек {money(x.get('средний_чек'), cur)} · "
                   f"гостей {num(x.get('гостей'))}")
        if x.get("себестоимость") is not None:
            out.append(f"Себестоимость: {money(x['себестоимость'], cur)} ({pct(x.get('фудкост_%'))}) · "
                       f"валовая прибыль {money(x.get('валовая_прибыль'), cur)}")
        kb = x.get("кухня_бар") or {}
        if kb:      # мелкие категории (стафф, без категории) — одной строкой «прочее»
            big = {k: v for k, v in kb.items() if (v.get("доля_%") or 0) >= 1}
            rest = sum(v["выручка"] for k, v in kb.items() if k not in big)
            line = [f"{k} {money(v['выручка'], cur)} ({pct(v.get('доля_%'))})" for k, v in big.items()]
            if abs(rest) >= 1:
                line.append(f"прочее {money(rest, cur)}")
            out.append(" · ".join(line))
        u = x.get("допродажи")
        if u:
            out.append(f"Допродажи: {money(u['выручка'], cur)} ({pct(u.get('доля_выручки_%'))} выручки), "
                       f"{num(u.get('шт'))} шт" + (f", в {pct(u['доля_чеков_%'])} чеков" if u.get("доля_чеков_%") is not None else ""))
        extra = []
        if x.get("сетов_шт") is not None:
            extra.append(f"Сетов: {num(x['сетов_шт'])} шт")
        if x.get("возвраты"):
            extra.append(f"Возвраты: {money(x['возвраты'], cur)}")
        if x.get("скидки"):
            extra.append(f"Скидки: {money(x['скидки'], cur)}")
        if extra:
            out.append(" · ".join(extra))
        out.append(f"К прошлому дню: {money(ch1.get('выручка_со_скидкой'), cur)}{change(rev, ch1.get('выручка_со_скидкой'))}")
        out.append(f"К тому же дню прошлой недели: {money(ch7.get('выручка_со_скидкой'), cur)}"
                   f"{change(rev, ch7.get('выручка_со_скидкой'))}")
        out.append(f"Месяц к прошлому (тот же период): {money(x.get('прошлый_месяц_тот_же_период'), cur)}"
                   f"{change(x.get('с_начала_месяца'), x.get('прошлый_месяц_тот_же_период'))}")
        return out

    async def _daily(self, ctx: ToolContext, r: Route, today: date):
        d = await call_tool(ctx, "daily_report", {"date": r.d1.isoformat(), "departments": list(r.deps)})
        cur, t = self._cur(), d["итого"]
        parts = ["\n".join(self._day_block(t))]
        if t.get("план_месяца") and r.d1.month == today.month:     # прогноз пересчитывается каждый день
            try:
                fc = (await call_tool(ctx, "month_forecast", {"departments": list(r.deps)}))["итого"]
                base = (fc.get("прогноз") or {}).get("базовый")
                parts[0] += (f"\n🎯 Прогноз месяца: {money(base, cur)} "
                             f"({pct((fc.get('прогноз_выполнения_%') or {}).get('базовый'))} плана) · "
                             f"нужно в день {money(fc.get('нужно_в_день'), cur)}")
            except Exception as e:
                log.info("прогноз в отчёте: %s", e)
        for dep, x in (d.get("по_ресторанам") or {}).items():
            parts.append(f"▸ {dep}\n" + "\n".join(self._day_block(x)))
        cats = (t.get("категории") or [])[:6]
        if cats:
            parts.append("📂 Категории:\n" + "\n".join(f"• {c['категория']} — {money(c['выручка'], cur)} "
                                                         f"({pct(c.get('доля_%'))})" for c in cats))
        ch = t.get("главные_изменения_к_неделе_назад") or {}
        moves = [f"▲ {c['категория']} +{money(c['на_сумму'], cur)}" for c in ch.get("рост") or []]
        moves += [f"▼ {c['категория']} {money(c['на_сумму'], cur)}" for c in ch.get("падение") or []]
        if moves:
            parts.append("📈 Изменения к прошлой неделе:\n" + "\n".join(moves))
        ws = d.get("официанты") or []
        rated = sorted([w for w in ws if w.get("место")], key=lambda w: w["место"])
        top = rated or sorted(ws, key=lambda w: -(w.get("выручка_со_скидкой") or 0))
        if top:
            lines = []
            for i, w in enumerate(top[:5], 1):
                sc = f" · {num(w['рейтинг_баллы'])} б." if w.get("рейтинг_баллы") is not None else ""
                up = (f" · допы в {pct(w['доля_чеков_с_допродажами_%'])} чеков"
                      if w.get("доля_чеков_с_допродажами_%") is not None else "")
                lines.append(f"{i}. {w['официант']} — {money(w.get('выручка_со_скидкой'), cur)}, "
                             f"ср. чек {money(w.get('средний_чек'), cur)}{up}{sc}")
            parts.append(("👤 Рейтинг официантов:\n" if rated else "👤 Официанты:\n") + "\n".join(lines))
        att, fa = await self._attention(ctx, r)
        parts.append("⚠️ Требует внимания:\n" + "\n".join(att) if att else "✅ Касса, удаления и склад — без замечаний")
        if d.get("предупреждения"):
            parts.insert(0, "\n".join("❗ " + w for w in d["предупреждения"]))
        facts = {"итого": {k: v for k, v in t.items() if k != "категории"}, "по_ресторанам": d.get("по_ресторанам"),
                 "категории": cats, "официанты": top[:5], **fa}
        return self._head("📊", "Отчёт за день", r, today), "\n\n".join(parts), facts

    async def _day_chart(self, ctx: ToolContext, r: Route) -> None:
        from .outputs import render_chart
        try:
            d = await call_tool(ctx, "sales_breakdown", self._args(r, group_by="day", sort_by="revenue"))
            rows = sorted(d.get("строки") or [], key=lambda x: str(x.get("day")))
            png = render_chart(rows, "day", ["выручка_со_скидкой"], title=f"Выручка по дням, {self._cur()}", kind="bar")
            ctx.attachments.append(Attachment("photo", png, f"Выручка по дням · {self._scope(r.deps)}"))
        except Exception as e:
            log.info("график не построен: %s", e)

    async def _forecast(self, ctx: ToolContext, r: Route, today: date):
        month = r.d1.strftime("%Y-%m")
        d = await call_tool(ctx, "month_forecast", {"month": month, "departments": list(r.deps)})
        cur = self._cur()

        def block(x: dict) -> list[str]:
            p = x.get("прогноз") or {}
            out = []
            if x.get("план"):
                out.append(f"План: {money(x['план'], cur)} · факт {money(x.get('факт'), cur)} ({pct(x.get('выполнение_%'))})")
            else:
                out.append(f"Факт: {money(x.get('факт'), cur)} · плана нет")
            if x.get("осталось_дней"):
                pp = x.get("прогноз_выполнения_%") or {}
                out.append("Прогноз: " + " · ".join(
                    f"{n} {money(p.get(k), cur)}" + (f" ({pct(pp.get(k))})" if pp.get(k) is not None else "")
                    for k, n in (("консервативный", "минимум"), ("базовый", "база"), ("оптимистичный", "максимум"))))
                if x.get("план"):
                    dev = (x.get("отклонение_от_плана") or {}).get("базовый") or 0
                    out.append(("Перевыполнение" if dev >= 0 else "Недовыполнение") + f" по базе: {money(abs(dev), cur)}")
                    out.append(f"Нужно в день до плана: {money(x.get('нужно_в_день'), cur)} "
                               f"(сейчас {money(x.get('в_среднем_за_день'), cur)}) · осталось дней: {x['осталось_дней']}")
            return out

        lines = block(d["итого"])
        for dep, x in (d.get("по_ресторанам") or {}).items():
            lines += ["", f"▸ {dep}"] + block(x)
        if not d.get("план_задан"):
            lines.append("\nПлан на месяц не задан в настройках ([plans] в org.toml).")
        head = f"🎯 План и прогноз · {self._scope(r.deps)}\n{month} · факт по {d.get('факт_по')}"
        return head, "\n".join(lines), {k: d.get(k) for k in ("итого", "по_ресторанам", "месяц", "факт_по")}

    async def _summary(self, ctx: ToolContext, r: Route, today: date):
        totals, facts = await self._totals(ctx, r, today)
        return self._head("💰", "Выручка", r, today), totals, facts

    async def _dishes(self, ctx: ToolContext, r: Route, today: date):
        if not r.item:
            d = await call_tool(ctx, "sales_breakdown", self._args(r, group_by="dish", sort_by="revenue", limit=500))
            rows = d.get("строки") or []
            what = "Топ блюд"
        else:            # блюда одной группы меню: «какой десерт лучше продаётся»
            d = await call_tool(ctx, "sales_breakdown", self._args(r, group_by="dish_group", group_by2="dish",
                                                                   sort_by="revenue", limit=1000))
            g = _norm(r.item)
            rows = sorted((x for x in d.get("строки") or [] if _norm(str(x.get("dish_group", ""))) == g),
                          key=lambda x: -(x.get("выручка_со_скидкой") or 0))
            what = f"Топ блюд · {r.item}"
        cur = self._cur()
        top = rows[:10]
        lines = [f"{i}. {x['dish']} — {money(x.get('выручка_со_скидкой'), cur)} · {num(x.get('блюд_шт'))} шт"
                 for i, x in enumerate(top, 1)]
        facts: dict[str, Any] = {"топ_блюда": [{"блюдо": x["dish"], "выручка": x.get("выручка_со_скидкой"),
                                                "шт": x.get("блюд_шт")} for x in top]}
        if rows:
            q = max(rows, key=lambda x: x.get("блюд_шт") or 0)
            lines.append(f"\nБольше всего в штуках: {q['dish']} — {num(q.get('блюд_шт'))} шт "
                         f"({money(q.get('выручка_со_скидкой'), cur)})")
            facts["лидер_по_штукам"] = {"блюдо": q["dish"], "шт": q.get("блюд_шт"), "выручка": q.get("выручка_со_скидкой")}
            if r.item:
                facts["группа"] = r.item
        return self._head("🍽", what, r, today), "\n".join(lines) or "Продаж нет.", facts

    async def _groups(self, ctx: ToolContext, r: Route, today: date):
        d = await call_tool(ctx, "sales_breakdown", self._args(r, group_by="dish_group", sort_by="revenue"))
        rows = d.get("строки") or []
        cur = self._cur()
        text = "\n".join(f"• {x['dish_group']} — {money(x.get('выручка_со_скидкой'), cur)} ({pct(x.get('доля_выручки_%'))})"
                         for x in rows)
        return (self._head("📂", "Группы блюд", r, today), text or "Продаж нет.",
                {"группы": {x["dish_group"]: x.get("доля_выручки_%") for x in rows}})

    async def _waiters(self, ctx: ToolContext, r: Route, today: date):
        text, rows = await self._waiters_block(ctx, r, 15, full=True)
        return self._head("👤", "Официанты", r, today), text or "Нет данных.", {"официанты": rows}

    async def _hours(self, ctx: ToolContext, r: Route, today: date):
        d = await call_tool(ctx, "sales_breakdown", self._args(r, group_by="hour", sort_by="revenue"))
        rows = sorted(d.get("строки") or [], key=lambda x: int(x.get("hour") or 0))
        if not rows:
            return self._head("🕐", "По часам", r, today), "Продаж нет.", {}
        cur, top = self._cur(), max(rows, key=lambda x: x.get("выручка_со_скидкой") or 0)
        mx = top.get("выручка_со_скидкой") or 1
        lines = [f"{int(x['hour']):02d}:00  {'▇' * max(1, round((x.get('выручка_со_скидкой') or 0) / mx * 12))} "
                 f"{money(x.get('выручка_со_скидкой'), cur)}" for x in rows]
        lines.append(f"\nПик: {int(top['hour']):02d}:00 — {money(mx, cur)}")
        return (self._head("🕐", "Выручка по часам", r, today), "\n".join(lines),
                {"пик_час": int(top["hour"]), "пик_выручка": mx})

    async def _cash(self, ctx: ToolContext, r: Route, today: date):
        d = await call_tool(ctx, "cash_shifts", self._args(r))
        t, cur = d.get("итого") or {}, self._cur()
        lines = [f"Смен: {num(t.get('смен'))}", f"Наличные: {money(t.get('наличные'), cur)}",
                 f"Карты: {money(t.get('карты'), cur)}",
                 f"Недостача: {money(abs(t.get('недостача') or 0), cur)} · излишек: +{money(t.get('излишек') or 0, cur)}"
                 + (f" ({plural(t.get('смен_с_расхождением'), 'смена', 'смены', 'смен')} с расхождением)" if t.get('смен_с_расхождением') else "")]
        bad = d.get("смены_с_расхождением") or []
        if bad:
            lines.append("\nСмены с расхождением:")
            lines += [f"• №{x.get('смена_№')} от {str(x.get('открыта', ''))[:10]} — {money(x.get('расхождение'), cur)}, "
                      f"кассир {x.get('кассир') or '—'}" for x in bad[:10]]
        shifts = d.get("смены") or []
        unacc = [x for x in shifts if x.get("статус") == "UNACCEPTED"] \
            if any(x.get("статус") == "ACCEPTED" for x in shifts) else []
        if unacc:
            lines.append(f"\nНе приняты: {plural(len(unacc), 'смена', 'смены', 'смен')}")
        if t.get("смен_без_пересчёта_наличных"):
            lines.append(f"\nНаличные не пересчитаны: {plural(t['смен_без_пересчёта_наличных'], 'смена', 'смены', 'смен')} — "
                         "остаток в iiko не введён, расхождение по ним неизвестно.")
        return (self._head("💵", "Касса", r, today), "\n".join(lines),
                {"итого": t, "смен_с_расхождением": len(bad), "непринятых": len(unacc)})

    async def _stock(self, ctx: ToolContext, r: Route, today: date):
        d = await call_tool(ctx, "store_balances", {"departments": list(r.deps), "only_negative": True})
        neg, cur = d.get("остатки") or [], self._cur()
        if not neg:
            body = "Минусовых остатков нет."
        else:
            body = "Минусовые остатки:\n" + "\n".join(
                f"• {x.get('товар')} ({x.get('склад')}): {x.get('остаток')}" for x in neg[:20])
        return (self._head("📦", "Склад", r, today), body + "\n\nПолные остатки — в приложении, раздел «Склад».",
                {"минусовых": len(neg)})

    async def _deleted(self, ctx: ToolContext, r: Route, today: date):
        d = await call_tool(ctx, "deleted_items", self._args(r))
        cur, rows = self._cur(), d.get("строки") or []
        kind = {"DELETED_WITH_WRITEOFF": "со списанием", "DELETED_WITHOUT_WRITEOFF": "без списания"}
        body = f"Удалено на {money(d.get('итого_сумма'), cur)}, {num(d.get('итого_шт'))} поз."
        if rows:
            body += "\n\nКто удалял:\n" + "\n".join(
                f"• {x.get('waiter') or '—'} — {money(x.get('сумма'), cur)}, {num(x.get('шт'))} шт "
                f"({kind.get(x.get('тип_удаления'), x.get('тип_удаления'))})" for x in rows[:10])
        return self._head("🗑", "Удаления", r, today), body, {"итого": d.get("итого_сумма"), "шт": d.get("итого_шт")}

    async def _on_shift(self, ctx: ToolContext, r: Route, today: date):
        d = await call_tool(ctx, "employee_attendance", self._args(r))
        rows = [x for x in d.get("явки") or [] if "на смене" in str(x.get("конец", ""))]
        body = ("\n".join(f"• {x.get('сотрудник')} — {x.get('должность') or ''}, с {str(x.get('начало', ''))[11:16]}"
                          for x in rows) if rows else "Сейчас открытых смен нет.")
        return self._head("🧑‍🍳", f"На смене: {len(rows)}", r, today), body, {}

    # ---------- новые отчёты
    async def _paytypes(self, ctx: ToolContext, r: Route, today: date):
        rows, cur = await self._rows(ctx, r, "pay_type"), self._cur()
        text = "\n".join(f"• {x['pay_type']} — {money(x.get('выручка_со_скидкой'), cur)} ({pct(x.get('доля_выручки_%'))}), "
                         f"{plural(x.get('чеков') or 0, 'чек', 'чека', 'чеков')}" for x in rows)
        return (self._head("💳", "Оплаты", r, today), text or "Продаж нет.",
                {"оплаты": {x["pay_type"]: {"выручка": x.get("выручка_со_скидкой"), "доля_%": x.get("доля_выручки_%")}
                            for x in rows}})

    async def _weekdays(self, ctx: ToolContext, r: Route, today: date):
        rows, cur = await self._rows(ctx, r, "weekday"), self._cur()
        if not rows:
            return self._head("📅", "По дням недели", r, today), "Продаж нет.", {}
        days = [0] * 7
        d = r.d1
        while d <= r.d2:
            days[d.weekday()] += 1
            d += timedelta(days=1)

        def wd(x: dict) -> int:
            m = re.match(r"\s*(\d)", str(x.get("weekday")))
            if m:
                return int(m.group(1)) - 1
            name = str(x.get("weekday")).casefold()
            return next((i for i, w in enumerate(WEEKDAYS) if name.startswith(w[:3])), 0)

        avg = []
        for x in rows:
            i = wd(x)
            n = days[i] or 1
            avg.append((i, (x.get("выручка_со_скидкой") or 0) / n, (x.get("чеков") or 0) / n, x.get("средний_чек"), days[i]))
        avg.sort()
        mx = max(a[1] for a in avg) or 1
        lines = [f"{WD_SHORT[i]}  {'▇' * max(1, round(v / mx * 12))} {money(v, cur)} в день, {plural(round(c), 'чек', 'чека', 'чеков')}, "
                 f"ср. чек {money(ac, cur)}" + (f" ({n} дн.)" if n != max(days) else "") for i, v, c, ac, n in avg]
        best, worst = max(avg, key=lambda a: a[1]), min(avg, key=lambda a: a[1])
        lines.append(f"\nСильнее всего — {WEEKDAYS[best[0]]}, слабее — {WEEKDAYS[worst[0]]}. Суммы — в среднем за один такой день.")
        return (self._head("📅", "Выручка по дням недели", r, today), "\n".join(lines),
                {"в_среднем_за_день": {WEEKDAYS[i]: round(v) for i, v, *_ in avg}})

    async def _discounts(self, ctx: ToolContext, r: Route, today: date):
        rows, cur = await self._rows(ctx, r, "discount_type"), self._cur()
        total = sum(x.get("выручка_со_скидкой") or 0 for x in rows)
        disc = [x for x in rows if (x.get("скидки") or 0) > 0]
        s = sum(x.get("скидки") or 0 for x in disc)
        base = total + s
        body = [f"Скидки: {money(s, cur)} — {pct(s / base * 100 if base else 0)} от суммы без скидки"]
        if disc:
            body.append("\nПо видам:")
            body += [f"• {x['discount_type']} — {money(x.get('скидки'), cur)}, {plural(x.get('чеков') or 0, 'чек', 'чека', 'чеков')}"
                     for x in sorted(disc, key=lambda x: -(x.get("скидки") or 0))[:10]]
        return (self._head("🏷", "Скидки", r, today), "\n".join(body),
                {"скидки": round(s, 2), "доля_%": round(s / base * 100, 1) if base else 0,
                 "по_видам": {x["discount_type"]: x.get("скидки") for x in disc}})

    async def _abc(self, ctx: ToolContext, r: Route, today: date):
        d = await call_tool(ctx, "menu_abc", self._args(r, limit=500))
        rows, cur = d.get("блюда") or [], self._cur()
        if not rows:
            return self._head("🔤", "ABC меню", r, today), "Продаж нет.", {}
        cls = lambda x: (x.get("ABC_выручка") or "?")
        a = [x for x in rows if cls(x) == "A"]
        c = sorted([x for x in rows if cls(x) == "C"], key=lambda x: x.get("выручка") or 0)
        lines = [f"Блюд: {len(rows)} · A: {len(a)} · B: {sum(1 for x in rows if cls(x) == 'B')} · C: {len(c)} (по выручке)",
                 f"\nA — дают {num((d.get('пороги') or {}).get('A', 80))}% выручки:"]
        lines += [f"• {x['блюдо']} — {money(x.get('выручка'), cur)}, {num(x.get('продано_шт'))} шт"
                  + (f", фудкост {pct(x.get('фудкост_%'))}" if x.get("фудкост_%") is not None else "") for x in a[:7]]
        if c:
            lines.append("\nC — кандидаты на пересмотр:")
            lines += [f"• {x['блюдо']} — {money(x.get('выручка'), cur)}, {num(x.get('продано_шт'))} шт, класс {x.get('класс')}"
                      for x in c[:10]]
        lines.append("\nКласс — три буквы: выручка, количество, прибыль.")
        return (self._head("🔤", "ABC-анализ меню", r, today), "\n".join(lines),
                {"A": [x["блюдо"] for x in a[:7]], "C": {x["блюдо"]: x.get("выручка") for x in c[:10]}, "всего_блюд": len(rows)})

    async def _dish(self, ctx: ToolContext, r: Route, today: date):
        cur = self._cur()
        rows = await self._rows(ctx, r, "dish")
        found = find_rows(rows, "dish", r.item)[:5]
        head = self._head("🍽", f"Блюдо «{r.item}»", r, today)
        if not found:
            return head, f"Продаж блюда «{r.item}» за этот период нет (или в iiko оно называется иначе).", {}
        c1, c2 = self._cmp(r)
        prev = {x["dish"]: x for x in await self._rows(ctx, r, "dish", c1, c2)}
        by_w = await self._rows(ctx, r, "dish", group_by2="waiter")
        lines, facts = [], {}
        for x in found:
            p = prev.get(x["dish"], {})
            block = (f"{x['dish']}\nВыручка: {money(x.get('выручка_со_скидкой'), cur)}"
                         f"{change(x.get('выручка_со_скидкой'), p.get('выручка_со_скидкой'))}\n"
                         f"Продано: {num(x.get('блюд_шт'))} шт{change(x.get('блюд_шт'), p.get('блюд_шт'))} · "
                         f"доля выручки {pct(x.get('доля_выручки_%'))}"
                         + (f" · фудкост {pct(x.get('фудкост_%'))}" if x.get("фудкост_%") is not None else ""))
            ws = sorted([w for w in by_w if w.get("dish") == x["dish"]], key=lambda w: -(w.get("блюд_шт") or 0))[:5]
            if ws:
                block += "\nКто продаёт: " + ", ".join(f"{w.get('waiter')} — {num(w.get('блюд_шт'))} шт" for w in ws)
            lines.append(block)
            facts[x["dish"]] = {"выручка": x.get("выручка_со_скидкой"), "шт": x.get("блюд_шт"),
                                "выручка_раньше": p.get("выручка_со_скидкой"), "шт_раньше": p.get("блюд_шт"),
                                "доля_%": x.get("доля_выручки_%"), "фудкост_%": x.get("фудкост_%")}
        return head, "\n\n".join(lines) + f"\n\nПрошлый период: {period_name(c1, c2, today)}", facts

    async def _waiter(self, ctx: ToolContext, r: Route, today: date):
        cur = self._cur()
        d = await call_tool(ctx, "waiter_performance", self._args(r))
        found = find_rows(d.get("официанты") or [], "официант", r.item)[:3]
        head = self._head("👤", f"Сотрудник «{r.item}»", r, today)
        if not found:
            return head, f"Продаж у «{r.item}» за этот период нет (или в iiko имя записано иначе).", {}
        c1, c2 = self._cmp(r)
        pd = await call_tool(ctx, "waiter_performance", self._args(r, c1, c2))
        prev = {x["официант"]: x for x in pd.get("официанты") or []}
        dishes = await self._rows(ctx, r, "dish", group_by2="waiter")
        blocks, facts = [], {}
        for x in found:
            p = prev.get(x["официант"], {})
            up = x.get("допродажи_доля_выручки_%")
            b = [x["официант"],
                 f"Выручка: {money(x.get('выручка_со_скидкой'), cur)}{change(x.get('выручка_со_скидкой'), p.get('выручка_со_скидкой'))}",
                 f"Чеков: {num(x.get('чеков'))}{change(x.get('чеков'), p.get('чеков'))}",
                 f"Средний чек: {money(x.get('средний_чек'), cur)}{change(x.get('средний_чек'), p.get('средний_чек'))}"]
            if x.get("смен"):
                b.append(f"Смен: {num(x['смен'])} · за смену {money(x.get('выручка_на_смену'), cur)}")
            if up is not None:
                b.append(f"Допродажи: {num(x.get('допродажи_шт'))} шт на {money(x.get('допродажи_выручка'), cur)} "
                         f"({pct(up)} выручки{change(up, p.get('допродажи_доля_выручки_%'), points=True)})")
            if x.get("доля_чеков_с_допродажами_%") is not None:
                b.append(f"Чеков с допродажами: {pct(x['доля_чеков_с_допродажами_%'])} · допов на чек {x.get('допродажи_шт_на_чек')}")
            if x.get("место"):
                b.append(f"Рейтинг: {x['место']} место, {plural(round(x.get('рейтинг_баллы') or 0), 'балл', 'балла', 'баллов')}")
            for key, title in (("сильные_стороны", "Сильнее команды"), ("слабые_стороны", "Слабее команды"),
                               ("лучше_других_продаёт", "Допы лучше других"), ("почти_не_продаёт", "Почти не продаёт")):
                if x.get(key):
                    b.append(f"{title}: {', '.join(x[key])}")
            top = sorted([w for w in dishes if w.get("waiter") == x["официант"]],
                         key=lambda w: -(w.get("выручка_со_скидкой") or 0))[:5]
            if top:
                b.append("Чаще продаёт: " + ", ".join(f"{w.get('dish')} ({num(w.get('блюд_шт'))} шт)" for w in top))
            blocks.append("\n".join(b))
            facts[x["официант"]] = {"выручка": x.get("выручка_со_скидкой"), "чеков": x.get("чеков"),
                                    "средний_чек": x.get("средний_чек"), "допродажи_%": up,
                                    "выручка_раньше": p.get("выручка_со_скидкой"), "средний_чек_раньше": p.get("средний_чек")}
        return head, "\n\n".join(blocks) + f"\n\nПрошлый период: {period_name(c1, c2, today)}", facts

    async def _template(self, ctx: ToolContext, r: Route, today: date):
        """Шаблон из конструктора по названию: сводная таблица текстом + Excel-файл."""
        from .reports import pivot_text, run_pivot
        from .services import build_xlsx
        t = self.book.find_template(r.item) if self.book is not None else None
        if t is None:
            names = self.template_names()
            return ("📋 Шаблон", f"Шаблона «{r.item}» нет." + (f" Есть: {', '.join(names)}." if names else "")
                    + "\nСвои шаблоны собираются в приложении: «Отчёты» → «Конструктор».", {})
        own = (t.get("filters") or {}).get("departments")
        res = await run_pivot(ctx, t, r.d1, r.d2, None if own else list(r.deps))
        res["result_id"] = ctx.store.add(dict(res))
        deps = res["подразделения"] if isinstance(res["подразделения"], list) else []
        head, _, body = pivot_text(res, self._cur(), self._scope(deps), today).partition("\n\n")
        title = f"{t['name']} {r.d1:%d.%m}–{r.d2:%d.%m.%Y}"
        try:
            data = build_xlsx(title, [(t["name"], res)], False)
            safe = "".join(ch if ch.isalnum() or ch in " -_." else "_" for ch in title).strip()
            ctx.attachments.append(Attachment("document", data, title, f"{safe}.xlsx"))
        except Exception as e:
            log.info("Excel по шаблону не собран: %s", e)
        return head, body, {}

    async def _why(self, ctx: ToolContext, r: Route, today: date):
        """Почему изменилась выручка — всё считает код: эффект чеков и среднего чека, кто дал изменение."""
        cur = self._cur()
        c1, c2 = self._cmp(r)
        now = (await call_tool(ctx, "sales_summary", self._args(r, compare_previous=False)))["итого"]
        was = (await call_tool(ctx, "sales_summary", self._args(r, c1, c2, compare_previous=False)))["итого"]
        r1, r0 = now.get("выручка_со_скидкой") or 0, was.get("выручка_со_скидкой") or 0
        n1, n0 = now.get("чеков") or 0, was.get("чеков") or 0
        a1, a0 = (r1 / n1 if n1 else 0), (r0 / n0 if n0 else 0)
        delta = r1 - r0
        eff_checks, eff_avg = (n1 - n0) * a0, n1 * (a1 - a0)   # в сумме = delta
        up = delta >= 0
        sign = lambda v: ("+" if v > 0 else "−" if v < 0 else "") + money(abs(v), cur)
        head = (f"{'📈' if up else '📉'} Почему {'выросла' if up else 'упала'} выручка · {self._scope(r.deps)}\n"
                f"{period_name(r.d1, r.d2, today)} против {period_name(c1, c2, today)}")
        lines = [f"Выручка: {money(r1, cur)} против {money(r0, cur)} — {sign(delta)}{change(r1, r0)}",
                 f"• из-за числа чеков: {sign(eff_checks)} ({num(n0)} → {num(n1)})",
                 f"• из-за среднего чека: {sign(eff_avg)} ({money(a0, cur)} → {money(a1, cur)})"]
        if now.get("гостей") is not None and was.get("гостей") is not None:
            lines.append(f"• гостей: {num(was.get('гостей'))} → {num(now.get('гостей'))}")
        if r.d2 >= today:
            lines.append("Сегодня — неполный день, часть разницы закроется к вечеру.")
        facts: dict[str, Any] = {"почему": True, "выручка": r1, "выручка_раньше": r0, "разница": round(delta, 2),
                                 "изменение_%": round(delta / r0 * 100, 1) if r0 else None,
                                 "эффект_чеков": round(eff_checks, 2), "эффект_среднего_чека": round(eff_avg, 2),
                                 "чеков": n1, "чеков_раньше": n0, "средний_чек": round(a1, 2), "средний_чек_раньше": round(a0, 2)}
        dims = [("dish_group", "Группы блюд"), ("waiter", "Официанты"), ("hour", "Часы"), ("dish", "Блюда")]
        if len(r.deps) > 1:
            dims.insert(0, ("department", "Рестораны"))
        for by, title in dims:
            try:
                cur_rows = {str(x.get(by)): x.get("выручка_со_скидкой") or 0 for x in await self._rows(ctx, r, by)}
                old_rows = {str(x.get(by)): x.get("выручка_со_скидкой") or 0 for x in await self._rows(ctx, r, by, c1, c2)}
            except Exception as e:
                log.info("разрез %s недоступен: %s", by, e)
                continue
            diffs = [(k, cur_rows.get(k, 0) - old_rows.get(k, 0)) for k in set(cur_rows) | set(old_rows)]
            diffs = [d for d in diffs if (d[1] > 0) == up and abs(d[1]) >= 1]
            diffs.sort(key=lambda d: -abs(d[1]))
            if not diffs:
                continue
            name = (lambda k: f"{int(float(k)):02d}:00") if by == "hour" else (lambda k: k)
            lines.append(f"\n{title} — больше всего {'прибавили' if up else 'потеряли'}:")
            lines += [f"• {name(k)}: {sign(v)} ({money(old_rows.get(k, 0), cur)} → {money(cur_rows.get(k, 0), cur)})"
                      for k, v in diffs[:3]]
            facts[title] = {name(k): {"изменение": round(v, 2), "было": round(old_rows.get(k, 0), 2),
                                      "стало": round(cur_rows.get(k, 0), 2)} for k, v in diffs[:3]}
        lines.append("\nВсе суммы посчитаны по данным iiko, причины — по тому, где изменилась выручка.")
        return head, "\n".join(lines), facts


if __name__ == "__main__":   # python -m iikobot.quick — показать, что видит маршрутизатор
    print(ROUTER_GUIDE)
