"""持续办理：新申请登记、专用/通用认定与部分产出。"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import fixtures  # noqa: E402
from backend.engine import Engine  # noqa: E402
from backend.errors import ExchangeError  # noqa: E402


class NewRequests(unittest.TestCase):
    def test_登记新申请不自动受理(self):
        engine = Engine.from_documents(fixtures.clone())
        result = engine.add_request({
            "id": "C-28", "by": "CUST-19", "line": "A", "cancel_units": 10,
            "spec": "SP61-r2", "received_at": "2026-12-03T10:40:00+08:00",
        })
        self.assertEqual(result["status"], "received")
        self.assertEqual(len(engine.requests()), 2)
        with self.assertRaises(ExchangeError) as caught:
            engine.settlement("C-28")
        self.assertEqual(caught.exception.code, "not_accepted")

    def test_重复登记被拒(self):
        engine = Engine.from_documents(fixtures.clone())
        with self.assertRaises(ExchangeError) as caught:
            engine.add_request({
                "id": "C-27", "by": "CUST-19", "line": "A", "cancel_units": 10,
                "spec": "SP61-r2", "received_at": "2026-12-03T10:40:00+08:00",
            })
        self.assertEqual(caught.exception.code, "duplicate_request")

    def test_登记未知明细被拒(self):
        engine = Engine.from_documents(fixtures.clone())
        with self.assertRaises(ExchangeError) as caught:
            engine.add_request({
                "id": "C-30", "by": "CUST-19", "line": "Z", "cancel_units": 10,
                "spec": "SP61-r2", "received_at": "2026-12-03T10:40:00+08:00",
            })
        self.assertEqual(caught.exception.code, "unknown_line")

    def test_更正保留原编号并形成新修订(self):
        engine = Engine.from_documents(fixtures.clone())
        result = engine.add_request({
            "id": "C-27", "correction_of": "C-27", "by": "CUST-19", "line": "A",
            "cancel_units": 30, "spec": "SP61-r2",
            "received_at": "2026-12-03T10:45:00+08:00",
        })
        self.assertEqual(result["revision"], 1)
        engine.accept("C-27")
        # 没有指定修订时取最新一份
        self.assertEqual(engine.acceptance("C-27")["revision"], 1)
        self.assertEqual(engine.acceptance("C-27")["accepted_units"], 30)


class PortionDesignation(unittest.TestCase):
    def test_厂方可指定通用料(self):
        engine = Engine.from_documents(fixtures.clone())
        result = engine.designate_portion(
            "H13", "allocated", units=40, at="2026-12-03T10:23:00+08:00")
        self.assertEqual(result["state"], "allocated")
        portion = engine.factory_view()["portions"][1]
        self.assertEqual(portion["records"][-1]["state"], "allocated")

    def test_指定为专用后受理时按专用状态判断(self):
        documents = fixtures.clone()
        documents["work"] = [{
            "id": "W1", "line": "A", "portion": "H12", "units": 60,
            "kind": "standard", "cost_type": "irreversible_packaging",
            "amount": "10.00", "at": "2026-12-03T09:00:00+08:00",
        }]
        documents["orders"]["terms"]["cancellable_before"] = ["allocated",
                                                              "custom_committed"]
        engine = Engine.from_documents(documents)
        with self.assertRaises(ExchangeError) as caught:
            engine.accept("C-27")
        self.assertEqual(caught.exception.code, "no_cancellable_quantity")
        engine.designate_portion("H12", "custom_committed",
                                 at="2026-12-03T10:00:00+08:00")
        self.assertEqual(engine.accept("C-27")["accepted_units"], 60)

    def test_未知状态被拒(self):
        engine = Engine.from_documents(fixtures.clone())
        with self.assertRaises(ExchangeError) as caught:
            engine.designate_portion("H13", "made_up", units=10,
                                     at="2026-12-03T10:23:00+08:00")
        self.assertEqual(caught.exception.code, "unknown_kind")

    def test_已消耗的实物不能再指定在制(self):
        documents = fixtures.clone()
        documents["work"].append({
            "id": "P-800", "line": "A", "portion": "H13", "units": 40,
            "kind": "consumed", "at": "2026-12-03T10:30:00+08:00",
        })
        engine = Engine.from_documents(documents)
        with self.assertRaises(ExchangeError) as caught:
            engine.designate_portion("H13", "allocated", units=40,
                                     at="2026-12-03T10:40:00+08:00")
        self.assertEqual(caught.exception.code, "designation_after_consumption")

    def test_指定时点不得早于最近工序(self):
        engine = Engine.from_documents(fixtures.clone())
        with self.assertRaises(ExchangeError) as caught:
            engine.designate_portion("H13", "allocated", units=40,
                                     at="2026-12-03T10:00:00+08:00")
        self.assertEqual(caught.exception.code, "designation_before_work")

    def test_通用料部分产出不按整批附给客户(self):
        documents = fixtures.blank()
        documents["work"] = [{
            "id": "W1", "line": "L1", "portion": "P1", "units": 40,
            "kind": "allocated", "cost_type": "committed_labour",
            "batch_id": "BATCH-7", "batch_units": 500,
            "amount": "250.00", "at": "2026-12-01T09:00:00+08:00",
        }]
        engine = Engine.from_documents(documents)
        view = engine.accept("K-1")
        item = view["claimable_at_acceptance"]["items"][0]
        self.assertEqual(item["amount"], "20.00")  # 250 × 40/500
        self.assertEqual(item["basis_units"], 500)


if __name__ == "__main__":
    unittest.main()
