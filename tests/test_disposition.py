"""在制处置：竞争报价、新订单撤回、报废授权、回用节省与重复登记防护。"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import fixtures  # noqa: E402
from backend.engine import Engine  # noqa: E402
from backend.errors import ExchangeError  # noqa: E402


class SampleDisposition(unittest.TestCase):
    def setUp(self):
        self.engine = Engine.from_documents(fixtures.clone())
        self.engine.accept("C-27")

    def test_撤回的新订单不再占用实物(self):
        plan = self.engine.plan("C-27")
        offers = {row["offer"]: row for row in plan["offers"]}
        self.assertEqual(offers["RE-1"]["status"], "withdrawn")
        self.assertEqual(offers["RE-1"]["active_units"], 0)
        self.assertEqual(offers["RE-1"]["paid_units"], 0)
        self.assertEqual(offers["RE-2"]["paid_units"], 38)
        self.assertEqual(plan["remaining_by_portion"], {"H12": 22})

    def test_预期收入不计入回款(self):
        settlement = self.engine.settlement("C-27")
        self.assertEqual(settlement["recovery"]["gross_paid"], "66.00")
        self.assertEqual(settlement["recovery"]["net_recovery"], "55.00")

    def test_撤回的改制支出只登记一次(self):
        settlement = self.engine.settlement("C-27")
        self.assertEqual(settlement["recovery"]["conversion_costs"], "11.00")

    def test_已归属的数量不能同时用于另一笔退款(self):
        # RE-1 改制后撤回，实物回到池中；RE-2 已成交占用 38 件，池中只剩
        # 22 件。新订单想再拿走 30 件就会与已确认归属的数量重叠。
        self.engine.add_offer({
            "id": "RE-3", "new_order": "ALT-73", "portions": ["H12"],
            "units": 30, "approved_spec": "SP61-r2", "due": "2026-12-18",
        })
        with self.assertRaises(ExchangeError) as caught:
            self.engine.add_receipt({
                "id": "RT9", "offer": "RE-3", "event": "paid",
                "units": 30, "net_before_conversion": "10.00",
                "at": "2026-12-04T10:00:00+08:00",
            })
        self.assertEqual(caught.exception.code, "disposition_overclaim")
        self.assertNotIn("RT9", [row.id for row in
                                 self.engine.exchange.disposition.receipts])

    def test_同一批实物不能同时归属两笔退款(self):
        self.engine.add_offer({
            "id": "RE-3", "new_order": "ALT-73", "portions": ["H12"],
            "units": 22, "approved_spec": "SP61-r2", "due": "2026-12-18",
        })
        self.engine.add_receipt({
            "id": "RT8", "offer": "RE-3", "event": "paid",
            "units": 22, "net_before_conversion": "30.00",
            "at": "2026-12-04T09:00:00+08:00",
        })
        settlement = self.engine.settlement("C-27")
        self.assertEqual(settlement["portion_plan"]["remaining_total"], 0)
        self.assertEqual(settlement["recovery"]["gross_paid"], "96.00")

    def test_竞争处置需要明确选择(self):
        plan = self.engine.plan("C-27")
        self.assertTrue(plan["competition"]["competing"])
        self.assertTrue(plan["competition"]["requires_explicit_choice"])

    def test_明确选择后归属按选择落到指定取消单(self):
        documents = fixtures.clone()
        documents["orders"]["lines"][0]["units"] = 220
        documents["work"] = [{
            "id": "W1", "line": "A", "portion": "H12", "units": 120,
            "kind": "custom_committed", "cost_type": "irreversible_packaging",
            "amount": "120.00", "at": "2026-12-03T09:00:00+08:00",
        }]
        documents["orders"]["requests"] = [
            {"id": "C-27", "by": "CUST-19", "line": "A", "cancel_units": 60,
             "spec": "SP61-r2", "received_at": "2026-12-03T10:26:00+08:00"},
            {"id": "C-28", "by": "CUST-19", "line": "A", "cancel_units": 60,
             "spec": "SP61-r2", "received_at": "2026-12-03T10:40:00+08:00"},
        ]
        documents["disposition"]["offers"] = [{
            "id": "RE-2", "new_order": "ALT-72", "portions": ["H12"],
            "units": 38, "approved_spec": "SP61-r3", "due": "2026-12-15",
            "expected_net": "64.00",
        }]
        documents["disposition"]["receipts"] = [{
            "id": "RT3", "offer": "RE-2", "event": "paid", "units": 38,
            "net_before_conversion": "66.00",
            "at": "2026-12-03T14:50:00+08:00",
        }]
        documents["disposition"]["accounts"] = []
        engine = Engine.from_documents(documents)
        engine.accept("C-27")
        engine.accept("C-28")
        # 明确选择把报价的 38 件归到 C-28，C-28 有 60 件可处置，因此全额归它；
        # C-27 不得再就同一批实物主张退款。
        engine.choose_disposition("C-28", "RE-2", units=38)
        plan = engine.plan("C-28")
        offer = next(row for row in plan["offers"] if row["offer"] == "RE-2")
        self.assertEqual(offer["paid_units"], 38)
        plan_27 = engine.plan("C-27")
        self.assertFalse(any(row["offer"] == "RE-2" for row in plan_27["offers"]))
        self.assertEqual(plan_27["remaining_total"], 60)


class Withdrawal(unittest.TestCase):
    def base(self):
        documents = fixtures.blank()
        documents["orders"]["lines"][0]["delivered_units"] = 20
        documents["work"] = [{
            "id": "W1", "line": "L1", "portion": "P1", "units": 80,
            "kind": "custom_committed",
            "cost_type": "irreversible_packaging",
            "amount": "20.00", "at": "2026-12-01T09:00:00+08:00",
        }]
        documents["orders"]["requests"][0]["cancel_units"] = 40
        documents["disposition"]["offers"] = [{
            "id": "O-A", "new_order": "ALT-A", "portions": ["P1"],
            "units": 40, "approved_spec": "S2", "due": "2026-12-10",
            "expected_net": "100.00",
        }]
        return documents

    def test_改制发生且货还在可再次安排(self):
        documents = self.base()
        documents["disposition"]["receipts"] = [
            {"id": "R1", "offer": "O-A", "event": "conversion", "units": 40,
             "cost": "8.00", "at": "2026-12-01T11:00:00+08:00"},
            {"id": "R2", "offer": "O-A", "event": "cancelled_by_new_buyer",
             "units": 40, "at": "2026-12-01T12:00:00+08:00"},
        ]
        engine = Engine.from_documents(documents)
        engine.accept("K-1")
        plan = engine.plan("K-1")
        self.assertEqual(plan["remaining_total"], 40)
        self.assertEqual(plan["offers"][0]["status"], "withdrawn")
        # 已发生的改制费不重复登记，也不能因为撤回而抹掉
        settlement = engine.settlement("K-1")
        self.assertEqual(settlement["recovery"]["conversion_costs"], "8.00")
        # 再次安排：同样的数量仍可归给新报价
        engine.add_offer({
            "id": "O-B", "new_order": "ALT-B", "portions": ["P1"], "units": 40,
            "approved_spec": "S2", "due": "2026-12-12",
        })
        engine.add_receipt({
            "id": "R3", "offer": "O-B", "event": "conversion", "units": 40,
            "cost": "5.00", "at": "2026-12-02T09:00:00+08:00",
        })
        engine.add_receipt({
            "id": "R4", "offer": "O-B", "event": "paid", "units": 40,
            "net_before_conversion": "90.00",
            "at": "2026-12-02T10:00:00+08:00",
        })
        settlement = engine.settlement("K-1")
        self.assertEqual(settlement["recovery"]["conversion_costs"], "13.00")
        self.assertEqual(settlement["recovery"]["gross_paid"], "90.00")
        self.assertEqual(settlement["recovery"]["net_recovery"], "77.00")
        # 可辨认损失 = 受理时已计费成本 10.00 + 已签认成本 0.00；
        # 改制费 13.00 扣减实际回收，不重复列入损失基数。
        self.assertEqual(settlement["offset"]["identifiable_loss"], "10.00")
        self.assertEqual(settlement["offset"]["applied"], "10.00")

    def test_撤回后再次成交不重复计入同一笔回收(self):
        documents = self.base()
        documents["disposition"]["receipts"] = [
            {"id": "R1", "offer": "O-A", "event": "conversion", "units": 40,
             "cost": "8.00", "at": "2026-12-01T11:00:00+08:00"},
            {"id": "R2", "offer": "O-A", "event": "cancelled_by_new_buyer",
             "units": 40, "at": "2026-12-01T12:00:00+08:00"},
        ]
        engine = Engine.from_documents(documents)
        engine.accept("K-1")
        engine.add_receipt({
            "id": "R3", "offer": "O-A", "event": "paid", "units": 40,
            "net_before_conversion": "70.00",
            "at": "2026-12-03T09:00:00+08:00",
        })
        settlement = engine.settlement("K-1")
        paid_items = [row for row in settlement["recovery"]["items"]
                      if row["event"] == "paid"]
        self.assertEqual(len(paid_items), 1)
        self.assertEqual(paid_items[0]["amount"], "70.00")
        self.assertEqual(settlement["recovery"]["gross_paid"], "70.00")


class ScrapAndReuse(unittest.TestCase):
    def engine(self, documents=None):
        engine = Engine.from_documents(documents or fixtures.clone())
        engine.accept("C-27")
        return engine

    def test_报废必须有授权仓班(self):
        engine = self.engine()
        with self.assertRaises(ExchangeError) as caught:
            engine.scrap("C-27", units=5, authorized_by="")
        self.assertEqual(caught.exception.code, "scrap_not_authorized")

    def test_报废授权仓班必须在名单内(self):
        documents = fixtures.clone()
        documents["orders"]["authorized_warehouses"] = ["WH-1"]
        engine = self.engine(documents)
        with self.assertRaises(ExchangeError) as caught:
            engine.scrap("C-27", units=5, authorized_by="WH-9",
                         at="2026-12-04T09:00:00+08:00")
        self.assertEqual(caught.exception.code, "scrap_not_authorized")

    def test_报废后剩余数量减少(self):
        documents = fixtures.clone()
        documents["orders"]["authorized_warehouses"] = ["WH-1"]
        engine = self.engine(documents)
        result = engine.scrap("C-27", units=10, authorized_by="WH-1",
                              at="2026-12-04T09:00:00+08:00",
                              cost="3.00")
        self.assertEqual(result["plan"]["remaining_by_portion"], {"H12": 12})
        settlement = engine.settlement("C-27")
        self.assertEqual(settlement["recovery"]["disposal_costs"], "3.00")

    def test_报废数量不能超过剩余(self):
        documents = fixtures.clone()
        documents["orders"]["authorized_warehouses"] = ["WH-1"]
        engine = self.engine(documents)
        with self.assertRaises(ExchangeError) as caught:
            engine.scrap("C-27", units=100, authorized_by="WH-1",
                         at="2026-12-04T09:00:00+08:00")
        self.assertEqual(caught.exception.code, "disposal_unit_excess")

    def test_回用按合同节省口径确认采购节省(self):
        engine = self.engine()
        result = engine.reuse("C-27", units=10,
                              at="2026-12-05T09:00:00+08:00")
        self.assertEqual(result["saved_purchase"], "3.40")
        settlement = engine.settlement("C-27")
        self.assertEqual(settlement["recovery"]["saved_purchase"], "3.40")

    def test_回用不能超过保留期(self):
        engine = self.engine()
        with self.assertRaises(ExchangeError) as caught:
            engine.reuse("C-27", units=5, at="2026-12-23T09:00:00+08:00")
        self.assertEqual(caught.exception.code, "recovery_hold_expired")

    def test_保留期内领取的通用料才计节省(self):
        documents = fixtures.clone()
        documents["disposition"]["receipts"].append({
            "id": "RU-OLD", "cancel": "C-27", "event": "reused", "units": 2,
            "at": "2026-12-23T09:00:00+08:00",
        })
        engine = Engine.from_documents(documents)
        engine.accept("C-27")
        settlement = engine.settlement("C-27")
        self.assertEqual(settlement["recovery"]["saved_purchase"], "0.00")
        row = settlement["recovery"]["saved_items"][0]
        self.assertEqual(row["reason"], "超出保留期，不计节省")


class NewOrderValidation(unittest.TestCase):
    def engine(self):
        engine = Engine.from_documents(fixtures.clone())
        engine.accept("C-27")
        return engine

    def test_改制规格必须匹配新订单认可版本(self):
        engine = self.engine()
        with self.assertRaises(ExchangeError) as caught:
            engine.add_receipt({
                "id": "RT-BAD", "offer": "RE-2", "event": "conversion",
                "units": 10, "cost": "1.00", "spec": "SP61-r2",
                "at": "2026-12-04T09:00:00+08:00",
            })
        self.assertEqual(caught.exception.code, "conversion_spec_mismatch")

    def test_改制完成晚于新订单期限被拒(self):
        engine = self.engine()
        with self.assertRaises(ExchangeError) as caught:
            engine.add_receipt({
                "id": "RT-LATE", "offer": "RE-1", "event": "conversion",
                "units": 10, "cost": "1.00",
                "at": "2026-12-13T09:00:00+08:00",
            })
        self.assertEqual(caught.exception.code, "conversion_past_due")

    def test_报价只登记为pipeline(self):
        engine = self.engine()
        result = engine.add_offer({
            "id": "RE-9", "new_order": "ALT-90", "portions": ["H12"],
            "units": 10, "approved_spec": "SP61-r2", "due": "2026-12-20",
            "expected_net": "30.00",
        })
        self.assertEqual(result["status"], "pipeline")
        settlement = engine.settlement("C-27")
        self.assertEqual(settlement["recovery"]["gross_paid"], "66.00")


if __name__ == "__main__":
    unittest.main()
