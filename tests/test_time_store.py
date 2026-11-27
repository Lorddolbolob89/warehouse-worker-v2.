from concurrent.futures import ThreadPoolExecutor
from dataclasses import astuple, replace
from datetime import UTC, datetime, time, timedelta
from threading import Barrier
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from telegram.ext import ExtBot

from directory_store import DirectoryError
from sheets_store import HEADERS, SheetsStore, StorageError
from telegram_bot_final import build_bot, create_web_app, timer_alerts_once
import test_directory as directory_tests
from test_stabilization import ADMIN, EMPLOYEE, NOW, SECRET, TASK, USER, TelegramMock, hook
from time_store import Manual, SCHEMA, TimeStore, alert_kinds, local_interval
from work_hours import KYIV, LUNCH


def prepare():
    backend = directory_tests.DirectorySheets()
    backend.data[0].append(HEADERS)
    backend.journal = SheetsStore(backend.journal.make_service, "mock", 0, 480, "Лист1")
    backend.journal.verify = Mock()
    directory = backend.directory()
    directory.prepare((EMPLOYEE,), bootstrap=True)
    employee_id = next(e.employee_id for _, e in directory.snapshot().employees.values() if e.full_name == EMPLOYEE)
    applicant = directory.request_binding("binding", USER, employee_id)
    directory.admin_change("approval", ADMIN, "approve", employee_id, version=applicant.version)
    store = TimeStore(directory)
    store.prepare()
    tasks = {t.task_name: t for _, t in directory.snapshot().tasks.values()}
    return backend, directory, store, employee_id, tasks


