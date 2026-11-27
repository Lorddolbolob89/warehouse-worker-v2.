import asyncio
from collections import Counter, OrderedDict
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from hmac import compare_digest
from pathlib import Path
import re
from secrets import randbelow, token_urlsafe
from time import monotonic
from urllib.parse import urlsplit

from aiohttp import web

from sheets_store import StorageError
from time_store import alert_kinds
from work_hours import KYIV, LUNCH

ROOT = "/control"
API = "/api/v1"
COOKIE = "__Host-wcc"
CHALLENGE_COOKIE = "__Host-wcc-login"
ASSETS = Path(__file__).with_name("control_center")
LOGIN_TTL = 180
SESSION_TTL = 1800
SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; "
                               "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
}


def panel_origin(value):
    parts = urlsplit(value)
    if (not parts.hostname or parts.username is not None or parts.password is not None
            or parts.path or parts.query or parts.fragment
            or (parts.scheme != "https" and not (parts.scheme == "http"
                and parts.hostname in {"localhost", "127.0.0.1", "::1"}))):
        raise ValueError("Use an HTTPS base URL in PANEL_ORIGIN (HTTP allowed on loopback)")
    return value


@dataclass
class Challenge:
    browser: str
    csrf: str
    code: str
    expires: float
    grant: tuple | None = None


@dataclass(frozen=True)
class Session:
    actor: str
    employee: str
    csrf: str
    expires: float


class ReadCache:
    def __init__(self, load, version, ttl, clock, *, stale_for=0):
        self.load, self.version, self.ttl, self.clock = load, version, ttl, clock
        self.stale_for = stale_for
        self.lock = asyncio.Lock()
        self.value = None
        self.loaded_at = float("-inf")
        self.updated_at = None
        self.generation = None
        self.failed_until = float("-inf")

    async def get(self):
        async with self.lock:
            now, generation = self.clock(), self.version()
            if self.generation is generation and now - self.loaded_at < self.ttl:
                return self.value, False, self.updated_at
            if now >= self.failed_until:
                try:
                    value = await asyncio.to_thread(self.load)
                except StorageError:
                    self.failed_until = self.clock() + 5
                else:
                    self.value, self.generation = value, generation
                    self.loaded_at = self.clock()
                    self.updated_at = datetime.now(UTC).isoformat()
                    return value, False, self.updated_at
            if self.stale_for and self.value is not None and now - self.loaded_at <= self.stale_for:
                return self.value, True, self.updated_at
            raise StorageError("Panel refresh unavailable")


def period(params, today):
    key = params.get("period", "today")
    if key == "custom":
        values = [params.get(name, "") for name in ("from", "to")]
        if not all(re.fullmatch(r"\d{4}-\d{2}-\d{2}", s) for s in values):
            raise ValueError("Выбери обе даты периода.")
        first, last = map(date.fromisoformat, values)
        if first > last or (last - first).days > 365:
            raise ValueError("Период должен быть от 1 до 366 дней.")
        return first, last
    if key == "today":
        return today, today
    if key == "yesterday":
        yesterday = today - timedelta(days=1)
        return yesterday, yesterday
    if key == "week":
        return today - timedelta(days=today.weekday()), today
    if key == "month":
        return today.replace(day=1), today
    raise ValueError("Неизвестный период.")


def dashboard(snapshot, first, last):
    people, sessions, logs, legacy_count = snapshot
    names = {p.employee_id: p.full_name for p in people}
    categories, days, staff, sources = Counter(), Counter(), Counter(), Counter()
    recorded = set()
    work, lunch, review = 0, 0, 0
    for row in logs:
        if row.status not in {"SAVED", "REVIEW"} or not first.isoformat() <= row.work_date <= last.isoformat():
            continue
        try:
            seconds = int(row.duration_seconds)
        except (ValueError, TypeError):
            continue
        if seconds <= 0:
            continue
        sources[row.source] += 1
        review += row.status == "REVIEW"
        if row.task_name == LUNCH:
            lunch += seconds
        elif row.productive == "true":
            recorded.add(row.employee_id)
            work += seconds
            categories[row.task_name] += seconds
            days[row.work_date] += seconds
            staff[row.employee_id] += seconds
    dates = [(first + timedelta(days=i)).isoformat() for i in range((last - first).days + 1)]
    return {
        "from": first.isoformat(), "to": last.isoformat(), "legacyCount": legacy_count,
        "registered": sum(p.status == "active" and p.role == "employee" for p in people),
        "withWork": len(recorded), "active": sum(s.status == "ACTIVE" for s in sessions),
        "workSeconds": work, "lunchSeconds": lunch,
        "manual": sources["MANUAL"], "timer": sources["TIMER"], "review": review,
        "categories": categories.most_common(),
        "days": [(day, days[day]) for day in dates],
        "sources": [[k, sources[k]] for k in ("MANUAL", "TIMER")],
        "employees": [[names.get(key, "Сотрудник"), seconds] for key, seconds in staff.most_common()],
    }


