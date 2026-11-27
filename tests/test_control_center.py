from datetime import time, timedelta
from types import SimpleNamespace
import unittest

from aiohttp.test_utils import TestClient, TestServer
from telegram.ext import ExtBot

from control_center import COOKIE, CHALLENGE_COOKIE, ControlCenter
from sheets_store import StorageError
from telegram_bot_final import build_bot, create_web_app
import test_stabilization as legacy_tests
from test_stabilization import ADMIN, NOW, SECRET, TASK, USER, TelegramMock, fake_request, hook
from test_time_store import prepare
from time_store import Manual


ORIGIN = "https://warehouse.test"
INTENT = {"Origin": ORIGIN, "X-WCC-Intent": "control"}


class ControlCenterTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.backend, self.directory, self.store, self.employee, self.tasks = prepare()
        self.seconds = 1000
        self.panel = ControlCenter(self.store, ORIGIN, "WMS_SKLAD_TEST_bot", 60, time(17),
                                   clock=lambda: self.seconds, now=lambda: NOW)
        self.bot = TelegramMock()
        bot = ExtBot(token="12345:mock", request=self.bot, get_updates_request=TelegramMock())
        cfg = SimpleNamespace(allowed_ids=(ADMIN, USER), admin_ids=(ADMIN,))
        app = build_bot(cfg, self.backend.journal, bot=bot, directory=self.directory, time_store=self.store,
                        panel=self.panel, clock=lambda: NOW)
        await app.initialize()
        self.addAsyncCleanup(app.shutdown)
        web = create_web_app(app, SECRET, panel=self.panel)
        self.webhook = hook(web)
        self.client = TestClient(TestServer(web))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        self.counter = 0

    async def challenge(self):
        response = await self.client.post("/api/v1/panel/login", headers=INTENT)
        self.assertEqual(response.status, 200)
        item = await response.json()
        cookie = response.cookies[CHALLENGE_COOKIE]
        self.assertTrue(cookie["httponly"])
        self.assertTrue(cookie["secure"])
        self.assertEqual(cookie["samesite"], "Strict")
        headers = {**INTENT, "X-WCC-Challenge": item["challenge"], "X-WCC-CSRF": item["csrf"],
                   "Cookie": f"{CHALLENGE_COOKIE}={cookie.value}"}
        return item, headers

    async def authenticated(self):
        item, headers = await self.challenge()
        self.assertTrue(await self.panel.approve(item["challenge"], ADMIN))
        response = await self.client.post("/api/v1/panel/exchange", headers=headers)
        self.assertEqual(response.status, 200)
        cookie = response.cookies[COOKIE]
        self.assertEqual((bool(cookie["secure"]), bool(cookie["httponly"]), cookie["samesite"]),
                         (True, True, "Strict"))
        value = await response.json()
        return {"Cookie": f"{COOKIE}={cookie.value}"}, value["csrf"]

    async def get(self, path, headers):
        response = await self.client.get("/api/v1/" + path, headers=headers)
        return response.status, await response.json()

    async def test_protected_endpoints_and_public_no_store_shell(self):
        for path in ("dashboard", "active-sessions", "panel/session"):
            self.assertEqual((await self.get(path, {}))[0], 401)
        for path in ("/control", "/control/active", "/control/app.css", "/control/app.js"):
            response = await self.client.get(path)
            self.assertEqual(response.status, 200)
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            self.assertIn("frame-ancestors 'none'", response.headers["Content-Security-Policy"])
            self.assertNotIn("12345:mock", await response.text())
        self.assertEqual((await self.client.get("/ready")).status, 200)
        self.assertEqual((await self.client.post("/webhook", json={})).status, 403)

    async def test_login_uses_telegram_private_confirmation_and_is_single_use(self):
        item, headers = await self.challenge()
        cmd = "/start wcc_" + item["challenge"]
        msg = legacy_tests.WebhookTests.message(self, cmd, ADMIN)
        msg["message"]["entities"][0]["length"] = len("/start")
        self.assertEqual((await self.webhook(fake_request(msg))).status, 200)
        markup = self.bot.markup[-1]["inline_keyboard"][0][0]
        self.assertIn(item["code"], self.bot.messages[-1][1])
        message = legacy_tests.WebhookTests.message(self, "", ADMIN)["message"]
        callback = {"update_id": self.counter, "callback_query": {
            "id": "auth", "from": message["from"], "message": message,
            "chat_instance": "private", "data": markup["callback_data"],
        }}
        self.assertEqual((await self.webhook(fake_request(callback))).status, 200)
        first = await self.client.post("/api/v1/panel/exchange", headers=headers)
        self.assertEqual(first.status, 200)
        self.assertEqual((await self.client.post("/api/v1/panel/exchange", headers=headers)).status, 410)
        normal = legacy_tests.WebhookTests.message(self, "/start", USER)
        self.assertEqual((await self.webhook(fake_request(normal))).status, 200)
        self.assertIn("выбери действие", self.bot.messages[-1][1])

    async def test_employee_denied_and_exchange_requires_browser_cookie_csrf_and_origin(self):
        item, headers = await self.challenge()
        self.assertIsNone(await self.panel.prompt(item["challenge"], USER))
        self.assertFalse(await self.panel.approve(item["challenge"], USER))
        path = "/api/v1/panel/exchange"
        self.assertEqual((await self.client.post(path, headers=headers)).status, 202)
        self.assertEqual((await self.client.post(path, headers={**headers, "Origin": "https://other.test"})).status, 403)
        self.assertEqual((await self.client.post(path, headers={**headers, "Cookie": ""})).status, 410)
        self.assertEqual((await self.client.post(path, headers={**headers, "X-WCC-CSRF": "forged"})).status, 403)

    async def test_logout_role_revocation_and_session_expiry(self):
        headers, csrf = await self.authenticated()
        self.assertEqual((await self.get("dashboard", headers))[0], 200)
        logout = "/api/v1/panel/logout"
        self.assertEqual((await self.client.post(logout, headers={**headers, **INTENT})).status, 403)
        self.assertEqual((await self.client.post(logout, headers={**headers, **INTENT, "X-WCC-CSRF": csrf})).status, 200)
        self.assertEqual((await self.get("dashboard", headers))[0], 401)
        headers, _ = await self.authenticated()
        self.seconds += 1801
        self.assertEqual((await self.get("dashboard", headers))[0], 401)
        headers, _ = await self.authenticated()
        users = self.backend.data[self.backend.sheets["Employees"]]
        next(row for row in users if row[2] == str(ADMIN))[4] = "inactive"
        self.directory.generation = object()
        self.assertEqual((await self.get("dashboard", headers))[0], 403)

    async def test_login_rate_and_challenge_expiry(self):
        item, headers = await self.challenge()
        self.seconds += 181
        self.assertFalse(await self.panel.approve(item["challenge"], ADMIN))
        self.assertEqual((await self.client.post("/api/v1/panel/exchange", headers=headers)).status, 410)
        for _ in range(6):
            self.assertEqual((await self.client.post("/api/v1/panel/login", headers=INTENT)).status, 200)
        self.assertEqual((await self.client.post("/api/v1/panel/login", headers=INTENT)).status, 429)

    async def test_totals_filter_and_projection_and_cancellation(self):
        task = self.tasks[TASK].task_id
        lunch = self.tasks["Короткий обед"].task_id
        self.store.manual(USER, self.employee, task, "m", Manual(NOW.date(), 600), NOW)
        self.store.manual(USER, self.employee, lunch, "b", Manual(NOW.date(), 300), NOW)
        self.store.manual(USER, self.employee, task, "y", Manual(NOW.date() - timedelta(days=1), 900), NOW)
        self.backend.data[0].append(["History", str(USER), TASK, "2026-11-25 09:00:00", "09:00:00"])
        closed = self.store.start(USER, task, "closed", NOW - timedelta(seconds=420))
        self.store.finish(USER, closed.session_id, NOW)
        cancelled = self.store.start(USER, task, "cancelled", NOW - timedelta(seconds=500))
        self.store.cancel(ADMIN, cancelled.session_id, "Test", NOW)
        headers, _ = await self.authenticated()
        status, data = await self.get("dashboard", headers)
        self.assertEqual(status, 200)
        self.assertEqual((data["registered"], data["withWork"], data["active"]), (1, 1, 0))
        self.assertEqual((data["workSeconds"], data["lunchSeconds"], data["manual"], data["timer"]), (1020, 300, 2, 1))
        self.assertEqual(data["legacyCount"], 1)
        self.assertEqual(data["categories"], [[TASK, 1020]])
        self.assertEqual(data["employees"][0][1], 1020)
        self.assertEqual((await self.get("dashboard?period=yesterday", headers))[1]["workSeconds"], 900)
        self.assertEqual((await self.get("dashboard?period=custom&from=2026-11-24&to=2026-11-25", headers))[1]["workSeconds"], 1920)
        self.assertEqual((await self.get("dashboard?period=custom&from=2026-11-25&to=2026-11-24", headers))[0], 400)

    async def test_active_filters_cache_invalidation_and_alert_rules(self):
        headers, _ = await self.authenticated()
        self.assertEqual((await self.get("active-sessions", headers))[1]["rows"], [])
        opened = self.store.start(USER, self.tasks[TASK].task_id, "active", NOW - timedelta(hours=2))
        result = (await self.get("active-sessions", headers))[1]
        row = result["rows"][0]
        self.assertEqual(row["startedAt"], opened.started_at)
        self.assertEqual(row["flags"], ["long", "shift"])
        self.assertNotIn("telegram_id", row)
        self.assertEqual((await self.get("active-sessions?employee=not-a-match", headers))[1]["rows"], [])
        self.assertEqual((await self.get("active-sessions?task=not-a-match", headers))[1]["rows"], [])
        self.store.cancel(ADMIN, opened.session_id, "Test", NOW)
        self.assertEqual((await self.get("active-sessions", headers))[1]["rows"], [])

    async def test_cache_is_shared_marks_stale_and_fails_closed_for_roles(self):
        calls = 0
        read = self.panel.data.load
        def count():
            nonlocal calls
            calls += 1
            return read()
        self.panel.data.load = count
        headers, _ = await self.authenticated()
        _, first = await self.get("dashboard", headers)
        self.assertEqual((await self.get("active-sessions", headers))[1]["updatedAt"], first["updatedAt"])
        self.assertEqual(calls, 1)
        # Simulate an outage of the dashboard's range reads while role reads still work.
        def unavailable():
            raise StorageError("fixture")
        self.panel.data.load = unavailable
        self.seconds += 31
        self.assertTrue((await self.get("dashboard", headers))[1]["stale"])
        self.seconds += 301
        self.assertEqual((await self.get("dashboard", headers))[0], 503)
        self.backend.unavailable = True
        self.seconds += 16
        self.assertEqual((await self.get("active-sessions", headers))[0], 503)
