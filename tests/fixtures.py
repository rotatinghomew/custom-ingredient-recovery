"""测试辅助：内存中的交换文档与常用构造器。"""

from __future__ import annotations

import copy


def sample():
    """与 inputs/ 样例等价的文档（深拷贝，测试间互不影响）。"""
    return {
        "orders": {
            "id": "CUSTOM-71",
            "buyer": "CUST-19",
            "currency": "CNY",
            "spec": "SP61-r2",
            "lines": [
                {
                    "id": "A", "sku": "F60", "units": 100,
                    "cancel_until": "2026-12-03T11:00:00+08:00",
                    "survives_partial": True,
                },
                {
                    "id": "B", "sku": "F61", "units": 140,
                    "cancel_until": "2026-12-03T09:00:00+08:00",
                    "survives_partial": False,
                },
            ],
            "terms": {
                "cancellable_before": ["standard", "allocated", "custom_committed"],
                "eligible_costs": ["irreversible_packaging", "committed_labour",
                                   "actual_disposal"],
                "recovery_hold_to": "2026-12-22",
                "saved_packing_rate_per_unit": "0.34",
            },
            "requests": [
                {
                    "id": "C-27", "by": "CUST-19", "line": "A",
                    "cancel_units": 60, "spec": "SP61-r2",
                    "received_at": "2026-12-03T10:26:00+08:00",
                },
            ],
        },
        "work": [
            {
                "id": "P-512", "line": "A", "portion": "H12", "units": 60,
                "kind": "allocated", "cost_type": "standard",
                "amount": "75.00", "at": "2026-12-03T09:38:00+08:00",
            },
            {
                "id": "P-519", "line": "A", "portion": "H12", "units": 60,
                "kind": "custom_committed", "cost_type": "irreversible_packaging",
                "amount": "85.00", "at": "2026-12-03T10:20:00+08:00",
                "sent_at": "2026-12-03T12:15:00+08:00",
            },
            {
                "id": "P-520", "line": "A", "portion": "H13", "units": 40,
                "kind": "custom_committed", "cost_type": "committed_labour",
                "amount": "67.00", "at": "2026-12-03T10:22:00+08:00",
            },
        ],
        "disposition": {
            "offers": [
                {
                    "id": "RE-1", "new_order": "ALT-71", "portions": ["H12"],
                    "units": 38, "approved_spec": "SP61-r2",
                    "due": "2026-12-12", "expected_net": "70.00",
                },
                {
                    "id": "RE-2", "new_order": "ALT-72", "portions": ["H12"],
                    "units": 38, "approved_spec": "SP61-r3",
                    "due": "2026-12-15", "expected_net": "64.00",
                },
            ],
            "receipts": [
                {
                    "id": "RT1", "offer": "RE-1", "event": "conversion",
                    "units": 38, "cost": "11.00",
                    "at": "2026-12-03T12:30:00+08:00",
                },
                {
                    "id": "RT2", "offer": "RE-1",
                    "event": "cancelled_by_new_buyer",
                    "units": 38, "at": "2026-12-03T13:10:00+08:00",
                },
                {
                    "id": "RT3", "offer": "RE-2", "event": "paid",
                    "units": 38, "net_before_conversion": "66.00",
                    "at": "2026-12-03T14:50:00+08:00",
                },
            ],
            "accounts": {
                "id": "INV-5", "cancel": "C-27", "signed_costs": ["P-519"],
                "posted_at": "2026-12-03T12:20:00+08:00",
            },
        },
    }


def clone(documents=None):
    return copy.deepcopy(documents or sample())


def blank(**overrides):
    """最小订单：单明细、单申请，便于逐条验证规则。"""
    documents = {
        "orders": {
            "id": "O-1",
            "buyer": "BUY-1",
            "currency": "CNY",
            "spec": "S1",
            "lines": [{
                "id": "L1", "sku": "SKU1", "units": 100,
                "cancel_until": "2026-12-01T12:00:00+08:00",
                "survives_partial": True,
            }],
            "terms": {
                "cancellable_before": ["standard", "allocated", "custom_committed"],
                "eligible_costs": ["irreversible_packaging", "committed_labour",
                                   "actual_disposal"],
                "recovery_hold_to": "2026-12-20",
                "saved_packing_rate_per_unit": "0.10",
            },
            "requests": [{
                "id": "K-1", "by": "BUY-1", "line": "L1", "cancel_units": 40,
                "spec": "S1", "received_at": "2026-12-01T10:00:00+08:00",
            }],
        },
        "work": [{
            "id": "W1", "line": "L1", "portion": "P1", "units": 100,
            "kind": "allocated", "cost_type": "irreversible_packaging",
            "amount": "20.00", "at": "2026-12-01T09:00:00+08:00",
        }],
        "disposition": {"offers": [], "receipts": [], "accounts": []},
    }
    for key, value in overrides.items():
        target = documents
        parts = key.split(".")
        for part in parts[:-1]:
            target = target[part]
        target[parts[-1]] = value
    return documents
