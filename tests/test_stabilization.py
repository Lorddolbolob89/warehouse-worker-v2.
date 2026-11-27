import asyncio
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
import os
from threading import Event
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
import unittest
from unittest.mock import AsyncMock, MagicMock, Mock, patch

from googleapiclient.errors import HttpError
from telegram.ext import ExtBot
from telegram.request import BaseRequest

from sheets_store import Draft, HEADERS, SaveResult, SheetsStore, StorageError
from telegram_bot_final import (
    STAGING_BOT, STAGING_TITLE, Config, ConfigError,
    build_bot, create_waiting_app, create_web_app, next_reminder, notify, run_staging_polling, run_webhook,
)
from work_hours import KYIV, LUNCH, day_bounds, format_duration, parse_duration, parse_manual_duration, registration_utc, report_bounds

NOW = datetime(2026, 11, 25, 17, 0, 10, tzinfo=KYIV)
EMPLOYEE = "Тестовый сотрудник"
TASK = "Уборка"
USER = 100
ADMIN = 200
SECRET = "test-webhook-secret"
STAGING_SPREADSHEET_ID = "mock-staging-sheet"
TEST_IDENTITY = {"id": 12345, "is_bot": True, "first_name": "WarehouseTest", "username": "warehouse_test_bot"}


class TelegramMock(BaseRequest):
    def __init__(self):
        self.messages = []
        self.markup = []
        self.fail_to = None

    @property
    def read_timeout(self):
        return None

    async def initialize(self):
        pass

    async def shutdown(self):
        pass

    async def do_request(self, url, method, request_data=None, **timeouts):
        operation = url.rsplit("/", 1)[-1]
        if operation == "getMe":
            result = TEST_IDENTITY
        elif operation == "answerCallbackQuery":
            result = True
        elif operation == "sendMessage":
            values = request_data.parameters
            chat_id = values["chat_id"]
            if chat_id == self.fail_to:
                return 403, b'{"ok":false,"error_code":403,"description":"Test rejection"}'
            text = values["text"]
            self.messages.append((chat_id, text))
            self.markup.append(values.get("reply_markup"))
            result = {"message_id": 900, "date": int(NOW.timestamp()),
                      "chat": {"id": chat_id, "type": "private"}, "text": text}
        else:
            raise AssertionError(f"Unexpected Telegram operation {operation}")
        return 200, json.dumps({"ok": True, "result": result}).encode()


def fake_request(update, secret=SECRET):
    headers = {} if secret is None else {"X-Telegram-Bot-Api-Secret-Token": secret}
    return SimpleNamespace(headers=headers, json=AsyncMock(return_value=update))


def hook(app):
    return next(route.handler for route in app.router.routes() if route.method == "POST")


class WebhookTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.telegram = TelegramMock()
        bot = ExtBot(token="12345:mock", request=self.telegram, get_updates_request=TelegramMock())
        cfg = SimpleNamespace(employees=(EMPLOYEE,), admin_ids=(ADMIN,))
        self.store = Mock(spec=SheetsStore)
        self.store.save.return_value = SaveResult(review=False)
        self.bot = build_bot(cfg, self.store, bot=bot, clock=lambda: NOW,
                             picker_url="https://warehouse-test.onrender.com/duration-picker")
        self.app = create_web_app(self.bot, SECRET)
        self.webhook = hook(self.app)
        await self.bot.initialize()
        self.addAsyncCleanup(self.bot.shutdown)
        self.counter = 0

    def message(self, text, user=USER, chat_type="private"):
        self.counter += 1
        item = {"update_id": self.counter, "message": {
            "message_id": self.counter, "date": int(NOW.timestamp()), "text": text,
            "chat": {"id": user, "type": chat_type},
            "from": {"id": user, "first_name": "Tester", "is_bot": False},
        }}
        if text.startswith("/"):
            item["message"]["entities"] = [{"type": "bot_command", "offset": 0, "length": len(text)}]
        return item

    async def send(self, text, user=USER, chat_type="private"):
        response = await self.webhook(fake_request(self.message(text, user, chat_type)))
        self.assertEqual(response.status, 200)

    async def enter_duration(self):
        for text in ("/start", EMPLOYEE, TASK):
            await self.send(text)

    def picker_draft(self):
        button = self.telegram.markup[-1]["keyboard"][0][0]
        self.assertEqual(button["text"], "Часы и минуты")
        return parse_qs(urlsplit(button["web_app"]["url"]).query)["draft"][0]

    async def send_picker(self, draft, hours, minutes):
        update = self.message("")
        update["message"].pop("text")
        update["message"]["web_app_data"] = {
            "data": json.dumps({"draft": draft, "hours": hours, "minutes": minutes}),
            "button_text": "Часы и минуты",
        }
        self.assertEqual((await self.webhook(fake_request(update))).status, 200)

    async def test_manual_scenario_keeps_legacy_five_cells(self):
        await self.enter_duration()
        await self.send("01:30:00")
        draft = self.store.save.call_args.args[0]
        self.assertEqual(draft.cells(), [EMPLOYEE, str(USER), TASK, "2026-11-25 17:00:10", "01:30:00"])
        self.assertEqual([chat for chat, _ in self.telegram.messages], [USER, USER, USER, USER, ADMIN])

    async def test_cancel_clears_draft(self):
        await self.enter_duration()
        await self.send("/cancel")
        await self.send("1;00;00")
        self.store.save.assert_not_called()
        self.assertEqual(self.telegram.messages[-1], (USER, "Операция отменена."))

    async def test_zero_rejected_then_positive_accepted(self):
        await self.enter_duration()
        await self.send("00:00:00")
        self.store.save.assert_not_called()
        await self.send("00:00:01")
        self.store.save.assert_called_once()

    async def test_failure_confirms_nothing_and_retry_uses_original_id(self):
        self.store.save.side_effect = [StorageError(), SaveResult(False)]
        await self.enter_duration()
        await self.send("01:00:00")
        self.assertTrue(self.telegram.messages[-1][1].startswith("Сохранение не подтверждено"))
        self.assertNotIn(ADMIN, [chat for chat, _ in self.telegram.messages])
        await self.send("02:00:00")
        self.assertEqual(self.store.save.call_count, 1)
        await self.send("60")
        first, second = self.store.save.call_args_list
        self.assertIs(first.args[0], second.args[0])
        self.assertTrue(self.telegram.messages[-2][1].startswith("Данные успешно"))

    async def test_duration_buttons_and_bad_input_keep_user_on_duration_step(self):
        await self.enter_duration()
        offered = self.telegram.markup[-1]["keyboard"]
        self.assertEqual(offered[1][1]["text"], "30 мин")
        await self.send("1;99")
        self.store.save.assert_not_called()
        self.assertIn("новым сообщением", self.telegram.messages[-1][1])
        self.assertEqual(self.telegram.markup[-1]["keyboard"], offered)
        await self.send("30 мин")
        self.assertEqual(self.store.save.call_args.args[0].duration, "00:30:00")
        self.assertTrue(self.telegram.markup[-2]["remove_keyboard"])

    async def test_picker_saves_selected_hours_and_minutes(self):
        await self.enter_duration()
        draft = self.picker_draft()
        await self.send_picker(draft, 1, 35)
        saved = self.store.save.call_args.args[0]
        self.assertEqual(saved.duration, "01:35:00")
        self.assertEqual(saved.seconds, 5700)
        await self.send_picker(draft, 1, 35)
        self.store.save.assert_called_once()

    async def test_picker_rejects_stale_and_invalid_selection_without_losing_task(self):
        await self.enter_duration()
        old = self.picker_draft()
        await self.enter_duration()
        current = self.picker_draft()
        self.assertNotEqual(old, current)
        for draft, h, m in ((old, 1, 20), (current, 0, 0), (current, 1, 60), (current, True, 5)):
            await self.send_picker(draft, h, m)
            self.store.save.assert_not_called()
        await self.send_picker(current, 0, 35)
        self.assertEqual(self.store.save.call_args.args[0].duration, "00:35:00")

    async def test_webhook_deduplicates_concurrent_updates(self):
        first = self.message("/start")
        await asyncio.gather(self.webhook(fake_request(first)), self.webhook(fake_request(first)))
        self.assertEqual(len(self.telegram.messages), 1)
        await self.send(EMPLOYEE)
        await self.send(TASK)
        finish = self.message("01:00:00")
        await asyncio.gather(self.webhook(fake_request(finish)), self.webhook(fake_request(finish)))
        self.store.save.assert_called_once()

    async def test_wrong_or_missing_header_does_not_parse_json(self):
        for value in (None, "bad", "не-секрет"):
            with self.subTest(value=value):
                request = fake_request(self.message("/start"), value)
                response = await self.webhook(request)
                self.assertEqual(response.status, 403)
                request.json.assert_not_called()

    async def test_invalid_body(self):
        for data in ({}, [], {"update_id": True}, {"update_id": 0}):
            with self.subTest(data=data):
                self.assertEqual((await self.webhook(fake_request(data))).status, 400)

    async def test_myreport_filters_account_and_formats_totals_above_24h(self):
        self.store.rows.return_value = [
            [EMPLOYEE, str(USER), TASK, "2026-11-20 09:00:00", "15:00:00"],
            [EMPLOYEE, USER, TASK, "2026-11-24 09:00:00", "13:15:00"],
            [EMPLOYEE, "999", TASK, "2026-11-24 09:00:00", "05:00:00"],
            [EMPLOYEE, str(USER), TASK, "2026-11-01 09:00:00", "09:00:00"],
            [EMPLOYEE, str(USER), TASK, "bad", "03:00:00"],
            [EMPLOYEE, str(USER), LUNCH, "2026-11-24 12:00:00", "00:30:00"],
        ]
        await self.send("/myreport")
        text = self.telegram.messages[-1][1]
        self.assertIn("Уборка: 28:15:00", text)
        self.assertIn("Короткий обед: 0:30:00", text)
        self.assertNotIn(EMPLOYEE, text)

    async def test_admin_report_requires_role(self):
        await self.send("/report")
        self.store.rows.assert_not_called()
        self.store.rows.return_value = []
        await self.send("/report", ADMIN)
        self.store.rows.assert_called_once()

    async def test_legacy_name_picker_operates_without_id_mapping(self):
        await self.send("/start", 500)
        await self.send(EMPLOYEE, 500)
        await self.send(TASK, 500)
        await self.send("01:00:00", 500)
        self.assertEqual(self.store.save.call_args.args[0].telegram_id, 500)

    async def test_reports_are_private(self):
        await self.send("/myreport", chat_type="group")
        self.store.rows.assert_not_called()

    async def test_report_storage_error(self):
        self.store.rows.side_effect = StorageError()
        await self.send("/myreport")
        self.assertIn("Не удалось получить отчёт", self.telegram.messages[-1][1])

    async def test_warning_preserves_success(self):
        self.store.save.return_value = SaveResult(True)
        await self.enter_duration()
        await self.send("09:00:00")
        self.assertIn("Запись отмечена для проверки", self.telegram.messages[-2][1])
        self.assertIn("Требуется проверка", self.telegram.messages[-1][1])

    async def test_admin_api_failure_does_not_invalidate_save(self):
        self.telegram.fail_to = ADMIN
        await self.enter_duration()
        await self.send("01:00:00")
        self.assertIn("Данные успешно", self.telegram.messages[-1][1])
        self.store.save.assert_called_once()

    async def test_mocked_notifications_continue_after_telegram_failure(self):
        self.telegram.fail_to = ADMIN
        await notify(self.bot.bot, (ADMIN, USER), "Напоминание")
        self.assertEqual(self.telegram.messages[-1], (USER, "Напоминание"))

    async def test_ping_responds_while_google_request_is_pending(self):
        entered, release = Event(), Event()

        def delayed_save(draft):
            entered.set()
            if not release.wait(3):
                raise AssertionError("Google mock was not released")
            return SaveResult(False)

        self.store.save.side_effect = delayed_save
        await self.enter_duration()
        request = asyncio.create_task(self.send("01:00:00"))
        try:
            self.assertTrue(await asyncio.to_thread(entered.wait, 1))
            handler = next(route.handler for route in self.app.router.routes()
                           if route.method == "GET" and route.resource.canonical == "/ping")
            response = await handler(None)
            self.assertEqual((response.status, response.text), (200, "Bot is running!"))
            self.assertFalse(request.done())
        finally:
            release.set()
            await request

    async def test_staging_ignores_every_command_from_unlisted_users(self):
        app = build_bot(SimpleNamespace(employees=(EMPLOYEE,), admin_ids=(ADMIN,), allowed_ids=(USER, ADMIN)),
                        self.store, bot=self.bot.bot, clock=lambda: NOW)
        async with app:
            webhook = hook(create_web_app(app, SECRET))
            for command in ("/start", "/help", "/myreport", "/report", "/cancel", EMPLOYEE, TASK, "01:00:00"):
                await webhook(fake_request(self.message(command, 999)))
            self.assertEqual(self.telegram.messages, [])
            self.store.rows.assert_not_called()
            self.store.save.assert_not_called()
            await webhook(fake_request(self.message("/start")))
            self.assertEqual(self.telegram.messages[-1][0], USER)

    async def test_polling_checks_get_me_identity_before_updater(self):
        with patch.object(type(self.bot.updater), "start_polling", new_callable=AsyncMock) as start:
            with self.assertRaisesRegex(ConfigError, "WMS_SKLAD_TEST_bot"):
                await run_staging_polling(self.bot)
            start.assert_not_awaited()

    async def test_polling_starts_only_for_test_identity_without_discarding_updates(self):
        bot = ExtBot(token="12345:mock", request=TelegramMock(), get_updates_request=TelegramMock())
        app = build_bot(SimpleNamespace(employees=(EMPLOYEE,), admin_ids=()), self.store, bot=bot)
        with patch.dict(TEST_IDENTITY, {"username": STAGING_BOT}):
            with patch.object(type(app.updater), "start_polling", new_callable=AsyncMock) as start:
                start.side_effect = asyncio.CancelledError
                with self.assertRaises(asyncio.CancelledError):
                    await run_staging_polling(app)
                self.assertFalse(start.await_args.kwargs["drop_pending_updates"])
                self.assertEqual(start.await_args.kwargs["allowed_updates"], ["message"])

    async def test_webhook_staging_rejects_other_identity_before_listening(self):
        cfg = SimpleNamespace(staging=True, webhook_secret=SECRET)
        with patch("telegram_bot_final.web.AppRunner") as runner:
            with self.assertRaisesRegex(ConfigError, "WMS_SKLAD_TEST_bot"):
                await run_webhook(cfg, self.bot)
            runner.return_value.setup.assert_not_called()

    async def test_disabled_staging_has_health_but_no_webhook(self):
        routes = {r.resource.canonical: r.handler for r in create_waiting_app().router.routes()}
        self.assertNotIn("/webhook", routes)
        self.assertEqual((await routes["/ping"](None)).status, 200)
        self.assertEqual((await routes["/ready"](None)).status, 503)