class ControlCenter:
    def __init__(self, store, origin, bot_username, long_minutes, shift_end, *, clock=monotonic,
                 now=lambda: datetime.now(UTC)):
        self.store = store
        self.origin = panel_origin(origin)
        self.bot_username = bot_username
        self.long_minutes, self.shift_end = long_minutes, shift_end
        self.clock, self.now = clock, now
        self.challenges = {}
        self.sessions = {}
        self.budgets = OrderedDict()
        def version():
            return store.directory.generation
        self.data = ReadCache(store.panel_snapshot, version, 30, clock, stale_for=300)
        self.roles = ReadCache(store.directory.panel_admins, version, 15, clock)

    def budget(self, key, limit):
        now = self.clock()
        while self.budgets and next(iter(self.budgets.values()))[0] <= now:
            self.budgets.popitem(last=False)
        if key not in self.budgets:
            if len(self.budgets) >= 2048:
                return False
            self.budgets[key] = (now + 60, 0)
        expires, count = self.budgets[key]
        if count >= limit:
            return False
        self.budgets[key] = (expires, count + 1)
        return True

    def cleanup(self):
        now = self.clock()
        for state in (self.challenges, self.sessions):
            for key, value in list(state.items()):
                if value.expires <= now:
                    del state[key]

    async def role(self, actor):
        roles, _, _ = await self.roles.get()
        return roles.get(str(actor))

    async def prompt(self, token, actor):
        self.cleanup()
        if not self.budget(("telegram", actor), 14):
            return None
        item = self.challenges.get(token)
        if item and not item.grant and await self.role(actor):
            return item.code
        return None

    async def approve(self, token, actor):
        self.cleanup()
        if not self.budget(("telegram", actor), 14):
            return False
        employee = await self.role(actor)
        item = self.challenges.get(token)
        if not employee or item is None or item.grant or item.expires <= self.clock():
            return False
        item.grant = (str(actor), employee)
        return True

    @staticmethod
    def json(value, status=200):
        return web.json_response(value, status=status, headers=SECURITY_HEADERS)

    def mutation(self, request):
        return (request.headers.get("Origin") == self.origin
                and request.headers.get("X-WCC-Intent") == "control")

    @staticmethod
    def cookie(response, name, token, ttl):
        response.set_cookie(name, token, max_age=ttl, secure=True, httponly=True, samesite="Strict", path="/")

    @staticmethod
    def secret_matches(provided, expected):
        return compare_digest(provided.encode(), expected.encode())

    async def login(self, request):
        if not self.mutation(request):
            return self.json({"error": "Запрос отклонён."}, 403)
        self.cleanup()
        if (not self.budget(("login", request.remote), 6) or not self.budget(("login-global",), 40)
                or len(self.challenges) >= 120):
            return self.json({"error": "Слишком много запросов. Повтори через минуту."}, 429)
        browser, token, csrf = token_urlsafe(32), token_urlsafe(24), token_urlsafe(24)
        code = f"{randbelow(10000):04d}"
        old = request.cookies.get(CHALLENGE_COOKIE, "")
        for key, item in list(self.challenges.items()):
            if item.browser == old:
                del self.challenges[key]
        self.challenges[token] = Challenge(browser, csrf, code, self.clock() + LOGIN_TTL)
        response = self.json({"url": f"https://t.me/{self.bot_username}?start=wcc_{token}",
                              "challenge": token, "csrf": csrf, "code": code, "expiresIn": LOGIN_TTL})
        self.cookie(response, CHALLENGE_COOKIE, browser, LOGIN_TTL)
        return response

    async def exchange(self, request):
        if not self.mutation(request):
            return self.json({"error": "Запрос отклонён."}, 403)
        self.cleanup()
        browser = request.cookies.get(CHALLENGE_COOKIE, "")
        if (not self.budget(("exchange-ip", request.remote), 160)
                or not self.budget(("exchange", browser), 45)):
            return self.json({"error": "Слишком много попыток."}, 429)
        token = request.headers.get("X-WCC-Challenge", "")
        item = self.challenges.get(token)
        if not item or not self.secret_matches(browser, item.browser):
            return self.json({"error": "Запрос на вход истёк. Начни заново."}, 410)
        if not self.secret_matches(request.headers.get("X-WCC-CSRF", ""), item.csrf):
            return self.json({"error": "Запрос отклонён."}, 403)
        if item.grant is None:
            return self.json({"pending": True}, 202)
        actor, employee = item.grant
        allowed = await self.role(actor)
        if self.challenges.get(token) is not item or item.expires <= self.clock():
            return self.json({"error": "Запрос на вход истёк. Начни заново."}, 410)
        if allowed != employee:
            del self.challenges[token]
            return self.json({"error": "Доступ администратора отсутствует."}, 403)
        if len(self.sessions) >= 240:
            return self.json({"error": "Слишком много активных входов."}, 429)
        del self.challenges[token]
        self.sessions.pop(request.cookies.get(COOKIE, ""), None)
        session_id, csrf = token_urlsafe(32), token_urlsafe(24)
        self.sessions[session_id] = Session(actor, employee, csrf, self.clock() + SESSION_TTL)
        response = self.json({"csrf": csrf})
        self.cookie(response, COOKIE, session_id, SESSION_TTL)
        self.cookie(response, CHALLENGE_COOKIE, "", 0)
        return response

    async def authorized(self, request):
        self.cleanup()
        key = request.cookies.get(COOKIE, "")
        session = self.sessions.get(key)
        if not session:
            return self.json({"error": "Требуется вход."}, 401)
        if not self.budget(("session", key), 90):
            return self.json({"error": "Слишком много запросов."}, 429)
        if await self.role(session.actor) != session.employee:
            self.sessions.pop(key, None)
            return self.json({"error": "Доступ администратора отозван."}, 403)
        if self.sessions.get(key) is not session or session.expires <= self.clock():
            return self.json({"error": "Сеанс завершён."}, 401)
        return session

    async def protected(self, request, handler):
        session = await self.authorized(request)
        return session if isinstance(session, web.Response) else await handler(request, session)

    async def status(self, request, session):
        return self.json({"csrf": session.csrf})

    async def logout(self, request):
        if not self.mutation(request):
            return self.json({"error": "Запрос отклонён."}, 403)
        key = request.cookies.get(COOKIE, "")
        session = self.sessions.get(key)
        if session and not self.secret_matches(request.headers.get("X-WCC-CSRF", ""), session.csrf):
            return self.json({"error": "Запрос отклонён."}, 403)
        self.sessions.pop(key, None)
        response = self.json({"signedOut": True})
        self.cookie(response, COOKIE, "", 0)
        return response

    async def overview(self, request, session):
        try:
            first, last = period(request.query, self.now().astimezone(KYIV).date())
        except (ValueError, OverflowError):
            return self.json({"error": "Выбери корректный период от 1 до 366 дней."}, 400)
        data, stale, updated = await self.data.get()
        return self.json({**dashboard(data, first, last), "stale": stale, "updatedAt": updated})

    async def active(self, request, session):
        (_, active, _, _), stale, updated = await self.data.get()
        now = self.now()
        employee, task = request.query.get("employee", ""), request.query.get("task", "")
        rows = [{"employee": s.employee_name, "task": s.task_name, "startedAt": s.started_at,
                 "status": s.status, "flags": alert_kinds(s, now, self.long_minutes, self.shift_end)
                 if s.status == "ACTIVE" else []}
                for s in active if (not employee or employee == s.employee_id) and (not task or task == s.task_id)]
        return self.json({"rows": rows, "stale": stale, "updatedAt": updated, "serverTime": now.isoformat(),
                          "employees": sorted({s.employee_id: s.employee_name for s in active}.items(), key=lambda x: x[1]),
                          "tasks": sorted({s.task_id: s.task_name for s in active}.items(), key=lambda x: x[1])})

    def mount(self, app):
        def route(handler, *, protected=False):
            async def call(request):
                try:
                    return await self.protected(request, handler) if protected else await handler(request)
                except StorageError:
                    return self.json({"error": "Google Sheets недоступен. Повтори позже."}, 503)
            return call

        def asset(name):
            async def serve(request):
                return web.FileResponse(ASSETS / name, headers=SECURITY_HEADERS)
            return serve

        for path, name in ((ROOT, "index.html"), (ROOT + "/active", "index.html"),
                           (ROOT + "/app.css", "app.css"), (ROOT + "/app.js", "app.js")):
            app.router.add_get(path, asset(name))
        for path, handler in (("/panel/session", self.status), ("/dashboard", self.overview),
                              ("/active-sessions", self.active)):
            app.router.add_get(API + path, route(handler, protected=True))
        for path, handler in (("/panel/login", self.login), ("/panel/exchange", self.exchange),
                              ("/panel/logout", self.logout)):
            app.router.add_post(API + path, route(handler))
