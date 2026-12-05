"""补采看板与工单契约：按计划核对缺口、并发发单、回传幂等与重开核对。"""

from __future__ import annotations

import os
from pathlib import Path
import tempfile
import unittest

os.environ.setdefault(
    "WORKBENCH_DB",
    str(Path(tempfile.mkdtemp(prefix="backfill-tests-")) / "workbench.sqlite3"),
)

from datetime import datetime

from app.services import backfill as bf
from app.services.plan import (
    plan_expected_positions,
    plan_rows,
    plan_version_rows,
    sync_plan_version,
)
from app.store import store

NOW = datetime(2026, 9, 1, 12, 0, 0)


def reset(plan_interval="60", stops="", window="2026-09-01 08:00~09:00"):
    with store.edit(
        "periodic", "periodic_version", "raw_reading", "backfill_order", "event_log"
    ) as records:
        for name in records:
            records[name].clear()
        records["periodic"].append(
            {
                "id": 1,
                "计划名称": "日常采集",
                "传感器列表": "SENS-0001, SENS-0002",
                "采集间隔": plan_interval,
                "起止时段": window,
                "备注说明": f"停采时段：{stops}" if stops else "",
                "status": "已确认",
                "pending": False,
                "abnormal": False,
            }
        )
        sync_plan_version(
            records["periodic"][0],
            now=NOW,
            effective_from=datetime(2026, 9, 1, 8, 0),
        )


def add_reading(sensor, slot, value, arrived, source="网关"):
    with store.edit("raw_reading", "backfill_order", "event_log") as records:
        bf.register_gateway(
            records,
            {"传感器编号": sensor, "采集时刻": slot, "数值": value},
            arrived,
        )


class GapBoardTests(unittest.TestCase):
    def setUp(self):
        reset(stops="2026-09-01 08:30~08:35")
        add_reading("SENS-0001", "2026-09-01T08:10:00", "1.0", NOW)

    def test_gap_board_groups_by_sensor_and_excludes_stops_and_readings(self):
        board = bf.detect_gaps(now=NOW)
        self.assertEqual(board["counts"]["传感器数"], 2)
        self.assertEqual(
            [group["传感器编号"] for group in board["sensors"]],
            ["SENS-0001", "SENS-0002"],
        )
        slots = {
            group["传感器编号"]: {gap["应采时段"] for gap in group["缺口时段"]}
            for group in board["sensors"]
        }
        self.assertNotIn("2026-09-01T08:10:00", slots["SENS-0001"])
        self.assertIn("2026-09-01T08:10:00", slots["SENS-0002"])
        for sensor_slots in slots.values():
            self.assertFalse(
                any("08:30:00" <= slot[11:19] <= "08:35:00" for slot in sensor_slots)
            )

    def test_stop_window_never_becomes_a_gap_even_without_readings(self):
        self.assertEqual(bf.create_orders(
            [{"传感器编号": "SENS-0001", "应采时段": "2026-09-01T08:32:00"}],
            now=NOW,
        )[0], [])

    def test_shortening_interval_does_not_backfill_old_slots(self):
        reset()
        with store.edit("periodic", "periodic_version") as records:
            plan = records["periodic"][0]
            plan["采集间隔"] = "30"
            sync_plan_version(
                plan, now=datetime(2026, 9, 1, 8, 30), effective_from=datetime(2026, 9, 1, 8, 30)
            )
        self.assertEqual(len(plan_version_rows(1)), 2)
        positions = {
            position["应采时段"]
            for position in plan_expected_positions(plan_rows()[0], NOW)
        }
        # 08:20:30 只属于 30 秒网格；它在调整之前，不能被算成新的漏报。
        self.assertIn("2026-09-01T08:20:00", positions)
        self.assertNotIn("2026-09-01T08:20:30", positions)
        self.assertIn("2026-09-01T08:30:30", positions)
        board = bf.detect_gaps(now=NOW)
        self.assertNotIn(
            "2026-09-01T08:20:30",
            {gap["应采时段"] for group in board["sensors"] for gap in group["缺口时段"]},
        )