def google_error(code):
    return HttpError(SimpleNamespace(status=code, reason="mock"), b"{}")


class SheetsMock:
    def __init__(self):
        self.receipts = {}
        self.rows = []
        self.failure = None
        self.api = Mock()
        self.api.values.return_value.get.return_value.execute.side_effect = lambda **_: {"values": self.rows}
        self.api.batchUpdate.side_effect = self.batch
        self.api.developerMetadata.return_value.get.side_effect = self.receipt
        self.service = MagicMock()
        self.service.__enter__.return_value.spreadsheets.return_value = self.api

    def receipt(self, *, spreadsheetId, metadataId):
        def execute(**_):
            if metadataId not in self.receipts:
                raise google_error(404)
            return self.receipts[metadataId]
        return SimpleNamespace(execute=execute)

    def batch(self, *, spreadsheetId, body):
        def execute(**_):
            metadata, cells = body["requests"]
            item = metadata["createDeveloperMetadata"]["developerMetadata"]
            key = item["metadataId"]
            if key in self.receipts:
                raise google_error(400)
            if self.failure == "no-commit":
                raise TimeoutError()
            append = cells["appendCells"]
            values = [cell["userEnteredValue"]["stringValue"] for cell in append["rows"][0]["values"]]
            self.receipts[key] = item
            self.rows.append(values)
            if self.failure == "lost-response":
                raise TimeoutError()
        return SimpleNamespace(execute=execute)

    def store(self):
        return SheetsStore(lambda: self.service, "fake-sheet", 0, 480)


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.backend = SheetsMock()
        self.draft = Draft(123, EMPLOYEE, USER, TASK, NOW, "01:30:00", 5400)

    def test_batch_appends_raw_five_columns_and_durable_receipt(self):
        self.assertEqual(self.backend.store().save(self.draft), SaveResult(False))
        expected = [EMPLOYEE, str(USER), TASK, "2026-11-25 17:00:10", "01:30:00"]
        self.assertEqual(self.backend.rows, [expected])
        self.assertEqual(self.backend.receipts[123]["location"], {"sheetId": 0})
        self.assertEqual(self.backend.store().save(self.draft), SaveResult(False, duplicate=True))
        self.assertEqual(self.backend.rows, [expected])

    def test_stage3_write_keeps_five_values_and_links_employee_via_note(self):
        draft = Draft(125, EMPLOYEE, USER, LUNCH, NOW, "00:30:00", 1800, "employee-id", "task-id", False)
        self.backend.store().save(draft)
        self.assertEqual(self.backend.rows, [draft.cells()])
        batch = self.backend.api.batchUpdate.call_args.kwargs["body"]
        row = batch["requests"][1]["appendCells"]["rows"][0]["values"]
        self.assertEqual(len(row), 5)
        self.assertEqual(json.loads(row[0]["note"][4:]),
                         {"employee": "employee-id", "task": "task-id", "productive": False})

    def test_response_loss_after_commit_does_not_duplicate(self):
        self.backend.failure = "lost-response"
        self.assertEqual(self.backend.store().save(self.draft), SaveResult(False, duplicate=True))
        self.assertEqual(len(self.backend.rows), 1)

    def test_failure_without_commit_is_not_success(self):
        self.backend.failure = "no-commit"
        with self.assertRaises(StorageError):
            self.backend.store().save(self.draft)
        self.assertEqual(self.backend.rows, [])

    def test_foreign_metadata_id_is_not_accepted_as_success(self):
        self.backend.receipts[123] = {"metadataKey": "other"}
        with self.assertRaises(StorageError):
            self.backend.store().save(self.draft)
        self.assertEqual(self.backend.rows, [])

    def test_shift_total_excludes_lunch_and_flags_excess(self):
        self.backend.rows = [
            [EMPLOYEE, str(USER), TASK, "2026-11-25 08:00:00", "06:30:00"],
            [EMPLOYEE, str(USER), LUNCH, "2026-11-25 12:00:00", "00:30:00"],
        ]
        self.assertEqual(self.backend.store().save(self.draft), SaveResult(False))
        next_draft = Draft(124, EMPLOYEE, USER, TASK, NOW, "00:00:01", 1)
        self.assertEqual(self.backend.store().save(next_draft), SaveResult(True))
        self.assertEqual(self.backend.receipts[124]["metadataValue"], "r")

    def test_app_validates_tab_identity(self):
        self.backend.api.get.return_value.execute.return_value = {
            "sheets": [{"properties": {"title": "Other", "sheetId": 0}}]
        }
        with self.assertRaises(StorageError):
            self.backend.store().verify()
        self.backend.api.get.return_value.execute.return_value["sheets"][0]["properties"]["title"] = "Sheet1"
        self.backend.store().verify()

    def test_staging_validates_title_timezone_tab_and_headers(self):
        store = SheetsStore(lambda: self.backend.service, STAGING_SPREADSHEET_ID, 0, 480, tab_name="Лист1")
        book = {
            "spreadsheetId": STAGING_SPREADSHEET_ID,
            "properties": {"title": STAGING_TITLE, "timeZone": "Europe/Kiev"},
            "sheets": [{"properties": {"title": "Лист1", "sheetId": 0}}],
        }
        self.backend.api.get.return_value.execute.return_value = book
        self.backend.rows.append(HEADERS)
        store.verify(STAGING_TITLE)
        self.assertEqual(self.backend.api.values.return_value.get.call_args.kwargs["range"], "'Лист1'!A1:E1")
        book["properties"]["timeZone"] = "Etc/GMT"
        with self.assertRaises(StorageError):
            store.verify(STAGING_TITLE)
        book["properties"]["timeZone"] = "Europe/Kyiv"
        self.backend.rows.clear()
        with self.assertRaises(StorageError):
            store.verify(STAGING_TITLE)


