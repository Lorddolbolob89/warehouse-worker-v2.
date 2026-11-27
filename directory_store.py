from dataclasses import astuple, dataclass, replace
from datetime import UTC, datetime
from hashlib import sha256
import json
import re
from uuid import uuid4

from sheets_store import StorageError, TRANSPORT_ERRORS
from work_hours import LUNCH

SCHEMA = {
    "Employees": ("employee_id", "full_name", "telegram_id", "role", "status",
                  "created_at", "approved_at", "approved_by", "updated_at"),
    "Tasks": ("task_id", "task_name", "active", "sort_order", "category", "include_in_productivity", "updated_at"),
    "AuditLog": ("event_id", "timestamp", "admin_id", "action", "entity_id", "old_value", "new_value"),
}
REVISION_PREFIX = "WWDirectoryRevision_"
SEED_TASKS = ("Уборка", "Загрузка/Выгрузка машины", "Загрузка машины", "Выгрузка машины",
              "Доставка", "Стикеровка", "Работа без ТСД", LUNCH)


class DirectoryError(Exception):
    """A rejected directory operation with a user-safe explanation."""


@dataclass(frozen=True)
class Employee:
    employee_id: str
    full_name: str
    telegram_id: str
    role: str
    status: str
    created_at: str
    approved_at: str
    approved_by: str
    updated_at: str

    @property
    def version(self):
        key = f"{self.employee_id}:{self.telegram_id}:{self.updated_at}"
        return sha256(key.encode()).hexdigest()[:12]


@dataclass(frozen=True)
class Task:
    task_id: str
    task_name: str
    active: str
    sort_order: str
    category: str
    include_in_productivity: str
    updated_at: str

    @property
    def version(self):
        return sha256(self.updated_at.encode()).hexdigest()[:12]


@dataclass
class Snapshot:
    ids: dict
    revision: str
    employees: dict
    tasks: dict
    events: set

    def account(self, telegram_id):
        return next((item for _, item in self.employees.values() if item.telegram_id == str(telegram_id)), None)

    def admin(self, telegram_id):
        user = self.account(telegram_id)
        return user if user and user.status == "active" and user.role == "admin" else None


def timestamp():
    return datetime.now(UTC).isoformat(timespec="microseconds")


def cells(values):
    return {"values": [{"userEnteredValue": {"stringValue": str(v)}} for v in values]}


def append(sheet, rows):
    return {"appendCells": {"sheetId": sheet, "rows": [cells(row) for row in rows],
                            "fields": "userEnteredValue"}}


def update(sheet, index, values):
    return {"updateCells": {"start": {"sheetId": sheet, "rowIndex": index, "columnIndex": 0},
                            "rows": [cells(values)], "fields": "userEnteredValue"}}


def revision_request(sheet, ident):
    return {"addNamedRange": {"namedRange": {
        "namedRangeId": ident, "name": REVISION_PREFIX + ident,
        "range": {"sheetId": sheet, "startRowIndex": 0, "endRowIndex": 1,
                  "startColumnIndex": 0, "endColumnIndex": 1},
    }}}


def next_revision(previous):
    return f"rev{int(previous[3:]) + 1:08d}"


def safe_name(value):
    value = " ".join(value.split())
    if not value or len(value) > 80 or value.startswith("/"):
        raise DirectoryError("Введи название от 1 до 80 символов.")
    return value


