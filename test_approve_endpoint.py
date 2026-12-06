# -*- coding: utf-8 -*-
"""POST /api/approve 写端点 HTTP 层故障注入测试。

在进程内起一个测试实例（端口 8799，不触碰生产 8788），验证五类确定性拒绝路径
（均不依赖 Hermes 网关可达性，因为都在铸票/拨号之前被拒）：
  1. 令牌错误 / 缺失   → 403
  2. 跨源（非回环 Origin）→ 403
  3. 非法 JSON / 空体  → 400
  4. 非法 choice       → 400
  5. 批准方向缺二次确认 → 409

运行：python test_approve_endpoint.py
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import server_v3 as s

TEST_PORT = 8799


def _post(path: str, body: dict | str, headers: dict[str, str] | None = None) -> tuple[int, dict]:
    data = body if isinstance(body, str) else json.dumps(body)
    req = urllib.request.Request(
        f"http://127.0.0.1:{TEST_PORT}{path}",
        data=data.encode("utf-8"),
        headers={"Content-Type": "application/json", **(headers or {})},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        try:
            return e.code, json.loads(raw)
        except Exception:
            return e.code, {"_raw": raw}


class ApproveEndpointTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = s.FleetHTTPServer(("127.0.0.1", TEST_PORT), s.Handler)
        cls.srv.allow_reuse_address = False
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        time.sleep(0.2)
        cls.token = s.CONTROL_TOKEN

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def test_wrong_token_403(self):
        code, body = _post("/api/approve", {"session_id": "x", "choice": "deny"},
                           {"X-Fleet-Token": "wrong-token"})
        self.assertEqual(code, 403)

    def test_missing_token_403(self):
        code, _ = _post("/api/approve", {"session_id": "x", "choice": "deny"})
        self.assertEqual(code, 403)

    def test_cross_origin_403(self):
        code, _ = _post("/api/approve", {"session_id": "x", "choice": "deny"},
                        {"X-Fleet-Token": self.token, "Origin": "https://evil.com"})
        self.assertEqual(code, 403)

    def test_invalid_json_400(self):
        code, _ = _post("/api/approve", "{not-json", {"X-Fleet-Token": self.token})
        self.assertEqual(code, 400)

    def test_invalid_choice_400(self):
        code, _ = _post("/api/approve", {"session_id": "x", "choice": "hack"},
                        {"X-Fleet-Token": self.token})
        self.assertEqual(code, 400)

    def test_approve_without_confirm_409(self):
        # 批准方向（once）缺二次确认，须在铸票之前被拒
        code, body = _post("/api/approve", {"session_id": "x", "choice": "once"},
                           {"X-Fleet-Token": self.token})
        self.assertEqual(code, 409)

    def test_deny_needs_no_confirm_reaches_gateway(self):
        # deny 为安全方向，不需二次确认；通过认证后应到达网关（无活动会话 → 502，属预期）
        code, body = _post("/api/approve", {"session_id": "__no_such_session__", "choice": "deny"},
                           {"X-Fleet-Token": self.token})
        self.assertIn(code, (502, 200), "deny 应通过认证并到达网关（502=无活动会话；200=意外成功）")


if __name__ == "__main__":
    unittest.main(verbosity=2)
