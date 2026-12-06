"""L1-out 建议代理：mTLS 门槛、原始字段拦截、两套路径与失败码映射。

这一层的存在理由（方案 §4.3-3 / §4.5）：端只连边，边的令牌不落端；建议文案
由云的模型生成，但边必须先证明「请求来自持证的设备」，否则内网任何人都能借
边的嘴把云端额度打满。所以每个用例都从「明文入口必须被拒」开始。
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
_TMP = tempfile.mkdtemp(prefix="edge-model-")
os.environ.setdefault("EDGE_DB", os.path.join(_TMP, "edge.db"))
os.environ.setdefault("EDGE_DATA_DIR", _TMP)

from fastapi.testclient import TestClient  # noqa: E402

from edge import api, roles  # noqa: E402


def _body(**over) -> dict:
    body = {
        "schema": "orpi.model.request.v1",
        "request_id": str(uuid.uuid4()),
        "metrics": [{
            "metric": "planter.soil_moisture",
            "window_ms": 1800000,
            "n": 12,
            "mean": 38.5,
            "slope": -0.02,
            "z": -0.4,
        }],
        "locale": "zh-CN",
        "max_tokens": 256,
    }
    body.update(over)
    return body


def _client(role: str = "model", scheme: str = "https") -> TestClient:
    # base_url 决定 request.url.scheme：8443 走的是 https + CERT_REQUIRED，
    # 8001 是明文。实现靠 scheme 区分，测试也照这个来。
    return TestClient(roles.create_app(role), base_url=f"{scheme}://edge.test")


class MtlsGateTest(unittest.TestCase):
    def test_plain_http_is_rejected(self):
        r = _client(scheme="http").post("/api/v1/model/advice", json=_body())
        self.assertEqual(r.status_code, 401, r.text)
        self.assertEqual(r.json()["detail"]["code"], "MTLS_REQUIRED")

    def test_legacy_path_is_also_gated(self):
        r = _client(scheme="http").post("/v1/model/trend", json=_body())
        self.assertEqual(r.status_code, 401, r.text)
        self.assertEqual(r.json()["detail"]["code"], "MTLS_REQUIRED")


class PayloadGuardTest(unittest.TestCase):
    def test_raw_field_rejected_with_specific_code(self):
        body = _body()
        body["metrics"][0]["min"] = 1
        r = _client().post("/api/v1/model/advice", json=body)
        self.assertEqual(r.status_code, 422, r.text)
        detail = r.json()["detail"]
        self.assertEqual(detail["code"], "RAW_PAYLOAD_REJECTED")
        self.assertIn("min", detail["fields"])

    def test_subject_rejected(self):
        r = _client().post("/api/v1/model/advice", json=_body(subject="张三"))
        self.assertEqual(r.status_code, 422, r.text)
        self.assertEqual(r.json()["detail"]["code"], "RAW_PAYLOAD_REJECTED")

    def test_schema_violation_is_schema_invalid(self):
        r = _client().post("/api/v1/model/advice", json=_body(max_tokens=0))
        self.assertEqual(r.status_code, 422, r.text)
        self.assertEqual(r.json()["detail"]["code"], "SCHEMA_INVALID")

    def test_metrics_cannot_be_empty(self):
        r = _client().post("/api/v1/model/advice", json=_body(metrics=[]))
        self.assertEqual(r.status_code, 422, r.text)
        self.assertEqual(r.json()["detail"]["code"], "SCHEMA_INVALID")


class ForwardingTest(unittest.TestCase):
    _OUT = {"ok": True, "status": "ok", "detail": "",
            "items": [{"title": "土壤偏干", "body": "考虑浇水"}],
            "model": "qwen3.5-9b", "cloud": "https://cloud.local"}

    def test_both_paths_return_same_payload(self):
        c = _client()
        with mock.patch.object(api.advice_proxy, "generate", return_value=self._OUT) as gen:
            for path in ("/api/v1/model/advice", "/v1/model/trend"):
                r = c.post(path, json=_body())
                self.assertEqual(r.status_code, 200, r.text)
                data = r.json()
                self.assertEqual(data["schema"], "orpi.advice.v1")
                self.assertEqual(data["items"], self._OUT["items"])
                self.assertEqual(data["model"], "qwen3.5-9b")
        self.assertEqual(gen.call_count, 2)

    def test_cloud_failure_maps_to_http_status(self):
        cases = {
            "l1_refused": 409,
            "rejected": 422,
            "invalid_payload": 422,
            "model_fallback": 503,
            "unreachable": 503,
            "not_configured": 503,
            "bad_response": 502,
            "mystery": 502,
        }
        c = _client()
        for status, expected in cases.items():
            out = {"ok": False, "status": status, "detail": "上游说法"}
            with mock.patch.object(api.advice_proxy, "generate", return_value=out):
                r = c.post("/api/v1/model/advice", json=_body())
            self.assertEqual(r.status_code, expected, f"{status} → {r.status_code}")
            self.assertEqual(r.json()["detail"]["code"], status.upper())


class RoleIsolationTest(unittest.TestCase):
    def test_model_role_hides_admin_routes(self):
        c = _client()
        self.assertEqual(c.get("/api/v1/health").status_code, 200)
        # 8443 上挂的是设备证书，不是管理口：这些路由必须 404
        self.assertEqual(c.get("/api/v1/devices").status_code, 404)
        self.assertEqual(c.get("/api/v1/settings").status_code, 404)

    def test_pair_role_only_exposes_pair(self):
        c = _client(role="pair")
        self.assertEqual(c.get("/api/v1/health").status_code, 200)
        # 空 body 是参数错，不是 404：证明路由确实挂在 8444 上
        self.assertEqual(c.post("/api/v1/pair/redeem", json={}).status_code, 400)
        self.assertEqual(c.get("/api/v1/devices").status_code, 404)
        self.assertEqual(c.post("/api/v1/model/advice", json=_body()).status_code, 404)


if __name__ == "__main__":
    unittest.main()
