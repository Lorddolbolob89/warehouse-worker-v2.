from collections import defaultdict
from datetime import UTC, datetime, time, timedelta
import re
from zoneinfo import ZoneInfo

KYIV = ZoneInfo("Europe/Kyiv")
STAMP = "%Y-%m-%d %H:%M:%S"
LUNCH = "Короткий обед"


def parse_duration(value):
    match = re.fullmatch(r"([0-9]{2}):([0-5][0-9]):([0-5][0-9])", value)
    if match is None:
        return None
    hours, minutes, seconds = map(int, match.groups())
    total = hours * 3600 + minutes * 60 + seconds
    return total if hours <= 23 and total > 0 else None


def parse_manual_duration(value):
    value = value.strip().casefold()
    if re.fullmatch(r"[0-9]{1,4}", value):
        total = int(value) * 60
    elif match := re.fullmatch(r"([0-9]{1,2})\s*[:;]\s*([0-9]{1,2})(?:\s*[:;]\s*([0-9]{1,2}))?", value):
        hours, minutes, seconds = (int(part or 0) for part in match.groups())
        if minutes >= 60 or seconds >= 60:
            return None
        total = hours * 3600 + minutes * 60 + seconds
    elif match := re.fullmatch(
        r"(?:([0-9]{1,2})\s*(?:ч|час|часа|часов|год|година|години|годин)\s*)?"
        r"(?:([0-9]{1,4})\s*(?:м|мин|минута|минуты|минут|хв|хвилина|хвилини|хвилин))?",
        value,
    ):
        hours, minutes = (int(part or 0) for part in match.groups())
        if match.group(1) is not None and minutes >= 60:
            return None
        total = hours * 3600 + minutes * 60
    else:
        return None
    return total if 0 < total < 24 * 3600 else None


def format_duration(seconds):
    hours, remaining = divmod(seconds, 3600)
    minutes, seconds = divmod(remaining, 60)
    return f"{hours}:{minutes:02}:{seconds:02}"


def registration_utc(value):
    naive = datetime.strptime(value, STAMP)
    local = naive.replace(tzinfo=KYIV)
    instant = local.astimezone(UTC)
    if (instant.astimezone(KYIV).replace(tzinfo=None) != naive
            or local.utcoffset() != local.replace(fold=1).utcoffset()):
        raise ValueError("Ambiguous or nonexistent legacy timestamp")
    return instant


def totals(rows, start, end, account=None):
    result = defaultdict(int)
    for row in rows:
        if len(row) < 5:
            continue
        name, telegram_id, task, stamp, value = map(str, row[:5])
        if account is not None and telegram_id != str(account):
            continue
        try:
            instant = registration_utc(stamp)
        except ValueError:
            continue
        seconds = parse_duration(value)
        if seconds is not None and start <= instant < end:
            result[("", task) if account is not None else (name, task)] += seconds
    return result


def day_bounds(day):
    start = datetime.combine(day, time.min, KYIV)
    end = datetime.combine(day + timedelta(days=1), time.min, KYIV)
    return start.astimezone(UTC), end.astimezone(UTC)


def report_bounds(now, monthly_on_first=False):
    now = now.astimezone(KYIV)
    if monthly_on_first and now.day == 1:
        end = now.date()
        first = (end - timedelta(days=1)).replace(day=1)
        return day_bounds(first)[0], day_bounds(end)[0], "за прошлый месяц"
    end = now.astimezone(UTC)
    return end - timedelta(days=7), end, "за последние 7 дней"


def exceeds_shift(rows, name, now, seconds, shift_minutes):
    start, end = day_bounds(now.astimezone(KYIV).date())
    logged = totals((row for row in rows if row and row[0] == name), start, end)
    total = sum(amount for (_, task), amount in logged.items() if task != LUNCH)
    return total + seconds > shift_minutes * 60