class TimeStoreTests(unittest.TestCase):
    def setUp(self):
        self.backend, self.directory, self.store, self.employee_id, self.tasks = prepare()
        self.task = self.tasks[TASK]

    def sheet(self, tab):
        return self.backend.data[self.backend.sheets[tab]]

    def start(self, confirmation="start", now=NOW):
        return self.store.start(USER, self.task.task_id, confirmation, now)

    def finish(self, session, minutes=60, *, fresh_store=False):
        store = TimeStore(self.backend.directory()) if fresh_store else self.store
        return store.finish(USER, session.session_id, NOW + timedelta(minutes=minutes))

    def test_bootstrap_headers_and_legacy_sheet_preserved(self):
        self.store.prepare()
        self.assertEqual(self.sheet("Лист1"), [HEADERS])
        for sheet, columns in SCHEMA.items():
            self.assertEqual(self.sheet(sheet), [list(columns)])

    def test_start_replay_and_only_one_active(self):
        session = self.start()
        self.assertEqual(self.start(), session)
        with self.assertRaises(DirectoryError):
            self.start("another")
        self.assertEqual(self.store.sessions(USER), [session])

    def test_finish_once_and_replay_after_restart(self):
        session = self.start()
        row, fresh = self.finish(session)
        self.assertTrue(fresh)
        self.assertEqual((row.duration_seconds, row.source, row.status), ("3600", "TIMER", "SAVED"))
        self.assertEqual(self.finish(session, 61, fresh_store=True), (row, False))
        self.assertEqual(self.start(), replace(session, status="FINISHED", record_id=row.record_id,
                                               updated_at=row.finished_at))
        self.assertEqual(len(self.sheet("Лист1")), 2)
        self.assertEqual(len(self.sheet("Лист1")[1]), 5)
        self.assertFalse(self.store.sessions(USER))

    def test_restart_keeps_active_session(self):
        session = self.start()
        restarted = TimeStore(self.backend.directory())
        self.assertEqual(restarted.sessions(USER), [session])
        self.assertTrue(restarted.finish(USER, session.session_id, NOW + timedelta(seconds=1))[1])

    def test_concurrent_starts_from_independent_instances(self):
        self.backend.race = Barrier(2)
        def begin(tag):
            try:
                return TimeStore(self.backend.directory()).start(USER, self.task.task_id, tag, NOW)
            except DirectoryError:
                return None
        with ThreadPoolExecutor(2) as pool:
            result = list(pool.map(begin, ["one", "two"]))
        self.assertEqual(sum(bool(s) for s in result), 1)
        self.assertEqual(len(self.sheet("ActiveSessions")), 2)

    def test_concurrent_finishes_return_the_persisted_duration(self):
        session = self.start()
        self.backend.race = Barrier(2)
        with ThreadPoolExecutor(2) as pool:
            def finish_at(minutes):
                return self.finish(session, minutes, fresh_store=True)
            first, second = pool.map(finish_at, (60, 62))
        self.assertEqual(first[0], second[0])
        self.assertEqual(sum([first[1], second[1]]), 1)
        self.assertEqual(len(self.sheet("WorkLogs")), 2)
        self.assertEqual(len(self.sheet("Лист1")), 2)

    def test_response_loss_after_commit(self):
        session = self.start()
        self.backend.fail_after = True
        row, fresh = self.finish(session)
        self.assertEqual(row.duration_seconds, "3600")
        self.assertFalse(fresh)
        self.assertEqual(self.finish(session, 70), (row, False))

    def test_preclose_recovery_restores_projection_once_after_restart(self):
        session = self.start()
        row, _ = self.finish(session)
        self.sheet("ActiveSessions")[1] = list(astuple(session))
        self.sheet("Лист1").pop()
        restarted = TimeStore(self.backend.directory())
        self.assertEqual(restarted.sessions(USER)[0].status, "SYNC_PENDING")
        self.assertEqual(restarted.finish(USER, session.session_id, NOW + timedelta(hours=5)), (row, False))
        self.assertEqual(len(self.sheet("Лист1")), 2)
        self.assertEqual(len(self.sheet("WorkLogs")), 2)
        self.assertFalse(restarted.sessions(USER))

    def test_partial_close_recovery_keeps_existing_projection(self):
        session = self.start()
        row, _ = self.finish(session)
        self.sheet("ActiveSessions")[1] = list(astuple(session))
        self.assertEqual(self.finish(session, 70, fresh_store=True), (row, False))
        self.assertEqual(len(self.sheet("Лист1")), 2)

    def test_unavailable_storage_does_not_confirm_or_close(self):
        session = self.start()
        self.backend.unavailable = True
        with self.assertRaises(StorageError):
            self.finish(session)
        self.backend.unavailable = False
        self.assertEqual(self.store.sessions(USER), [session])
        self.assertEqual(len(self.sheet("WorkLogs")), 1)

    def test_timer_crosses_midnight_and_dst_using_elapsed_utc(self):
        for started, end, date_, seconds in [
            (datetime(2026, 11, 25, 23, 50, tzinfo=KYIV), datetime(2026, 11, 26, 0, 10, tzinfo=KYIV),
             "2026-11-25", "1200"),
            (datetime(2026, 3, 29, 2, 30, tzinfo=KYIV), datetime(2026, 3, 29, 4, 30, tzinfo=KYIV),
             "2026-03-29", "3600"),
            (datetime(2026, 10, 25, 3, 0, tzinfo=KYIV), datetime(2026, 10, 25, 3, 0, tzinfo=KYIV, fold=1),
             "2026-10-25", "3600"),
        ]:
            with self.subTest(date=date_):
                session = self.start(date_, started.astimezone(UTC))
                record, _ = self.store.finish(USER, session.session_id, end)
                self.assertEqual((record.work_date, record.duration_seconds), (date_, seconds))

    def test_manual_interval_rejects_missing_and_ambiguous_local_time(self):
        for day, value in [(datetime(2026, 3, 29).date(), "03:30-04:30"),
                           (datetime(2026, 10, 25).date(), "03:30-04:30")]:
            with self.assertRaises(ValueError):
                local_interval(day, value)
        start, end = local_interval(NOW.date(), "23:50-00:10")
        self.assertEqual((end - start).total_seconds(), 1200)

    def test_deactivated_employee_is_blocked_admin_can_force_finish(self):
        session = self.start()
        employee = self.directory.snapshot().account(USER)
        self.directory.admin_change("inactive", ADMIN, "employee_disable", employee.employee_id,
                                    version=employee.version)
        with self.assertRaises(DirectoryError):
            self.finish(session)
        record, _ = self.store.finish(ADMIN, session.session_id, NOW + timedelta(hours=1),
                                      actual=NOW + timedelta(minutes=17))
        self.assertEqual((record.duration_seconds, record.employee_id), ("1020", self.employee_id))
        self.assertTrue(any(row[3] == "session_force_finish" for row in self.sheet("AuditLog")))

    def test_disabled_process_allows_finishing_snapshot_but_no_new_start(self):
        session = self.start()
        self.directory.admin_change("disabled", ADMIN, "task_disable", self.task.task_id, version=self.task.version)
        self.assertEqual(self.finish(session)[0].task_name, TASK)
        with self.assertRaises(DirectoryError):
            self.start("next")

    def test_admin_cancel_requires_role_and_reason_and_audits(self):
        session = self.start()
        with self.assertRaises(DirectoryError):
            self.store.cancel(USER, session.session_id, "Ошибка", NOW)
        with self.assertRaises(DirectoryError):
            self.store.cancel(ADMIN, session.session_id, " ", NOW)
        result = self.store.cancel(ADMIN, session.session_id, "Ошибка", NOW)
        self.assertEqual(result.status, "CANCELLED")
        self.assertEqual(self.store.cancel(ADMIN, session.session_id, "Повтор", NOW), result)
        self.assertEqual(sum(row[3] == "session_cancel" for row in self.sheet("AuditLog")), 1)
        with self.assertRaises(DirectoryError):
            self.finish(session)

    def test_shift_and_long_alert_claim_once_concurrently_across_restart(self):
        started = NOW.replace(hour=8)
        session = self.start(now=started)
        self.assertEqual(alert_kinds(session, NOW, 480, time(17)), ("long", "shift"))
        self.backend.race = Barrier(2)
        def claim():
            return TimeStore(self.backend.directory()).claim_alert(session.session_id, "shift", ADMIN,
                                                                   NOW, 480, time(17))
        with ThreadPoolExecutor(2) as pool:
            one, two = pool.submit(claim), pool.submit(claim)
            self.assertEqual(sum(bool(f.result()) for f in (one, two)), 1)
        self.assertIsNone(claim())
        self.assertEqual(self.store.sessions(USER), [session])

    def test_manual_retroactive_lunch_overlap_overtime_and_report_union(self):
        day = NOW.date() - timedelta(days=1)
        first, last = local_interval(day, "08:00-16:00")
        def manual(task, key, form):
            return self.store.manual(USER, self.employee_id, self.tasks[task].task_id, key, form, NOW)
        original, _ = manual(TASK, "first", Manual(day, 28800, first, last))
        lunch, _ = manual(LUNCH, "rest", Manual(day, 1800))
        self.assertEqual((lunch.productive, lunch.review_flags), ("false", ""))
        second, _ = manual(TASK, "second", Manual(day, 3600, *local_interval(day, "15:30-16:30"), "Проверка"))
        self.assertEqual(second.review_flags, "overlap,shift")
        self.assertEqual(second.status, "REVIEW")
        self.assertEqual(manual(TASK, "first", Manual(day, 28800, first, last)), (original, False))
        self.sheet("Лист1").append(["История", str(USER), TASK, f"{day} 08:00:00", "00:15:00"])
        rows = self.store.records()
        self.assertEqual(len(rows), 4)
        self.assertEqual(sum(r.duration_seconds or 0 for r in rows if r.productive), 32400)
        self.assertFalse(rows[0].employee_id)

    def test_zero_manual_and_future_manual_and_finish_rejected(self):
        for form in (Manual(NOW.date(), 0), Manual(NOW.date() + timedelta(days=1), 12)):
            with self.assertRaises(DirectoryError):
                self.store.manual(USER, self.employee_id, self.task.task_id, "manual", form, NOW)
        session = self.start()
        with self.assertRaises(DirectoryError):
            self.store.finish(ADMIN, session.session_id, NOW + timedelta(minutes=1),
                              actual=NOW + timedelta(minutes=2))
        with self.assertRaises(DirectoryError):
            self.store.finish(USER, session.session_id, NOW)


