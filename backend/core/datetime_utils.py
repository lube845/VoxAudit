"""
Datetime utilities - all datetime operations respect TZ environment variable.
"""
import os
from datetime import datetime, timedelta, timezone


def get_timezone():
    """Get timezone from TZ environment variable, default to Asia/Shanghai."""
    return os.environ.get('TZ', 'Asia/Shanghai')


def _resolve_tz():
    """把 TZ 环境变量解析为 tzinfo，解析失败退化为 UTC。"""
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(get_timezone())
    except Exception:
        return timezone.utc


def parse_day_bound(value):
    """把前端传来的日期参数解析成「当天 00:00:00」的本地时间（naive）。

    接受 'YYYY-MM-DD'、'YYYY-MM-DD HH:mm:ss'、'YYYY-MM-DDTHH:mm:ss' 三种形式。
    时间部分一律丢弃 —— 日期筛选按天粒度，统一由各接口用
    `parse_day_range` 转成「前闭后闭」的区间。
    解析失败返回 None（调用方据此忽略该条件）。
    """
    if not value:
        return None
    text = str(value).strip().replace('/', '-')
    for fmt in ('%Y-%m-%d %H:%M:%S', '%Y-%m-%dT%H:%M:%S', '%Y-%m-%d'):
        try:
            dt = datetime.strptime(text, fmt)
            break
        except ValueError:
            continue
    else:
        return None
    return dt.replace(hour=0, minute=0, second=0, microsecond=0)


def parse_day_range(start_date, end_date):
    """把起止日期解析成前闭后闭的区间边界，返回 (start_dt, end_dt_exclusive)。

    - start_dt：起始日 00:00:00（包含）
    - end_dt_exclusive：结束日的次日 00:00:00，调用方用 `column < end_dt_exclusive`，
      因此结束日当天 00:00:00 ~ 23:59:59 全部计入 —— 即"前闭后闭"。

    两端独立的 None 语义：只传 start 时 end 为 None，反之亦然。
    """
    start_dt = parse_day_bound(start_date)
    end_day = parse_day_bound(end_date)
    end_dt_exclusive = end_day + timedelta(days=1) if end_day is not None else None
    return start_dt, end_dt_exclusive


def get_current_time():
    """
    Get current time respecting TZ environment variable.
    Returns a timezone-aware datetime in the configured timezone.
    """
    tz_name = get_timezone()
    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo(tz_name)
    except Exception:
        tz = timezone.utc
    return datetime.now(tz)


def parse_datetime(dt_string):
    """
    Parse a datetime string and return timezone-aware datetime.
    Handles both naive datetime strings and ISO format.
    """
    if not dt_string:
        return None
    tz_name = get_timezone()
    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo(tz_name)
    except Exception:
        tz = timezone.utc

    if 'Z' in dt_string or '+' in dt_string or dt_string.endswith('+00:00'):
        # ISO format with timezone
        return datetime.fromisoformat(dt_string.replace('Z', '+00:00'))

    # Parse as naive datetime then make it timezone-aware
    from dateutil import parser
    naive_dt = parser.parse(dt_string)
    return naive_dt.replace(tzinfo=tz)


def format_date(dt, fmt='%Y-%m-%d %H:%M:%S'):
    """Format a datetime object respecting TZ."""
    if dt is None:
        return ''
    return dt.strftime(fmt)