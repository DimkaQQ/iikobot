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
import secrets
import time
from dataclasses import dataclass, field
from datetime import date, datetime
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
LOGIN = ("/api/auth/",)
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


@dataclass
class UserState:
    store: ResultStore = field(default_factory=ResultStore)

    def __post_init__(self) -> None:
        self.store.MAX = 300


class WebApp:
    def __init__(self, s: Settings, svc: Services, bot: Any = None):
        self.s, self.svc, self.bot = s, svc, bot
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
        if u.demo_login and not self.s.demo:
            raise web.HTTPUnauthorized(text="Демо-вход закрыт — войдите через Telegram")
        if not u.demo_login and not self.svc.allowed(u.id):
            self.svc.security(f"отказ: сессия пользователя {u.id}, которому закрыт доступ")
            raise web.HTTPForbidden(text="Доступ закрыт администратором бота")
        u.jti, u.exp = str(d.get("j", "")), int(d["e"])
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
        return "demo" if self.s.demo else "live"

    def user(self, request: web.Request) -> User:
        auth = request.headers.get("Authorization", "")
        return self.verify(auth.removeprefix("Bearer ").strip())

    def state(self, u: User) -> UserState:
        key = f"{u.id}~{u.sid}" if u.demo_login else u.id
        if key not in self.users and len(self.users) >= 2000:     # демо-сессий может быть много
            self.users.pop(next(iter(self.users)))
        return self.users.setdefault(key, UserState())

    def dev_login_allowed(self, request: web.Request) -> bool:
        if not self.s.demo:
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
        r.add_get("/", self.index)
        r.add_get("/app", self.index)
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
        r.add_static("/assets/", STATIC / "assets", append_version=False)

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
                self.svc.security(f"превышен лимит {kind}: {path} ({self.client_ip(request)})")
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
            "demo": self.s.demo,
            "bot": getattr(self.bot, "username", "") or "",
            "dev_login": self.dev_login_allowed(request),
            "restaurant": self.s.org.restaurant if not self.s.org.chain_departments else "",
            "version": self.version,
        })

    async def auth_telegram(self, request: web.Request) -> web.Response:
        body = await request.json()
        if not self.s.telegram_token:
            raise web.HTTPBadRequest(text="Не задан TELEGRAM_BOT_TOKEN — вход через Telegram недоступен")
        try:
            tg = check_init_data(str(body.get("init_data", "")), self.s.telegram_token)
        except (PermissionError, ValueError) as e:
            self.svc.security(f"вход отклонён: неверная подпись Telegram ({self.client_ip(request)})")
            raise web.HTTPUnauthorized(text=str(e))
        uid = int(tg.get("id", 0))
        if not self.svc.allowed(uid):
            self.svc.security(f"вход отклонён: нет доступа у {uid} ({self.client_ip(request)})")
            raise web.HTTPForbidden(text=f"Нет доступа. Ваш Telegram id: {uid} — передайте его администратору бота")
        name = " ".join(filter(None, [tg.get("first_name"), tg.get("last_name")])) or tg.get("username", "")
        u = User(uid, name)
        self.svc.security(f"вход через Telegram: {uid} ({self.client_ip(request)})")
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
            self.svc.security(f"выход: {u.id} ({self.client_ip(request)})")
        return web.json_response({"ok": True})

    async def auth_dev(self, request: web.Request) -> web.Response:
        if not self.dev_login_allowed(request):
            raise web.HTTPForbidden(text="Демо-вход доступен только в демо-режиме на этом компьютере")
        u = User(0, "Демо-пользователь", demo_login=True)
        return web.json_response({"token": self.issue(u), "user": {"id": 0, "name": u.name}})

    # ------------------------------------------------------------ данные
    async def me(self, request: web.Request) -> web.Response:
        u = self.user(request)
        org = self.svc.org
        deps = org.allowed_departments or org.chain_departments or ([org.restaurant] if org.restaurant else [])
        role = "director" if u.demo_login else self.svc.role(u.id)
        return web.json_response({
            "user": {"id": u.id, "name": u.name, "demo_login": u.demo_login,
                     "role": role, "role_title": ROLES.get(role, "Сотрудник"), "admin": self._admin(u)},
            "demo": self.s.demo,
            "org": {"restaurant": org.restaurant, "chain": org.chain_name, "chain_head": org.chain_head,
                    "group": org.group_name, "departments": deps, "currency": org.currency,
                    "upsell_groups": org.upsell_groups, "role": org.role},
            "features": {
                "sheets": self.svc.sheets.configured,
                "telegram_send": bool(self.bot) and not u.demo_login,
                "write": self.svc.writes.enabled,
                "voice": True,
                "assistant": bool(os.getenv("ANTHROPIC_API_KEY")),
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
        key = f"{org.restaurant}|{','.join(org.allowed_departments)}|" + name + json.dumps(args, sort_keys=True, ensure_ascii=False)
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
            "sources": ans.sources_detail(self.s.demo) if ans.has_sources() else "",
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
        data = await asyncio.to_thread(build_xlsx, title, secs, self.s.demo)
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
        url = await self.svc.sheets.export(title + (" (ДЕМО)" if self.s.demo else ""), sheets_blocks(secs))
        return web.json_response({"url": url})

    async def export_telegram(self, request: web.Request) -> web.Response:
        u = self.user(request)
        if not self.bot or u.demo_login:
            raise web.HTTPBadRequest(text="Отправка в Telegram доступна при входе через Telegram")
        title, secs = self._sections(u, await request.json())
        data = await asyncio.to_thread(build_xlsx, title, secs, self.s.demo)
        await self.bot.send_document(u.id, data, self._fname(title),
                                     caption=title + ("\n🧪 ДЕМО-ДАННЫЕ" if self.s.demo else ""))
        return web.json_response({"ok": True})


    # ------------------------------------------------------------ конструктор отчётов и рассылка
    # ------------------------------------------------------------ роли и доступ (только директор)
    def _director(self, request: web.Request) -> User:
        u = self.user(request)
        if not self._admin(u):
            raise web.HTTPForbidden(text="Доступом управляет директор")
        if u.demo_login and request.method != "GET":
            # демо-вход открыт всем: через него нельзя выдать себе доступ, который останется после демо
            self.svc.security(f"демо-вход пытался изменить доступ ({self.client_ip(request)})")
            raise web.HTTPForbidden(text="В демо-входе список доступа только для просмотра — войдите через Telegram")
        return u

    def _access_out(self) -> dict:
        acc = self.svc.access
        listed = {m.id for m in acc.list()}
        legacy = [{"id": uid, "name": f"id {uid}", "role": self.svc.role(uid),
                   "role_title": "Директор" if self.svc.role(uid) == "director" else "Все рестораны (из .env)",
                   "restaurants": [], "legacy": True}
                  for uid in sorted(self.s.telegram_allowed_users) if uid not in listed and not acc.is_blocked(uid)]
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
        self.svc.security(f"доступ: {u.id} выдал {uid} роль {b.get('role')} {b.get('restaurants') or ''}")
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
        self.svc.security(f"доступ: {u.id} убрал доступ у {uid}")
        return web.json_response(self._access_out())

    async def access_invite(self, request: web.Request) -> web.Response:
        u = self._director(request)
        b = await request.json()
        try:
            code = self.svc.access.invite(str(b.get("role", "")), [str(x) for x in b.get("restaurants") or []],
                                          str(b.get("name", "")), u.id, self.svc.all_departments())
        except ValueError as e:
            raise web.HTTPBadRequest(text=str(e))
        self.svc.security(f"доступ: {u.id} создал приглашение, роль {b.get('role')} {b.get('restaurants') or ''}")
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
        return (u.demo_login and self.s.demo) or self.svc.is_admin(u.id)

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


async def main() -> None:
    """Только веб-приложение, без Telegram-бота: python -m iikobot.web"""
    from ..config import Settings
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    # httpx пишет каждый адрес запроса, а в адресе входа в iiko — хэш пароля и ключ сессии: не в лог
    logging.getLogger("httpx").setLevel(logging.WARNING)
    s = Settings.from_env()
    svc = Services(s)
    app = WebApp(s, svc)
    runner = await app.start()
    svc.start_background()
    print(f"Откройте http://localhost:{app.port}" + (" — демо-вход доступен" if s.demo else ""))
    try:
        await asyncio.Event().wait()
    finally:
        await runner.cleanup()
        await svc.close()
