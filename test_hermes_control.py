# -*- coding: utf-8 -*-
"""Hermes 审批控制客户端（hermes_control）故障注入与降级测试。

覆盖三类故障，全部不依赖真实网关可达性：
1. 非法参数：respond 的 choice 校验在铸票之前，确定性失败
2. 网关宕机 / 控制管道缺失：_pipe_exchange 对不存在的管道返回 _error 而非抛异常
3. 幂等与 API 契约：pending()/respond() 返回 dict 且结构稳定，绝不抛异常

运行：python test_hermes_control.py（本机 Python 3.13，需 Windows _winapi）
"""
from __future__ import annotations

import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import hermes_control as hc


def _reset_identify_cache():
    hc._identify_cache["ts"] = 0.0
    hc._identify_cache["result"] = None


class _BogusHome:
    """把 _HOME 指向不存在的目录，使控制管道 CreateFile 必然失败（winerror 2）。"""

    def __enter__(self):
        self._old = hc._HOME
        hc._HOME = __import__("pathlib").Path(r"D:\__nonexistent_hermes_home__")
        _reset_identify_cache()
        return self

    def __exit__(self, *exc):
        hc._HOME = self._old
        _reset_identify_cache()


class TestInvalidParams(unittest.TestCase):
    def test_respond_invalid_choice_rejected_before_pipe(self):
        # 非法 choice 在铸票/拨号之前被拒绝：即使网关存在也不会触发任何 I/O
        result = hc.respond("whatever-session", "hack", None)
        self.assertIsInstance(result, dict)
        self.assertIn("_error", result)
        self.assertIn("invalid choice", result["_error"])

    def test_respond_accepts_all_legal_choices_shape(self):
        # 合法 choice 应返回 dict（_error 或 ok），绝不抛异常
        for choice in ("once", "session", "always", "deny"):
            result = hc.respond("__no_such_session__", choice, None)
            self.assertIsInstance(result, dict)

    def test_pending_returns_stable_shape(self):
        result = hc.pending()
        self.assertIsInstance(result, dict)
        # 只读接口：要么含 items/count，要么含 _error
        self.assertTrue("_error" in result or ("items" in result and "count" in result))


class TestGatewayDown(unittest.TestCase):
    def test_pipe_exchange_graceful_on_missing_pipe(self):
        with _BogusHome():
            resp = hc._pipe_exchange("identify")
        self.assertIsInstance(resp, dict)
        self.assertIn("_error", resp)

    def test_identify_graceful_on_missing_pipe(self):
        with _BogusHome():
            ident = hc._identify(refresh=True)
        self.assertIsInstance(ident, dict)
        self.assertIn("_error", ident)

    def test_mint_ticket_graceful_on_missing_pipe(self):
        with _BogusHome():
            ticket = hc._mint_ticket()
        self.assertIsInstance(ticket, dict)
        self.assertIn("_error", ticket)

    def test_pending_graceful_on_missing_pipe(self):
        with _BogusHome():
            pending = hc.pending()
        self.assertIsInstance(pending, dict)
        self.assertIn("_error", pending)


class TestTicketNeverExposed(unittest.TestCase):
    def test_mint_ticket_does_not_leak_ticket_in_error_paths(self):
        # 无论成败，_mint_ticket 的 _error 分支都不应包含票据字符串本身
        with _BogusHome():
            ticket = hc._mint_ticket()
        if "_error" in ticket:
            self.assertNotIn("hermes-gateway-ticket", ticket["_error"])


class TestStaleIdentifyRetry(unittest.TestCase):
    """网关重启会更换 instance_id，进程内缓存的旧 identify 铸票会报 stale runtime instance。

    _mint_ticket 应在该失败下强制刷新 identify 并重试一次，避免控制台在网关重启后永久失效。
    """

    def _ident(self, instance_id):
        return {"_profile_id": r"D:\Agent", "instance_id": instance_id, "api_origin": "http://127.0.0.1:51375"}

    def test_mint_ticket_retries_on_stale_instance(self):
        ident_old = self._ident("old-instance")
        ident_fresh = self._ident("new-instance")
        state = {"n": 0}

        def fake_pipe(verb, params=None, timeout=5.0):
            if verb == "session-ticket":
                state["n"] += 1
                if state["n"] == 1:
                    return {"ok": False, "error": "PermissionError: stale runtime instance"}
                return {"ok": True, "result": {"ticket": "tk-123"}}
            return {"ok": True, "result": {}}

        def fake_identify(refresh=False):
            return ident_fresh if refresh else ident_old

        with mock.patch.object(hc, "_identify", side_effect=fake_identify), \
             mock.patch.object(hc, "_pipe_exchange", side_effect=fake_pipe):
            result = hc._mint_ticket()

        self.assertEqual(result, {"ticket": "tk-123"})
        self.assertEqual(state["n"], 2, "首次 stale 失败后应刷新 identify 并重试一次")

    def test_mint_ticket_gives_up_after_retry_fails(self):
        ident = self._ident("inst")

        def fake_pipe(verb, params=None, timeout=5.0):
            if verb == "session-ticket":
                return {"ok": False, "error": "PermissionError: stale runtime instance"}
            return {"ok": True, "result": {}}

        def fake_identify(refresh=False):
            return ident

        with mock.patch.object(hc, "_identify", side_effect=fake_identify), \
             mock.patch.object(hc, "_pipe_exchange", side_effect=fake_pipe):
            result = hc._mint_ticket()

        self.assertIsInstance(result, dict)
        self.assertIn("_error", result)
        self.assertIn("stale runtime instance", result["_error"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
