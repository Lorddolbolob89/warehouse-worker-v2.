from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import json
from threading import Barrier, Lock
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock

from googleapiclient.errors import HttpError
from telegram.ext import ExtBot

from directory_store import DirectoryError, DirectoryStore, SCHEMA
from sheets_store import SaveResult, SheetsStore, StorageError, WorkRecord
from telegram_bot_final import build_bot, create_web_app
import test_stabilization as legacy_tests
from test_stabilization import ADMIN, EMPLOYEE, NOW, SECRET, TASK, USER, TelegramMock, fake_request, hook


def response(fn):
    return SimpleNamespace(execute=lambda **_: fn())


class DirectorySheets:
    def __init__(self):
        self.sheets = {"Лист1": 0}
        self.data = {0: []}
        self.ranges = {}
        self.notes = {}
        self.lock = Lock()
        self.race = None
        self.fail_after = False
        self.unavailable = False
        self.service = MagicMock()
        self.service.__enter__.return_value.spreadsheets.return_value = self
        self.journal = SimpleNamespace(spreadsheet_id="mock", make_service=lambda: self.service, verify=Mock())

    def get(self, **kwargs):
        def read():
            with self.lock:
                if self.unavailable:
                    raise TimeoutError()
                if kwargs.get("ranges"):
                    return {"sheets": [{"data": [{"rowData": [
                        {"values": [{"formattedValue": value, "note": self.notes.get((0, index, col), "")}
                                    for col, value in enumerate(row)]}
                        for index, row in enumerate(self.data[0][1:], 1)
                    ]}]}]}
                return {
                    "sheets": [{"properties": {"title": name, "sheetId": sheet}} for name, sheet in self.sheets.items()],
                    "namedRanges": [dict(x) for x in self.ranges.values()],
                }
        return response(read)

    def values(self):
        return self

    def batchGet(self, *, ranges, **kwargs):
        def read():
            with self.lock:
                return {"valueRanges": [
                    {"values": [[row[0]] for row in self.data[self.sheets["AuditLog"]]] if name.startswith("AuditLog!")
                     else deepcopy(self.data[self.sheets[name.split("!")[0]]])}
                    for name in ranges
                ]}
        return response(read)

    def batchUpdate(self, *, body, **kwargs):
        def write():
            with self.lock:
                barrier = self.race
                if barrier and barrier.n_waiting == 1:
                    self.race = None
            if barrier:
                barrier.wait(timeout=5)
            with self.lock:
                sheets, data, ranges, notes = deepcopy((self.sheets, self.data, self.ranges, self.notes))
                for request in body["requests"]:
                    action, update = next(iter(request.items()))
                    if action == "addSheet":
                        props = update["properties"]
                        sheets[props["title"]] = props["sheetId"]
                        data[props["sheetId"]] = []
                    elif action == "addNamedRange":
                        r = update["namedRange"]
                        if r["namedRangeId"] in ranges:
                            raise HttpError(SimpleNamespace(status=400, reason="duplicate"), b"{}")
                        ranges[r["namedRangeId"]] = r
                    else:
                        rows = [[cell["userEnteredValue"]["stringValue"] for cell in row["values"]]
                                for row in update["rows"]]
                        if action == "appendCells":
                            for index, row in enumerate(update["rows"], len(data[update["sheetId"]])):
                                for col, cell in enumerate(row["values"]):
                                    if "note" in cell:
                                        notes[update["sheetId"], index, col] = cell["note"]
                            data[update["sheetId"]].extend(rows)
                        elif action == "updateCells":
                            start = update["start"]
                            data[start["sheetId"]][start["rowIndex"]] = rows[0]
                        else:
                            raise AssertionError(action)
                self.sheets, self.data, self.ranges, self.notes = sheets, data, ranges, notes
                if self.fail_after:
                    self.fail_after = False
                    raise TimeoutError()
        return response(write)

    def directory(self):
        return DirectoryStore(self.journal, (ADMIN, USER, 101), (ADMIN,))


