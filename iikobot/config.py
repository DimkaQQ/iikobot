"""Настройки: секреты из .env, структура организации из org.toml."""
from __future__ import annotations

import os
import time
import tomllib
from dataclasses import dataclass, field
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
            # CURRENCY в .env важнее org.toml
            currency=os.getenv("CURRENCY", "").strip() or me.get("currency", "₸"),
        )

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
        if self.upsell_groups:
            lines.append(
                "Группы блюд, которые считаются допродажами: "
                + ", ".join(f"«{g}»" for g in self.upsell_groups) + "."
            )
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
            iiko_url=os.environ.get("IIKO_URL", "").rstrip("/"),
            iiko_login=os.environ.get("IIKO_LOGIN", ""),
            iiko_password=os.environ.get("IIKO_PASSWORD", ""),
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
    return IikoClient(s.iiko_url, s.iiko_login, s.iiko_password, s.iiko_verify_ssl)
