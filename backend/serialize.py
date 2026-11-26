"""导出为与输入同构的交换文档，便于持久化与再次载入。

导出保留原始事实（含迟到凭证），不导出任何推导结论；重新载入后再按同样
规则重算，保证"答复来自事实"而不是被缓存覆盖。
"""

from __future__ import annotations

from .models import fmt_time


def _line(line) -> dict:
    row = {
        "id": line.id,
        "sku": line.sku,
        "units": line.units,
        "cancel_until": line.cancel_until.isoformat(),
        "survives_partial": line.survives_partial,
    }
    if line.delivered_units:
        row["delivered_units"] = line.delivered_units
    if line.spec:
        row["spec"] = line.spec
    if line.terms is not None:
        row["terms"] = _terms(line.terms)
    return row


def _terms(terms) -> dict:
    return {
        "cancellable_before": list(terms.cancellable_before),
        "eligible_costs": list(terms.eligible_costs),
        "recovery_hold_to": fmt_time(terms.recovery_hold_to),
        "saved_packing_rate_per_unit": (
            None if terms.saved_packing_rate_per_unit is None
            else str(terms.saved_packing_rate_per_unit)),
    }


def _request(request) -> dict:
    row = {
        "id": request.id,
        "by": request.by,
        "line": request.line,
        "cancel_units": request.cancel_units,
        "spec": request.spec,
        "received_at": request.received_at.isoformat(),
    }
    if request.correction_of:
        row["correction_of"] = request.correction_of
    return row


def _work(record) -> dict:
    row = {
        "id": record.id,
        "line": record.line,
        "portion": record.portion,
        "units": record.units,
        "kind": record.kind,
        "at": record.at.isoformat(),
    }
    if record.cost_type is not None:
        row["cost_type"] = record.cost_type
    if record.amount is not None:
        row["amount"] = str(record.amount)
    if record.sent_at is not None:
        row["sent_at"] = record.sent_at.isoformat()
    if record.batch_id is not None:
        row["batch_id"] = record.batch_id
    if record.batch_units is not None:
        row["batch_units"] = record.batch_units
    if record.authorized_by is not None:
        row["authorized_by"] = record.authorized_by
    return row


def _offer(offer) -> dict:
    row = {
        "id": offer.id,
        "new_order": offer.new_order,
        "portions": list(offer.portions),
        "units": offer.units,
        "approved_spec": offer.approved_spec,
        "due": fmt_time(offer.due),
    }
    if offer.expected_net is not None:
        row["expected_net"] = str(offer.expected_net)
    return row


def _receipt(receipt) -> dict:
    row = {
        "id": receipt.id,
        "event": receipt.event,
        "units": receipt.units,
        "at": receipt.at.isoformat(),
    }
    # 财务账凭证由 accounts 承载，回执只保留发生事实

    if receipt.offer is not None:
        row["offer"] = receipt.offer
    if receipt.cancel is not None:
        row["cancel"] = receipt.cancel
    if receipt.cost is not None:
        row["cost"] = str(receipt.cost)
    if receipt.net_before_conversion is not None:
        row["net_before_conversion"] = str(receipt.net_before_conversion)
    if receipt.portions:
        row["portions"] = list(receipt.portions)
    if receipt.spec is not None:
        row["spec"] = receipt.spec
    if receipt.authorized_by is not None:
        row["authorized_by"] = receipt.authorized_by
    return row


def _account(account) -> dict:
    return {
        "id": account.id,
        "cancel": account.cancel,
        "signed_costs": list(account.signed_costs),
        "posted_at": account.posted_at.isoformat(),
        "approved": account.approved,
    }


def export_documents(engine) -> dict:
    purchase = engine.purchase
    orders = {
        "id": purchase.id,
        "buyer": purchase.buyer,
        "currency": purchase.currency,
        "spec": purchase.spec,
        "lines": [_line(line) for line in purchase.lines.values()],
        "terms": _terms(purchase.terms),
        "requests": [_request(row) for row in purchase.requests],
    }
    if purchase.authorized_submitters:
        orders["authorized_submitters"] = sorted(purchase.authorized_submitters)
    if purchase.authorized_warehouses:
        orders["authorized_warehouses"] = sorted(purchase.authorized_warehouses)
    disposition = engine.exchange.disposition
    return {
        "orders": orders,
        "work": [_work(row) for row in engine.exchange.work],
        "disposition": {
            "offers": [_offer(row) for row in disposition.offers.values()],
            "receipts": [_receipt(row) for row in disposition.receipts],
            "accounts": [_account(row) for row in disposition.accounts],
        },
    }
