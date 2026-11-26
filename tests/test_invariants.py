"""设计的核心不变量：事实来源、数额守恒与可追溯性。

这些测试不依赖具体业务样例，而是检查系统在任何输入下都不应违反的性质。
"""

from __future__ import annotations

import copy
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import fixtures  # noqa: E402
from backend.engine import Engine  # noqa: E402


class Provenance(unittest.TestCase):
    def test_同一文档重复计算结果稳定(self):
        first = Engine.from_documents(fixtures.clone())
        second = Engine.from_documents(fixtures.clone())
        first.accept("C-27")
        second.accept("C-27")
        self.assertEqual(first.settlement("C-27"), second.settlement("C-27"))

    def test_追加迟到凭证不改写已冻结的受理答复(self):
        engine = Engine.from_documents(fixtures.clone())
        before = engine.accept("C-27")
        engine.add_work({
            "id": "P-999", "line": "A", "portion": "H12", "units": 60,
            "kind": "custom_committed", "cost_type": "committed_labour",
            "amount": "99.00", "at": "2026-12-03T10:05:00+08:00",
            "sent_at": "2026-12-03T20:00:00+08:00",
        })
        after = engine.acceptance("C-27")
        self.assertEqual(before["claimable_at_acceptance"],
                         after["claimable_at_acceptance"])
        self.assertEqual(before["accepted_units"], after["accepted_units"])
        works = [row["work"] for row in after["variance_decisions"]]
        self.assertIn("P-999", works)

    def test_事实文档不被推导修改(self):
        documents = fixtures.clone()
        snapshot = copy.deepcopy(documents)
        engine = Engine.from_documents(documents)
        engine.accept("C-27")
        engine.settlement("C-27")
        engine.factory_view()
        engine.customer_view()
        self.assertEqual(snapshot, fixtures.clone())
        self.assertEqual(
            [row.id for row in engine.exchange.work],
            [row["id"] for row in snapshot["work"]])


class Conservation(unittest.TestCase):
    def test_处置数量不超过可取消数量(self):
        engine = Engine.from_documents(fixtures.clone())
        engine.accept("C-27")
        plan = engine.plan("C-27")
        capacity = sum(plan["capacity_by_portion"].values())
        remaining = plan["remaining_total"]
        used = capacity - remaining
        self.assertGreaterEqual(used, 0)
        self.assertLessEqual(used, capacity)

    def test_每个portion的归属与剩余之和等于容量(self):
        engine = Engine.from_documents(fixtures.clone())
        engine.accept("C-27")
        plan = engine.plan("C-27")
        disposition = engine._disposition()
        for portion, capacity in plan["capacity_by_portion"].items():
            active = sum(units for (cid, part), units
                         in disposition.states[list(disposition.states)[0]].active.items()
                         if part == portion)
            paid = sum(row["units"]
                       for state in disposition.states.values()
                       for event in state.events if event.get("money") == "paid"
                       for row in event["claims"] if row["portion"] == portion)
            scrapped_reused = 0
            for receipt in engine.exchange.disposition.receipts:
                if receipt.event in ("scrapped", "reused"):
                    scrapped_reused += receipt.units
            remaining = plan["remaining_by_portion"][portion]
            self.assertEqual(active + paid + scrapped_reused + remaining, capacity,
                             f"{portion} 数量不守恒")

    def test_回收抵扣不超过可辨认损失(self):
        engine = Engine.from_documents(fixtures.clone())
        engine.accept("C-27")
        settlement = engine.settlement("C-27")
        applied = float(settlement["offset"]["applied"])
        loss = float(settlement["offset"]["identifiable_loss"])
        available = (float(settlement["recovery"]["net_recovery"])
                     + float(settlement["recovery"]["saved_purchase"]))
        self.assertLessEqual(applied, loss)
        self.assertLessEqual(applied, max(available, 0))
        self.assertAlmostEqual(
            applied + float(settlement["offset"]["outstanding_charge"]), loss)

    def test_结清恒等式(self):
        engine = Engine.from_documents(fixtures.clone())
        engine.accept("C-27")
        settlement = engine.settlement("C-27")
        gross = float(settlement["recovery"]["gross_paid"])
        conversion = float(settlement["recovery"]["conversion_costs"])
        disposal = float(settlement["recovery"]["disposal_costs"])
        net = float(settlement["recovery"]["net_recovery"])
        self.assertAlmostEqual(gross - conversion - disposal, net)


class Ordering(unittest.TestCase):
    def test_回执按时间顺序推进(self):
        documents = fixtures.clone()
        # 把 RT3 的实际成交时间提前到 RE-1 改制之前，成交应优先占用实物
        documents["disposition"]["receipts"].append({
            "id": "RT0", "offer": "RE-2", "event": "paid", "units": 1,
            "net_before_conversion": "1.00",
            "at": "2026-12-03T10:00:00+08:00",
        })
        engine = Engine.from_documents(documents)
        engine.accept("C-27")
        plan = engine.plan("C-27")
        self.assertEqual(plan["remaining_by_portion"]["H12"], 21)

    def test_报价顺序不影响事实结果(self):
        documents = fixtures.clone()
        documents["disposition"]["offers"].reverse()
        engine = Engine.from_documents(documents)
        engine.accept("C-27")
        baseline = Engine.from_documents(fixtures.clone())
        baseline.accept("C-27")
        self.assertEqual(engine.settlement("C-27")["offset"],
                         baseline.settlement("C-27")["offset"])


class Traceability(unittest.TestCase):
    def test_厂方视图追溯每个取消单(self):
        engine = Engine.from_documents(fixtures.clone())
        engine.accept("C-27")
        factory = engine.factory_view()
        cases = {row["case"]: row for row in factory["cases"]}
        self.assertIn("C-27", cases)
        portions = {row["portion"]: row for row in factory["portions"]}
        self.assertEqual(portions["H12"]["affected_cases"][0]["case"], "C-27")
        self.assertEqual(portions["H12"]["affected_cases"][0]["remaining_units"], 22)

    def test_每一笔回收都有回执编号(self):
        engine = Engine.from_documents(fixtures.clone())
        engine.accept("C-27")
        settlement = engine.settlement("C-27")
        receipts = {row.id for row in engine.exchange.disposition.receipts}
        for item in settlement["recovery"]["items"]:
            self.assertIn(item["receipt"], receipts)

    def test_每一笔已确认成本都有财务凭证(self):
        engine = Engine.from_documents(fixtures.clone())
        engine.accept("C-27")
        accounts = {row.id for row in engine.exchange.disposition.accounts}
        for item in engine.settlement("C-27")["charge_basis"]["confirmed_items"]:
            self.assertIn(item["account"], accounts)


if __name__ == "__main__":
    unittest.main()