class BackfillOrderTests(unittest.TestCase):
    def setUp(self):
        reset(stops="2026-09-01 08:30~08:35")

    def create(self, slot="2026-09-01T08:10:00", sensor="SENS-0001"):
        created, rejected = bf.create_orders(
            [{"传感器编号": sensor, "应采时段": slot}], requester="值班员", now=NOW
        )
        self.assertEqual(len(created), 1, rejected)
        return created[0]

    def test_orders_are_unique_per_sensor_and_slot(self):
        order = self.create()
        created, rejected = bf.create_orders(
            [
                {"传感器编号": "SENS-0001", "应采时段": "2026-09-01T08:10:00"},
                {"传感器编号": "SENS-0001", "应采时段": "2026-09-01 08:10"},
            ],
            now=NOW,
        )
        self.assertEqual(created, [])
        for rejection in rejected:
            self.assertIn("同一位置已有未结案工单", rejection["原因"])
            self.assertEqual(rejection["工单编号"], order["工单编号"])

    def test_orders_are_refused_when_a_reading_already_arrived(self):
        add_reading("SENS-0001", "2026-09-01T08:10:00", "1.0", NOW)
        created, rejected = bf.create_orders(
            [{"传感器编号": "SENS-0001", "应采时段": "2026-09-01T08:10:00"}], now=NOW
        )
        self.assertEqual(created, [])
        self.assertEqual(rejected[0]["原因"], "该位置已有归集读数")

    def test_submit_closes_and_replay_returns_first_value_and_closure(self):
        order = self.create()
        bf.dispatch_order(order["id"], now=NOW)
        body, message, status = bf.submit_backfill(
            order["工单编号"],
            sensor="SENS-0001",
            slot_value="2026-09-01T08:10:00",
            value="2.5",
            operator="采集端",
            arrived_at=datetime(2026, 9, 1, 12, 5),
        )
        self.assertEqual(status, 200)
        self.assertEqual(body["实采值"], "2.5")
        closure = body["结案编号"]
        self.assertTrue(closure)
        replay, _, replay_status = bf.submit_backfill(
            order["工单编号"],
            sensor="SENS-0001",
            slot_value="2026-09-01T08:10",
            value="9.9",
            arrived_at=datetime(2026, 9, 1, 12, 6),
        )
        self.assertEqual(replay_status, 200)
        self.assertEqual(replay["结案编号"], closure)
        self.assertEqual(replay["实采值"], "2.5")
        self.assertTrue(replay["重复提交"])

    def test_reading_entry_checks_device_and_sampling_position(self):
        order = self.create()
        wrong_sensor, message, status = bf.submit_backfill(
            order["工单编号"], sensor="SENS-0002", slot_value="2026-09-01T08:10:00", value="1"
        )
        self.assertEqual((status, message), (409, "设备编号与工单不符"))
        wrong_slot, message, status = bf.submit_backfill(
            order["工单编号"], sensor="SENS-0001", slot_value="2026-09-01T08:11:00", value="1"
        )
        self.assertEqual((status, message), (409, "采样位置与工单不符"))
        self.assertIsNone(wrong_sensor)
        self.assertIsNone(wrong_slot)

    def test_late_gateway_keeps_two_arrival_times_but_one_canonical(self):
        order = self.create()
        bf.dispatch_order(order["id"], now=NOW)
        bf.submit_backfill(
            order["工单编号"],
            sensor="SENS-0001",
            slot_value="2026-09-01T08:10:00",
            value="2.5",
            arrived_at=datetime(2026, 9, 1, 12, 5),
        )
        add_reading(
            "SENS-0001", "2026-09-01T08:10:00", "2.4", datetime(2026, 9, 1, 12, 20)
        )
        rows = [
            row
            for row in store.rows("raw_reading")
            if row["传感器编号"] == "SENS-0001"
            and row["采集时刻"] == "2026-09-01T08:10:00"
        ]
        self.assertEqual(len(rows), 2)
        canonical = [row for row in rows if row["参与归集"]]
        self.assertEqual(len(canonical), 1)
        self.assertEqual(
            {row["到达时刻"] for row in rows},
            {"2026-09-01T12:05:00", "2026-09-01T12:20:00"},
        )
        stored = bf.find_order(order["工单编号"])
        self.assertEqual(stored["status"], bf.STATUS_DONE)
        self.assertEqual(stored["实采值"], "2.5")

    def test_gateway_arrival_closes_dispatched_order_once(self):
        order = self.create()
        bf.dispatch_order(order["id"], now=NOW)
        add_reading("SENS-0001", "2026-09-01T08:10:00", "3.0", datetime(2026, 9, 1, 12, 1))
        stored = bf.find_order(order["工单编号"])
        self.assertEqual(stored["status"], bf.STATUS_DONE)
        self.assertEqual(stored["实采值"], "3.0")
        self.assertEqual(
            len(
                [
                    row
                    for row in store.rows("raw_reading")
                    if row["采集时刻"] == "2026-09-01T08:10:00"
                    and row.get("参与归集")
                ]
            ),
            1,
        )

    def test_reopen_reports_satisfied_without_dispatching_again(self):
        order = self.create()
        bf.submit_backfill(
            order["工单编号"],
            sensor="SENS-0001",
            slot_value="2026-09-01T08:10:00",
            value="2.5",
            arrived_at=datetime(2026, 9, 1, 12, 5),
        )
        body, message, status = bf.reopen_order(
            order["工单编号"], operator="值班员", now=NOW
        )
        self.assertEqual(status, 200)
        self.assertEqual(body["办理结果"], bf.RESOLUTION_SATISFIED)
        self.assertFalse(body["需再次采集"])
        self.assertFalse(body["需再次派单"])
        self.assertEqual(bf.find_order(order["工单编号"])["status"], bf.STATUS_DONE)

    def test_reopen_reports_required_for_unmatched_position(self):
        order = self.create()
        body, message, status = bf.reopen_order(
            order["工单编号"], operator="值班员", now=NOW
        )
        self.assertEqual(body["办理结果"], bf.RESOLUTION_REQUIRED)
        self.assertTrue(body["需再次采集"])
        self.assertEqual(bf.find_order(order["工单编号"])["status"], bf.STATUS_REOPENED)


class ApiContractTests(unittest.TestCase):
    def test_backfill_routes_are_in_the_spec(self):
        from app.main import app

        paths = app.openapi()["paths"]
        for path in (
            "/api/backfill/gaps",
            "/api/backfill/orders",
            "/api/backfill/orders/{order_ref}/result",
            "/api/backfill/orders/{order_ref}/reopen",
            "/api/backfill/reads",
            "/api/backfill/plans/{plan_id}/versions",
        ):
            if path == "/api/backfill/reads":
                path = "/api/backfill/readings"
            self.assertIn(path, paths)


if __name__ == "__main__":
    unittest.main()
