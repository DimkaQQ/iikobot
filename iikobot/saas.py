"""Режим сервиса (SaaS): рестораны сами регистрируются, подключают свой iiko и работают каждый в своём
пространстве. Включается SAAS_MODE=true.

Как устроено:
- Tenant — компания (ресторан или сеть): свой iiko (пароль хранится зашифрованным), свои рестораны, настройки,
  люди и роли, шаблоны и рассылки, база истории, журнал расходов — в своей папке data/tenants/<id>/.
- Hub держит по одному Services на компанию. Каждый запрос (веб) и сообщение (бот) сначала выбирает компанию
  человека, дальше всё работает как в обычном режиме, но только с её данными.
- Подписка: пробный период, затем «оплачено до». Оплаты пока нет — владелец сервиса продлевает вручную
  в панели «Владелец сервиса» (SAAS_ADMINS). Истёк срок — данные не показываются, рассылки не уходят.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import ipaddress
import json
import logging
import os
import secrets
import socket
import threading
import time
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field, replace
from datetime import date, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .config import OrgConfig, Settings

log = logging.getLogger("iikobot.saas")


def saas_enabled() -> bool:
    return os.getenv("SAAS_MODE", "false").lower() in ("1", "true", "yes")


# ---------------------------------------------------------------- тарифы
DEFAULT_PLANS: dict[str, dict[str, Any]] = {
    "trial": {"title": "Пробный период", "price": 0, "ai_per_day": 15, "assistant": True, "max_restaurants": 5,
              "public": False},
    "reports": {"title": "Отчёты", "price": 30000, "ai_per_day": 0, "assistant": False, "max_restaurants": 50,
                "features": ["Сводка, продажи, меню, официанты, касса, склад", "Ежедневный отчёт и прогноз месяца",
                             "Отчёты в Excel и Google Таблицы", "Рассылки в Telegram", "Роли: директор и управляющие"]},
    "ai": {"title": "Отчёты + ИИ", "price": 50000, "ai_per_day": 30, "assistant": True, "max_restaurants": 50,
           "features": ["Всё из тарифа «Отчёты»", "ИИ-ассистент: вопросы текстом и голосом",
                        "Текст для руководителя по отчёту", "До 30 сложных вопросов в день на человека"]},
}
TRIAL_DAYS = 14


def plans() -> dict[str, dict[str, Any]]:
    """Тарифы: по умолчанию — выше; свои — JSON в SAAS_PLANS_FILE (те же поля, цена — за ресторан в месяц)."""
    path = os.getenv("SAAS_PLANS_FILE", "")
    if path:
        try:
            custom = json.loads(Path(path).read_text(encoding="utf-8"))
            if isinstance(custom, dict) and custom:
                return {**{"trial": DEFAULT_PLANS["trial"]}, **custom}
        except (OSError, ValueError) as e:
            log.warning("тарифы из %s не прочитаны: %s", path, e)
    return DEFAULT_PLANS


def trial_days() -> int:
    try:
        return max(1, int(os.getenv("SAAS_TRIAL_DAYS", str(TRIAL_DAYS))))
    except ValueError:
        return TRIAL_DAYS


# ---------------------------------------------------------------- шифрование паролей iiko
class Vault:
    """Пароли iiko в реестре — только в зашифрованном виде (Fernet). Ключ — SAAS_SECRET_KEY или файл
    data/saas/secret.key (создаётся при первом запуске, права 600). Потеря ключа = пароли iiko придётся ввести заново."""

    def __init__(self, key_file: Path):
        from cryptography.fernet import Fernet
        seed = os.getenv("SAAS_SECRET_KEY", "").strip()
        if seed:
            key = base64.urlsafe_b64encode(hashlib.sha256(("iikobot-saas|" + seed).encode()).digest())
        else:
            key_file.parent.mkdir(parents=True, exist_ok=True)
            if not key_file.exists():
                key_file.write_bytes(Fernet.generate_key())
                try:
                    os.chmod(key_file, 0o600)
                except OSError:
                    pass
            key = key_file.read_bytes().strip()
        self._f = Fernet(key)

    def encrypt(self, text: str) -> str:
        return self._f.encrypt(text.encode()).decode()

    def decrypt(self, token: str) -> str:
        from cryptography.fernet import InvalidToken
        try:
            return self._f.decrypt(token.encode()).decode()
        except (InvalidToken, ValueError):
            raise ValueError("Пароль iiko не расшифровать (сменился ключ шифрования) — введите его заново в настройках")


# ---------------------------------------------------------------- адрес iiko: защита от запросов во внутреннюю сеть
def check_iiko_url(url: str) -> str:
    """Адрес сервера iiko клиента. Сервер будет ходить по нему сам — поэтому только http(s) и только
    публичные адреса: не localhost, не 10.x/192.168.x, не адреса облачных метаданных (SSRF)."""
    url = str(url or "").strip().rstrip("/")
    if url and "://" not in url:
        url = "https://" + url
    for tail in ("/resto/api", "/resto"):
        if url.endswith(tail):
            url = url[: -len(tail)]
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("Адрес iiko — вида https://ваш-ресторан.iiko.it")
    if parts.username or parts.password or parts.query or parts.fragment:
        raise ValueError("Адрес iiko — без логина, пароля и параметров: https://ваш-ресторан.iiko.it")
    if parts.port is not None and not 1 <= parts.port <= 65535:
        raise ValueError("Неверный порт в адресе iiko")
    if os.getenv("SAAS_ALLOW_PRIVATE_IIKO", "").lower() in ("1", "true", "yes"):
        return url
    host = parts.hostname
    try:
        infos = socket.getaddrinfo(host, parts.port or (443 if parts.scheme == "https" else 80), proto=socket.IPPROTO_TCP)
    except socket.gaierror:
        raise ValueError(f"Сервер «{host}» не найден — проверьте адрес iiko")
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if not ip.is_global or ip.is_multicast:
            raise ValueError("Этот адрес iiko недоступен из интернета — нужен внешний адрес сервера iiko")
    return url


async def probe_iiko(url: str, login: str, password: str, verify_ssl: bool = True) -> dict[str, Any]:
    """Пробное подключение: вход и список ресторанов (подразделений). Лицензию iiko сразу освобождаем."""
    from .iiko_client import IikoClient, IikoError
    client = IikoClient(url, login, password, verify_ssl)
    try:
        deps = await asyncio.wait_for(client.departments(), timeout=40)
    except asyncio.TimeoutError:
        raise ValueError("iiko не ответил за 40 секунд — проверьте адрес и что сервер доступен из интернета")
    except IikoError as e:
        text = str(e)
        if "Авторизация" in text or "401" in text or "403" in text:
            raise ValueError("iiko не принял логин или пароль. Проверьте их в iikoOffice (пользователь с правом "
                             "входа в iikoOffice и просмотра отчётов)")
        raise ValueError(f"iiko ответил ошибкой: {text[:200]}")
    except Exception as e:  # noqa: BLE001 — сеть, TLS, неверный ответ
        raise ValueError(f"Не удалось подключиться к iiko: {type(e).__name__}. Проверьте адрес "
                         "(например, https://ваш-ресторан.iiko.it)")
    finally:
        try:
            await client.close()
        except Exception:  # noqa: BLE001
            pass
    names = sorted({str(d.get("name")) for d in deps if d.get("type") == "DEPARTMENT" and d.get("name")},
                   key=str.casefold)
    if not names:
        raise ValueError("Подключились, но в iiko не нашлось ни одного ресторана (подразделения)")
    return {"departments": names}


# ---------------------------------------------------------------- компании
STATUSES = {"trial": "Пробный период", "active": "Оплачено", "suspended": "Приостановлено", "deleted": "Удалено"}


@dataclass
class Tenant:
    id: str
    name: str
    owner: int
    created: float = field(default_factory=time.time)
    iiko_url: str = ""
    iiko_login: str = ""
    iiko_password: str = ""             # зашифровано (Vault)
    verify_ssl: bool = True
    demo: bool = False
    departments: list[str] = field(default_factory=list)
    plan: str = "trial"
    status: str = "trial"
    paid_until: str = ""                # ГГГГ-ММ-ДД включительно (для trial — конец пробного периода)
    contact: str = ""                   # телефон / e-mail для связи (вводит клиент при регистрации)
    note: str = ""                      # заметка владельца сервиса
    data_dir: str = ""
    org: dict[str, Any] = field(default_factory=dict)   # настройки как в org.toml (см. org_from_tenant)

    def until(self) -> date | None:
        try:
            return date.fromisoformat(self.paid_until) if self.paid_until else None
        except ValueError:
            return None

    def active(self, today: date | None = None) -> bool:
        today = today or date.today()
        if self.status not in ("trial", "active"):
            return False
        u = self.until()
        return u is None or u >= today

    def days_left(self, today: date | None = None) -> int | None:
        u = self.until()
        return None if u is None else (u - (today or date.today())).days + 1

    def public(self, today: date | None = None) -> dict[str, Any]:
        """Что видит клиент о своей подписке (без пароля и служебного)."""
        p = plans().get(self.plan, {})
        left = self.days_left(today)
        return {"id": self.id, "name": self.name, "plan": self.plan, "plan_title": p.get("title", self.plan),
                "status": self.status, "status_title": STATUSES.get(self.status, self.status),
                "paid_until": self.paid_until, "days_left": left, "active": self.active(today),
                "demo": self.demo, "departments": list(self.departments),
                "iiko_url": self.iiko_url, "iiko_login": self.iiko_login, "contact": self.contact}


def org_from_tenant(t: Tenant) -> OrgConfig:
    """Настройки компании → OrgConfig (то же, что org.toml в обычном режиме)."""
    o = t.org or {}
    deps = list(t.departments)
    many = len(deps) > 1
    return OrgConfig(
        role="Директор сети" if many else "Директор ресторана",
        restaurant="" if many else (deps[0] if deps else ""),
        chain_name=t.name if many else "", chain_head="Руководитель",
        chain_departments=deps if many else [],
        allowed_departments=deps,
        upsell_groups=[str(x) for x in o.get("upsell_groups") or []],
        upsell_dishes=[str(x) for x in o.get("upsell_dishes") or []],
        set_groups=[str(x) for x in o.get("set_groups") or []],
        aliases={str(k): str(v) for k, v in (o.get("aliases") or {}).items()},
        plans={str(m): {str(d): float(v) for d, v in (x or {}).items()} for m, x in (o.get("plans") or {}).items()},
        abc_a=float(o.get("abc_a") or 80), abc_b=float(o.get("abc_b") or 95),
        waiter_weights={str(k): float(v) for k, v in (o.get("waiter_weights") or {}).items()},
        kitchen_bar_field=str(o.get("kitchen_bar_field") or "DishCategory"),
        currency=str(o.get("currency") or "₸")[:5],
    )


class TenantRegistry:
    """Список компаний: data/saas/tenants.json (пароли iiko — зашифрованы)."""

    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.Lock()
        self.tenants: dict[str, Tenant] = {}
        if path.exists():
            try:
                for d in json.loads(path.read_text(encoding="utf-8")).get("tenants", []):
                    known = {k: v for k, v in d.items() if k in Tenant.__dataclass_fields__}
                    t = Tenant(**known)
                    self.tenants[t.id] = t
            except (OSError, ValueError, TypeError) as e:
                raise RuntimeError(f"Реестр компаний {path} не прочитан: {e}")

    def save(self) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"tenants": [asdict(t) for t in self.tenants.values()]}, ensure_ascii=False,
                                      indent=1), encoding="utf-8")
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            tmp.replace(self.path)

    def get(self, tid: str) -> Tenant | None:
        t = self.tenants.get(tid)
        return None if t is None or t.status == "deleted" else t

    def all(self, with_deleted: bool = False) -> list[Tenant]:
        return [t for t in self.tenants.values() if with_deleted or t.status != "deleted"]

    @staticmethod
    def new_id() -> str:
        return secrets.token_hex(5)


# ---------------------------------------------------------------- текущая компания запроса
_TENANT: ContextVar[str | None] = ContextVar("iikobot_tenant", default=None)


class NoTenant(LookupError):
    """У человека ещё нет компании — нужна регистрация."""


class Hub:
    """Все компании сервиса: по Services на каждую, выбор компании на запрос, фоновые задачи."""

    def __init__(self, base: Settings, root: Path | None = None):
        self.base = base
        self.root = Path(root or os.getenv("SAAS_DATA", "data"))
        self.registry = TenantRegistry(self.root / "saas" / "tenants.json")
        self.vault = Vault(self.root / "saas" / "secret.key")
        self.prefs_path = self.root / "saas" / "prefs.json"
        try:
            self.prefs: dict[str, str] = json.loads(self.prefs_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.prefs = {}
        self._svc: dict[str, Any] = {}
        self._index: dict[int, set[str]] = {}            # человек → его компании
        self._sender = None
        self._started = False
        self._supervisor: asyncio.Task | None = None
        self.admins = {int(x) for x in os.getenv("SAAS_ADMINS", "").replace(" ", "").split(",") if x.strip()}
        self.proxy = ServicesProxy(self)
        from .speech import Transcriber
        self.stt = Transcriber()                     # модель распознавания речи — одна на всех
        for t in self.registry.all():
            self._open(t)

    # ---------- компании
    def settings_for(self, t: Tenant) -> Settings:
        password = self.vault.decrypt(t.iiko_password) if t.iiko_password else ""
        return replace(self.base, iiko_url=t.iiko_url, iiko_login=t.iiko_login, iiko_password=password,
                       iiko_verify_ssl=t.verify_ssl, telegram_allowed_users=set(), org=org_from_tenant(t),
                       demo=t.demo)

    def _open(self, t: Tenant):
        from .services import Services
        try:
            s = self.settings_for(t)
        except ValueError as e:
            log.warning("компания %s: %s", t.id, e)
            s = replace(self.base, iiko_url=t.iiko_url or "https://invalid.invalid", iiko_login=t.iiko_login,
                        iiko_password="", telegram_allowed_users=set(), org=org_from_tenant(t), demo=t.demo)
        svc = Services(s, data_dir=Path(t.data_dir or self.root / "tenants" / t.id), tenant=t, hub=self)
        svc.sender = self._sender
        svc.access.on_change = lambda tid=t.id: self._reindex(tid)
        self._svc[t.id] = svc
        self._reindex(t.id)
        return svc

    def _reindex(self, tid: str) -> None:
        for s in self._index.values():
            s.discard(tid)
        svc = self._svc.get(tid)
        if svc is None:
            return
        for m in svc.access.list():
            self._index.setdefault(m.id, set()).add(tid)

    def services(self, tid: str):
        if tid not in self._svc:
            t = self.registry.get(tid)
            if t is None:
                raise NoTenant(tid)
            self._open(t)
        return self._svc[tid]

    def tenant(self, tid: str | None) -> Tenant | None:
        return self.registry.get(tid) if tid else None

    def tenants_of(self, uid: int) -> list[Tenant]:
        out = [self.registry.get(t) for t in sorted(self._index.get(int(uid), set()))]
        return [t for t in out if t is not None]

    def choose(self, uid: int) -> Tenant | None:
        """Компания человека: выбранная им (если их несколько) или первая."""
        mine = self.tenants_of(uid)
        if not mine:
            return None
        want = self.prefs.get(str(uid))
        return next((t for t in mine if t.id == want), mine[0])

    def switch(self, uid: int, tid: str) -> Tenant:
        t = next((x for x in self.tenants_of(uid) if x.id == tid), None)
        if t is None:
            raise PermissionError("Нет доступа к этой компании")
        self.prefs[str(uid)] = tid
        self.prefs_path.parent.mkdir(parents=True, exist_ok=True)
        self.prefs_path.write_text(json.dumps(self.prefs), encoding="utf-8")
        return t

    def enter(self, uid: int | None) -> Tenant | None:
        """Начало запроса/сообщения: выбрать компанию человека. Нет компании — None."""
        t = self.choose(uid) if uid is not None else None
        _TENANT.set(t.id if t else None)
        return t

    def use(self, tid: str | None) -> None:
        _TENANT.set(tid)

    def current_id(self) -> str | None:
        return _TENANT.get()

    def current(self):
        tid = _TENANT.get()
        if not tid:
            raise NoTenant("компания не выбрана")
        return self.services(tid)

    def create(self, owner: int, owner_name: str, name: str, *, iiko_url: str = "", iiko_login: str = "",
               iiko_password: str = "", departments: list[str] | None = None, demo: bool = False,
               contact: str = "", org: dict[str, Any] | None = None, verify_ssl: bool = True) -> Tenant:
        name = " ".join(str(name or "").split())[:80]
        if not name:
            raise ValueError("Название компании — обязательно")
        limit = int(os.getenv("SAAS_MAX_TENANTS_PER_USER", "3") or 3)
        owned = [t for t in self.registry.all() if t.owner == owner]
        if owner not in self.admins and len(owned) >= limit:
            raise ValueError(f"Можно создать не больше {limit} компаний. Напишите нам, если нужно больше")
        deps = [str(d) for d in dict.fromkeys(departments or []) if str(d).strip()]
        if not deps:
            raise ValueError("Выберите хотя бы один ресторан")
        tid = self.registry.new_id()
        while tid in self.registry.tenants:
            tid = self.registry.new_id()
        t = Tenant(id=tid, name=name, owner=int(owner), iiko_url=iiko_url, iiko_login=iiko_login,
                   iiko_password=self.vault.encrypt(iiko_password) if iiko_password else "", demo=demo,
                   departments=deps, plan="trial", status="trial", verify_ssl=verify_ssl,
                   paid_until=(date.today() + timedelta(days=trial_days() - 1)).isoformat(),
                   contact=str(contact or "")[:120], data_dir=str(self.root / "tenants" / tid),
                   org={"currency": "₸", **(org or {})})
        self.registry.tenants[tid] = t
        self.registry.save()
        svc = self._open(t)
        svc.access.save(int(owner), owner_name or str(owner), "director", [], deps)
        self.prefs[str(owner)] = tid
        self.prefs_path.parent.mkdir(parents=True, exist_ok=True)
        self.prefs_path.write_text(json.dumps(self.prefs), encoding="utf-8")
        if self._started and t.active():
            svc.start_background()
        log.info("новая компания %s «%s», владелец %s%s", tid, name, owner, " (демо)" if demo else "")
        return t

    def update(self, tid: str, **fields: Any) -> Tenant:
        """Изменить компанию. Новые iiko/рестораны/настройки — Services пересоздаётся (данные в папке остаются)."""
        t = self.registry.tenants.get(tid)
        if t is None:
            raise NoTenant(tid)
        if "iiko_password" in fields and fields["iiko_password"]:
            fields["iiko_password"] = self.vault.encrypt(fields["iiko_password"])
        elif "iiko_password" in fields:
            fields.pop("iiko_password")
        for k, v in fields.items():
            if k in Tenant.__dataclass_fields__ and k not in ("id", "created", "data_dir"):
                setattr(t, k, v)
        self.registry.save()
        old = self._svc.pop(tid, None)
        if old is not None:
            old.stop_background()
            self._close_later(old)
        if t.status != "deleted":
            svc = self._open(t)
            if self._started and t.active():
                svc.start_background()
        else:
            self._reindex(tid)
        return t

    @staticmethod
    def _close_later(svc: Any) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        loop.create_task(svc.close())

    def import_legacy(self, admins: set[int]) -> Tenant | None:
        """Переход с обычного режима: настроенный в .env/org.toml iiko становится первой компанией
        (данные остаются в data/, люди и роли — из data/access.json, директора — ADMIN_USERS)."""
        if self.registry.all(with_deleted=True) or not (self.base.iiko_url or self.base.demo):
            return None
        org = self.base.org
        deps = list(org.allowed_departments or org.chain_departments or ([org.restaurant] if org.restaurant else []))
        if not deps:
            log.warning("переход в SaaS: в org.toml не заданы рестораны — первая компания не создана")
            return None
        owner = min(admins) if admins else 0
        tid = self.registry.new_id()
        t = Tenant(id=tid, name=org.chain_name or org.restaurant or "Моя компания", owner=owner,
                   iiko_url=self.base.iiko_url, iiko_login=self.base.iiko_login,
                   iiko_password=self.vault.encrypt(self.base.iiko_password) if self.base.iiko_password else "",
                   verify_ssl=self.base.iiko_verify_ssl, demo=self.base.demo, departments=deps,
                   plan="ai", status="active", paid_until="", data_dir=str(self.root),
                   org={"currency": org.currency, "upsell_groups": org.upsell_groups,
                        "upsell_dishes": org.upsell_dishes, "set_groups": org.set_groups, "aliases": org.aliases,
                        "plans": org.plans, "abc_a": org.abc_a, "abc_b": org.abc_b,
                        "waiter_weights": org.waiter_weights, "kitchen_bar_field": org.kitchen_bar_field})
        self.registry.tenants[tid] = t
        self.registry.save()
        svc = self._open(t)
        for uid in sorted(admins | set(self.base.telegram_allowed_users)):
            if svc.access.get(uid) is None and not svc.access.is_blocked(uid):
                svc.access.save(uid, str(uid), "director" if uid in admins else "manager",
                                [] if uid in admins else deps[:1], deps)
        log.info("обычный режим перенесён в компанию %s «%s»", tid, t.name)
        return t

    def accept_invite(self, code: str, uid: int, name: str) -> tuple[Tenant | None, Any]:
        """Приглашение по ссылке: ищем компанию, чей директор его создал. Человек переходит в неё."""
        for tid, svc in list(self._svc.items()):
            t = self.registry.get(tid)
            if t is None or code not in svc.access.invites:
                continue
            mem = svc.access.accept(code, uid, name)
            if mem is not None:
                self.prefs[str(uid)] = tid
                self.prefs_path.parent.mkdir(parents=True, exist_ok=True)
                self.prefs_path.write_text(json.dumps(self.prefs), encoding="utf-8")
            return t, mem
        return None, None

    def all_directors(self) -> set[int]:
        out = set(self.admins)
        for tid, svc in self._svc.items():
            if self.registry.get(tid) is not None:
                out |= set(svc.access.directors())
        return out

    # ---------- рассылки и фоновые задачи
    @property
    def sender(self):
        return self._sender

    @sender.setter
    def sender(self, fn) -> None:
        self._sender = fn
        for svc in self._svc.values():
            svc.sender = fn

    def start_background(self) -> None:
        if self._started:
            return
        self._started = True
        self._supervisor = asyncio.create_task(self._supervise())

    async def _supervise(self) -> None:
        """Раз в 10 минут: у активных компаний фоновые задачи (история, рассылки) работают, у истёкших — нет."""
        while True:
            for t in self.registry.all():
                svc = self._svc.get(t.id)
                if svc is None:
                    continue
                if t.active() and not svc.background_running():
                    svc.start_background()
                elif not t.active() and svc.background_running():
                    svc.stop_background()
            await asyncio.sleep(600)

    async def close(self) -> None:
        if self._supervisor:
            self._supervisor.cancel()
        for svc in list(self._svc.values()):
            try:
                await svc.close()
            except Exception:  # noqa: BLE001
                log.exception("закрытие компании")

    # ---------- статистика для владельца сервиса
    def stats(self, t: Tenant) -> dict[str, Any]:
        svc = self._svc.get(t.id)
        members = len(svc.access.list()) if svc else 0
        spent, last = 0.0, 0
        if svc is not None:
            month_ago = time.time() - 30 * 86400
            try:
                for line in svc.usage.path.read_text(encoding="utf-8").splitlines()[-50000:]:
                    r = json.loads(line)
                    last = max(last, int(r.get("ts", 0)))
                    if r.get("ts", 0) >= month_ago:
                        spent += float(r.get("cost") or 0)
            except (OSError, ValueError):
                pass
        p = plans().get(t.plan, {})
        return {**t.public(), "owner": t.owner, "created": int(t.created), "note": t.note, "members": members,
                "restaurants": len(t.departments), "ai_usd_30d": round(spent, 2), "last_activity": last,
                "price_month": int(p.get("price", 0)) * max(1, len(t.departments)) if t.plan != "trial" else 0}


class ServicesProxy:
    """Для бота и веба — как один Services, но каждый вызов идёт в Services компании текущего запроса."""

    def __init__(self, hub: Hub):
        object.__setattr__(self, "_hub", hub)

    def __getattr__(self, name: str):
        hub = object.__getattribute__(self, "_hub")
        if name == "hub":
            return hub
        return getattr(hub.current(), name)

    def __setattr__(self, name: str, value: Any) -> None:
        hub = object.__getattribute__(self, "_hub")
        if name == "sender":
            hub.sender = value
        else:
            setattr(hub.current(), name, value)
