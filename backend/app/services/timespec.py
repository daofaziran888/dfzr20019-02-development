"""时间与周期表达解析：采集窗口、采样间隔、采样位对齐。

对外统一使用 UTC 的 naive datetime，并以秒级 ISO 文本持久化，避免同一条
记录在不同接口里出现两种时区写法。
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import re

_DATE_TOKEN = re.compile(
    r"(?P<date>\d{4}[-/]\d{1,2}[-/]\d{1,2})"
    r"(?:[ T](?P<time>\d{1,2}:\d{2}(?::\d{2})?))?"
)
_TIME_TOKEN = re.compile(r"^(?P<h>\d{1,2}):(?P<m>\d{2})(?::(?P<s>\d{2}))?$")
_ENDS = ("~", "～", "至", "到", "—", "–", " - ")


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)


def to_iso(value: datetime) -> str:
    if value.tzinfo is not None:
        value = value.astimezone(timezone.utc).replace(tzinfo=None)
    return value.replace(microsecond=0).isoformat()


def iso_or_none(value: datetime | None) -> str | None:
    return to_iso(value) if value is not None else None


def _base_datetime(base: date | datetime | None = None) -> datetime:
    if isinstance(base, datetime):
        return base.replace(microsecond=0)
    if isinstance(base, date):
        return datetime.combine(base, datetime.min.time())
    return utcnow().replace(hour=0, minute=0, second=0)


def parse_datetime(value, base=None) -> datetime | None:
    """接受日期、日期时间、纯时间；纯时间按 base 的日期补齐。"""
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).replace(tzinfo=None, microsecond=0) \
            if value.tzinfo else value.replace(microsecond=0)
    if isinstance(value, date):
        return datetime.combine(value, datetime.min.time())
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    text = text.replace("年", "-").replace("月", "-").replace("日", " ")
    text = text.replace("/", "-").strip()
    # 纯时间：08:00 / 8:00:30
    match = _TIME_TOKEN.match(text)
    if match:
        anchor = _base_datetime(base)
        return anchor.replace(
            hour=int(match.group("h")),
            minute=int(match.group("m")),
            second=int(match.group("s") or 0),
        )
    normalized = text.replace("T", " ")
    normalized = re.sub(r"\s+", " ", normalized).strip()
    for fmt in (
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%Y-%m-%d",
        "%Y-%m-%dT%H:%M:%S%z",
        "%Y-%m-%d %H:%M:%S%z",
    ):
        try:
            parsed = datetime.strptime(normalized, fmt)
        except ValueError:
            continue
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
        return parsed.replace(microsecond=0)
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed.replace(microsecond=0)


def normalize_slot(value, base=None) -> str | None:
    """把采集时刻归一为采样位 ISO；无法解析返回 None。"""
    parsed = parse_datetime(value, base)
    return to_iso(parsed) if parsed else None


def _end_of_day(day: date) -> datetime:
    return datetime.combine(day, datetime.min.time()).replace(hour=23, minute=59, second=59)


def parse_window(value, base=None) -> tuple[datetime, datetime] | None:
    """解析起止时段；结束只给日期时按当日 23:59:59 处理。

    支持的写法：``2026-09-01 08:00~18:00``、``2026-09-01~2026-09-05``、
    ``08:00-18:00``、``2026-09-01 08:00 至 2026-09-02 09:30``。
    分隔符只在“日期”之后识别，日期内部的 ``-`` 和 ``/`` 不会被误切；
    日期与时间之间的空格也不是分隔符（``2026/9/1 8:00-18:00`` 可用）。
    """
    if not value:
        return None
    if isinstance(value, (tuple, list)) and len(value) == 2:
        start = parse_datetime(value[0], base)
        end = parse_datetime(value[1], base)
        if start is None or end is None:
            return None
        return (start, end) if start <= end else None

    text = str(value).strip()
    if not text:
        return None
    tokens = list(_DATE_TOKEN.finditer(text))
    split = None
    if len(tokens) >= 2:
        between = text[tokens[0].end():tokens[1].start()]
        if any(separator in between for separator in _ENDS):
            split = (tokens[0].group(0).strip(), tokens[1].group(0).strip())
    if split is None and len(tokens) == 1:
        rest = text[tokens[0].end():].strip()
        rest = re.sub(r"^[~～至到—–\-\s]+", "", rest)
        time_tokens = re.findall(r"\d{1,2}:\d{2}(?::\d{2})?", rest)
        if len(time_tokens) >= 2:
            # “2026-09-01 08:00 18:00”形式，开始是完整日期时间，结束是纯时间。
            split = (tokens[0].group(0).strip(), time_tokens[1])
        elif time_tokens:
            split = (tokens[0].group(0).strip(), time_tokens[0])
    if split is None and not tokens:
        times = re.findall(r"\d{1,2}:\d{2}(?::\d{2})?", text)
        if len(times) >= 2:
            split = (times[0], times[1])

    if split is None:
        single = parse_datetime(text, base)
        if single is None:
            return None
        if _TIME_TOKEN.match(text):
            anchor = _base_datetime(base).date()
            return datetime.combine(anchor, single.time()), _end_of_day(anchor)
        return single, _end_of_day(single.date())

    left, right = split
    start = parse_datetime(left, base)
    end = parse_datetime(right, base)
    if start is None or end is None:
        return None
    right_is_time = bool(_TIME_TOKEN.match(right.strip()))
    right_has_time = right_is_time or bool(
        re.search(r"[ T]\d{1,2}:\d{2}", right)
    )
    if not right_has_time:
        end = _end_of_day(end.date())
    elif right_is_time:
        end = end.replace(year=start.year, month=start.month, day=start.day)
    if end <= start and right_is_time:
        end = end + timedelta(days=1)
    if start > end:
        return None
    if start.tzinfo is not None:
        start = start.astimezone(timezone.utc).replace(tzinfo=None)
    if end.tzinfo is not None:
        end = end.astimezone(timezone.utc).replace(tzinfo=None)
    return start.replace(microsecond=0), end.replace(microsecond=0)


_INTERVAL_SUFFIX = {
    "s": 1, "sec": 1, "secs": 1, "second": 1, "seconds": 1, "秒": 1,
    "m": 60, "min": 60, "mins": 60, "minute": 60, "minutes": 60, "分": 60, "分钟": 60,
    "h": 3600, "hr": 3600, "hour": 3600, "hours": 3600, "时": 3600, "小时": 3600,
    "d": 86400, "day": 86400, "days": 86400, "天": 86400,
}


def parse_interval(value) -> int | None:
    """解析采集间隔，统一返回秒数；无法解析或非正数返回 None。"""
    if isinstance(value, (int, float)):
        return int(value) if value > 0 else None
    if value is None:
        return None
    text = str(value).strip().lower().replace(" ", "")
    if not text:
        return None
    if text.isdigit():
        return int(text) if int(text) > 0 else None
    # ISO 8601 时长：PT5M / PT1H30M
    match = re.fullmatch(r"pt(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?", text)
    if match and any(match.groups()):
        return (
            int(match.group(1) or 0) * 3600
            + int(match.group(2) or 0) * 60
            + int(match.group(3) or 0)
        )
    # 时分秒：00:05:00 / 00:05 / 01:30:00
    if ":" in text:
        parts = text.split(":")
        try:
            numbers = [int(part) for part in parts]
        except ValueError:
            return None
        if len(numbers) == 3:
            total = numbers[0] * 3600 + numbers[1] * 60 + numbers[2]
        elif len(numbers) == 2:
            total = numbers[0] * 3600 + numbers[1] * 60
        else:
            return None
        return total if total > 0 else None
    # 60s / 5min / 1小时
    match = re.fullmatch(r"(\d+)([a-z一-鿿]+)", text)
    if match:
        amount, unit = int(match.group(1)), match.group(2)
        factor = _INTERVAL_SUFFIX.get(unit)
        return amount * factor if factor and amount > 0 else None
    return None


_SENSOR_SPLIT = re.compile(r"[,，、;；|\s]+")


def parse_sensors(value) -> list[str]:
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        raw = [str(item).strip() for item in value]
    else:
        text = str(value).strip()
        if text.startswith("[") and text.endswith("]"):
            text = text[1:-1].replace('"', "").replace("'", "")
        raw = _SENSOR_SPLIT.split(text)
    result: list[str] = []
    for item in raw:
        item = item.strip()
        if item and item not in result:
            result.append(item)
    return result


def align_slot(anchor: datetime, interval: int, moment: datetime) -> datetime:
    """返回 anchor 网格上不早于 moment 的第一个采样位。"""
    if moment <= anchor:
        return anchor
    elapsed = int((moment - anchor).total_seconds())
    steps = -(-elapsed // interval)  # ceil
    return anchor + timedelta(seconds=steps * interval)
