"""结清：可辨认损失边界、净回收抵扣、未定部分与客户视图。"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import fixtures  # noqa: E402
from backend.engine import Engine  # noqa: E402
from backend.errors import ExchangeError  # noqa: E402


class SampleSettlement(unittest.TestCase):
    def setUp(self):
        self.engine = Engine.from_documents(fixtures.clone())
        self.engine.accept("C-27")
        self.settlement = self.engine.settlement("C-27")

    def test_已签认成本先入账(self):
        basis = self.settlement["charge_basis"]
        self.assertEqual(basis["confirmed_signed"], "85.00")
        self.assertEqual(basis["confirmed_items"][0]["work"], "P-519")

    def test_未定的迟到凭证不并入已确认金额(self):
        self.assertEqual(self.settlement["charge_basis"]["variance_open"], "85.00")
        self.assertEqual(self.settlement["status"], "awaiting_confirmation")

    def test_净回收以可辨认损失为界(self):
        offset = self.settlement["offset"]
        self.assertEqual(offset["identifiable_loss"], "85.00")
        self.assertEqual(offset["applied"], "55.00")
        self.assertEqual(offset["outstanding_charge"], "30.00")

    def test_仍要交付的货与取消部分分开显示(self):
        view = self.engine.customer_view("C-27")
        self.assertEqual(view["units_still_to_deliver"], 40)
        self.assertEqual(view["delivery_breakdown"]["by_portion"]["H13"]["units"], 40)
        self.assertEqual(view["cancelled_units"], 60)

    def test_客户视图列出等待的凭证(self):
        view = self.engine.customer_view("C-27")
        kinds = {row["kind"] for row in view["awaiting"]}
        self.assertIn("variance_confirmation", kinds)
        self.assertIn("disposition_receipt", kinds)
        self.assertIn("charge_balance", kinds)
        self.assertEqual(view["pending_confirmation"]["variances"][0]["work"], "P-519")

    def test_回收超过损失时超出部分不冲抵他人(self):
        documents = fixtures.clone()
        documents["disposition"]["receipts"].append({
            "id": "RT4", "offer": "RE-2", "event": "paid", "units": 20,
            "net_before_conversion": "200.00",
            "at": "2026-12-05T09:00:00+08:00",
        })
        engine = Engine.from_documents(documents)
        engine.accept("C-27")
        settlement = engine.settlement("C-27")
        self.assertEqual(settlement["offset"]["applied"], "85.00")
        self.assertGreater(float(settlement["offset"]["unapplied_recovery"]), 0)
        kinds = {row["kind"] for row in settlement["awaiting"]}
        self.assertIn("unapplied_recovery", kinds)


class AbatementBoundaries(unittest.TestCase):
    def test_两个取消单各记一半而不是各记整笔(self):
        documents = fixtures.clone()
        documents["orders"]["lines"][0]["units"] = 220
        documents["work"] = [
            {
                "id": "W1", "line": "A", "portion": "H12", "units": 120,
                "kind": "custom_committed",
                "cost_type": "irreversible_packaging",
                "amount": "120.00", "at": "2026-12-03T09:00:00+08:00",
            },
        ]
        documents["orders"]["requests"] = [
            {"id": "C-27", "by": "CUST-19", "line": "A", "cancel_units": 60,
             "spec": "SP61-r2", "received_at": "2026-12-03T10:26:00+08:00"},
            {"id": "C-28", "by": "CUST-19", "line": "A", "cancel_units": 60,
             "spec": "SP61-r2", "received_at": "2026-12-03T10:40:00+08:00"},
        ]
        documents["disposition"] = {
            "offers": [{
                "id": "RE-2", "new_order": "ALT-72", "portions": ["H12"],
                "units": 120, "approved_spec": "SP61-r2", "due": "2026-12-15",
            }],
            "receipts": [{
                "id": "RT3", "offer": "RE-2", "event": "paid", "units": 120,
                "net_before_conversion": "100.00",
                "at": "2026-12-05T09:00:00+08:00",
            }],
            "accounts": [],
        }
        engine = Engine.from_documents(documents)
        engine.accept("C-27")
        engine.accept("C-28")
        a = engine.settlement("C-27")
        b = engine.settlement("C-28")
        self.assertEqual(a["recovery"]["gross_paid"], "50.00")
        self.assertEqual(b["recovery"]["gross_paid"], "50.00")
        self.assertEqual(a["offset"]["applied"], "50.00")
        self.assertEqual(b["offset"]["applied"], "50.00")
        combined = float(a["offset"]["applied"]) + float(b["offset"]["applied"])
        self.assertEqual(combined, 100.0)

    def test_未签认的成本不先行抵扣(self):
        documents = fixtures.clone()
        documents["disposition"]["accounts"] = {
            "id": "INV-6", "cancel": "C-27", "signed_costs": ["P-519"],
            "posted_at": "2026-12-03T12:20:00+08:00", "approved": False,
        }
        engine = Engine.from_documents(documents)
        engine.accept("C-27")
        settlement = engine.settlement("C-27")
        self.assertEqual(settlement["charge_basis"]["confirmed_signed"], "0.00")
        self.assertEqual(settlement["charge_basis"]["pending_items"][0]["work"], "P-519")

    def test_财务凭证不能在成本发生前登记(self):
        documents = fixtures.clone()
        documents["disposition"]["accounts"] = {
            "id": "INV-7", "cancel": "C-27", "signed_costs": ["P-519"],
            "posted_at": "2026-12-03T10:00:00+08:00",
        }
        engine = Engine.from_documents(documents)
        engine.accept("C-27")
        with self.assertRaises(ExchangeError) as caught:
            engine.settlement("C-27")
        self.assertEqual(caught.exception.code, "signed_cost_not_incurred")

    def test_财务凭证引用不存在的成本凭据被拒(self):
        documents = fixtures.clone()
        documents["disposition"]["accounts"] = {
            "id": "INV-8", "cancel": "C-27", "signed_costs": ["P-999"],
            "posted_at": "2026-12-03T12:20:00+08:00",
        }
        engine = Engine.from_documents(documents)
        engine.accept("C-27")
        with self.assertRaises(ExchangeError):
            engine.settlement("C-27")

    def test_成本凭据不得跨明细签认(self):
        documents = fixtures.clone()
        documents["work"].append({
            "id": "P-B", "line": "B", "portion": "H20", "units": 10,
            "kind": "custom_committed", "cost_type": "committed_labour",
            "amount": "9.00", "at": "2026-12-03T09:30:00+08:00",
        })
        documents["disposition"]["accounts"]["signed_costs"] = ["P-B"]
        engine = Engine.from_documents(documents)
        engine.accept("C-27")
        with self.assertRaises(ExchangeError) as caught:
            engine.settlement("C-27")
        self.assertEqual(caught.exception.code, "signed_cost_scope")

    def test_结清完成状态(self):
        documents = fixtures.blank()
        documents["orders"]["requests"][0]["cancel_units"] = 40
        documents["work"] = [{
            "id": "W1", "line": "L1", "portion": "P1", "units": 40,
            "kind": "custom_committed", "cost_type": "irreversible_packaging",
            "amount": "0.00", "at": "2026-12-01T09:00:00+08:00",
        }]
        documents["disposition"]["offers"] = [{
            "id": "O-A", "new_order": "ALT-A", "portions": ["P1"],
            "units": 40, "approved_spec": "S2", "due": "2026-12-10",
        }]
        documents["disposition"]["receipts"] = [{
            "id": "R1", "offer": "O-A", "event": "paid", "units": 40,
            "net_before_conversion": "15.00",
            "at": "2026-12-02T09:00:00+08:00",
        }]
        engine = Engine.from_documents(documents)
        engine.accept("K-1")
        settlement = engine.settlement("K-1")
        self.assertEqual(settlement["portion_plan"]["remaining_total"], 0)
        self.assertEqual(settlement["offset"]["identifiable_loss"], "0.00")
        self.assertEqual(settlement["offset"]["unapplied_recovery"], "15.00")
        self.assertEqual(settlement["status"], "settled")


class CustomerView(unittest.TestCase):
    def test_待受理申请单独列出(self):
        engine = Engine.from_documents(fixtures.clone())
        view = engine.customer_view()
        self.assertEqual(view["cases"], [])
        self.assertEqual(view["pending_requests"][0]["case"], "C-27")
        engine.accept("C-27")
        view = engine.customer_view()
        self.assertEqual(len(view["cases"]), 1)
        self.assertEqual(view["pending_requests"], [])

    def test_客户视图结构化展示四类信息(self):
        engine = Engine.from_documents(fixtures.clone())
        engine.accept("C-27")
        view = engine.customer_view("C-27")
        for key in ("units_still_to_deliver", "confirmed_charges",
                    "recovery_offsets", "pending_confirmation", "awaiting",
                    "disposition"):
            self.assertIn(key, view)
        self.assertEqual(view["confirmed_charges"]["total"], "85.00")
        self.assertEqual(view["recovery_offsets"]["applied"], "55.00")

    def test_未受理不能查看结清(self):
        engine = Engine.from_documents(fixtures.clone())
        with self.assertRaises(ExchangeError) as caught:
            engine.settlement("C-27")
        self.assertEqual(caught.exception.code, "not_accepted")

    def test_不存在的取消单(self):
        engine = Engine.from_documents(fixtures.clone())
        with self.assertRaises(ExchangeError) as caught:
            engine.accept("C-99")
        self.assertEqual(caught.exception.code, "unknown_case")


if __name__ == "__main__":
    unittest.main()
