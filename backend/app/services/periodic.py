"""周期采集领域服务：维护采集计划，并按计划编制时的应采时段核对缺口。"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from app.services import plan as plan_service
from app.services.base import BaseModuleService
from app.services.timespec import (
    normalize_slot,
    parse_interval,
    parse_sensors,
    parse_window,
    utcnow,
)
from app.store import store

EXTRA_FIELDS = ("停采时段", "采样位", "开始采样位")


class PeriodicService(BaseModuleService):
    MODULE = "periodic"
    ENTITY = "采集计划"
    OPERATION_TERM = "启动计划"
    ACTION_HOLD = None
    AUX_MODULES = (plan_service.VERSIONS_MODULE,)
    LIST_FIELDS = ["计划名称", "传感器列表", "采集间隔", "起止时段", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["计划名称", "传感器列表", "采集间隔"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"启动计划": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def _apply_values(self, entry: dict[str, Any], values: dict[str, Any]) -> None:
        if "停采时段" in values and "备注说明" not in values:
            values = {**values, "备注说明": f"停采时段：{values['停采时段']}"}
        for field in EXTRA_FIELDS:
            if field in values:
                entry[field] = values[field]
        intervals = parse_interval(values.get("采集间隔", entry.get("采集间隔")))
        if intervals is not None:
            entry["采集间隔秒"] = intervals
        raw_window = values.get("起止时段", entry.get("起止时段"))
        window = parse_window(raw_window) if raw_window else None
        if window:
            entry["应采开始"] = window[0].isoformat()
            entry["应采结束"] = window[1].isoformat()
        raw_anchor = values.get(
            "采样位", values.get("开始采样位", entry.get("采样位"))
        )
        if raw_anchor:
            normalized = normalize_slot(raw_anchor)
            if normalized:
                entry["采样位"] = normalized

    def _validate(self, entry: dict[str, Any], values: dict[str, Any], creating: bool) -> list[str]:
        issues: list[str] = []
        interval_text = values.get("采集间隔", entry.get("采集间隔"))
        if creating or "采集间隔" in values:
            if parse_interval(interval_text) is None:
                issues.append("采集间隔")
        sensor_text = values.get("传感器列表", entry.get("传感器列表"))
        if creating or "传感器列表" in values:
            if not parse_sensors(sensor_text):
                issues.append("传感器列表")
        window_text = values.get("起止时段", entry.get("起止时段"))
        if (creating and window_text) or "起止时段" in values:
            if window_text and parse_window(window_text) is None:
                issues.append("起止时段")
        return issues

    def _missing(self, values: dict[str, Any]) -> list[str]:
        return [
            field for field in self.REQUIRED_FIELDS
            if not str(values.get(field) or "").strip()
        ]

    def _next_id(self) -> int:
        return max(
            (int(row.get("id", 0) or 0) for row in store.rows(self.MODULE)),
            default=0,
        ) + 1

    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        """新建采集计划：校验并落库，同时生成第一个版本快照。"""
        with store.edit(self.MODULE, plan_service.VERSIONS_MODULE) as records:
            entry = {"id": self._next_id()}
            entry.update({field: values.get(field) for field in self.LIST_FIELDS})
            entry["status"] = self.STATUS_ORDER[0]
            entry["pending"] = True
            entry["abnormal"] = False
            issues = self._missing(values)
            if issues:
                return None, issues
            self._apply_values(entry, values)
            issues = self._validate(entry, values, creating=True)
            if issues:
                return None, issues
            records[self.MODULE].append(entry)
            plan_service.sync_plan_version(
                entry,
                now=utcnow(),
                effective_from=(
                    datetime.fromisoformat(entry["应采开始"])
                    if entry.get("应采开始") else None
                ),
                force=True,
            )
            return entry, []

    def update_entry(
        self, entry_id: int, values: dict[str, Any]
    ) -> tuple[dict[str, Any] | None, list[str]]:
        with store.edit(self.MODULE, *self.AUX_MODULES) as records:
            entry = self.get_entry(entry_id)
            if entry is None:
                return None, [f"{self.ENTITY} {entry_id} 不存在或已归档"]
            issues = self._validate(entry, values, creating=False)
            if issues:
                return None, issues
            for field in self.LIST_FIELDS:
                if field in values:
                    entry[field] = values[field]
            self._apply_values(entry, values)
            self._after_write(entry, records)
            return entry, []

    def _after_write(self, entry: dict[str, Any], records: dict[str, list[dict[str, Any]]]) -> None:
        """计划的每次落库都留下版本快照；后续核对只认当时的网格。

        首次建计划从起止时段开始时生效；之后的修改（例如调短采集间隔）
        从修改时刻起生效，调整之前的历史时段仍按旧版本计算。
        """
        now = utcnow()
        effective = None
        if not plan_service.plan_version_rows(entry["id"]) and entry.get("应采开始"):
            effective = datetime.fromisoformat(entry["应采开始"])
        plan_service.sync_plan_version(entry, now=now, effective_from=effective)

    def domain_snapshot(self) -> dict[str, Any]:
        snapshot = super().domain_snapshot()
        snapshot["versions"] = len(plan_service.version_rows())
        return snapshot
