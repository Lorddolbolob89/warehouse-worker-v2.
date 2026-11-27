from dataclasses import astuple, dataclass, replace
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
import json
import re

from directory_store import DirectoryError, append, cells, update
from sheets_store import StorageError, TRANSPORT_ERRORS, WorkRecord
from work_hours import KYIV, format_duration, parse_duration, registration_utc


@dataclass(frozen=True)
class Session:
    session_id: str
    employee_id: str
    telegram_id: str
    employee_name: str
    task_id: str
    task_name: str
    started_at: str
    status: str
    created_at: str
    updated_at: str
    productive: str
    record_id: str = ""
    comment: str = ""


@dataclass(frozen=True)
class WorkLog:
    record_id: str
    employee_id: str
    telegram_id: str
    employee_name: str
    task_id: str
    task_name: str
    work_date: str
    started_at: str
    finished_at: str
    duration_seconds: str
    source: str
    status: str
    comment: str
    created_at: str
    updated_at: str
    productive: str
    review_flags: str = ""

    def report_record(self):
        clock = (instant(self.started_at).astimezone(KYIV).strftime("%H:%M:%S")
                 if self.started_at else "00:00:00")
        row = (self.employee_name, self.telegram_id, self.task_name, f"{self.work_date} {clock}",
               format_duration(int(self.duration_seconds)).zfill(8))
        return WorkRecord(row, self.employee_id, self.productive == "true", self.record_id,
                          self.work_date, int(self.duration_seconds), self.source, self.started_at)


SCHEMA = {"ActiveSessions": tuple(Session.__dataclass_fields__), "WorkLogs": tuple(WorkLog.__dataclass_fields__)}


@dataclass(frozen=True)
class Manual:
    work_date: date
    seconds: int
    start: datetime | None = None
    end: datetime | None = None
    comment: str = ""


def instant(value):
    parsed = datetime.fromisoformat(value)
    if parsed.utcoffset() is None:
        raise ValueError("UTC offset required")
    return parsed.astimezone(UTC)


def stamp(value):
    if value.utcoffset() is None:
        raise ValueError("UTC offset required")
    return value.astimezone(UTC).isoformat()


def local_interval(day, value):
    match = re.fullmatch(r"([0-2][0-9]:[0-5][0-9])\s*(?:-|\s)\s*([0-2][0-9]:[0-5][0-9])", value)
    if not match:
        raise ValueError("Expected HH:MM-HH:MM")
    first, last = match.groups()
    if first == last:
        raise ValueError("An interval must have positive duration")
    end_day = day + timedelta(days=last < first)
    return registration_utc(f"{day} {first}:00"), registration_utc(f"{end_day} {last}:00")


def stable_id(*parts):
    return sha256(":".join(map(str, parts)).encode()).hexdigest()[:32]


def alert_kinds(session, now, long_minutes, shift_end):
    started = instant(session.started_at)
    if now <= started:
        return ()
    local_start, local_now = started.astimezone(KYIV), now.astimezone(KYIV)
    result = []
    if long_minutes and now.astimezone(UTC) - started >= timedelta(minutes=long_minutes):
        result.append("long")
    if (shift_end and (local_now.date() > local_start.date()
                       or (local_now.time() >= shift_end and local_start.time() < shift_end))):
        result.append("shift")
    return tuple(result)