class DirectoryTests(unittest.TestCase):
    def setUp(self):
        self.backend = DirectorySheets()
        self.directory = self.backend.directory()
        self.directory.prepare((EMPLOYEE, "Другой сотрудник"), bootstrap=True)
        self.employee = next(e for _, e in self.directory.snapshot().employees.values() if e.full_name == EMPLOYEE)

    def request(self, user=USER, employee=None, event="request"):
        return self.directory.request_binding(event, user, (employee or self.employee).employee_id)

    def admin(self, action, entity=None, value="", event="admin"):
        return self.directory.admin_change(event, ADMIN, action, entity.employee_id if hasattr(entity, "employee_id")
                                           else entity.task_id if entity else "", value,
                                           entity.version if entity else "")

    def test_initializes_unbound_employees_tasks_and_audit(self):
        state = self.directory.snapshot()
        self.assertTrue(SCHEMA.keys() <= state.ids.keys())
        self.assertFalse(self.employee.telegram_id)
        self.assertEqual(self.employee.status, "pending")
        self.assertTrue(state.admin(ADMIN))
        lunch = next(t for _, t in state.tasks.values() if t.task_name == "Короткий обед")
        self.assertEqual(lunch.include_in_productivity, "false")
        self.assertEqual(len(self.backend.ranges), 2)

    def test_registration_approval_and_reload(self):
        pending = self.request()
        self.assertEqual(pending.status, "pending")
        approved = self.admin("approve", pending)
        self.assertEqual(approved.status, "active")
        self.assertEqual(self.backend.directory().snapshot().account(USER).employee_id, self.employee.employee_id)
        self.assertEqual(approved.approved_by, str(ADMIN))

    def test_rejected_request_releases_binding_and_invalidates_old_buttons(self):
        pending = self.request()
        self.assertFalse(self.admin("reject", pending).telegram_id)
        new = self.request(event="retry")
        self.assertNotEqual(pending.version, new.version)
        with self.assertRaises(DirectoryError):
            self.admin("approve", pending, event="stale")

    def test_existing_account_cannot_select_someone_else_or_reapply(self):
        request = self.request()
        other = next(e for _, e in self.directory.snapshot().employees.values() if e.full_name.startswith("Другой"))
        with self.assertRaises(DirectoryError):
            self.request(employee=other, event="switch")
        self.admin("approve", request)
        with self.assertRaises(DirectoryError):
            self.request(employee=other, event="switch2")
        with self.assertRaises(DirectoryError):
            self.request(user=101, event="other_account")

    def test_reassign_rejects_conflict_and_requires_a_new_approval(self):
        current = self.admin("approve", self.request())
        with self.assertRaises(DirectoryError):
            self.admin("employee_rebind", current, str(ADMIN), event="conflict")
        new = self.admin("employee_rebind", current, "101", event="rebind")
        self.assertIsNone(self.directory.snapshot().account(USER))
        self.assertEqual(new.status, "pending")
        self.assertEqual(new.employee_id, current.employee_id)
        self.assertEqual(self.admin("approve", new, event="reapproval").status, "active")

    def test_admin_checks_role_and_deactivation_preserves_employee(self):
        current = self.admin("approve", self.request())
        with self.assertRaises(DirectoryError):
            self.directory.admin_change("forged", USER, "employee_disable", current.employee_id, version=current.version)
        inactive = self.admin("employee_disable", current, event="disable")
        self.assertEqual(inactive.status, "inactive")
        self.assertEqual(self.directory.snapshot().account(USER).employee_id, self.employee.employee_id)

    def test_repeat_approval_records_one_audit_event(self):
        pending = self.request()
        self.admin("approve", pending, event="approval")
        self.assertIsNone(self.admin("approve", pending, event="approval"))
        with self.assertRaises(DirectoryError):
            self.admin("approve", pending, event="different-click")
        audit = self.backend.data[self.backend.sheets["AuditLog"]]
        self.assertEqual(sum(row[3] == "approve" for row in audit[1:]), 1)

    def test_add_rename_order_and_disable_task_and_audit_entity(self):
        task = self.admin("task_add", value="Перенос | work")
        task = self.admin("task_rename", task, "Перенос коробок", event="rename")
        task = self.admin("task_order", task, "5", event="order")
        task = self.admin("task_disable", task, event="disable")
        self.assertEqual((task.task_name, task.sort_order, task.active), ("Перенос коробок", "5", "false"))
        audit = self.backend.data[self.backend.sheets["AuditLog"]]
        self.assertIn(["admin", str(ADMIN), "task_add", task.task_id], [row[0:1]+row[2:5] for row in audit[1:]])

    def test_conflicting_concurrent_claims_commit_at_most_one_binding(self):
        self.backend.race = Barrier(2)

        def attempt(actor):
            try:
                return self.request(user=actor, event=f"claim-{actor}")
            except DirectoryError:
                return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            entries = list(pool.map(attempt, [USER, 101]))
        self.assertEqual(sum(bool(e) for e in entries), 1)
        self.assertEqual(len(self.backend.ranges), 3)

    def test_lost_reply_is_resolved_by_persistent_audit_id(self):
        self.backend.fail_after = True
        self.assertEqual(self.request().telegram_id, str(USER))
        self.assertIsNone(self.backend.directory().request_binding("request", USER, self.employee.employee_id))

    def test_unavailable_google_api_fails_closed(self):
        self.backend.unavailable = True
        with self.assertRaises(StorageError):
            self.request()


