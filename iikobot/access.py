"""Роли: директор видит все рестораны и управляет доступом, управляющий — только свои рестораны.

Список людей хранится в data/access.json и правится директором в приложении («Ещё» → «Доступ»)
или приглашением: директор создаёт ссылку на бота, человек открывает её — и получает свою роль.
Кто перечислен в TELEGRAM_ALLOWED_USERS, но не добавлен в список, работает как раньше: видит всё,
а администратор (ADMIN_USERS) — директор. Так обновление ничего не ломает у тех, кто уже пользуется.
"""
from __future__ import annotations

import json
import secrets
import threading
import time
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from .config import OrgConfig

ROLES = {"director": "Директор", "manager": "Управляющий"}
INVITE_DAYS = 7

# организация того, кто сейчас спрашивает: веб-запрос и сообщение в Telegram выставляют её в начале
_ORG: ContextVar[OrgConfig | None] = ContextVar("iikobot_org", default=None)


def use_org(org: OrgConfig | None) -> None:
    _ORG.set(org)


def active_org(default: OrgConfig) -> OrgConfig:
    return _ORG.get() or default


def restricted_departments() -> set[str] | None:
    """Рестораны управляющего, который сейчас спрашивает; None — ограничений нет (директор)."""
    org = _ORG.get()
    if org is None or org.raw_api or not org.allowed_departments:
        return None
    return set(org.allowed_departments)


@dataclass
class Member:
    id: int
    name: str
    role: str = "manager"
    restaurants: list[str] = field(default_factory=list)

    def out(self) -> dict[str, Any]:
        return {"id": self.id, "name": self.name, "role": self.role, "role_title": ROLES.get(self.role, self.role),
                "restaurants": list(self.restaurants)}


NO_ACCESS = "(нет доступа)"


def org_for(base: OrgConfig, role: str, restaurants: list[str] | None = None) -> OrgConfig:
    """Организация глазами человека: директору — вся сеть, управляющему — только его рестораны."""
    if role == "director":
        return replace(base, role="Директор сети", restaurant="")
    if role == "manager":
        deps = list(restaurants or [])
        if not deps:        # управляющий без ресторанов не видит ничего (а не всю сеть)
            return replace(base, role="Управляющий рестораном", restaurant="", allowed_departments=[NO_ACCESS],
                           chain_departments=[], chain_name="", raw_api=False)
        many = len(deps) > 1
        return replace(base, role="Управляющий рестораном" if not many else "Управляющий ресторанами",
                       restaurant=deps[0], allowed_departments=deps,
                       chain_departments=deps if many else [],
                       chain_name=("Мои рестораны" if many else ""), raw_api=False)
    return base


class AccessBook:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._lock = threading.Lock()
        self.members: dict[int, Member] = {}
        self.invites: dict[str, dict[str, Any]] = {}
        # убранные директором: доступа нет, даже если id остался в TELEGRAM_ALLOWED_USERS / ADMIN_USERS
        self.blocked: set[int] = set()
        self.on_change: Any = None          # режим сервиса: обновить индекс «человек → компания»
        self._load()

    # ---------- хранение
    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        for m in data.get("members", []):
            try:
                self.members[int(m["id"])] = Member(int(m["id"]), str(m.get("name") or m["id"]),
                                                    m.get("role", "manager"), list(m.get("restaurants") or []))
            except (KeyError, ValueError, TypeError):
                continue
        self.invites = {k: v for k, v in (data.get("invites") or {}).items() if v.get("expires", 0) > time.time()}
        self.blocked = {int(x) for x in data.get("blocked") or [] if str(x).lstrip("-").isdigit()}

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"members": [m.__dict__ for m in self.members.values()],
                                   "invites": self.invites, "blocked": sorted(self.blocked)}, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(self.path)
        if self.on_change is not None:
            self.on_change()

    # ---------- люди
    def get(self, uid: int) -> Member | None:
        return self.members.get(int(uid))

    def list(self) -> list[Member]:
        return sorted(self.members.values(), key=lambda m: (m.role != "director", m.name.casefold()))

    def is_blocked(self, uid: int) -> bool:
        return int(uid) in self.blocked

    def directors(self) -> list[int]:
        return [m.id for m in self.members.values() if m.role == "director"]

    def save(self, uid: int, name: str, role: str, restaurants: list[str], known_deps: list[str]) -> Member:
        if role not in ROLES:
            raise ValueError("Роль: директор или управляющий")
        restaurants = [r for r in dict.fromkeys(restaurants) if r]
        if known_deps:
            bad = [r for r in restaurants if r not in known_deps]
            if bad:
                raise ValueError(f"Нет такого ресторана: {', '.join(bad)}")
        if role == "manager" and not restaurants:
            raise ValueError("Выберите хотя бы один ресторан для управляющего")
        with self._lock:
            old = self.members.get(int(uid))
            if old and old.role == "director" and role != "director" and self.directors() == [old.id]:
                raise ValueError("Это единственный директор — сначала назначьте другого")
            m = Member(int(uid), (name or (old.name if old else "") or str(uid)).strip()[:80], role,
                       restaurants if role == "manager" else [])
            self.members[m.id] = m
            self.blocked.discard(m.id)
            self._save()
        return m

    def remove(self, uid: int) -> None:
        with self._lock:
            m = self.members.get(int(uid))
            if m is not None and m.role == "director" and self.directors() == [m.id]:
                raise ValueError("Это единственный директор — его нельзя удалить")
            self.members.pop(int(uid), None)
            self.blocked.add(int(uid))
            self._save()

    # ---------- приглашения (ссылка на бота)
    def invite(self, role: str, restaurants: list[str], name: str, by: int, known_deps: list[str]) -> str:
        if role not in ROLES:
            raise ValueError("Роль: директор или управляющий")
        restaurants = [r for r in dict.fromkeys(restaurants) if r]
        if known_deps and any(r not in known_deps for r in restaurants):
            raise ValueError("Нет такого ресторана")
        if role == "manager" and not restaurants:
            raise ValueError("Выберите хотя бы один ресторан для управляющего")
        code = secrets.token_urlsafe(9)
        with self._lock:
            now = time.time()
            self.invites = {k: v for k, v in self.invites.items() if v["expires"] > now}
            self.invites[code] = {"role": role, "restaurants": restaurants if role == "manager" else [],
                                  "name": name.strip()[:80], "by": by, "expires": now + INVITE_DAYS * 86400}
            self._save()
        return code

    def accept(self, code: str, uid: int, name: str) -> Member | None:
        with self._lock:
            inv = self.invites.pop(code, None)
            if inv is None or inv["expires"] < time.time():
                self._save()
                return None
            old = self.members.get(int(uid))
            if old and old.role == "director" and inv["role"] != "director":
                self._save()
                return old                      # директора приглашением не понизить
            m = Member(int(uid), inv.get("name") or name or str(uid), inv["role"], inv["restaurants"])
            self.members[m.id] = m
            self.blocked.discard(m.id)              # новое приглашение возвращает доступ
            self._save()
        return m

    def pending_invites(self) -> list[dict[str, Any]]:
        now = time.time()
        return [{"code": k, **{x: v[x] for x in ("role", "restaurants", "name", "expires")},
                 "role_title": ROLES.get(v["role"], v["role"])}
                for k, v in self.invites.items() if v["expires"] > now]

    def cancel_invite(self, code: str) -> None:
        with self._lock:
            if self.invites.pop(code, None) is not None:
                self._save()
