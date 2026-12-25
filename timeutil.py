import calendar
from datetime import datetime, timedelta, timezone

FMT = "%Y-%m-%dT%H:%M"
VN_TZ = timezone(timedelta(hours=7))


def now_dt():
    """Giờ Việt Nam (UTC+7), dạng naive datetime để so sánh đồng nhất cả ở local lẫn cloud."""
    return datetime.now(VN_TZ).replace(tzinfo=None)


def parse_dt(value):
    d = datetime.fromisoformat(value)
    if d.tzinfo is not None:
        return d.astimezone(VN_TZ).replace(tzinfo=None)
    return d


def to_epoch_ms(value):
    d = parse_dt(value) if isinstance(value, str) else value
    return int(d.replace(tzinfo=VN_TZ).timestamp() * 1000)


def to_utc_ics(value):
    d = parse_dt(value) if isinstance(value, str) else value
    return d.replace(tzinfo=VN_TZ).astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def now_str():
    return now_dt().strftime(FMT)


def fmt_dt(value):
    if not value:
        return ""
    try:
        d = parse_dt(value) if isinstance(value, str) else value
    except ValueError:
        return value
    return d.strftime("%H:%M %d/%m/%Y")


def add_months(d, months):
    m = d.month - 1 + months
    year, month = d.year + m // 12, m % 12 + 1
    day = min(d.day, calendar.monthrange(year, month)[1])
    return d.replace(year=year, month=month, day=day)


def next_due(d, repeat):
    if repeat == "daily":
        return d + timedelta(days=1)
    if repeat == "weekly":
        return d + timedelta(weeks=1)
    if repeat == "monthly":
        return add_months(d, 1)
    raise ValueError(repeat)