class DirectoryWebhookTests(unittest.IsolatedAsyncioTestCase):
    message = legacy_tests.WebhookTests.message
    send = legacy_tests.WebhookTests.send
    picker_draft = legacy_tests.WebhookTests.picker_draft
    send_picker = legacy_tests.WebhookTests.send_picker

    async def asyncSetUp(self):
        self.backend = DirectorySheets()
        self.directory = self.backend.directory()
        self.directory.prepare((EMPLOYEE,), bootstrap=True)
        self.employee = next(e for _, e in self.directory.snapshot().employees.values() if e.full_name == EMPLOYEE)
        self.telegram = TelegramMock()
        bot = ExtBot(token="12345:mock", request=self.telegram, get_updates_request=TelegramMock())
        cfg = SimpleNamespace(employees=(), admin_ids=(ADMIN,), allowed_ids=(ADMIN, USER, 101))
        self.store = Mock(spec=SheetsStore)
        self.store.save.return_value = SaveResult(review=False)
        self.bot = build_bot(cfg, self.store, bot=bot, clock=lambda: NOW, directory=self.directory,
                             picker_url="https://warehouse-test.onrender.com/duration-picker")
        self.webhook = hook(create_web_app(self.bot, SECRET))
        await self.bot.initialize()
        self.addAsyncCleanup(self.bot.shutdown)
        self.counter = 0

    async def callback(self, data, actor):
        msg = self.message("", actor)
        msg["message"].pop("text")
        item = {"update_id": msg["update_id"], "callback_query": {
            "id": str(msg["update_id"]), "from": msg["message"]["from"],
            "message": msg["message"], "chat_instance": "private", "data": data,
        }}
        self.assertEqual((await self.webhook(fake_request(item))).status, 200)

    async def test_pending_account_cannot_write_and_ordinary_user_cannot_admin(self):
        await self.send("/start")
        await self.callback("r." + self.employee.employee_id, USER)
        await self.send("Внести работу")
        await self.send("15 мин")
        self.store.save.assert_not_called()
        await self.send("/admin")
        self.assertIn("администратору", self.telegram.messages[-1][1])
        owner = self.directory.snapshot().account(USER)
        await self.callback(f"d.approve.{owner.employee_id}.{owner.version}", USER)
        self.assertEqual(self.directory.snapshot().account(USER).status, "pending")

    async def test_after_approval_picker_uses_bound_employee_and_current_task(self):
        await self.callback("r." + self.employee.employee_id, USER)
        applicant = self.directory.snapshot().account(USER)
        await self.callback(f"d.approve.{applicant.employee_id}.{applicant.version}", ADMIN)
        await self.send("/start")
        await self.send("Внести работу")
        await self.send(TASK)
        await self.send_picker(self.picker_draft(), 0, 35)
        draft = self.store.save.call_args.args[0]
        self.assertEqual((draft.employee_id, draft.name, draft.duration), (self.employee.employee_id, EMPLOYEE, "00:35:00"))
        self.assertTrue(draft.task_id)

    async def test_google_failure_blocks_write_even_with_open_dialog(self):
        applicant = self.directory.request_binding("mock1", USER, self.employee.employee_id)
        self.directory.admin_change("mock2", ADMIN, "approve", applicant.employee_id, version=applicant.version)
        await self.send("Внести работу")
        await self.send(TASK)
        self.backend.unavailable = True
        await self.send("45")
        self.store.save.assert_not_called()
        self.assertIn("недоступна", self.telegram.messages[-1][1])

    async def test_report_includes_only_linked_rows_and_separates_breaks(self):
        applicant = self.directory.request_binding("mock1", USER, self.employee.employee_id)
        self.directory.admin_change("mock2", ADMIN, "approve", applicant.employee_id, version=applicant.version)
        self.store.records.return_value = [
            WorkRecord((EMPLOYEE, str(USER), TASK, "2026-11-25 08:00:00", "00:10:00"), self.employee.employee_id, True),
            WorkRecord((EMPLOYEE, str(USER), "Обед", "2026-11-25 09:00:00", "00:15:00"), self.employee.employee_id, False),
            WorkRecord((EMPLOYEE, str(USER), TASK, "2026-11-25 10:00:00", "02:00:00"), "", True),
        ]
        await self.send("/myreport")
        text = self.telegram.messages[-1][1]
        self.assertIn("Дополнительные работы · 0:10:00", text)
        self.assertIn("Перерывы · 0:15:00", text)
        self.assertNotIn("2:00:00", text)