class TimeStore:
    def __init__(self, directory):
        self.directory = directory
        self.journal = directory.journal

    def prepare(self):
        self.journal.verify("Warehouse_Worker_Test")

        def change(state, api):
            if SCHEMA.keys() & state.ids.keys():
                self._read(api, state)
                return [], None
            first = max(state.ids.values()) + 1
            requests = []
            for sheet_id, (name, columns) in enumerate(SCHEMA.items(), first):
                requests.extend([
                    {"addSheet": {"properties": {"title": name, "sheetId": sheet_id,
                                                 "gridProperties": {"frozenRowCount": 1}}}},
                    append(sheet_id, [columns]),
                ])
            return requests, (None, {}, {"sheets": list(SCHEMA)})

        try:
            self._write("bootstrap-time-v1", "", "bootstrap_time", "-", change)
        except StorageError:
            # Initialization might have committed despite a transport failure.
            def verify(api, state):
                if "time:bootstrap-time-v1" not in state.events:
                    raise StorageError("Time initialization could not be confirmed")
                self._read(api, state)
            self._reader(verify)

    def _read(self, api, state, *, logs=True):
        if not SCHEMA.keys() <= state.ids.keys():
            raise StorageError("Time sheets are missing")
        names = ["ActiveSessions", "WorkLogs"] if logs else ["ActiveSessions"]
        result = api.values().batchGet(
            spreadsheetId=self.directory.spreadsheet_id,
            ranges=[f"{name}!A:{chr(64 + len(SCHEMA[name]))}" for name in names],
            valueRenderOption="FORMATTED_VALUE",
        ).execute(num_retries=0)
        data = [part.get("values", []) for part in result.get("valueRanges", [])]
        if len(data) != len(names) or any(not rows or tuple(rows[0]) != SCHEMA[name]
                                         for name, rows in zip(names, data)):
            raise StorageError("Time sheet headers do not match")
        sessions = self.directory._parse(data[0], Session)
        open_ids = [s.employee_id for _, s in sessions.values() if s.status == "ACTIVE"]
        if len(open_ids) != len(set(open_ids)):
            raise StorageError("Multiple active sessions for the same employee")
        return sessions, self.directory._parse(data[1], WorkLog) if logs else {}

    def _write(self, event, actor, action, entity, change, **options):
        return self.directory._transact("time:" + event, str(actor), action, entity, change,
                                        with_api=True, **options)

    @staticmethod
    def account(state, actor, *, admin=False):
        person = state.admin(actor) if admin else state.account(actor)
        if not person or person.status != "active":
            raise DirectoryError("Действие доступно только с активным профилем.")
        return person

    def _reader(self, read):
        try:
            with self.directory.make_service() as service:
                api = service.spreadsheets()
                return read(api, self.directory._snapshot(api))
        except TRANSPORT_ERRORS:
            raise StorageError("Cannot read time sheets") from None

    def sessions(self, actor=None, *, admin=False):
        def read(api, state):
            person = self.account(state, actor, admin=admin) if actor is not None else None
            active, logs = self._read(api, state)
            return [s for s in self._active(active, logs) if admin or not person or s.employee_id == person.employee_id]
        return self._reader(read)

    @staticmethod
    def _active(sessions, logs):
        return sorted(
            (replace(s, status="SYNC_PENDING") if stable_id("finish", s.session_id) in logs else s
             for _, s in sessions.values() if s.status == "ACTIVE"),
            key=lambda s: instant(s.started_at),
        )

    def panel_snapshot(self):
        def read(api, state):
            legacy = self.journal._records(api)
            sessions, logs = self._read(api, state)
            return (
                tuple(e for _, e in state.employees.values()),
                self._active(sessions, logs),
                tuple(l for _, l in logs.values()),
                sum(not r.record_id for r in legacy),
            )
        return self._reader(read)

    def records(self):
        def read(api, state):
            legacy = self.journal._records(api)
            _, logs = self._read(api, state)
            return [*(r for r in legacy if not r.record_id), *(r.report_record() for _, r in logs.values())]
        return self._reader(read)

    def start(self, actor, task_id, confirmation, now, *, employee_id=None):
        ident = stable_id("start", actor, confirmation)
        when = stamp(now)

        def change(state, api):
            employee = self.account(state, actor)
            if employee_id is not None and employee.employee_id != employee_id:
                raise DirectoryError("Привязка изменилась. Введи /start.")
            sessions, _ = self._read(api, state, logs=False)
            if ident in sessions:
                original = sessions[ident][1]
                if original.employee_id != employee.employee_id:
                    raise DirectoryError("Подтверждение устарело. Выбери процесс заново.")
                return [], original
            if any(s.status == "ACTIVE" and s.employee_id == employee.employee_id for _, s in sessions.values()):
                raise DirectoryError("У тебя уже есть активная работа. Сначала заверши её.")
            task = state.tasks.get(task_id)
            if not task or task[1].active != "true":
                raise DirectoryError("Процесс отключён. Выбери другой.")
            task = task[1]
            session = Session(ident, employee.employee_id, str(actor), employee.full_name, task_id, task.task_name,
                              when, "ACTIVE", when, when, task.include_in_productivity)
            return [append(state.ids["ActiveSessions"], [astuple(session)])], (
                session, {}, {"status": session.status, "started_at": when},
            )

        return self._write(ident, actor, "session_start", ident, change,
                           confirmed_after_error=self._committed_session)

    def _committed_session(self, api, state, session):
        sessions, _ = self._read(api, state, logs=False)
        actual = sessions.get(session.session_id)
        if not actual:
            raise StorageError("Cannot confirm committed session")
        return actual[1]

    def _committed_work(self, api, state, result):
        sessions, logs = self._read(api, state)
        actual = logs.get(result[0].record_id)
        if not actual:
            raise StorageError("Cannot confirm committed work")
        if actual[1].source == "TIMER":
            if not any(s.status == "FINISHED" and s.record_id == actual[1].record_id
                       for _, s in sessions.values()):
                raise StorageError("Cannot confirm timer closure")
        return actual[1], False

    def _flags(self, draft, logs, legacy):
        total = int(draft.duration_seconds)
        flags = []
        for _, entry in logs.values():
            if entry.employee_id != draft.employee_id:
                continue
            if entry.work_date == draft.work_date and entry.productive == "true":
                total += int(entry.duration_seconds)
            if (draft.started_at and entry.started_at and instant(draft.started_at) < instant(entry.finished_at)
                    and instant(entry.started_at) < instant(draft.finished_at)):
                flags.append("overlap")
        for entry in legacy:
            if (not entry.record_id and entry.employee_id == draft.employee_id and entry.productive
                    and entry.cells[3][:10] == draft.work_date):
                total += parse_duration(entry.cells[4]) or 0
        if draft.productive == "true" and total > self.journal.shift_minutes * 60:
            flags.append("shift")
        return ",".join(dict.fromkeys(flags))

    def _projection(self, record):
        values = cells(record.report_record().cells)
        values["values"][0]["note"] = "ww3:" + json.dumps({
            "employee": record.employee_id, "task": record.task_id,
            "productive": record.productive == "true", "record_id": record.record_id,
        }, separators=(",", ":"))
        return {"appendCells": {"sheetId": self.journal.tab_id, "rows": [values],
                                "fields": "userEnteredValue,note"}}

    def _new_log(self, state, api, draft, logs):
        legacy = self.journal._records(api)
        flags = self._flags(draft, logs, legacy)
        row = replace(draft, review_flags=flags, status="REVIEW" if flags else "SAVED")
        return [append(state.ids["WorkLogs"], [astuple(row)]), self._projection(row)], row

    def finish(self, actor, session_id, now, *, actual=None):
        ident = stable_id("finish", session_id)
        when = stamp(now)
        end = actual if actual is not None else now

        def change(state, api):
            person = self.account(state, actor, admin=actual is not None)
            sessions, logs = self._read(api, state)
            if session_id not in sessions:
                raise DirectoryError("Работа не найдена.")
            index, session = sessions[session_id]
            if actual is None and session.employee_id != person.employee_id:
                raise DirectoryError("Эта работа принадлежит другому сотруднику.")
            if session.status == "CANCELLED":
                raise DirectoryError("Эта работа отменена администратором.")
            existing = logs.get(ident)
            if session.status not in {"ACTIVE", "FINISHED"} or (session.status == "FINISHED" and not existing):
                raise StorageError("Finished session has no canonical work log")
            started = instant(session.started_at)
            if existing:
                # A previously persisted log takes precedence over a newly supplied finish time.
                row = existing[1]
                if row.employee_id != session.employee_id or row.started_at != session.started_at:
                    raise StorageError("Timer log does not match the active session")
                legacy = self.journal._records(api)
                copies = sum(r.record_id == ident for r in legacy)
                if copies > 1:
                    raise StorageError("Compatibility projection is duplicated")
                requests = [] if copies else [self._projection(row)]
                if session.status == "FINISHED" and not requests:
                    return [], (row, False)
            else:
                if end.astimezone(UTC) > now.astimezone(UTC) or end.astimezone(UTC) <= started:
                    raise DirectoryError("Окончание должно быть позже начала и не позже текущего времени.")
                seconds = int((end.astimezone(UTC) - started).total_seconds())
                if not seconds:
                    raise DirectoryError("Длительность меньше секунды. Повтори завершение чуть позже.")
                draft = WorkLog(ident, session.employee_id, session.telegram_id, session.employee_name,
                                session.task_id, session.task_name, str(started.astimezone(KYIV).date()),
                                session.started_at, stamp(end), str(seconds), "TIMER", "", "", when, when,
                                session.productive)
                requests, row = self._new_log(state, api, draft, logs)
            closed = replace(session, status="FINISHED", record_id=ident, updated_at=when)
            if session.status != "FINISHED":
                requests.append(update(state.ids["ActiveSessions"], index, astuple(closed)))
            return requests, ((row, existing is None), {"status": session.status}, {
                "status": "FINISHED", "session_id": session_id, "finished_at": row.finished_at, "record_id": ident,
            })

        return self._write("close:" + ident, actor, "session_force_finish" if actual is not None else "session_finish",
                           session_id, change, repair_event="time:repair:" + ident,
                           confirmed_after_error=self._committed_work)

    def cancel(self, actor, session_id, reason, now):
        reason = reason.strip()
        if not 1 <= len(reason) <= 320:
            raise DirectoryError("Укажи причину отмены длиной от 1 до 320 символов.")
        when = stamp(now)

        def change(state, api):
            self.account(state, actor, admin=True)
            sessions, logs = self._read(api, state)
            if session_id not in sessions:
                raise DirectoryError("Работа не найдена.")
            index, item = sessions[session_id]
            if item.status == "CANCELLED":
                return [], item
            if item.status != "ACTIVE" or stable_id("finish", session_id) in logs:
                raise DirectoryError("Работа уже сохранена. Обнови список активных работ.")
            cancelled = replace(item, status="CANCELLED", comment=reason, updated_at=when)
            return [update(state.ids["ActiveSessions"], index, astuple(cancelled))], (
                cancelled, {"status": "ACTIVE"}, {"status": "CANCELLED", "reason": reason},
            )

        return self._write("cancel:" + session_id, actor, "session_cancel", session_id, change,
                           confirmed_after_error=self._committed_session)

    def manual(self, actor, employee_id, task_id, confirmation, form, now):
        when = stamp(now)
        ident = stable_id("manual", actor, confirmation)
        if not (0 < form.seconds < 86400 and form.work_date <= now.astimezone(KYIV).date()
                and len(form.comment) <= 320):
            raise DirectoryError("Проверь дату работы, длительность и комментарий.")
        if ((form.start is None) != (form.end is None)
                or (form.start is not None and (form.start.astimezone(KYIV).date() != form.work_date
                    or form.end.astimezone(UTC) > now.astimezone(UTC)
                    or (form.end.astimezone(UTC) - form.start.astimezone(UTC)).total_seconds() != form.seconds))):
            raise DirectoryError("Интервал должен соответствовать длительности и уже завершиться.")

        def change(state, api):
            employee = self.account(state, actor)
            if employee.employee_id != employee_id:
                raise DirectoryError("Привязка изменена. Введи /start.")
            _, logs = self._read(api, state)
            if ident in logs:
                return [], (logs[ident][1], False)
            task = state.tasks.get(task_id)
            if not task or task[1].active != "true":
                raise DirectoryError("Процесс отключён. Выбери другой.")
            t = task[1]
            draft = WorkLog(ident, employee_id, str(actor), employee.full_name, task_id, t.task_name,
                            str(form.work_date), stamp(form.start) if form.start else "",
                            stamp(form.end) if form.end else "", str(form.seconds), "MANUAL", "", form.comment,
                            when, when, t.include_in_productivity)
            requests, row = self._new_log(state, api, draft, logs)
            return requests, ((row, True), {}, {"status": row.status, "record_id": ident, "date": row.work_date})

        return self._write(ident, actor, "work_manual", ident, change, confirmed_after_error=self._committed_work)

    def claim_alert(self, session_id, kind, target, now, long_minutes, shift_end):
        event = f"alert:{session_id}:{kind}:{target}"

        def change(state, api):
            if "time:" + event in state.events:
                return [], None
            sessions, logs = self._read(api, state)
            row = sessions.get(session_id)
            if (not row or row[1].status != "ACTIVE" or not state.admin(target)
                    or str(target) not in self.directory.allowed_ids
                    or stable_id("finish", session_id) in logs
                    or kind not in alert_kinds(row[1], now, long_minutes, shift_end)):
                return [], None
            return [], (row[1], {}, {"kind": kind, "target": str(target)})

        return self._write(event, "", "session_alert_claimed", session_id, change, audit_only=True,
                           confirmed_after_error=lambda *_: None)
