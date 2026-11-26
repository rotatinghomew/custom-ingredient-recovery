"""业务服务：把引擎包装成可持久化、可由 HTTP/CLI 调用的应用服务。

持久化只保存**事实与决定**（交换文档、受理时刻、处置选择），不保存任何
推导结果。每次读取都会重算，因此新增迟到凭证不会悄悄改写旧答复。
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Optional

from .engine import Engine
from .errors import ExchangeError, NotFound


class Service:
    def __init__(self, documents: dict, *, log: Optional[list] = None,
                 path: Optional[Path] = None):
        self.engine = Engine.from_documents(documents)
        self.log = list(log or [])
        self.path = Path(path) if path else None
        self._replay()

    # -- 生命周期 -----------------------------------------------------

    @classmethod
    def from_directory(cls, directory, *, path: Optional[Path] = None) -> "Service":
        directory = Path(directory)
        documents = {
            name: json.loads((directory / f"{name}.json").read_text(encoding="utf-8"))
            for name in ("orders", "work", "disposition")
        }
        return cls(documents, path=path)

    @classmethod
    def open(cls, path, *, data_dir=None) -> "Service":
        path = Path(path)
        if path.exists():
            state = json.loads(path.read_text(encoding="utf-8"))
            return cls(state["documents"], log=state.get("log", []), path=path)
        source = Path(data_dir) if data_dir else path.parent
        return cls.from_directory(source, path=path)

    def _replay(self) -> None:
        for entry in self.log:
            kind = entry.get("kind")

            if kind == "accept":
                from datetime import datetime

                self.engine.accept(
                    entry["case"],
                    accepted_at=datetime.fromisoformat(entry["accepted_at"]),
                    revision=entry.get("revision"),
                )
            elif kind == "confirm_variance":
                self.engine.confirm_variance(
                    entry["case"], entry["work"],
                    amount=entry.get("amount"), by=entry.get("by", "customer"))
            elif kind == "choose":
                from datetime import datetime

                self.engine.choose_disposition(
                    entry["case"], entry["offer"], units=entry["units"],
                    by=entry.get("by", "sales"),
                    at=datetime.fromisoformat(entry["at"]),
                )

    def _record(self, entry: dict) -> None:
        self.log.append(entry)
        self.persist()

    def persist(self) -> None:
        if self.path is None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "documents": self.engine.to_documents(),
            "log": self.log,
        }
        handle, temp = tempfile.mkstemp(dir=str(self.path.parent), suffix=".tmp")
        try:
            with os.fdopen(handle, "w", encoding="utf-8") as stream:
                json.dump(payload, stream, ensure_ascii=False, indent=2)
                stream.write("\n")
            os.replace(temp, self.path)
        except BaseException:
            if os.path.exists(temp):
                os.unlink(temp)
            raise

    # -- 查询 ---------------------------------------------------------

    def summary(self) -> dict:
        return self.engine.summary()

    def order(self) -> dict:
        return {
            "order": self.engine._order_view(),
            "requests": self.engine.requests(),
        }

    def acceptance(self, case_id: str, revision: Optional[int] = None) -> dict:
        return self.engine.acceptance(case_id, revision)

    def plan(self, case_id: str) -> dict:
        return self.engine.plan(case_id)

    def settlement(self, case_id: str) -> dict:
        return self.engine.settlement(case_id)

    def customer(self, case_id: Optional[str] = None) -> dict:
        return self.engine.customer_view(case_id)

    def factory(self) -> dict:
        return self.engine.factory_view()

    def export(self) -> dict:
        return self.engine.to_documents()

    # -- 办理 ---------------------------------------------------------

    def accept(self, case_id: str, payload: Optional[dict] = None) -> dict:
        from datetime import datetime

        payload = payload or {}
        accepted_at = payload.get("accepted_at")
        moment = datetime.fromisoformat(accepted_at) if accepted_at else None
        revision = payload.get("revision")
        result = self.engine.accept(case_id, accepted_at=moment, revision=revision)
        already = any(entry.get("kind") == "accept"
                      and entry.get("case") == case_id
                      and entry.get("revision") == result["revision"]
                      for entry in self.log)
        if not already:
            self._record({
                "kind": "accept",
                "case": case_id,
                "revision": result["revision"],
                "accepted_at": result["accepted_at"],
            })
        return result

    def choose(self, case_id: str, payload: dict) -> dict:
        from datetime import datetime, timezone

        offer_id = payload.get("offer")
        if not offer_id:
            raise ExchangeError("缺少 offer", code="invalid_payload")
        at = payload.get("at")
        moment = datetime.fromisoformat(at) if at else datetime.now(timezone.utc)
        offer = self.engine.exchange.disposition.offers.get(offer_id)
        if offer is None:
            raise NotFound(f"没有报价 {offer_id}", code="unknown_offer")
        units = payload.get("units")
        result = self.engine.choose_disposition(
            case_id, offer_id, units=units,
            by=payload.get("by", "sales"), at=moment)
        self._record({
            "kind": "choose",
            "case": case_id,
            "offer": offer_id,
            "units": offer.units if units is None else units,
            "by": payload.get("by", "sales"),
            "at": moment.isoformat(),
        })
        return result

    def confirm_variance(self, case_id: str, payload: dict) -> dict:
        work_id = payload.get("work")
        if not work_id:
            raise ExchangeError("缺少 work", code="invalid_payload")
        result = self.engine.confirm_variance(
            case_id, work_id, amount=payload.get("amount"),
            by=payload.get("by", "customer"))
        self._record({
            "kind": "confirm_variance",
            "case": case_id,
            "work": work_id,
            "amount": result["confirmed_amount"],
            "by": payload.get("by", "customer"),
        })
        return result

    def add_work(self, payload: dict) -> dict:
        result = self.engine.add_work(payload)
        self.persist()
        return result


    def add_request(self, payload: dict) -> dict:
        # 申请写入交换文档；受理时刻才是需要另行记录的"决定"。
        result = self.engine.add_request(payload)
        self.persist()
        return result

    def designate(self, payload: dict) -> dict:
        portion = payload.get("portion")
        kind = payload.get("kind")
        if not portion or not kind:
            raise ExchangeError("缺少 portion 或 kind", code="invalid_payload")
        result = self.engine.designate_portion(
            portion, kind, units=payload.get("units"),
            at=_optional_time(payload.get("at")),
            work_id=payload.get("work_id"))
        self.persist()
        return result

    def add_offer(self, payload: dict) -> dict:
        result = self.engine.add_offer(payload)
        self.persist()
        return result

    def add_receipt(self, payload: dict) -> dict:
        result = self.engine.add_receipt(payload)
        self.persist()
        return result

    def add_account(self, payload: dict) -> dict:
        result = self.engine.add_account(payload)
        self.persist()
        return result

    def scrap(self, case_id: str, payload: dict) -> dict:
        result = self.engine.scrap(
            case_id,
            units=int(payload.get("units", 0)),
            authorized_by=payload.get("authorized_by", ""),
            at=_optional_time(payload.get("at")),
            receipt_id=payload.get("receipt_id"),
            cost=payload.get("cost"),
            portions=payload.get("portions"),
        )
        self.persist()
        return result

    def reuse(self, case_id: str, payload: dict) -> dict:
        result = self.engine.reuse(
            case_id,
            units=int(payload.get("units", 0)),
            at=_optional_time(payload.get("at")),
            receipt_id=payload.get("receipt_id"),
            portions=payload.get("portions"),
            authorized_by=payload.get("authorized_by"),
        )
        self.persist()
        return result

    def disposal_cost(self, case_id: str, payload: dict) -> dict:
        unit_value = payload.get("units", 0)
        result = self.engine.record_disposal_cost(
            case_id,
            units=int(unit_value),
            cost=payload.get("cost", "0"),
            at=_optional_time(payload.get("at")),
            receipt_id=payload.get("receipt_id"),
            authorized_by=payload.get("authorized_by"),
        )
        self.persist()
        return result


def _optional_time(value):
    from datetime import datetime

    if value is None:
        return None
    return datetime.fromisoformat(value)
