"""HTTP API、持久化与往返一致性。"""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import fixtures  # noqa: E402
from backend.api import make_server  # noqa: E402
from backend.engine import Engine  # noqa: E402
from backend.service import Service  # noqa: E402


class Client:
    def __init__(self, base):
        self.base = base

    def get(self, path):
        return self._call("GET", path)

    def post(self, path, payload=None):
        return self._call("POST", path, payload)

    def _call(self, method, path, payload=None):
        data = None
        headers = {}
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(self.base + path, data=data,
                                         headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())


class ApiTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        path = Path(self.tmp.name) / "state.json"
        self.service = Service(fixtures.clone(), path=path)
        self.httpd = make_server(self.service, "127.0.0.1", 0)
        self.thread = threading.Thread(target=self.httpd.serve_forever,
                                       daemon=True)
        self.thread.start()
        host, port = self.httpd.server_address
        self.client = Client(f"http://{host}:{port}")
        self.path = path

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.tmp.cleanup()

    def test_健康检查(self):
        status, body = self.client.get("/api/health")
        self.assertEqual(status, 200)
        self.assertEqual(body["order"], "CUSTOM-71")

    def test_完整办理流程(self):
        status, body = self.client.post("/api/cases/C-27/accept")
        self.assertEqual(status, 200)
        self.assertEqual(body["accepted_units"], 60)

        status, body = self.client.get("/api/cases/C-27/settlement")
        self.assertEqual(status, 200)
        self.assertEqual(body["offset"]["applied"], "55.00")

        status, body = self.client.get("/api/cases/C-27/customer")
        self.assertEqual(status, 200)
        self.assertEqual(body["units_still_to_deliver"], 40)

        status, body = self.client.get("/api/factory")
        self.assertEqual(status, 200)
        self.assertEqual(len(body["portions"]), 2)

    def test_错误以结构化JSON返回(self):
        status, body = self.client.post("/api/cases/NOPE/accept")
        self.assertEqual(status, 404)
        self.assertEqual(body["code"], "unknown_case")

        status, body = self.client.get("/api/unknown")
        self.assertEqual(status, 404)
        self.assertEqual(body["code"], "not_found")

    def test_拒绝路径返回403(self):
        documents = fixtures.clone()
        documents["orders"]["requests"][0]["by"] = "STRANGER"
        service = Service(documents)
        httpd = make_server(service, "127.0.0.1", 0)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            host, port = httpd.server_address
            client = Client(f"http://{host}:{port}")
            status, body = client.post("/api/cases/C-27/accept")
            self.assertEqual(status, 403)
            self.assertEqual(body["code"], "submitter_not_authorized")
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_受理后重启仍保留答复(self):
        self.client.post("/api/cases/C-27/accept")
        self.httpd.shutdown()
        self.httpd.server_close()
        reopened = Service.open(self.path)
        view = reopened.acceptance("C-27")
        self.assertEqual(view["accepted_units"], 60)
        settlement = reopened.settlement("C-27")
        self.assertEqual(settlement["offset"]["applied"], "55.00")

    def test_追加回执与处置支出接口(self):
        self.client.post("/api/cases/C-27/accept")
        status, body = self.client.post("/api/accounts", {
            "id": "INV-9", "cancel": "C-27", "signed_costs": ["P-519"],
            "posted_at": "2026-12-05T09:00:00+08:00",
        })
        self.assertEqual(status, 200)
        status, body = self.client.post("/api/cases/C-27/disposal-cost", {
            "units": 5, "cost": "2.50", "at": "2026-12-05T10:00:00+08:00",
        })
        self.assertEqual(status, 200)
        status, settlement = self.client.get("/api/cases/C-27/settlement")
        self.assertEqual(settlement["recovery"]["disposal_costs"], "2.50")

    def test_回用接口返回节省口径(self):
        self.client.post("/api/cases/C-27/accept")
        status, body = self.client.post("/api/cases/C-27/reuse", {
            "units": 10, "at": "2026-12-06T09:00:00+08:00",
        })
        self.assertEqual(status, 200)
        self.assertEqual(body["saved_purchase"], "3.40")

    def test_报废接口要求授权仓班(self):
        self.client.post("/api/cases/C-27/accept")
        status, body = self.client.post("/api/cases/C-27/scrap", {
            "units": 5, "at": "2026-12-06T09:00:00+08:00",
        })
        self.assertEqual(status, 403)
        self.assertEqual(body["code"], "scrap_not_authorized")

    def test_非法JSON返回400(self):
        request = urllib.request.Request(
            f"http://{self.httpd.server_address[0]}:{self.httpd.server_address[1]}"
            "/api/cases/C-27/accept",
            data=b"{bad", headers={"Content-Type": "application/json"},
            method="POST")
        try:
            urllib.request.urlopen(request, timeout=5)
        except urllib.error.HTTPError as exc:
            self.assertEqual(exc.code, 400)
            self.assertEqual(json.loads(exc.read())["code"], "invalid_json")

    def test_导出文档可再次载入(self):
        self.client.post("/api/cases/C-27/accept")
        status, exported = self.client.get("/api/export")
        self.assertEqual(status, 200)
        engine = Engine.from_documents(exported)
        engine.accept("C-27")
        self.assertEqual(engine.settlement("C-27")["offset"]["applied"], "55.00")

    def test_变更确认接口(self):
        self.client.post("/api/cases/C-27/accept")
        status, body = self.client.post("/api/cases/C-27/confirm-variance", {
            "work": "P-519",
        })
        self.assertEqual(status, 200)
        self.assertEqual(body["confirmed_amount"], "85.00")


class Persistence(unittest.TestCase):
    def test_同一状态文件幂等重放(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            service = Service(fixtures.clone(), path=path)
            service.accept("C-27")
            first = path.read_text(encoding="utf-8")
            reopened = Service.open(path)
            reopened.persist()
            second = path.read_text(encoding="utf-8")
            self.assertEqual(json.loads(first), json.loads(second))

    def test_持久化不保存推导结果(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            service = Service(fixtures.clone(), path=path)
            service.accept("C-27")
            state = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(set(state["documents"]),
                             {"orders", "work", "disposition"})
            self.assertEqual(state["log"][0]["kind"], "accept")

    def test_写入使用原子替换(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            service = Service(fixtures.clone(), path=path)
            service.accept("C-27")
            leftovers = [row.name for row in Path(tmp).iterdir()
                         if row.name.endswith(".tmp")]
            self.assertEqual(leftovers, [])


class ServiceUnit(unittest.TestCase):
    def test_从目录载入(self):
        service = Service.from_directory(
            Path(__file__).resolve().parents[1] / "inputs")
        self.assertEqual(service.engine.purchase.id, "CUSTOM-71")
        self.assertEqual(service.summary()["requests"][0]["case"], "C-27")

    def test_新状态从数据目录初始化(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            data = Path(__file__).resolve().parents[1] / "inputs"
            service = Service.open(path, data_dir=data)
            self.assertEqual(service.engine.purchase.id, "CUSTOM-71")
            self.assertFalse(path.exists())


if __name__ == "__main__":
    unittest.main()
