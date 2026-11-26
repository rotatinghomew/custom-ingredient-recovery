"""交换材料的数据结构。

各文件（orders / work / disposition）是互相独立的业务方记录，此处只做
基础格式校验，不在此处推断业务事实。金额一律使用 ``decimal.Decimal``；
未提供的测量、送达或批准保持 ``None``（即"本次交换未报告"）。

除了 README 描述的三个文件外，模型对下列可选字段留出位置，用于承载
"持续办理"过程中后到的资料：

* ``orders.lines[].delivered_units``：已交付数量，缺省 0。
* ``orders.lines[].spec`` / ``orders.lines[].terms``：明细自己的规格版本
  与计费条款；未提供时沿用订单级设置。
* ``orders.authorized_submitters``：除客户本身外有权提交变更的经办方。
* ``work[].batch_id`` / ``work[].batch_units``：整批物料及整批数量；一批
  通用料只分出一部分用于定制时，按 ``batch_units`` 分摊整批成本。
* ``work[].authorized_by``：报废/处置的授权仓班。
* ``disposition.receipts[]`` 的 ``cancel``、``portions``、``spec``、
  ``authorized_by``：不带新订单的回用、报废或处置费回执。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

from .errors import ExchangeError

# 只写日期（不带时刻）的期限按当日结束计，采用材料中出现的 +08:00 口径。
DEFAULT_TZ = timezone(timedelta(hours=8))

NODE_STANDARD = "standard"
NODE_ALLOCATED = "allocated"
NODE_CUSTOM_COMMITTED = "custom_committed"
NODE_CONSUMED = "consumed"
NODE_SCRAPPED = "scrapped"

NODE_KINDS = (NODE_STANDARD, NODE_ALLOCATED, NODE_CUSTOM_COMMITTED,
              NODE_CONSUMED, NODE_SCRAPPED)
GENERIC_KINDS = (NODE_STANDARD, NODE_ALLOCATED)

DISPOSAL_REUSE = "reuse"
DISPOSAL_REWORK = "rework"
DISPOSAL_CONVERT = "convert"
DISPOSAL_SCRAP = "scrap"

COST_TYPES = ("irreversible_packaging", "committed_labour", "actual_disposal")

RECEIPT_EVENTS = (
    "conversion",              # 改制实际发生
    "reworked",                # 改制完成
    "paid",                    # 实际收到净款（未扣改制费）
    "cancelled_by_new_buyer",  # 新订单撤回，货还在
    "scrapped",                # 报废回执（需授权仓班）
    "reused",                  # 通用料回用/领回库存
    "disposal_cost",           # 其它实际处置支出
)


def parse_time(value: Any, where: str) -> datetime:
    if not isinstance(value, str):
        raise ExchangeError(f"{where}: 时间必须是带偏移量的 ISO 8601 文本")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ExchangeError(f"{where}: 无法解析时间 {value!r}") from exc
    if parsed.tzinfo is None:
        raise ExchangeError(f"{where}: 时间缺少偏移量")
    return parsed


DATE_ONLY_END = datetime(1, 1, 1, tzinfo=timezone.utc)  # 哨兵：仅日期


def parse_deadline(value: Any, where: str) -> datetime:
    """截止日允许只写日期；日期表示"当日结束"，用 ``DATE_ONLY_END`` 哨兵
    记住这一点，输出时仍按原样给日期，避免把 23:59:59.999999 当作真实时刻。"""
    if isinstance(value, str):
        try:
            plain = date.fromisoformat(value)
        except ValueError:
            return parse_time(value, where)
        return datetime.combine(plain, DATE_ONLY_END.timetz())
    return parse_time(value, where)


def fmt_time(value: Optional[datetime]) -> Optional[str]:
    if value is None:
        return None
    if value.timetz() == DATE_ONLY_END.timetz():
        return value.date().isoformat()
    return value.isoformat()


def fmt_instant(value: datetime) -> str:
    return value.isoformat()


def parse_money(value: Any, where: str) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise ExchangeError(f"{where}: 金额缺失")
    if isinstance(value, Decimal):
        return value
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ExchangeError(f"{where}: 无法解析金额 {value!r}") from exc
    if not amount.is_finite():
        raise ExchangeError(f"{where}: 金额必须是有限值")
    return amount


def parse_optional_money(value: Any, where: str) -> Optional[Decimal]:
    if value is None:
        return None
    return parse_money(value, where)


def require_str(value: Any, where: str) -> str:
    if not isinstance(value, str) or not value:
        raise ExchangeError(f"{where}: 缺少文本字段")
    return value


def require_units(value: Any, where: str, *, optional: bool = False) -> Optional[int]:
    if value is None and optional:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ExchangeError(f"{where}: 数量必须是非负整数")
    return value


def _dict(data: Any, where: str) -> dict:
    if not isinstance(data, dict):
        raise ExchangeError(f"{where}: 期望 JSON 对象")
    return data


def _list(data: dict, key: str, where: str) -> list:
    value = data.get(key, [])
    if not isinstance(value, list):
        raise ExchangeError(f"{where}.{key}: 期望数组")
    return value


def _str_tuple(data: dict, key: str, where: str) -> tuple:
    return tuple(require_str(x, f"{where}.{key}") for x in _list(data, key, where))


@dataclass(frozen=True)
class OrderLine:
    id: str
    sku: str
    units: int
    cancel_until: datetime
    survives_partial: bool
    delivered_units: int = 0
    spec: Optional[str] = None
    terms: Optional["Terms"] = None


@dataclass(frozen=True)
class Terms:
    cancellable_before: tuple
    eligible_costs: tuple
    recovery_hold_to: Optional[datetime]
    saved_packing_rate_per_unit: Optional[Decimal]

    def can_cancel_in_state(self, kind: str) -> bool:
        return kind in self.cancellable_before

    def cost_eligible(self, cost_type: Optional[str]) -> bool:
        return cost_type is not None and cost_type in self.eligible_costs


@dataclass(frozen=True)
class Request:
    id: str
    by: str
    line: str
    cancel_units: int
    spec: str
    received_at: datetime
    correction_of: Optional[str] = None
    revision: int = 0

    @property
    def key(self) -> tuple:
        return (self.id, self.revision)


@dataclass(frozen=True)
class PurchaseOrder:
    id: str
    buyer: str
    currency: str
    spec: str
    lines: dict
    terms: Terms
    requests: list
    authorized_submitters: frozenset = frozenset()
    authorized_warehouses: frozenset = frozenset()

    def line_terms(self, line: OrderLine) -> Terms:
        return line.terms or self.terms

    def line_spec(self, line: OrderLine) -> str:
        return line.spec or self.spec

    def may_submit(self, party: str) -> bool:
        return party == self.buyer or party in self.authorized_submitters


@dataclass(frozen=True)
class WorkRecord:
    id: str
    line: str
    portion: str
    units: int
    kind: str
    cost_type: Optional[str]
    amount: Optional[Decimal]
    at: datetime
    sent_at: Optional[datetime]
    batch_id: Optional[str] = None
    batch_units: Optional[int] = None
    authorized_by: Optional[str] = None

    @property
    def basis_units(self) -> int:
        """整批成本的分摊基数。通用料可能只分出一部分用于定制。"""
        return self.batch_units or self.units

    @property
    def is_late(self) -> bool:
        return self.sent_at is not None

    def provable_at(self, moment: datetime) -> bool:
        """状态时点与提交时间都不晚于 ``moment`` 才算受理时已证实。"""
        if self.at > moment:
            return False
        if self.sent_at is not None and self.sent_at > moment:
            return False
        return True


@dataclass(frozen=True)
class Offer:
    id: str
    new_order: str
    portions: tuple
    units: int
    approved_spec: str
    due: datetime
    expected_net: Optional[Decimal] = None


@dataclass(frozen=True)
class Receipt:
    id: str
    offer: Optional[str]
    event: str
    units: int
    at: datetime
    cost: Optional[Decimal] = None
    net_before_conversion: Optional[Decimal] = None
    cancel: Optional[str] = None
    portions: tuple = ()
    spec: Optional[str] = None
    authorized_by: Optional[str] = None


@dataclass(frozen=True)
class SignedAccount:
    id: str
    cancel: str
    signed_costs: tuple
    posted_at: datetime
    approved: bool = True


@dataclass(frozen=True)
class DispositionFile:
    offers: dict
    receipts: list
    accounts: list


@dataclass
class Exchange:
    purchase: PurchaseOrder
    work: list
    disposition: DispositionFile
    by_id: dict = field(default_factory=dict, repr=False)


# --------------------------------------------------------------------------
# 解析
# --------------------------------------------------------------------------


def _load_terms(raw: Any, where: str) -> Terms:
    terms_raw = _dict(raw, where)
    rate = terms_raw.get("saved_packing_rate_per_unit")
    hold = terms_raw.get("recovery_hold_to")
    return Terms(
        cancellable_before=_str_tuple(terms_raw, "cancellable_before", where),
        eligible_costs=_str_tuple(terms_raw, "eligible_costs", where),
        recovery_hold_to=parse_deadline(hold, f"{where}.recovery_hold_to") if hold else None,
        saved_packing_rate_per_unit=parse_optional_money(
            rate, f"{where}.saved_packing_rate_per_unit"),
    )


def parse_request(row: Any, where: str, *, revision: int = 0) -> Request:
    row = _dict(row, where)
    request_id = require_str(row.get("id"), f"{where}.id")
    correction_of = row.get("correction_of")
    if correction_of and correction_of != request_id:
        raise ExchangeError(
            f"{where}.correction_of: 更正必须保留原编号 {request_id!r}")
    return Request(
        id=request_id,
        by=require_str(row.get("by"), f"{where}.by"),
        line=require_str(row.get("line"), f"{where}.line"),
        cancel_units=require_units(row.get("cancel_units"), f"{where}.cancel_units"),
        spec=require_str(row.get("spec"), f"{where}.spec"),
        received_at=parse_time(row.get("received_at"), f"{where}.received_at"),
        correction_of=correction_of,
        revision=revision,
    )


def next_revision(requests, request_id: str) -> int:
    """同一编号的更正保留原编号，修订号顺延。"""
    current = -1
    for row in requests:
        if row.id == request_id:
            current = max(current, row.revision)
    return current + 1


def load_purchase(raw: Any) -> PurchaseOrder:
    data = _dict(raw, "orders")
    lines = {}
    for index, row in enumerate(_list(data, "lines", "orders")):
        where = f"orders.lines[{index}]"
        row = _dict(row, where)
        line_id = require_str(row.get("id"), f"{where}.id")
        if line_id in lines:
            raise ExchangeError(f"{where}.id: 明细编号重复 {line_id!r}")
        line_terms = None
        if row.get("terms") is not None:
            line_terms = _load_terms(row.get("terms"), f"{where}.terms")
        lines[line_id] = OrderLine(
            id=line_id,
            sku=require_str(row.get("sku"), f"{where}.sku"),
            units=require_units(row.get("units"), f"{where}.units"),
            cancel_until=parse_time(row.get("cancel_until"), f"{where}.cancel_until"),
            survives_partial=bool(row.get("survives_partial")),
            delivered_units=require_units(
                row.get("delivered_units", 0), f"{where}.delivered_units"),
            spec=row.get("spec"),
            terms=line_terms,
        )
    if not lines:
        raise ExchangeError("orders.lines: 订单至少需要一条明细")
    terms = _load_terms(data.get("terms"), "orders.terms")
    requests = []
    revisions = {}
    for index, row in enumerate(_list(data, "requests", "orders")):
        where = f"orders.requests[{index}]"
        row = _dict(row, where)
        request_id = require_str(row.get("id"), f"{where}.id")
        correction_of = row.get("correction_of")
        revision = 0
        if correction_of:
            if request_id not in revisions:
                raise ExchangeError(f"{where}.correction_of: 没有可更正的原申请")
            revision = revisions[request_id] + 1
        elif request_id in revisions:
            raise ExchangeError(
                f"{where}.id: 申请编号重复 {request_id!r}，更正须带 correction_of")
        parsed = parse_request(row, where, revision=revision)
        if parsed.line not in lines:
            raise ExchangeError(f"{where}.line: 订单没有明细 {parsed.line!r}")
        revisions[request_id] = revision
        requests.append(parsed)
    auth_raw = data.get("authorized_submitters")
    if auth_raw is not None and not isinstance(auth_raw, list):
        raise ExchangeError("orders.authorized_submitters: 期望数组")
    warehouse_raw = data.get("authorized_warehouses")
    if warehouse_raw is not None and not isinstance(warehouse_raw, list):
        raise ExchangeError("orders.authorized_warehouses: 期望数组")
    return PurchaseOrder(
        id=require_str(data.get("id"), "orders.id"),
        buyer=require_str(data.get("buyer"), "orders.buyer"),
        currency=require_str(data.get("currency"), "orders.currency"),
        spec=require_str(data.get("spec"), "orders.spec"),
        lines=lines,
        terms=terms,
        requests=requests,
        authorized_submitters=frozenset(auth_raw or ()),
        authorized_warehouses=frozenset(warehouse_raw or ()),
    )


def parse_work_record(row: Any, where: str) -> WorkRecord:
    row = _dict(row, where)
    record_id = require_str(row.get("id"), f"{where}.id")
    kind = require_str(row.get("kind"), f"{where}.kind")
    if kind not in NODE_KINDS:
        raise ExchangeError(f"{where}.kind: 未知节点状态 {kind!r}")
    # cost_type 可以是任意成本项目；是否可向客户主张只由合同 terms 决定。
    # 未约定的项目会进入 excluded 列表，不会被计入可计费金额。
    cost_type = row.get("cost_type")
    if cost_type is not None and not isinstance(cost_type, str):
        raise ExchangeError(f"{where}.cost_type: 成本项目必须是文本")
    if cost_type == "":
        cost_type = None
    sent_at = row.get("sent_at")
    record = WorkRecord(
        id=record_id,
        line=require_str(row.get("line"), f"{where}.line"),
        portion=require_str(row.get("portion"), f"{where}.portion"),
        units=require_units(row.get("units"), f"{where}.units"),
        kind=kind,
        cost_type=cost_type,
        amount=parse_optional_money(row.get("amount"), f"{where}.amount"),
        at=parse_time(row.get("at"), f"{where}.at"),
        sent_at=parse_time(sent_at, f"{where}.sent_at") if sent_at is not None else None,
        batch_id=row.get("batch_id"),
        batch_units=require_units(row.get("batch_units"), f"{where}.batch_units",
                                  optional=True),
        authorized_by=row.get("authorized_by"),
    )
    if record.batch_units is not None and record.batch_units < record.units:
        raise ExchangeError(
            f"{where}.batch_units: 整批数量不得小于本客户分得的数量")
    return record


def parse_receipt(row: Any, where: str, offers: dict) -> Receipt:
    row = _dict(row, where)
    receipt_id = require_str(row.get("id"), f"{where}.id")
    offer_id = row.get("offer")
    if offer_id is not None:
        if offer_id not in offers:
            raise ExchangeError(f"{where}.offer: 没有报价 {offer_id!r}")
    elif not row.get("cancel"):
        raise ExchangeError(f"{where}: 回执必须关联报价或取消单")
    portions = row.get("portions", [])
    if not isinstance(portions, list):
        raise ExchangeError(f"{where}.portions: 期望数组")
    return Receipt(
        id=receipt_id,
        offer=offer_id,
        event=require_str(row.get("event"), f"{where}.event"),
        units=require_units(row.get("units"), f"{where}.units"),
        at=parse_time(row.get("at"), f"{where}.at"),
        cost=parse_optional_money(row.get("cost"), f"{where}.cost"),
        net_before_conversion=parse_optional_money(
            row.get("net_before_conversion"), f"{where}.net_before_conversion"),
        cancel=row.get("cancel"),
        portions=tuple(require_str(x, f"{where}.portions") for x in portions),
        spec=row.get("spec"),
        authorized_by=row.get("authorized_by"),
    )


def parse_offer(row: Any, where: str) -> Offer:
    row = _dict(row, where)
    portions = row.get("portions")
    if not isinstance(portions, list) or not portions:
        raise ExchangeError(f"{where}.portions: 期望非空数组")
    return Offer(
        id=require_str(row.get("id"), f"{where}.id"),
        new_order=require_str(row.get("new_order"), f"{where}.new_order"),
        portions=tuple(require_str(x, f"{where}.portions") for x in portions),
        units=require_units(row.get("units"), f"{where}.units"),
        approved_spec=require_str(row.get("approved_spec"), f"{where}.approved_spec"),
        due=parse_deadline(row.get("due"), f"{where}.due"),
        expected_net=parse_optional_money(row.get("expected_net"), f"{where}.expected_net"),
    )


def load_work(raw: Any) -> list:
    if not isinstance(raw, list):
        raise ExchangeError("work: 期望数组")
    records = []
    seen = set()
    for index, row in enumerate(raw):
        record = parse_work_record(row, f"work[{index}]")
        if record.id in seen:
            raise ExchangeError(f"work[{index}].id: 工序编号重复 {record.id!r}")
        seen.add(record.id)
        records.append(record)
    return records


def load_disposition(raw: Any) -> DispositionFile:
    data = _dict(raw, "disposition")
    offers = {}
    for index, row in enumerate(_list(data, "offers", "disposition")):
        offer = parse_offer(row, f"disposition.offers[{index}]")
        if offer.id in offers:
            raise ExchangeError(f"disposition.offers[{index}].id: 报价编号重复 {offer.id!r}")
        offers[offer.id] = offer
    receipts = []
    seen = set()
    for index, row in enumerate(_list(data, "receipts", "disposition")):
        receipt = parse_receipt(row, f"disposition.receipts[{index}]", offers)
        if receipt.id in seen:
            raise ExchangeError(
                f"disposition.receipts[{index}].id: 回执编号重复 {receipt.id!r}")
        seen.add(receipt.id)
        receipts.append(receipt)
    accounts = _load_accounts(data.get("accounts"))
    _check_disposition_events(receipts)
    return DispositionFile(offers=offers, receipts=receipts, accounts=accounts)


def _load_accounts(raw: Any) -> list:
    if raw is None:
        return []
    rows = raw if isinstance(raw, list) else [raw]
    accounts = []
    seen = set()
    for index, row in enumerate(rows):
        where = f"disposition.accounts[{index}]"
        row = _dict(row, where)
        account_id = require_str(row.get("id"), f"{where}.id")
        if account_id in seen:
            raise ExchangeError(f"{where}.id: 财务凭证编号重复 {account_id!r}")
        seen.add(account_id)
        signed = row.get("signed_costs")
        if not isinstance(signed, list):
            raise ExchangeError(f"{where}.signed_costs: 期望数组")
        accounts.append(SignedAccount(
            id=account_id,
            cancel=require_str(row.get("cancel"), f"{where}.cancel"),
            signed_costs=tuple(require_str(x, f"{where}.signed_costs") for x in signed),
            posted_at=parse_time(row.get("posted_at"), f"{where}.posted_at"),
            approved=bool(row.get("approved", True)),
        ))
    return accounts


def _check_disposition_events(receipts: list) -> None:
    for receipt in receipts:
        if receipt.event not in RECEIPT_EVENTS:
            raise ExchangeError(
                f"disposition.receipts[{receipt.id}]: 未知事件 {receipt.event!r}")
        if receipt.event in ("conversion", "reworked", "disposal_cost") \
                and receipt.cost is None:
            raise ExchangeError(
                f"disposition.receipts[{receipt.id}]: {receipt.event} 缺少 cost")
        if receipt.event == "paid" and receipt.net_before_conversion is None:
            raise ExchangeError(
                f"disposition.receipts[{receipt.id}]: paid 缺少 net_before_conversion")
        if receipt.event == "paid" and receipt.offer is None:
            raise ExchangeError(
                f"disposition.receipts[{receipt.id}]: paid 必须关联新订单报价")
        if receipt.event in ("scrapped", "reused") and receipt.offer is None \
                and not receipt.cancel:
            raise ExchangeError(
                f"disposition.receipts[{receipt.id}]: {receipt.event} 必须指明取消单")


def load_exchange(purchase_raw: Any, work_raw: Any, disposition_raw: Any) -> Exchange:
    purchase = load_purchase(purchase_raw)
    work = load_work(work_raw)
    disposition = load_disposition(disposition_raw)
    for record in work:
        if record.line not in purchase.lines:
            raise ExchangeError(f"work[{record.id}].line: 订单没有明细 {record.line!r}")
    account_ids = {account.id for account in disposition.accounts}
    for receipt in disposition.receipts:
        if receipt.id in account_ids:
            raise ExchangeError(f"disposition: 回执与财务凭证编号冲突 {receipt.id!r}")
    known = {request.id for request in purchase.requests}
    for account in disposition.accounts:
        if account.cancel not in known:
            raise ExchangeError(
                f"disposition.accounts[{account.id}].cancel: 没有申请 {account.cancel!r}")
    return Exchange(purchase=purchase, work=work, disposition=disposition,
                    by_id={record.id: record for record in work})


def load_from_documents(documents: dict) -> Exchange:
    """documents: {"orders"|"purchase": raw, "work": raw, "disposition": raw}"""
    purchase = documents.get("orders", documents.get("purchase"))
    if purchase is None or "work" not in documents or "disposition" not in documents:
        raise ExchangeError("缺少 orders/work/disposition 文档")
    return load_exchange(purchase, documents["work"], documents["disposition"])