class TimerWebhookTests(unittest.IsolatedAsyncioTestCase):
    message = directory_tests.DirectoryWebhookTests.message
    send = directory_tests.DirectoryWebhookTests.send
    picker_draft = directory_tests.DirectoryWebhookTests.picker_draft
    send_picker = directory_tests.DirectoryWebhookTests.send_picker
    callback = directory_tests.DirectoryWebhookTests.callback

    async def asyncSetUp(self):
        self.backend, self.directory, self.store, self.employee_id, self.tasks = prepare()
        self.telegram = TelegramMock()
        bot = ExtBot(token="12345:mock", request=self.telegram, get_updates_request=TelegramMock())
        self.now = NOW
        cfg = SimpleNamespace(allowed_ids=(ADMIN, USER), timer_notifications=True,
                              long_session_minutes=480, shift_end=time(17))
        self.bot = build_bot(cfg, self.backend.journal, bot=bot, clock=lambda: self.now,
                             directory=self.directory, time_store=self.store,
                             picker_url="https://warehouse-test.onrender.com/duration-picker")
        self.webhook = hook(create_web_app(self.bot, SECRET))
        await self.bot.initialize()
        self.addAsyncCleanup(self.bot.shutdown)
        self.counter = 0

    def last_button(self):
        return self.telegram.markup[-1]["inline_keyboard"][0][0]["callback_data"]

    async def test_timer_menu_confirms_then_finishes_and_repeats(self):
        await self.send("/start")
        await self.send("Начать работу")
        await self.callback("w.task." + self.tasks[TASK].task_id, USER)
        confirmation = self.last_button()
        self.assertFalse(self.store.sessions(USER))
        await self.callback(confirmation, USER)
        finish = self.last_button()
        self.assertEqual(len(self.store.sessions(USER)), 1)
        await self.callback(confirmation, USER)
        await self.send("Текущая работа")
        self.assertIn(TASK, self.telegram.messages[-1][1])
        self.now += timedelta(minutes=35)
        await self.callback(finish, USER)
        await self.callback(finish, USER)
        self.assertEqual(len(self.store.records()), 1)
        self.assertIn("Запись уже сохранена", self.telegram.messages[-1][1])
        self.assertFalse(self.store.sessions(USER))

    async def test_two_wheels_manual_retro_entry_and_report_above_24h(self):
        await self.send("Внести время вручную")
        await self.send(TASK)
        await self.send("00:00:00")
        await self.send_picker(self.picker_draft(), 0, 35)
        await self.send("Вчера")
        await self.send("09:00-09:35")
        await self.send("Комментарий")
        await self.send("Сохранить")
        self.assertEqual(self.store.records()[0].duration_seconds, 2100)
        start = self.store.start(USER, self.tasks[TASK].task_id, "day-long", self.now - timedelta(hours=25))
        self.store.finish(USER, start.session_id, self.now)
        await self.send("/myreport")
        self.assertIn("25:35:00", self.telegram.messages[-1][1])

    async def test_admin_search_older_and_force_finish_with_actual_time(self):
        start = NOW - timedelta(days=1)
        self.store.start(USER, self.tasks[TASK].task_id, "yesterday", start)
        await self.send("/admin", ADMIN)
        await self.callback("a.older.0", ADMIN)
        await self.callback(self.last_button(), ADMIN)
        self.assertIn(EMPLOYEE, self.telegram.messages[-1][1])
        await self.callback("a.find.0", ADMIN)
        await self.send("Тестовый", ADMIN)
        selected = self.last_button()
        await self.callback(selected, ADMIN)
        await self.callback(selected.replace(".session.", ".force."), ADMIN)
        await self.send((start + timedelta(minutes=45)).strftime("%Y-%m-%d %H:%M:%S"), ADMIN)
        self.assertEqual(self.store.records()[0].duration_seconds, 2700)

    async def test_shift_alert_is_best_effort_and_not_resent_after_failure(self):
        self.store.start(USER, self.tasks[TASK].task_id, "alarm", NOW.replace(hour=8))
        handlers = self.bot.bot_data["time_handlers"]
        self.telegram.fail_to = ADMIN
        await timer_alerts_once(self.bot.bot, handlers)
        self.telegram.fail_to = None
        await timer_alerts_once(self.bot.bot, handlers)
        self.assertFalse(self.telegram.messages)
        self.assertTrue(self.store.sessions(USER))
