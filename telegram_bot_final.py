import argparse
import asyncio
from collections import OrderedDict, defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime, time, timedelta
from hashlib import sha256
from hmac import compare_digest
import json
import logging
import os
from pathlib import Path
import re
from secrets import token_urlsafe
import signal
from urllib.parse import urlsplit

from aiohttp import web
from dotenv import dotenv_values, load_dotenv
from google.auth.credentials import Credentials as GoogleCredentials
from google.auth.exceptions import GoogleAuthError
from google.oauth2.credentials import Credentials as OAuthCredentials
from google.oauth2.service_account import Credentials
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, KeyboardButton, Message, ReplyKeyboardMarkup, ReplyKeyboardRemove, Update, WebAppInfo
from telegram.error import TelegramError
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ConversationHandler, MessageHandler, filters

from directory_store import DirectoryError, DirectoryStore
from sheets_store import Draft, SheetsStore, StorageError, service_factory
from work_hours import KYIV, LUNCH, day_bounds, format_duration, parse_duration, parse_manual_duration, registration_utc, report_bounds, totals

LOG = logging.getLogger(__name__)
EMPLOYEE, TASK, TIME = range(3)
CANCEL = "Отмена"
TASKS = (
    "Уборка", "Загрузка/Выгрузка машины", "Загрузка машины", "Выгрузка машины",
    "Доставка", "Стикеровка", "Работа без ТСД", LUNCH,
)
STAGING_BOT = "WMS_SKLAD_TEST_bot"
STAGING_SPREADSHEET_HASH = "9b3b20b7b32d0ab39abae5533dc7bfdefab43cd96bf6607a82a1af8e7c8f15bf"
STAGING_TITLE = "Warehouse_Worker_Test"
SHEETS_SCOPES = ("https://www.googleapis.com/auth/spreadsheets",)


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class Config:
    token: str = field(repr=False)
    webhook_secret: str = field(repr=False)
    webhook_url: str
    register_webhook: bool
    port: int
    spreadsheet_id: str
    tab_id: int
    employees: tuple
    admin_ids: tuple
    shift_minutes: int
    reminders: bool
    reminder_ids: tuple
    credentials: GoogleCredentials = field(repr=False)
    mode: str = "webhook"
    tab_name: str = "Sheet1"
    allowed_ids: tuple = ()
    staging: bool = False

    @classmethod
    def from_env(cls, env=None, *, staging=False, transport="webhook"):
        get = (os.environ if env is None else env).get

        def required(name):
            value = (get(name) or "").strip()
            if not value:
                raise ConfigError(f"Set {name}")
            return value

        def integer(name, default, low, high):
            value = get(name) or default
            try:
                number = int(value)
            except ValueError:
                raise ConfigError(f"Invalid {name}") from None
            if not low <= number <= high:
                raise ConfigError(f"Invalid {name}")
            return number

        def ids(name):
            parts = [item.strip() for item in (get(name) or "").split(",") if item.strip()]
            if any(re.fullmatch(r"[1-9][0-9]{0,15}", item) is None for item in parts):
                raise ConfigError(f"Invalid {name}")
            return tuple(dict.fromkeys(map(int, parts)))

        mode = get("BOT_MODE") or transport
        if mode != transport or (mode == "polling" and not staging):
            raise ConfigError("BOT_MODE does not match the selected entry point")
        token = required("BOT_TOKEN")
        secret = "" if mode == "polling" else required("TELEGRAM_WEBHOOK_SECRET")
        if mode == "webhook" and not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", secret):
            raise ConfigError("Invalid TELEGRAM_WEBHOOK_SECRET")
        spreadsheet_id = required("GOOGLE_SPREADSHEET_ID")
        if staging and sha256(spreadsheet_id.encode()).hexdigest() != STAGING_SPREADSHEET_HASH:
            raise ConfigError("Staging requires the Warehouse_Worker_Test spreadsheet ID")
        allowed_ids = ids("ALLOWED_TELEGRAM_IDS")
        if staging:
            allowed_ids = tuple(dict.fromkeys((*allowed_ids, *ids("STAGING_EXTRA_ALLOWED_TELEGRAM_IDS"))))
        admin_ids = ids("ADMIN_IDS")
        if staging and (not allowed_ids or not set(admin_ids).issubset(allowed_ids)):
            raise ConfigError("Set ALLOWED_TELEGRAM_IDS; staging ADMIN_IDS must be on that list")
        register = bool(integer("REGISTER_WEBHOOK", "0", 0, 1))
        reminders = bool(integer("ENABLE_REMINDERS", "0", 0, 1))
        if staging and (reminders or (mode == "polling" and register)):
            raise ConfigError("Staging forbids scheduled reminders and webhook registration from polling")
        webhook_url = (get("WEBHOOK_URL") or (get("RENDER_EXTERNAL_URL") if staging else "") or "").rstrip("/")
        if register:
            endpoint = urlsplit(webhook_url)
            if (endpoint.scheme != "https" or not endpoint.hostname or endpoint.username is not None
                    or endpoint.path or endpoint.query or endpoint.fragment):
                raise ConfigError("WEBHOOK_URL must be a public HTTPS base URL")
        roster = get("LEGACY_EMPLOYEES_JSON")
        roster_file = get("LEGACY_EMPLOYEES_FILE")
        if staging and roster_file:
            raise ConfigError("Set a synthetic roster in staging LEGACY_EMPLOYEES_JSON")
        if bool(roster) == bool(roster_file):
            raise ConfigError("Set one legacy roster source")
        try:
            employees = json.loads(roster if roster else Path(roster_file).read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            raise ConfigError("Cannot read legacy roster") from None
        if (not isinstance(employees, list) or not employees or
                any(not isinstance(name, str) or not name.strip() or len(name) > 100
                    or "\n" in name or name.casefold() == CANCEL.casefold() for name in employees)):
            raise ConfigError("Invalid legacy roster")
        payload = get("GOOGLE_SERVICE_ACCOUNT_JSON")
        credentials_file = get("GOOGLE_APPLICATION_CREDENTIALS")
        oauth_file = get("GOOGLE_OAUTH_TOKEN_FILE")
        try:
            if oauth_file:
                if not staging or payload:
                    raise ConfigError("Google user OAuth is allowed only in staging without inline service credentials")
                credentials = OAuthCredentials.from_authorized_user_file(oauth_file, scopes=SHEETS_SCOPES)
                if not credentials.refresh_token:
                    raise ConfigError("Google OAuth file must include a refresh token")
            else:
                if staging and (payload or not credentials_file):
                    raise ConfigError("Set a dedicated staging Google credentials file")
                if bool(payload) == bool(credentials_file):
                    raise ConfigError("Set one Google credentials source")
                credentials = (Credentials.from_service_account_info(json.loads(payload), scopes=SHEETS_SCOPES)
                               if payload else Credentials.from_service_account_file(credentials_file, scopes=SHEETS_SCOPES))
        except (OSError, ValueError, TypeError, GoogleAuthError):
            raise ConfigError("Cannot load Google credentials") from None
        reminder_ids = ids("REMINDER_CHAT_IDS")
        if reminders and not reminder_ids:
            raise ConfigError("Set REMINDER_CHAT_IDS to enable reminders")
        return cls(
            token, secret, webhook_url, register, integer("PORT", "10000", 1, 65535),
            spreadsheet_id, integer("GOOGLE_SHEET_TAB_ID", "0", 0, 2_147_483_647),
            tuple(dict.fromkeys(employees)), admin_ids, integer("SHIFT_MINUTES", "480", 1, 1440),
            reminders, reminder_ids, credentials,
            mode, (get("GOOGLE_SHEET_TAB_NAME") or ("Лист1" if staging else "Sheet1")).strip(), allowed_ids, staging,
        )


async def reply(message, text, **kwargs):
    try:
        await message.reply_text(text, **kwargs)
    except TelegramError as error:
        LOG.warning("Telegram reply failed (%s)", type(error).__name__)


async def notify(bot, targets, text):
    for chat_id in targets:
        try:
            await bot.send_message(chat_id=chat_id, text=text)
        except TelegramError as error:
            LOG.warning("Telegram notification failed (%s)", type(error).__name__)


def keyboard(values):
    return ReplyKeyboardMarkup([[value] for value in (*values, CANCEL)], one_time_keyboard=True)


DURATION_KEYBOARD = ReplyKeyboardMarkup(
    [["15 мин", "30 мин"], ["1 ч", "2 ч"], [CANCEL]],
    resize_keyboard=True,
    one_time_keyboard=True,
)
DURATION_HINT = "Выбери кнопку или отправь число минут. Например, 90 = 1 час 30 минут. Можно написать 1:30."
PICKER_PATH = "/duration-picker"
PICKER_LABEL = "Часы и минуты"
PICKER_ASSETS = Path(__file__).with_name("duration_picker")


class Handlers:
    def __init__(self, store, employees, admins, clock=lambda: datetime.now(KYIV), picker_url=None):
        self.store = store
        self.employees = employees
        self.admins = admins
        self.clock = clock
        self.picker_url = picker_url

    def duration_keyboard(self, context):
        nonce = context.user_data.get("picker_nonce")
        if not self.picker_url or not nonce:
            return DURATION_KEYBOARD
        button = KeyboardButton(PICKER_LABEL, web_app=WebAppInfo(f"{self.picker_url}?draft={nonce}"))
        return ReplyKeyboardMarkup(
            [[button], *DURATION_KEYBOARD.keyboard], resize_keyboard=True, one_time_keyboard=True,
        )

    async def start(self, update, context):
        pending = context.user_data.get("pending")
        if pending:
            await reply(update.message, "Запись ожидает подтверждения. Повторите прежнюю длительность или введите /cancel.")
            return TIME
        self.clear_draft(context)
        await reply(update.message, "Выберите сотрудника:", reply_markup=keyboard(self.employees))
        return EMPLOYEE

    async def employee_selected(self, update, context):
        employee = update.message.text
        if employee.casefold() == CANCEL.casefold():
            return await self.cancel(update, context)
        if employee not in self.employees:
            await reply(update.message, "Пожалуйста, выберите сотрудника из списка.")
            return EMPLOYEE
        context.user_data["employee"] = employee
        await reply(update.message, "Выберите задачу:", reply_markup=keyboard(TASKS))
        return TASK

    async def task_selected(self, update, context):
        task = update.message.text
        if task.casefold() == CANCEL.casefold():
            return await self.cancel(update, context)
        if task not in TASKS:
            await reply(update.message, "Пожалуйста, выберите задачу из списка.")
            return TASK
        context.user_data["task"] = task
        return await self.prompt_duration(update, context)

    async def prompt_duration(self, update, context):
        if self.picker_url:
            context.user_data["picker_nonce"] = token_urlsafe(16)
        await reply(update.message, DURATION_HINT, reply_markup=self.duration_keyboard(context))
        return TIME

    async def time_entered(self, update, context):
        value = update.message.text.strip()
        if value.casefold() == CANCEL.casefold():
            return await self.cancel(update, context)
        seconds = parse_manual_duration(value)
        if seconds is None:
            await reply(update.message,
                        "Время должно быть больше нуля и меньше суток. Отправь исправление новым сообщением. "
                        + DURATION_HINT, reply_markup=self.duration_keyboard(context))
            return TIME
        return await self.save_duration(update, context, seconds)

    async def picker_entered(self, update, context):
        try:
            raw = update.message.web_app_data.data
            payload = json.loads(raw) if len(raw) <= 256 else None
        except (ValueError, TypeError):
            payload = None
        nonce = context.user_data.get("picker_nonce")
        if not self.picker_url or not nonce or not isinstance(payload, dict) or payload.get("draft") != nonce:
            await reply(update.message, "Открой «Часы и минуты» заново для текущей работы.",
                        reply_markup=self.duration_keyboard(context))
            return TIME
        hours, minutes = payload.get("hours"), payload.get("minutes")
        if (type(hours) is not int or not 0 <= hours <= 23
                or type(minutes) is not int or not 0 <= minutes <= 59 or hours + minutes == 0):
            await reply(update.message, "Выбери время больше нуля и меньше суток.",
                        reply_markup=self.duration_keyboard(context))
            return TIME
        return await self.save_duration(update, context, hours * 3600 + minutes * 60)

    async def save_duration(self, update, context, seconds):
        pending = context.user_data.get("pending")
        if pending and pending.seconds != seconds:
            await reply(update.message, "Повторите прежнюю длительность или введите /cancel и уточните статус у руководителя.")
            return TIME
        if not pending:
            pending = self.make_draft(update, context, seconds)
            context.user_data["pending"] = pending
        try:
            result = await asyncio.to_thread(self.store.save, pending)
        except StorageError:
            LOG.warning("Google Sheets write could not be confirmed")
            await reply(update.message, "Сохранение не подтверждено. Повторите ту же длительность для проверки записи.")
            return TIME
        self.clear_draft(context)
        response = "Запись уже сохранена." if result.duplicate else "Данные успешно отправлены!"
        if result.review:
            response += " Сумма по выбранному имени за день регистрации превысила лимит. Запись отмечена для проверки."
        await reply(update.message, response + " Введите /start для новой записи.", reply_markup=ReplyKeyboardRemove())
        if not result.duplicate:
            mark = f"\nТребуется проверка суммы за день · Update {pending.update_id}" if result.review else ""
            await notify(context.bot, context.user_data.get("current_admins", self.admins),
                         f"Новая запись: {pending.name}\n{pending.task} · {pending.duration}{mark}")
        return ConversationHandler.END

    def make_draft(self, update, context, seconds):
        data = context.user_data
        return Draft(update.update_id, data["employee"], update.effective_user.id,
                     data["task"], self.clock().astimezone(KYIV), format_duration(seconds).zfill(8), seconds)

    @staticmethod
    def clear_draft(context):
        for key in ("employee", "task", "pending", "picker_nonce", "task_id"):
            context.user_data.pop(key, None)

    async def cancel(self, update, context):
        pending = context.user_data.get("pending")
        self.clear_draft(context)
        text = "Операция отменена."
        if pending:
            text += " Сохранение предыдущей записи не подтверждено. Перед повторным вводом уточните статус у руководителя."
        await reply(update.message, text, reply_markup=ReplyKeyboardRemove())
        return ConversationHandler.END

    async def help(self, update, context):
        await reply(update.message, "/start — запись вручную. /cancel — отмена. /myreport — мои записи за 7 дней.")

    async def my_report(self, update, context):
        await self.send_report(update, account=update.effective_user.id)

    async def report(self, update, context):
        if update.effective_user.id not in self.admins:
            await reply(update.message, "Общий отчёт доступен администратору. Ваш отчёт — /myreport.")
            return
        await self.send_report(update, account=None)

    async def send_report(self, update, account):
        start, end, label = report_bounds(self.clock(), monthly_on_first=account is None)
        try:
            rows = await asyncio.to_thread(self.store.rows)
        except StorageError:
            LOG.warning("Google Sheets report read failed")
            await reply(update.message, "Не удалось получить отчёт. Попробуйте позже.")
            return
        result = totals(rows, start, end, account)
        if not result:
            await reply(update.message, f"Нет данных {label}.")
            return
        chunk = f"Отчёт {label} по дате регистрации."
        for (name, task), seconds in sorted(result.items()):
            line = f"{name + ' · ' if name else ''}{task}: {format_duration(seconds)}"
            if len(chunk) + len(line) + 1 > 1900:
                await reply(update.message, chunk)
                chunk = f"Отчёт {label} · продолжение"
            chunk += "\n" + line
        await reply(update.message, chunk)


WORK_MENU = ("Внести работу", "Мои работы за сегодня", "Отчёт за неделю", "Отчёт за месяц", "Мой профиль", "Помощь")


def inline_grid(rows):
    return InlineKeyboardMarkup([[InlineKeyboardButton(label, callback_data=value) for label, value in row]
                                 for row in rows])


class DirectoryHandlers(Handlers):
    def __init__(self, directory, store, config, clock, picker_url):
        super().__init__(store, (), (), clock, picker_url)
        self.directory = directory
        self.allowed = frozenset(config.allowed_ids)

    @staticmethod
    async def unavailable(message):
        await reply(message, "Google Таблица сейчас недоступна. Повтори действие позже.")

    @staticmethod
    def admin_ids(snapshot):
        return tuple(int(e.telegram_id) for _, e in snapshot.employees.values()
                     if e.role == "admin" and e.status == "active")

    async def snapshot(self, message):
        try:
            return await asyncio.to_thread(self.directory.snapshot)
        except StorageError:
            await self.unavailable(message)
            return None

    async def start(self, update, context):
        context.user_data.pop("admin_form", None)
        snapshot = await self.snapshot(update.message)
        if snapshot is None:
            return ConversationHandler.END
        account = snapshot.account(update.effective_user.id)
        if account and account.status == "active":
            if context.user_data.get("pending"):
                return await super().start(update, context)
            self.clear_draft(context)
            await reply(update.message, f"{account.full_name}, выбери действие.",
                        reply_markup=ReplyKeyboardMarkup([WORK_MENU[:1], WORK_MENU[1:2], WORK_MENU[2:4], WORK_MENU[4:]],
                                                         resize_keyboard=True))
        elif account:
            self.clear_draft(context)
            text = ("Заявка ожидает подтверждения администратора." if account.status == "pending"
                    else "Профиль деактивирован. Обратись к администратору.")
            await reply(update.message, text, reply_markup=ReplyKeyboardRemove())
        else:
            self.clear_draft(context)
            rows = [(e.full_name, "r." + e.employee_id) for _, e in snapshot.employees.values()
                    if e.role == "employee" and e.status == "pending" and not e.telegram_id]
            await self.page(update.message, "Выбери своё имя для заявки на регистрацию.", rows, "reg", 0)
        return ConversationHandler.END

    async def start_work(self, update, context):
        snapshot = await self.snapshot(update.message)
        if snapshot is None:
            return ConversationHandler.END
        employee = snapshot.account(update.effective_user.id)
        if not employee or employee.status != "active":
            await reply(update.message, "Для записи работы нужна подтверждённая регистрация. Введи /start.")
            return ConversationHandler.END
        if context.user_data.get("pending"):
            return await super().start(update, context)
        self.clear_draft(context)
        context.user_data.pop("admin_form", None)
        tasks = sorted((t for _, t in snapshot.tasks.values() if t.active == "true"),
                       key=lambda task: (int(task.sort_order), task.task_name.casefold()))
        if not tasks:
            await reply(update.message, "Нет активных процессов. Обратись к администратору.")
            return ConversationHandler.END
        await reply(update.message, "Выбери задачу:", reply_markup=keyboard([t.task_name for t in tasks]))
        return TASK

    async def task_selected(self, update, context):
        value = update.message.text
        if value.casefold() == CANCEL.casefold():
            return await self.cancel(update, context)
        snapshot = await self.snapshot(update.message)
        if snapshot is None:
            return TASK
        employee = snapshot.account(update.effective_user.id)
        if not employee or employee.status != "active":
            return await self.access_ended(update, context)
        task = next((t for _, t in snapshot.tasks.values() if t.active == "true" and t.task_name == value), None)
        if task is None:
            await reply(update.message, "Выбери активный процесс. Обнови список через «Внести работу» или /start.")
            return TASK
        context.user_data["task_id"] = task.task_id
        return await self.prompt_duration(update, context)

    async def access_ended(self, update, context):
        self.clear_draft(context)
        await reply(update.message, "Доступ к записи изменился. Введи /start.", reply_markup=ReplyKeyboardRemove())
        return ConversationHandler.END

    async def save_duration(self, update, context, seconds):
        snapshot = await self.snapshot(update.message)
        if snapshot is None:
            return TIME
        employee = snapshot.account(update.effective_user.id)
        task_row = snapshot.tasks.get(context.user_data.get("task_id"))
        if not employee or employee.status != "active":
            return await self.access_ended(update, context)
        if not task_row or task_row[1].active != "true":
            self.clear_draft(context)
            await reply(update.message, "Этот процесс отключён. Выбери новую работу через /start.",
                        reply_markup=ReplyKeyboardRemove())
            return ConversationHandler.END
        task = task_row[1]
        pending = context.user_data.get("pending")
        if pending and pending.employee_id != employee.employee_id:
            return await self.access_ended(update, context)
        context.user_data.update(identity=employee, process=task, current_admins=self.admin_ids(snapshot))
        try:
            return await super().save_duration(update, context, seconds)
        finally:
            for key in ("identity", "process", "current_admins"):
                context.user_data.pop(key, None)

    def make_draft(self, update, context, seconds):
        e, t = context.user_data["identity"], context.user_data["process"]
        return Draft(update.update_id, e.full_name, update.effective_user.id, t.task_name,
                     self.clock().astimezone(KYIV), format_duration(seconds).zfill(8), seconds,
                     e.employee_id, t.task_id, t.include_in_productivity == "true")

    async def admin(self, update, context):
        context.user_data.pop("admin_form", None)
        snapshot = await self.snapshot(update.message)
        if snapshot and snapshot.admin(update.effective_user.id):
            self.clear_draft(context)
            await reply(update.message, "Управление складскими работами", reply_markup=inline_grid([
                [("Заявки", "a.pending.0"), ("Активные сотрудники", "a.active.0")],
                [("Все сотрудники", "a.all.0"), ("Добавить сотрудника", "a.employee_add.0")],
                [("Работы сегодня", "a.today.0"), ("Рабочие процессы", "a.tasks.0")],
            ]))
        elif snapshot:
            await reply(update.message, "Меню доступно только активному администратору.")
        return ConversationHandler.END

    async def cancel(self, update, context):
        context.user_data.pop("admin_form", None)
        return await super().cancel(update, context)

    @staticmethod
    async def page(message, title, items, key, page):
        if not items:
            await reply(message, title + "\nСписок пуст.")
            return
        size = 8
        page = min(page, (len(items) - 1) // size)
        rows = [[item] for item in items[page * size:(page + 1) * size]]
        navigation = []
        if page:
            navigation.append(("Назад", f"a.{key}.{page-1}"))
        if (page + 1) * size < len(items):
            navigation.append(("Далее", f"a.{key}.{page+1}"))
        if navigation:
            rows.append(navigation)
        await reply(message, title, reply_markup=inline_grid(rows))

    @staticmethod
    def request_buttons(employee):
        suffix = f".{employee.employee_id}.{employee.version}"
        return inline_grid([[("Подтвердить", "d.approve" + suffix), ("Отклонить", "d.reject" + suffix)]])

    async def callback(self, update, context):
        query = update.callback_query
        if not update.effective_chat or update.effective_chat.type != "private" or not isinstance(query.message, Message):
            return
        actor = update.effective_user.id
        try:
            await query.answer()
        except TelegramError:
            LOG.warning("Could not acknowledge directory callback")
        if actor not in self.allowed:
            return
        message = query.message
        try:
            await self.dispatch_callback(update, context, message, query.data.split("."))
        except DirectoryError as error:
            await reply(message, str(error))
        except StorageError:
            await self.unavailable(message)

    async def dispatch_callback(self, update, context, message, parts):
        actor = update.effective_user.id
        event = "tg-" + str(update.update_id)
        prefix = parts[0]
        snapshot = await asyncio.to_thread(self.directory.snapshot)
        if prefix == "r" and len(parts) == 2:
            result = await asyncio.to_thread(self.directory.request_binding, event, actor, parts[1])
            await reply(message, "Заявка передана администратору. После подтверждения введи /start.")
            if result:
                for target in self.admin_ids(snapshot):
                    try:
                        await context.bot.send_message(
                            target, f"Заявка на привязку\n{result.full_name}\nTelegram ID: {result.telegram_id}",
                            reply_markup=self.request_buttons(result),
                        )
                    except TelegramError:
                        LOG.warning("Registration notification failed")
            return
        if prefix == "a" and len(parts) == 3 and parts[1] == "reg" and parts[2].isdigit():
            if snapshot.account(actor):
                raise DirectoryError("У этого аккаунта уже есть заявка или профиль.")
            rows = [(e.full_name, "r." + e.employee_id) for _, e in snapshot.employees.values()
                    if e.role == "employee" and e.status == "pending" and not e.telegram_id]
            await self.page(message, "Выбери своё имя для заявки на регистрацию.", rows, "reg", int(parts[2]))
            return
        if not snapshot.admin(actor):
            raise DirectoryError("Действие доступно только активному администратору.")
        if prefix == "a" and len(parts) == 3 and parts[2].isdigit():
            await self.admin_section(update, context, message, snapshot, parts[1], int(parts[2]))
        elif prefix in {"e", "t"} and len(parts) == 2:
            await self.admin_card(message, snapshot, prefix, parts[1])
        elif prefix == "d" and len(parts) == 4:
            action, ident, version = parts[1:]
            if action in {"employee_rename", "employee_rebind", "task_rename", "task_order"}:
                prompts = {"employee_rename": "Введи новое имя.", "employee_rebind": "Введи новый Telegram ID. Старый доступ будет отключён до подтверждения нового.",
                           "task_rename": "Введи новое название процесса.", "task_order": "Введи порядок отображения от 0 до 9999."}
                context.user_data["admin_form"] = (action, ident, version)
                await reply(message, prompts[action])
            elif action == "employee_work":
                employee = snapshot.employees.get(ident)
                if employee:
                    await self.show_report(message, "Месяц регистрации", "month", ident=ident,
                                           title=employee[1].full_name, detail=True)
            elif action in {"approve", "reject", "employee_disable", "task_disable", "task_enable"}:
                await self.apply_admin(update, context, message, action, ident, version)

    async def admin_section(self, update, context, message, snapshot, key, page):
        if key in {"employee_add", "task_add"}:
            context.user_data["admin_form"] = (key, "", "")
            await reply(message, "Введи имя нового сотрудника." if key == "employee_add" else
                        "Введи название процесса. Для перерыва добавь « | break» после названия.")
        elif key == "today":
            await self.show_report(message, "Сегодня", "today", detail=True)
        elif key == "tasks":
            rows = [(f"{'✓' if t.active == 'true' else '○'} {t.sort_order} · {t.task_name}", "t." + t.task_id)
                    for _, t in sorted(snapshot.tasks.values(), key=lambda item: (int(item[1].sort_order), item[1].task_name))]
            await self.page(message, "Рабочие процессы", [("Добавить процесс", "a.task_add.0"), *rows], key, page)
        elif key in {"all", "active", "pending"}:
            people = [e for _, e in snapshot.employees.values() if
                      key == "all" or (e.status == key and bool(e.telegram_id))]
            rows = [(f"{e.full_name} · {e.status}", "e." + e.employee_id)
                    for e in sorted(people, key=lambda e: e.full_name.casefold())]
            await self.page(message, {"all": "Все сотрудники", "active": "Активные сотрудники",
                                      "pending": "Заявки на регистрацию"}[key], rows, key, page)

    async def admin_card(self, message, snapshot, prefix, ident):
        if prefix == "t":
            if ident not in snapshot.tasks:
                raise DirectoryError("Процесс не найден.")
            task = snapshot.tasks[ident][1]
            suffix = f".{ident}.{task.version}"
            toggle = ("Отключить", "task_disable") if task.active == "true" else ("Включить", "task_enable")
            await reply(message, f"{task.task_name}\nПорядок: {task.sort_order}\nКатегория: {task.category}",
                        reply_markup=inline_grid([
                            [("Переименовать", "d.task_rename" + suffix), ("Порядок", "d.task_order" + suffix)],
                            [(toggle[0], f"d.{toggle[1]}" + suffix)],
                        ]))
            return
        if ident not in snapshot.employees:
            raise DirectoryError("Сотрудник не найден.")
        employee = snapshot.employees[ident][1]
        suffix = f".{ident}.{employee.version}"
        rows = [[("Изменить имя", "d.employee_rename" + suffix), ("Записи", "d.employee_work" + suffix)]]
        if employee.role == "employee":
            rows.append([("Изменить Telegram ID", "d.employee_rebind" + suffix)])
            if employee.status != "inactive":
                rows.append([("Деактивировать", "d.employee_disable" + suffix)])
        if employee.status == "pending" and employee.telegram_id:
            rows.extend([[("Подтвердить", "d.approve" + suffix), ("Отклонить", "d.reject" + suffix)]])
        await reply(message, f"{employee.full_name}\nСтатус: {employee.status} · {employee.role}"
                    f"\nTelegram ID: {employee.telegram_id or 'не привязан'}", reply_markup=inline_grid(rows))

    async def apply_admin(self, update, context, message, action, ident, version, value=""):
        item = await asyncio.to_thread(
            self.directory.admin_change, "tg-" + str(update.update_id), update.effective_user.id,
            action, ident, value, version,
        )
        context.user_data.pop("admin_form", None)
        await reply(message, "Изменение сохранено." if item else "Действие уже обработано.")
        if item and action == "approve":
            await notify(context.bot, (int(item.telegram_id),), "Регистрация подтверждена. Введи /start.")
        elif item and action == "employee_rebind":
            await notify(context.bot, (int(item.telegram_id),), "Администратор запросил смену привязки. Дождись подтверждения.")

    async def admin_input(self, update, context):
        form = context.user_data.get("admin_form")
        if not form:
            return
        try:
            await self.apply_admin(update, context, update.message, *form, value=update.message.text.strip())
        except DirectoryError as error:
            await reply(update.message, str(error) + " Для отмены введи /cancel.")
        except StorageError:
            await self.unavailable(update.message)

    async def help(self, update, context):
        await reply(update.message, "/start — меню или заявка на регистрацию. /cancel — отмена. /myreport — отчёт за неделю.")

    async def my_report(self, update, context):
        await self.employee_menu(update, context, "Отчёт за неделю")

    async def report(self, update, context):
        snapshot = await self.snapshot(update.message)
        if not snapshot:
            return
        if not snapshot.admin(update.effective_user.id):
            await reply(update.message, "Общий отчёт доступен только администратору.")
            return
        await self.show_report(update.message, "Работы за сегодня", "today", detail=True)

    async def employee_menu(self, update, context, selection=None):
        selection = selection or update.message.text
        if selection == "Помощь":
            return await self.help(update, context)
        snapshot = await self.snapshot(update.message)
        if snapshot is None:
            return
        employee = snapshot.account(update.effective_user.id)
        if not employee or employee.status != "active":
            await reply(update.message, "Для просмотра нужно подтверждение регистрации. Введи /start.")
        elif selection == "Мой профиль":
            await reply(update.message, f"{employee.full_name}\nID сотрудника: {employee.employee_id}"
                        f"\nTelegram ID: {employee.telegram_id}\nРоль: {employee.role}")
        else:
            period = {"Мои работы за сегодня": "today", "Отчёт за неделю": "week", "Отчёт за месяц": "month"}[selection]
            await self.show_report(update.message, selection, period, ident=employee.employee_id,
                                   detail=period == "today")

    async def show_report(self, message, label, period, *, ident=None, title="", detail=False):
        today = self.clock().astimezone(KYIV).date()
        first_day = today if period == "today" else today - timedelta(days=6) if period == "week" else today.replace(day=1)
        start, end = day_bounds(first_day)[0], day_bounds(today)[1]
        try:
            records = await asyncio.to_thread(self.store.records)
        except StorageError:
            await self.unavailable(message)
            return
        summaries, entries = defaultdict(int), []
        for record in records:
            name, _, task, stamp, duration = record.cells
            if ident is not None and record.employee_id != ident:
                continue
            try:
                instant = registration_utc(stamp)
            except ValueError:
                continue
            seconds = parse_duration(duration)
            if seconds and start <= instant < end:
                summaries[record.productive, task] += seconds
                entries.append((instant, name, task, stamp, duration))
        header = label + (f" · {title}" if title else "")
        if not entries:
            await reply(message, header + "\nЗаписей нет.")
            return
        lines = [header]
        for flag, group in ((True, "Дополнительные работы"), (False, "Перерывы")):
            items = sorted((task, seconds) for (productive, task), seconds in summaries.items() if productive == flag)
            lines.append(f"{group} · {format_duration(sum(seconds for _, seconds in items))}")
            lines.extend(f"• {task[:100]}: {format_duration(seconds)}" for task, seconds in items)
        if detail:
            lines.append(f"Последние записи · {min(30, len(entries))} из {len(entries)}")
            lines.extend(f"{stamp} · {name[:80]} · {task[:100]} · {duration}"
                         for _, name, task, stamp, duration in sorted(entries, reverse=True)[:30])
        chunk = ""
        for line in lines:
            if len(chunk) + len(line) >= 1900:
                await reply(message, chunk)
                chunk = ""
            chunk += ("\n" if chunk else "") + line
        await reply(message, chunk)


def build_bot(config, store, bot=None, clock=lambda: datetime.now(KYIV), picker_url=None, directory=None):
    builder = Application.builder().concurrent_updates(False)
    application = (builder.bot(bot) if bot else builder.token(config.token)).build()
    handlers = (DirectoryHandlers(directory, store, config, clock, picker_url) if directory
                else Handlers(store, config.employees, config.admin_ids, clock, picker_url))
    private = filters.ChatType.PRIVATE
    allowed_ids = getattr(config, "allowed_ids", ())
    if allowed_ids:
        private = private & filters.User(user_id=allowed_ids)
    text = private & filters.TEXT & ~filters.COMMAND
    entry = [CommandHandler("start", handlers.start, filters=private)]
    fallbacks = [CommandHandler("cancel", handlers.cancel, filters=private)]
    if directory:
        entry.append(MessageHandler(text & filters.Regex(r"^Внести работу$"), handlers.start_work))
        fallbacks.append(CommandHandler("admin", handlers.admin, filters=private))
    application.add_handler(ConversationHandler(
        entry_points=entry,
        states={
            EMPLOYEE: [MessageHandler(text, handlers.employee_selected)] if not directory else [],
            TASK: [MessageHandler(text, handlers.task_selected)],
            TIME: [
                MessageHandler(private & filters.StatusUpdate.WEB_APP_DATA, handlers.picker_entered),
                MessageHandler(text, handlers.time_entered),
            ],
        },
        fallbacks=fallbacks,
        allow_reentry=True,
    ))
    for command, callback in (("help", handlers.help), ("myreport", handlers.my_report), ("report", handlers.report)):
        application.add_handler(CommandHandler(command, callback, filters=private))
    if directory:
        application.bot_data["directory_enabled"] = True
        application.add_handler(CommandHandler("admin", handlers.admin, filters=private))
        application.add_handler(CommandHandler("cancel", handlers.cancel, filters=private))
        application.add_handler(CallbackQueryHandler(handlers.callback, pattern=r"^(?:r|a|e|t|d)\."))
        menu_pattern = r"^(?:" + "|".join(map(re.escape, WORK_MENU[1:])) + r")$"
        application.add_handler(MessageHandler(text & filters.Regex(menu_pattern), handlers.employee_menu))
        application.add_handler(MessageHandler(text, handlers.admin_input))
    application.add_error_handler(log_update_error)
    return application


async def log_update_error(update, context):
    LOG.error("Unhandled Telegram processing error (%s)", type(context.error).__name__)


def create_web_app(application, secret, *, seen_limit=4096, ready=None, serve_picker=False):
    app = web.Application(client_max_size=128 * 1024)
    gate = asyncio.Lock()
    seen = OrderedDict()
    expected = secret.encode()

    async def webhook(request):
        candidate = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "").encode()
        if not compare_digest(candidate, expected):
            return web.Response(status=403)
        try:
            data = await request.json()
            update_id = data["update_id"]
            if type(update_id) is not int or not 0 < update_id <= 2_147_483_647:
                return web.Response(status=400)
            update = Update.de_json(data, application.bot)
        except (ValueError, TypeError, KeyError, AttributeError):
            return web.Response(status=400)
        async with gate:
            if update_id in seen:
                seen.move_to_end(update_id)
                return web.Response(status=200)
            await application.process_update(update)
            seen[update_id] = None
            if len(seen) > seen_limit:
                seen.popitem(last=False)
        return web.Response(status=200)

    async def ping(request):
        return web.Response(text="Bot is running!")

    async def readiness(request):
        return web.Response(status=200 if ready is None or ready.is_set() else 503)

    app.router.add_post("/webhook", webhook)
    app.router.add_get("/", ping)
    app.router.add_get("/ping", ping)
    app.router.add_get("/ready", readiness)
    if serve_picker:
        for suffix, asset in (("", "index.html"), ("/style.css", "style.css"), ("/picker.js", "picker.js")):
            app.router.add_get(PICKER_PATH + suffix, picker_asset(asset))
    return app


def picker_asset(name):
    async def serve(request):
        return web.FileResponse(PICKER_ASSETS / name, headers={
            "Cache-Control": "no-cache",
            "Referrer-Policy": "no-referrer",
            "Content-Security-Policy": "default-src 'none'; script-src 'self' https://telegram.org; "
                                       "style-src 'self'; base-uri 'none'; form-action 'none'",
        })
    return serve


def next_reminder(now):
    now = now.astimezone(KYIV)
    target = datetime.combine(now.date(), time(18), KYIV)
    while target <= now or target.weekday() >= 5:
        target += timedelta(days=1)
    return target


async def reminder_loop(bot, targets):
    while True:
        now = datetime.now(KYIV)
        target = next_reminder(now)
        await asyncio.sleep((target.astimezone(UTC) - now.astimezone(UTC)).total_seconds())
        await notify(bot, targets, "Не забудьте внести рабочее время в бота: /start")


def polling_error(error):
    LOG.warning("Telegram polling failed (%s)", type(error).__name__)


def incoming_update_types(application):
    return ["message", "callback_query"] if application.bot_data.get("directory_enabled") else ["message"]


def verify_staging_bot(bot):
    # PTB initialization calls getMe before exposing bot.username.
    if (bot.username or "").casefold() != STAGING_BOT.casefold():
        raise ConfigError("Staging token must belong to WMS_SKLAD_TEST_bot")


async def run_staging_polling(application, *, init_directory=None):
    async with application:
        verify_staging_bot(application.bot)
        if init_directory:
            await asyncio.to_thread(init_directory)
        updater = application.updater
        await application.start()
        try:
            # PTB clears any webhook during polling bootstrap. The identity
            # guard above must succeed before reaching this call.
            await updater.start_polling(
                allowed_updates=incoming_update_types(application), drop_pending_updates=False, bootstrap_retries=0,
                error_callback=polling_error,
            )
            LOG.info("Staging polling started for @%s. Press Ctrl+C to stop.", STAGING_BOT)
            await asyncio.Event().wait()
        finally:
            try:
                if updater.running:
                    await updater.stop()
            finally:
                await application.stop()


async def run_webhook(config, application, *, serve_picker=False, init_directory=None):
    ready = asyncio.Event()
    runner = web.AppRunner(
        create_web_app(application, config.webhook_secret, ready=ready, serve_picker=serve_picker),
        access_log=None, shutdown_timeout=20,
    )
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:
            pass  # Windows: asyncio.run handles Ctrl+C.
    async with application:
        if config.staging:
            verify_staging_bot(application.bot)
        if init_directory:
            await asyncio.to_thread(init_directory)
        await application.start()
        reminders = None
        try:
            await runner.setup()
            await web.TCPSite(runner, "0.0.0.0", config.port).start()
            if config.register_webhook:
                await application.bot.set_webhook(
                    url=config.webhook_url + "/webhook", secret_token=config.webhook_secret,
                    allowed_updates=incoming_update_types(application), drop_pending_updates=False, max_connections=1,
                )
            if config.reminders:
                reminders = asyncio.create_task(reminder_loop(application.bot, config.reminder_ids))
            ready.set()
            await stop.wait()
        finally:
            ready.clear()
            try:
                await runner.cleanup()
            finally:
                if reminders:
                    reminders.cancel()
                    await asyncio.gather(reminders, return_exceptions=True)
                await application.stop()


async def main(config):
    store = SheetsStore(
        service_factory(config.credentials), config.spreadsheet_id, config.tab_id, config.shift_minutes,
        tab_name=config.tab_name,
    )
    directory = None
    init_directory = None
    if config.staging:
        directory = DirectoryStore(store, config.allowed_ids, config.admin_ids)
        def init_directory():
            directory.prepare(config.employees, bootstrap=True)
    else:
        await asyncio.to_thread(store.verify)
    picker_url = None
    if config.staging and config.mode == "webhook" and config.webhook_url.startswith("https://"):
        picker_url = config.webhook_url + PICKER_PATH
    application = build_bot(config, store, picker_url=picker_url, directory=directory)
    if config.mode == "polling":
        await run_staging_polling(application, init_directory=init_directory)
    else:
        await run_webhook(config, application, serve_picker=picker_url is not None, init_directory=init_directory)


def create_waiting_app():
    app = web.Application()

    async def ping(request):
        return web.Response(text="Staging web service is running; Telegram is disabled.")

    async def ready(request):
        return web.Response(status=503, text="Staging bot is disabled.")

    app.router.add_get("/ping", ping)
    app.router.add_get("/ready", ready)
    return app


def cli():
    parser = argparse.ArgumentParser()
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--staging", action="store_true", help="Run test bot from .env.staging using polling")
    modes.add_argument("--staging-webhook", action="store_true", help="Run the isolated test web service")
    args = parser.parse_args()
    if args.staging_webhook:
        enabled = os.environ.get("ENABLE_STAGING_BOT", "0")
        if enabled == "0":
            web.run_app(create_waiting_app(), host="0.0.0.0", port=int(os.environ.get("PORT", "10000")),
                        access_log=None, print=None)
            return
        if enabled != "1":
            raise ConfigError("ENABLE_STAGING_BOT must be 0 or 1")
        config = Config.from_env(staging=True)
    elif args.staging:
        staging_file = Path(".env.staging")
        if not staging_file.is_file():
            raise ConfigError("Copy .env.staging.example to .env.staging and set local test credentials")
        env = dotenv_values(staging_file, encoding="utf-8-sig", interpolate=False)
        config = Config.from_env(env, staging=True, transport="polling")
    else:
        load_dotenv()
        config = Config.from_env()
    asyncio.run(main(config))


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    for library in ("httpx", "httpcore", "telegram", "googleapiclient", "google_auth_httplib2"):
        logging.getLogger(library).setLevel(logging.CRITICAL)
    try:
        cli()
    except KeyboardInterrupt:
        pass
    except (ConfigError, StorageError) as error:
        raise SystemExit(str(error)) from None
    except (TelegramError, OSError, ValueError) as error:
        raise SystemExit(f"Startup failed ({type(error).__name__})") from None
