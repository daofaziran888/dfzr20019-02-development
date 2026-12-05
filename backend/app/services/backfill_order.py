"""补采工单领域服务：让 /api/{module} 资源接口也能直接读写补采工单。"""
from __future__ import annotations

from typing import Any

from app.services import backfill as backfill_service
from app.services.base import BaseModuleService
from app.store import store


class BackfillOrderService(BaseModuleService):
    MODULE = backfill_service.MODULE
    ENTITY = "补采工单"
    OPERATION_TERM = "发起补采"
    ACTION_HOLD = None
    AUX_MODULES: tuple[str, ...] = ()
    LIST_FIELDS = [
        "工单编号", "传感器编号", "应采时段", "计划编号", "计划名称",
        "申请人", "备注说明", "创建时刻",
    ]
    REQUIRED_FIELDS = ["传感器编号", "应采时段"]
    STATUS_ORDER = [
        backfill_service.STATUS_OPEN,
        backfill_service.STATUS_DISPATCHED,
        backfill_service.STATUS_REOPENED,
        backfill_service.STATUS_DONE,
    ]
    ACTION_RULES = {
        "发起补采": backfill_service.STATUS_OPEN,
        "派发补采": backfill_service.STATUS_DISPATCHED,
        "派发": backfill_service.STATUS_DISPATCHED,
        "结案": backfill_service.STATUS_DONE,
    }
    NEGATIVE_ACTIONS: list[str] = []

    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        creation, rejected = backfill_service.create_orders(
            [values],
            requester=values.get("申请人"),
            remark=values.get("备注说明"),
        )
        if creation:
            return creation[0], []
        return None, [str(rejected[0].get("原因")) if rejected else "无法建单"]

    def _run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        if action in ("派发补采", "派发", "派发工单"):
            order, message = backfill_service.dispatch_order(entry_id)
            return order, message
        if action in ("结案", "关闭"):
            entry["status"] = backfill_service.STATUS_DONE
            entry["工单状态"] = backfill_service.STATUS_DONE
            entry["pending"] = False
            return entry, "补采工单已手工结案"
        target = self.ACTION_RULES.get(action)
        if target is None:
            return None, f"动作「{action}」不属于{self.MODULE}可执行范围"
        entry["status"] = target
        entry["工单状态"] = target
        entry["pending"] = target != backfill_service.STATUS_DONE
        return entry, f"{self.ENTITY}已{action}"
