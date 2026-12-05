"""补采看板与工单路由：缺口核对、发单、派发、回传、重开。"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from app.services import backfill as backfill_service
from app.services.timespec import normalize_slot

router = APIRouter(prefix="/api/backfill", tags=["采集补采"])


class Selection(BaseModel):
    sensor: str | None = Field(default=None, alias="传感器编号")
    slot: str | None = Field(default=None, alias="应采时段")
    position: str | None = Field(default=None, alias="采样位置")

    model_config = {"populate_by_name": True, "extra": "allow"}

    def as_dict(self) -> dict[str, Any]:
        return self.model_dump(by_alias=True, exclude_none=True)


class CreateOrders(BaseModel):
    selections: list[Selection] = Field(default_factory=list)
    requester: str | None = Field(default=None, alias="申请人")
    remark: str | None = Field(default=None, alias="备注说明")
    dispatch: bool = False

    model_config = {"populate_by_name": True, "extra": "allow"}


class DispatchPayload(BaseModel):
    worker: str | None = Field(default=None, alias="领取方")
    selections: list[Selection] = Field(default_factory=list)
    requester: str | None = Field(default=None, alias="申请人")
    remark: str | None = Field(default=None, alias="备注说明")

    model_config = {"populate_by_name": True, "extra": "allow"}


class ResultPayload(BaseModel):
    sensor: str | None = Field(default=None, alias="传感器编号")
    slot: str | None = Field(default=None, alias="采样位置")
    expected: str | None = Field(default=None, alias="应采时段")
    value: str | None = Field(default=None, alias="实采值")
    operator: str | None = Field(default=None, alias="办理人")
    remark: str | None = Field(default=None, alias="备注说明")
    arrived_at: str | None = Field(default=None, alias="到达时刻")

    model_config = {"populate_by_name": True, "extra": "allow"}

    def slot_value(self):
        extra = self.model_extra or {}
        return self.slot or self.expected or extra.get("采集时刻")

    def as_dict(self) -> dict[str, Any]:
        return self.model_dump(by_alias=True, exclude_none=True)


class ReopenPayload(BaseModel):
    operator: str | None = Field(default=None, alias="办理人")
    remark: str | None = Field(default=None, alias="备注说明")

    model_config = {"populate_by_name": True, "extra": "allow"}


class BackfillReadingPayload(BaseModel):
    order: str = Field(alias="工单编号")
    sensor: str | None = Field(default=None, alias="传感器编号")
    slot: str | None = Field(default=None, alias="采样位置")
    value: str = Field(alias="实采值")
    operator: str | None = Field(default=None, alias="办理人")
    remark: str | None = Field(default=None, alias="备注说明")
    arrived_at: str | None = Field(default=None, alias="到达时刻")

    model_config = {"populate_by_name": True, "extra": "allow"}


def _page(items: list[dict[str, Any]], page: int, size: int) -> dict[str, Any]:
    start = (page - 1) * size
    return {
        "items": items[start:start + size],
        "total": len(items),
        "page": page,
        "size": size,
    }


def _created_response(created, rejected, dispatched=None):
    payload = {
        "ok": bool(created) or not rejected,
        "message": (
            f"已建补采工单 {len(created)} 张"
            if created else "没有可建的缺口"
        ),
        "created": [backfill_service.order_payload(order) for order in created],
        "rejected": rejected,
        "orders": [backfill_service.order_payload(order) for order in created],
    }
    if dispatched is not None:
        payload["dispatched"] = [backfill_service.order_payload(order) for order in dispatched]
        payload["message"] = (
            f"已建并派发补采工单 {len(dispatched)} 张"
            if dispatched else payload["message"]
        )
    return payload


@router.get("/gaps", summary="按计划查看采集缺口看板")
def gaps(
    plan_id: int | None = Query(default=None, alias="plan_id"),
    sensor: str | None = Query(default=None, alias="传感器编号"),
    since: str | None = Query(default=None, alias="起"),
    until: str | None = Query(default=None, alias="止"),
    include_with_orders: bool = Query(default=True),
) -> dict[str, Any]:
    return backfill_service.detect_gaps(
        plan_id=plan_id,
        sensor=sensor,
        since=since,
        until=until,
        include_with_orders=include_with_orders,
    )


@router.get("/gaps/{sensor}/{slot:path}", summary="核对单个采样位置")
def gap_position(sensor: str, slot: str) -> dict[str, Any]:
    detail = backfill_service.gap_detail(sensor, normalize_slot(slot) or slot)
    if detail is None:
        raise HTTPException(404, "该位置没有缺口（已有归集读数或不在应采时段）")
    return detail


@router.post("/orders", status_code=201, summary="按选中的缺口建补采工单")
def create_orders(payload: CreateOrders) -> dict[str, Any]:
    selections = [item.as_dict() for item in payload.selections]
    if not selections:
        raise HTTPException(422, "至少选择一个缺口")
    created, rejected = backfill_service.create_orders(
        selections,
        requester=payload.requester,
        remark=payload.remark,
    )
    dispatched = []
    if payload.dispatch:
        for order in created:
            updated, _ = backfill_service.dispatch_order(order.get("id"))
            if updated:
                dispatched.append(updated)
    payload_out = _created_response(created, rejected, dispatched if payload.dispatch else None)
    if not created and rejected:
        # 全部被拒绝时仍返回明细，便于看板提示；HTTP 状态保持 201 以避免
        # 客户端把“已有工单”误解为服务端错误。
        payload_out["ok"] = False
    return payload_out


@router.post("/dispatch", summary="建单并交给采集端重采")
def dispatch_selected(payload: DispatchPayload) -> dict[str, Any]:
    selections = [item.as_dict() for item in payload.selections]
    created, rejected = backfill_service.create_orders(
        selections,
        requester=payload.requester,
        remark=payload.remark,
    )
    dispatched = []
    for order in created:
        updated, _ = backfill_service.dispatch_order(order.get("id"), worker=payload.worker)
        if updated:
            dispatched.append(updated)
    return _created_response(created, rejected, dispatched)


@router.get("/orders", summary="补采工单列表")
def list_orders(
    sensor: str | None = Query(default=None, alias="传感器编号"),
    status: str | None = Query(default=None, alias="工单状态"),
    plan_id: int | None = Query(default=None, alias="计划编号"),
    page: int = Query(default=1, ge=1),
    size: int = Query(default=100, ge=1, le=500),
) -> dict[str, Any]:
    rows = list(backfill_service.order_rows())
    if sensor:
        rows = [row for row in rows if row.get("传感器编号") == sensor]
    if status:
        rows = [row for row in rows if row.get("status") == status]
    if plan_id is not None:
        rows = [row for row in rows if row.get("计划编号") == plan_id]
    rows.sort(key=lambda row: int(row.get("id", 0) or 0), reverse=True)
    items = [backfill_service.order_payload(row) for row in rows]
    return _page(items, page, size)


@router.get("/orders/{order_ref}", summary="补采工单详情")
def get_order(order_ref: str) -> dict[str, Any]:
    detail = backfill_service.order_detail(order_ref)
    if detail is None:
        raise HTTPException(404, "补采工单不存在或已归档")
    return detail


@router.post("/orders/{order_ref}/dispatch", summary="派发补采工单")
def dispatch(order_ref: str, payload: DispatchPayload | None = None) -> dict[str, Any]:
    order, message = backfill_service.dispatch_order(
        order_ref, worker=(payload.worker if payload else None)
    )
    if order is None:
        raise HTTPException(404, message)
    return {"ok": True, "message": message, "order": order, "entry": order}


@router.post("/orders/{order_ref}/result", summary="采集端提交补采结果")
def submit_result(order_ref: str, payload: ResultPayload) -> dict[str, Any]:
    arrived = None
    if payload.arrived_at:
        from app.services.timespec import parse_datetime

        arrived = parse_datetime(payload.arrived_at)
        if arrived is None:
            raise HTTPException(422, "到达时刻无法解析")
    order, message, status = backfill_service.submit_backfill(
        order_ref,
        sensor=payload.sensor,
        slot_value=payload.slot_value(),
        value=payload.value,
        operator=payload.operator,
        remark=payload.remark,
        arrived_at=arrived,
    )
    if order is None:
        raise HTTPException(status, message)
    if status != 200:
        raise HTTPException(status, message)
    return order


@router.get("/orders/{order_ref}/resolution", summary="核对重开办理结果")
def resolution(order_ref: str) -> dict[str, Any]:
    payload, message, status = backfill_service.reopen_preview(order_ref)
    if payload is None:
        raise HTTPException(status, message)
    return payload


@router.post("/orders/{order_ref}/reopen", summary="重开缺口")
def reopen(order_ref: str, payload: ReopenPayload | None = None) -> dict[str, Any]:
    body, message, status = backfill_service.reopen_order(
        order_ref,
        operator=payload.operator if payload else None,
        remark=payload.remark if payload else None,
    )
    if body is None:
        raise HTTPException(status, message)
    return body


@router.post("/readings", summary="采集读数补采入口（按工单核对设备与采样位置）")
def backfill_reading(payload: BackfillReadingPayload) -> dict[str, Any]:
    order, message, status = backfill_service.submit_backfill(
        payload.order,
        sensor=payload.sensor,
        slot_value=payload.slot,
        value=payload.value,
        operator=payload.operator,
        remark=payload.remark,
    )
    if order is None:
        raise HTTPException(status, message)
    return order


@router.get("/plans/{plan_id}/versions", summary="采集计划版本")
def plan_versions(plan_id: int) -> dict[str, Any]:
    from app.services.plan import plan_version_rows, plan_rows

    plan = next(
        (row for row in plan_rows() if int(row.get("id", 0) or 0) == plan_id), None
    )
    if plan is None:
        raise HTTPException(404, "采集计划不存在或已归档")
    return {
        "plan_id": plan_id,
        "items": plan_version_rows(plan_id),
        "total": len(plan_version_rows(plan_id)),
    }