class DirectoryStore:
    def __init__(self, journal, allowed_ids, admin_ids):
        self.journal = journal
        self.make_service = journal.make_service
        self.spreadsheet_id = journal.spreadsheet_id
        self.allowed_ids = frozenset(map(str, allowed_ids))
        self.admin_ids = tuple(map(str, admin_ids))
        self.generation = object()

    def _meta(self, api):
        result = api.get(
            spreadsheetId=self.spreadsheet_id,
            fields="sheets.properties(sheetId,title),namedRanges(namedRangeId,name)",
        ).execute(num_retries=0)
        ids = {x["properties"]["title"]: x["properties"]["sheetId"] for x in result.get("sheets", [])}
        versions = [x["namedRangeId"] for x in result.get("namedRanges", [])
                    if x["name"].startswith(REVISION_PREFIX)]
        if any(not re.fullmatch(r"rev[0-9]{8}", ident) for ident in versions):
            raise StorageError("Directory version is inconsistent")
        return ids, max(versions, default=None)

    def _batch(self, api, requests):
        try:
            api.batchUpdate(spreadsheetId=self.spreadsheet_id, body={"requests": requests}).execute(num_retries=0)
        finally:
            # A timed-out mutation might still have been committed by Sheets.
            self.generation = object()

    def panel_admins(self):
        try:
            with self.make_service() as service:
                rows = service.spreadsheets().values().batchGet(
                    spreadsheetId=self.spreadsheet_id, ranges=["Employees!A:I"], valueRenderOption="FORMATTED_VALUE",
                ).execute(num_retries=0)["valueRanges"][0].get("values", [])
        except (KeyError, IndexError, *TRANSPORT_ERRORS):
            raise StorageError("Cannot verify panel access") from None
        if not rows or tuple(rows[0]) != SCHEMA["Employees"]:
            raise StorageError("Employee headers do not match")
        employees = [e for _, e in self._parse(rows, Employee).values() if e.telegram_id]
        if len({e.telegram_id for e in employees}) != len(employees):
            raise StorageError("Employee Telegram bindings are not unique")
        return {e.telegram_id: e.employee_id for e in employees
                if e.status == "active" and e.role == "admin" and e.telegram_id in self.allowed_ids}

    def _snapshot(self, api, meta=None):
        ids, revision = meta or self._meta(api)
        if not revision or not SCHEMA.keys() <= ids.keys():
            raise StorageError("Stage 3 directory is not initialized")
        data = api.values().batchGet(
            spreadsheetId=self.spreadsheet_id,
            ranges=["Employees!A:I", "Tasks!A:G", "AuditLog!A:A"],
            valueRenderOption="FORMATTED_VALUE",
        ).execute(num_retries=0)
        values = [part.get("values", []) for part in data.get("valueRanges", [])]
        expected = [list(SCHEMA["Employees"]), list(SCHEMA["Tasks"]), ["event_id"]]
        if len(values) != 3 or any(not rows or rows[0] != head for rows, head in zip(values, expected)):
            raise StorageError("Directory headers do not match")
        employees = self._parse(values[0], Employee)
        tasks = self._parse(values[1], Task)
        accounts = [e.telegram_id for _, e in employees.values() if e.telegram_id]
        if len(accounts) != len(set(accounts)):
            raise StorageError("Employee Telegram bindings are not unique")
        return Snapshot(ids, revision, employees, tasks, {str(row[0]) for row in values[2][1:] if row})

    @staticmethod
    def _parse(rows, record_type):
        result = {}
        width = len(rows[0])
        for index, row in enumerate(rows[1:], start=1):
            if not row:
                continue
            if not row[0] or row[0] in result or len(row) > width:
                raise StorageError("Directory identifiers are not unique")
            result[row[0]] = index, record_type(*map(str, [*row, *([""] * (width - len(row)))]))
        return result

    def snapshot(self):
        try:
            with self.make_service() as service:
                return self._snapshot(service.spreadsheets())
        except TRANSPORT_ERRORS:
            raise StorageError("Cannot read directory") from None

    def prepare(self, roster, *, bootstrap=False):
        self.journal.verify("Warehouse_Worker_Test")
        if bootstrap and (not self.admin_ids or not set(self.admin_ids) <= self.allowed_ids):
            raise StorageError("Set staging ADMIN_IDS from ALLOWED_TELEGRAM_IDS")
        try:
            with self.make_service() as service:
                api = service.spreadsheets()
                ids, version = self._meta(api)
                if not version:
                    if SCHEMA.keys() & ids.keys():
                        raise StorageError("Directory sheets exist without an initialization marker")
                    # Explicit IDs and one marker make creation of all three sheets atomic.
                    first_id = max(ids.values(), default=0) + 1
                    new_ids = {name: first_id + i for i, name in enumerate(SCHEMA)}
                    requests = [
                        {"addSheet": {"properties": {"title": name, "sheetId": sheet,
                                                     "gridProperties": {"frozenRowCount": 1}}}}
                        for name, sheet in new_ids.items()
                    ]
                    now = timestamp()
                    people = [Employee(uuid4().hex, name, "", "employee", "pending", now, "", "", now)
                              for name in roster]
                    tasks = [Task(uuid4().hex, name, "true", str(i * 10), "break" if name == LUNCH else "work",
                                  "false" if name == LUNCH else "true", now)
                             for i, name in enumerate(SEED_TASKS, start=1)]
                    requests.extend([
                        append(new_ids["Employees"], [SCHEMA["Employees"], *(astuple(e) for e in people)]),
                        append(new_ids["Tasks"], [SCHEMA["Tasks"], *(astuple(t) for t in tasks)]),
                        append(new_ids["AuditLog"], [SCHEMA["AuditLog"]]),
                        revision_request(new_ids["AuditLog"], "rev00000000"),
                    ])
                    try:
                        self._batch(api, requests)
                    except TRANSPORT_ERRORS:
                        if not self._meta(api)[1]:
                            raise
                self._snapshot(api)
        except TRANSPORT_ERRORS:
            raise StorageError("Cannot initialize stage 3 directory") from None
        if bootstrap:
            self._bootstrap_admins()
            if not any(e.role == "admin" and e.status == "active" and e.telegram_id in self.allowed_ids
                       for _, e in self.snapshot().employees.values()):
                raise StorageError("No active administrator in the staging allowlist")

    def _bootstrap_admins(self):
        def change(state):
            if any(e.status == "active" and e.role == "admin" for _, e in state.employees.values()):
                return [], None
            if any(state.account(i) for i in self.admin_ids):
                raise StorageError("An initial administrator ID is already assigned")
            now = timestamp()
            admins = [Employee(uuid4().hex, f"Администратор {n}", ident, "admin", "active",
                               now, now, "bootstrap", now) for n, ident in enumerate(self.admin_ids, 1)]
            return [append(state.ids["Employees"], [astuple(e) for e in admins])], None

        self._transact("bootstrap", "", "bootstrap_admins", "-", change)

    def _transact(self, event, actor, action, entity, change, *, with_api=False, audit_only=False,
                  repair_event=None, confirmed_after_error=None):
        try:
            with self.make_service() as service:
                api = service.spreadsheets()
                for _ in range(4):
                    state = self._snapshot(api)
                    if event in state.events and not with_api:
                        return None
                    requests, outcome = change(state, api) if with_api else change(state)
                    if not requests and (not audit_only or outcome is None):
                        return outcome
                    receipt = repair_event if event in state.events and repair_event else event
                    if receipt in state.events:
                        raise StorageError("Committed event needs reconciliation")
                    item, old, new = outcome if outcome is not None else (None, {}, {"role": "admin"})
                    entity_id = (getattr(item, "session_id", None) or getattr(item, "record_id", None)
                                 or getattr(item, "employee_id", None) or getattr(item, "task_id", None) or entity)
                    audit = (receipt, timestamp(), actor, action, entity_id,
                             json.dumps(old, ensure_ascii=False), json.dumps(new, ensure_ascii=False))
                    # An existing ID rejects the entire batch, including a request
                    # based on an older version than the immediately prior write.
                    operations = [
                        revision_request(state.ids["AuditLog"], next_revision(state.revision)),
                        *requests,
                        append(state.ids["AuditLog"], [audit]),
                    ]
                    try:
                        self._batch(api, operations)
                        return outcome[0] if outcome is not None else None
                    except TRANSPORT_ERRORS:
                        refreshed = self._snapshot(api)
                        if receipt in refreshed.events:
                            item = outcome[0] if outcome is not None else None
                            return confirmed_after_error(api, refreshed, item) if confirmed_after_error else item
                        if refreshed.revision == state.revision:
                            raise
                raise DirectoryError("Справочник одновременно обновился. Открой меню и повтори действие.")
        except TRANSPORT_ERRORS:
            raise StorageError("Cannot confirm directory change") from None

    def request_binding(self, event, actor, employee_id):
        actor = str(actor)
        if actor not in self.allowed_ids:
            raise DirectoryError("Этот аккаунт не допущен к тестовому боту.")

        def change(state):
            if state.account(actor):
                raise DirectoryError("У этого Telegram ID уже есть сотрудник или заявка.")
            row = state.employees.get(employee_id)
            if not row or row[1].status != "pending" or row[1].telegram_id or row[1].role != "employee":
                raise DirectoryError("Эта запись уже занята или недоступна.")
            index, old = row
            new = replace(old, telegram_id=actor, updated_at=timestamp())
            return [update(state.ids["Employees"], index, astuple(new))], (
                new, {"binding": "unassigned"}, {"binding": "requested"},
            )
        return self._transact(event, "", "request_binding", employee_id, change)

    def admin_change(self, event, actor, action, entity="", value="", version=""):
        actor = str(actor)

        def change(state):
            if not state.admin(actor):
                raise DirectoryError("Действие доступно только активному администратору.")
            if action.startswith("task_"):
                return self._task_change(state, action, entity, value, version)
            return self._employee_change(state, actor, action, entity, value, version)

        return self._transact(event, actor, action, entity or "directory", change)

    def _employee_change(self, state, actor, action, entity, value, version):
        now = timestamp()
        if action == "employee_add":
            name = safe_name(value)
            if any(e.full_name.casefold() == name.casefold() for _, e in state.employees.values()):
                raise DirectoryError("Сотрудник с таким именем уже есть.")
            new = Employee(uuid4().hex, name, "", "employee", "pending", now, "", "", now)
            return [append(state.ids["Employees"], [astuple(new)])], (
                new, {}, {"employee_id": new.employee_id, "status": new.status},
            )
        if entity not in state.employees:
            raise DirectoryError("Сотрудник не найден.")
        row, old = state.employees[entity]
        if version != old.version:
            raise DirectoryError("Карточка устарела. Открой её заново.")
        if old.role == "admin" and action != "employee_rename":
            raise DirectoryError("Привязки администраторов управляются владельцем контура.")
        if action in {"approve", "reject"}:
            if old.status != "pending" or not old.telegram_id:
                raise DirectoryError("Заявка уже обработана.")
            if action == "approve":
                if old.telegram_id not in self.allowed_ids:
                    raise DirectoryError("Telegram ID отсутствует в тестовом списке доступа.")
                new = replace(old, status="active", approved_at=now, approved_by=actor)
            else:
                new = replace(old, telegram_id="", approved_at="", approved_by="")
        elif action == "employee_rename":
            name = safe_name(value)
            if any(e.employee_id != entity and e.full_name.casefold() == name.casefold()
                   for _, e in state.employees.values()):
                raise DirectoryError("Сотрудник с таким именем уже есть.")
            new = replace(old, full_name=name)
        elif action == "employee_disable":
            new = replace(old, status="inactive")
        elif action == "employee_rebind":
            if not re.fullmatch(r"[1-9][0-9]{0,15}", value) or value not in self.allowed_ids:
                raise DirectoryError("Введи числовой Telegram ID из тестового списка доступа.")
            if value == old.telegram_id or state.account(value):
                raise DirectoryError("Нужен другой, свободный Telegram ID.")
            new = replace(old, telegram_id=value, status="pending", approved_at="", approved_by="")
        else:
            raise DirectoryError("Неизвестное действие.")
        new = replace(new, updated_at=now)
        summary = lambda e: {"status": e.status, "has_telegram_id": bool(e.telegram_id)}
        before, after = summary(old), summary(new)
        if action == "employee_rename":
            before["full_name"], after["full_name"] = old.full_name, new.full_name
        return [update(state.ids["Employees"], row, astuple(new))], (new, before, after)

    def _task_change(self, state, action, entity, value, version):
        now = timestamp()
        if action == "task_add":
            name, _, category = value.partition("|")
            name = safe_name(name)
            category = category.strip() or "work"
            if category not in {"work", "break"}:
                raise DirectoryError("Категория должна быть work или break.")
            self._check_task_name(state, "", name)
            sort_order = max((int(t.sort_order) for _, t in state.tasks.values()), default=0) + 10
            new = Task(uuid4().hex, name, "true", str(sort_order), category,
                       "false" if category == "break" else "true", now)
            return [append(state.ids["Tasks"], [astuple(new)])], (
                new, {}, {"task_id": new.task_id, "task_name": name, "category": category},
            )
        if entity not in state.tasks:
            raise DirectoryError("Процесс не найден.")
        row, old = state.tasks[entity]
        if version != old.version:
            raise DirectoryError("Карточка устарела. Открой её заново.")
        if action == "task_rename":
            name = safe_name(value)
            self._check_task_name(state, entity, name)
            new = replace(old, task_name=name)
        elif action == "task_order":
            if not re.fullmatch(r"[0-9]{1,4}", value):
                raise DirectoryError("Введи число от 0 до 9999. Меньшее число показывает процесс раньше.")
            new = replace(old, sort_order=str(int(value)))
        elif action in {"task_disable", "task_enable"}:
            new = replace(old, active="false" if action == "task_disable" else "true")
        else:
            raise DirectoryError("Неизвестное действие.")
        new = replace(new, updated_at=now)
        summary = lambda t: {"name": t.task_name, "active": t.active, "sort_order": t.sort_order}
        return [update(state.ids["Tasks"], row, astuple(new))], (new, summary(old), summary(new))

    @staticmethod
    def _check_task_name(state, entity, name):
        if any(t.task_id != entity and t.task_name.casefold() == name.casefold() for _, t in state.tasks.values()):
            raise DirectoryError("Процесс с таким названием уже есть.")
        if name == "Отмена":
            raise DirectoryError("Это название зарезервировано.")
