"""采集计划版本：补采核对按计划编制时的应采时段与采样网格。

计划的修改不覆盖旧版本，而是追加新版本；每个版本记录自己的采集间隔、
起止时段与停采时段。核对缺口时按版本的生效区间取当时的采样网格，所以
把 60 秒改短为 30 秒，调整之前的历史时段仍按 60 秒计算，不会凭空多出漏报。
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from app.services.timespec import (
    parse_interval,
    parse_sensors,
    parse_window,
    to_iso,
    utcnow,
)
from app.store import store

MODULE = "periodic"
VERSIONS_MODULE = "periodic_version"

_STOP_MARKS = (
    "停采时段", "暂停时段", "停用时段", "停采期",
    "停采", "暂停", "停止采集", "停测", "停运",
    "维护停采", "检修停采", "保养停采",
)

_CONFIG_KEYS = ("传感器", "采集间隔", "开始时刻", "结束时刻", "停采时段", "起止时段")
_MAX_STEPS_PER_VERSION = 500_000


def plan_rows() -> list[dict[str, Any]]:
    return store.rows(MODULE)


def version_rows() -> list[dict[str, Any]]:
    return store.rows(VERSIONS_MODULE)


def _plan_sensors(plan: dict[str, Any]) -> list[str]:
    value = plan.get("传感器列表", plan.get("传感器"))
    return parse_sensors(value)


def _stop_texts(plan: dict[str, Any], version: dict[str, Any] | None = None) -> list[str]:
    texts: list[str] = []
    for holder in (plan, version or {}):
        raw = holder.get("停采时段")
        if isinstance(raw, (list, tuple)):
            texts.extend(str(item) for item in raw)
        elif raw:
            texts.append(str(raw))
        for name in ("备注说明", "备注"):
            remark = str(holder.get(name) or "")
            for line in remark.replace("；", "\n").replace(";", "\n").replace("。", "\n").splitlines():
                if any(mark in line for mark in _STOP_MARKS):
                    texts.append(line)
    return texts


def _window_from_text(text: str) -> tuple[datetime, datetime] | None:
    stripped = text.strip()
    for mark in _STOP_MARKS:
        stripped = stripped.replace(mark, " ")
    stripped = stripped.replace("时段", " ").strip(" ：:")
    if not stripped:
        return None
    return parse_window(stripped)


def stop_windows(*holders: dict[str, Any] | None) -> list[tuple[datetime, datetime]]:
    """汇总停采时段；显式的 [开始, 结束] 对和文本描述都支持。"""
    windows: list[tuple[datetime, datetime]] = []
    for holder in holders:
        if not holder:
            continue
        for text in _stop_texts(holder, None):
            if not text.strip():
                continue
            window = _window_from_text(text)
            if window and window[0] <= window[1]:
                windows.append(window)
        explicit = holder.get("停采时段")
        if isinstance(explicit, (list, tuple)):
            # 形如 [["2026-09-01 10:00", "2026-09-01 12:00"]] 或单段两元素。
            if len(explicit) == 2 and all(isinstance(item, str) for item in explicit):
                window = parse_window(explicit)
                if window:
                    windows.append(window)
            else:
                for item in explicit:
                    if isinstance(item, (list, tuple)) and len(item) == 2:
                        window = parse_window(item)
                        if window:
                            windows.append(window)
    return windows


def is_stopped(moment: datetime, windows: list[tuple[datetime, datetime]]) -> bool:
    return any(start <= moment <= end for start, end in windows)


def plan_version_rows(plan_id: int) -> list[dict[str, Any]]:
    return [row for row in version_rows() if row.get("计划编号") == plan_id]


def _version_snapshot(
    plan: dict[str, Any],
    *,
    version_no: int,
    revision: int,
    now: datetime,
    effective_from: datetime | None = None,
) -> dict[str, Any]:
    window = parse_window(plan.get("起止时段"))
    interval = parse_interval(plan.get("采集间隔"))
    sensors = _plan_sensors(plan)
    if effective_from is None:
        effective_from = window[0] if window else now
    if window:
        effective_from = max(window[0], min(effective_from, window[1]))
    return {
        "计划编号": plan["id"],
        "版本号": version_no,
        "修订": revision,
        "计划名称": plan.get("计划名称"),
        "传感器列表": "、".join(sensors),
        "传感器": sensors,
        "采集间隔": interval,
        "采集间隔文本": plan.get("采集间隔"),
        "起止时段": plan.get("起止时段"),
        "开始时刻": to_iso(window[0]) if window else None,
        "结束时刻": to_iso(window[1]) if window else None,
        "停采时段": _stop_texts(plan, None),
        "生效时刻": to_iso(effective_from),
        "status": plan.get("status"),
    }


def ensure_version(
    plan: dict[str, Any],
    *,
    now: datetime | None = None,
    effective_from: datetime | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """返回计划当前版本快照；配置变了（或 force）时生成下一版。"""
    now = now or utcnow()
    rows = plan_version_rows(plan["id"])
    window = parse_window(plan.get("起止时段"))
    if rows and not force:
        last = rows[-1]
        probe = _version_snapshot(
            plan,
            version_no=last.get("版本号", len(rows)) or len(rows),
            revision=last.get("修订", len(rows) - 1),
            now=now,
        )
        if all(last.get(key) == probe.get(key) for key in _CONFIG_KEYS):
            return last
    version_no = (rows[-1].get("版本号", len(rows)) if rows else 0) + 1
    revision = len(rows)
    if effective_from is None and rows:
        # 修改计划从修改时刻起生效：之前的应采时段仍属于上一版本，
        # 因此把间隔调短不会把已经过去的时段重新算成漏报。
        effective_from = now
    snapshot = _version_snapshot(
        plan,
        version_no=version_no,
        revision=revision,
        now=now,
        effective_from=effective_from,
    )
    if rows:
        snapshot["上一版本"] = rows[-1].get("版本号")
    return snapshot


def sync_plan_version(
    plan: dict[str, Any],
    *,
    now: datetime | None = None,
    effective_from: datetime | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """在写入事务内调用：必要时把计划快照追加到版本表。"""
    version = ensure_version(
        plan, now=now, effective_from=effective_from, force=force
    )
    rows = version_rows()
    if any(
        row.get("计划编号") == version.get("计划编号")
        and row.get("版本号") == version.get("版本号")
        and row.get("修订") == version.get("修订")
        for row in rows
    ):
        return next(
            row
            for row in rows
            if row.get("计划编号") == version.get("计划编号")
            and row.get("版本号") == version.get("版本号")
            and row.get("修订") == version.get("修订")
        )
    version["id"] = max((int(row.get("id", 0) or 0) for row in rows), default=0) + 1
    rows.append(version)
    return version


def _plan_versions_for(plan: dict[str, Any], now: datetime) -> list[dict[str, Any]]:
    rows = plan_version_rows(plan["id"])
    if rows:
        return rows
    return [
        _version_snapshot(
            plan, version_no=1, revision=0, now=now,
            effective_from=None,
        )
    ]


def _version_window(version: dict[str, Any]) -> tuple[datetime, datetime] | None:
    if version.get("开始时刻") and version.get("结束时刻"):
        return parse_window((version["开始时刻"], version["结束时刻"]))
    return parse_window(version.get("起止时段"))


def expected_slots(
    version: dict[str, Any],
    now: datetime,
    *,
    upper: datetime | None = None,
) -> list[datetime]:
    """生成版本覆盖到的应采时段，按版本自己的采集间隔与停采时段。

    网格从计划开始时刻起按本版本采集间隔排布；版本生效之前的时段属于
    上一版本，不在这里生成。因此把采集间隔调短后，调整之前的历史时段
    不会被重新算成缺口。
    """
    window = _version_window(version)
    interval = version.get("采集间隔")
    if not window or not interval:
        return []
    anchor, end = window
    effective = parse_window(version.get("生效时刻")) \
        if version.get("生效时刻") else None
    # 版本从生效时刻起按自己的间隔重新起算网格；没有生效时刻则从计划开始起算。
    grid_start = effective[0] if effective else anchor
    limit = min(end, now)
    if upper is not None and upper <= end:
        limit = min(limit, upper)
    if limit < grid_start:
        return []
    stops = stop_windows({}, version)
    last_index = int((limit - grid_start).total_seconds()) // interval
    last_index = min(last_index, _MAX_STEPS_PER_VERSION)
    slots: list[datetime] = []
    for index in range(last_index + 1):
        moment = grid_start + timedelta(seconds=index * interval)
        if moment < grid_start or moment > end:
            continue
        if is_stopped(moment, stops):
            continue
        slots.append(moment)
    return slots


def plan_expected_positions(
    plan: dict[str, Any], now: datetime
) -> list[dict[str, Any]]:
    """按版本逐段返回计划应采位置：sensor + slot + 版本信息。"""
    versions = _plan_versions_for(plan, now)
    global_stops = stop_windows(plan, *versions)
    positions: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for index, version in enumerate(versions):
        window = _version_window(version)
        for slot in expected_slots(version, now, upper=(
            _next_effective(versions, index)
        )):
            if window and slot > window[1]:
                continue
            if is_stopped(slot, global_stops):
                continue
            slot_text = to_iso(slot)
            sensors = version.get("传感器") or parse_sensors(version.get("传感器列表"))
            for sensor in sensors:
                key = (str(sensor), slot_text)
                if key in seen:
                    continue
                seen.add(key)
                positions.append(
                    {
                        "计划编号": plan["id"],
                        "计划名称": plan.get("计划名称"),
                        "计划版本": version.get("版本号"),
                        "传感器编号": str(sensor),
                        "应采时段": slot_text,
                        "采样位置": slot_text,
                    }
                )
    return positions


def _next_effective(versions: list[dict[str, Any]], index: int) -> datetime | None:
    if index + 1 >= len(versions):
        return None
    next_value = parse_window(versions[index + 1].get("生效时刻")) \
        if versions[index + 1].get("生效时刻") else None
    return next_value[0] if next_value else None


def slot_is_expected(
    plan: dict[str, Any], sensor: str, slot: datetime, now: datetime
) -> bool:
    versions = _plan_versions_for(plan, now)
    stops = stop_windows(plan, *versions)
    if is_stopped(slot, stops):
        return False
    for index, version in enumerate(versions):
        window = _version_window(version)
        interval = version.get("采集间隔")
        if not window or not interval:
            continue
        upper = _next_effective(versions, index)
        start, end = window
        effective = parse_window(version.get("生效时刻"))
        if effective:
            start = max(start, effective[0])
        if slot < start or slot > min(end, now):
            continue
        if upper is not None and slot >= upper:
            continue
        if slot <= end and int((slot - start).total_seconds()) % interval == 0:
            version_sensors = version.get("传感器") or parse_sensors(
                version.get("传感器列表")
            )
            if sensor in version_sensors or not version_sensors:
                return True
    return False


def plan_sensors(plan: dict[str, Any]) -> list[str]:
    versions = plan_version_rows(plan["id"])
    sensors: list[str] = []
    for version in versions:
        for sensor in version.get("传感器") or parse_sensors(version.get("传感器列表")):
            if str(sensor) not in sensors:
                sensors.append(str(sensor))
    if not sensors:
        sensors = _plan_sensors(plan)
    return sensors


