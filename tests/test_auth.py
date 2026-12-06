"""管理员登录：TOTP 向量、会话签名、接口门禁。与云端 tests/test_auth.py 同构。"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
_TMP = tempfile.mkdtemp(prefix="edge-auth-")
os.environ.setdefault("EDGE_DATA_DIR", _TMP)
os.environ.setdefault("EDGE_DB", os.path.join(_TMP, "edge.db"))

from fastapi.testclient import TestClient  # noqa: E402

from edge import auth, config, store  # noqa: E402
from edge.main import app  # noqa: E402

SECRET = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"  # RFC 6238 的测试密钥


def _clear_db() -> None:
    """库里的凭据优先于 env，用例之间必须清干净。"""
    with store.connect() as conn:
        conn.execute("DELETE FROM auth_config")


class TotpTest(unittest.TestCase):
    def test_rfc_vector(self):
        # RFC 6238 附录 B：T=59，SHA1，8 位 → 94287082
        self.assertEqual(auth.totp(SECRET, at=59, digits=8), "94287082")
        self.assertEqual(auth.totp(SECRET, at=59), "287082")

    def test_window_tolerance(self):
        code = auth.totp(SECRET, at=1000)
        self.assertTrue(auth.verify_totp(SECRET, code, at=1000))
        self.assertTrue(auth.verify_totp(SECRET, code, at=1000 + 30))
        self.assertFalse(auth.verify_totp(SECRET, code, at=1000 + 120))
        self.assertFalse(auth.verify_totp(SECRET, "000000", at=1000))


class SessionTest(unittest.TestCase):
    def test_sign_and_verify(self):
        token = auth.issue_session()
        self.assertTrue(auth.check_session(token))
        self.assertFalse(auth.check_session(token[:-1] + ("0" if token[-1] != "0" else "1")))
        self.assertFalse(auth.check_session(None))
        self.assertFalse(auth.check_session("garbage"))

    def test_expired_session_rejected(self):
        import time
        self.assertFalse(auth.check_session(auth.issue_session(int(time.time()) - 999999)))


class GuardTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        store.init_db()
        cls.client = TestClient(app)

    def setUp(self):
        self.client.cookies.clear()
        _clear_db()
        config.ADMIN_PASSWORD = "correct horse"
        config.ADMIN_TOTP = SECRET
        config.ADMIN_TOKEN = ""
        store.set_counter("admin_totp_step", 0)
        auth.reset_lockout()

    def tearDown(self):
        config.ADMIN_PASSWORD = ""
        config.ADMIN_TOTP = ""
        config.ADMIN_TOKEN = ""
        _clear_db()
        auth.reset_lockout()

    def test_default_open_without_any_credential(self):
        """边是单机设备：没配口令/令牌时保持开放，不因为加了登录页就锁死。"""
        config.ADMIN_PASSWORD = ""
        config.ADMIN_TOTP = ""
        r = self.client.get("/api/v1/overview")
        self.assertNotIn(r.status_code, (401, 403))

    def test_legacy_admin_token_does_not_lock_out_web(self):
        """老 .env 留着 EDGE_ADMIN_TOKEN：网页登录后必须能进，不再整页 401。"""
        config.ADMIN_PASSWORD = ""
        config.ADMIN_TOTP = ""
        config.ADMIN_TOKEN = "legacy-token"
        r = self.client.post("/api/v1/auth/login", json={"password": "", "code": ""})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertNotIn(self.client.get("/api/v1/overview").status_code, (401, 403))

    def test_legacy_admin_token_still_gates_bearer_clients(self):
        """令牌还在时，没会话也没 Bearer 的 API 调用照旧 401。"""
        config.ADMIN_PASSWORD = ""
        config.ADMIN_TOTP = ""
        config.ADMIN_TOKEN = "legacy-token"
        self.client.cookies.clear()
        self.assertEqual(self.client.get("/api/v1/overview").status_code, 401)
        r = self.client.get("/api/v1/overview",
                            headers={"Authorization": "Bearer legacy-token"})
        self.assertNotIn(r.status_code, (401, 403))

    def test_session_cannot_be_forged_with_empty_key(self):
        """只配令牌时不能用空密钥自签会话绕过授权。"""
        import hashlib
        import hmac
        config.ADMIN_TOKEN = "legacy-token"
        raw = "eyJzdWIiOiJhZG1pbiIsImV4cCI6OTk5OTk5OTk5OX0"
        sig = hmac.new(b"", raw.encode(), hashlib.sha256).hexdigest()[:32]
        self.assertFalse(auth.check_session(f"{raw}.{sig}"))

    def test_protected_without_session(self):
        r = self.client.get("/api/v1/overview")
        self.assertEqual(r.status_code, 401)

    def test_login_then_access(self):
        import time
        code = auth.totp(SECRET, at=int(time.time()))
        r = self.client.post("/api/v1/auth/login", json={"password": "correct horse", "code": code})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIn(auth.COOKIE, r.cookies)
        r = self.client.get("/api/v1/overview")
        self.assertNotIn(r.status_code, (401, 403))

    def test_wrong_password(self):
        r = self.client.post("/api/v1/auth/login", json={"password": "x", "code": "000000"})
        self.assertEqual(r.status_code, 401)

    def test_password_only_login_works(self):
        """TOTP 是可选的：只配口令也能登录。"""
        config.ADMIN_TOTP = ""
        r = self.client.post("/api/v1/auth/login",
                             json={"password": "correct horse", "code": ""})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertNotEqual(self.client.get("/api/v1/overview").status_code, 401)

    def test_lockout_after_repeated_failures(self):
        for _ in range(auth.FAIL_MAX):
            self.client.post("/api/v1/auth/login", json={"password": "x", "code": "000000"})
        r = self.client.post("/api/v1/auth/login",
                             json={"password": "correct horse", "code": "000000"})
        self.assertEqual(r.status_code, 429, r.text)

    def test_same_totp_code_cannot_be_replayed(self):
        import time
        code = auth.totp(SECRET, at=int(time.time()))
        body = {"password": "correct horse", "code": code}
        self.assertEqual(self.client.post("/api/v1/auth/login", json=body).status_code, 200)
        self.client.cookies.clear()
        r = self.client.post("/api/v1/auth/login", json=body)
        self.assertEqual(r.status_code, 401)
        self.assertIn("用过", r.json()["detail"])


class ConfigApiTest(unittest.TestCase):
    """设置页：设/改/关口令，库优先于 env。与云端同构。"""

    @classmethod
    def setUpClass(cls):
        store.init_db()
        cls.client = TestClient(app)

    def setUp(self):
        self.client.cookies.clear()
        _clear_db()
        config.ADMIN_PASSWORD = ""
        config.ADMIN_TOTP = ""
        config.ADMIN_TOKEN = ""
        auth.reset_lockout()

    def tearDown(self):
        _clear_db()
        config.ADMIN_PASSWORD = ""
        config.ADMIN_TOTP = ""
        config.ADMIN_TOKEN = ""
        auth.reset_lockout()

    def test_enable_then_require_login(self):
        r = self.client.put("/api/v1/auth/config", json={"password": "longenough"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["required"])
        self.assertNotIn(self.client.get("/api/v1/overview").status_code, (401, 403))
        self.client.cookies.clear()
        self.assertEqual(self.client.get("/api/v1/overview").status_code, 401)
        r = self.client.post("/api/v1/auth/login",
                             json={"password": "longenough", "code": ""})
        self.assertEqual(r.status_code, 200, r.text)

    def test_db_beats_env(self):
        config.ADMIN_PASSWORD = "env-password"
        # env 生效时控制台要先登录，设置页才进得去
        self.assertEqual(self.client.post(
            "/api/v1/auth/login", json={"password": "env-password"}).status_code, 200)
        r = self.client.put("/api/v1/auth/config",
                            json={"current": "env-password", "password": "db-password"})
        self.assertEqual(r.status_code, 200, r.text)
        self.client.cookies.clear()
        self.assertEqual(self.client.post(
            "/api/v1/auth/login", json={"password": "env-password"}).status_code, 401)
        self.assertEqual(self.client.post(
            "/api/v1/auth/login", json={"password": "db-password"}).status_code, 200)

    def test_disable_reopens(self):
        self.client.put("/api/v1/auth/config", json={"password": "longenough"})
        r = self.client.put("/api/v1/auth/config",
                            json={"current": "longenough", "password": ""})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertFalse(r.json()["required"])
        self.client.cookies.clear()
        self.assertNotIn(self.client.get("/api/v1/overview").status_code, (401, 403))

    def test_disable_beats_env(self):
        config.ADMIN_PASSWORD = "env-password"
        self.assertEqual(self.client.post(
            "/api/v1/auth/login", json={"password": "env-password"}).status_code, 200)
        r = self.client.put("/api/v1/auth/config",
                            json={"current": "env-password", "password": ""})
        self.assertEqual(r.status_code, 200, r.text)
        self.client.cookies.clear()
        self.assertNotIn(self.client.get("/api/v1/overview").status_code, (401, 403))

    def test_short_password_refused(self):
        r = self.client.put("/api/v1/auth/config", json={"password": "short"})
        self.assertEqual(r.status_code, 422)

    def test_wrong_current_refused(self):
        self.client.put("/api/v1/auth/config", json={"password": "longenough"})
        r = self.client.put("/api/v1/auth/config",
                            json={"current": "nope", "password": "another-one"})
        self.assertEqual(r.status_code, 401)

    def test_change_password_keeps_totp(self):
        """只改口令、不动动态码时，TOTP 必须保留。"""
        import time
        auth.set_credentials("longenough", SECRET)
        code = auth.totp(SECRET, at=int(time.time()))
        self.assertEqual(self.client.post(
            "/api/v1/auth/login", json={"password": "longenough", "code": code}).status_code, 200)
        r = self.client.put("/api/v1/auth/config",
                            json={"current": "longenough", "password": "another-one"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["totp"])

    def test_generate_totp(self):
        r = self.client.get("/api/v1/auth/totp")
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertTrue(auth.valid_totp(body["secret"]))
        self.assertTrue(body["uri"].startswith("otpauth://totp/"))


if __name__ == "__main__":
    unittest.main()
