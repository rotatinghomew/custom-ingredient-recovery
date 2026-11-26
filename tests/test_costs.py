"""成本分摊：整批通用料只按客户分得的部分计入，重复登记只取最新。"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import fixtures  # noqa: E402
from backend.engine import Engine  # noqa: E402
from backend.errors import ExchangeError  # noqa: E402


class CostAllocation(unittest.TestCase):
    def test_整批通用料只分摊本客户数量(self):
        documents = fixtures.blank()
        documents["work"] = [{
            "id": "W1", "line": "L1", "portion": "P1", "units": 40,
            "kind": "allocated", "cost_type": "irreversible_packaging",
            "batch_id": "B-1", "batch_units": 200,
            "amount": "100.00", "at": "2026-12-01T09:00:00+08:00",
        }]
        engine = Engine.from_documents(documents)
        view = engine.accept("K-1")
        item = view["claimable_at_acceptance"]["items"][0]
        self.assertEqual(item["basis_units"], 200)
        self.assertEqual(item["units"], 40)
        self.assertEqual(item["amount"], "20.00")
        self.assertEqual(view["claimable_at_acceptance"]["total"], "20.00")

    def test_同一成本项目阶段性重复登记只取最新(self):
        documents = fixtures.blank()
        documents["work"] = [
            {
                "id": "W1", "line": "L1", "portion": "P1", "units": 100,
                "kind": "custom_committed",
                "cost_type": "irreversible_packaging",
                "amount": "10.00", "at": "2026-12-01T08:00:00+08:00",
            },
            {
                "id": "W2", "line": "L1", "portion": "P1", "units": 100,
                "kind": "custom_committed",
                "cost_type": "irreversible_packaging",
                "amount": "25.00", "at": "2026-12-01T09:00:00+08:00",
            },
        ]
        engine = Engine.from_documents(documents)
        view = engine.accept("K-1")
        items = view["claimable_at_acceptance"]["items"]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["work"], "W2")
        self.assertEqual(items[0]["amount"], "10.00")  # 25 × 40/100

    def test_多个成本项目分别计入(self):
        documents = fixtures.blank()
        documents["work"] = [
            {
                "id": "W1", "line": "L1", "portion": "P1", "units": 100,
                "kind": "custom_committed",
                "cost_type": "irreversible_packaging",
                "amount": "10.00", "at": "2026-12-01T08:00:00+08:00",
            },
            {
                "id": "W2", "line": "L1", "portion": "P1", "units": 100,
                "kind": "custom_committed", "cost_type": "committed_labour",
                "amount": "30.00", "at": "2026-12-01T09:00:00+08:00",
            },
        ]
        engine = Engine.from_documents(documents)
        view = engine.accept("K-1")
        self.assertEqual(view["claimable_at_acceptance"]["total"], "16.00")

    def test_不在约定范围的成本被排除而不是静默丢弃(self):
        documents = fixtures.blank()
        documents["work"] = [{
            "id": "W1", "line": "L1", "portion": "P1", "units": 100,
            "kind": "allocated", "cost_type": "standard",
            "amount": "50.00", "at": "2026-12-01T09:00:00+08:00",
        }]
        engine = Engine.from_documents(documents)
        view = engine.accept("K-1")
        self.assertEqual(view["claimable_at_acceptance"]["total"], "0.00")
        excluded = view["claimable_at_acceptance"]["excluded"]
        self.assertEqual(excluded[0]["work"], "W1")
        self.assertIn("不在约定可计费范围", excluded[0]["reason"])

    def test_未报告金额不进入成本(self):
        documents = fixtures.blank()
        documents["work"] = [{
            "id": "W1", "line": "L1", "portion": "P1", "units": 100,
            "kind": "custom_committed",
            "cost_type": "irreversible_packaging",
            "at": "2026-12-01T09:00:00+08:00",
        }]
        engine = Engine.from_documents(documents)
        view = engine.accept("K-1")
        self.assertEqual(view["claimable_at_acceptance"]["items"], [])

    def test_整批数量不得小于客户分得数量(self):
        documents = fixtures.blank()
        documents["work"][0]["batch_units"] = 10
        with self.assertRaises(ExchangeError) as caught:
            Engine.from_documents(documents)
        self.assertIn("batch_units", str(caught.exception))

    def test_只按受影响的portion计入成本(self):
        documents = fixtures.blank()
        documents["work"] = [
            {
                "id": "W1", "line": "L1", "portion": "P1", "units": 100,
                "kind": "custom_committed",
                "cost_type": "irreversible_packaging",
                "amount": "40.00", "at": "2026-12-01T09:00:00+08:00",
            },
            {
                "id": "W2", "line": "L1", "portion": "P2", "units": 100,
                "kind": "custom_committed", "cost_type": "committed_labour",
                "amount": "99.00", "at": "2026-12-01T09:30:00+08:00",
            },
        ]
        documents["orders"]["requests"][0]["cancel_units"] = 40
        engine = Engine.from_documents(documents)
        view = engine.accept("K-1")
        items = view["claimable_at_acceptance"]["items"]
        self.assertEqual([row["work"] for row in items], ["W1"])


class PartialContinuation(unittest.TestCase):
    def test_允许部分继续时其余数量仍交原客户(self):
        engine = Engine.from_documents(fixtures.clone())
        view = engine.accept("C-27")
        self.assertTrue(view["partial_continues"])
        self.assertFalse(view["complete_line_cancelled"])
        self.assertEqual(view["units_still_to_deliver"], 40)

    def test_不允许部分继续时整条明细进入处置(self):
        documents = fixtures.blank()
        documents["orders"]["lines"][0]["survives_partial"] = False
        documents["work"] = [{
            "id": "W1", "line": "L1", "portion": "P1", "units": 100,
            "kind": "custom_committed",
            "cost_type": "irreversible_packaging",
            "amount": "20.00", "at": "2026-12-01T09:00:00+08:00",
        }]
        documents["orders"]["requests"][0]["cancel_units"] = 40
        engine = Engine.from_documents(documents)
        view = engine.accept("K-1")
        self.assertEqual(view["accepted_units"], 100)
        self.assertEqual(view["forced_units"], 60)
        self.assertTrue(view["complete_line_cancelled"])
        self.assertEqual(view["units_still_to_deliver"], 0)

    def test_不允许部分继续但无剩余可处置数量时只取消申请量(self):
        documents = fixtures.blank()
        documents["orders"]["lines"][0]["survives_partial"] = False
        documents["orders"]["lines"][0]["delivered_units"] = 60
        documents["work"] = [{
            "id": "W1", "line": "L1", "portion": "P1", "units": 40,
            "kind": "custom_committed",
            "cost_type": "irreversible_packaging",
            "amount": "20.00", "at": "2026-12-01T09:00:00+08:00",
        }]
        documents["orders"]["requests"][0]["cancel_units"] = 20
        engine = Engine.from_documents(documents)
        view = engine.accept("K-1")
        self.assertEqual(view["accepted_units"], 40)
        self.assertEqual(view["forced_units"], 20)

    def test_多笔申请不重复占用同一数量(self):
        documents = fixtures.blank()
        documents["orders"]["requests"].append({
            "id": "K-2", "by": "BUY-1", "line": "L1", "cancel_units": 80,
            "spec": "S1", "received_at": "2026-12-01T10:30:00+08:00",
        })
        engine = Engine.from_documents(documents)
        first = engine.accept("K-1")
        second = engine.accept("K-2")
        self.assertEqual(first["accepted_units"], 40)
        self.assertEqual(second["accepted_units"], 60)
        self.assertEqual(second["shortfall_units"], 20)


if __name__ == "__main__":
    unittest.main()
