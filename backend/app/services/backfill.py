"""补采工单：按传感器与应采时段建单，同一位置只有一张有效工单。

并发要点：值班员发单、网关写入读数与采集端回传结果都在 ``Store.edit`` 的
``BEGIN IMMEDIATE`` 事务里读取/写入相关模块。SQLite 写事务串行化，后到的
一方能看到先提交的结果，因此不会出现“工单与读数各记一份”的双重归集。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from app.services.plan import (
    plan_rows,
    plan_sensors,
    slot_is_expected,
    plan_expected_positions,
)
from app.services.readings import (
    arrival_summary,
    canonical_reading,
    position_readings,
    reading_slot,
    register_reading,
    SOURCE_BACKFILL,
    SOURCE_GATEWAY,
)
from app.services.timespec import (
    normalize_slot,
    parse_window,
    to_iso,
    utcnow,
)
from app.store import store

MODULE = "backfill_order"
READINGS_MODULE = "raw_reading"
EVENTS_MODULE = "event_log"
PLAN_MODULE = "periodic"

STATUS_OPEN = "待补采"
STATUS_DISPATCHED = "已派发"
STATUS_DONE = "已结案"
STATUS_REOPENED = "已重开"
ACTIVE_STATUSES = (STATUS_OPEN, STATUS_DISPATCHED, STATUS_REOPENED)
DONE_STATUSES = (STATUS_DONE,)
FINAL_STATUS = STATUS_DONE

RESOLUTION_SATISFIED = "已满足"
RESOLUTION_REQUIRED = "仍需采集"


def now_or(value: datetime | None) -> datetime:
    return value or utcnow()


def _next_id(rows: list[dict[str, Any]]) -> int:
    return max((int(row.get("id", 0) or 0) for row in rows), default=0) + 1


def _order_code(order_id: int) -> str:
    return f"BF-{order_id:06d}"


def _close_code(order_id: int) -> str:
    return f"CL-{order_id:06d}"


def _position_key(sensor, slot_text) -> tuple[str, str]:
    return str(sensor or "").strip(), str(slot_text or "").strip()


def order_rows() -> list[dict[str, Any]]:
    return store.rows(MODULE)


def active_order_for(
    rows: list[dict[str, Any]], sensor: str, slot_text: str
) -> dict[str, Any] | None:
    key = _position_key(sensor, slot_text)
    for row in rows:
        if row.get("作废"):
            continue
        if _position_key(row.get("传感器编号"), row.get("应采时段")) != key:
            continue
        if row.get("status") in ACTIVE_STATUSES:
            return row
    return None


def any_order_for(
    rows: list[dict[str, Any]], sensor: str, slot_text: str
) -> dict[str, Any] | None:
    key = _position_key(sensor, slot_text)
    matches = [
        row
        for row in rows
        if not row.get("作废")
        and _position_key(row.get("传感器编号"), row.get("应采时段")) == key
    ]
    return matches[-1] if matches else None


def find_order(order_ref) -> dict[str, Any] | None:
    text = str(order_ref).strip()
    for row in order_rows():
        if str(row.get("工单编号")) == text:
            return row
        if str(row.get("id")) == text:
            return row
    if text.isdigit():
        return next(
            (row for row in order_rows() if row.get("id") == int(text)),
            None,
        )
    return None


def order_payload(order: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": order.get("id"),
        "工单编号": order.get("工单编号"),
        "传感器编号": order.get("传感器编号"),
        "应采时段": order.get("应采时段"),
        "采样位置": order.get("应采时段"),
        "计划编号": order.get("计划编号"),
        "计划名称": order.get("计划名称"),
        "status": order.get("status"),
        "工单状态": order.get("status"),
        "申请人": order.get("申请人"),
        "备注说明": order.get("备注说明"),
        "创建时刻": order.get("创建时刻"),
        "派发时刻": order.get("派发时刻"),
        "结案时刻": order.get("结案时刻"),
        "结案编号": order.get("结案编号"),
        "实采值": order.get("实采值"),
        "数值": order.get("实采值"),
        "办理结果": order.get("办理结果"),
        "办理说明": order.get("办理说明"),
        "读数编号": order.get("读数编号"),
        "参与归集": order.get("参与归集"),
        "归集读数编号": order.get("归集读数编号"),
        "重开次数": order.get("重开次数"),
        "结案历史": list(order.get("结案历史") or []),
        "读数": order.get("读数") or [],
        "pending": order.get("pending"),
        "abnormal": order.get("abnormal"),
    }


def _plan_for_position(
    plans: list[dict[str, Any]], sensor: str, slot: datetime, now: datetime
) -> tuple[dict[str, Any] | None, bool]:
    """定位覆盖该位置的计划；返回(计划, 是否恰好在应采网格上)。"""
    for plan in plans:
        if sensor not in plan_sensors(plan):
            continue
        if slot_is_expected(plan, sensor, slot, now):
            return plan, True
    for plan in plans:
        if sensor in plan_sensors(plan):
            return plan, False
    return None, False


def _reading_index(
    readings: list[dict[str, Any]],
) -> dict[tuple[str, str], dict[str, Any]]:
    index: dict[tuple[str, str], dict[str, Any]] = {}
    for row in readings:
        sensor = str(row.get("传感器编号") or "").strip()
        slot = reading_slot(row)
        if not sensor or not slot:
            continue
        if canonical_reading([row], sensor, slot) is None:
            continue
        index.setdefault((sensor, slot), row)
    return index


def detect_gaps(
    *,
    plan_id: int | None = None,
    sensor: str | None = None,
    since: str | None = None,
    until: str | None = None,
    now: datetime | None = None,
    include_with_orders: bool = True,
) -> dict[str, Any]:
    """按计划应采时段核对缺口：按传感器分组，标出漏报时段与工单情况。"""
    now = now_or(now)
    plans = [plan for plan in plan_rows() if plan.get("status") != "已撤回"]
    if plan_id is not None:
        plans = [
            plan
            for plan in plans
            if int(plan.get("id", 0) or 0) == int(plan_id)
        ]
    readings = store.rows(READINGS_MODULE)
    orders = store.rows(MODULE)
    readings_index = _reading_index(readings)
    since_window = parse_window(since) if since else None
    until_window = parse_window(until) if until else None
    since_dt = since_window[0] if since_window else None
    until_dt = until_window[1] if until_window else None

    groups: dict[str, list[dict[str, Any]]] = {}
    for plan in plans:
        positions = [
            position
            for position in plan_expected_positions(plan, now)
            if not sensor or position["传感器编号"] == sensor
        ]
        for position in positions:
            name = position["传感器编号"]
            slot_text = position["应采时段"]
            slot_dt = datetime.fromisoformat(slot_text)
            if since_dt and slot_dt < since_dt:
                continue
            if until_dt and slot_dt > until_dt:
                continue
            if (name, slot_text) in readings_index:
                continue
            order = active_order_for(orders, name, slot_text) \
                or any_order_for(orders, name, slot_text)
            if not include_with_orders and order is not None \
                    and order.get("status") == STATUS_DONE:
                continue
            groups.setdefault(name, []).append(
                {
                    "传感器编号": name,
                    "应采时段": slot_text,
                    "采样位置": slot_text,
                    "计划编号": plan.get("id"),
                    "计划名称": plan.get("计划名称"),
                    "计划版本": position.get("计划版本"),
                    "工单编号": order.get("工单编号") if order else None,
                    "工单状态": order.get("status") if order else None,
                    "工单ID": order.get("id") if order else None,
                    "已有工单": order is not None,
                    "缺口状态": "已有工单" if order is not None else "待发单",
                    "可补采": True,
                }
            )

    sensors = []
    for name in sorted(groups):
        items = sorted(groups[name], key=lambda item: item["应采时段"])
        sensors.append(
            {
                "传感器编号": name,
                "缺口数": len(items),
                "已有工单缺口数": sum(1 for item in items if item["已有工单"]),
                "待发单缺口数": sum(1 for item in items if not item["已有工单"]),
                "缺口时段": items,
            }
        )
    total = sum(item["缺口数"] for item in sensors)
    with_order = sum(item["已有工单缺口数"] for item in sensors)
    return {
        "generated_at": to_iso(now),
        "plan_ids": [plan.get("id") for plan in plans],
        "counts": {
            "缺口数": total,
            "已有工单": with_order,
            "待发单": total - with_order,
            "传感器数": len(sensors),
        },
        "sensors": sensors,
    }


def gap_detail(sensor: str, slot_text: str, *, now: datetime | None = None) -> dict[str, Any] | None:
    now = now_or(now)
    if canonical_reading(store.rows(READINGS_MODULE), sensor, slot_text) is not None:
        return None
    plan, on_grid = _plan_for_position(
        plan_rows(), sensor, datetime.fromisoformat(slot_text), now
    )
    if plan is None or not on_grid:
        return None
    order = any_order_for(order_rows(), sensor, slot_text)
    return {
        "传感器编号": sensor,
        "应采时段": slot_text,
        "计划编号": plan.get("id"),
        "计划名称": plan.get("计划名称"),
        "工单编号": order.get("工单编号") if order else None,
        "工单状态": order.get("status") if order else None,
        "已有工单": order is not None,
    }


def _make_order(
    rows: list[dict[str, Any]],
    *,
    sensor: str,
    slot_text: str,
    plan: dict[str, Any] | None,
    requester: str | None,
    remark: str | None,
    now: datetime,
) -> dict[str, Any]:
    order_id = _next_id(rows)
    order = {
        "id": order_id,
        "工单编号": _order_code(order_id),
        "传感器编号": sensor,
        "应采时段": slot_text,
        "计划编号": plan.get("id") if plan else None,
        "计划名称": plan.get("计划名称") if plan else None,
        "status": STATUS_OPEN,
        "工单状态": STATUS_OPEN,
        "申请人": requester,
        "备注说明": remark,
        "创建时刻": to_iso(now),
        "派发时刻": None,
        "结案时刻": None,
        "实采值": None,
        "结案编号": None,
        "办理结果": None,
        "办理说明": None,
        "读数编号": None,
        "重开次数": 0,
        "结案历史": [],
        "pending": True,
        "abnormal": False,
    }
    rows.append(order)
    return order


def create_orders(
    selections: list[dict[str, Any]],
    *,
    requester: str | None = None,
    remark: str | None = None,
    now: datetime | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """按选中的缺口批量建单；返回(新建工单, 被拒绝条目)。

    同一传感器 + 应采时段只允许一张未结案工单；已结案位置不重复建单。
    建单前在同一写事务里核对归集读数，避免与网关并发补报双重归集。
    """
    now = now_or(now)
    created: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    with store.edit(MODULE, READINGS_MODULE, PLAN_MODULE) as records:
        orders = records[MODULE]
        readings = records[READINGS_MODULE]
        plans = [
            plan for plan in records[PLAN_MODULE] if plan.get("status") != "已撤回"
        ]
        for selection in selections:
            sensor = str(
                selection.get("传感器编号", selection.get("sensor", "")) or ""
            ).strip()
            raw_slot = selection.get(
                "应采时段", selection.get("采样位置", selection.get("slot"))
            )
            slot_text = normalize_slot(raw_slot)
            if not sensor or not slot_text:
                rejected.append(
                    {**selection, "原因": "缺少传感器编号或应采时段"}
                )
                continue
            existing = active_order_for(orders, sensor, slot_text)
            if existing is not None:
                rejected.append(
                    {
                        **selection,
                        "原因": "同一位置已有未结案工单",
                        "工单编号": existing.get("工单编号"),
                        "工单状态": existing.get("status"),
                        "已有工单": True,
                    }
                )
                continue
            closed = next(
                (
                    row
                    for row in orders
                    if not row.get("作废")
                    and _position_key(row.get("传感器编号"), row.get("应采时段"))
                    == (sensor, slot_text)
                    and row.get("status") == STATUS_DONE
                ),
                None,
            )
            if closed is not None:
                rejected.append(
                    {
                        **selection,
                        "原因": "该位置补采已结案",
                        "工单编号": closed.get("工单编号"),
                        "结案编号": closed.get("结案编号"),
                        "已有工单": True,
                    }
                )
                continue
            if canonical_reading(readings, sensor, slot_text) is not None:
                rejected.append({**selection, "原因": "该位置已有归集读数"})
                continue
            plan, on_grid = _plan_for_position(
                plans, sensor, datetime.fromisoformat(slot_text), now
            )
            if plan is None:
                rejected.append({**selection, "原因": "该位置不在任何采集计划中"})
                continue
            if not on_grid:
                rejected.append(
                    {**selection, "原因": "该采样位不在计划的应采时段"}
                )
                continue
            created.append(
                _make_order(
                    orders,
                    sensor=sensor,
                    slot_text=slot_text,
                    plan=plan,
                    requester=requester,
                    remark=remark,
                    now=now,
                )
            )
    return created, rejected


def _append_event(
    records: dict[str, list[dict[str, Any]]], description: str, now: datetime
) -> None:
    events = records.get(EVENTS_MODULE)
    if events is None:
        return
    events.append(
        {
            "id": _next_id(events),
            "事件类型": "补采工单",
            "涉及链路": "采集补采",
            "事件描述": description,
            "记录时刻": to_iso(now),
            "status": "草稿",
            "pending": True,
            "abnormal": False,
        }
    )


def dispatch_order(
    order_ref, *, now: datetime | None = None, worker: str | None = None
) -> tuple[dict[str, Any] | None, str]:
    """把工单交给采集端；已结案工单保持结案值。"""
    now = now_or(now)
    with store.edit(MODULE) as records:
        order = find_order_in(records[MODULE], order_ref)
        if order is None:
            return None, f"补采工单 {order_ref} 不存在或已归档"
        if order.get("status") == STATUS_DONE:
            return order_payload(order), "该工单已结案，不再派发"
        if order.get("status") == STATUS_DISPATCHED:
            return order_payload(order), "该工单已派发，等待采集端回传"
        order["status"] = STATUS_DISPATCHED
        order["工单状态"] = STATUS_DISPATCHED
        order["派发时刻"] = to_iso(now)
        order["领取方"] = worker or order.get("领取方")
        order["pending"] = True
        return order_payload(order), "补采工单已交给采集端"


def find_order_in(rows: list[dict[str, Any]], order_ref) -> dict[str, Any] | None:
    text = str(order_ref).strip()
    for row in rows:
        if str(row.get("工单编号")) == text:
            return row
    for row in rows:
        if str(row.get("id")) == text:
            return row
    if text.isdigit():
        for row in rows:
            if row.get("id") == int(text):
                return row
    return None


def _has_backfill_reading(
    readings: list[dict[str, Any]], order: dict[str, Any]
) -> dict[str, Any] | None:
    for row in readings:
        if str(row.get("工单编号") or "") == str(order.get("工单编号") or "") \
                and row.get("来源") == SOURCE_BACKFILL \
                and row.get("status") not in ("已撤回",):
            return row
    return None


def submit_backfill(
    order_ref,
    *,
    sensor: str | None = None,
    slot_value=None,
    value: str | None = None,
    operator: str | None = None,
    remark: str | None = None,
    arrived_at: datetime | None = None,
) -> tuple[dict[str, Any] | None, str, int]:
    """采集端提交补采结果：核对工单、登记读数、结案；重复提交幂等。

    返回(响应体, 消息, HTTP 状态)。响应体始终带 ``结案编号`` 与 ``实采值``，
    即使原网关后来迟到或请求被重发。
    """
    arrived_at = now_or(arrived_at)
    with store.edit(MODULE, READINGS_MODULE, EVENTS_MODULE) as records:
        orders = records[MODULE]
        readings = records[READINGS_MODULE]
        order = find_order_in(orders, order_ref)
        if order is None:
            return None, f"补采工单 {order_ref} 不存在或已归档", 404
        mismatch = verify_order_position(order, sensor, slot_value)
        if mismatch:
            return None, mismatch, 409
        if value is None or not str(value).strip():
            return None, "缺少实采值", 422
        value_text = str(value).strip()
        number = order.get("工单编号")
        existing_reading = _has_backfill_reading(readings, order)
        if order.get("status") == STATUS_DONE:
            canonical = canonical_reading(
                readings, str(order.get("传感器编号")), str(order.get("应采时段"))
            )
            return (
                {
                    "ok": True,
                    "message": "工单已结案，返回本次实采值与结案编号",
                    "entry": order_payload(order),
                    "order": order_payload(order),
                    "结案编号": order.get("结案编号"),
                    "实采值": order.get("实采值"),
                    "数值": order.get("实采值"),
                    "读数编号": order.get("读数编号"),
                    "归集读数编号": canonical.get("id") if canonical else None,
                    "重复提交": True,
                    "最近提交值": value_text,
                },
                "该工单已结案",
                200,
            )

        # 先登记补采读数再读归集读数：读数表在加锁事务里可能已被网关写入，
        # 补采读数因此只做重复副本，仍记录本次实际抵达时间。
        entry = existing_reading
        if entry is None:
            entry = register_reading(
                readings,
                {
                    "传感器编号": order.get("传感器编号"),
                    "采集时刻": order.get("应采时段"),
                    "数值": value_text,
                    "单位": order.get("单位"),
                    "负责人": operator,
                    "备注说明": remark,
                    "status": "已确认",
                },
                source=SOURCE_BACKFILL,
                order_code=number,
                arrived_at=arrived_at,
            )
        canonical = canonical_reading(
            readings, str(order.get("传感器编号")), str(order.get("应采时段"))
        )
        if existing_reading is not None:
            # 重复提交：沿用首次结案的实采值与结案编号，不覆盖。
            value_text = str(order.get("实采值") or value_text)
        order["status"] = STATUS_DONE
        order["工单状态"] = STATUS_DONE
        order["结案时刻"] = to_iso(arrived_at)
        order["结案编号"] = _close_code(int(order.get("id", 0)))
        order["实采值"] = value_text
        order["办理结果"] = RESOLUTION_SATISFIED
        order["办理说明"] = "补采读数已抵达，缺口满足"
        order["办理人"] = operator
        order["pending"] = False
        if remark:
            order["办理备注"] = remark
        order["读数编号"] = entry.get("id") if entry else None
        order["参与归集"] = entry.get("参与归集") if entry else None
        order["归集读数编号"] = canonical.get("id") if canonical else None
        if canonical is not None:
            order["办理说明"] = (
                f"补采读数已抵达，归集读数 {canonical.get('id')}"
            )
        _append_event(
            records,
            f"{number} 采集端回传实采值 {value_text}，工单结案 "
            f"{order.get('结案编号')}",
            arrived_at,
        )
        return (
            {
                "ok": True,
                "message": "补采结果已登记并结案",
                "entry": order_payload(order),
                "order": order_payload(order),
                "结案编号": order.get("结案编号"),
                "实采值": order.get("实采值"),
                "数值": order.get("实采值"),
                "读数编号": entry.get("id") if entry else None,
                "参与归集": entry.get("参与归集") if entry else None,
                "归集读数编号": canonical.get("id") if canonical else None,
                "重复提交": existing_reading is not None,
            },
            "补采结果已登记并结案",
            200,
        )


def verify_order_position(
    order: dict[str, Any], sensor: str | None, slot_value
) -> str | None:
    """采集读数补采入口的核对：设备与采样位置必须与工单一致。"""
    order_sensor = str(order.get("传感器编号") or "").strip()
    if sensor is not None and str(sensor).strip() != order_sensor:
        return "设备编号与工单不符"
    if slot_value is not None:
        slot = normalize_slot(slot_value)
        if slot is None:
            return "采样位置无法解析"
        if slot != str(order.get("应采时段")):
            return "采样位置与工单不符"
    return None


def resolution_for(order: dict[str, Any]) -> dict[str, Any]:
    """按归集读数判断该位置是否已满足，不受重复读数影响。"""
    readings = store.rows(READINGS_MODULE)
    sensor = str(order.get("传感器编号") or "")
    slot_text = str(order.get("应采时段") or "")
    canonical = canonical_reading(readings, sensor, slot_text)
    readings_at = position_readings(readings, sensor, slot_text)
    if canonical is not None:
        return {
            "办理结果": RESOLUTION_SATISFIED,
            "办理说明": f"归集读数 {canonical.get('id')} 已覆盖该位置",
            "实采值": canonical.get("数值"),
            "读数编号": canonical.get("id"),
            "读数": [arrival_summary(row) for row in readings_at],
        }
    return {
        "办理结果": RESOLUTION_REQUIRED,
        "办理说明": "该位置仍无归集读数，需要继续采集",
        "实采值": order.get("实采值"),
        "读数编号": order.get("读数编号"),
        "读数": [arrival_summary(row) for row in readings_at],
    }


def reopen_order(
    order_ref,
    *,
    operator: str | None = None,
    remark: str | None = None,
    now: datetime | None = None,
) -> tuple[dict[str, Any] | None, str, int]:
    """值班员重开缺口：返回办理结果，已满足时不再生成新的派单。"""
    now = now_or(now)
    with store.edit(MODULE, EVENTS_MODULE) as records:
        order = find_order_in(records[MODULE], order_ref)
        if order is None:
            return None, f"补采工单 {order_ref} 不存在或已归档", 404
        resolution = resolution_for(order)
        result = resolution["办理结果"]
        order["办理结果"] = result
        order["办理说明"] = resolution["办理说明"]
        if result == RESOLUTION_SATISFIED:
            # 缺口已经满足：不重开、不派第二张单，只把核对结果留在工单上。
            order["最后核对时刻"] = to_iso(now)
            order["pending"] = order.get("status") != STATUS_DONE
            payload = {
                "ok": True,
                "message": "缺口已满足，无需重新派单",
                "entry": order_payload(order),
                "order": order_payload(order),
                "办理结果": RESOLUTION_SATISFIED,
                "已满足": True,
                "需再次采集": False,
                "需再次派单": False,
                "读数": resolution["读数"],
            }
            return payload, "缺口已满足，无需重新派单", 200

        if order.get("status") == STATUS_DONE:
            order.setdefault("结案历史", []).append(
                {
                    "结案编号": order.get("结案编号"),
                    "实采值": order.get("实采值"),
                    "结案时刻": order.get("结案时刻"),
                    "办理结果": RESOLUTION_SATISFIED,
                }
            )
            order["结案编号"] = None
            order["结案时刻"] = None
            order["实采值"] = None
            order["读数编号"] = None
        order["status"] = STATUS_REOPENED
        order["工单状态"] = STATUS_REOPENED
        order["重开次数"] = int(order.get("重开次数") or 0) + 1
        order["最后重开时刻"] = to_iso(now)
        order["重开人"] = operator
        if remark:
            order["重开说明"] = remark
        order["pending"] = True
        _append_event(
            records,
            f"{order.get('工单编号')} 重开缺口，办理结果：{result}",
            now,
        )
        payload = {
            "ok": True,
            "message": "缺口仍需采集，已重开且沿用原工单",
            "entry": order_payload(order),
            "order": order_payload(order),
            "办理结果": result,
            "已满足": False,
            "需再次采集": True,
            "需再次派单": True,
            "读数": resolution["读数"],
        }
        return payload, "缺口仍需采集，已重开且沿用原工单", 200


def reopen_preview(order_ref) -> tuple[dict[str, Any] | None, str, int]:
    order = find_order(order_ref)
    if order is None:
        return None, f"补采工单 {order_ref} 不存在或已归档", 404
    resolution = resolution_for(order)
    return (
        {
            "ok": True,
            "message": "已按归集读数核对办理结果",
            "entry": order_payload(order),
            "order": order_payload(order),
            "办理结果": resolution["办理结果"],
            "已满足": resolution["办理结果"] == RESOLUTION_SATISFIED,
            "需再次采集": resolution["办理结果"] == RESOLUTION_REQUIRED,
            "读数": resolution["读数"],
        },
        "已按归集读数核对办理结果",
        200,
    )


def order_detail(order_ref) -> dict[str, Any] | None:
    order = find_order(order_ref)
    if order is None:
        return None
    payload = order_payload(order)
    readings = store.rows(READINGS_MODULE)
    payload["读数"] = [
        arrival_summary(row)
        for row in position_readings(
            readings, str(order.get("传感器编号")), str(order.get("应采时段"))
        )
    ]
    payload["办理结果"] = order.get("办理结果") or (
        RESOLUTION_SATISFIED
        if canonical_reading(
            readings, str(order.get("传感器编号")), str(order.get("应采时段"))
        )
        else RESOLUTION_REQUIRED
    )
    return payload


def record_gateway_reading(
    values: dict[str, Any], *, arrived_at: datetime | None = None
) -> tuple[dict[str, Any] | None, list[str]]:
    """网关写读数：登记归集标记，并在读数抵达时结案同位置工单。"""
    arrived_at = now_or(arrived_at)
    missing = [
        field
        for field in ("传感器编号", "采集时刻", "数值")
        if not str(values.get(field) or "").strip()
    ]
    if missing:
        return None, missing
    with store.edit(READINGS_MODULE, MODULE, EVENTS_MODULE) as records:
        return register_gateway(records, values, arrived_at)


def register_gateway(
    records: dict[str, list[dict[str, Any]]],
    values: dict[str, Any],
    arrived_at: datetime,
) -> tuple[dict[str, Any], list[str]]:
    """在调用方已开启的写事务里登记网关读数并结案同位置工单。"""
    readings = records[READINGS_MODULE]
    entry = register_reading(
        readings,
        values,
        source=SOURCE_GATEWAY,
        arrived_at=arrived_at,
    )
    sensor = str(entry.get("传感器编号") or "")
    slot_text = str(entry.get("采集时刻") or "")
    for order in records[MODULE]:
        same_position = _position_key(
            order.get("传感器编号"), order.get("应采时段")
        ) == (sensor, slot_text)
        if order.get("status") != STATUS_DONE and not order.get("作废") and same_position:
            canonical = canonical_reading(readings, sensor, slot_text)
            order["status"] = STATUS_DONE
            order["工单状态"] = STATUS_DONE
            order["结案时刻"] = entry.get("到达时刻") or to_iso(arrived_at)
            order["结案编号"] = _close_code(int(order.get("id", 0)))
            order["实采值"] = canonical.get("数值") if canonical else entry.get("数值")
            order["读数编号"] = canonical.get("id") if canonical else entry.get("id")
            order["办理结果"] = RESOLUTION_SATISFIED
            order["办理说明"] = "网关读数已抵达，缺口满足"
            order["pending"] = False
            _append_event(
                records,
                f"{order.get('工单编号')} 网关读数抵达，自动结案",
                arrived_at,
            )
    return entry, []
