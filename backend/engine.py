"""持续办理取消申请、在制处置与结清的领域服务。

办理顺序
========

1. **受理核对**（``accept``）：提交方权限、客户确认的规格版本、约定期限、
   工厂凭证。核对通过后形成一份冻结的受理答复；之后新增的工厂凭证不会
   改写已经给客户的答复。
2. **取消范围**：只依据受理时可证实的生产节点（``at`` 与 ``sent_at`` 都
   不晚于受理时刻）。处于合同约定可取消状态的数量才能取消；整批成本按
   整批数量分摊，只把本客户分得的部分计入，通用料不按整批成本附给单一
   客户。
3. **迟到凭证**：受理后才提交、但状态时点早于受理的工厂凭证，只生成
   "待确认差异决定"，不改变原答复。
4. **处置**（offers / receipts）：已取消部分回用、改制转售或报废。报价
   只是 pipeline，不冲减客户费用；实际收到的净款才冲抵。新订单撤回释放
   仍有实物的数量，但已发生支出只登记一次。
5. **结清**（``settlement``）：财务先确认已发生且客户认可的成本；未定
   部分留待处置结束。净回收以同一批可辨认损失为界，同一次回收只在其
   归属的取消单冲抵一次。

所有金额为 ``Decimal``，对外输出两位小数字符串；时间必须带时区。
"""

from __future__ import annotations

from collections import OrderedDict, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from typing import Optional

from .errors import Conflict, ExchangeError, NotFound
from .models import (
    NODE_ALLOCATED,
    NODE_CONSUMED,
    NODE_CUSTOM_COMMITTED,
    NODE_KINDS,
    NODE_SCRAPPED,
    NODE_STANDARD,
    fmt_time,
    Exchange,
    Offer,
    OrderLine,
    PurchaseOrder,
    Receipt,
    Request,
    Terms,
    load_from_documents,
    parse_offer,
    next_revision,
    parse_request,
    parse_receipt,
    parse_work_record,
)
from .money import ZERO, fmt, money, multiply_rate, prorated, quantize


# --------------------------------------------------------------------------
# 内部结构
# --------------------------------------------------------------------------


@dataclass
class Acceptance:
    """受理时冻结的答复；计算全部依据受理时可证实的事实。"""

    request: Request
    line: OrderLine
    terms: Terms
    cutoff: datetime
    spec: str
    portions: "OrderedDict[str, int]"
    states: dict
    basis_units: dict
    costs: list
    excluded: list
    forced_units: int
    deliverable_units: int
    complete_line_cancelled: bool
    shortfall: int
    checks: list

    @property
    def key(self) -> tuple:
        return self.request.key

    @property
    def units(self) -> int:
        return sum(self.portions.values())

    @property
    def claimable_total(self) -> Decimal:
        return quantize(sum((money(row["amount"]) for row in self.costs), ZERO))


@dataclass
class OfferState:
    offer: Offer
    active: dict = field(default_factory=lambda: defaultdict(int))   # (case, portion) -> units
    paid_units: int = 0
    withdrawn_units: int = 0
    events: list = field(default_factory=list)

    @property
    def active_units(self) -> int:
        return sum(self.active.values())

    @property
    def status(self) -> str:
        if self.paid_units >= self.offer.units:
            return "realized"
        if self.withdrawn_units and not self.paid_units:
            return "withdrawn"
        if self.paid_units or self.withdrawn_units:
            return "partial"
        if self.active_units:
            return "in_progress"
        return "pipeline"


@dataclass
class Disposition:
    states: "OrderedDict[str, OfferState]"
    remaining: dict
    problems: list


# --------------------------------------------------------------------------
# 引擎
# --------------------------------------------------------------------------


