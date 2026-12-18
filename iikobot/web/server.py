"""Веб-приложение (PWA и Telegram Mini App) поверх тех же инструментов, что и бот.

Все цифры считает тот же код (tools.call_tool), что отвечает в Telegram, по тем же правилам доступа
к подразделениям. Вход:
  • внутри Telegram — по подписанным данным Mini App (initData, проверка HMAC токеном бота);
  • в браузере/PWA — кнопкой «Войти через Telegram»: бот подтверждает вход по одноразовой ссылке;
  • в демо-режиме на этом же компьютере — кнопкой «Демо-вход».
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import re
import secrets
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl

from aiohttp import web

from ..config import Settings
from ..iiko_client import IikoError
from ..outputs import SheetsNotConfigured
from ..access import ROLES, org_for, use_org
from ..limits import RateLimit
from ..services import Services, build_xlsx, friendly_error, sheets_blocks
from ..speech import SpeechError
from ..reports import (DIMENSIONS, FILTERS, METRICS, PARTS, PERIODS, WHEN, describe_schedule, describe_spec, next_run,
                       period_dates, when_text)
from ..tools import READ_TOOLS_FOR_WEB, ResultStore, ToolContext, ToolInputError, call_tool

log = logging.getLogger("iikobot.web")
STATIC = Path(__file__).parent / "static"
SESSION_DAYS = 30
MAX_AUDIO = 15 * 1024 * 1024


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def check_init_data(init_data: str, bot_token: str, max_age: int = 6 * 3600) -> dict[str, Any]:
    """Проверка подписи Telegram Mini App (core.telegram.org/bots/webapps#validating-data-received-via-the-mini-app)."""
    pairs = dict(parse_qsl(init_data, keep_blank_values=True))
    got = pairs.pop("hash", "")
    check = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    want = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    if not got or not hmac.compare_digest(want, got):
        raise PermissionError("Подпись Telegram не сходится")
    if time.time() - int(pairs.get("auth_date", "0")) > max_age:
        raise PermissionError("Данные входа устарели — откройте приложение заново")
    return json.loads(pairs.get("user", "{}"))


# дорогие запросы (ИИ, распознавание речи) и вход — строже, остальное — мягче
EXPENSIVE = ("/api/chat", "/api/report/text", "/api/voice")
LOGIN = ("/api/auth/", "/api/signup")
# режим сервиса: без компании можно только это; с истёкшей подпиской — ещё настройки и доступ
NO_TENANT_OK = ("/api/me", "/api/signup", "/api/admin/", "/api/auth/", "/api/tenants/")
INACTIVE_OK = NO_TENANT_OK + ("/api/tenant", "/api/access")
MAX_JSON = 512 * 1024
MAX_QUESTION = 2000


def _device(ua: str) -> str:
    """Коротко, что за устройство и браузер (из User-Agent)."""
    os_ = next((n for k, n in (("iPhone", "iPhone"), ("iPad", "iPad"), ("Android", "Android"), ("Windows", "Windows"),
                               ("Mac OS", "Mac"), ("Linux", "Linux")) if k in ua), "неизвестное устройство")
    br = next((n for k, n in (("Edg/", "Edge"), ("YaBrowser", "Яндекс Браузер"), ("OPR/", "Opera"), ("Firefox", "Firefox"),
                              ("Chrome", "Chrome"), ("Safari", "Safari")) if k in ua), "браузер")
    return f"{os_}, {br}"


@dataclass
class User:
    id: int
    name: str
    demo_login: bool = False
    sid: str = ""           # у демо-входа общий id 0 — переписки разных посетителей разводим по сессии
    jti: str = ""
    exp: int = 0
    tenant: str = ""        # режим сервиса: компания, в которой человек сейчас работает


@dataclass
class UserState:
    store: ResultStore = field(default_factory=ResultStore)

    def __post_init__(self) -> None:
        self.store.MAX = 300


class WebApp:
    def __init__(self, s: Settings, svc: Services, bot: Any = None, hub: Any = None):
        self.s, self.svc, self.bot = s, svc, bot
        self.hub = hub                      # режим сервиса (SaaS): svc — прокси на компанию запроса
        self.port = int(os.getenv("WEB_PORT", "8080"))
        self.host = os.getenv("WEB_HOST", "127.0.0.1")
        seed = os.getenv("WEB_SECRET") or (s.telegram_token and hashlib.sha256(
            ("iikobot-web|" + s.telegram_token).encode()).hexdigest()) or secrets.token_hex(32)
        self.secret = seed.encode()
        self.logins: dict[str, dict[str, Any]] = {}
        self.users: dict[int | str, UserState] = {}
        self.files: dict[str, tuple[float, bytes, str, str]] = {}
        self.cache: dict[str, tuple[float, dict]] = {}
        self.sessions_path = Path(os.getenv("DB_PATH", "data/iikobot.db")).parent / "revoked_sessions.json"
        self.revoked: dict[str, int] = self._load_revoked()
        self.limits = {"expensive": RateLimit(int(os.getenv("WEB_AI_PER_MIN", "8"))), "ip": RateLimit(900),
                       "login": RateLimit(20), "api": RateLimit(int(os.getenv("WEB_API_PER_MIN", "240")))}
        self.version = self._version()
        self.csp = self._csp()
        self.app = self._build()

    def _security(self, event: str) -> None:
        """Журнал безопасности — общий (logs/security.log), даже когда компания ещё не выбрана."""
        Services.security((f"[{self.hub.current_id() or '-'}] " if self.hub is not None else "") + event)

    # ------------------------------------------------------------ сессии
    def issue(self, u: User) -> str:
        # «m» — режим сервера (демо/настоящий iiko): сессия из демо не открывает настоящие данные
        payload = _b64(json.dumps({"u": u.id, "n": u.name[:80], "d": u.demo_login, "m": self._mode(),
                                   "j": secrets.token_hex(8),         # id сессии — чтобы «Выйти» отзывал её
                                   "s": u.sid or (secrets.token_hex(8) if u.demo_login else ""),
                                   "e": int(time.time()) + (1 if u.demo_login else SESSION_DAYS) * 86400}).encode())
        sig = _b64(hmac.new(self.secret, payload.encode(), hashlib.sha256).digest())
        return f"{payload}.{sig}"

    def verify(self, token: str) -> User:
        try:
            payload, sig = token.split(".", 1)
        except ValueError:
            raise web.HTTPUnauthorized(text="Нужен вход")
        want = _b64(hmac.new(self.secret, payload.encode(), hashlib.sha256).digest())
        if not hmac.compare_digest(want, sig):
            raise web.HTTPUnauthorized(text="Сессия недействительна")
        d = json.loads(_unb64(payload))
        if d["e"] < time.time():
            raise web.HTTPUnauthorized(text="Сессия истекла — войдите заново")
        if d.get("j") in self.revoked:
            raise web.HTTPUnauthorized(text="Вы вышли из приложения — войдите заново")
        if d.get("m") != self._mode():
            raise web.HTTPUnauthorized(text="Сервер переключён на другие данные — войдите заново")
        u = User(int(d["u"]), d.get("n", ""), bool(d.get("d")), str(d.get("s", "")))
        if u.demo_login and (not self.s.demo or self.hub is not None):
            raise web.HTTPUnauthorized(text="Демо-вход закрыт — войдите через Telegram")
        u.jti, u.exp = str(d.get("j", "")), int(d["e"])
        if self.hub is not None:
            # сервис: войти может любой; компания — та, где человек в списке доступа (или ещё никакой)
            t = self.hub.enter(u.id)
            u.tenant = t.id if t else ""
            use_org(None)
            if t is not None:
                self.svc.act_as(u.id)
            return u
        if not u.demo_login and not self.svc.allowed(u.id):
            self._security(f"отказ: сессия пользователя {u.id}, которому закрыт доступ")
            raise web.HTTPForbidden(text="Доступ закрыт администратором бота")
        # дальше в этом запросе всё считается с правами человека: управляющему — только его рестораны
        if u.demo_login:
            use_org(org_for(self.s.org, "director"))
        else:
            self.svc.act_as(u.id)
        return u

    def _load_revoked(self) -> dict[str, int]:
        try:
            data = json.loads(self.sessions_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        now = time.time()
        return {k: int(v) for k, v in data.items() if int(v) > now}

    def revoke(self, u: User) -> None:
        """Отозвать сессию (кнопка «Выйти»): токен перестаёт работать, даже если его успели скопировать."""
        if not u.jti:
            return
        now = time.time()
        self.revoked = {k: v for k, v in self.revoked.items() if v > now}
        self.revoked[u.jti] = u.exp
        try:
            self.sessions_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.sessions_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.revoked), encoding="utf-8")
            tmp.replace(self.sessions_path)
        except OSError as e:
            log.warning("не сохранить отозванные сессии: %s", e)

    def _mode(self) -> str:
        return "saas" if self.hub is not None else "demo" if self.s.demo else "live"

    @property
    def demo(self) -> bool:
        """Демо-данные у текущей компании (в режиме сервиса) или у сервера."""
        return bool(self.svc.s.demo)

    def user(self, request: web.Request) -> User:
        auth = request.headers.get("Authorization", "")
        u = self.verify(auth.removeprefix("Bearer ").strip())
        if self.hub is not None:
            path = request.path
            if not u.tenant and not path.startswith(NO_TENANT_OK):
                raise web.HTTPConflict(text="Сначала подключите свой ресторан")
            if u.tenant and not path.startswith(INACTIVE_OK):
                t = self.hub.tenant(u.tenant)
                if t is not None and not t.active():
                    raise web.HTTPPaymentRequired(text=self._expired_text(t))
        return u

    def _expired_text(self, t: Any) -> str:
        contact = os.getenv("SAAS_SUPPORT", "").strip()
        what = "Пробный период закончился" if t.status == "trial" else (
            "Доступ приостановлен" if t.status == "suspended" else "Подписка закончилась")
        return what + (f". Чтобы продлить, напишите нам: {contact}" if contact else ". Чтобы продлить, свяжитесь с нами")

    def state(self, u: User) -> UserState:
        key = f"{u.id}~{u.sid}" if u.demo_login else f"{u.tenant}|{u.id}" if u.tenant else u.id
        if key not in self.users and len(self.users) >= 2000:     # демо-сессий может быть много
            self.users.pop(next(iter(self.users)))
        return self.users.setdefault(key, UserState())

    def dev_login_allowed(self, request: web.Request) -> bool:
        if not self.s.demo or self.hub is not None:
            return False
        if os.getenv("WEB_DEV_LOGIN", "").lower() in ("1", "true", "yes"):
            return True
        try:
            return ipaddress.ip_address(request.remote or "0.0.0.0").is_loopback and \
                "x-forwarded-for" not in {k.lower() for k in request.headers}
        except ValueError:
            return False

    # вход через бота (для PWA/браузера)
    def approve_login(self, code: str, user_id: int, name: str) -> bool:
        item = self.logins.get(code)
        if not item or time.time() - item["t"] > 600 or item["status"] != "pending":
            return False
        item.update(status="ok", user=User(user_id, name))
        return True

    def login_info(self, code: str) -> str | None:
        """Откуда пришёл запрос на вход — показываем в боте перед подтверждением."""
        item = self.logins.get(code)
        if not item or time.time() - item["t"] > 600 or item["status"] != "pending":
            return None
        return (f"Устройство: {_device(item.get('ua', ''))}\nIP: {item.get('ip') or '?'}\n"
                f"Время: {datetime.now():%H:%M}")

    def deny_login(self, code: str) -> None:
        if code in self.logins:
            self.logins[code]["status"] = "denied"

    # ------------------------------------------------------------ приложение
    @staticmethod
    def _csp() -> str:
        """Content-Security-Policy: скрипты только свои и SDK Telegram (внедрённый чужой скрипт не выполнится),
        встраивать страницу можно только в Telegram (защита от кликджекинга)."""
        import re
        html_text = (STATIC / "index.html").read_text(encoding="utf-8")
        hashes = " ".join("'sha256-" + base64.b64encode(hashlib.sha256(m.encode()).digest()).decode() + "'"
                          for m in re.findall(r"<script>(.*?)</script>", html_text, re.S))
        return ("default-src 'self'; "
                f"script-src 'self' https://telegram.org {hashes}; "
                "style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; font-src 'self'; "
                "connect-src 'self'; media-src 'self' blob:; worker-src 'self'; manifest-src 'self'; "
                "object-src 'none'; base-uri 'none'; form-action 'self'; "
                "frame-ancestors 'self' https://web.telegram.org https://*.telegram.org")

    def _version(self) -> str:
        h = hashlib.sha1()
        for p in sorted(STATIC.rglob("*")):
            if p.is_file():
                h.update(p.name.encode())
                h.update(str(p.stat().st_mtime_ns).encode())
        return h.hexdigest()[:10]

    def _build(self) -> web.Application:
        app = web.Application(client_max_size=MAX_AUDIO + 1024 * 1024, middlewares=[self._errors, self._guard])
        r = app.router
        r.add_get("/", self.home)
        r.add_get("/app", self.index)
        r.add_get("/app/", self.index)
        r.add_get("/site/brand/", self.brand_page)
        r.add_get("/api/site", self.site_info)
        r.add_post("/api/lead", self.lead)
        r.add_get("/sw.js", self.service_worker)
        r.add_get("/manifest.webmanifest", self.manifest)
        r.add_get("/api/config", self.config)
        r.add_post("/api/auth/telegram", self.auth_telegram)
        r.add_post("/api/auth/link", self.auth_link)
        r.add_get("/api/auth/link/{code}", self.auth_link_poll)
        r.add_post("/api/auth/dev", self.auth_dev)
        r.add_post("/api/auth/logout", self.auth_logout)
        r.add_get("/api/me", self.me)
        r.add_post("/api/data/{tool}", self.data)
        r.add_post("/api/chat", self.chat)
        r.add_post("/api/chat/reset", self.chat_reset)
        r.add_post("/api/voice", self.voice)
        r.add_post("/api/action/{id}", self.action)
        r.add_post("/api/export/xlsx", self.export_xlsx)
        r.add_post("/api/report/text", self.report_text)
        r.add_post("/api/export/sheets", self.export_sheets)
        r.add_post("/api/export/telegram", self.export_telegram)
        r.add_get("/api/files/{fid}", self.file)
        r.add_get("/api/reports/meta", self.reports_meta)
        r.add_get("/api/reports/templates", self.templates_list)
        r.add_post("/api/reports/templates", self.template_save)
        r.add_put("/api/reports/templates/{id}", self.template_save)
        r.add_delete("/api/reports/templates/{id}", self.template_delete)
        r.add_post("/api/reports/run", self.report_run)
        r.add_get("/api/reports/subscriptions", self.subs_list)
        r.add_post("/api/reports/subscriptions", self.sub_save)
        r.add_put("/api/reports/subscriptions/{id}", self.sub_save)
        r.add_delete("/api/reports/subscriptions/{id}", self.sub_delete)
        r.add_post("/api/reports/subscriptions/{id}/send", self.sub_send)
        r.add_get("/api/access", self.access_list)
        r.add_post("/api/access/members", self.access_save)
        r.add_delete("/api/access/members/{id}", self.access_delete)
        r.add_post("/api/access/invites", self.access_invite)
        r.add_delete("/api/access/invites/{code}", self.access_invite_delete)
        r.add_post("/api/signup/check", self.signup_check)
        r.add_post("/api/signup", self.signup)
        r.add_get("/api/tenant", self.tenant_get)
        r.add_post("/api/tenant", self.tenant_save)
        r.add_post("/api/tenant/iiko", self.tenant_iiko)
        r.add_get("/api/tenant/catalog", self.tenant_catalog)
        r.add_post("/api/tenants/switch", self.tenant_switch)
        r.add_get("/api/admin/tenants", self.admin_list)
        r.add_post("/api/admin/tenants/{id}", self.admin_update)
        r.add_static("/assets/", STATIC / "assets", append_version=False)
        r.add_static("/site/", STATIC / "site", append_version=False)

        async def hide_server(_req, resp):       # не сообщаем версии Python/aiohttp
            resp.headers["Server"] = "iikobot"
        app.on_response_prepare.append(hide_server)
        return app

    @web.middleware
    async def _errors(self, request: web.Request, handler):
        try:
            resp = await handler(request)
        except web.HTTPException as e:
            if request.path.startswith("/api/") and e.status >= 400:
                return web.json_response({"error": e.text or e.reason}, status=e.status)
            raise
        except PermissionError as e:
            return web.json_response({"error": str(e)}, status=403)
        except LookupError as e:
            if type(e).__name__ == "NoTenant":
                return web.json_response({"error": "Сначала подключите свой ресторан"}, status=409)
            log.exception("web %s", request.path)
            return web.json_response({"error": friendly_error(e)}, status=500)
        except (ToolInputError, IikoError, SpeechError, SheetsNotConfigured, ValueError) as e:
            return web.json_response({"error": str(e)}, status=400 if not isinstance(e, IikoError) else 502)
        except Exception as e:  # noqa: BLE001
            log.exception("web %s", request.path)
            return web.json_response({"error": friendly_error(e)}, status=500)
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("Referrer-Policy", "same-origin")
        resp.headers.setdefault("Content-Security-Policy", self.csp)
        resp.headers.setdefault("Permissions-Policy", "camera=(), geolocation=(), payment=(), usb=(), microphone=(self)")
        resp.headers.setdefault("Cross-Origin-Opener-Policy", "same-origin-allow-popups")
        if request.headers.get("X-Forwarded-Proto") == "https" or request.secure:
            resp.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
        if request.path.startswith("/api/"):
            resp.headers.setdefault("Cache-Control", "no-store")
        elif request.path.startswith("/assets/") and "/fonts/" not in request.path and "/icons/" not in request.path:
            resp.headers["Cache-Control"] = "no-cache"  # проверять обновления после каждого деплоя
        return resp

    @staticmethod
    def client_ip(request: web.Request) -> str:
        """IP клиента. За Caddy/nginx (адрес прокси — частный) берём последний адрес из X-Forwarded-For:
        его дописал наш прокси; то, что клиент прислал сам, стоит левее и не учитывается."""
        remote = request.remote or ""
        try:
            behind_proxy = ipaddress.ip_address(remote).is_private
        except ValueError:
            behind_proxy = False
        xff = request.headers.get("X-Forwarded-For", "")
        if behind_proxy and xff:
            return xff.split(",")[-1].strip() or remote
        return remote

    @web.middleware
    async def _guard(self, request: web.Request, handler):
        """Ограничения до любой работы: размер тела и частота запросов."""
        path = request.path
        if path.startswith("/api/"):
            if path != "/api/voice" and (request.content_length or 0) > MAX_JSON:
                raise web.HTTPRequestEntityTooLarge(max_size=MAX_JSON, actual_size=request.content_length or 0)
            # ключ — человек (по подписи токена, без проверки прав — она дальше) или IP
            auth = request.headers.get("Authorization", "")
            who = "t:" + hashlib.sha256(auth.encode()).hexdigest()[:16] if auth else "ip:" + self.client_ip(request)
            kind = ("expensive" if path in EXPENSIVE
                    else "login" if path.startswith(LOGIN) and request.method == "POST" else "api")
            key = ("ip:" + self.client_ip(request)) if kind == "login" else who
            if not self.limits[kind].hit(key) or not self.limits["ip"].hit(self.client_ip(request)):
                self._security(f"превышен лимит {kind}: {path} ({self.client_ip(request)})")
                raise web.HTTPTooManyRequests(text="Слишком много запросов — подождите минуту")
        return await handler(request)

    async def start(self) -> web.AppRunner:
        runner = web.AppRunner(self.app, access_log=None)
        await runner.setup()
        await web.TCPSite(runner, self.host, self.port).start()
        log.info("Веб-приложение: http://%s:%s %s", self.host, self.port,
                 f"(публично: {os.getenv('WEB_PUBLIC_URL')})" if os.getenv("WEB_PUBLIC_URL") else "")
        return runner

    # ------------------------------------------------------------ статика
    async def index(self, request: web.Request) -> web.Response:
        html = (STATIC / "index.html").read_text(encoding="utf-8").replace("__V__", self.version)
        return web.Response(text=html, content_type="text/html", headers={"Cache-Control": "no-cache"})

    def landing_enabled(self) -> bool:
        """Сайт для клиентов на «/» (приложение — на /app). По умолчанию — в режиме сервиса; SITE_LANDING=true/false."""
        v = os.getenv("SITE_LANDING", "").strip().lower()
        return v in ("1", "true", "yes") if v else self.hub is not None

    async def home(self, request: web.Request) -> web.Response:
        if not self.landing_enabled():
            return await self.index(request)
        html = (STATIC / "site" / "index.html").read_text(encoding="utf-8").replace("__V__", self.version)
        return web.Response(text=html, content_type="text/html", headers={"Cache-Control": "no-cache"})

    async def brand_page(self, request: web.Request) -> web.Response:
        html = (STATIC / "site" / "brand.html").read_text(encoding="utf-8").replace("__V__", self.version)
        return web.Response(text=html, content_type="text/html", headers={"Cache-Control": "no-cache"})

    @staticmethod
    def site_contacts() -> dict[str, str]:
        """Контакты студии для сайта — задаются в .env (пустые не показываются)."""
        keys = {"telegram": "SITE_TELEGRAM", "whatsapp": "SITE_WHATSAPP", "phone": "SITE_PHONE", "email": "SITE_EMAIL",
                "instagram": "SITE_INSTAGRAM"}
        return {k: os.getenv(v, "").strip()[:80] for k, v in keys.items() if os.getenv(v, "").strip()}

    async def site_info(self, request: web.Request) -> web.Response:
        from ..saas import plans, trial_days
        public = [{"id": k, **{f: v.get(f) for f in ("title", "price", "features")}}
                  for k, v in plans().items() if v.get("public", True) and v.get("price")]
        return web.json_response({"plans": public, "trial_days": trial_days(), "contacts": self.site_contacts(),
                                  "bot": getattr(self.bot, "username", "") or ""},
                                 headers={"Cache-Control": "public, max-age=300"})

    async def lead(self, request: web.Request) -> web.Response:
        """Заявка с сайта: сохраняем в data/leads.jsonl и сразу пишем владельцу в Telegram."""
        ip = self.client_ip(request)
        lim = self.limits.setdefault("lead", RateLimit(int(os.getenv("SITE_LEADS_PER_MIN", "3"))))
        day = self.limits.setdefault("lead_day", RateLimit(int(os.getenv("SITE_LEADS_PER_DAY", "10")), window=86400))
        if not lim.hit("ip:" + ip) or not day.hit("ip:" + ip):
            raise web.HTTPTooManyRequests(text="Слишком много заявок — напишите нам напрямую")
        try:
            b = await request.json()
        except ValueError:
            raise web.HTTPBadRequest(text="Неверный запрос")
        if not isinstance(b, dict):
            raise web.HTTPBadRequest(text="Неверный запрос")
        clean = lambda k, n: " ".join(str(b.get(k, "") or "").split())[:n]
        name, contact, rest = clean("name", 80), clean("contact", 120), clean("restaurant", 120)
        message = str(b.get("message", "") or "").strip()[:1000]
        if b.get("website"):                     # поле-ловушка: люди его не видят, боты заполняют
            return web.json_response({"ok": True})
        if not name:
            raise web.HTTPBadRequest(text="Напишите, как к вам обращаться")
        if len(re.sub(r"[^0-9a-zA-Z@]", "", contact)) < 5:
            raise web.HTTPBadRequest(text="Оставьте телефон или Telegram")
        rec = {"ts": int(time.time()), "name": name, "contact": contact, "restaurant": rest, "message": message, "ip": ip}
        path = (self.hub.root if self.hub is not None else Path(os.getenv("SAAS_DATA", "data"))) / "leads.jsonl"
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except OSError as e:
            log.warning("заявка не сохранена: %s", e)
        text = ("📩 Заявка с сайта\n"
                f"Имя: {name}\nКонтакт: {contact}" + (f"\nРесторан: {rest}" if rest else "")
                + (f"\n\n{message}" if message else ""))
        sent = 0
        send = getattr(self.bot, "send_text", None)
        if send is not None:
            for uid in sorted(self._lead_recipients()):
                try:
                    await send(uid, text)
                    sent += 1
                except Exception as e:  # noqa: BLE001 — один недоступный получатель не мешает остальным
                    log.warning("заявка: не отправить %s: %s", uid, e)
        self._security(f"заявка с сайта ({ip}), доставлено в Telegram: {sent}")
        return web.json_response({"ok": True})

    def _lead_recipients(self) -> set[int]:
        ids = {int(x) for x in os.getenv("SITE_LEADS_TO", "").replace(" ", "").split(",") if x.strip().lstrip("-").isdigit()}
        if not ids and self.hub is not None:
            ids = set(self.hub.admins)
        if not ids:
            ids = {int(x) for x in os.getenv("ADMIN_USERS", "").replace(" ", "").split(",") if x.strip().isdigit()}
        return ids

    async def service_worker(self, request: web.Request) -> web.Response:
        js = (STATIC / "sw.js").read_text(encoding="utf-8").replace("__V__", self.version)
        return web.Response(text=js, content_type="application/javascript",
                            headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"})

    async def manifest(self, request: web.Request) -> web.Response:
        return web.Response(text=(STATIC / "manifest.webmanifest").read_text(encoding="utf-8"),
                            content_type="application/manifest+json")

    # ------------------------------------------------------------ вход
    async def config(self, request: web.Request) -> web.Response:
        return web.json_response({
            "demo": self.s.demo and self.hub is None,
            "saas": self.hub is not None,
            "bot": getattr(self.bot, "username", "") or "",
            "dev_login": self.dev_login_allowed(request),
            "restaurant": "" if self.hub is not None else
            (self.s.org.restaurant if not self.s.org.chain_departments else ""),
            "version": self.version,
        })

    async def auth_telegram(self, request: web.Request) -> web.Response:
        body = await request.json()
        if not self.s.telegram_token:
            raise web.HTTPBadRequest(text="Не задан TELEGRAM_BOT_TOKEN — вход через Telegram недоступен")
        try:
            tg = check_init_data(str(body.get("init_data", "")), self.s.telegram_token)
        except (PermissionError, ValueError) as e:
            self._security(f"вход отклонён: неверная подпись Telegram ({self.client_ip(request)})")
            raise web.HTTPUnauthorized(text=str(e))
        uid = int(tg.get("id", 0))
        if self.hub is None and not self.svc.allowed(uid):
            self._security(f"вход отклонён: нет доступа у {uid} ({self.client_ip(request)})")
            raise web.HTTPForbidden(text=f"Нет доступа. Ваш Telegram id: {uid} — передайте его администратору бота")
        name = " ".join(filter(None, [tg.get("first_name"), tg.get("last_name")])) or tg.get("username", "")
        u = User(uid, name)
        self._security(f"вход через Telegram: {uid} ({self.client_ip(request)})")
        return web.json_response({"token": self.issue(u), "user": {"id": u.id, "name": u.name}})

    async def auth_link(self, request: web.Request) -> web.Response:
        if not getattr(self.bot, "username", ""):
            raise web.HTTPBadRequest(text="Бот не запущен — вход по ссылке недоступен")
        for k in [k for k, v in self.logins.items() if time.time() - v["t"] > 600]:
            self.logins.pop(k, None)
        if len(self.logins) > 5000:
            raise web.HTTPTooManyRequests(text="Слишком много попыток входа — попробуйте через несколько минут")
        code = secrets.token_urlsafe(18)
        ua = request.headers.get("User-Agent", "")
        self.logins[code] = {"t": time.time(), "status": "pending", "ip": self.client_ip(request), "ua": ua}
        return web.json_response({"code": code, "url": f"https://t.me/{self.bot.username}?start=web_{code}"})

    async def auth_link_poll(self, request: web.Request) -> web.Response:
        item = self.logins.get(request.match_info["code"])
        if not item or time.time() - item["t"] > 600:
            return web.json_response({"status": "expired"})
        if item["status"] == "ok":
            u: User = item["user"]
            self.logins.pop(request.match_info["code"], None)
            return web.json_response({"status": "ok", "token": self.issue(u), "user": {"id": u.id, "name": u.name}})
        return web.json_response({"status": item["status"]})

    async def auth_logout(self, request: web.Request) -> web.Response:
        try:
            u = self.user(request)
        except web.HTTPException:
            return web.json_response({"ok": True})
        self.revoke(u)
        if not u.demo_login:
            self._security(f"выход: {u.id} ({self.client_ip(request)})")
        return web.json_response({"ok": True})

    async def auth_dev(self, request: web.Request) -> web.Response:
        if not self.dev_login_allowed(request):
            raise web.HTTPForbidden(text="Демо-вход доступен только в демо-режиме на этом компьютере")
        u = User(0, "Демо-пользователь", demo_login=True)
        return web.json_response({"token": self.issue(u), "user": {"id": 0, "name": u.name}})

    # ------------------------------------------------------------ данные
    async def me(self, request: web.Request) -> web.Response:
        u = self.user(request)
        saas = self._saas_info(u) if self.hub is not None else None
        if saas is not None and not u.tenant:
            return web.json_response({"user": {"id": u.id, "name": u.name, "demo_login": False, "role": "",
                                               "role_title": "", "admin": False},
                                      "saas": saas, "demo": False, "today": date.today().isoformat(),
                                      "org": {"departments": [], "currency": "₸", "restaurant": "", "chain": ""}})
        org = self.svc.org
        deps = org.allowed_departments or org.chain_departments or ([org.restaurant] if org.restaurant else [])
        role = "director" if u.demo_login else self.svc.role(u.id)
        return web.json_response({
            "user": {"id": u.id, "name": u.name, "demo_login": u.demo_login,
                     "role": role, "role_title": ROLES.get(role, "Сотрудник"), "admin": self._admin(u)},
            "demo": self.demo,
            "saas": saas,
            # касса компании: у Poster нет кассовых смен iiko, явок, складов iiko и удалений — их разделы скрываются
            "pos": "poster" if str(getattr(self.svc.s, "iiko_url", "")).startswith("poster://") else "iiko",
            "org": {"restaurant": org.restaurant, "chain": org.chain_name, "chain_head": org.chain_head,
                    "group": org.group_name, "departments": deps, "currency": org.currency,
                    "upsell_groups": org.upsell_groups, "role": org.role},
            "features": {
                "sheets": self.svc.sheets.configured,
                "telegram_send": bool(self.bot) and not u.demo_login,
                "write": self.svc.writes.enabled,
                "voice": True,
                "assistant": bool(os.getenv("ANTHROPIC_API_KEY")) and self.svc.usage.daily_limit >= 0,
            },
            "today": date.today().isoformat(),
        })

    async def data(self, request: web.Request) -> web.Response:
        u = self.user(request)
        name = request.match_info["tool"]
        if name not in READ_TOOLS_FOR_WEB:
            raise web.HTTPNotFound(text=f"Нет такого отчёта: {name}")
        args = await request.json() if request.can_read_body else {}
        if not isinstance(args, dict):
            raise web.HTTPBadRequest(text="Ожидался JSON-объект")
        org = self.svc.org      # у директора и управляющего разные рестораны «по умолчанию» — разные записи кэша
        key = f"{u.tenant}|{org.restaurant}|{','.join(org.allowed_departments)}|" + name + json.dumps(args, sort_keys=True, ensure_ascii=False)
        st = self.state(u)
        hit = self.cache.get(key)
        if hit and hit[0] > time.time():
            data = dict(hit[1])
            data["result_id"] = st.store.add(dict(data))
        else:
            ctx = ToolContext(iiko=self.svc.iiko, org=org, store=st.store)
            data = await call_tool(ctx, name, args)
            today = date.today().isoformat()
            live = str(args.get("date_to", today)) >= today or name in ("store_balances", "cash_shifts")
            self.cache[key] = (time.time() + (60 if live else 600), {k: v for k, v in data.items() if k != "result_id"})
            if len(self.cache) > 500:
                for k in sorted(self.cache, key=lambda k: self.cache[k][0])[:100]:
                    self.cache.pop(k, None)
        return web.json_response(data, dumps=lambda o: json.dumps(o, ensure_ascii=False, default=str))

    # ------------------------------------------------------------ ассистент
    def _conv_key(self, u: User, thread: str = "") -> str:
        return f"web:{u.id}" + (f"~{u.sid}" if u.demo_login and u.sid else "") + (f":{thread}" if thread in ("report",) else "")

    async def chat(self, request: web.Request) -> web.Response:
        u = self.user(request)
        body = await request.json()
        text = str(body.get("text", "")).strip()
        if not text:
            raise web.HTTPBadRequest(text="Пустой вопрос")
        if len(text) > MAX_QUESTION:
            raise web.HTTPBadRequest(text=f"Слишком длинный вопрос — до {MAX_QUESTION} символов")
        if body.get("voice"):
            text = f"(голосовое сообщение, расшифровка) {text}"
        key = self._conv_key(u, str(body.get("thread", "")))
        if body.get("fresh"):
            self.svc.conversations.pop(key, None)
        lock = self.svc.lock(key)
        if lock.locked():
            raise web.HTTPConflict(text="Ещё отвечаю на предыдущий вопрос")
        async with lock:
            ans = await (self.svc.ask_assistant(key, text) if body.get("smart") else self.svc.ask(key, text))
        for a in ans.actions:
            a.chat_id = key
        return web.json_response({
            "text": ans.text,
            "sources": ans.sources_detail(self.demo) if ans.has_sources() else "",
            "source_errors": ans.data_errors(),
            "links": ans.links,
            "images": [{"src": "data:image/png;base64," + base64.b64encode(a.data).decode(), "caption": a.caption}
                       for a in ans.attachments if a.kind == "photo"],
            "files": [{"url": self._keep_file(a.data, a.filename or "report.xlsx"), "name": a.filename or "report.xlsx"}
                      for a in ans.attachments if a.kind == "document"],
            "actions": [{"id": a.action_id, "summary": a.summary()} for a in ans.actions],
        }, dumps=lambda o: json.dumps(o, ensure_ascii=False, default=str))

    async def chat_reset(self, request: web.Request) -> web.Response:
        u = self.user(request)
        self.svc.conversations.pop(self._conv_key(u), None)
        return web.json_response({"ok": True})

    async def voice(self, request: web.Request) -> web.Response:
        self.user(request)
        reader = await request.multipart()
        part = await reader.next()
        if part is None or part.name != "audio":
            raise web.HTTPBadRequest(text="Нет аудио")
        data = await part.read(decode=False)
        if len(data) > MAX_AUDIO:
            raise web.HTTPRequestEntityTooLarge(max_size=MAX_AUDIO, actual_size=len(data))
        name = part.filename or "voice.webm"
        try:   # испорченный или огромный файл не должен держать сервер
            text = await asyncio.wait_for(self.svc.stt.transcribe(bytes(data), name[:100]), timeout=180)
        except asyncio.TimeoutError:
            raise web.HTTPRequestTimeout(text="Не удалось распознать запись за 3 минуты — запишите короче")
        return web.json_response({"text": text})

    async def action(self, request: web.Request) -> web.Response:
        u = self.user(request)
        body = await request.json()
        if u.demo_login or not self.svc.can_write(u.id):
            raise web.HTTPForbidden(text="Нет прав подтверждать изменения в iiko")
        aid = request.match_info["id"]
        a = self.svc.writes.pending.get(aid)
        if a is None or getattr(a, "chat_id", None) != self._conv_key(u):
            raise web.HTTPNotFound(text="Действие не найдено или устарело")
        a = self.svc.writes.pop(aid)
        if a is None:
            raise web.HTTPGone(text="Подтверждение истекло (15 минут). Попросите заново.")
        res = await self.svc.execute_action(u.id, a, bool(body.get("confirm")), self.svc.conversation(self._conv_key(u)))
        return web.json_response({"ok": res.ok, "message": res.message})

    # ------------------------------------------------------------ выгрузки
    def _sections(self, u: User, body: dict) -> tuple[str, list[tuple[str, dict]]]:
        title = str(body.get("title") or "Отчёт iiko")[:90]
        st = self.state(u)
        secs = [(str(s.get("title") or "Раздел")[:60], st.store.get(str(s.get("result_id"))))
                for s in body.get("sections", [])]
        if not secs:
            raise web.HTTPBadRequest(text="Нет разделов для выгрузки")
        return title, secs

    def _fname(self, title: str) -> str:
        safe = "".join(c if c.isalnum() or c in " -_." else "_" for c in title).strip() or "report"
        return f"{safe} {date.today():%d.%m.%Y}.xlsx"

    async def report_text(self, request: web.Request) -> web.Response:
        u = self.user(request)
        title, secs = self._sections(u, await request.json())
        ans = await self.svc.report_text(title, secs, u.id)
        return web.json_response({"text": ans.text})

    async def export_xlsx(self, request: web.Request) -> web.Response:
        u = self.user(request)
        title, secs = self._sections(u, await request.json())
        data = await asyncio.to_thread(build_xlsx, title, secs, self.demo)
        fid = secrets.token_urlsafe(24)
        now = time.time()
        self.files = {k: v for k, v in self.files.items() if v[0] > now}
        self.files[fid] = (now + 600, data, self._fname(title),
                           "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        return web.json_response({"url": f"/api/files/{fid}", "name": self._fname(title)})

    def _keep_file(self, data: bytes, name: str) -> str:
        fid = secrets.token_urlsafe(24)
        now = time.time()
        self.files = {k: v for k, v in self.files.items() if v[0] > now}
        self.files[fid] = (now + 600, data, name, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        return f"/api/files/{fid}"

    async def file(self, request: web.Request) -> web.Response:
        item = self.files.get(request.match_info["fid"])
        if not item or item[0] < time.time():
            raise web.HTTPNotFound(text="Файл устарел — сформируйте заново")
        _, data, name, ctype = item
        from urllib.parse import quote
        return web.Response(body=data, content_type=ctype, headers={
            "Content-Disposition": f"attachment; filename=\"iiko-report.xlsx\"; filename*=UTF-8''{quote(name)}"})

    async def export_sheets(self, request: web.Request) -> web.Response:
        u = self.user(request)
        title, secs = self._sections(u, await request.json())
        url = await self.svc.sheets.export(title + (" (ДЕМО)" if self.demo else ""), sheets_blocks(secs))
        return web.json_response({"url": url})

    async def export_telegram(self, request: web.Request) -> web.Response:
        u = self.user(request)
        if not self.bot or u.demo_login:
            raise web.HTTPBadRequest(text="Отправка в Telegram доступна при входе через Telegram")
        title, secs = self._sections(u, await request.json())
        data = await asyncio.to_thread(build_xlsx, title, secs, self.demo)
        await self.bot.send_document(u.id, data, self._fname(title),
                                     caption=title + ("\n🧪 ДЕМО-ДАННЫЕ" if self.demo else ""))
        return web.json_response({"ok": True})


    # ------------------------------------------------------------ конструктор отчётов и рассылка
    # ------------------------------------------------------------ роли и доступ (только директор)
    def _director(self, request: web.Request) -> User:
        u = self.user(request)
        if not self._admin(u):
            raise web.HTTPForbidden(text="Доступом управляет директор")
        if u.demo_login and request.method != "GET":
            # демо-вход открыт всем: через него нельзя выдать себе доступ, который останется после демо
            self._security(f"демо-вход пытался изменить доступ ({self.client_ip(request)})")
            raise web.HTTPForbidden(text="В демо-входе список доступа только для просмотра — войдите через Telegram")
        return u

    def _access_out(self) -> dict:
        acc = self.svc.access
        listed = {m.id for m in acc.list()}
        legacy = [{"id": uid, "name": f"id {uid}", "role": self.svc.role(uid),
                   "role_title": "Директор" if self.svc.role(uid) == "director" else "Все рестораны (из .env)",
                   "restaurants": [], "legacy": True}
                  for uid in sorted(self.svc.s.telegram_allowed_users) if uid not in listed and not acc.is_blocked(uid)]
        return {"members": [m.out() for m in acc.list()] + legacy, "invites": acc.pending_invites(),
                "departments": self.svc.all_departments(), "roles": ROLES,
                "bot": getattr(self.bot, "username", "") or ""}

    async def access_list(self, request: web.Request) -> web.Response:
        u = self._director(request)
        if u.demo_login:   # настоящие Telegram id и приглашения посторонним не показываем
            return web.json_response({**self._access_out(), "members": [], "invites": [], "readonly": True})
        return web.json_response(self._access_out())

    async def access_save(self, request: web.Request) -> web.Response:
        u = self._director(request)
        b = await request.json()
        try:
            uid = int(str(b.get("id", "")).strip())
        except ValueError:
            raise web.HTTPBadRequest(text="Telegram id — это число (человек может узнать его у бота @userinfobot)")
        try:
            self.svc.access.save(uid, str(b.get("name", "")), str(b.get("role", "")),
                                 [str(x) for x in b.get("restaurants") or []], self.svc.all_departments())
        except ValueError as e:
            raise web.HTTPBadRequest(text=str(e))
        self._security(f"доступ: {u.id} выдал {uid} роль {b.get('role')} {b.get('restaurants') or ''}")
        return web.json_response(self._access_out())

    async def access_delete(self, request: web.Request) -> web.Response:
        u = self._director(request)
        uid = int(request.match_info["id"])
        if uid == u.id:
            raise web.HTTPBadRequest(text="Себя удалить нельзя")
        try:
            self.svc.access.remove(uid)
        except ValueError as e:
            raise web.HTTPBadRequest(text=str(e))
        self._security(f"доступ: {u.id} убрал доступ у {uid}")
        return web.json_response(self._access_out())

    async def access_invite(self, request: web.Request) -> web.Response:
        u = self._director(request)
        b = await request.json()
        try:
            code = self.svc.access.invite(str(b.get("role", "")), [str(x) for x in b.get("restaurants") or []],
                                          str(b.get("name", "")), u.id, self.svc.all_departments())
        except ValueError as e:
            raise web.HTTPBadRequest(text=str(e))
        self._security(f"доступ: {u.id} создал приглашение, роль {b.get('role')} {b.get('restaurants') or ''}")
        bot = getattr(self.bot, "username", "") or ""
        return web.json_response({**self._access_out(), "code": code,
                                  "url": f"https://t.me/{bot}?start=inv_{code}" if bot else ""})

    async def access_invite_delete(self, request: web.Request) -> web.Response:
        self._director(request)
        self.svc.access.cancel_invite(request.match_info["code"])
        return web.json_response(self._access_out())

    def _book_admin(self, u: User) -> bool:
        """Править чужие общие шаблоны: директор, но не демо-вход (он открыт всем)."""
        return self._admin(u) and not u.demo_login

    def _admin(self, u: User) -> bool:
        return (u.demo_login and self.s.demo and self.hub is None) or self.svc.is_admin(u.id)

    def _tpl_out(self, t: dict, u: User) -> dict:
        return {**t, "mine": t.get("owner") == u.id,
                "editable": self.svc.book.can_edit(t, u.id, self._book_admin(u)), "summary": describe_spec(t)}

    async def reports_meta(self, request: web.Request) -> web.Response:
        u = self.user(request)
        names = await self.svc.quick.vocabulary()
        return web.json_response({
            "dimensions": DIMENSIONS,
            "metrics": {k: {"title": v[0], "kind": v[1]} for k, v in METRICS.items()},
            "filters": {k: v[0] for k, v in FILTERS.items()},
            # по алфавиту, а не по выручке: порядок не должен выдавать чужие показатели
            "values": {"dish_groups": sorted(names.get("группы", []), key=str.casefold),
                       "waiters": sorted(names.get("сотрудники", []), key=str.casefold),
                       "dishes": sorted(names.get("блюда", []), key=str.casefold)},
            "periods": PERIODS, "parts": PARTS, "when": WHEN,
            "admin": self._book_admin(u), "tz": self.svc.tz.key,
            "can_mail": bool(self.bot) and not u.demo_login,
        })

    async def templates_list(self, request: web.Request) -> web.Response:
        u = self.user(request)
        ts = self.svc.book.templates(u.id)
        ts.sort(key=lambda t: (t.get("owner") != u.id, bool(t.get("builtin")), t["name"]))
        return web.json_response({"templates": [self._tpl_out(t, u) for t in ts]})

    async def template_save(self, request: web.Request) -> web.Response:
        u = self.user(request)
        body = await request.json()
        t = self.svc.book.save_template(u.id, self._book_admin(u), body, request.match_info.get("id"))
        return web.json_response({"template": self._tpl_out(t, u)})

    async def template_delete(self, request: web.Request) -> web.Response:
        u = self.user(request)
        self.svc.book.delete_template(u.id, self._book_admin(u), request.match_info["id"])
        return web.json_response({"ok": True})

    async def report_run(self, request: web.Request) -> web.Response:
        """Собрать отчёт: шаблон (id) или черновик из конструктора (spec); период — из шаблона или date_from/date_to."""
        u = self.user(request)
        body = await request.json()
        spec = self.svc.book.template(str(body["id"]), u.id) if body.get("id") else body.get("spec")
        if not isinstance(spec, dict):
            raise web.HTTPBadRequest(text="Нужен шаблон")
        d1 = d2 = None
        if body.get("date_from") or body.get("date_to"):
            try:
                d1 = date.fromisoformat(str(body.get("date_from") or body.get("date_to")))
                d2 = date.fromisoformat(str(body.get("date_to") or body.get("date_from")))
            except ValueError:
                raise web.HTTPBadRequest(text="Дата — в формате ГГГГ-ММ-ДД")
        elif body.get("period") in PERIODS:
            d1, d2 = period_dates(body["period"], datetime.now(self.svc.tz).date())
        deps = [str(d) for d in body.get("departments") or []] or None
        res, ans = await self.svc.template_answer(spec, d1, d2, deps, store=self.state(u).store, excel=False)
        return web.json_response(res, dumps=lambda o: json.dumps(o, ensure_ascii=False, default=str))

    def _sub_out(self, s: dict) -> dict:
        now = datetime.now(self.svc.tz)
        return {**s, "schedule": describe_schedule(s), "next": when_text(next_run(s, now), now)}

    async def subs_list(self, request: web.Request) -> web.Response:
        u = self.user(request)
        return web.json_response({"subscriptions": [self._sub_out(s) for s in self.svc.book.subscriptions(u.id)]})

    async def sub_save(self, request: web.Request) -> web.Response:
        u = self.user(request)
        body = await request.json()
        s = self.svc.book.save_subscription(u.id, body, request.match_info.get("id"))
        return web.json_response({"subscription": self._sub_out(s)})

    async def sub_delete(self, request: web.Request) -> web.Response:
        u = self.user(request)
        self.svc.book.delete_subscription(u.id, request.match_info["id"])
        return web.json_response({"ok": True})

    async def sub_send(self, request: web.Request) -> web.Response:
        u = self.user(request)
        if not self.bot or u.demo_login:
            raise web.HTTPBadRequest(text="Рассылка приходит в Telegram — войдите через Telegram")
        s = self.svc.book.subscription(request.match_info["id"], u.id)
        if not s.get("parts"):
            raise web.HTTPBadRequest(text="Выберите, что присылать")
        await self.svc.send_mailing(s, datetime.now(self.svc.tz).date())
        return web.json_response({"ok": True})

    # ------------------------------------------------------------ режим сервиса: регистрация, компания, подписка
    def _saas_info(self, u: User) -> dict[str, Any]:
        from ..saas import plans, trial_days
        hub = self.hub
        t = hub.tenant(u.tenant) if u.tenant else None
        director = bool(t) and self.svc.is_admin(u.id)
        pub = t.public() if t else None
        if pub and not director:            # адрес и логин iiko — только директору
            pub = {k: v for k, v in pub.items() if k not in ("iiko_url", "iiko_login", "contact")}
        return {
            "tenant": pub,
            "tenants": [{"id": x.id, "name": x.name} for x in hub.tenants_of(u.id)],
            "director": director,
            "super": u.id in hub.admins,
            "support": os.getenv("SAAS_SUPPORT", "").strip(),
            "trial_days": trial_days(),
            "plans": [{"id": k, **{f: v.get(f) for f in ("title", "price", "ai_per_day", "assistant", "features")}}
                      for k, v in plans().items() if v.get("public", True)],
        }

    def _need_saas(self) -> None:
        if self.hub is None:
            raise web.HTTPNotFound(text="Регистрация доступна только в режиме сервиса (SAAS_MODE=true)")

    def _signup_limit(self, u: User) -> None:
        lim = self.limits.setdefault("signup", RateLimit(int(os.getenv("SAAS_SIGNUP_PER_MIN", "6"))))
        if not lim.hit(f"u:{u.id}"):
            raise web.HTTPTooManyRequests(text="Слишком много попыток — подождите минуту")

    async def _probe(self, body: dict, keep_password: str = "") -> tuple[str, str, str, list[str]]:
        from ..saas import check_iiko_url, probe_iiko
        if str(body.get("system", "")) == "poster" or str(body.get("iiko_url", "")).startswith("poster://"):
            from ..poster import probe_poster
            token = str(body.get("token") or body.get("password") or "").strip()[:200] or keep_password
            if not token:
                raise web.HTTPBadRequest(text="Нужен токен Poster")
            try:
                info = await probe_poster(token)
            except ValueError as e:
                raise web.HTTPBadRequest(text=str(e))
            return "poster://", "poster", token, info["departments"]
        raw = str(body.get("iiko_url", "")).strip()
        url = await asyncio.to_thread(check_iiko_url, raw)
        login = str(body.get("login", "")).strip()[:100]
        password = str(body.get("password", ""))[:200] or keep_password
        if not login or not password:
            raise web.HTTPBadRequest(text="Нужны логин и пароль iiko")
        # адрес без https:// — у облачных iiko это https, у своих серверов часто http на порту 8080: пробуем оба
        urls = [url] + ([url.replace("https://", "http://", 1)] if "://" not in raw else [])
        for i, u in enumerate(urls):
            try:
                info = await probe_iiko(u, login, password)
                return u, login, password, info["departments"]
            except ValueError as e:
                if i == len(urls) - 1 or "Не удалось подключиться" not in str(e):
                    raise
        raise web.HTTPBadRequest(text="Не удалось подключиться к iiko")

    async def signup_check(self, request: web.Request) -> web.Response:
        """Шаг 1 регистрации: проверить подключение к iiko и показать рестораны."""
        self._need_saas()
        u = self.user(request)
        self._signup_limit(u)
        url, _, _, deps = await self._probe(await request.json())
        self._security(f"регистрация: {u.id} проверил подключение к {url}")
        return web.json_response({"iiko_url": url, "departments": deps})

    async def signup(self, request: web.Request) -> web.Response:
        """Шаг 2: создать компанию. Человек становится её директором, начинается пробный период."""
        self._need_saas()
        u = self.user(request)
        self._signup_limit(u)
        b = await request.json()
        name, contact = str(b.get("name", "")).strip(), str(b.get("contact", "")).strip()
        if b.get("demo"):
            t = self.hub.create(u.id, u.name, name or "Демо-ресторан", departments=["Ресторан А", "Ресторан Б"],
                                demo=True, contact=contact)
        else:
            if not contact:
                raise web.HTTPBadRequest(text="Укажите телефон или e-mail для связи")
            url, login, password, found = await self._probe(b)
            deps = [str(d) for d in b.get("departments") or [] if str(d) in found]
            if not deps:
                raise web.HTTPBadRequest(text="Выберите рестораны из списка")
            t = self.hub.create(u.id, u.name, name, iiko_url=url, iiko_login=login, iiko_password=password,
                                departments=deps, contact=contact)
        self._security(f"регистрация: {u.id} создал компанию {t.id} «{t.name}»" + (" (демо)" if t.demo else ""))
        return web.json_response({"ok": True, "tenant": t.public()})

    def _tenant_director(self, request: web.Request) -> tuple[User, Any]:
        self._need_saas()
        u = self.user(request)
        if not u.tenant or not self.svc.is_admin(u.id):
            raise web.HTTPForbidden(text="Настройки компании меняет директор")
        return u, self.hub.tenant(u.tenant)

    async def tenant_get(self, request: web.Request) -> web.Response:
        u, t = self._tenant_director(request)
        available: list[str] = list(t.departments)
        if not t.demo:
            try:
                deps = await asyncio.wait_for(self.svc.iiko.departments(), timeout=30)
                available = sorted({str(d.get("name")) for d in deps if d.get("type") == "DEPARTMENT"} | set(t.departments),
                                   key=str.casefold)
            except Exception as e:  # noqa: BLE001 — iiko недоступен: показываем то, что выбрано
                log.info("список ресторанов из iiko: %s", e)
        o = t.org or {}
        return web.json_response({
            "tenant": t.public(), "available_departments": available,
            "settings": {k: o.get(k, d) for k, d in (("currency", "₸"), ("upsell_groups", []), ("upsell_dishes", []),
                                                    ("set_groups", []), ("aliases", {}), ("plans", {}),
                                                    ("abc_a", 80), ("abc_b", 95), ("kitchen_bar_field", "DishCategory"))},
        })

    async def tenant_catalog(self, request: web.Request) -> web.Response:
        """Группы блюд и блюда из iiko этой компании (за 30 дней, по выручке): настройки — выбором, а не вводом.
        У каждого ресторана свои названия групп, поэтому список всегда берётся из его iiko."""
        from ..tools import REVENUE, _dept_filter, _num
        _, t = self._tenant_director(request)
        end = date.today() - timedelta(days=1)
        start = end - timedelta(days=29)
        flt = _dept_filter(list(t.departments))
        try:
            groups = await asyncio.wait_for(self.svc.iiko.olap("SALES", ["DishGroup"], [REVENUE], start, end, flt), 60)
            dishes = await asyncio.wait_for(self.svc.iiko.olap("SALES", ["DishName"], [REVENUE], start, end, flt), 60)
        except Exception as e:  # noqa: BLE001 — iiko недоступен: настройки можно ввести вручную
            log.info("каталог из iiko: %s", e)
            return web.json_response({"groups": [], "dishes": [], "error": "iiko сейчас не ответил — можно ввести вручную"})

        def top(rows: list[dict], key: str, n: int) -> list[dict[str, Any]]:
            total = sum(_num(r.get(REVENUE)) for r in rows) or 1
            out = [{"name": str(r.get(key)), "share": round(_num(r.get(REVENUE)) / total * 100, 1)}
                   for r in rows if r.get(key)]
            return sorted(out, key=lambda x: -x["share"])[:n]
        return web.json_response({"groups": top(groups, "DishGroup", 150), "dishes": top(dishes, "DishName", 400)})

    @staticmethod
    def _str_list(v: Any, n: int = 100) -> list[str]:
        return [str(x).strip()[:120] for x in (v if isinstance(v, list) else []) if str(x).strip()][:n]

    async def tenant_save(self, request: web.Request) -> web.Response:
        """Название, рестораны и настройки отчётов (допродажи, сеты, планы, псевдонимы)."""
        u, t = self._tenant_director(request)
        b = await request.json()
        fields: dict[str, Any] = {}
        if "name" in b:
            name = " ".join(str(b["name"]).split())[:80]
            if not name:
                raise web.HTTPBadRequest(text="Название не может быть пустым")
            fields["name"] = name
        if "contact" in b:
            fields["contact"] = str(b["contact"]).strip()[:120]
        if "departments" in b:
            deps = self._str_list(b["departments"], 200)
            if not deps:
                raise web.HTTPBadRequest(text="Выберите хотя бы один ресторан")
            if not t.demo:
                known = {str(d.get("name")) for d in await self.svc.iiko.departments() if d.get("type") == "DEPARTMENT"}
                bad = [d for d in deps if d not in known]
                if bad:
                    raise web.HTTPBadRequest(text=f"Нет в iiko: {', '.join(bad)}")
            fields["departments"] = deps
        if isinstance(b.get("settings"), dict):
            st, org = b["settings"], dict(t.org or {})
            for k in ("upsell_groups", "upsell_dishes", "set_groups"):
                if k in st:
                    org[k] = self._str_list(st[k])
            if "currency" in st:
                org["currency"] = str(st["currency"]).strip()[:5] or "₸"
            if "aliases" in st and isinstance(st["aliases"], dict):
                org["aliases"] = {str(k).strip()[:80]: str(v).strip()[:120] for k, v in list(st["aliases"].items())[:50]
                                  if str(k).strip() and str(v).strip()}
            if "plans" in st and isinstance(st["plans"], dict):
                plans_: dict[str, dict[str, float]] = {}
                for m, per in list(st["plans"].items())[:36]:
                    try:
                        date.fromisoformat(str(m) + "-01")
                    except ValueError:
                        raise web.HTTPBadRequest(text=f"Месяц плана — ГГГГ-ММ, получено «{m}»")
                    if isinstance(per, dict):
                        try:
                            vals = {str(d)[:120]: float(v) for d, v in per.items() if v not in (None, "")}
                        except (TypeError, ValueError):
                            raise web.HTTPBadRequest(text="План — число")
                        if any(v < 0 for v in vals.values()):
                            raise web.HTTPBadRequest(text="План не может быть отрицательным")
                        if vals:
                            plans_[str(m)] = vals
                org["plans"] = plans_
            for k, lo, hi in (("abc_a", 1, 99), ("abc_b", 2, 100)):
                if k in st:
                    try:
                        org[k] = min(hi, max(lo, float(st[k])))
                    except (TypeError, ValueError):
                        raise web.HTTPBadRequest(text="Пороги ABC — числа")
            if float(org.get("abc_a", 80)) >= float(org.get("abc_b", 95)):
                raise web.HTTPBadRequest(text="Порог A должен быть меньше порога B")
            if st.get("kitchen_bar_field") in ("DishCategory", "CookingPlaceType"):
                org["kitchen_bar_field"] = st["kitchen_bar_field"]
            fields["org"] = org
        t = self.hub.update(t.id, **fields)
        self._security(f"компания {t.id}: {u.id} изменил настройки ({', '.join(fields)})")
        return web.json_response({"ok": True, "tenant": t.public()})

    async def tenant_iiko(self, request: web.Request) -> web.Response:
        """Сменить адрес, логин или пароль iiko (с проверкой подключения)."""
        u, t = self._tenant_director(request)
        if t.demo:
            raise web.HTTPBadRequest(text="Это демо-компания: подключите свой iiko через новую регистрацию")
        self._signup_limit(u)
        b = await request.json()
        old = self.hub.vault.decrypt(t.iiko_password) if t.iiko_password and not b.get("password") else ""
        url, login, password, found = await self._probe(b, keep_password=old)
        deps = [d for d in t.departments if d in found]
        if not deps:
            raise web.HTTPBadRequest(text="В этом iiko нет выбранных ресторанов — выберите их заново после подключения")
        self.hub.update(t.id, iiko_url=url, iiko_login=login, iiko_password=password, departments=deps)
        self._security(f"компания {t.id}: {u.id} сменил подключение к iiko ({url})")
        return web.json_response({"ok": True, "departments": found})

    async def tenant_switch(self, request: web.Request) -> web.Response:
        self._need_saas()
        u = self.user(request)
        t = self.hub.switch(u.id, str((await request.json()).get("id", "")))
        return web.json_response({"ok": True, "tenant": {"id": t.id, "name": t.name}})

    def _super(self, request: web.Request) -> User:
        self._need_saas()
        u = self.user(request)
        if u.id not in self.hub.admins:
            raise web.HTTPForbidden(text="Только для владельца сервиса")
        return u

    async def admin_list(self, request: web.Request) -> web.Response:
        self._super(request)
        rows = [self.hub.stats(t) for t in self.hub.registry.all(with_deleted=request.query.get("all") == "1")]
        rows.sort(key=lambda r: -r["created"])
        active = [r for r in rows if r["active"]]
        from ..saas import STATUSES, plans
        return web.json_response({
            "tenants": rows, "plans": {k: v.get("title", k) for k, v in plans().items()}, "statuses": STATUSES,
            "summary": {"всего": len(rows), "активных": len(active),
                        "платящих": sum(1 for r in active if r["status"] == "active"),
                        "на_пробном": sum(1 for r in active if r["status"] == "trial"),
                        "выручка_в_месяц": sum(r["price_month"] for r in active if r["status"] == "active"),
                        "ии_usd_30д": round(sum(r["ai_usd_30d"] for r in rows), 2)},
        })

    async def admin_update(self, request: web.Request) -> web.Response:
        """Владелец сервиса: продлить, сменить тариф, приостановить, удалить, заметка."""
        from ..saas import plans
        u = self._super(request)
        tid = request.match_info["id"]
        t = self.hub.registry.tenants.get(tid)
        if t is None:
            raise web.HTTPNotFound(text="Нет такой компании")
        b = await request.json()
        action, fields = str(b.get("action", "")), {}
        today = date.today()
        if action == "extend":
            try:
                days = int(b.get("days", 30))
            except (TypeError, ValueError):
                raise web.HTTPBadRequest(text="Дни — число")
            if not 1 <= days <= 3660:
                raise web.HTTPBadRequest(text="От 1 до 3660 дней")
            base = max(t.until() or today - timedelta(days=1), today - timedelta(days=1))
            fields["paid_until"] = (base + timedelta(days=days)).isoformat()
            if t.status in ("trial", "suspended") and t.plan != "trial":
                fields["status"] = "active"
            elif t.status == "suspended":
                fields["status"] = "trial"
        elif action == "paid_until":
            try:
                fields["paid_until"] = date.fromisoformat(str(b.get("date"))).isoformat()
            except ValueError:
                raise web.HTTPBadRequest(text="Дата — ГГГГ-ММ-ДД")
        elif action == "plan":
            plan = str(b.get("plan", ""))
            if plan not in plans():
                raise web.HTTPBadRequest(text="Нет такого тарифа")
            fields["plan"] = plan
            if plan != "trial" and t.status == "trial":
                fields["status"] = "active"
        elif action == "status":
            st = str(b.get("status", ""))
            if st not in ("trial", "active", "suspended"):
                raise web.HTTPBadRequest(text="Статус: trial, active или suspended")
            fields["status"] = st
        elif action == "note":
            fields["note"] = str(b.get("note", ""))[:500]
        elif action == "delete":
            fields["status"] = "deleted"
        else:
            raise web.HTTPBadRequest(text="Неизвестное действие")
        t = self.hub.update(tid, **fields)
        self._security(f"владелец сервиса {u.id}: компания {tid} — {action} {fields}")
        return web.json_response({"tenant": self.hub.stats(t)})


async def main() -> None:
    """Только веб-приложение, без Telegram-бота: python -m iikobot.web"""
    from ..config import Settings
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    # httpx пишет каждый адрес запроса, а в адресе входа в iiko — хэш пароля и ключ сессии: не в лог
    logging.getLogger("httpx").setLevel(logging.WARNING)
    from ..saas import Hub, saas_enabled
    s = Settings.from_env()
    if saas_enabled():
        hub = Hub(s)
        hub.import_legacy(set(hub.admins))
        app = WebApp(s, hub.proxy, hub=hub)
        runner = await app.start()
        hub.start_background()
        closer = hub.close
    else:
        svc = Services(s)
        app = WebApp(s, svc)
        runner = await app.start()
        svc.start_background()
        closer = svc.close
    print(f"Откройте http://localhost:{app.port}" + (" — демо-вход доступен" if s.demo else ""))
    try:
        await asyncio.Event().wait()
    finally:
        await runner.cleanup()
        await closer()
