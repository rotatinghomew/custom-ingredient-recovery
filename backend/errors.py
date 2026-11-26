"""业务异常。

异常同时带一个稳定的 ``code``，便于调用方以 JSON 返回结构化答复。
"""

from __future__ import annotations

from typing import Optional


class ExchangeError(Exception):
    """交换材料或业务规则不满足。"""

    code = "exchange_error"
    status = 422

    def __init__(self, message: str, *, code: Optional[str] = None,
                 status: Optional[int] = None, details: Optional[dict] = None):
        super().__init__(message)
        if code:
            self.code = code
        if status is not None:
            self.status = status
        self.details = details or {}

    def as_dict(self) -> dict:
        result = {"code": self.code, "message": str(self)}
        if self.details:
            result["details"] = self.details
        return result


class AuthorizationError(ExchangeError):
    code = "not_authorized"
    status = 403


class NotFound(ExchangeError):
    code = "not_found"
    status = 404


class Conflict(ExchangeError):
    code = "conflict"
    status = 409
