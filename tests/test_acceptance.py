"""受理核对：权限、规格版本、期限、工厂凭证与可取消数量。"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import fixtures  # noqa: E402
from backend.engine import Engine  # noqa: E402
from backend.errors import ExchangeError  # noqa: E402


class AcceptanceChecks(unittest.TestCase):
    def engine(self, documents=None):
        return Engine.from_documents(documents or fixtures.clone())

    def test_受理核对通过并冻结答复(self):
        engine = self.engine()
        view = engine.accept("C-27")
        self.assertEqual(view["accepted_units"], 60)
        self.assertEqual(view["units_still_to_deliver"], 40)
        self.assertTrue(all(check["ok"] for check in view["checks"]))
        self.assertEqual({row["rule"] for row in view["checks"]},
                         {"submitter_authorized", "spec_version",
                          "cancel_deadline", "factory_evidence",
                          "partial_continuation"})

    def test_未登记提交方被拒(self):
        documents = fixtures.clone()
        documents["orders"]["requests"][0]["by"] = "STRANGER"
        engine = self.engine(documents)
        with self.assertRaises(ExchangeError) as caught:
            engine.accept("C-27")
        self.assertEqual(caught.exception.code, "submitter_not_authorized")
        self.assertEqual(caught.exception.status, 403)

    def test_登记经办方可以提交(self):
        documents = fixtures.clone()
        documents["orders"]["authorized_submitters"] = ["AGENT-2"]
        documents["orders"]["requests"][0]["by"] = "AGENT-2"
        engine = self.engine(documents)
        self.assertEqual(engine.accept("C-27")["accepted_units"], 60)

    def test_规格版本必须与客户确认一致(self):
        documents = fixtures.clone()
        documents["orders"]["requests"][0]["spec"] = "SP61-r1"
        engine = self.engine(documents)
        with self.assertRaises(ExchangeError) as caught:
            engine.accept("C-27")
        self.assertEqual(caught.exception.code, "spec_version_mismatch")
        self.assertEqual(caught.exception.details["expected"], "SP61-r2")

    def test_明细自带规格版本时以明细为准(self):
        documents = fixtures.clone()
        documents["orders"]["lines"][0]["spec"] = "SP61-r3"
        documents["orders"]["requests"][0]["spec"] = "SP61-r3"
        engine = self.engine(documents)
        self.assertEqual(engine.accept("C-27")["spec"], "SP61-r3")

    def test_超过约定取消期限被拒(self):
        documents = fixtures.clone()
        documents["orders"]["requests"][0]["received_at"] = "2026-12-03T11:30:00+08:00"
        engine = self.engine(documents)
        with self.assertRaises(ExchangeError) as caught:
            engine.accept("C-27")
        self.assertEqual(caught.exception.code, "past_cancel_deadline")

    def test_没有可证实生产凭证被拒(self):
        documents = fixtures.clone()
        for record in documents["work"]:
            record["at"] = "2026-12-03T10:30:00+08:00"
        engine = self.engine(documents)
        with self.assertRaises(ExchangeError) as caught:
            engine.accept("C-27")
        self.assertEqual(caught.exception.code, "no_factory_evidence")

    def test_已消耗的数量不能取消(self):
        documents = fixtures.blank()
        documents["work"] = [{
            "id": "W1", "line": "L1", "portion": "P1", "units": 100,
            "kind": "consumed", "cost_type": "committed_labour",
            "amount": "20.00", "at": "2026-12-01T09:00:00+08:00",
        }]
        engine = self.engine(documents)
        with self.assertRaises(ExchangeError) as caught:
            engine.accept("K-1")
        self.assertEqual(caught.exception.code, "no_cancellable_quantity")

    def test_申请数量超过可取消状态数量时给出缺口(self):
        documents = fixtures.blank()
        documents["orders"]["requests"][0]["cancel_units"] = 150
        engine = self.engine(documents)
        view = engine.accept("K-1")
        self.assertEqual(view["accepted_units"], 100)
        self.assertEqual(view["shortfall_units"], 50)

    def test_申请数量只按明细剩余计(self):
        documents = fixtures.blank()
        documents["orders"]["lines"][0]["delivered_units"] = 80
        documents["orders"]["requests"][0]["cancel_units"] = 50
        engine = self.engine(documents)
        view = engine.accept("K-1")
        self.assertEqual(view["accepted_units"], 20)
        self.assertEqual(view["shortfall_units"], 30)
        self.assertEqual(view["units_still_to_deliver"], 0)

    def test_期限约束申请送达而非核对时刻(self):
        engine = self.engine()
        late = engine.purchase.lines["A"].cancel_until.replace(hour=13)
        view = engine.accept("C-27", accepted_at=late)
        self.assertEqual(view["accepted_units"], 60)
        self.assertEqual(view["accepted_at"], late.isoformat())

    def test_申请本身晚于期限则被拒(self):
        documents = fixtures.clone()
        documents["orders"]["requests"][0]["received_at"] = "2026-12-03T11:30:00+08:00"
        engine = self.engine(documents)
        with self.assertRaises(ExchangeError) as caught:
            engine.accept("C-27")
        self.assertEqual(caught.exception.code, "past_cancel_deadline")

    def test_受理时刻不能早于收到时间(self):
        engine = self.engine()
        request = engine.request("C-27")
        with self.assertRaises(ExchangeError) as caught:
            engine.accept("C-27", accepted_at=request.received_at.replace(hour=8))
        self.assertEqual(caught.exception.code, "invalid_acceptance_time")

    def test_重复受理不改写首份答复(self):
        engine = self.engine()
        first = engine.accept("C-27")
        second = engine.accept("C-27")
        self.assertEqual(first, second)


class EvidenceCutoff(unittest.TestCase):
    def test_迟到凭证不计入受理答复(self):
        engine = Engine.from_documents(fixtures.clone())
        view = engine.accept("C-27")
        works = {row["work"] for row in view["claimable_at_acceptance"]["items"]}
        self.assertNotIn("P-519", works)
        self.assertIn("P-512", {row["work"]
                                for row in view["claimable_at_acceptance"]["excluded"]})

    def test_迟到凭证产生待确认差异决定(self):
        engine = Engine.from_documents(fixtures.clone())
        view = engine.accept("C-27")
        self.assertEqual(len(view["variance_decisions"]), 1)
        decision = view["variance_decisions"][0]
        self.assertEqual(decision["work"], "P-519")
        self.assertEqual(decision["status"], "pending_confirmation")
        self.assertTrue(decision["accepted_answer_kept"])
        self.assertEqual(decision["proposed_amount"], "85.00")

    def test_财务签认不等于客户确认差异(self):
        engine = Engine.from_documents(fixtures.clone())
        engine.accept("C-27")
        settlement = engine.settlement("C-27")
        self.assertEqual(settlement["charge_basis"]["variance_open"], "85.00")
        self.assertEqual(settlement["status"], "awaiting_confirmation")
        self.assertEqual(settlement["charge_basis"]["confirmed_signed"], "85.00")

    def test_客户确认差异后不再待定(self):
        engine = Engine.from_documents(fixtures.clone())
        engine.accept("C-27")
        engine.confirm_variance("C-27", "P-519")
        settlement = engine.settlement("C-27")
        self.assertEqual(settlement["charge_basis"]["variance_open"], "0.00")
        self.assertEqual(settlement["charge_basis"]["recognized_total"], "85.00")

    def test_客户可只确认部分差异(self):
        engine = Engine.from_documents(fixtures.clone())
        engine.accept("C-27")
        result = engine.confirm_variance("C-27", "P-519", amount="40.00")
        self.assertEqual(result["decision"]["open_amount"], "45.00")
        self.assertEqual(result["decision"]["status"], "pending_confirmation")

    def test_差异确认金额不能超过拟计金额(self):
        engine = Engine.from_documents(fixtures.clone())
        engine.accept("C-27")
        with self.assertRaises(ExchangeError) as caught:
            engine.confirm_variance("C-27", "P-519", amount="100.00")
        self.assertEqual(caught.exception.code, "invalid_amount")

    def test_受理后新增状态推进凭证形成差异(self):
        documents = fixtures.clone()
        documents["work"].append({
            "id": "P-900", "line": "A", "portion": "H12", "units": 60,
            "kind": "custom_committed", "cost_type": "committed_labour",
            "amount": "30.00", "at": "2026-12-03T10:10:00+08:00",
            "sent_at": "2026-12-03T15:00:00+08:00",
        })
        engine = Engine.from_documents(documents)
        view = engine.accept("C-27")
        works = [row["work"] for row in view["variance_decisions"]]
        self.assertIn("P-900", works)
        decision = next(row for row in view["variance_decisions"]
                        if row["work"] == "P-900")
        self.assertEqual(decision["open_amount"], "30.00")
        settlement = engine.settlement("C-27")
        self.assertEqual(settlement["status"], "awaiting_confirmation")

    def test_追溯影响范围随追加工厂凭证更新(self):
        engine = Engine.from_documents(fixtures.clone())
        engine.accept("C-27")
        result = engine.add_work({
            "id": "P-901", "line": "A", "portion": "H12", "units": 60,
            "kind": "custom_committed", "cost_type": "committed_labour",
            "amount": "12.00", "at": "2026-12-03T10:15:00+08:00",
            "sent_at": "2026-12-03T16:00:00+08:00",
        })
        self.assertEqual(result["affects_cases"], ["C-27"])
        factory = engine.factory_view()
        portion = next(row for row in factory["portions"]
                       if row["portion"] == "H12")
        self.assertIn("P-901", [row["work"] for row in portion["records"]])
        self.assertEqual(portion["affected_cases"][0]["case"], "C-27")


if __name__ == "__main__":
    unittest.main()
