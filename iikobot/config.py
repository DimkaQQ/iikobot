"""Настройки: секреты из .env, структура организации из org.toml."""
from __future__ import annotations

import os
import time
import tomllib
from dataclasses import dataclass, field
from typing import Any
from pathlib import Path

from dotenv import load_dotenv


@dataclass
class OrgConfig:
    role: str = "Управляющий рестораном"
    restaurant: str = ""
    chain_name: str = ""
    chain_head: str = ""
    chain_departments: list[str] = field(default_factory=list)
    group_name: str = ""
    allowed_departments: list[str] = field(default_factory=list)
    upsell_groups: list[str] = field(default_factory=list)
    # справочник допродаж: кроме групп — отдельные блюда/модификаторы по названию
    upsell_dishes: list[str] = field(default_factory=list)
    # группы, позиции которых — сеты/комбо (считаются штуки «шапок» сета)
    set_groups: list[str] = field(default_factory=list)
    # другие названия ресторанов: «Центр» → «Ресторан на Абая 10»
    aliases: dict[str, str] = field(default_factory=dict)
    # планы выручки: {"2026-12": {"Ресторан": 60000000}}
    plans: dict[str, dict[str, float]] = field(default_factory=dict)
    # ABC: граница A и A+B накопительной доли, %
    abc_a: float = 80.0
    abc_b: float = 95.0
    # веса рейтинга официантов (для мотивации)
    waiter_weights: dict[str, float] = field(default_factory=dict)
    # по какому полю iiko делить на кухню и бар: DishCategory (Кухня/Бар) или CookingPlaceType
    kitchen_bar_field: str = "DishCategory"
    pulse: dict[str, Any] = field(default_factory=dict)     # автозаполнение Google-таблицы «Пульс»
    currency: str = "₸"
    # прямые запросы к любому методу API iiko (iiko_api_call): только при доступе ко всей сети —
    # у управляющего выключено, иначе через них можно увидеть чужой ресторан (зарплаты, смены и т.п.)
    raw_api: bool = True

    @classmethod
    def load(cls, path: str | Path) -> "OrgConfig":
        p = Path(path)
        if not p.exists():
            return cls()
        data = tomllib.loads(p.read_text(encoding="utf-8"))
        me, chain = data.get("me", {}), data.get("chain", {})
        return cls(
            role=me.get("role", cls.role),
            restaurant=me.get("restaurant", ""),
            chain_name=chain.get("name", ""),
            chain_head=chain.get("head", ""),
            chain_departments=list(chain.get("departments", [])),
            group_name=data.get("group", {}).get("name", ""),
            allowed_departments=list(data.get("access", {}).get("allowed_departments", [])),
            upsell_groups=list(data.get("analysis", {}).get("upsell_groups", [])),
            upsell_dishes=list(data.get("analysis", {}).get("upsell_dishes", [])),
            set_groups=list(data.get("analysis", {}).get("set_groups", [])),
            aliases={str(k): str(v) for k, v in (data.get("aliases") or {}).items()},
            plans={str(m): {str(d): float(v) for d, v in (deps or {}).items()}
                   for m, deps in (data.get("plans") or {}).items() if isinstance(deps, dict)},
            abc_a=float(data.get("analysis", {}).get("abc_a", 80)),
            abc_b=float(data.get("analysis", {}).get("abc_b", 95)),
            waiter_weights={str(k): float(v) for k, v in (data.get("waiter_weights") or {}).items()},
            kitchen_bar_field=str(data.get("analysis", {}).get("kitchen_bar_field", "DishCategory")),
            pulse=dict(data.get("pulse") or {}),
            # CURRENCY в .env важнее org.toml
            currency=os.getenv("CURRENCY", "").strip() or me.get("currency", "₸"),
        )

    def canonical(self, name: str) -> str:
        """Название ресторана как в iiko: по псевдониму (без учёта регистра) или как есть."""
        n = str(name or "").strip()
        low = {k.casefold(): v for k, v in self.aliases.items()}
        return low.get(n.casefold(), n)

    def plan_for(self, month: str, deps: list[str]) -> float | None:
        """План выручки на месяц «ГГГГ-ММ» по ресторанам; None — плана нет хотя бы для одного."""
        p = {self.canonical(k): v for k, v in (self.plans.get(month) or {}).items()}
        vals = [p.get(d) for d in deps]
        return sum(vals) if vals and all(v is not None for v in vals) else None

    def describe(self) -> str:
        lines = [f"Пользователь: {self.role}. Валюта: {self.currency}."]
        if self.restaurant:
            lines.append(f"Его ресторан (подразделение в iiko): «{self.restaurant}». По умолчанию отвечай по нему.")
        elif self.chain_departments or self.allowed_departments:
            lines.append("Ресторан в вопросе не назван — по умолчанию отвечай по всем доступным подразделениям вместе.")
        if self.chain_departments:
            lines.append(
                f"Ресторан входит в сеть «{self.chain_name}» из подразделений: "
                + ", ".join(f"«{d}»" for d in self.chain_departments)
                + f". Начальник пользователя — {self.chain_head or 'руководитель сети'}; отчёты для него — по этой сети."
            )
        if self.group_name:
            lines.append(
                f"Сеть входит в большую группу «{self.group_name}». Остальные рестораны группы — не наша сеть."
            )
        if self.allowed_departments:
            lines.append(
                "Доступ разрешён только к подразделениям: "
                + ", ".join(f"«{d}»" for d in self.allowed_departments)
                + ". Данные других подразделений не запрашивай."
            )
        if self.aliases:
            lines.append("Рестораны называют и так: " + "; ".join(f"«{a}» = «{d}»" for a, d in self.aliases.items()) + ".")
        if self.upsell_groups or self.upsell_dishes:
            lines.append(
                "Допродажи (справочник): группы " + (", ".join(f"«{g}»" for g in self.upsell_groups) or "—")
                + (("; позиции " + ", ".join(f"«{d}»" for d in self.upsell_dishes)) if self.upsell_dishes else "") + "."
            )
        if self.set_groups:
            lines.append("Сеты/комбо — позиции групп: " + ", ".join(f"«{g}»" for g in self.set_groups) + ".")
        return "\n".join(lines)