class Engine:
    """一张订制订单的持续办理服务。"""

    def __init__(self, exchange: Exchange):
        self.exchange = exchange
        self.purchase: PurchaseOrder = exchange.purchase
        self._accepted: "OrderedDict[tuple, Acceptance]" = OrderedDict()
        self._choices: list = []
        self._variance_confirmations: dict = {}   # (case, work) -> 客户确认金额
        self._sequence = 0
        self._cache_key = None
        self._cache: Optional[Disposition] = None

    # -- 载入 ---------------------------------------------------------

    @classmethod
    def from_documents(cls, documents: dict) -> "Engine":
        return cls(load_from_documents(documents))

    @classmethod
    def from_files(cls, directory) -> "Engine":
        import json
        from pathlib import Path

        directory = Path(directory)
        documents = {
            name: json.loads((directory / f"{name}.json").read_text(encoding="utf-8"))
            for name in ("orders", "work", "disposition")
        }
        return cls.from_documents(documents)

    def _invalidate(self) -> None:
        self._cache = None

    def _next_id(self, prefix: str) -> str:
        self._sequence += 1
        return f"{prefix}-{self._sequence}"

    @staticmethod
    def _moment(value: Optional[datetime]) -> datetime:
        if value is None:
            return datetime.now(timezone.utc)
        if isinstance(value, str):
            return datetime.fromisoformat(value)
        return value

    # -- 追加事实 -----------------------------------------------------

    def add_work(self, raw: dict) -> dict:
        record = parse_work_record(raw, "work[new]")
        if record.line not in self.purchase.lines:
            raise ExchangeError(f"work[{record.id}].line: 订单没有明细 {record.line!r}")
        if record.id in self.exchange.by_id:
            raise Conflict(f"工序编号已存在：{record.id}", code="duplicate_work")
        self.exchange.work.append(record)
        self.exchange.by_id[record.id] = record
        self.exchange.work.sort(key=lambda row: (row.at, row.id))
        self._invalidate()
        return {"work": record.id, "affects_cases": self.cases_for_work(record.id)}

    def add_request(self, raw: dict) -> dict:
        """登记客户新提交的变更申请；是否受理仍需另行核对。"""
        if raw.get("correction_of"):
            current = [row for row in self.purchase.requests
                       if row.id == raw.get("id")]
            if not current:
                raise NotFound(f"没有可更正的申请 {raw.get('id')}",
                               code="unknown_case")
            revision = next_revision(self.purchase.requests, raw["id"])
        else:
            if any(row.id == raw.get("id") for row in self.purchase.requests):
                raise Conflict(f"申请编号已存在：{raw.get('id')}，更正须带 correction_of",
                               code="duplicate_request")
            revision = 0
        request = parse_request(raw, "requests[new]", revision=revision)
        if request.line not in self.purchase.lines:
            raise ExchangeError(f"requests[new].line: 订单没有明细 {request.line!r}",
                                code="unknown_line")
        self.purchase.requests.append(request)
        return {
            "case": request.id,
            "revision": request.revision,
            "status": "received",
            "next": f"POST /api/cases/{request.id}/accept",
        }

    def designate_portion(self, portion: str, kind: str, *,
                          units: Optional[int] = None,
                          at: Optional[datetime] = None,
                          work_id: Optional[str] = None) -> dict:
        """厂方明确一组半成品是否已因某订单变成专用品。

        ``standard`` / ``allocated``：通用料，可用于其他单；``custom_committed``：
        已因本订单变成专用品。同一 portion 可有不同批次的部分数量，但同一
        部分不能同时既通用又专用。
        """
        if kind not in NODE_KINDS:
            raise ExchangeError(f"未知节点状态 {kind!r}", code="unknown_kind")
        existing = [row for row in self.exchange.work if row.portion == portion]
        latest = max(existing, key=lambda row: (row.at, row.id)) if existing else None
        moment = self._moment(at)
        if latest is not None and moment < latest.at:
            raise Conflict("指定时点早于该实物最近的工序记录",
                           code="designation_before_work")
        if latest is not None and latest.kind in (NODE_CONSUMED, NODE_SCRAPPED)                 and kind in (NODE_STANDARD, NODE_ALLOCATED, NODE_CUSTOM_COMMITTED):
            raise Conflict("已消耗或报废的实物不能重新指定为在制状态",
                           code="designation_after_consumption")
        if latest is not None and latest.portion == portion and latest.kind != kind                 and units is not None and units > latest.units:
            raise Conflict("指定数量超过该实物数量", code="invalid_quantity")
        payload = {
            "id": work_id or self._next_id(f"DS-{portion}"),
            "line": latest.line if latest is not None else
                    self._line_for_portion(portion),
            "portion": portion,
            "units": units if units is not None else (latest.units if latest else 0),
            "kind": kind,
            "at": moment.isoformat(),
        }
        if latest is not None and latest.batch_units is not None:
            payload["batch_units"] = latest.batch_units
        if latest is not None and latest.batch_id is not None:
            payload["batch_id"] = latest.batch_id
        result = self.add_work(payload)
        result.update({"portion": portion, "state": kind})
        return result

    def _line_for_portion(self, portion: str) -> str:
        for record in self.exchange.work:
            if record.portion == portion:
                return record.line
        raise NotFound(f"没有可辨认的实物 {portion}", code="unknown_portion")

    def add_offer(self, raw: dict) -> dict:
        offer = parse_offer(raw, "disposition.offers[new]")
        if offer.id in self.exchange.disposition.offers:
            raise Conflict(f"报价编号已存在：{offer.id}", code="duplicate_offer")
        self.exchange.disposition.offers[offer.id] = offer
        self._invalidate()
        return {"offer": offer.id, "status": "pipeline",
                "note": "预期净收入先登记，尚未办成时不冲减客户费用"}

    def add_receipt(self, raw: dict) -> dict:
        receipt = parse_receipt(raw, "disposition.receipts[new]",
                                self.exchange.disposition.offers)
        if any(row.id == receipt.id for row in self.exchange.disposition.receipts):
            raise Conflict(f"回执编号已存在：{receipt.id}", code="duplicate_receipt")
        self.exchange.disposition.receipts.append(receipt)
        self.exchange.disposition.receipts.sort(key=lambda row: (row.at, row.id))
        self._invalidate()
        disposition = self._disposition()
        errors = [row for row in disposition.problems
                  if row.get("receipt") == receipt.id]
        if errors:
            self.exchange.disposition.receipts.remove(receipt)
            self._invalidate()
            raise Conflict(errors[0]["detail"],
                           code=errors[0]["code"], details=errors[0])
        return {
            "receipt": receipt.id,
            "event": receipt.event,
            "affects_cases": self._cases_for_receipt(receipt),
        }

    def add_account(self, raw: dict) -> dict:
        from .models import _load_accounts

        account = _load_accounts(raw)[0]
        if account.cancel not in {row.id for row in self.purchase.requests}:
            raise ExchangeError(f"财务凭证的取消单不存在：{account.cancel}",
                                code="unknown_case")
        if any(row.id == account.id for row in self.exchange.disposition.accounts):
            raise Conflict(f"财务凭证编号已存在：{account.id}", code="duplicate_account")
        for cost_id in account.signed_costs:
            record = self.exchange.by_id.get(cost_id)
            if record is None:
                raise ExchangeError(f"财务凭证引用了不存在的成本凭据：{cost_id}",
                                    code="unknown_cost")
            if record.at > account.posted_at:
                raise Conflict(f"财务凭证 {account.id} 在成本发生前登记",
                               code="signed_cost_not_incurred")
        self.exchange.disposition.accounts.append(account)
        self._invalidate()
        return {"account": account.id, "case": account.cancel}

    def _cases_for_receipt(self, receipt: Receipt) -> list:
        if receipt.offer is not None:
            offer = self.exchange.disposition.offers[receipt.offer]
            return [row.request.id for row in self.accepted_cases()
                    if set(offer.portions) & set(row.portions)]
        if receipt.cancel:
            return [receipt.cancel]
        return []

    def cases_for_work(self, work_id: str) -> list:
        record = self.exchange.by_id.get(work_id)
        if record is None:
            raise NotFound(f"没有工序 {work_id}", code="unknown_work")
        return [row.request.id for row in self.accepted_cases()
                if record.line == row.request.line]

    # -- 申请 ---------------------------------------------------------

    def requests(self) -> list:
        return [
            {
                "case": row.id,
                "revision": row.revision,
                "line": row.line,
                "units": row.cancel_units,
                "spec": row.spec,
                "received_at": row.received_at.isoformat(),
                "submitted_by": row.by,
                "status": ("accepted" if row.key in self._accepted else "received"),
            }
            for row in self.purchase.requests
        ]

    def request(self, case_id: str, revision: Optional[int] = None) -> Request:
        rows = [row for row in self.purchase.requests if row.id == case_id]
        if not rows:
            raise NotFound(f"没有申请 {case_id}", code="unknown_case")
        if revision is None:
            return rows[-1]
        for row in rows:
            if row.revision == revision:
                return row
        raise NotFound(f"申请 {case_id} 没有修订版本 {revision}", code="unknown_revision")

    def _case(self, case_id: str, revision: Optional[int] = None) -> Acceptance:
        request = self.request(case_id, revision)
        acceptance = self._accepted.get(request.key)
        if acceptance is None:
            raise Conflict(f"申请 {case_id} 尚未受理", code="not_accepted")
        return acceptance

    def accepted_cases(self) -> list:
        current = {self.request(case_id).key
                   for case_id in {row.id for row in self.purchase.requests}}
        return [row for key, row in self._accepted.items() if key in current]

    # -- 受理 ---------------------------------------------------------

    def accept(self, case_id: str, *, accepted_at: Optional[datetime] = None,
               revision: Optional[int] = None) -> dict:
        request = self.request(case_id, revision)
        if request.key in self._accepted:
            return self.acceptance_view(self._accepted[request.key])
        cutoff = accepted_at or request.received_at
        if cutoff < request.received_at:
            raise ExchangeError("受理时刻不能早于申请收到时间",
                                code="invalid_acceptance_time")
        acceptance = self._compute_acceptance(request, cutoff)
        for key in [key for key in self._accepted
                    if key[0] == request.id and key != request.key]:
            del self._accepted[key]
        self._accepted[request.key] = acceptance
        self._invalidate()
        return self.acceptance_view(acceptance)

    def acceptance(self, case_id: str, revision: Optional[int] = None) -> dict:
        return self.acceptance_view(self._case(case_id, revision))

    def _compute_acceptance(self, request: Request, cutoff: datetime) -> Acceptance:
        purchase = self.purchase
        line = purchase.lines[request.line]
        terms = purchase.line_terms(line)
        checks = []

        authorized = purchase.may_submit(request.by)
        checks.append({
            "rule": "submitter_authorized",
            "ok": authorized,
            "detail": (f"{request.by} 是客户本人或已登记经办方" if authorized
                       else f"{request.by} 不是 {purchase.buyer} 或登记经办方"),
        })
        if not authorized:
            raise Conflict("提交方没有变更权限", code="submitter_not_authorized",
                           status=403,
                           details={"case": request.id, "by": request.by})

        expected_spec = purchase.line_spec(line)
        spec_ok = request.spec == expected_spec
        checks.append({
            "rule": "spec_version",
            "ok": spec_ok,
            "detail": (f"客户确认版本 {expected_spec}" if spec_ok
                       else f"申请版本 {request.spec} 与客户确认版本 {expected_spec} 不一致"),
        })
        if not spec_ok:
            raise Conflict("客户确认的规格版本不一致", code="spec_version_mismatch",
                           details={"expected": expected_spec,
                                    "submitted": request.spec})

        # 期限约束客户"提出变更"的时间；受理/核对可以在期限之后进行，
        # 只要申请本身在期限前送达。生产节点仍以受理时可证实者为准。
        deadline_ok = request.received_at <= line.cancel_until
        checks.append({
            "rule": "cancel_deadline",
            "ok": deadline_ok,
            "detail": (f"申请于 {request.received_at.isoformat()} 送达，"
                       f"约定期限 {line.cancel_until.isoformat()}" if deadline_ok
                       else f"申请送达时间晚于约定期限 {line.cancel_until.isoformat()}"),
        })
        if not deadline_ok:
            raise Conflict("申请已超过可取消期限", code="past_cancel_deadline",
                           details={"cancel_until": line.cancel_until.isoformat()})

        records = self._records_for_line(line.id)
        provable = [row for row in records if row.provable_at(cutoff)]
        checks.append({
            "rule": "factory_evidence",
            "ok": bool(provable),
            "detail": (f"受理时可证实的生产节点 {len(provable)} 条" if provable
                       else "受理时没有可证实的生产节点"),
        })
        if not provable:
            raise Conflict("缺少可证实的工厂凭证", code="no_factory_evidence")

        if request.cancel_units <= 0:
            raise ExchangeError("取消数量必须大于零", code="invalid_quantity")

        remaining_line = self._line_remaining(line, request.key)
        if remaining_line <= 0:
            raise Conflict("该明细已无可取消数量", code="line_fully_committed")

        states = self._states_at(records, cutoff)
        free_portions = self._free_portion_units(line, request.key, states)
        if sum(free_portions.values()) <= 0:
            raise Conflict("该明细的实物已全部被其他取消单占用",
                           code="line_fully_committed")
        target = min(request.cancel_units, remaining_line,
                     sum(free_portions.values()))
        portions, selected = self._select_units(free_portions, states, target, terms)
        if not portions:
            raise Conflict(
                "受理时可取消状态的数量为零；已消耗或报废的数量不能取消",
                code="no_cancellable_quantity",
                details={"states": {name: record.kind
                                    for name, record in states.items()}})
        accepted = sum(portions.values())
        forced = 0
        if not line.survives_partial:
            # 该明细不允许部分继续：受理时仍可取消状态的全部数量一并进入
            # 处置，客户只申请了其中一部分时，多出来的部分也按取消办理。
            full, full_states = self._select_units(
                free_portions, states, min(remaining_line, sum(free_portions.values())),
                terms)
            if len(full) > len(portions) or sum(full.values()) > accepted:
                forced = sum(full.values()) - accepted
                portions, selected = full, full_states
        shortfall = request.cancel_units - accepted
        if forced:
            checks.append({
                "rule": "whole_line_cancelled",
                "ok": True,
                "detail": "该明细不允许部分继续，剩余可处置数量一并取消并进入处置",
            })
        checks.append({
            "rule": "partial_continuation",
            "ok": line.survives_partial,
            "detail": ("允许部分继续制作，仍要交原客户的部分不进入处置"
                       if line.survives_partial
                       else "不允许部分继续，该明细整体进入处置"),
        })

        costs, excluded = self._claimable_costs(records, cutoff, portions, terms)
        after = line.units - line.delivered_units - sum(portions.values())
        deliverable = max(after, 0) if line.survives_partial else 0
        complete = (not line.survives_partial) and bool(portions)
        return Acceptance(
            request=request,
            line=line,
            terms=terms,
            cutoff=cutoff,
            spec=expected_spec,
            portions=portions,
            states={name: record.kind for name, record in selected.items()},
            basis_units={name: record.basis_units for name, record in selected.items()},
            costs=costs,
            excluded=excluded,
            forced_units=forced,
            deliverable_units=deliverable,
            complete_line_cancelled=complete,
            shortfall=max(shortfall, 0),
            checks=checks,
        )

    def _records_for_line(self, line_id: str) -> list:
        return sorted((row for row in self.exchange.work if row.line == line_id),
                      key=lambda row: (row.at, row.id))

    def _line_remaining(self, line: OrderLine, exclude: tuple) -> int:
        used = sum(row.units for row in self._accepted.values()
                   if row.request.line == line.id and row.key != exclude)
        return max(line.units - line.delivered_units - used, 0)

    def _free_portion_units(self, line: OrderLine, exclude: tuple,
                            states: dict) -> "OrderedDict[str, int]":
        """每个实物部分尚未被其他取消单占用的数量。

        portion（可辨认实物）是处置的边界：两个取消单不能同时处置同一批
        实物。这里按 portion 扣减已受理的数量，受理顺序早的优先。
        """
        used: dict = {}
        for row in self._accepted.values():
            if row.request.line != line.id or row.key == exclude:
                continue
            for portion, units in row.portions.items():
                used[portion] = used.get(portion, 0) + units
        free: "OrderedDict[str, int]" = OrderedDict()
        for portion, record in states.items():
            remaining = max(record.units - used.get(portion, 0), 0)
            free[portion] = remaining
        return free

    @staticmethod
    def _states_at(records: list, cutoff: datetime) -> "OrderedDict[str, WorkRecord]":
        latest = OrderedDict()
        for record in records:
            if record.at > cutoff:
                continue
            latest[record.portion] = record
        return latest

    @staticmethod
    def _select_units(free_portions: dict, states: dict, target: int, terms: Terms):
        portions: "OrderedDict[str, int]" = OrderedDict()
        selected = {}
        remaining = target
        for portion, record in states.items():
            if remaining <= 0:
                break
            if not terms.can_cancel_in_state(record.kind):
                continue
            take = min(remaining, free_portions.get(portion, 0))
            if take <= 0:
                continue
            portions[portion] = take
            selected[portion] = record
            remaining -= take
        return portions, selected

    def _claimable_costs(self, records: list, cutoff: datetime, portions: dict,
                         terms: Terms):
        """受理时可证实、且属于约定可计费项目的成本。

        同一 portion 上同一 cost_type 只取时点最晚的一条，避免把阶段性
        重复登记都当成可主张成本。整批成本按 batch_units 分摊。
        """
        latest = {}
        excluded = []
        for record in records:
            if not record.provable_at(cutoff) or record.portion not in portions:
                continue
            if record.amount is None:
                continue
            if not terms.cost_eligible(record.cost_type):
                excluded.append({
                    "work": record.id,
                    "portion": record.portion,
                    "cost_type": record.cost_type,
                    "amount": fmt(record.amount),
                    "reason": f"成本项目 {record.cost_type} 不在约定可计费范围",
                })
                continue
            key = (record.portion, record.cost_type)
            current = latest.get(key)
            if current is None or (record.at, record.id) >= (current.at, current.id):
                latest[key] = record
        costs = []
        for (portion, cost_type), record in sorted(latest.items()):
            units = portions[portion]
            amount = prorated(record.amount, units, record.basis_units)
            costs.append({
                "work": record.id,
                "portion": portion,
                "units": units,
                "basis_units": record.basis_units,
                "cost_type": cost_type,
                "amount": fmt(amount),
                "since": record.at.isoformat(),
                "source": "provable_at_acceptance",
            })
        return costs, excluded

    def _late_variances(self, acceptance: Acceptance) -> list:
        cutoff = acceptance.cutoff
        decisions = []
        for record in self._records_for_line(acceptance.line.id):
            if not record.is_late:
                continue
            if record.sent_at <= cutoff or record.at > cutoff:
                continue
            if record.portion not in acceptance.portions:
                continue
            units = min(record.units, acceptance.portions[record.portion])
            proposed = ZERO
            effects = []
            if record.amount is not None and acceptance.terms.cost_eligible(
                    record.cost_type):
                proposed = prorated(record.amount, units, record.basis_units)
                effects.append("additional_charge")
            if record.kind in (NODE_CONSUMED, NODE_SCRAPPED):
                effects.append("accepted_quantity_at_risk")
            if not effects:
                effects.append("state_advanced")
            # 财务签认只说明成本已入账，不等于客户已确认差异决定。
            # 差异决定须由客户确认后才并入结清。
            recognized = self._recognized_for_work(acceptance.request.id, record.id)
            confirmed = money(self._variance_confirmations.get(
                (acceptance.request.id, record.id), ZERO))
            open_amount = max(proposed - confirmed, ZERO)
            decisions.append({
                "id": f"VD-{acceptance.request.id}-{record.id}",
                "case": acceptance.request.id,
                "scope": {"line": acceptance.line.id,
                          "portion": record.portion,
                          "units": units},
                "work": record.id,
                "state_at_applied_time": record.kind,
                "proposed_amount": fmt(proposed),
                "recognized_amount": fmt(recognized),
                "customer_confirmed_amount": fmt(confirmed),
                "open_amount": fmt(open_amount),
                "effects": effects,
                "status": ("confirmed_by_customer" if open_amount == ZERO
                           and proposed >= ZERO and (proposed > ZERO or confirmed > ZERO)
                           else "pending_confirmation"),
                "accepted_answer_kept": True,
                "sent_at": record.sent_at.isoformat(),
                "state_at": record.at.isoformat(),
                "reason": "工厂实际凭证在受理后才提交，但状态时点早于受理；"
                          "保留受理时给客户的答复，差异留待确认。",
            })
        return decisions

    def confirm_variance(self, case_id: str, work_id: str, *,
                         amount: Optional[str] = None, by: str = "customer") -> dict:
        """客户确认一笔迟到凭证形成的差异决定（可只确认部分金额）。"""
        acceptance = self._case(case_id)
        decision = next((row for row in self._late_variances(acceptance)
                         if row["work"] == work_id), None)
        if decision is None:
            raise NotFound(f"取消单 {case_id} 没有工序 {work_id} 的差异决定",
                           code="unknown_variance")
        proposed = money(decision["proposed_amount"])
        confirmed = proposed if amount is None else money(amount)
        if confirmed < ZERO or confirmed > proposed:
            raise ExchangeError("确认金额必须在 0 与拟计金额之间",
                                code="invalid_amount")
        self._variance_confirmations[(case_id, work_id)] = confirmed
        self._invalidate()
        return {
            "case": case_id,
            "work": work_id,
            "confirmed_amount": fmt(confirmed),
            "by": by,
            "decision": next(row for row in self._late_variances(acceptance)
                             if row["work"] == work_id),
        }

    def _recognized_for_work(self, case_id: str, work_id: str) -> Decimal:
        record = self.exchange.by_id.get(work_id)
        if record is None:
            return ZERO
        for account in self.exchange.disposition.accounts:
            if account.cancel != case_id or not account.approved:
                continue
            if work_id in account.signed_costs:
                units = min(record.units, self._case(case_id).portions.get(
                    record.portion, 0))
                return prorated(record.amount or ZERO, units, record.basis_units)
        return ZERO

    def acceptance_view(self, acceptance: Acceptance) -> dict:
        request = acceptance.request
        variances = self._late_variances(acceptance)
        return {
            "case": request.id,
            "revision": request.revision,
            "order": self.purchase.id,
            "buyer": self.purchase.buyer,
            "line": request.line,
            "sku": acceptance.line.sku,
            "spec": acceptance.spec,
            "requested_units": request.cancel_units,
            "accepted_units": acceptance.units,
            "forced_units": acceptance.forced_units,
            "received_at": request.received_at.isoformat(),
            "accepted_at": acceptance.cutoff.isoformat(),
            "checks": acceptance.checks,
            "portions": [
                {"portion": portion, "units": units,
                 "state_at_acceptance": acceptance.states[portion],
                 "basis_units": acceptance.basis_units[portion]}
                for portion, units in acceptance.portions.items()
            ],
            "shortfall_units": acceptance.shortfall,
            "shortfall_reason": ("申请数量超过受理时可取消状态的数量"
                                 if acceptance.shortfall else None),
            "partial_continues": acceptance.line.survives_partial,
            "complete_line_cancelled": acceptance.complete_line_cancelled,
            "units_still_to_deliver": acceptance.deliverable_units,
            "claimable_at_acceptance": {
                "items": acceptance.costs,
                "total": fmt(acceptance.claimable_total),
                "excluded": acceptance.excluded,
            },
            "variance_decisions": variances,
            "variance_open_total": fmt(sum(
                (money(row["open_amount"]) for row in variances), ZERO)),
            "status": "accepted",
        }

    # -- 处置推进 -----------------------------------------------------

    def _capacity(self) -> "OrderedDict[tuple, int]":
        capacity: "OrderedDict[tuple, int]" = OrderedDict()
        for acceptance in self.accepted_cases():
            for portion, units in acceptance.portions.items():
                capacity[(acceptance.request.id, portion)] = units
        return capacity

    def _case_order(self) -> dict:
        rows = sorted(self.accepted_cases(),
                      key=lambda row: (row.request.received_at, row.request.id))
        return {row.request.id: index for index, row in enumerate(rows)}

    def _choice_for(self, offer_id: str) -> Optional[dict]:
        choice = None
        for row in self._choices:
            if row["offer"] == offer_id:
                choice = row
        return choice

    def _disposition(self) -> Disposition:
        if self._cache is not None:
            return self._cache
        capacity = self._capacity()
        free = dict(capacity)
        case_order = self._case_order()
        states: "OrderedDict[str, OfferState]" = OrderedDict(
            (offer_id, OfferState(offer=offer))
            for offer_id, offer in self.exchange.disposition.offers.items())
        problems: list = []

        def offer_problem(problem: dict) -> None:
            problems.append(problem)

        def validate_offer_receipt(offer: Offer, receipt: Receipt) -> None:
            if receipt.event in ("conversion", "reworked"):
                if receipt.spec is not None and receipt.spec != offer.approved_spec:
                    offer_problem({
                        "receipt": receipt.id, "offer": offer.id,
                        "code": "conversion_spec_mismatch",
                        "detail": f"改制规格不是新订单认可的版本 {offer.approved_spec}"})
                if receipt.at > offer.due:
                    offer_problem({
                        "receipt": receipt.id, "offer": offer.id,
                        "code": "conversion_past_due",
                        "detail": f"改制完成时间晚于新订单期限 {fmt_time(offer.due)}"})
                if receipt.units > offer.units:
                    offer_problem({
                        "receipt": receipt.id, "offer": offer.id,
                        "code": "receipt_unit_excess",
                        "detail": "改制数量超过新订单认可数量"})
            if receipt.event == "paid" and receipt.units > offer.units:
                offer_problem({
                    "receipt": receipt.id, "offer": offer.id,
                    "code": "receipt_unit_excess",
                    "detail": "成交数量超过新订单认可数量"})

        def take_free(offer: Offer, wanted: int, *,
                      preferred: Optional[str]) -> list:
            claims = []
            need = wanted
            for portion in offer.portions:
                if need <= 0:
                    break
                candidates = [case_id for (case_id, part) in free
                              if part == portion and free[(case_id, part)] > 0]
                if preferred is not None:
                    within = [case_id for case_id in candidates
                              if case_id == preferred]
                    if within:
                        candidates = within
                candidates.sort(key=lambda case_id: case_order.get(case_id, 0))
                for case_id in candidates:
                    if need <= 0:
                        break
                    key = (case_id, portion)
                    take = min(free[key], need)
                    if take <= 0:
                        continue
                    free[key] -= take
                    need -= take
                    claims.append({"case": case_id, "portion": portion,
                                   "units": take})
            return claims

        def release_active(offer: Offer, wanted: int,
                           preferred: Optional[str]) -> list:
            released = []
            need = wanted
            for (case_id, portion), units in list(states[offer.id].active.items()):
                if need <= 0:
                    break
                if units <= 0:
                    continue
                if preferred is not None and preferred != case_id:
                    continue
                if portion not in offer.portions:
                    continue
                give = min(units, need)
                states[offer.id].active[(case_id, portion)] -= give
                free[(case_id, portion)] = free.get((case_id, portion), 0) + give
                released.append({"case": case_id, "portion": portion,
                                 "units": give})
                need -= give
            return released

        def consume_active(offer: Offer, wanted: int,
                           preferred: Optional[str]) -> tuple:
            claims = []
            need = wanted
            for (case_id, portion), units in list(states[offer.id].active.items()):
                if need <= 0:
                    break
                if units <= 0:
                    continue
                if preferred is not None and preferred != case_id:
                    continue
                give = min(units, need)
                states[offer.id].active[(case_id, portion)] -= give
                claims.append({"case": case_id, "portion": portion,
                               "units": give})
                need -= give
            return claims, need

        for receipt in sorted(self.exchange.disposition.receipts,
                              key=lambda row: (row.at, row.id)):
            choice = self._choice_for(receipt.offer) if receipt.offer else None
            preferred = choice["case"] if choice else None
            if receipt.event == "reused":
                self._consume_case_units(receipt, free, capacity, problems)
                continue
            if receipt.event == "scrapped":
                if not receipt.authorized_by:
                    problems.append({
                        "receipt": receipt.id, "code": "scrap_not_authorized",
                        "detail": "报废回执缺少有权仓班的授权"})
                    continue
                known = self.purchase.authorized_warehouses
                if known and receipt.authorized_by not in known:
                    problems.append({
                        "receipt": receipt.id, "code": "scrap_not_authorized",
                        "detail": f"{receipt.authorized_by} 不是有权仓班"})
                    continue
                self._consume_case_units(receipt, free, capacity, problems)
                continue
            if receipt.event == "disposal_cost":
                case_id = receipt.cancel or preferred
                if case_id is None:
                    problems.append({
                        "receipt": receipt.id, "code": "disposal_cost_no_scope",
                        "detail": "处置支出未指明取消单或新订单"})
                continue
            if receipt.offer is None:
                continue
            state = states.get(receipt.offer)
            if state is None:
                problems.append({"receipt": receipt.id, "code": "unknown_offer",
                                 "detail": f"回执引用了不存在的报价 {receipt.offer}"})
                continue
            offer = state.offer
            validate_offer_receipt(offer, receipt)
            if any(row.get("receipt") == receipt.id and
                   row["code"] in ("conversion_spec_mismatch",
                                   "conversion_past_due",
                                   "receipt_unit_excess")
                   for row in problems):
                continue

            if preferred is None and len({case_id for case_id, _ in state.active}) > 1 \
                    and receipt.event in ("conversion", "reworked"):
                problems.append({
                    "receipt": receipt.id, "offer": offer.id,
                    "code": "disposition_ambiguous",
                    "detail": "报价涉及多个取消单，须先明确处置选择"})
                continue
            if receipt.event in ("conversion", "reworked"):
                claims = take_free(offer, receipt.units, preferred=preferred)
                claimed = sum(row["units"] for row in claims)
                if claimed < receipt.units:
                    problems.append({
                        "receipt": receipt.id, "offer": offer.id,
                        "code": "disposition_overclaim",
                        "detail": "改制数量超过了同一批可辨认实物尚未被其它处置占用的数量",
                        "short_by": receipt.units - claimed,
                        "claims": claims,
                    })
                for row in claims:
                    state.active[(row["case"], row["portion"])] += row["units"]
                cost = receipt.cost or ZERO
                event_claims = self._split_money(claims, cost)
                state.events.append({
                    "receipt": receipt.id, "event": receipt.event,
                    "at": receipt.at.isoformat(), "money": "conversion",
                    "claims": event_claims,
                })
            elif receipt.event == "paid":
                if preferred is not None and any(
                        cid != preferred for cid, _ in state.active):
                    # 明确选择：若所选取消单已无在制数量，剩余数量按事实
                    # 归属其它取消单，避免把同一批实物重复退款。
                    pass
                active_claims, need = consume_active(offer, receipt.units,
                                                     preferred)
                free_claims = take_free(offer, need, preferred=preferred) if need else []
                claims = active_claims + free_claims
                claimed = sum(row["units"] for row in claims)
                if claimed < receipt.units:
                    problems.append({
                        "receipt": receipt.id, "offer": offer.id,
                        "code": "disposition_overclaim",
                        "detail": "成交数量超过了同一批可辨认实物尚未被其它处置占用的数量",
                        "short_by": receipt.units - claimed,
                    })
                state.paid_units += claimed
                net = receipt.net_before_conversion or ZERO
                event_claims = self._split_money(claims, net)
                state.events.append({
                    "receipt": receipt.id, "event": "paid",
                    "at": receipt.at.isoformat(), "money": "paid",
                    "claims": event_claims,
                })
            elif receipt.event == "cancelled_by_new_buyer":
                released = release_active(offer, receipt.units, preferred)
                given = sum(row["units"] for row in released)
                if given < receipt.units:
                    problems.append({
                        "receipt": receipt.id, "offer": offer.id,
                        "code": "withdrawal_exceeds_active",
                        "detail": "撤回数量超过该报价仍在实物上的数量",
                        "short_by": receipt.units - given,
                    })
                state.withdrawn_units += given
                state.events.append({
                    "receipt": receipt.id, "event": "cancelled_by_new_buyer",
                    "at": receipt.at.isoformat(), "money": None,
                    "claims": released,
                })
        disposition = Disposition(states=states, remaining=free, problems=problems)
        self._cache = disposition
        return disposition

    @staticmethod
    def _split_money(claims: list, amount: Decimal) -> list:
        total = sum(row["units"] for row in claims)
        if total <= 0:
            return []
        rows = []
        allocated = ZERO
        for index, claim in enumerate(claims):
            if index == len(claims) - 1:
                share = quantize(amount - allocated)
            else:
                share = quantize(amount * Decimal(claim["units"]) / Decimal(total))
                allocated += share
            rows.append({**claim, "amount": fmt(share)})
        return rows

    def _consume_case_units(self, receipt: Receipt, free: dict, capacity: dict,
                            problems: list) -> None:
        if receipt.cancel is None:
            problems.append({"receipt": receipt.id, "code": "case_required",
                             "detail": f"{receipt.event} 回执必须指明取消单"})
            return
        keys = [key for key in capacity if key[0] == receipt.cancel]
        if not keys:
            problems.append({"receipt": receipt.id, "code": "unknown_case",
                             "detail": f"回执 {receipt.id} 的取消单没有已受理数量"})
            return
        chosen = None
        ordered = [key for key in keys
                   if not receipt.portions or key[1] in receipt.portions]
        for key in ordered:
            if free.get(key, 0) >= receipt.units:
                chosen = key
                break
        if chosen is None:
            for key in ordered:
                if free.get(key, 0) > 0 and receipt.units <= sum(
                        free.get(other, 0) for other in ordered):
                    chosen = key
                    break
        if chosen is None:
            problems.append({
                "receipt": receipt.id, "code": "disposal_unit_excess",
                "detail": f"{receipt.event} 数量超过该取消单尚未处置的数量",
            })
            return
        need = receipt.units
        for key in ordered:
            if need <= 0:
                break
            take = min(free.get(key, 0), need)
            if take:
                free[key] -= take
                need -= take
        if need:
            problems.append({
                "receipt": receipt.id, "code": "disposal_unit_excess",
                "detail": f"{receipt.event} 数量超过该取消单尚未处置的数量",
            })

    # -- 处置计划 -----------------------------------------------------

    def plan(self, case_id: str) -> dict:
        acceptance = self._case(case_id)
        return self._plan_view(acceptance, self._disposition())

    def _plan_view(self, acceptance: Acceptance, disposition: Disposition) -> dict:
        case_id = acceptance.request.id
        capacity = OrderedDict(
            (portion, units) for (cid, portion), units in self._capacity().items()
            if cid == case_id)
        offers = []
        for state in disposition.states.values():
            shares = [(portion, units) for (cid, portion), units
                      in state.active.items() if cid == case_id and units]
            paid_here = sum(row["units"] for event in state.events
                            if event["money"] == "paid"
                            for row in event["claims"] if row["case"] == case_id)
            withdrawn_here = sum(row["units"] for event in state.events
                                 if event["event"] == "cancelled_by_new_buyer"
                                 for row in event["claims"] if row["case"] == case_id)
            if not shares and not paid_here and not withdrawn_here:
                continue
            offers.append({
                "offer": state.offer.id,
                "new_order": state.offer.new_order,
                "portions": list(state.offer.portions),
                "approved_spec": state.offer.approved_spec,
                "due": fmt_time(state.offer.due),
                "expected_net": fmt(state.offer.expected_net),
                "requested_units": state.offer.units,
                "active_units": sum(units for _, units in shares),
                "paid_units": paid_here,
                "withdrawn_units": withdrawn_here,
                "status": state.status,
                "pipeline_only": state.paid_units == 0 and state.active_units == 0,
                "note": ("预期收入已登记，尚未办成，不冲减客户费用"
                         if state.status == "pipeline" else None),
            })
        remaining = OrderedDict(
            (portion, disposition.remaining.get((case_id, portion), 0))
            for portion in acceptance.portions)
        problems = [row for row in disposition.problems
                    if row.get("case") == case_id or row.get("offer") is None
                    or row["code"] in ("disposition_overclaim",
                                       "disposal_unit_excess")
                    or any(claim["case"] == case_id
                           for claim in row.get("claims", []))]
        return {
            "case": case_id,
            "line": acceptance.request.line,
            "cancelled_units": acceptance.units,
            "capacity_by_portion": capacity,
            "offers": offers,
            "competition": self._competition(acceptance, disposition),
            "remaining_by_portion": remaining,
            "remaining_total": sum(remaining.values()),
            "problems": problems,
            "next_step": ("剩余数量可回用、改制转售或报废；报废须由有权仓班办理"
                          if sum(remaining.values()) else "数量已全部进入处置"),
        }

    def _competition(self, acceptance: Acceptance, disposition: Disposition) -> dict:
        relevant = [state for state in disposition.states.values()
                    if any(cid == acceptance.request.id for cid, _ in state.active)
                    or any(row["case"] == acceptance.request.id
                           for event in state.events
                           for row in event["claims"])]
        if not relevant:
            return {
                "portions": sorted(acceptance.portions),
                "capacity_units": acceptance.units,
                "combined_requested": 0,
                "competing": False,
                "simultaneous_pairs": [],
                "requires_explicit_choice": False,
            }
        requested = sum(state.offer.units for state in relevant)
        windows = []
        for state in relevant:
            times = [row.at for row in self.exchange.disposition.receipts
                     if row.offer == state.offer.id]
            if times:
                windows.append((state.offer.id, min(times), max(times)))
        simultaneous = []
        for index, (offer_a, start_a, end_a) in enumerate(windows):
            for offer_b, start_b, end_b in windows[index + 1:]:
                if start_a <= end_b and start_b <= end_a:
                    simultaneous.append([offer_a, offer_b])
        competing = requested > acceptance.units or bool(simultaneous)
        return {
            "portions": sorted(acceptance.portions),
            "capacity_units": acceptance.units,
            "combined_requested": requested,
            "competing": competing,
            "simultaneous_pairs": simultaneous,
            "requires_explicit_choice": competing,
            "rule": "同一批实物按事实先后归属；已被确认归某一新订单的数量"
                    "不能同时用于另一笔处置的退款",
        }

    def choose_disposition(self, case_id: str, offer_id: str, *,
                           units: Optional[int] = None, by: str = "sales",
                           at: Optional[datetime] = None) -> dict:
        acceptance = self._case(case_id)
        offer = self.exchange.disposition.offers.get(offer_id)
        if offer is None:
            raise NotFound(f"没有报价 {offer_id}", code="unknown_offer")
        selected = offer.units if units is None else units
        if selected <= 0 or selected > offer.units:
            raise ExchangeError("选择数量必须大于零且不超过报价数量",
                                code="invalid_quantity")
        if not set(offer.portions) & set(acceptance.portions):
            raise Conflict("报价的实物范围不属于该取消单",
                           code="disposition_scope_mismatch")
        plan = self.plan(case_id)
        if selected > plan["remaining_total"]:
            raise Conflict("选择数量超过该取消单尚未处置的数量",
                           code="disposal_unit_excess")
        self._choices.append({
            "case": case_id,
            "offer": offer_id,
            "units": selected,
            "by": by,
            "at": self._moment(at).isoformat(),
        })
        self._invalidate()
        return self.plan(case_id)

    def disposition_plan(self) -> dict:
        return {row.request.id: self.plan(row.request.id)
                for row in self.accepted_cases()}

    # -- 直接办理回用 / 报废 / 处置费 -------------------------------

    def scrap(self, case_id: str, *, units: int, authorized_by: str,
              at: Optional[datetime] = None, receipt_id: Optional[str] = None,
              cost: Optional[str] = None, portions: Optional[list] = None) -> dict:
        if not authorized_by:
            raise ExchangeError("报废须由有权仓班办理",
                                code="scrap_not_authorized", status=403)
        known = self.purchase.authorized_warehouses
        if known and authorized_by not in known:
            raise ExchangeError(f"{authorized_by} 不是有权仓班",
                                code="scrap_not_authorized", status=403,
                                details={"authorized": sorted(known)})
        if units <= 0:
            raise ExchangeError("报废数量必须大于零", code="invalid_quantity")
        plan = self.plan(case_id)
        if units > plan["remaining_total"]:
            raise Conflict("报废数量超过尚未处置的数量",
                           code="disposal_unit_excess")
        payload = {
            "id": receipt_id or self._next_id(f"SC-{case_id}"),
            "cancel": case_id,
            "event": "scrapped",
            "units": units,
            "authorized_by": authorized_by,
            "at": self._moment(at).isoformat(),
        }
        if cost is not None:
            payload["cost"] = cost
        if portions:
            payload["portions"] = list(portions)
        result = self.add_receipt(payload)
        result["plan"] = self.plan(case_id)
        return result

    def reuse(self, case_id: str, *, units: int, at: Optional[datetime] = None,
              receipt_id: Optional[str] = None, portions: Optional[list] = None,
              authorized_by: Optional[str] = None) -> dict:
        acceptance = self._case(case_id)
        moment = self._moment(at)
        terms = acceptance.terms
        if terms.recovery_hold_to is not None and moment > terms.recovery_hold_to:
            raise Conflict("已超过回用抵扣保留期", code="recovery_hold_expired",
                           details={"hold_to": terms.recovery_hold_to.isoformat()})
        if terms.saved_packing_rate_per_unit is None:
            raise Conflict("合同未约定回用节省口径", code="saved_rate_missing")
        if units <= 0:
            raise ExchangeError("回用数量必须大于零", code="invalid_quantity")
        plan = self.plan(case_id)
        if units > plan["remaining_total"]:
            raise Conflict("回用数量超过尚未处置的数量",
                           code="disposal_unit_excess")
        payload = {
            "id": receipt_id or self._next_id(f"RU-{case_id}"),
            "cancel": case_id,
            "event": "reused",
            "units": units,
            "at": moment.isoformat(),
        }
        if portions:
            payload["portions"] = list(portions)
        if authorized_by:
            payload["authorized_by"] = authorized_by
        result = self.add_receipt(payload)
        saved = multiply_rate(terms.saved_packing_rate_per_unit, units)
        result.update({
            "units": units,
            "saved_purchase": fmt(saved),
            "basis": f"{terms.saved_packing_rate_per_unit}/件 × {units} 件",
            "plan": self.plan(case_id),
        })
        return result

    def record_disposal_cost(self, case_id: str, *, units: int, cost: str,
                             at: Optional[datetime] = None,
                             receipt_id: Optional[str] = None,
                             authorized_by: Optional[str] = None) -> dict:
        self._case(case_id)
        payload = {
            "id": receipt_id or self._next_id(f"DC-{case_id}"),
            "cancel": case_id,
            "event": "disposal_cost",
            "units": units,
            "cost": cost,
            "at": self._moment(at).isoformat(),
        }
        if authorized_by:
            payload["authorized_by"] = authorized_by
        return self.add_receipt(payload)

    # -- 结清 ---------------------------------------------------------

    def _recognized_costs(self, acceptance: Acceptance) -> dict:
        case_id = acceptance.request.id
        rows = []
        pending = []
        total = ZERO
        seen = set()
        for account in self.exchange.disposition.accounts:
            if account.cancel != case_id:
                continue
            for cost_id in account.signed_costs:
                record = self.exchange.by_id.get(cost_id)
                if record is None:
                    raise Conflict(
                        f"财务凭证 {account.id} 引用了不存在的成本凭据 {cost_id}",
                        code="unknown_cost")
                if record.line != acceptance.request.line:
                    raise Conflict(
                        f"财务凭证 {account.id} 的成本凭据不属于该明细",
                        code="signed_cost_scope")
                if record.at > account.posted_at:
                    raise Conflict(
                        f"财务凭证 {account.id} 在成本发生前登记",
                        code="signed_cost_not_incurred")
                if record.id in seen:
                    continue
                seen.add(record.id)
                units = min(record.units,
                            acceptance.portions.get(record.portion, 0))
                amount = prorated(record.amount or ZERO, units, record.basis_units)
                entry = {
                    "account": account.id,
                    "work": record.id,
                    "portion": record.portion,
                    "units": units,
                    "basis_units": record.basis_units,
                    "cost_type": record.cost_type,
                    "amount": fmt(amount),
                    "approved": account.approved,
                    "posted_at": account.posted_at.isoformat(),
                }
                if not account.approved:
                    entry["reason"] = "财务尚未确认"
                    pending.append(entry)
                    continue
                if record.portion not in acceptance.portions:
                    entry["reason"] = "成本所属实物不在本取消单范围"
                    pending.append(entry)
                    continue
                if not acceptance.terms.cost_eligible(record.cost_type):
                    entry["reason"] = f"成本项目 {record.cost_type} 不在约定可计费范围"
                    pending.append(entry)
                    continue
                total += amount
                rows.append(entry)
        return {"items": rows, "total": fmt(total), "pending": pending,
                "_total": total}

    def _saved_purchase(self, acceptance: Acceptance) -> dict:
        case_id = acceptance.request.id
        rate = acceptance.terms.saved_packing_rate_per_unit
        rows = []
        total = ZERO
        for receipt in self.exchange.disposition.receipts:
            if receipt.event != "reused" or receipt.cancel != case_id:
                continue
            if acceptance.terms.recovery_hold_to is not None \
                    and receipt.at > acceptance.terms.recovery_hold_to:
                rows.append({"receipt": receipt.id, "units": receipt.units,
                             "amount": "0.00",
                             "reason": "超出保留期，不计节省"})
                continue
            saved = multiply_rate(rate, receipt.units) if rate is not None else ZERO
            total += saved
            rows.append({"receipt": receipt.id, "units": receipt.units,
                         "amount": fmt(saved)})
        return {"items": rows, "total": fmt(total), "_total": total}

    def settlement(self, case_id: str) -> dict:
        acceptance = self._case(case_id)
        disposition = self._disposition()
        plan = self._plan_view(acceptance, disposition)
        recognized = self._recognized_costs(acceptance)
        savings = self._saved_purchase(acceptance)
        variances = self._late_variances(acceptance)

        money_totals = {
            "paid": ZERO, "conversion": ZERO, "disposal": ZERO}
        for row in self._disposition_items(acceptance):
            money_totals[row["event"]] = money_totals.get(
                row["event"], ZERO) + money(row["amount"])
        net_recovery = money_totals["paid"] - money_totals["conversion"] \
            - money_totals["disposal"]

        accepted_total = acceptance.claimable_total
        signed_works = {row["work"] for row in acceptance.costs}
        duplicate = sum((money(row["amount"]) for row in recognized["items"]
                         if row["work"] in signed_works), ZERO)
        # 客户已确认的差异金额并入可辨认损失。同一笔成本如果财务已签认，
        # 只补计尚未入账的差额，避免一笔成本被签认和确认各记一次。
        recognized_by_work = {}
        for row in recognized["items"]:
            key = row["work"]
            recognized_by_work[key] = recognized_by_work.get(key, ZERO) \
                + money(row["amount"])
        for row in acceptance.costs:
            key = row["work"]
            recognized_by_work[key] = recognized_by_work.get(key, ZERO) \
                + money(row["amount"])
        variance_confirmed = ZERO
        for row in variances:
            amount = money(row["customer_confirmed_amount"])
            if amount <= ZERO:
                continue
            extra = max(amount - recognized_by_work.get(row["work"], ZERO), ZERO)
            variance_confirmed += extra
        loss_basis = quantize(accepted_total + recognized["_total"]
                              + variance_confirmed - duplicate)
        available = quantize(net_recovery + savings["_total"])
        applied = quantize(min(max(available, ZERO), max(loss_basis, ZERO)))
        outstanding = quantize(max(loss_basis - applied, ZERO))
        surplus = quantize(max(available - applied, ZERO))
        open_variances = [row for row in variances
                          if money(row["open_amount"]) > ZERO]

        awaiting = []
        if open_variances:
            awaiting.append({
                "kind": "variance_confirmation",
                "count": len(open_variances),
                "amount": fmt(sum((money(row["open_amount"])
                                   for row in open_variances), ZERO)),
                "detail": "迟到工厂凭证显示受理前状态已有变化，待客户确认差异决定",
            })
        for portion, units in plan["remaining_by_portion"].items():
            if units:
                awaiting.append({
                    "kind": "disposition_receipt",
                    "portion": portion,
                    "units": units,
                    "detail": "剩余可取消数量尚未完成回用、改制或报废",
                })
        if outstanding > ZERO:
            awaiting.append({
                "kind": "charge_balance",
                "amount": fmt(outstanding),
                "detail": "待处置结束或差异确认后结清",
            })
        if surplus > ZERO:
            awaiting.append({
                "kind": "unapplied_recovery",
                "amount": fmt(surplus),
                "detail": "回收超过本取消单可辨认损失，超出部分不冲抵其他取消单",
            })
        if open_variances:
            status = "awaiting_confirmation"
        elif any(row["kind"] == "disposition_receipt" for row in awaiting):
            status = "awaiting_disposition"
        elif outstanding > ZERO:
            status = "awaiting_finance"
        else:
            status = "settled"
        return {
            "case": case_id,
            "order": self.purchase.id,
            "line": acceptance.request.line,
            "status": status,
            "charge_basis": {
                "accepted_at_acceptance": fmt(accepted_total),
                "confirmed_signed": recognized["total"],
                "confirmed_items": recognized["items"],
                "pending_items": recognized["pending"],
                "variance_total": fmt(sum((money(row["proposed_amount"])
                                           for row in variances), ZERO)),
                "variance_confirmed": fmt(variance_confirmed),
                "variance_open": fmt(sum((money(row["open_amount"])
                                          for row in variances), ZERO)),
                "recognized_total": fmt(loss_basis),
            },
            "recovery": {
                "gross_paid": fmt(money_totals["paid"]),
                "conversion_costs": fmt(money_totals["conversion"]),
                "disposal_costs": fmt(money_totals["disposal"]),
                "net_recovery": fmt(net_recovery),
                "saved_purchase": savings["total"],
                "saved_purchase_basis": "保留期内按合同约定口径确认实际节省的采购",
                "items": self._disposition_items(acceptance),
                "saved_items": savings["items"],
            },
            "offset": {
                "identifiable_loss": fmt(loss_basis),
                "applied": fmt(applied),
                "outstanding_charge": fmt(outstanding),
                "unapplied_recovery": fmt(surplus),
                "rule": "以同一批可辨认损失为界；同一次回收只在其归属的取消单冲抵一次",
            },
            "awaiting": awaiting,
            "portion_plan": plan,
        }

    def _disposition_items(self, acceptance: Acceptance) -> list:
        case_id = acceptance.request.id
        rows = []
        for state in self._disposition().states.values():
            for event in state.events:
                if event.get("money") not in ("paid", "conversion", "disposal"):
                    continue
                claims = [row for row in event["claims"] if row["case"] == case_id]
                if not claims:
                    continue
                rows.append({
                    "receipt": event["receipt"],
                    "offer": state.offer.id,
                    "event": event["money"],
                    "units": sum(row["units"] for row in claims),
                    "amount": fmt(sum((money(row["amount"]) for row in claims), ZERO)),
                    "at": event["at"],
                })
        for receipt in self.exchange.disposition.receipts:
            if receipt.cancel != case_id or receipt.cost is None:
                continue
            if receipt.event not in ("disposal_cost", "scrapped"):
                continue
            rows.append({
                "receipt": receipt.id,
                "offer": None,
                "event": "disposal",
                "units": receipt.units,
                "amount": fmt(receipt.cost),
                "at": receipt.at.isoformat(),
            })
        rows.sort(key=lambda row: (row["at"], row["receipt"]))
        return rows

    # -- 客户 / 厂方视图 ---------------------------------------------

    def customer_view(self, case_id: Optional[str] = None) -> dict:
        if case_id is not None:
            return self._customer_case(self._case(case_id))
        return {
            "order": self._order_view(),
            "cases": [self._customer_case(row) for row in self.accepted_cases()],
            "pending_requests": [
                {
                    "case": row.id,
                    "line": row.line,
                    "units": row.cancel_units,
                    "received_at": row.received_at.isoformat(),
                    "status": "received",
                }
                for row in self.purchase.requests
                if row.key not in self._accepted
            ],
        }

    def _customer_case(self, acceptance: Acceptance) -> dict:
        settlement = self.settlement(acceptance.request.id)
        plan = settlement["portion_plan"]
        return {
            "case": acceptance.request.id,
            "line": acceptance.request.line,
            "sku": acceptance.line.sku,
            "spec": acceptance.spec,
            "ordered_units": acceptance.line.units,
            "delivered_units": acceptance.line.delivered_units,
            "cancelled_units": acceptance.units,
            "units_still_to_deliver": acceptance.deliverable_units,
            "delivery_breakdown": self._delivery_breakdown(acceptance),
            "confirmed_charges": {
                "total": settlement["charge_basis"]["recognized_total"],
                "items": settlement["charge_basis"]["confirmed_items"],
                "at_acceptance": settlement["charge_basis"]["accepted_at_acceptance"],
            },
            "recovery_offsets": {
                "net_recovery": settlement["recovery"]["net_recovery"],
                "saved_purchase": settlement["recovery"]["saved_purchase"],
                "applied": settlement["offset"]["applied"],
                "outstanding": settlement["offset"]["outstanding_charge"],
            },
            "pending_confirmation": {
                "costs": settlement["charge_basis"]["pending_items"],
                "variances": [row for row in self._late_variances(acceptance)
                              if money(row["open_amount"]) > ZERO],
            },
            "disposition": {
                "remaining_by_portion": plan["remaining_by_portion"],
                "offers": plan["offers"],
                "competition": plan["competition"],
                "next_step": plan["next_step"],
            },
            "awaiting": settlement["awaiting"],
            "status": settlement["status"],
        }

    def _delivery_breakdown(self, acceptance: Acceptance) -> dict:
        """仍要交原客户的部分：取每个实物部分最新的状态。"""
        portions = OrderedDict()
        for record in self._records_for_line(acceptance.line.id):
            if record.portion in acceptance.portions:
                continue
            portions[record.portion] = {"units": record.units,
                                        "state": record.kind}
        return {
            "to_original_buyer": acceptance.deliverable_units,
            "by_portion": portions,
        }

    def _order_view(self) -> dict:
        return {
            "id": self.purchase.id,
            "buyer": self.purchase.buyer,
            "spec": self.purchase.spec,
            "currency": self.purchase.currency,
            "lines": [
                {
                    "id": line.id,
                    "sku": line.sku,
                    "units": line.units,
                    "cancel_until": line.cancel_until.isoformat(),
                    "survives_partial": line.survives_partial,
                    "delivered_units": line.delivered_units,
                }
                for line in self.purchase.lines.values()
            ],
        }

    def factory_view(self) -> dict:
        disposition = self._disposition()
        cases = {row.request.id: row for row in self.accepted_cases()}
        portions: "OrderedDict[str, dict]" = OrderedDict()
        for record in sorted(self.exchange.work, key=lambda row: (row.at, row.id)):
            entry = portions.get(record.portion)
            if entry is None:
                entry = portions[record.portion] = {
                    "portion": record.portion,
                    "line": record.line,
                    "records": [],
                    "affected_cases": [],
                    "allocations": [],
                }
            entry["records"].append({
                "work": record.id,
                "state": record.kind,
                "units": record.units,
                "basis_units": record.basis_units,
                "cost_type": record.cost_type,
                "amount": fmt(record.amount),
                "at": record.at.isoformat(),
                "sent_at": record.sent_at.isoformat() if record.sent_at else None,
                "late": record.is_late,
                "authorized_by": record.authorized_by,
            })
        for case_id, acceptance in cases.items():
            for portion, units in acceptance.portions.items():
                entry = portions.get(portion)
                if entry is None:
                    continue
                entry["affected_cases"].append({
                    "case": case_id,
                    "cancelled_units": units,
                    "remaining_units": disposition.remaining.get(
                        (case_id, portion), 0),
                })
        for state in disposition.states.values():
            for (case_id, portion), units in state.active.items():
                if units and portion in portions:
                    portions[portion]["allocations"].append({
                        "offer": state.offer.id,
                        "new_order": state.offer.new_order,
                        "case": case_id,
                        "active_units": units,
                        "status": state.status,
                    })
            for event in state.events:
                for row in event["claims"]:
                    if row["portion"] in portions:
                        portions[row["portion"]]["allocations"].append({
                            "offer": state.offer.id,
                            "new_order": state.offer.new_order,
                            "case": row["case"],
                            "event": event["event"],
                            "units": row["units"],
                            "status": state.status,
                        })
        return {
            "order": self.purchase.id,
            "portions": list(portions.values()),
            "cases": [
                {
                    "case": case_id,
                    "line": acceptance.request.line,
                    "cancelled_units": acceptance.units,
                    "remaining_by_portion": {
                        portion: disposition.remaining.get((case_id, portion), 0)
                        for portion in acceptance.portions
                    },
                    "offers": self._offers_for_case(disposition, case_id),
                }
                for case_id, acceptance in cases.items()
            ],
            "offers": [
                {
                    "offer": state.offer.id,
                    "new_order": state.offer.new_order,
                    "portions": list(state.offer.portions),
                    "approved_spec": state.offer.approved_spec,
                    "due": fmt_time(state.offer.due),
                    "expected_net": fmt(state.offer.expected_net),
                    "active_units": state.active_units,
                    "paid_units": state.paid_units,
                    "withdrawn_units": state.withdrawn_units,
                    "status": state.status,
                }
                for state in disposition.states.values()
            ],
            "problems": disposition.problems,
        }

    @staticmethod
    def _offers_for_case(disposition: Disposition, case_id: str) -> list:
        rows = []
        for state in disposition.states.values():
            if any(cid == case_id for cid, _ in state.active) or any(
                    row["case"] == case_id for event in state.events
                    for row in event["claims"]):
                rows.append(state.offer.id)
        return rows

    def summary(self) -> dict:
        return {
            "order": self.purchase.id,
            "requests": self.requests(),
            "accepted_cases": [
                {
                    "case": row.request.id,
                    "line": row.request.line,
                    "cancelled_units": row.units,
                    "status": self.settlement(row.request.id)["status"],
                }
                for row in self.accepted_cases()
            ],
            "next": "对已收到的申请执行受理核对：POST /cases/{case}/accept",
        }

    # -- 导出 ---------------------------------------------------------

    def to_documents(self) -> dict:
        from .serialize import export_documents

        return export_documents(self)
