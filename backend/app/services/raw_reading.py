"""采集读数领域服务：登记读数并维护同位置的归集标记。"""
from __future__ import annotations

from typing import Any

from app.services import backfill as backfill_service
from app.services.base import BaseModuleService
from app.services.timespec import normalize_slot, utcnow
from app.store import store


class RawReadingService(BaseModuleService):
    MODULE = "raw_reading"
    ENTITY = "采集读数"
    OPERATION_TERM = "持久化读数"
    ACTION_HOLD = None
    AUX_MODULES = (backfill_service.MODULE, backfill_service.EVENTS_MODULE)
    LIST_FIELDS = ["传感器编号", "采集时刻", "数值", "单位", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["传感器编号", "采集时刻", "数值"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"持久化读数": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        """网关写入读数：与工单表共用同一事务，抵达即结案同位置工单。"""
        missing = [
            field for field in self.REQUIRED_FIELDS
            if not str(values.get(field) or "").strip()
        ]
        if missing:
            return None, missing
        slot = normalize_slot(values.get("采集时刻"))
        if slot is None:
            return None, ["采集时刻"]
        with store.edit(self.MODULE, *self.AUX_MODULES) as records:
            return backfill_service.register_gateway(
                records, {**values, "采集时刻": slot}, utcnow()
            )

    def domain_snapshot(self) -> dict[str, Any]:
        snapshot = super().domain_snapshot()
        rows = store.rows(self.MODULE)
        snapshot["duplicates"] = sum(1 for row in rows if row.get("重复读数"))
        snapshot["canonical"] = sum(1 for row in rows if row.get("参与归集"))
        return snapshot
