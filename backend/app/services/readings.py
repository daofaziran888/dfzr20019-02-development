"""采集读数登记：同一位置只保留一份用于归集，其余保留实际抵达时间。"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from app.services.timespec import normalize_slot, to_iso

SOURCE_GATEWAY = "网关"
SOURCE_BACKFILL = "补采"
ACTIVE_EXCLUDED = ("已撤回",)
CANONICAL = "已归集"
DUPLICATE = "未归集（重复）"


def reading_sensor(row: dict[str, Any]) -> str:
    return str(row.get("传感器编号") or "").strip()


def reading_slot(row: dict[str, Any], base: datetime | None = None) -> str | None:
    values = row.get("采集时刻", row.get("应采时段", row.get("slot")))
    return normalize_slot(values, base)


def is_active(row: dict[str, Any]) -> bool:
    return row.get("status") not in ACTIVE_EXCLUDED and not row.get("已作废")


def participates(row: dict[str, Any]) -> bool:
    if row.get("归集状态") == DUPLICATE:
        return False
    if row.get("参与归集") is False:
        return False
    if row.get("归集状态") is True:
        return True
    return True


def _same_position(row: dict[str, Any], sensor: str, slot: str, base=None) -> bool:
    return (
        is_active(row)
        and reading_sensor(row) == sensor
        and reading_slot(row, base) == slot
        and participates(row)
    )


def canonical_reading(
    rows: list[dict[str, Any]], sensor: str, slot: str, base=None
) -> dict[str, Any] | None:
    matches = [row for row in rows if _same_position(row, sensor, slot, base)]
    if not matches:
        return None

    def rank(row):
        explicit = row.get("参与归集") is True or row.get("归集状态") == CANONICAL
        return (0 if explicit else 1, int(row.get("id", 0)))

    return sorted(matches, key=rank)[0]


def position_readings(
    rows: list[dict[str, Any]], sensor: str, slot: str, base=None
) -> list[dict[str, Any]]:
    """同位置的全部有效读数（含重复），按实际抵达时间排序。"""
    matches = [
        row
        for row in rows
        if is_active(row)
        and reading_sensor(row) == sensor
        and reading_slot(row, base) == slot
    ]
    return sorted(matches, key=lambda row: (str(row.get("到达时刻") or ""), int(row.get("id", 0))))


def next_id(rows: list[dict[str, Any]]) -> int:
    return max((int(row.get("id", 0) or 0) for row in rows), default=0) + 1


def register_reading(
    rows: list[dict[str, Any]],
    values: dict[str, Any],
    *,
    source: str = SOURCE_GATEWAY,
    order_code: str | None = None,
    arrived_at: datetime,
    base: datetime | None = None,
    mark_duplicate: bool = True,
) -> dict[str, Any]:
    """写入一条读数并维护归集标记；返回新条目。

    第一条抵达同位置的读数成为归集读数；之后的读数照常保存，但标记为
    重复，``归集读数编号`` 指回首条，因此两份实际抵达时间都能核对。
    """
    sensor = str(values.get("传感器编号", values.get("sensor", "")) or "").strip()
    raw_slot = values.get(
        "采集时刻", values.get("应采时段", values.get("采样位置", values.get("slot")))
    )
    slot = normalize_slot(raw_slot, base) or str(raw_slot or "").strip()
    first = canonical_reading(rows, sensor, slot, base)
    matches = [
        row
        for row in rows
        if is_active(row)
        and reading_sensor(row) == sensor
        and reading_slot(row, base) == slot
    ]
    entry = {"id": next_id(rows)}
    for field in ("传感器编号", "采集时刻", "数值", "单位", "登记编号", "负责人", "生效版本", "备注说明"):
        entry[field] = values.get(field)
    entry["传感器编号"] = sensor
    entry["采集时刻"] = slot or entry["采集时刻"]
    entry["来源"] = source
    entry["工单编号"] = order_code or values.get("工单编号")
    entry["到达时刻"] = to_iso(arrived_at)
    entry["status"] = values.get("status") or "草稿"
    entry["pending"] = entry["status"] != "已确认"
    entry["abnormal"] = False
    if first is not None:
        entry["参与归集"] = False
        entry["归集状态"] = DUPLICATE if mark_duplicate else "未归集"
        entry["重复读数"] = True
        entry["归集读数编号"] = first.get("id")
    else:
        entry["参与归集"] = True
        entry["归集状态"] = CANONICAL
        entry["重复读数"] = bool(matches)
        entry["归集读数编号"] = entry["id"]
    rows.append(entry)
    return entry


def arrival_summary(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return {
        "id": row.get("id"),
        "传感器编号": reading_sensor(row),
        "采集时刻": row.get("采集时刻"),
        "数值": row.get("数值"),
        "来源": row.get("来源"),
        "工单编号": row.get("工单编号"),
        "到达时刻": row.get("到达时刻"),
        "参与归集": participates(row),
        "归集状态": row.get("归集状态"),
        "重复读数": row.get("重复读数"),
        "归集读数编号": row.get("归集读数编号"),
        "status": row.get("status"),
    }


def readings_for_position(
    rows: list[dict[str, Any]], sensor: str, slot: str, base=None
) -> list[dict[str, Any]]:
    return [arrival_summary(row) for row in position_readings(rows, sensor, slot, base)]