def _use_report_tz() -> None:
    """«Сейчас» и «сегодня» — по REPORT_TZ (Алматы), даже если контейнер запущен без TZ (иначе время в UTC)."""
    tz = os.getenv("REPORT_TZ")
    if tz and not os.getenv("TZ") and hasattr(time, "tzset"):
        os.environ["TZ"] = tz
        time.tzset()


@dataclass
class Settings:
    iiko_url: str
    iiko_login: str
    iiko_password: str
    iiko_verify_ssl: bool
    claude_model: str
    telegram_token: str
    telegram_allowed_users: set[int]
    org: OrgConfig
    demo: bool = False

    @classmethod
    def from_env(cls) -> "Settings":
        load_dotenv(os.getenv("ENV_FILE", Path.cwd() / ".env"))
        _use_report_tz()
        allowed = {
            int(x) for x in os.getenv("TELEGRAM_ALLOWED_USERS", "").replace(" ", "").split(",") if x
        }
        return cls(
            # касса Poster вместо iiko: POSTER_TOKEN (Доступ → Интеграции → Личная интеграция)
            iiko_url="poster://" if os.getenv("POSTER_TOKEN", "").strip() else os.environ.get("IIKO_URL", "").rstrip("/"),
            iiko_login="poster" if os.getenv("POSTER_TOKEN", "").strip() else os.environ.get("IIKO_LOGIN", ""),
            iiko_password=os.getenv("POSTER_TOKEN", "").strip() or os.environ.get("IIKO_PASSWORD", ""),
            iiko_verify_ssl=os.getenv("IIKO_VERIFY_SSL", "true").lower() not in ("0", "false", "no"),
            claude_model=os.getenv("CLAUDE_MODEL", "claude-opus-5-5"),
            telegram_token=os.getenv("TELEGRAM_BOT_TOKEN", ""),
            telegram_allowed_users=allowed,
            org=OrgConfig.load(os.getenv("ORG_CONFIG", "org.toml")),
            demo=os.getenv("IIKO_DEMO", "false").lower() in ("1", "true", "yes"),
        )


def make_iiko_client(s: Settings):
    """Клиент iiko. При IIKO_DEMO=true — тот же клиент, но адрес указывает на встроенный демо-сервер,
    который поднимается на 127.0.0.1 и отвечает по настоящему HTTP, как iiko."""
    from .iiko_client import IikoClient
    if s.demo:
        from .demo import DEMO_LOGIN, DEMO_PASSWORD, demo_server
        deps = s.org.chain_departments or ([s.org.restaurant] if s.org.restaurant else None)
        return IikoClient(demo_server(deps).url, DEMO_LOGIN, DEMO_PASSWORD)
    from .poster import is_poster, poster_client
    if is_poster(s.iiko_url):
        return poster_client(s.iiko_password)
    return IikoClient(s.iiko_url, s.iiko_login, s.iiko_password, s.iiko_verify_ssl)
