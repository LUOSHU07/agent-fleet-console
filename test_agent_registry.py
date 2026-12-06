# -*- coding: utf-8 -*-
"""通用 Agent 注册表单元测试：路径模板展开、安装/卸载自动发现、运行态判定。

不触碰真实 agents.json / agent-registry.json（状态文件与目录、探测路径均用临时目录）。
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import server_v3 as s


class ExpandPathTests(unittest.TestCase):
    def test_tilde(self):
        p = s._expand_agent_path("~/.claude")
        self.assertTrue(p.startswith(str(Path.home())), p)
        self.assertTrue(p.endswith(".claude"), p)

    def test_appdata(self):
        p = s._expand_agent_path("{appdata}/Cursor")
        self.assertTrue(p.endswith("Cursor"), p)
        self.assertIn("AppData", p)

    def test_localappdata(self):
        p = s._expand_agent_path("{localappdata}/Programs/cursor")
        self.assertTrue(p.endswith("cursor"), p)


class RegistryTests(unittest.TestCase):
    def setUp(self):
        self._save_orig = {
            "core": s._core_agent_defs,
            "catalog": s._load_agent_catalog,
            "loaded": s._agent_registry_loaded,
            "state": s._agent_registry_state,
            "state_file": s.AGENT_STATE_FILE,
        }
        self.tmp = Path(tempfile.mkdtemp())
        self.installed = self.tmp / "installed-agent"
        self.installed.mkdir()
        # 隔离状态文件，避免污染真实 agent-registry.json
        s.AGENT_STATE_FILE = self.tmp / "state.json"
        s._agent_registry_state = {}
        s._agent_registry_loaded = True  # 跳过文件读取
        s._core_agent_defs = lambda: [
            {"id": "fake", "name": "Fake", "logo": "FA", "sub": "CLI",
             "paths": [str(self.installed)], "processes": ["fake"], "core": False},
            {"id": "ghost", "name": "Ghost", "logo": "GH", "sub": "CLI",
             "paths": [str(self.tmp / "does-not-exist")], "processes": ["ghost"], "core": False},
        ]
        s._load_agent_catalog = lambda: []

    def tearDown(self):
        s._core_agent_defs = self._save_orig["core"]
        s._load_agent_catalog = self._save_orig["catalog"]
        s._agent_registry_loaded = self._save_orig["loaded"]
        s._agent_registry_state = self._save_orig["state"]
        s.AGENT_STATE_FILE = self._save_orig["state_file"]
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _by_id(self):
        return {a["id"]: a for a in s.scan_agent_registry([])["agents"]}

    def test_install_detected_by_path(self):
        by = self._by_id()
        self.assertEqual(by["fake"]["status"], "installed")
        self.assertTrue(by["fake"]["installed"])
        self.assertIsNotNone(by["fake"]["first_seen"])

    def test_never_installed(self):
        by = self._by_id()
        self.assertEqual(by["ghost"]["status"], "never")

    def test_running_detected_by_process(self):
        by = {a["id"]: a for a in s.scan_agent_registry(
            [{"name": "node.exe", "cmdline": "node /usr/local/bin/fake agent"}]  # 进程名/命令行含 fake
        )["agents"]}
        self.assertTrue(by["fake"]["running"])
        self.assertGreater(by["fake"]["proc_count"], 0)

    def test_uninstall_after_grace(self):
        self.assertEqual(self._by_id()["fake"]["status"], "installed")
        shutil.rmtree(self.installed)
        statuses = []
        for _ in range(s.AGENT_UNINSTALL_THRESHOLD + 1):
            statuses.append(self._by_id()["fake"]["status"])
        # 宽限期内仍算 installed，达到阈值后判 removed
        self.assertEqual(statuses[-1], "removed")
        self.assertIn("installed", statuses[: s.AGENT_UNINSTALL_THRESHOLD])

    def test_install_by_api_config_and_extract(self):
        cfg = self.tmp / "config.json"
        cfg.write_text('{"OPENAI_API_URL": "https://token-plan-cn.xiaomimimo.com/v1"}',
                       encoding="utf-8")
        s._load_agent_catalog = lambda: [
            {"id": "apicfg", "name": "ApiCfg", "logo": "AC", "sub": "CLI",
             "paths": [], "processes": [], "api_configs": [str(cfg)]},
        ]
        by = self._by_id()
        self.assertEqual(by["apicfg"]["status"], "installed")
        self.assertTrue(by["apicfg"]["installed"])
        providers = [e["provider"] for e in by["apicfg"]["api_endpoints"]]
        self.assertIn("MiMo", providers)


class ApiEndpointTests(unittest.TestCase):
    def test_extract_and_dedupe(self):
        text = (
            'base_url = "https://token-plan-cn.xiaomimimo.com/v1"\n'
            'OPENAI_API_URL = "https://token-plan-cn.xiaomimimo.com/v1/chat/completions"\n'
            'deepseek = "https://api.deepseek.com/v1"\n'
            'nvidia = "https://integrate.api.nvidia.com/v1"\n'
            'docs = "https://docs.example.com/readme"\n'
        )
        eps = s._extract_api_endpoints(text)
        providers = [e["provider"] for e in eps]
        self.assertIn("MiMo", providers)
        self.assertIn("DeepSeek", providers)
        self.assertIn("NVIDIA", providers)
        # 同提供商多 URL 只保留一个（token-plan 出现两次）
        self.assertEqual(providers.count("MiMo"), 1)
        # 非 AI 域名被忽略
        urls = [e["url"] for e in eps]
        self.assertNotIn("https://docs.example.com/readme", urls)

    def test_cap_at_four(self):
        text = " ".join([
            "https://api.openai.com/v1",
            "https://api.anthropic.com/v1",
            "https://generativelanguage.googleapis.com/v1",
            "https://api.deepseek.com/v1",
            "https://dashscope.aliyuncs.com/v1",
            "https://api.groq.com/v1",
        ])
        eps = s._extract_api_endpoints(text)
        self.assertLessEqual(len(eps), 4)


if __name__ == "__main__":
    unittest.main(verbosity=2)