class TimeAndConfigTests(unittest.TestCase):
    def test_duration_validation_and_format(self):
        for invalid in ("00:00:00", "24:00:00", "01:60:00", "1:00:00", "12:00:99"):
            with self.subTest(value=invalid):
                self.assertIsNone(parse_duration(invalid))
        self.assertEqual(parse_duration("00:00:01"), 1)
        self.assertEqual(format_duration(99_900), "27:45:00")

    def test_manual_duration_accepts_minutes_units_colons_and_semicolons(self):
        for value in ("90", "90 мин", "90 хв", "1 ч 30 мин", "1год 30хв", "1:30", "1 ; 30", "1:30;00"):
            with self.subTest(value=value):
                self.assertEqual(parse_manual_duration(value), 5400)
        for value in ("", "0", "00;00;00", "1;60", "2:00:60", "1.30", "1440", "24:00", "1 ч 70 мин"):
            with self.subTest(value=value):
                self.assertIsNone(parse_manual_duration(value))
        self.assertEqual(parse_manual_duration("23;59;59"), 86399)
        self.assertIsNone(parse_duration("90"))

    def test_legacy_date_and_dst(self):
        self.assertEqual(registration_utc("2025-05-09 10:01:06"), datetime(2025, 5, 9, 7, 1, 6, tzinfo=UTC))
        with self.assertRaises(ValueError):
            registration_utc("2026-03-29 03:20:00")
        with self.assertRaises(ValueError):
            registration_utc("2026-10-25 03:20:00")
        start, end = day_bounds(datetime(2026, 3, 29).date())
        self.assertEqual(end - start, timedelta(hours=23))

    def test_personal_7_days_and_admin_prior_month(self):
        now = datetime(2026, 11, 1, 15, 20, tzinfo=KYIV)
        start, end, _ = report_bounds(now)
        self.assertEqual(end - start, timedelta(days=7))
        start, end, _ = report_bounds(now, monthly_on_first=True)
        self.assertEqual(start.astimezone(KYIV), datetime(2026, 10, 1, tzinfo=KYIV))
        self.assertEqual(end.astimezone(KYIV), datetime(2026, 11, 1, tzinfo=KYIV))

    def test_reminder_uses_kyiv_workdays_and_handles_weekend_dst(self):
        friday = datetime(2026, 3, 27, 17, 30, tzinfo=KYIV)
        self.assertEqual(next_reminder(friday).astimezone(UTC), datetime(2026, 3, 27, 16, tzinfo=UTC))
        self.assertEqual(next_reminder(friday.replace(hour=18)).astimezone(UTC),
                         datetime(2026, 3, 30, 15, tzinfo=UTC))

    def test_missing_or_invalid_webhook_secret_prevents_start(self):
        with patch.dict(os.environ, {"BOT_TOKEN": "12345:mock"}, clear=True):
            with self.assertRaisesRegex(ConfigError, "TELEGRAM_WEBHOOK_SECRET"):
                Config.from_env()
        with patch.dict(os.environ, {"BOT_TOKEN": "12345:mock", "TELEGRAM_WEBHOOK_SECRET": "a b"}, clear=True):
            with self.assertRaisesRegex(ConfigError, "TELEGRAM_WEBHOOK_SECRET"):
                Config.from_env()

    @patch("telegram_bot_final.STAGING_SPREADSHEET_HASH", sha256(STAGING_SPREADSHEET_ID.encode()).hexdigest())
    def test_staging_rejects_wrong_target_and_unsafe_notification_config(self):
        staging = {
            "BOT_TOKEN": "12345:mock", "GOOGLE_SPREADSHEET_ID": STAGING_SPREADSHEET_ID,
            "ALLOWED_TELEGRAM_IDS": "100", "LEGACY_EMPLOYEES_JSON": '["Тестовый сотрудник"]',
            "GOOGLE_APPLICATION_CREDENTIALS": "test-only-service-account.json",
        }
        for change in (
            {"GOOGLE_SPREADSHEET_ID": "other-document"}, {"ADMIN_IDS": "200"},
            {"ALLOWED_TELEGRAM_IDS": ""}, {"ENABLE_REMINDERS": "1"}, {"REGISTER_WEBHOOK": "1"},
            {"BOT_MODE": "webhook"},
        ):
            with self.subTest(change=change):
                with self.assertRaises(ConfigError):
                    Config.from_env(staging | change, staging=True, transport="polling")
        with patch("telegram_bot_final.Credentials.from_service_account_file") as credentials:
            config = Config.from_env(staging | {"ADMIN_IDS": "100"}, staging=True, transport="polling")
            self.assertEqual((config.mode, config.tab_name, config.allowed_ids), ("polling", "Лист1", (100,)))
            credentials.assert_called_once()

    @patch("telegram_bot_final.STAGING_SPREADSHEET_HASH", sha256(STAGING_SPREADSHEET_ID.encode()).hexdigest())
    def test_staging_webhook_uses_render_origin_with_test_guards(self):
        env = {
            "BOT_TOKEN": "12345:mock", "GOOGLE_SPREADSHEET_ID": STAGING_SPREADSHEET_ID,
            "ALLOWED_TELEGRAM_IDS": "100", "LEGACY_EMPLOYEES_JSON": '["Тестовый сотрудник"]',
            "GOOGLE_APPLICATION_CREDENTIALS": "/etc/secrets/test.json",
            "TELEGRAM_WEBHOOK_SECRET": SECRET, "REGISTER_WEBHOOK": "1",
            "RENDER_EXTERNAL_URL": "https://warehouse-test.onrender.com",
        }
        with patch("telegram_bot_final.Credentials.from_service_account_file"):
            cfg = Config.from_env(env, staging=True)
            self.assertTrue(cfg.staging)
            self.assertTrue(cfg.register_webhook)
            self.assertEqual(cfg.webhook_url, env["RENDER_EXTERNAL_URL"])

    @patch("telegram_bot_final.STAGING_SPREADSHEET_HASH", sha256(STAGING_SPREADSHEET_ID.encode()).hexdigest())
    def test_staging_extra_allowlist_preserves_existing_users_and_admins(self):
        env = {
            "BOT_TOKEN": "12345:mock", "GOOGLE_SPREADSHEET_ID": STAGING_SPREADSHEET_ID,
            "ALLOWED_TELEGRAM_IDS": "100,101", "STAGING_EXTRA_ALLOWED_TELEGRAM_IDS": "101,102",
            "ADMIN_IDS": "100", "LEGACY_EMPLOYEES_JSON": '["Тестовый сотрудник"]',
            "GOOGLE_APPLICATION_CREDENTIALS": "/etc/secrets/test.json",
            "TELEGRAM_WEBHOOK_SECRET": SECRET,
        }
        with patch("telegram_bot_final.Credentials.from_service_account_file"):
            config = Config.from_env(env, staging=True)
            self.assertEqual(config.allowed_ids, (100, 101, 102))
            self.assertEqual(config.admin_ids, (100,))

    @patch("telegram_bot_final.STAGING_SPREADSHEET_HASH", sha256(STAGING_SPREADSHEET_ID.encode()).hexdigest())
    def test_staging_oauth_takes_priority_over_service_account_file(self):
        env = {
            "BOT_TOKEN": "12345:mock", "GOOGLE_SPREADSHEET_ID": STAGING_SPREADSHEET_ID,
            "ALLOWED_TELEGRAM_IDS": "100", "LEGACY_EMPLOYEES_JSON": '["Тестовый сотрудник"]',
            "GOOGLE_APPLICATION_CREDENTIALS": "/etc/secrets/staging-service-account.json",
            "GOOGLE_OAUTH_TOKEN_FILE": "/etc/secrets/staging-oauth-token.json",
            "TELEGRAM_WEBHOOK_SECRET": SECRET,
        }
        with patch("telegram_bot_final.OAuthCredentials.from_authorized_user_file") as oauth:
            with patch("telegram_bot_final.Credentials.from_service_account_file") as service:
                config = Config.from_env(env, staging=True)
                self.assertIs(config.credentials, oauth.return_value)
                service.assert_not_called()
            with self.assertRaisesRegex(ConfigError, "only in staging"):
                Config.from_env(env)
            oauth.return_value.refresh_token = None
            with self.assertRaisesRegex(ConfigError, "refresh token"):
                Config.from_env(env, staging=True)
