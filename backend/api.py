"""基于标准库 ``http.server`` 的 JSON API。

路由（全部以 ``/api`` 开头）
============================

查询
----
GET  /api/health
GET  /api/order                       订单与全部申请的状态
GET  /api/summary                     已受理取消单及结清状态

POST /api/cases/{case}/accept         受理核对（body 可带 accepted_at / revision）
GET  /api/cases/{case}/acceptance     查看冻结的受理答复
GET  /api/cases/{case}/plan           处置计划（回用/改制/报废与竞争）
GET  /api/cases/{case}/settlement     结清：已确认费用、回收抵扣、待办凭证
GET  /api/cases/{case}/customer       客户视图
GET  /api/cases/{case}/settlement     同上（结清明细）

POST /api/cases/{case}/choose         明确处置选择（body: offer, units?, by?, at?）
POST /api/cases/{case}/reuse          回用（body: units, at?, portions?）
POST /api/cases/{case}/scrap          报废（body: units, authorized_by, at?, cost?）
POST /api/cases/{case}/disposal-cost  实际处置支出（body: units, cost, at?）
POST /api/cases/{case}/confirm-variance 客户确认差异决定（body: work, amount?）

POST /api/requests                     登记客户新变更申请
POST /api/portions/{portion}/state     厂方指定一组半成品是否专用
POST /api/work                         追加工厂凭证（迟到凭证会形成差异决定）
POST /api/offers                       登记新订单报价（pipeline，不冲减）
POST /api/receipts                     追加处置回执
POST /api/accounts                     登记财务签认凭证

GET  /api/customer                    所有已受理取消单的客户视图
GET  /api/factory                     厂方视图：剩余用料影响哪些取消单
GET  /api/export                      导出交换文档
"""

from __future__ import annotations

import json
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable
from urllib.parse import unquote, urlparse

from .errors import ExchangeError
from .service import Service

MAX_BODY = 1_000_000


class Router:
    def __init__(self):
        self.routes: list = []

    def add(self, method: str, pattern: str, handler: Callable) -> None:
        parts = [segment for segment in pattern.strip("/").split("/") if segment]
        self.routes.append((method.upper(), parts, handler))

    def match(self, method: str, path: str):
        segments = [segment for segment in path.strip("/").split("/") if segment]
        for route_method, parts, handler in self.routes:
            if route_method != method.upper() or len(parts) != len(segments):
                continue
            params = {}
            matched = True
            for want, got in zip(parts, segments):
                if want.startswith("{") and want.endswith("}"):
                    params[want[1:-1]] = unquote(got)
                elif want != got:
                    matched = False
                    break
            if matched:
                return handler, params
        return None, None


def build_router(service: Service) -> Router:
    router = Router()

    def health(_params, _body):
        return {"status": "ok", "order": service.engine.purchase.id}

    def order(_params, _body):
        return service.order()

    def summary(_params, _body):
        return service.summary()

    def accept(params, body):
        return service.accept(params["case"], body)

    def acceptance(params, body):
        return service.acceptance(params["case"])

    def plan(params, body):
        return service.plan(params["case"])

    def settlement(params, body):
        return service.settlement(params["case"])

    def customer_case(params, body):
        return service.customer(params["case"])

    def customer(_params, _body):
        return service.customer()

    def factory(_params, _body):
        return service.factory()

    def choose(params, body):
        return service.choose(params["case"], body)

    def reuse(params, body):
        return service.reuse(params["case"], body)

    def scrap(params, body):
        return service.scrap(params["case"], body)

    def disposal_cost(params, body):
        return service.disposal_cost(params["case"], body)

    def confirm_variance(params, body):
        return service.confirm_variance(params["case"], body)

    def add_work(_params, body):
        return service.add_work(body)

    def add_offer(_params, body):
        return service.add_offer(body)

    def add_request(_params, body):
        return service.add_request(body)

    def designate(params, body):
        return service.designate({**body, "portion": params["portion"]})

    def add_receipt(_params, body):
        return service.add_receipt(body)

    def add_account(_params, body):
        return service.add_account(body)

    def export(_params, _body):
        return service.export()

    router.add("GET", "/api/health", health)
    router.add("GET", "/api/order", order)
    router.add("GET", "/api/summary", summary)
    router.add("POST", "/api/cases/{case}/accept", accept)
    router.add("GET", "/api/cases/{case}/acceptance", acceptance)
    router.add("GET", "/api/cases/{case}/plan", plan)
    router.add("GET", "/api/cases/{case}/settlement", settlement)
    router.add("GET", "/api/cases/{case}/customer", customer_case)
    router.add("POST", "/api/cases/{case}/choose", choose)
    router.add("POST", "/api/cases/{case}/reuse", reuse)
    router.add("POST", "/api/cases/{case}/scrap", scrap)
    router.add("POST", "/api/cases/{case}/disposal-cost", disposal_cost)
    router.add("POST", "/api/cases/{case}/confirm-variance", confirm_variance)
    router.add("POST", "/api/work", add_work)
    router.add("POST", "/api/offers", add_offer)
    router.add("POST", "/api/requests", add_request)
    router.add("POST", "/api/portions/{portion}/state", designate)
    router.add("POST", "/api/receipts", add_receipt)
    router.add("POST", "/api/accounts", add_account)
    router.add("GET", "/api/customer", customer)
    router.add("GET", "/api/factory", factory)
    router.add("GET", "/api/export", export)
    return router


class Handler(BaseHTTPRequestHandler):
    service: Service = None  # type: ignore[assignment]
    router: Router = None    # type: ignore[assignment]

    server_version = "CustomCancellation/1.0"

    def log_message(self, fmt, *args):  # noqa: A003
        # 保持安静；运维可另挂日志。
        pass

    def _read_body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        if length > MAX_BODY:
            raise ExchangeError("请求体过大", code="payload_too_large", status=413)
        raw = self.rfile.read(length)
        try:
            body = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ExchangeError(f"JSON 格式错误：{exc}", code="invalid_json",
                                status=400)
        if not isinstance(body, dict):
            raise ExchangeError("请求体必须是 JSON 对象", code="invalid_json",
                                status=400)
        return body

    def _send(self, status: int, payload: Any) -> None:
        data = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _dispatch(self, method: str) -> None:
        parsed = urlparse(self.path)
        handler, params = self.router.match(method, parsed.path)
        if handler is None:
            self._send(HTTPStatus.NOT_FOUND, {
                "code": "not_found", "message": f"没有路由 {method} {parsed.path}",
            })
            return
        try:
            body = self._read_body() if method == "POST" else {}
            result = handler(params, body)
            self._send(HTTPStatus.OK, result)
        except ExchangeError as exc:
            self._send(exc.status, exc.as_dict())
        except Exception as exc:  # noqa: BLE001 - 统一返回结构化错误
            self._send(HTTPStatus.INTERNAL_SERVER_ERROR, {
                "code": "internal_error", "message": str(exc),
            })

    def do_GET(self):  # noqa: N802
        self._dispatch("GET")

    def do_POST(self):  # noqa: N802
        self._dispatch("POST")


def make_server(service: Service, host: str = "127.0.0.1", port: int = 0):
    handler = type("BoundHandler", (Handler,), {
        "service": service,
        "router": build_router(service),
    })
    return ThreadingHTTPServer((host, port), handler)
